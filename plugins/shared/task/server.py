#!/usr/bin/env python3
"""Task Management 工具 MCP 服务端——接口适配层。"""
from __future__ import annotations

from typing import Any

from agentos_plugin_sdk.bootstrap import bootstrap_plugin

# extra 显式注入任务域依赖面：tasks/（平铺模块权威位，tool.py 顶部
# `from service import …` / `from task_types import …` 解析到此）。
_paths = bootstrap_plugin(__file__, extra=("tasks",))

# 任务领域模块以 plugins/shared/tasks/ 为权威（0.2 平铺模块：service /
# state_machine / task_types / agents_types / service_access …）。将其注入
# sys.path 以便 tool.py 顶部的 `from service import …` / `from task_types import …`
# 直接解析到该权威位置。service_access.get_task_service() 内部用
# `from tasks.service import TaskService` 限定导入（M3 防误解析）——tasks/
# 作为共享根下命名空间包由 bootstrap 的共享根注入覆盖。跨插件共享类型走 SDK。

# 本插件 tool 模块在 exec 期绑定（不得改为 on_load 期/handler 内 `import tool`
# 懒加载）：合宿静息态下裸名 `tool` 槽位是其他成员的同名模块（task_evaluate
# 等成员在 exec 期绑定后占据槽位），运行期 import 会命中异成员模块；exec 期
# 处于宿主 loader 的裸名遮蔽保护窗口（异成员模块已摘除、自身目录在 sys.path
# 首位），解析结果必为本插件 tool.py。
# C4/三插件合并后（2026-12-10）裸名 `tool` 出现第二个同名件 tasks/tool.py，
# 且本文件 bootstrap 的 extra=("tasks",) 把 tasks 目录置前——任何语境下裸名
# `import tool` 都解析到 tasks 件（其命名空间无 TaskTool，模块级
# `_TASK_MANAGE_SCHEMA` 直接 AttributeError，集合期实锤）。故改为按显式路径
# 绑定本插件 tool.py（模块名仍占 `tool` 槽位，遮蔽窗口语义不变；其裸名依赖
# service/state_machine/task_types 经 bootstrap 置前的 tasks 权威位解析，不受
# 影响）。
import importlib.util  # noqa: E402
import sys as _sys  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

_tool_path = _Path(__file__).resolve().parent / "tool.py"
_tool_spec = importlib.util.spec_from_file_location("tool", str(_tool_path))
assert _tool_spec is not None, f"tool.py spec 解析失败: {_tool_path}"
assert _tool_spec.loader is not None, f"tool.py loader 缺失: {_tool_path}"
tool_mod = importlib.util.module_from_spec(_tool_spec)
_sys.modules["tool"] = tool_mod
_tool_spec.loader.exec_module(tool_mod)  # noqa: E402

from agentos_plugin_sdk import AgentOSPlugin  # noqa: E402

plugin = AgentOSPlugin("task_manage_tool")
@plugin.on_load
async def _on_load(_params: dict[str, Any]) -> None:
    """sidecar 启动：注入 chat / pipeline-state / pipeline-executor 能力（GAP-1 统一）。"""
    async def _chat(params: dict[str, Any]) -> dict[str, Any]:
        handle = plugin.get_capability("chat")
        return await handle.call("send_message", params)

    async def _read_state_rows() -> list[dict[str, Any]]:
        handle = plugin.get_capability("pipeline-state")
        rows = await handle.call("list", {})
        return rows if isinstance(rows, list) else []

    async def _read_state_rows_point(
        pipeline_ids: list[str], keys: list[str]
    ) -> list[dict[str, Any]]:
        # pipeline-state.get：按管道 id 取指定键的单行读面（个别任务行读点用，
        # 不读全租户聚合；读取失败由 tool 侧回落聚合读面）。
        handle = plugin.get_capability("pipeline-state")
        rows = await handle.call("get", {"pipeline_ids": pipeline_ids, "keys": keys})
        return rows if isinstance(rows, list) else []

    async def _update_state(pipeline_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        # pipeline-state.update：任务域写面（④A 返工重开/重试对齐的终态翻转通道，
        # 与评估闸门 task_evaluate 终态写同面）。仅 task.* 前缀键（内核执法）；
        # DB 先行 + 内存 registry 双落点。
        handle = plugin.get_capability("pipeline-state")
        return await handle.call(
            "update", {"pipeline_id": pipeline_id, "fields": fields}
        )

    async def _exec(params: dict[str, Any]) -> dict[str, Any]:
        handle = plugin.get_capability("pipeline-executor")
        return await handle.call(params["method"], params["params"])

    async def _list_traces(pipeline_id: str) -> list[dict[str, Any]]:
        # service-registry 约定：handle.call("<域>.<op>")。按 pipeline_id 直查
        # 本管道 step 轨迹（traces.list_by_pipeline）——pipeline_id 是执行态
        # 唯一坐标；绑真会话的任务管道在 pipeline_sessions 落 (task→thread-xxx)
        # 映射，按 thread_id=pipeline_id 查恒空（recent_activities 恒 []）。
        handle = plugin.get_capability("service-registry")
        rows = await handle.call("traces.list_by_pipeline", {"pipeline_id": pipeline_id})
        return rows if isinstance(rows, list) else []

    async def _list_runs(pipeline_id: str) -> list[dict[str, Any]]:
        # pipeline-runs.list_by_pipeline：该管道全部 run 记录（含 created_at /
        # ended_at / status）——任务耗时起点终点数据源（elapsed_seconds）。
        handle = plugin.get_capability("service-registry")
        rows = await handle.call(
            "pipeline-runs.list_by_pipeline", {"pipeline_id": pipeline_id}
        )
        return rows if isinstance(rows, list) else []

    tool_mod.set_chat_sender(_chat)
    tool_mod.set_state_reader(_read_state_rows)
    tool_mod.set_state_point_reader(_read_state_rows_point)
    tool_mod.set_state_writer(_update_state)
    tool_mod.set_pipeline_executor(_exec)
    tool_mod.set_traces_reader(_list_traces)
    tool_mod.set_runs_reader(_list_runs)




# 声明单源：schema 取自 tool.py 的 ToolDefinition，避免与 manifest 三处复制漂移
# （2026-12-10：task_scope / container_reason 两个死参数与 change 的 target_status 口径以 tool.py 为准）。
_TASK_MANAGE_SCHEMA = tool_mod.TaskTool.get_tool_definition().input_schema

# 注意：@plugin.tool 装饰器必须落在真正的 handler（task_manage）上——
# 若装在工厂函数上，SDK 会把工厂注册为 handler，调用时它忽略 kwargs、
# 直接返回内部闭包，工具结果序列化成 "<function ...>"。
@plugin.tool(
    name="task_manage",
    schema=_TASK_MANAGE_SCHEMA,
    description="任务管理工具",
)
async def task_manage(**kwargs: dict[str, Any]) -> dict[str, Any]:
    """任务管理。"""
    task_tool = tool_mod.TaskTool()
    result = await task_tool.execute(kwargs)
    # 返回完整执行结果信封（success/output/error），不得解包直返裸业务 dict：
    # 内核 invoker 归一化（normalize_mcp_tool_result 分支①）把「无 success 键 +
    # 顶层 error 非空字符串」判为工具执行失败，而 get 详情的成功载荷恰好带
    # 任务域 error 键（下级任务失败原因）——裸返会把成功查询翻转成失败，
    # LLM 与前端都看到工具报错（事故 2026-09-28：查询失败过的下级任务恒红卡）。
    # 信封形态命中分支②-b，成败由显式 success 键承载，与内核同构。
    if result.success and (result.output is None or not isinstance(result.output, dict)):
        # output 类型是 T | None：成功但无输出载荷 → 空 dict（契约仍是 object）
        result.output = {}
    return result.to_dict()


if __name__ == "__main__":
    plugin.run()
