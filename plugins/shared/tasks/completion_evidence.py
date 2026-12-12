"""完赛前置证据校验（双轨：文件面 / commit 面，完赛单漏斗）。

自 tool.py 按职责拆出：声明读取、文件面逐项核对、commit 面取证、拒绝回执与
拒绝结果形态。调用方 = tool.TaskEvaluateTool._check_completion_evidence；tool
模块裸名再导出本模块符号（tests 经 tool 模块属性取用与替换）。
"""

import logging
import os
import subprocess
from datetime import datetime
from typing import Any, NamedTuple

from agentos_plugin_sdk import ToolExecutionResult, create_success_result

logger = logging.getLogger(__name__)

# ── 完赛前置证据校验（双轨：文件面 / commit 面，完赛单漏斗）──────────────────
# 双轨判据（ADR 2026-11-11-evidence-gate-dual-track）：
# - 豁免轨：任务声明 acceptance_criteria.files（task_submit 白话字段，存储为
#   ``file_check::<路径>`` 实例键或字面 files 键）且工作空间非 worktree 模式
#   → 文件面替代 commit 面：清单取 required_files 与 acceptance files 并集
#   （都声明都查），逐一核对存在 + mtime 晚于任务创建基线，commit 面整体
#   跳过（零 git 探测）。动因：无 bash 命令工具的 agent（novel/research/
#   orchestrator 家族）执行不了 git commit，commit 面恒查 = 结构性死锁。
# - 既有轨：未声明 acceptance files，或 worktree 挂靠项目任务（交付语义 =
#   commit 后合并回项目仓库）→ 原闸不变：声明 required_files → 文件面 +
#   commit 面 AND 双闸；未声明 → 只查 commit 面（用户裁定 2026-11-04：无
#   git 记录的任务不落 completed，回执要求 agent 先提交）。
# 取证环境不完整如实降级（warning 留痕，不因环境差异误杀合法完赛）：工作
# 空间坐标不可得 / 基线缺失或不可解析 / 工作空间非 git 仓 / git 不可用或
# 超时（豁免轨只用文件面，无 git 降级形态）。
_REQUIRED_FILES_META_KEY = "required_files"
_EVIDENCE_GIT_TIMEOUT = 30  # git 取证命令超时（秒），对齐 worktree_merge._GIT_TIMEOUT
_ACCEPTANCE_FILES_FLAT_KEY = "files"
_FILE_CHECK_DEFINITION_ID = "file_check"
_FILE_CHECK_INSTANCE_SEP = "::"


def _required_files_declared(metadata: dict[str, Any] | None) -> list[str]:
    """读任务 metadata 的 required_files 声明（相对路径清单）。

    未声明/非列表/空清单 → []（无文件面要求；commit 面判据不受此声明影响，
    由完赛证据校验统一持有）。
    """
    if not isinstance(metadata, dict):
        return []
    raw = metadata.get(_REQUIRED_FILES_META_KEY)
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw]


def _resolve_task_placeholder(path: str, task_id: str) -> str:
    """验收路径 ``{{task_id}}`` → 真实任务 ID（评估实查前唯一替换通道）。

    派发时 task_id 未出生，任务书验收路径按契约写模板 ``{{task_id}}_<后缀>``
    （提交期双花括号白名单放行）；评估实查前统一替换，杜绝按字面路径验收
    （实测 1a42e85aaa47：agent 被迫落字面名文件才能过闸）。只做精确子串
    替换——``{{workspace}}``/``{{state:...}}``/单花 ``{title}`` 等其他占位符
    原样保留，不与值面替换（_inject_workspace_and_placeholders）混流。
    """
    return path.replace("{{task_id}}", str(task_id))


def _acceptance_files_declared(acceptance_criteria: Any) -> list[str]:
    """读任务 acceptance_criteria 的 files 声明（相对路径清单，豁免轨触发器）。

    双形态同源（同一 files 字段信号的存储两面，task_submit 白话展开契约）：
    - 展开形态（主管道实际存储）：files 展开为 ``file_check::<路径>`` 实例键，
      实例后缀即声明路径；
    - 原始形态（直构 metadata 的任务/测试）：字面 ``files`` 键字符串数组。
    非 dict/未声明/空清单 → []（不豁免）。裸 ``file_check`` 指标键（指标名
    dict 形态提交，无实例后缀）不属 files 字段信号，不计入——豁免触发只认
    显式 files 声明，不做启发式扩面（ADR 2026-11-11 被否方案 3）。
    """
    if not isinstance(acceptance_criteria, dict):
        return []
    declared: list[str] = []
    raw = acceptance_criteria.get(_ACCEPTANCE_FILES_FLAT_KEY)
    if isinstance(raw, list):
        declared.extend(str(item) for item in raw)
    for key in acceptance_criteria:
        if not isinstance(key, str) or _FILE_CHECK_INSTANCE_SEP not in key:
            continue
        definition_id, _, instance_path = key.partition(_FILE_CHECK_INSTANCE_SEP)
        if definition_id == _FILE_CHECK_DEFINITION_ID and instance_path.strip():
            declared.append(instance_path)
    return declared


def _is_worktree_workspace(ws_meta: dict[str, Any]) -> bool:
    """worktree 边界判定（豁免轨硬边界）：mode == "worktree" 不豁免 commit 面。

    假设：state 无独立 workspace_mode 键——工作空间模式单源在
    ``task.ws_meta.mode``（出生写面 workspace_lifecycle，取值
    plain/shared/worktree），本判定与合并门控对同一字段的读法一致
    （mode != "worktree" 即不合并）。mode 键缺失按非 worktree（独立任务）
    保守代理——与设计裁定的「project_id 缺省=独立任务」同口径。
    升级触发：worktree 判定键位/取值改名，或新增第四种挂靠项目工作空间模式
    时，本判定与合并门控须同刀更新。
    """
    return str(ws_meta.get("mode") or "") == "worktree"


def _parse_created_at_epoch(created_at: Any) -> float | None:
    """任务创建基线解析（ISO 文本 → epoch 秒，两判定面共用）。

    空文本/不可解析 → None（调用方按基线缺失降级，不用猜测基线拒任务）。
    naive 文本按本地时区换算——与文件 st_mtime 同机同源，统一 epoch 对比。
    """
    text = str(created_at or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.timestamp()


def _collect_required_files_violations(
    workspace: str,
    required_files: list[str],
    baseline: float,
) -> list[str]:
    """文件面逐项核对，返回违规明细行（空 = 文件证据齐备）。

    每个声明项判定：存在性（isfile）+ 新鲜度（st_mtime 严格晚于基线，恰等
    按过期计）。解析后越出工作空间的声明项按缺失计（回执注明，fail-closed）。
    """
    violations: list[str] = []
    ws_abs = os.path.abspath(workspace)
    baseline_text = datetime.fromtimestamp(baseline).isoformat(timespec="seconds")
    for rel in required_files:
        rel_text = rel.strip()
        if not rel_text:
            violations.append("- <空路径>: required_files 含空白条目")
            continue
        full = os.path.abspath(os.path.join(ws_abs, rel_text))
        if full != ws_abs and not full.startswith(ws_abs + os.sep):
            violations.append(f"- {rel_text}: 路径越出工作空间，按缺失计")
            continue
        if not os.path.isfile(full):
            violations.append(f"- {rel_text}: 文件不存在")
            continue
        mtime = os.path.getmtime(full)
        if mtime <= baseline:
            mtime_text = datetime.fromtimestamp(mtime).isoformat(timespec="seconds")
            violations.append(f"- {rel_text}: 过期（修改时间 {mtime_text} 未晚于任务创建基线 {baseline_text}）")
    return violations


class _CommitEvidence(NamedTuple):
    """commit 面取证结果（单次探测，文件面/commit 面共享）。

    degrade_reason 为空 = 取证可用（has_new_commit 可信）；非空 = 取证环境
    不可用（非 git 仓 / git 不可用或超时），调用方放行并如实留痕。
    """

    has_new_commit: bool
    degrade_reason: str


def _git_failure_reason(exc: BaseException) -> str:
    """git 进程边界异常 → 降级原因串（超时/未安装/其他 OS 错误，如实留痕）。"""
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"超时（{exc.__class__.__name__}）"
    if isinstance(exc, FileNotFoundError):
        return "git 不可用（FileNotFoundError：未安装或不可执行）"
    return f"git 不可用（{exc.__class__.__name__}）"


def _path_key(path: str) -> str:
    """路径比较键（realpath + normcase：Windows 盘符/大小写/短路径差异归一）。"""
    return os.path.normcase(os.path.realpath(path))


def _git_stdout(args: list[str], workspace: str) -> subprocess.CompletedProcess[str]:
    """跑一条只读取证 git 命令（统一超时/解码口径，结果交调用方判定）。"""
    return subprocess.run(
        ["git", "-C", workspace, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_EVIDENCE_GIT_TIMEOUT,
        check=False,
    )


def probe_commit_evidence(
    workspace: str,
    since_text: str,
    *,
    repo_root_anchor: Any,
) -> _CommitEvidence:
    """commit 面取证（同步，经线程池调用）：仓库可用性 + 基线后新 commit。

    ``repo_root_anchor`` = 多会话共享仓根锚（调用方解析后传入；None = 锚不可得，
    该形态不判共享仓根降级）。

    ``git rev-parse --is-inside-work-tree`` 判仓（非 git 仓 → 不可用 + 原因）；
    ``git log --since=<基线> --oneline -- .``（限本工作空间子树）非空判新
    commit。仓已判活后 log 退码非零（空仓无提交）按无新 commit 计——证据
    不成立，补 commit 即自愈，不属取证环境差异；git 进程异常（未安装/超时等）
    按不可用返回原因串（调用方放行并如实留痕，不因取证环境差异阻塞任务）。

    归属性判定（ADR 2026-11-04-l0-gate-scope-and-eval-git-evidence 决策 3：
    只检查「可归属的隔离/worktree 工作空间」，不检查非 git 工作空间与多会话
    共享仓根）——两类不可归属形态一律降级跳过并在日志/回执面留痕：
    - 工作空间是某仓根的子目录（dev ``.ai_workspaces/<task_id>`` 形态）：
      ``rev-parse --show-toplevel`` ≠ 工作空间本身；该仓的提交来自多任务/
      多会话，归不到单个任务；
    - 工作空间恰是仓库锚根（用户/多会话共享的主仓）：提交无法区分归属。
    """
    try:
        probe = _git_stdout(["rev-parse", "--is-inside-work-tree"], workspace)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        return _CommitEvidence(has_new_commit=False, degrade_reason=f"git 取证失败：{_git_failure_reason(exc)}")
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        stderr_lines = (probe.stderr or "").strip().splitlines()
        detail = f"：{stderr_lines[-1]}" if stderr_lines else ""
        return _CommitEvidence(
            has_new_commit=False,
            degrade_reason=f"工作空间非 git 仓（rev-parse rc={probe.returncode}{detail}）",
        )
    try:
        top = _git_stdout(["rev-parse", "--show-toplevel"], workspace)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        return _CommitEvidence(has_new_commit=False, degrade_reason=f"git 取证失败：{_git_failure_reason(exc)}")
    toplevel = (top.stdout or "").strip()
    if top.returncode != 0 or not toplevel:
        return _CommitEvidence(
            has_new_commit=False,
            degrade_reason=f"git 取证失败：rev-parse --show-toplevel 无结果（rc={top.returncode}）",
        )
    if _path_key(toplevel) != _path_key(workspace):
        return _CommitEvidence(
            has_new_commit=False,
            degrade_reason=(
                f"工作空间为共享仓根子目录（toplevel={toplevel}），commit 不可归属到单个任务（ADR 2026-11-04 决策 3）"
            ),
        )
    anchor = repo_root_anchor
    if anchor is not None and _path_key(str(anchor)) == _path_key(workspace):
        return _CommitEvidence(
            has_new_commit=False,
            degrade_reason=("工作空间为多会话共享仓根，commit 不可归属到单个任务（ADR 2026-11-04 决策 3）"),
        )
    try:
        log = _git_stdout(["log", f"--since={since_text}", "--oneline", "--", "."], workspace)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        return _CommitEvidence(has_new_commit=False, degrade_reason=f"git log 取证失败：{_git_failure_reason(exc)}")
    return _CommitEvidence(
        has_new_commit=log.returncode == 0 and bool(log.stdout.strip()),
        degrade_reason="",
    )


def _build_required_files_receipt(task_id: str, violations: list[str], baseline_text: str) -> str:
    """评估拒绝回执（required_files 双闸证据不足）——文案单点产出。"""
    lines = [
        f"评估不通过：任务 {task_id} 交付证据不足，先补齐以下证据再完赛：",
        *violations,
        f"判定基线：文件须存在于工作空间且修改时间晚于任务创建时间（{baseline_text}），"
        "且工作空间存在该基线之后的新 commit。",
    ]
    return "\n".join(lines)


def _build_acceptance_files_receipt(task_id: str, violations: list[str], baseline_text: str) -> str:
    """评估拒绝回执（豁免轨文件面证据不足）——文案单点产出。

    回执只给文件面补救路径，不得出现「先 git 提交/commit」类指令：豁免轨的
    执行者多为无 bash 命令工具的 agent，提交指令对其不可执行（结构性死锁的
    回执面教训，ADR 2026-11-11-evidence-gate-dual-track）。
    """
    lines = [
        f"评估不通过：任务 {task_id} 交付证据不足，先补齐以下证据再完赛：",
        *violations,
        f"判定基线：本任务按验收文件证据完赛（文件面即交付证据，无需版本库提交），"
        f"交付文件须存在于工作空间且修改时间晚于任务创建时间（{baseline_text}）。",
    ]
    return "\n".join(lines)


def _build_commit_evidence_receipt(task_id: str, baseline_text: str) -> str:
    """评估拒绝回执（未声明 required_files 的 commit 面证据不足）——文案单点产出。"""
    return "\n".join(
        [
            f"评估不通过：任务 {task_id} 交付未落库，commit 后再完赛：",
            "- 请先 git 提交：工作空间在任务创建基线之后没有新 commit（未提交的改动不算交付证据）",
            f"判定基线：工作空间须存在晚于任务创建时间（{baseline_text}）的新 commit。",
        ]
    )


def _reject_incomplete_delivery(task_id: str, receipt: str, *, metric_id: str, detail: str) -> ToolExecutionResult:
    """交付证据不足拒绝结果（result=retry，任务不落 completed）——形态单点产出。"""
    logger.info(
        "[TaskEvaluate] 完赛交付证据不足，拒绝完赛 | task=%s | 面=%s | %s",
        task_id,
        metric_id,
        detail,
    )
    return create_success_result(
        data={
            "task_id": task_id,
            "overall_passed": False,
            "summary": receipt,
            "metrics": [{"metric_id": metric_id, "passed": False, "message": receipt}],
        },
        metadata={
            "action": "auto_complete",
            "result": "retry",
            "message": receipt,
        },
    )
