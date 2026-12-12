# @feature: FP-0.2.二 权限校验 | @ci: python-coverage
"""P0-3 task_manage 权限覆盖修复测试（TDD）。

回归安全缺口：``TaskTool`` 已有 ``_check_permission``（L1 会话隔离 / L2 父任务归属），
但 6 个高危动作入口自身未调用——纵深防御缺失：

- ``_get_task_list``：L2 无 parent_task_id 时仍可能列出他人任务（submitted_by_level 缺失的遗留任务）。
- ``_change_status``：仅校验 L1 层级，未校验会话归属——L1 可改其他会话的容器任务。
- ``_inject_to_running`` / ``_resume_from_stopped`` / ``_retry_from_terminal``：
  依赖调用方 ``_continue_task`` 的检查，自身入口无防御——若被直接调用或新增调用路径即裸奔。
- ``_batch_tasks``：逐任务委派子动作，自身入口不预检权限。

契约：上述 6 个动作入口均显式调用 ``_check_permission``，无权限 →
``INSUFFICIENT_PERMISSION``（list 动作则过滤掉越权任务）。
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

# ── 路径注入：共享根 + task 插件目录 + tasks 权威目录（0.2 平铺模块）──
# 跨插件共享类型走 SDK（agentos_plugin_sdk，pip 安装，无需注入路径）。
# task/tool.py 顶部 `from state_machine import …` / `from task_types import …`
# 解析到 tasks 平铺模块（合并权威位）；`from _root_api import …` 与 reconcile
# 桥的 `tasks` 命名空间包解析到共享根。故注入共享根 + task 插件目录 + tasks 目录。
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SHARED_ROOT = _REPO_ROOT / "plugins" / "shared"
_TASK_DIR = _SHARED_ROOT / "task"
_TASKS_DIR = _SHARED_ROOT / "tasks"
for _p in (str(_SHARED_ROOT), str(_TASK_DIR), str(_TASKS_DIR)):
    if _p in sys.path:
        sys.path.remove(_p)
    sys.path.insert(0, _p)
# 整 suite 收集时弹出先前测试缓存的可能同名平铺模块，避免 tool.py 的
# `from state_machine import …` 命中错误缓存。
# task_types/agents_types 是 tasks 插件独占模块（全仓无同名竞争者），
# 不得弹出——收集期已绑定的 TaskStatus 实例依赖其驻留，重载会复制枚举类。
for _m in (
    "service",
    "state_machine",
):
    sys.modules.pop(_m, None)

# ── 显式路径绑定 task/tool.py（TaskTool = task_manage 工具实现）──
# C4/三插件合并后裸名 `tool` 有两份同名件（task/tool.py 与 tasks/tool.py），
# 裸 import 按 sys.path 序命中 tasks 件（无 TaskTool，集合期 AttributeError
# 实锤）。与 plugins/shared/task/test_task_tool_gaps.py 同款（fb4dd154c 先例）：
# importlib 按显式路径载入本插件 tool.py，唯一模块名占位——不占裸名 `tool`
# 槽位，跑序无关。
import importlib.util  # noqa: E402

_task_tool_spec = importlib.util.spec_from_file_location(
    "task_manage_tool_p0_test", _TASK_DIR / "tool.py"
)
assert _task_tool_spec is not None, "Cannot load task/tool.py"
assert _task_tool_spec.loader is not None, "Cannot load task/tool.py"
task_tool = importlib.util.module_from_spec(_task_tool_spec)
sys.modules["task_manage_tool_p0_test"] = task_tool
_task_tool_spec.loader.exec_module(task_tool)

TaskTool = task_tool.TaskTool
TaskModel = task_tool.TaskModel
TaskStatus = task_tool.TaskStatus


def _make_service() -> MagicMock:
    """构造 TaskService mock（get_task/list_all/force_transition 等）。"""
    svc = MagicMock()
    svc.get_task.return_value = None
    svc.list_all = AsyncMock(return_value=[])
    svc.force_transition = AsyncMock()
    svc.save_task = AsyncMock()
    svc.resume_task = AsyncMock()
    svc.pause_task = AsyncMock()
    svc.delete_task = AsyncMock()
    svc.list_subtasks.return_value = []
    return svc


def _make_tool() -> TaskTool:
    """构造 TaskTool，注入 mock 服务并屏蔽 execution_record_storage（避免触达 infrastructure）。"""
    t = TaskTool()
    t._task_service = _make_service()
    # list 路径会调 _get_latest_activity → _get_execution_record_storage；屏蔽之返回 None
    t._get_execution_record_storage = lambda: None  # type: ignore[method-assign]
    return t


def _task(
    *,
    tid: str = "t1",
    status: TaskStatus = TaskStatus.RUNNING,
    session_id: str | None = "session-other",
    submitted_by_level: int | None = None,
    task_scope: str | None = None,
    parent_task_id: str | None = None,
    pipeline_run_id: str | None = None,
) -> TaskModel:
    """构造 TaskModel fixture。"""
    md: dict = {}
    if session_id is not None:
        md["session_id"] = session_id
    if submitted_by_level is not None:
        md["submitted_by_level"] = submitted_by_level
    if task_scope is not None:
        md["task_scope"] = task_scope
    return TaskModel(
        id=tid,
        title="t",
        status=status,
        metadata=md,
        parent_task_id=parent_task_id,
        pipeline_run_id=pipeline_run_id,
    )


# ═══════════════════════════════════════════════════════════
# 1. _change_status：L1 跨会话改容器任务 → 拒绝
# ═══════════════════════════════════════════════════════════





# ═══════════════════════════════════════════════════════════
# 2. _get_task_list：L2 无 parent_task_id → 过滤掉遗留任务
# ═══════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_get_task_list_filters_unauthorized_for_l2() -> None:
    """_get_task_list：L2 无 parent_task_id 时，遗留任务（submitted_by_level 缺失）应被过滤。

    RED：现有 L2 过滤仅在传 pipeline_id/parent_task_id 时剔除；遗留任务混入列表。
    GREEN：补 _check_permission → 遗留任务被拒，列表为空。
    """
    tool = _make_tool()
    legacy = _task(tid="legacy-1", status=TaskStatus.COMPLETED, submitted_by_level=None)
    tool._task_service.list_all = AsyncMock(return_value=[legacy])

    result = await tool._get_task_list({}, parent_agent_level=2)

    assert result.success
    rows = result.output["d"]
    assert rows == [], f"L2 无 parent_task_id 不应看到他人遗留任务，实际={rows}"


# ═══════════════════════════════════════════════════════════
# 3-5. continue 三子动作：直接调用、跨会话 → 拒绝（纵深防御）
# ═══════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_inject_to_running_denied_cross_session() -> None:
    """_inject_to_running：直接调用 + 跨会话 → INSUFFICIENT_PERMISSION（不触达 emit）。"""
    tool = _make_tool()
    task = _task(status=TaskStatus.RUNNING, session_id="session-other")

    result = await tool._inject_to_running(
        task, "do something", 1, {"session_id": "session-mine"}
    )

    assert not result.success
    assert result.error_code == "INSUFFICIENT_PERMISSION"


@pytest.mark.asyncio
async def test_resume_from_stopped_denied_cross_session() -> None:
    """_resume_from_stopped：直接调用 + 跨会话 → INSUFFICIENT_PERMISSION（不触达 resume_task）。"""
    tool = _make_tool()
    task = _task(status=TaskStatus.STOPPED, session_id="session-other")

    result = await tool._resume_from_stopped(
        task, "", tool._task_service, 1, {"session_id": "session-mine"}
    )

    assert not result.success
    assert result.error_code == "INSUFFICIENT_PERMISSION"
    tool._task_service.resume_task.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_from_terminal_denied_cross_session() -> None:
    """_retry_from_terminal：直接调用 + 跨会话 → INSUFFICIENT_PERMISSION（不触达 force_transition）。"""
    tool = _make_tool()
    task = _task(status=TaskStatus.FAILED, session_id="session-other")

    result = await tool._retry_from_terminal(
        task, "", tool._task_service, 1, {"session_id": "session-mine"}
    )

    assert not result.success
    assert result.error_code == "INSUFFICIENT_PERMISSION"
    tool._task_service.force_transition.assert_not_awaited()


# ═══════════════════════════════════════════════════════════
# 6. _batch_tasks：越权任务在入口预检即拒绝，不委派子动作
# ═══════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_batch_tasks_prechecks_permission_and_skips_dispatch() -> None:
    """_batch_tasks：越权任务在自身入口预检被拒，子动作（_continue_task）不被调用。

    RED：_batch_tasks 直接委派 _continue_task（其内部才检查）→ _continue_task 被调用。
    GREEN：_batch_tasks 入口先 _check_permission 预检 → 越权任务短路，不委派。
    """
    tool = _make_tool()
    tool._task_service.get_task.return_value = _task(
        status=TaskStatus.RUNNING, session_id="session-other"
    )
    # 监视子动作是否被委派
    tool._continue_task = AsyncMock(  # type: ignore[method-assign]
        return_value=task_tool.create_success_result({"task_id": "t1"})
    )

    result = await tool._batch_tasks(
        {"action": "continue", "task_ids": ["t1"], "session_id": "session-mine"},
        parent_agent_level=1,
    )

    assert result.success  # 批量本身成功（逐任务结果汇总）
    rows = result.output["results"]
    assert rows[0]["success"] is False
    assert "INSUFFICIENT_PERMISSION" in rows[0]["error"]
    # 关键：越权任务不应触达 _continue_task
    tool._continue_task.assert_not_awaited()


# ═══════════════════════════════════════════════════════════
# 回归：合法权限不破坏（L1 操作自己会话的任务仍可继续）
# ═══════════════════════════════════════════════════════════


# ── 读路径运行期对账（丢事件治愈：_reconcile_runtime_divergences 桥接）──
#
# 盲区：事件随写（主路径）与启动对账（兜底）之间的运行期窗口——订阅处理器
# 能力句柄缺席丢事件、插件热重载窗口、总线故障。get/list 读取即治愈
# （判据单源 = tasks 插件 reconcile.runtime_heal_plan，本文件断桥接执行面：
# state_writer 落补随写 + 行内投影就地回写）。


def _diverged_row() -> dict:
    return {
        "pipeline_id": "p-heal",
        "task.id": "p-heal",
        "task.goal": "写周报",
        "task.status": "running",
        "lineage.origin.kind": "root",
        "run_status": "failed",
        "run_stop_reason": "llm_fail_loop",
        "run_ended_at": "2026-11-21T18:33:17+00:00",
    }


@pytest.mark.asyncio
async def test_reconcile_runtime_heals_failed_divergence_and_mutates_row():
    """投影未决 × 簿记 failed → writer 落补随写（死因透传）+ 行内投影就地
    回写（本次读取即见真值）；在飞行不触碰。"""
    diverged = _diverged_row()
    inflight = {
        "pipeline_id": "p-live",
        "task.id": "p-live",
        "task.goal": "写周报",
        "task.status": "running",
        "lineage.origin.kind": "root",
        "run_status": "running",
    }
    writes: list[tuple[str, dict]] = []

    async def _writer(pipeline_id, fields):
        writes.append((pipeline_id, fields))
        return {"status": "updated"}

    task_tool.set_state_writer(_writer)
    try:
        t = _make_tool()
        await t._reconcile_runtime_divergences([diverged, inflight])
    finally:
        task_tool.set_state_writer(None)

    assert writes == [
        (
            "p-heal",
            {
                "task.status": "failed",
                "task.failure_class": "run_stopped",
                "task.failure_reason": "运行终止（LLM 连续同类失败循环）",
                "task.ended_at": "2026-11-21T18:33:17+00:00",
            },
        ),
    ], "分歧行必须经 state_writer 落补随写（带死因引用）"
    assert diverged["task.status"] == "failed", "行内投影就地回写"
    assert inflight["task.status"] == "running", "在飞行（真最新 run）不触碰"


@pytest.mark.asyncio
async def test_reconcile_runtime_writer_absent_degrades_silently():
    """写面桥未注入 → 静默跳过（对账是读面增益，不阻断读取、不抛）。"""
    task_tool.set_state_writer(None)
    t = _make_tool()
    row = _diverged_row()
    await t._reconcile_runtime_divergences([row])
    assert row["task.status"] == "running", "无写面桥不治愈、不回写"


@pytest.mark.asyncio
async def test_list_tasks_from_state_heals_before_projection():
    """list 读路径挂账：取行后先治愈再投影——本次读取直接返回治愈后状态。"""
    writes: list[tuple[str, dict]] = []

    async def _writer(pipeline_id, fields):
        writes.append((pipeline_id, fields))
        return {"status": "updated"}

    task_tool.set_state_writer(_writer)
    task_tool.set_state_reader(lambda: [_diverged_row()])
    t = _make_tool()
    try:
        tasks = await t._list_tasks_from_state()
    finally:
        task_tool.set_state_reader(None)
        task_tool.set_state_writer(None)

    assert writes, "list 读路径必须先治愈（丢事件分歧不等内核重启）"
    assert len(tasks) == 1
    assert tasks[0].status == TaskStatus.FAILED, "投影消费治愈后的行内投影"


@pytest.mark.asyncio
async def test_get_task_from_state_heals_before_lookup():
    """get 读路径挂账：取行后先治愈再按 id 查行——单任务详情同刀。"""
    writes: list[tuple[str, dict]] = []

    async def _writer(pipeline_id, fields):
        writes.append((pipeline_id, fields))
        return {"status": "updated"}

    task_tool.set_state_writer(_writer)
    task_tool.set_state_reader(lambda: [_diverged_row()])
    t = _make_tool()
    try:
        task = await t._get_task_from_state("p-heal")
    finally:
        task_tool.set_state_reader(None)
        task_tool.set_state_writer(None)

    assert writes, "get 读路径必须先治愈（丢事件分歧不等内核重启）"
    assert task is not None
    assert task.status == TaskStatus.FAILED, "详情消费治愈后的行内投影"


@pytest.mark.asyncio
async def test_reconcile_runtime_bridge_import_failure_degrades(monkeypatch):
    """桥导入失败（tasks 命名空间包不可达，播种独立副本形态）→ 静默跳过，
    读取不受影响、行不回写。"""
    import sys
    import types

    writes: list[tuple[str, dict]] = []

    async def _writer(pipeline_id, fields):
        writes.append((pipeline_id, fields))
        return {"status": "updated"}

    task_tool.set_state_writer(_writer)
    # 毒化 tasks 包与子模块缓存（整 suite 下 tasks.reconcile 可能已被先前
    # 用例缓存，from-import 命中的是 sys.modules["tasks.reconcile"] 直取）：
    # from tasks.reconcile import ... 即 ImportError/AttributeError
    monkeypatch.setitem(sys.modules, "tasks", types.SimpleNamespace())
    monkeypatch.setitem(sys.modules, "tasks.reconcile", types.SimpleNamespace())
    t = _make_tool()
    row = _diverged_row()
    try:
        await t._reconcile_runtime_divergences([row])
    finally:
        task_tool.set_state_writer(None)
    assert writes == [], "桥不可达零写面"
    assert row["task.status"] == "running", "桥不可达不回写"


@pytest.mark.asyncio
async def test_reconcile_runtime_plan_row_exception_skips_row_only(monkeypatch):
    """单行计划异常 → 只跳过该行，不牵连整批（后续分歧行照常治愈）。"""
    from tasks import reconcile as rec

    writes: list[tuple[str, dict]] = []

    async def _writer(pipeline_id, fields):
        writes.append((pipeline_id, fields))
        return {"status": "updated"}

    calls = {"n": 0}
    orig = rec.runtime_heal_plan

    def flaky(row):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("plan boom")
        return orig(row)

    monkeypatch.setattr(rec, "runtime_heal_plan", flaky)
    task_tool.set_state_writer(_writer)
    t = _make_tool()
    first = _diverged_row()
    second = _diverged_row()
    second["pipeline_id"] = "p-heal-2"
    second["task.id"] = "p-heal-2"
    try:
        await t._reconcile_runtime_divergences([first, second])
    finally:
        task_tool.set_state_writer(None)
        monkeypatch.setattr(rec, "runtime_heal_plan", orig)
    assert calls["n"] == 2, "两行都进了计划面"
    assert [w[0] for w in writes] == ["p-heal-2"], "首行异常跳过，次行照常治愈"
    assert first["task.status"] == "running", "异常行不回写"


@pytest.mark.asyncio
async def test_reconcile_runtime_writer_failure_skips_row_only():
    """写失败 → 留痕跳过该行（不回写），不抛、不阻断。"""
    writes: list[tuple[str, dict]] = []

    async def _writer(pipeline_id, fields):
        if pipeline_id == "p-heal":
            raise RuntimeError("state write down")
        writes.append((pipeline_id, fields))
        return {"status": "updated"}

    task_tool.set_state_writer(_writer)
    t = _make_tool()
    first = _diverged_row()
    second = _diverged_row()
    second["pipeline_id"] = "p-heal-2"
    second["task.id"] = "p-heal-2"
    try:
        await t._reconcile_runtime_divergences([first, second])
    finally:
        task_tool.set_state_writer(None)
    assert [w[0] for w in writes] == ["p-heal-2"], "失败行跳过，次行照常"
    assert first["task.status"] == "running", "写失败行不回写（下次读取重试）"
    assert second["task.status"] == "failed"
