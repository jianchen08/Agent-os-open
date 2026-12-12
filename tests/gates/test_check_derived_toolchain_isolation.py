# @feature: FP-EXEC 命令执行面 | @ci: python-coverage
"""check_derived_toolchain_isolation 回归：两插件独立工作区、内核锁/成员面隔离。

防拟合：每种违规用独立最小反例（缺工具链 / 内核锁含派生包 / 内核成员纳入插件 /
构建配方未钉 target），另有一条全绿基线。
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import check_derived_toolchain_isolation as cti  # noqa: E402

GOOD_SCRIPT = """\
TARGET_DIR = RUST_DIR / "target"
cmd = ["cargo", "build", "--target-dir", str(TARGET_DIR)]
subprocess.run(cmd, cwd=RUST_DIR)
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def make_repo(
    root: Path,
    *,
    toolchain: str | None = '[toolchain]\nchannel = "1.99.1"\n',
    script: str = GOOD_SCRIPT,
    members: str = "",
    lock_extra: str = "",
) -> None:
    for plugin_id, crate in cti.PLUGIN_CRATE_NAMES.items():
        rust = root / "plugins" / "shared" / plugin_id / "rust"
        _write(rust / "Cargo.toml", f'[package]\nname = "{crate}"\nversion = "0.1.0"\n')
        if toolchain is not None:
            _write(rust / "rust-toolchain.toml", toolchain)
        _write(root / "scripts" / cti.BUILD_SCRIPTS[plugin_id], script)
    _write(
        root / "kernel" / "Cargo.toml",
        f'[workspace]\nmembers = [{members!r}]\n',
    )
    _write(
        root / "kernel" / "Cargo.lock",
        '[[package]]\nname = "agentos-kernel"\nversion = "0.3.0"\n' + lock_extra,
    )


def test_valid_tree_passes(tmp_path: Path) -> None:
    make_repo(tmp_path)
    assert cti.check(tmp_path) == []
    assert cti.main(["--repo", str(tmp_path)]) == 0


def test_missing_toolchain_is_reported(tmp_path: Path) -> None:
    make_repo(tmp_path, toolchain=None)
    problems = cti.check(tmp_path)
    assert len(problems) == 2
    assert all("rust-toolchain.toml" in p for p in problems)


def test_kernel_lock_with_derived_package_is_reported(tmp_path: Path) -> None:
    make_repo(
        tmp_path,
        lock_extra='\n[[package]]\nname = "codex-exec-server"\nversion = "0.1.0"\n',
    )
    problems = cti.check(tmp_path)
    assert len(problems) == 1
    assert "派生栈包" in problems[0]
    assert "codex-exec-server" in problems[0]


def test_kernel_lock_with_plugin_package_is_reported(tmp_path: Path) -> None:
    make_repo(
        tmp_path,
        lock_extra='\n[[package]]\nname = "shell_tool"\nversion = "0.1.0"\n',
    )
    problems = cti.check(tmp_path)
    assert len(problems) == 1
    assert "插件包" in problems[0]


def test_kernel_workspace_member_including_plugins_is_reported(tmp_path: Path) -> None:
    make_repo(tmp_path, members="plugins/*")
    problems = cti.check(tmp_path)
    assert len(problems) == 1
    assert "插件工作区" in problems[0]


def test_build_script_without_pinned_target_is_reported(tmp_path: Path) -> None:
    make_repo(tmp_path, script="subprocess.run(['cargo', 'build'], cwd=RUST_DIR)\n")
    problems = cti.check(tmp_path)
    assert len(problems) == 2
    assert all("--target-dir" in p for p in problems)
