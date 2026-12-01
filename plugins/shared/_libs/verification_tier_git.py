# @feature: FP-0.2.dev_toolkit 统一门禁入口 | @vision: V1 可进化 | @ci: python-coverage
"""git 变更集收集（档位推导 D3 维度的机械输入面，CLI 与 task_submit 派发闸共用）。

单源纪律：scripts/derive_tier.py 与 plugins/shared/task_submit 的档位闸必须用
同一份收集逻辑（改写比例口径一致，否则同一变更集两处推导不同档）。
引擎本体 _libs.verification_tier 保持纯函数（零 IO）；本模块是唯一 git 适配层。

变更集口径：工作树 diff（staged+unstaged+untracked）；``since`` 给定时并入
任务窗口提交（``task.created_at`` 以来的 commits 的累计 diff）——派发审查/
评估通常发生在工作已 commit 之后，仅看工作树会漏掉已提交的变更。
窗口取「窗口内最老提交的父 .. HEAD」的累计 diff：并发提交混入属过度包含，
方向安全（就高不就低）。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _libs.verification_tier import FileChange  # noqa: E402

#: 空树对象（git 内建虚拟对象，任意仓库可作 diff 基线；窗口最老提交为根提交时兜底）。
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _run_git(repo: Path, args: list[str]) -> str | None:
    """git 子命令执行；失败返回 None（调用方按不可得处理）。"""
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", *args],
            capture_output=True,
            text=True,
            check=True,
            cwd=repo,
        )
    except (subprocess.CalledProcessError, OSError):
        return None
    return proc.stdout


def _parse_name_status(text: str) -> dict[str, str]:
    """name-status -z 解析：字段级 NUL 分隔，每条记录 [状态, 路径(, 新路径)]。

    A→file_added，D→file_deleted，R/C→file_renamed（取新路径），其余→modified。
    """
    events: dict[str, str] = {}
    tokens = [t for t in text.split("\0") if t]
    i = 0
    while i < len(tokens):
        status, path = tokens[i], tokens[i + 1]
        norm = path.replace("\\", "/")
        if status == "A":
            events[norm] = "file_added"
        elif status == "D":
            events[norm] = "file_deleted"
        elif status in ("R", "C") and i + 2 < len(tokens):
            events[tokens[i + 2].replace("\\", "/")] = "file_renamed"
            i += 1
        else:
            events[norm] = "modified"
        i += 2
    return events


def _parse_numstat(text: str, repo: Path) -> dict[str, float]:
    """numstat 普通输出逐行解析（`增\\t删\\t路径`）→ 路径→改写比例。

    比例分母 = 工作树文件实际行数（added 作分母会让小文件比例恒爆表——
    Red 阶段实证缺陷）；二进制文件 numstat 为 "-"，无行级比例可用，跳过。
    """
    ratios: dict[str, float] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added_s, deleted_s = parts[0], parts[1]
        path = "\t".join(parts[2:]).strip()
        if " => " in path:
            path = path.rsplit(" => ", 1)[1].strip("{}")  # rename 取新路径
        path = path.replace("\\", "/")
        try:
            added, deleted = int(added_s), int(deleted_s)
        except ValueError:
            continue
        total = 0
        try:
            total = (repo / path).read_text(encoding="utf-8", errors="ignore").count("\n")
        except OSError:
            total = 0
        ratios[path] = min((added + deleted) / max(total, added, 1), 1.0)
    return ratios


def _diff_range(repo: Path, spec: str) -> tuple[dict[str, str], dict[str, float]]:
    """一段 diff 范围的事件与比例（解析失败返回空——调用方按不可得降级）。"""
    names = _run_git(repo, ["diff", spec, "--name-status", "-z"])
    numstat = _run_git(repo, ["diff", spec, "--numstat"])
    if names is None:
        return {}, {}
    return _parse_name_status(names), _parse_numstat(numstat or "", repo)


def _collect_window(repo: Path, since: str) -> tuple[dict[str, str], dict[str, float]]:
    """任务窗口提交（since 以来）的累计 diff：窗口最老提交的父 .. HEAD。

    最老提交为根提交（无父）→ 以空树为基线；rev-list 失败 → 空窗口。
    """
    out = _run_git(repo, ["rev-list", f"--since={since}", "HEAD"])
    if out is None:
        return {}, {}
    hashes = [h for h in out.split() if h]
    if not hashes:
        return {}, {}
    oldest = hashes[-1]
    base_out = _run_git(repo, ["rev-parse", f"{oldest}^"])
    base = base_out.strip() if base_out and base_out.strip() else _EMPTY_TREE
    return _diff_range(repo, f"{base}..HEAD")


def collect_git_changes(repo: Path, *, since: str | None = None) -> tuple[list[FileChange], str | None]:
    """git 变更集：工作树 diff（+ ``since`` 给定时并入任务窗口提交累计 diff）。

    改写比例 = (删行数 + 增行数) / 工作树行数——D3 的机械口径；窗口与工作树
    同路径取比例最大值。返回 (变更列表, 错误消息)；错误非 None 时变更列表为空。
    """
    if not repo.is_dir() or not (repo / ".git").exists():
        return [], "非 git 仓库，无变更集可查"

    tree_names = _run_git(repo, ["diff", "HEAD", "--name-status", "-z"])
    if tree_names is None:
        # rev-parse 可用的仓库 diff 也可能失败（无 HEAD 的空仓等）——不可得即失败
        return [], "git 变更集获取失败（diff HEAD 不可用）"
    tree_events = _parse_name_status(tree_names)
    tree_ratios = _parse_numstat(_run_git(repo, ["diff", "HEAD", "--numstat"]) or "", repo)

    untracked_out = _run_git(repo, ["ls-files", "--others", "--exclude-standard"]) or ""
    for raw in untracked_out.splitlines():
        if raw.strip():
            tree_events.setdefault(raw.strip().replace("\\", "/"), "file_added")

    if since:
        window_events, window_ratios = _collect_window(repo, since)
        merged: dict[str, str] = dict(window_events)
        merged.update(tree_events)  # 工作树状态更新，覆盖窗口事件
        ratios: dict[str, float] = {}
        for path in set(window_ratios) | set(tree_ratios):
            ratios[path] = max(window_ratios.get(path, 0.0), tree_ratios.get(path, 0.0))
        tree_events, tree_ratios = merged, ratios

    changed = [
        FileChange(path=path, event=event, rewrite_ratio=tree_ratios.get(path, 0.0))
        for path, event in sorted(tree_events.items())
    ]
    return changed, None
