# @feature: FP-GATE pre-commit 车道感知 CI 触发器 | @ci: python-coverage
"""索引一致性闸（多会话共用工作树）的行为契约锁。

设计真值：ADR 2026-12-11-index-coherence-commit-gate。闸只拦「索引与工作树存在性
矛盾」的暂存条目：过期删除（暂存为删除、文件却在盘上）与幽灵条目（暂存为新增 /
修改、文件却不在盘上）。断言分四面：

- 判定面：矛盾两类逐类红；正常暂存形态（新增 / 修改 / 删除、暂存后继续改、
  rm --cached 且已 ignore）不误伤；
- 提交面：闸读的是钩子拿到的索引（``GIT_INDEX_FILE``）——带路径提交的临时索引里
  没有别的会话留在真实索引里的过期条目；
- 入口面：命令行退出码 0 / 1 / 2；
- 接线面：pre-commit 把矛盾条目当阻断；真 git 钩子下整索引提交被拒、带路径提交放行。

临时 git 仓自建，身份内联、禁用签名；钩子只在「接线面」用例里显式装上。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = str(_ROOT / "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import check_index_coherence as coherence  # noqa: E402
import check_pre_commit as pc  # noqa: E402

#: 临时仓里的 git 调用：身份内联、禁用签名；行尾不换算，断言不受平台影响。
_GIT = [
    "git",
    "-c",
    "user.name=coherence",
    "-c",
    "user.email=coherence@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "core.autocrlf=false",
]


def _git(repo: Path, *args: str) -> None:
    subprocess.run([*_GIT, *args], cwd=repo, check=True, capture_output=True)


def _repo(tmp_path: Path, *tracked: str) -> Path:
    """带一次初始提交的临时仓；tracked 各文件内容 = ``head <路径>``。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for rel in tracked:
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"head {rel}\n", encoding="utf-8")
    _git(repo, "add", "--", *tracked)
    _git(repo, "commit", "-qm", "init")
    return repo


def _flagged(repo: Path) -> list[str]:
    """矛盾条目的路径部分（判词括注之前）。"""
    return [entry.split("（", 1)[0] for entry in coherence.incoherent_entries(repo)]


# ── 判定面 ──────────────────────────────────────────────────────────────


def test_clean_staged_shapes_pass(tmp_path: Path) -> None:
    """新增 / 修改 / 删除三种正当暂存，加上「暂存后继续改」的内容差，都不算矛盾。"""
    repo = _repo(tmp_path, "keep.txt", "edit.txt", "gone.txt")
    (repo / "new.txt").write_text("new\n", encoding="utf-8")
    (repo / "edit.txt").write_text("edited\n", encoding="utf-8")
    _git(repo, "add", "--", "new.txt", "edit.txt")
    _git(repo, "rm", "-q", "--", "gone.txt")
    (repo / "edit.txt").write_text("edited again, unstaged\n", encoding="utf-8")

    assert coherence.incoherent_entries(repo) == []


def test_staged_deletion_with_file_on_disk_is_stale(tmp_path: Path) -> None:
    """过期删除：暂存为删除、文件却在盘上（别的会话留下的脏条目）→ 逐条可辨。"""
    repo = _repo(tmp_path, "doc.md", "other.md")
    _git(repo, "rm", "--cached", "-q", "--", "doc.md")
    (repo / "other.md").write_text("legit edit\n", encoding="utf-8")
    _git(repo, "add", "--", "other.md")

    entries = coherence.incoherent_entries(repo)

    assert len(entries) == 1
    assert entries[0].startswith("doc.md（")
    assert "过期删除" in entries[0]


def test_untrack_with_ignore_rule_is_legit(tmp_path: Path) -> None:
    """``git rm --cached`` 的正当用途（取消跟踪、文件留盘、已写进 ignore 规则）不算矛盾。"""
    repo = _repo(tmp_path, "secret.txt")
    (repo / ".gitignore").write_text("secret.txt\n", encoding="utf-8")
    _git(repo, "rm", "--cached", "-q", "--", "secret.txt")
    _git(repo, "add", "--", ".gitignore")

    assert coherence.incoherent_entries(repo) == []


@pytest.mark.parametrize("shape", ["add", "modify"])
def test_staged_entry_missing_on_disk_is_phantom(tmp_path: Path, shape: str) -> None:
    """幽灵条目：暂存为新增 / 修改、文件却不在盘上 → 两种形态都红。"""
    rel = "edit.txt" if shape == "modify" else "new.txt"
    repo = _repo(tmp_path, "edit.txt")
    (repo / rel).write_text("content\n", encoding="utf-8")
    _git(repo, "add", "--", rel)
    (repo / rel).unlink()

    entries = coherence.incoherent_entries(repo)

    assert len(entries) == 1
    assert entries[0].startswith(f"{rel}（")
    assert "幽灵条目" in entries[0]
    assert ("新增" in entries[0]) is (shape == "add")


def test_first_commit_face_is_judged(tmp_path: Path) -> None:
    """尚无 HEAD（首提交）时暂存面同样判：盘上已不在的新增文件是幽灵条目。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "--", "a.txt", "b.txt")
    (repo / "b.txt").unlink()

    assert _flagged(repo) == ["b.txt"]


# ── 提交面 ──────────────────────────────────────────────────────────────


def test_gate_reads_the_hook_index_not_the_real_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """带路径提交的提交面 = HEAD + 点名路径的盘上内容：真实索引里别的会话的过期删除不在面上。"""
    repo = _repo(tmp_path, "a.txt", "b.txt")
    _git(repo, "rm", "--cached", "-q", "--", "b.txt")  # 别的会话留下的过期删除
    (repo / "a.txt").write_text("mine\n", encoding="utf-8")
    face = tmp_path / "face.index"
    monkeypatch.setenv("GIT_INDEX_FILE", str(face))
    _git(repo, "read-tree", "HEAD")
    _git(repo, "add", "--", "a.txt")

    assert coherence.incoherent_entries(repo) == []

    monkeypatch.delenv("GIT_INDEX_FILE")
    assert _flagged(repo) == ["b.txt"]


# ── 入口面 ──────────────────────────────────────────────────────────────


def test_cli_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """0 = 一致（含暂存区为空）；1 = 有矛盾条目（输出带处置提示）；2 = 环境不可判。"""
    repo = _repo(tmp_path, "doc.md")

    assert coherence.main(["--repo", str(repo)]) == 0

    _git(repo, "rm", "--cached", "-q", "--", "doc.md")
    assert coherence.main(["--repo", str(repo)]) == 1
    out = capsys.readouterr().out
    assert "doc.md" in out
    assert "restore --staged" in out

    assert coherence.main(["--repo", str(tmp_path / "not-a-repo")]) == 2


# ── 接线面 ──────────────────────────────────────────────────────────────


def test_pre_commit_blocks_stale_entry_before_lane_checks(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """pre-commit 入口：矛盾条目在车道快检之前就阻断（退出 1，输出带路径与处置）。"""
    repo = _repo(tmp_path, "doc.md")
    _git(repo, "rm", "--cached", "-q", "--", "doc.md")

    assert pc.main(["--repo", str(repo), "--dry-run"]) == 1
    out = capsys.readouterr().out
    assert "doc.md" in out
    assert "restore --staged" in out


def test_pre_commit_passes_coherent_face(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """pre-commit 入口：一致的提交面照常走到车道快检（dry-run 退出 0）。"""
    repo = _repo(tmp_path, "doc.md")
    (repo / "doc.md").write_text("edited\n", encoding="utf-8")
    _git(repo, "add", "--", "doc.md")

    assert pc.main(["--repo", str(repo), "--dry-run"]) == 0
    assert "索引一致性闸 PASS" in capsys.readouterr().out


def _install_real_hook(repo: Path) -> None:
    """把仓库自带的 pre-commit 入口装进临时仓（钩子脚本按仓库原样：调 check_pre_commit.py）。"""
    hooks = repo / "hooks"
    hooks.mkdir()
    python = sys.executable.replace("\\", "/")
    entry = (_ROOT / "scripts" / "check_pre_commit.py").as_posix()
    (hooks / "pre-commit").write_text(
        f'#!/bin/sh\nexec "{python}" "{entry}" --repo "$(git rev-parse --show-toplevel)"\n',
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "config", "core.hooksPath", "hooks")


def _commit(repo: Path, *paths: str) -> subprocess.CompletedProcess[str]:
    """整索引提交（paths 为空）或带路径提交；返回 git 的退出码与输出。"""
    spec = ["--", *paths] if paths else []
    return subprocess.run(
        [*_GIT, "commit", "-m", "probe", *spec], cwd=repo, capture_output=True, text=True, encoding="utf-8", check=False
    )


def test_real_hook_rejects_whole_index_commit_with_stale_entry(tmp_path: Path) -> None:
    """真钩子下：整索引提交带上过期删除条目 → 提交被拒，HEAD 不动。"""
    repo = _repo(tmp_path, "doc.md", "mine.txt")
    _git(repo, "rm", "--cached", "-q", "--", "doc.md")  # 别的会话留下的过期删除
    (repo / "mine.txt").write_text("my edit\n", encoding="utf-8")
    _git(repo, "add", "--", "mine.txt")
    head_before = subprocess.run([*_GIT, "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True)
    _install_real_hook(repo)

    done = _commit(repo)

    assert done.returncode != 0
    assert "doc.md" in done.stdout + done.stderr
    head_after = subprocess.run([*_GIT, "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True)
    assert head_after.stdout == head_before.stdout


def test_real_hook_lets_path_commit_pass_despite_stale_entry(tmp_path: Path) -> None:
    """真钩子下：同一个脏索引，带路径提交只带自己的文件 → 放行，过期条目原样留在真实索引。"""
    repo = _repo(tmp_path, "doc.md", "mine.txt")
    _git(repo, "rm", "--cached", "-q", "--", "doc.md")
    (repo / "mine.txt").write_text("my edit\n", encoding="utf-8")
    _git(repo, "add", "--", "mine.txt")
    _install_real_hook(repo)

    done = _commit(repo, "mine.txt")

    assert done.returncode == 0, done.stdout + done.stderr
    names = subprocess.run(
        [*_GIT, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    )
    assert names.stdout.split() == ["mine.txt"]
    assert _flagged(repo) == ["doc.md"]
