#!/usr/bin/env python3
"""Task Service MCP 服务端——纯接口适配层。

tasks 域逻辑承载于 service.py（组合 _task_crud/_task_state/_task_cleanup
混入）与 http_api（/ext/task_service/** HTTP 面）；本文件只做接口适配，
把两者经 MCP SDK 暴露为工具与 http.handle 端点。
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

from agentos_plugin_sdk.bootstrap import bootstrap_plugin

# 共享层自举（plugins/shared/ —— project_registry / state_fields 等共享裸模块所在）。
_paths = bootstrap_plugin(__file__)  # 插件目录 + plugins/shared 根入 sys.path

# 组根（system/）自持注入：`tasks.service` 限定导入（下方 TaskService，与
# service_access 的 M3 防误解析契约同源）的解析前提——组根不随 bootstrap
# 注入（ADR 2026-09-08-plugin-bootstrap-sink 决策 1），需用方显式注入
# （workspace/server.py 同款）。
if _paths.group_root not in sys.path:
    sys.path.insert(0, _paths.group_root)

# tasks/projects 域 HTTP 面自持。
# http_api 内部懒 import server.plugin 取能力句柄，此处顶层 import 无环。
import events as task_events  # noqa: E402,PLC0415
import http_api  # noqa: E402,PLC0415

# 启动期对账（run 簿记 × 任务投影分歧）：顶层 import——能力句柄实参经本模块
# 字面量取值（pipeline-state/service-registry/event-bus），模块函数随装载被
# 静态分析可达（函数内 import 会让句柄来源不可归约）。
import reconcile  # noqa: E402,PLC0415

# 提交面实现（三插件合并：原 task_submit/tool.py → submit_tool.py 承载
# TaskSubmitTool，任务书派发/验收指标装配职责迁入，工具名 task_submit 不变）。
import submit_tool  # noqa: E402,PLC0415

# 判定面实现（三插件合并：原 task_reminder/plugin.py → task_reminder_impl.py）。
import task_reminder_impl as reminder_impl  # noqa: E402,PLC0415

# 评估工具实现（task_evaluate 职责迁入，插件本体退役）：exec 期绑定本插件
# tool 模块——不得改为运行期 `from tool import …`（合宿静息态裸名槽位是
# 其他成员的同名模块，运行期 import 会解析错位）。
import tool as tool_mod  # noqa: E402,PLC0415 — 评估工具实现（task_evaluate 职责迁入）
import verdict as verdict_plane  # noqa: E402,PLC0415 — 判定面裁决模块（装配期注入管理面）
from task_types import TaskStatus  # noqa: E402
from tasks.service import TaskService  # noqa: E402

from agentos_plugin_sdk import AgentOSPlugin  # noqa: E402
from agentos_plugin_sdk.capability import FrontendEmitter  # noqa: E402

logger = logging.getLogger(__name__)
plugin = AgentOSPlugin("task_service")

# 能力句柄正门注入：http_api._capability 在合宿模式下取不到 __main__.plugin
# （合宿 __main__ 是 host.py，无 plugin 全局），经此注入成员实例；
# 独占模式下两路径指向同一对象，行为不变。
http_api.set_plugin_instance(plugin)

_service: TaskService | None = None
# 排空自动恢复的后台调度句柄（强引用防 GC；unload 时取消）
_auto_resume_task: asyncio.Task[None] | None = None
# 装载后延迟：内核 boot 期 pipeline-executor/能力面仍在装配，任务插件可能
# 先于执行器装载——留 15s 让 resume_pipeline 通道就绪再读面恢复。
_AUTO_RESUME_START_DELAY_SECS = 15


def _schedule_drain_auto_resume() -> None:
    """装载对账之后调度一次排空任务自动恢复（2026-11-11 用户裁定）。

    只在装载时调度；热重载二次 on_load 已有在飞调度则不重复建。恢复对象
    判别全部在 :func:`http_api.auto_resume_drained_tasks`（run 仍 suspended
    + 排空归因 + 任务管道身份门），本函数只负责延迟与异常隔离。
    """
    global _auto_resume_task
    if _auto_resume_task is not None and not _auto_resume_task.done():
        return

    async def _run() -> None:
        await asyncio.sleep(_AUTO_RESUME_START_DELAY_SECS)
        try:
            resumed = await http_api.auto_resume_drained_tasks()
        except Exception as exc:  # noqa: BLE001 — 自愈兜底，不阻断任务服务
            logger.warning("[task_service] 排空任务自动恢复异常（不阻断服务） | err=%s", exc)
            return
        if resumed:
            logger.info(
                "[task_service] 排空任务自动恢复完成 | count=%d | ids=%s",
                len(resumed),
                ",".join(str(r.get("pipeline_id") or "") for r in resumed),
            )

    _auto_resume_task = asyncio.create_task(_run())


def _get_service() -> TaskService:
    """获取全局 TaskService 实例，未初始化时抛出 RuntimeError。"""
    if _service is None:
        raise RuntimeError("TaskService not initialized. Was on_load called?")
    return _service


@plugin.on_domain_event
async def _on_domain_event(params: dict) -> None:
    """任务域事件入口：run.started 复位 + run 终态派生 task_completed/task_failed。

    判定与发射语义见 events.py（ADR 2026-08-28 事件下沉——任务域裁决词汇
    归本插件，内核只发 run.*）。
    """
    event_name = str(params.get("event") or "")
    if event_name == "run.started":
        # 新 run 启动复位：任务激活时历史终态残留（failed 等）复位 running。
        # 缺此复位，stop_check 聚合读面会把刚启动的新 run 立即判死（failed
        # 任务被自己的历史终态锁死，无法重新运行）。复位语义见
        # events.handle_run_started_event（用户侧终态豁免）。
        try:
            state_cap = plugin.get_capability("pipeline-state")
        except (KeyError, AttributeError):
            logger.warning("[task_service] 能力句柄缺席，跳过新 run 启动复位")
            return
        await task_events.handle_run_started_event(params, state_cap)
        return
    if event_name == "run.cancelled":
        # 停止终态随写（谁终态谁随写）：内核 run.cancelled（用户停止/任务
        # 取消/删除署名，事件名属内核 run 域词汇原样）→ 自身投影 + 父管道
        # owned 镜像同批随写 stopped（ADR 2026-10-30 词汇收敛：cancelled
        # 任务域退役，用户停止 = stopped）。与 API 停止路径
        # （http_api._write_cancel_terminal）同语义——停止面只写自身投影时，
        # 父会话视角的 owned 镜像仍停在 running。
        pipeline_id = str(params.get("pipeline_id") or "")
        if not pipeline_id:
            return
        try:
            plugin.get_capability("pipeline-state")
        except (KeyError, AttributeError):
            logger.warning("[task_service] 能力句柄缺席，跳过取消终态随写")
            return
        await http_api.follow_write_cancel_terminal(pipeline_id)
        # 用户停止 → 解除硬超时兜底（墙钟只为收场无人裁决的任务，用户已裁决
        # 即不再倒计时；f9e86ac54f7c 设计 §2.6 cancel 面）。
        try:
            await task_events.cancel_task_hard_timeout(pipeline_id)
        except Exception:
            logger.warning(
                "[task_service] 硬超时兜底解除失败（不阻断停止随写）| pipeline=%s",
                pipeline_id,
                exc_info=True,
            )
        return
    if event_name not in ("run.completed", "run.failed"):
        return
    try:
        state_cap = plugin.get_capability("pipeline-state")
        bus_cap = plugin.get_capability("event-bus")
    except (KeyError, AttributeError):
        logger.warning("[task_service] 能力句柄缺席，跳过任务域事件派生")
        return
    # WS 腿（P-19/U-1）：task_completed 经 frontend.emit 推前端；能力缺席
    # （旧内核）降级 None——只走域总线不推前端。
    frontend_emitter = FrontendEmitter.from_plugin(plugin)
    emitted = await task_events.handle_run_terminal_event(
        event_name, params, state_cap, bus_cap, frontend_emitter
    )
    if emitted:
        # 真终态派生（completed/failed）→ 解除硬超时兜底（f9e86ac54f7c 设计
        # §2.6 cancel 面）；0 派生（挂起等未决态）不解除——父任务还在等子
        # 任务收账，总墙钟继续走。
        await task_events.cancel_task_hard_timeout(
            str(params.get("pipeline_id") or "")
        )


@plugin.on_load
async def _on_load(params: dict[str, Any]) -> None:
    """Initialize task service on load."""
    _setup_eval_executor()
    # 提交面注入（原 task_submit/server.py on_load 语义迁入）：
    # chat.send_message 派发器（提交成功后创建任务执行管道）、state 读面、
    # agent_manager.agent.get 跨插件查询。能力句柄懒解析。

    async def _send(params: dict[str, Any]) -> dict[str, Any]:
        handle = plugin.get_capability("chat")
        return await handle.call("send_message", params)

    submit_tool.set_chat_sender(_send)

    async def _submit_read_state_rows() -> list[dict[str, Any]]:
        handle = plugin.get_capability("pipeline-state")
        rows = await handle.call("list", {})
        return rows if isinstance(rows, list) else []

    async def _submit_read_state_rows_point(
        pipeline_ids: list[str], keys: list[str]
    ) -> list[dict[str, Any]]:
        handle = plugin.get_capability("pipeline-state")
        rows = await handle.call("get", {"pipeline_ids": pipeline_ids, "keys": keys})
        return rows if isinstance(rows, list) else []

    submit_tool.set_state_reader(_submit_read_state_rows)
    submit_tool.set_state_point_reader(_submit_read_state_rows_point)

    # agent_registry 查询接 agent_manager 插件的 agent.get 服务
    # （tool-executor 显式 plugin_id 跨插件通道）。结果信封：
    # {"success": bool, "data": {"found": bool, "config": dict}}。
    # 未命中（found=false）→ None；服务不可用/信封违约 → 抛异常——调用方
    # 把异常翻译成"配置服务不可用"，不与"Agent 不存在"（None）混淆。
    async def _agent_lookup(agent_id: str) -> dict[str, Any] | None:
        handle = plugin.get_capability("tool-executor")
        if handle is None:
            raise RuntimeError("tool-executor capability 未注入，agent 配置查询不可用")
        result = await handle.call(
            "invoke",
            {
                "plugin_id": "agent_manager",
                "tool_name": "agent.get",
                "args": {"agent_id": agent_id},
            },
        )
        if not isinstance(result, dict) or not result.get("success"):
            raise RuntimeError(f"agent_manager agent.get 服务调用失败: {result!r}")
        data = result.get("data")
        if not isinstance(data, dict) or not data.get("found"):
            return None
        config = data.get("config")
        if not isinstance(config, dict):
            raise RuntimeError(
                f"agent_manager agent.get 信封违约（found=true 但 config 非 dict）: {data!r}"
            )
        return config

    submit_tool.set_agent_registry_lookup(_agent_lookup)

    # project.* 服务调用方（T6a：登记簿读面收口项目域主 project_manager，
    # capability handle 直连 provides namespace=project）。
    async def _project_service(method: str, args: dict[str, Any]) -> dict[str, Any]:
        handle = plugin.get_capability("project")
        return await handle.call(method, args)

    submit_tool.set_project_service(_project_service)

    # workspace.prepare_task 服务（workspace_lifecycle 插件 provides namespace
    # ``workspace``）：出生协议第三段的工作空间同步创建。本插件只做信封收口
    # （ok=false / 非法信封 → 抛异常），坐标四形态决策归 workspace_lifecycle。
    async def _prepare_workspace(
        *, pipeline_id: str, state: dict[str, Any], execution_context: dict[str, Any]
    ) -> dict[str, Any]:
        handle = plugin.get_capability("workspace")
        resp = await handle.call(
            "prepare_task",
            {
                "pipeline_id": pipeline_id,
                "state": state,
                "execution_context": execution_context,
            },
        )
        if not isinstance(resp, dict):
            raise RuntimeError(f"workspace.prepare_task 返回非法信封: {resp!r}")
        if not resp.get("ok"):
            raise RuntimeError(str(resp.get("error") or "工作空间创建失败（原因未随行）"))
        updates = resp.get("state_updates")
        if not isinstance(updates, dict):
            raise RuntimeError(f"workspace.prepare_task 未返回工作空间坐标: {resp!r}")
        return updates

    submit_tool.set_workspace_preparer(_prepare_workspace)


    # 判定面 state 读面注入（原 task_reminder/server.py on_load 语义迁入）
    async def _reminder_read_state_rows() -> list[dict[str, Any]]:
        handle = plugin.get_capability("pipeline-state")
        rows = await handle.call("list", {})
        return rows if isinstance(rows, list) else []

    async def _reminder_read_state_rows_point(pipeline_ids: list[str], keys: list[str]) -> list[dict[str, Any]]:
        handle = plugin.get_capability("pipeline-state")
        rows = await handle.call("get", {"pipeline_ids": pipeline_ids, "keys": keys})
        return rows if isinstance(rows, list) else []

    reminder_impl.set_state_reader(_reminder_read_state_rows)
    reminder_impl.set_state_point_reader(_reminder_read_state_rows_point)

    global _service
    config = plugin.get_config()
    # data_dir 仅在插件配置显式给出时覆盖（存储优先级第 1 级）；未配置时
    # 传 None，由 TaskStorage 解析剩余两级：TASKS_STORAGE_DIR env → 多租户
    # 根 data/{tenant}/tasks（storage.py __init__ 契约）。
    _service = TaskService(data_dir=config.get("data_dir"))
    # 正门实例注入 service_access：同进程 co-host 消费方
    # （child_task_guard/workspace/task_reminder 等）经 get_task_service()
    # 共享本实例，消除"正门带 config / 克隆零参"双实例化分叉。
    import service_access  # noqa: PLC0415

    service_access.set_task_service(_service)
    from agentos_plugin_sdk.capability import FrontendEmitter  # noqa: PLC0415

    # from_plugin 对缺 frontend capability 内建降级（返回 None，调用方自动空操作）
    frontend_emitter = FrontendEmitter.from_plugin(plugin)
    # 注册非终态状态变更推送回调：经 frontend.emit 发送 task_status_update 帧，
    # 供前端 useRealtimeEvents 增量更新任务缓存并递增工作区版本。
    _service.register_state_callback(
        task_events.make_task_status_pusher(frontend_emitter)
    )
    # 清理链跨进程能力：pipeline-executor（删任务时停/删管道数据）+
    # frontend（task_deleted 前端通知）。缺 capability 时降级留痕。
    import _task_cleanup  # noqa: PLC0415

    async def _exec(params: dict[str, Any]) -> dict[str, Any]:
        handle = plugin.get_capability("pipeline-executor")
        return await handle.call(params["method"], params["params"])

    _task_cleanup.set_cleanup_capabilities(_exec, frontend_emitter)
    # 容器任务实体遗留数据清除（幂等；T6a 拆两半：任务行半 = 纯 TaskStorage
    # 操作内联本插件；container_* 目录半 = project.purge_legacy_dirs 服务消费，
    # 工作空间基目录解析随登记簿收口项目域主。均不再有写入方，此处只清不改）。
    _containers = {
        t.id
        for t in _service.storage.list_all()
        if (t.metadata or {}).get("task_scope") == "container"
    }
    _removed_containers = sum(1 for cid in _containers if _service.storage.delete(cid))
    _detached = 0
    for _t in _service.storage.list_all():
        if _t.parent_task_id in _containers:
            _service.storage.update(_t.id, parent_task_id=None)
            _detached += 1
    try:
        _purge_cap = plugin.get_capability("project")
        _purge_dirs = await _purge_cap.call("purge_legacy_dirs", {})
        _removed_dirs = int(_purge_dirs.get("removed_dirs") or 0)
    except Exception as exc:  # noqa: BLE001 — 目录半幂等遗留清除，服务缺席下次启动重试
        _removed_dirs = 0
        logger.warning("[task_service] container_* 目录清除服务不可用（下次启动重试）| err=%s", exc)
    purge_stats = {
        "removed_containers": _removed_containers,
        "detached_children": _detached,
        "removed_dirs": _removed_dirs,
    }
    # 启动期簿记×投影分歧对账（runs 退役收尾，ADR 2026-10-08-runs-retire-completion）：
    # 纯告警不裁决（谁终态谁随写）——发现分歧只发 WARNING，不写终态不派发事件。
    # 读面故障降级留痕（reconcile_startup 内部处理），不阻断装载。
    divergences: list[dict[str, Any]] = []
    try:
        state_cap = plugin.get_capability("pipeline-state")
        runs_cap = plugin.get_capability("service-registry")
        # event-bus 能力（补发面用）：缺席不阻断对账——补发面自身降级为
        # 「只回执 + 父镜像」并留痕（既有 failed/用户停止侧补写面不受牵连）。
        try:
            bus_cap = plugin.get_capability("event-bus")
        except (KeyError, AttributeError):
            bus_cap = None
            logger.warning(
                "[task_service] event-bus 能力缺席，未回执终态补发降级（只回执 + 父镜像）"
            )
        divergences = await reconcile.reconcile_startup(state_cap, runs_cap, bus_cap)
    except KeyError as exc:
        divergences = []
        logger.warning("[task_service] 对账能力缺席，启动对账跳过 | err=%s", exc)
    replayed = sum(1 for d in divergences if d.get("kind") == "unreceipted_terminal_replay")
    logger.info(
        "TaskService initialized | legacy_purge=%s | divergences_warned=%d | "
        "terminal_replayed=%d",
        purge_stats, len(divergences) - replayed, replayed,
    )
    # 排空自动恢复（2026-11-11 用户裁定）：水位自愈/G8 重启排空的任务在
    # reconcile 复位 stopped 后由本调度延迟拉起，不再需要人工 continue。
    _schedule_drain_auto_resume()


@plugin.on_unload
async def _on_unload(params: dict[str, Any]) -> None:
    """Cleanup task service on unload."""
    global _service, _auto_resume_task
    if _auto_resume_task is not None and not _auto_resume_task.done():
        _auto_resume_task.cancel()
    _auto_resume_task = None
    _service = None
    import service_access  # noqa: PLC0415

    service_access.set_task_service(None)


# ──────────────────────────────────────────────
# MCP Tools
# ──────────────────────────────────────────────


@plugin.tool(
    name="task.create",
    schema={
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Task title"},
            "description": {"type": "string", "default": "", "description": "Task description"},
            "priority": {
                "type": "integer",
                "default": 5,
                "minimum": 1,
                "maximum": 10,
                "description": "Task priority (1=highest, 10=lowest)",
            },
            "parent_task_id": {
                "type": "string",
                "description": "Parent task ID for subtask hierarchy",
            },
        },
        "required": ["title"],
    },
    description="Create a new task",
)
async def task_create(
    title: str,
    description: str = "",
    priority: int = 5,
    parent_task_id: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Create a new task with the given title and optional parameters."""
    svc = _get_service()
    task = await svc.create_task(
        title=title,
        description=description,
        priority=priority,
        parent_task_id=parent_task_id,
        **kwargs,
    )
    return {"id": task.id, "status": task.status.value, "title": task.title}


@plugin.tool(
    name="task.get",
    schema={
        "type": "object",
        "properties": {
            "task_id": {"type": "string", "description": "Task ID"},
        },
        "required": ["task_id"],
    },
    description="Get task details by ID",
)
async def task_get(task_id: str) -> dict[str, Any] | None:
    """Retrieve a task by its ID. Returns None if not found."""
    svc = _get_service()
    task = svc.get_task(task_id)
    if task is None:
        return None
    return {
        "id": task.id,
        "title": task.title,
        "description": task.description,
        "status": task.status.value,
        "priority": int(task.priority),
        "parent_task_id": task.parent_task_id,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "result": task.result,
        "error": task.error,
    }


@plugin.tool(
    name="task.transition",
    schema={
        "type": "object",
        "properties": {
            "task_id": {"type": "string", "description": "Task ID"},
            "action": {
                "type": "string",
                "enum": ["start", "pause", "resume", "fail", "complete_evaluation"],
                "description": "Transition action to perform",
            },
            "reason": {"type": "string", "description": "Reason for fail action"},
            "passed": {
                "type": "boolean",
                "description": "Evaluation result (for complete_evaluation action)",
            },
            "result": {"type": "object", "description": "Evaluation result data"},
        },
        "required": ["task_id", "action"],
    },
    description="Perform a state transition on a task",
)
async def task_transition(
    task_id: str,
    action: str,
    reason: str | None = None,
    passed: bool = False,
    result: Any = None,
) -> dict[str, Any]:
    """Execute a state transition on a task.

    Supported actions: start, pause, resume, fail, complete_evaluation.
    """
    svc = _get_service()
    if action == "start":
        await svc.start_task(task_id)
    elif action == "pause":
        await svc.pause_task(task_id)
    elif action == "resume":
        await svc.resume_task(task_id)
    elif action == "fail":
        await svc.fail_task(task_id, reason=reason or "")
    elif action == "complete_evaluation":
        await svc.complete_evaluation(task_id, passed=passed, result=result)
    else:
        return {"ok": False, "error": f"Unknown action: {action}"}
    # 状态转换方法多为 None 返回（副作用式）——转换后回读任务取终态
    task = svc.get_task(task_id)
    if task is None:
        return {"ok": False, "error": "Task not found"}
    return {"ok": True, "status": task.status.value, "task_id": task.id}


@plugin.tool(
    name="task.list",
    schema={
        "type": "object",
        "properties": {
            "status": {
                "type": "string",
                "enum": ["pending", "running", "evaluating", "stopped", "completed", "failed", "timeout"],
                "description": "Filter by status. Omit to list all tasks.",
            },
            "parent_task_id": {
                "type": "string",
                "description": "Filter by parent task ID (list subtasks)",
            },
        },
    },
    description="List tasks by status or parent",
)
async def task_list(
    status: str | None = None,
    parent_task_id: str | None = None,
) -> dict[str, Any]:
    """List tasks, optionally filtered by status or parent task."""
    svc = _get_service()
    if parent_task_id:
        tasks = svc.list_subtasks(parent_task_id)
    elif status:
        tasks = svc.list_by_status(TaskStatus(status))
    else:
        tasks = await svc.list_all()

    return {
        "tasks": [
            {
                "id": t.id,
                "title": t.title,
                "status": t.status.value,
                "priority": int(t.priority),
            }
            for t in tasks
        ],
        "total": len(tasks),
    }


@plugin.tool(
    name="task.cancel",
    schema={
        "type": "object",
        "properties": {
            "task_id": {"type": "string", "description": "Root task ID to cancel"},
            "reason": {"type": "string", "description": "Cancellation reason"},
            "cascade": {
                "type": "boolean",
                "default": True,
                "description": "Cascade cancel all subtasks",
            },
        },
        "required": ["task_id"],
    },
    description="Cancel a task and optionally cascade to subtasks",
)
async def task_cancel(
    task_id: str,
    reason: str | None = None,
    cascade: bool = True,
) -> dict[str, Any]:
    """Cancel a task. If cascade=True, all subtasks are also stopped."""
    svc = _get_service()
    if cascade:
        count = await svc.cancel_task_cascade(task_id, reason=reason or "")
        return {"cancelled": count, "task_id": task_id}
    await svc.pause_task(task_id)
    return {"cancelled": 0, "task_id": task_id}


@plugin.tool(
    name="task.delete",
    schema={
        "type": "object",
        "properties": {
            "task_id": {"type": "string", "description": "Task ID to delete"},
        },
        "required": ["task_id"],
    },
    description="Delete a task (soft delete for containers, hard delete otherwise)",
)
async def task_delete(task_id: str) -> dict[str, Any]:
    """Delete a task. Container tasks are soft-deleted; others are hard-deleted."""
    svc = _get_service()
    result = await svc.delete_task(task_id)
    return {"deleted": result, "task_id": task_id}


@plugin.tool(
    name="task.get_transitions",
    schema={
        "type": "object",
        "properties": {
            "task_id": {"type": "string", "description": "Task ID"},
        },
        "required": ["task_id"],
    },
    description="Get valid state transitions for a task",
)
async def task_get_transitions(task_id: str) -> dict[str, Any]:
    """Get the list of valid target states for the given task."""
    svc = _get_service()
    transitions = svc.get_valid_transitions(task_id)
    return {"transitions": transitions, "task_id": task_id}


@plugin.tool(
    name="projects.list",
    schema={"type": "object", "properties": {}},
    description=(
        "List registered projects (登记行直读：id/title/path/status/"
        "workflow_state/auto_execute；与 /ext/task_service/projects 同源)"
    ),
)
async def projects_list() -> dict[str, Any]:
    """项目登记行全量列举——project.list 服务消费（跨插件读面，T6a 收口项目域主）。"""
    handle = plugin.get_capability("project")
    result = await handle.call("list", {})
    rows = [r for r in (result.get("items") or []) if isinstance(r, dict)]
    return {"projects": rows, "total": len(rows)}


# ──────────────────────────────────────────────
# HTTP 面（/ext/task_service/**）
# ──────────────────────────────────────────────





def _setup_eval_executor() -> None:
    """评估执行面注入（task_evaluate 职责迁入，闭包接线与旧插件逐字同构）。

    读：评估输入从 state 读（pipeline-state.list）。写：评估终态（task.status/
    task.ended_at）经 pipeline-state.update 落 state 单一真值。执行器：
    PipelineEvaluationExecutor（tool 型执行，agent 型派评估子管道继承任务
    工作区）。能力句柄懒解析（协程内 get_capability），on_load 早于
    capability 注入完成也能在真正派发时拿到。
    """
    from _executor import PipelineEvaluationExecutor  # noqa: PLC0415

    async def _read_state_rows() -> list[dict[str, Any]]:
        handle = plugin.get_capability("pipeline-state")
        rows = await handle.call("list", {})
        return rows if isinstance(rows, list) else []

    async def _write_task_state(pipeline_id: str, fields: dict[str, Any]) -> None:
        handle = plugin.get_capability("pipeline-state")
        await handle.call("update", {"pipeline_id": pipeline_id, "fields": fields})

    async def _chat_send(params: dict[str, Any]) -> dict[str, Any]:
        handle = plugin.get_capability("chat")
        return await handle.call("send_message", params)

    async def _tool_call(tool_name: str, args: dict[str, Any]) -> Any:
        """经内核 tool-executor 执行工具（bash_check 用，异步不占本宿主事件循环）。"""
        handle = plugin.get_capability("tool-executor")
        return await handle.call("invoke", {"tool_name": tool_name, "args": args})

    tool_mod.set_state_reader(_read_state_rows)
    tool_mod.set_state_writer(_write_task_state)
    tool_mod.set_verdict_plane(verdict_plane)
    _executor_singleton = PipelineEvaluationExecutor(
        chat_send=_chat_send,
        state_rows=_read_state_rows,
        tool_call=_tool_call,
    )
    tool_mod.set_default_executor(_executor_singleton)


from functools import lru_cache  # noqa: E402,PLC0415


@lru_cache(maxsize=1)
def reminder_get_instance() -> Any:
    """判定面单例（原 task_reminder/server.py get_instance 迁入，懒构建缓存）。"""
    config = plugin.get_config()
    return reminder_impl.TaskReminder(config=config)


@plugin.tool(
    name="pipeline_task_gate",
    schema={
        "type": "object",
        "properties": {
            "state": {"type": "object", "description": "Pipeline state dict"},
            "config": {"type": "object", "default": {}, "description": "Plugin config overrides"},
        },
        "required": ["state"],
    },
    description="Execute Task Reminder pipeline plugin",
)
@plugin.step("pipeline_task_gate")
async def task_reminder_execute(state: dict, config: dict | None = None) -> dict:
    """判定面入口（原 pipeline_task_reminder 步骤，管道步骤名已改 pipeline_task_gate）。

    双注册：``plugin.tool`` 保住 invoke_entry 的工具语义直引面；``plugin.step``
    是具名步骤的调用面——步骤名 ≠ 插件 id 时内核按 manifest 具名分发到 SDK
    steps 表，仅注册 tool 则调用即 STEP_NOT_FOUND。
    """
    from agentos_plugin_sdk.pipeline_types import PluginContext, create_initial_state  # noqa: PLC0415

    merged_state = create_initial_state(**state)
    ctx = PluginContext(state=merged_state, config=config or {})
    result = await reminder_get_instance().execute(ctx)

    # Core 插件返回 dict，Input/Output 返回 PluginResult/OutputResult
    if isinstance(result, dict):
        return result

    data: dict = {"state_updates": result.state_updates}
    if getattr(result, "skip_remaining", False):
        data["skip_remaining"] = True
    return data


@plugin.on_unload
async def _reminder_on_unload(_params: dict[str, Any]) -> None:
    """判定面单例缓存清理（原 task_reminder/server.py on_unload 迁入）。"""
    reminder_get_instance.cache_clear()




_MANIFEST_DOC = json.loads((Path(__file__).resolve().parent / "plugin.json").read_text(encoding="utf-8"))


def _manifest_tool_schema(tool_name: str) -> dict[str, Any]:
    """工具注册 schema 单源 = manifest 声明（G2 严格比对同口径，注册面不另抄一份）。"""
    return next(
        t["input_schema"] for t in _MANIFEST_DOC["capabilities"]["tools"] if t["name"] == tool_name
    )


@plugin.tool(
    name="task_submit",
    schema=_manifest_tool_schema("task_submit"),
    description="任务提交工具，将任务提交给指定 Agent 执行（三插件合并后由 task_service 承载，工具名不变）",
)
async def task_submit(**kwargs: object) -> dict[str, Any]:
    """任务提交（原 task_submit_tool 插件职责迁入，工具名与信封语义不变）。"""
    tool = submit_tool.TaskSubmitTool()
    result = await tool.execute(dict(kwargs))
    if result.success:
        return result.output
    # 失败载荷必须显式 success=False：内核 invoker 归一化只认显式 success 键
    # （task_manage 同构），裸 {"error": …} 会被包成 success=true 信封——
    # tasks/http_api 等按 success 判定的消费方会把拒绝载荷当成功 data 返回。
    # 同时透传 error_code 与结构化 metadata（H3/M2：编排键不存在/完备性失败
    # 等错误携 {missing_fields, orchestration_key, suggestion,
    # available_orchestrations} 等可编程字段——错误是值，不只给人读文本；
    # error 键语义不变，additive）。
    payload: dict[str, Any] = {"success": False, "error": result.error}
    if result.error_code:
        payload["error_code"] = result.error_code
    payload.update(
        {k: v for k, v in (result.metadata or {}).items() if v is not None}
    )
    return payload


@plugin.tool(
    name="task_evaluate",
    schema=_manifest_tool_schema("task_evaluate"),
    description="任务评估工具，评估任务的验收指标是否满足",
)
async def task_evaluate(**kwargs: object) -> dict[str, Any]:
    """任务评估（原 task_evaluate_tool 插件职责迁入，工具名与信封语义不变）。"""
    tool = tool_mod.TaskEvaluateTool()
    result = await tool.execute(kwargs)
    # 返回完整 ToolExecutionResult 信封（success/output/metadata）：metadata 携带
    # result=completed / task_failed 等副作用信号，是内核 tool_core 任务级副作用
    # 派生（task_evaluation_completed / has_task_failed）的唯一载体——剥成裸
    # output 会静默丢失评估证据（信封由内核归一层消费，LLM 面仍只见 output）。
    if hasattr(result, "to_dict") and callable(result.to_dict):
        return result.to_dict()
    if result.success:
        return result.output
    return {"success": False, "error": result.error}


@plugin.tool(
    name="http.handle",
    schema={
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "method": {"type": "string"},
            "plugin_id": {"type": "string"},
            "raw_body": {"type": "string"},
            "headers": {"type": "object"},
            "query": {"type": "object"},
        },
    },
    description="HTTP endpoint handler for /ext/task_service/** (tasks 21 端点 + projects 7 端点)",
)
async def http_handle(
    path: str = "",
    method: str = "GET",
    plugin_id: str = "",
    raw_body: str = "",
    headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
) -> dict[str, Any]:
    """按 path 分发到 tasks/projects 域 handler（http_api 统一持有）。

    签名覆盖 HttpHandleRequest 全部字段（SDK 的 td.handler(**arguments) 展开）。
    """
    return await http_api.handle_http(path, method, raw_body, query or {}, headers)


if __name__ == "__main__":
    plugin.run()
