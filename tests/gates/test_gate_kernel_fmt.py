# @feature: FP-GATE pre-commit 车道感知 CI 触发器 | @ci: python-coverage
"""kernel-fmt 执行壳的行为锁（ADR 2026-12-10-commit-channel-staged-scope）。

用户裁定 2026-12-10：提交时只跑与本次提交相关的检查，不扫整个目录。kernel-fmt 原命令
``cargo fmt --all -- --check`` 整面扫工作区；执行壳在提交通道（检查集旋钮在位）只把
检查集内 ``kernel/`` 下的 ``.rs`` 取暂存 blob 喂 rustfmt，全量档仍是原命令。断行为：

- 别人的未跟踪 / 未暂存 Rust 改动不进判定；本次提交带入的未格式化文件照拦；
- edition 取所属包 Cargo.toml（自有 / workspace 继承 / 未声明 2015），同样读暂存面；
- rustfmt 解析失败 = 红；rustfmt 不在环境里 = 环境错 2；全量档原命令原样；
- 真实 rustfmt 一例：标准输入模式下格式化输出 ≠ 暂存内容即红，改好重新暂存即绿。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import gate_kernel_fmt as gkf  # noqa: E402
import gate_neighborhood as gn  # noqa: E402

_GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t.example"]
WORKSPACE_TOML = '[workspace.package]\nversion = "0.3.0"\nedition = "2021"\n'
PKG_INHERITED = '[package]\nname = "a"\nedition.workspace = true\n'
#: 假格式化器口径：把每行的行首空白剥掉——带缩进的源码 = 未格式化，顶格源码 = 已格式化。
INDENTED = "fn main() {\n    call();\n}\n"
FLAT = "fn main() {\ncall();\n}\n"
LIB = "kernel/crates/a/src/lib.rs"


def _git(repo: Path, *args: str) -> None:
    subprocess.run([*_GIT, *args], cwd=repo, check=True, capture_output=True)


def _write(repo: Path, rel: str, text: str) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def check_set(tmp_path, monkeypatch):
    """写一份检查集并设好旋钮；返回写入函数。"""

    def _write(paths: list[str]) -> None:
        path = gn.dump_check_set(paths, tmp_path)
        monkeypatch.setenv(gn.CHECK_SET_ENV, str(path))

    return _write


def _fake_rustfmt(editions: list[str], monkeypatch):
    """假 rustfmt（外部工具替身）：记录每次调用的 edition，按「剥行首空白」口径格式化。"""

    def fake(blob: bytes, edition: str) -> subprocess.CompletedProcess[bytes]:
        editions.append(edition)
        if b"BROKEN" in blob:
            return subprocess.CompletedProcess(None, 1, b"", b"error: expected item\n")
        formatted = b"".join(line.lstrip() + b"\n" for line in blob.splitlines())
        return subprocess.CompletedProcess(None, 0, formatted, b"")

    monkeypatch.setattr(gkf, "_rustfmt", fake)


@pytest.fixture
def fmt_env(tmp_path, monkeypatch):
    """最小 git 仓（workspace edition 2021 + 一个继承 edition 的包）+ 假格式化器。

    返回 (仓根, edition 记录)。HEAD 里 ``kernel/crates/a/src/lib.rs`` 是已格式化内容。
    """
    repo = tmp_path / "repo"
    _write(repo, "kernel/Cargo.toml", WORKSPACE_TOML)
    _write(repo, "kernel/crates/a/Cargo.toml", PKG_INHERITED)
    _write(repo, LIB, FLAT)
    subprocess.run([*_GIT, "init", "-q"], cwd=repo, check=True, capture_output=True)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    monkeypatch.setattr(gkf, "ROOT", repo)
    monkeypatch.setattr(gkf, "KERNEL", repo / "kernel")
    monkeypatch.setattr(gkf, "resolve_exe", lambda name: f"/native/{name}")
    editions: list[str] = []
    _fake_rustfmt(editions, monkeypatch)
    return repo, editions


def test_only_check_set_kernel_files_are_judged_by_index_content(fmt_env, check_set):
    """未跟踪的 .rs、未暂存改坏的 .rs、集外的 kernel 文件都不进判定；集内文件按暂存内容判。"""
    repo, editions = fmt_env
    _write(repo, "kernel/crates/a/src/untracked.rs", INDENTED)
    _write(repo, LIB, INDENTED)  # 只改工作区，未重新暂存
    check_set([LIB, "kernel/crates/a/src/untracked.rs", "kernel/crates/a/notes.txt"])
    assert gkf.main() == 0
    assert editions == ["2021"]


def test_non_kernel_rust_outside_scope_is_not_judged(fmt_env, check_set):
    """检查集里有 kernel/ 之外的 .rs（且未格式化）：不属本门，不判。"""
    repo, editions = fmt_env
    _write(repo, "tools/x.rs", INDENTED)
    _git(repo, "add", "tools/x.rs")
    check_set(["tools/x.rs"])
    assert gkf.main() == 0
    assert editions == []


def test_staged_unformatted_file_is_red_with_diff(fmt_env, check_set, capsys):
    repo, _ = fmt_env
    _write(repo, LIB, INDENTED)
    _git(repo, "add", LIB)
    check_set([LIB])
    assert gkf.main() == 1
    out = capsys.readouterr().out
    assert "-    call();" in out
    assert "+call();" in out


def test_rustfmt_parse_error_is_red(fmt_env, check_set, capsys):
    repo, _ = fmt_env
    _write(repo, LIB, "BROKEN\n")
    _git(repo, "add", LIB)
    check_set([LIB])
    assert gkf.main() == 1
    assert "退出码 1" in capsys.readouterr().out


def test_edition_follows_the_owning_package_on_the_staged_face(fmt_env, check_set):
    """自有 edition / workspace 继承 / 不属于任何包（cargo 默认 2015）三种；workspace 的
    edition 取暂存内容——磁盘上改成别的而未暂存，不影响判定。"""
    repo, editions = fmt_env
    _write(repo, "kernel/crates/b/Cargo.toml", '[package]\nname = "b"\nedition = "2018"\n')
    _write(repo, "kernel/crates/b/src/lib.rs", FLAT)
    _write(repo, "kernel/orphan.rs", FLAT)
    _git(repo, "add", "-A")
    (repo / "kernel" / "Cargo.toml").write_text(WORKSPACE_TOML.replace("2021", "2024"), encoding="utf-8", newline="\n")
    check_set([LIB, "kernel/crates/b/src/lib.rs", "kernel/orphan.rs"])
    assert gkf.main() == 0
    assert editions == ["2021", "2018", "2015"]


def test_unreadable_check_set_is_red(fmt_env, monkeypatch):
    repo, _ = fmt_env
    monkeypatch.setenv(gn.CHECK_SET_ENV, str(repo / "nope.txt"))
    assert gkf.main() == 1


@pytest.mark.parametrize("commit_channel", [True, False], ids=["commit-channel", "full"])
def test_missing_tool_is_env_error(fmt_env, monkeypatch, commit_channel):
    """rustfmt / cargo 不在环境里 = 环境错 2（run_gates 记 skipped），两档同口径。"""
    _repo, _ = fmt_env
    if not commit_channel:
        monkeypatch.delenv(gn.CHECK_SET_ENV, raising=False)
    monkeypatch.setattr(gkf, "resolve_exe", lambda _name: None)
    assert gkf.main() == 2


def test_full_mode_runs_the_legacy_command(fmt_env, monkeypatch):
    """旋钮不在位（CI / 手动 / 全量档）：仍是 ``cargo fmt --all -- --check``，cwd=kernel，退出码透传。"""
    repo, editions = fmt_env
    monkeypatch.delenv(gn.CHECK_SET_ENV, raising=False)
    seen: dict[str, object] = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen["argv"] = argv
        seen["cwd"] = kwargs["cwd"]
        return subprocess.CompletedProcess(argv, 7)

    monkeypatch.setattr(gkf.subprocess, "run", fake_run)
    assert gkf.main() == 7
    assert seen["argv"] == ["/native/cargo", "fmt", "--all", "--", "--check"]
    assert Path(str(seen["cwd"])) == repo / "kernel"
    assert editions == []


@pytest.mark.skipif(shutil.which("rustfmt") is None, reason="环境无 rustfmt")
def test_real_rustfmt_judges_staged_blob(tmp_path, monkeypatch, check_set):
    """真实 rustfmt：标准输入模式下退出码恒 0，判红靠「格式化输出 ≠ 暂存内容」；
    暂存未格式化的源码 → 红；改好重新暂存 → 绿；工作区再改乱（未暂存）→ 仍绿。"""
    repo = tmp_path / "real"
    _write(repo, "kernel/Cargo.toml", WORKSPACE_TOML)
    _write(repo, "kernel/crates/a/Cargo.toml", PKG_INHERITED)
    subprocess.run([*_GIT, "init", "-q"], cwd=repo, check=True, capture_output=True)
    monkeypatch.setattr(gkf, "ROOT", repo)
    monkeypatch.setattr(gkf, "KERNEL", repo / "kernel")
    ugly = 'fn main(){let x=1;println!("{}",x);}\n'
    neat = 'fn main() {\n    let x = 1;\n    println!("{}", x);\n}\n'
    _write(repo, LIB, ugly)
    _git(repo, "add", LIB)
    check_set([LIB])
    assert gkf.main() == 1
    _write(repo, LIB, neat)
    _git(repo, "add", LIB)
    assert gkf.main() == 0
    _write(repo, LIB, ugly)  # 未暂存
    assert gkf.main() == 0
