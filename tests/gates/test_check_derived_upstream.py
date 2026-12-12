# @feature: FP-EXEC 命令执行面 | @ci: python-coverage
"""check_derived_upstream 回归：上游副本登记与实物必须互相咬合。

防拟合：每条用两种以上情形（一致/不一致、允许的生成件/不允许的自造件）。
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import check_derived_upstream as cdu  # noqa: E402

HEADER = 'repo = "https://example.invalid/codex"\nrev = "abc123"\nfetched = "2026-12-10"\n'


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_tree(root: Path, *, body: str = "fn main() {}\n", sha: str | None = None) -> None:
    _write(root / "core" / "src" / "lib.rs", body)
    _write(
        root / cdu.REGISTRY,
        HEADER
        + "[[crates]]\n"
        + 'package = "demo"\n'
        + 'dir = "core"\n'
        + "[[crates.files]]\n"
        + 'path = "src/lib.rs"\n'
        + 'form = "verbatim"\n'
        + f'sha256 = "{sha or _sha(body)}"\n',
    )


def test_valid_tree_with_generated_and_adapter_extras_passes(tmp_path: Path) -> None:
    make_tree(tmp_path)
    _write(tmp_path / "Cargo.toml", "[workspace]\n")
    _write(tmp_path / "Cargo.lock", "# lock\n")
    _write(tmp_path / "LICENSE", "Apache-2.0\n")
    _write(tmp_path / "shim-crates" / "gone" / "src" / "lib.rs", "// adapter\n")
    assert cdu.check(tmp_path) == []
    assert cdu.main(["--root", str(tmp_path)]) == 0


def test_hash_mismatch_is_reported(tmp_path: Path) -> None:
    make_tree(tmp_path, sha="0" * 64)
    problems = cdu.check(tmp_path)
    assert len(problems) == 1
    assert "哈希与登记不符" in problems[0]
    assert cdu.main(["--root", str(tmp_path)]) == 1


def test_missing_registered_file_is_reported(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "core" / "src" / "lib.rs").unlink()
    problems = cdu.check(tmp_path)
    assert problems == ["core/src/lib.rs: 登记了但文件不在"]


def test_unregistered_file_is_reported_but_shim_crates_are_exempt(tmp_path: Path) -> None:
    make_tree(tmp_path)
    _write(tmp_path / "core" / "src" / "extra.rs", "// self-made\n")
    _write(tmp_path / "shim-crates" / "otel" / "src" / "extra.rs", "// adapter\n")
    problems = cdu.check(tmp_path)
    assert problems == ["core/src/extra.rs: 未登记的文件（上游副本里不允许自造件）"]


def test_header_and_structure_problems_are_reported(tmp_path: Path) -> None:
    _write(
        tmp_path / cdu.REGISTRY,
        'repo = ""\n'
        + '[[crates]]\ndir = "core"\n'
        + '[[crates.files]]\nform = "verbatim"\nsha256 = "x"\n'
        + '[[crates]]\npackage = "no-dir"\n',
    )
    problems = cdu.check(tmp_path)
    assert "登记缺 repo" in problems
    assert "登记缺 rev" in problems
    assert "登记缺 fetched" in problems
    assert "core: 文件条目缺 path" in problems
    assert "crate 条目缺 dir" in problems


def test_duplicate_and_unknown_form_are_reported(tmp_path: Path) -> None:
    _write(
        tmp_path / cdu.REGISTRY,
        HEADER
        + '[[crates]]\ndir = "core"\n'
        + '[[crates.files]]\npath = "a.rs"\nform = "verbatim"\nsha256 = "x"\n'
        + '[[crates.files]]\npath = "a.rs"\nform = "verbatim"\nsha256 = "x"\n'
        + '[[crates.files]]\npath = "b.rs"\nform = "invented"\nsha256 = "y"\n',
    )
    problems = cdu.check(tmp_path)
    assert "core/a.rs: 重复登记" in problems
    assert "core/b.rs: 未知形态 'invented'" in problems


def test_registry_missing_or_malformed_is_reported(tmp_path: Path) -> None:
    assert "不存在" in cdu.check(tmp_path)[0]
    _write(tmp_path / cdu.REGISTRY, "[[crates]\n")
    assert "解析失败" in cdu.check(tmp_path)[0]


def test_allowed_extras_are_exact_and_prefix_only() -> None:
    assert cdu.allowed_extra("Cargo.lock")
    assert cdu.allowed_extra("shim-crates/x/src/lib.rs")
    assert not cdu.allowed_extra("core/Cargo.lock")
    assert not cdu.allowed_extra("shim-crates-not/x")


def test_large_file_is_hashed_in_chunks(tmp_path: Path) -> None:
    """超过 1 MiB 的登记文件走分块哈希：内容一致就通过，改一个字节就报。"""
    body = "x" * (1 << 20) + "tail"
    make_tree(tmp_path, body=body)
    assert cdu.check(tmp_path) == []
    (tmp_path / "core" / "src" / "lib.rs").write_bytes(body.encode("utf-8")[:-1] + b"y")
    assert "哈希与登记不符" in cdu.check(tmp_path)[0]
