#!/usr/bin/env python3
"""llm_core core pipeline plugin MCP 服务端——纯接口适配层。

老代码从 src/plugins/shared/core/llm_core/plugin.py 原封不动复制到本目录，
本文件只做接口适配：通过 MCP SDK 暴露为工具。

LLM 调用通道（双服务面拓扑，主方案 §6.0）：on_load 时向 plugin.py 注入能力
句柄（``set_capability_caller``）——管道面把它交给同进程适配服务面
（``llm_adapter.execute(route="gateway")``），由适配面组装 ``llm.complete_stream``
信封跨进程调用 llm_service；逐字流式由 llm_service 内部 event-bus 推送
（本插件不维护 chunk 桥接/消费者队列）。
"""
from __future__ import annotations

import logging
import os
import sys
from functools import lru_cache
from typing import Any

from agentos_plugin_sdk.bootstrap import bootstrap_plugin

# llm：复用 _config_models 配置注入桥（与 llm/server.py 共享）。
_paths = bootstrap_plugin(__file__)  # 插件目录（本地 plugin.py）+ plugins/shared 根入 sys.path
_llm_dir = os.path.join(_paths.shared_root, "llm")
sys.path.insert(0, _llm_dir)
# 插入顺序即优先序：llm_core 目录必须压过 llm——两处均有 adapter.py，
# 裸名 `import adapter` 必须命中本目录实现（类型/协议归属地），否则会静默
# 加载 llm_service 的 adapter（其 import litellm，会把 litellm 依赖拖回本
# 已拆除此依赖的进程）。
sys.path.insert(0, _paths.plugin_dir)

# 合宿裸名隔离：setter 必须与 LLMCore 同批在 exec 期绑定——成员目录此时在
# sys.path 首位、他人裸名已被遮蔽；钩子运行期再 `from plugin import` 会命中
# 先加载成员的 plugin.py（2026-11-09 云端/MuMu 实证 ImportError）。
# 适配服务面（双服务面角色二，批 3）：同插件同进程第二入口——方言注册表 +
# wire 机器消费者（线材机器单一真源 = 共享件 ``_llm_wire_stack``，经
# ``_root_api`` 显式出口消费；适配面诊断开关保持缺省关）。
import _root_api  # noqa: E402
import llm_adapter  # noqa: E402
from plugin import LLMCore, set_capability_caller  # noqa: E402

from agentos_plugin_sdk import AgentOSPlugin  # noqa: E402

logger = logging.getLogger(__name__)
plugin = AgentOSPlugin("llm_core_pipeline")


@lru_cache(maxsize=1)
def get_instance() -> LLMCore:
    """懒构建并缓存 LLMCore 单例（线程安全；替代模块级可变 `_instance` 全局）。

    构造前注入 _config_models 配置 shim（供 LLMCore._apply_model_from_state 的
    get_llm_core_config 解析 llm.yaml；与 system/llm/server.py 对齐）。
    """
    from _config_models import set_config  # noqa: PLC0415

    config = plugin.get_config()
    set_config(config)
    return LLMCore(config=config)


@plugin.on_config_changed
def _on_config_changed(config: dict) -> None:
    """每调用配置变更感知：刷新 _config_models 注入视图。

    内核每次调用现算下发用户空间叠加后的最新配置——不刷新则 tier→模型
    解析冻结在 sidecar 启动快照，设置页改模型/改参数须重启才生效
    （2026-09-28 事故根因之二）。set_config 幂等，钩子仅在视图真变时触发。
    """
    from _config_models import set_config  # noqa: PLC0415

    set_config(config)


@plugin.on_load
async def _on_load(params: dict) -> None:
    """Initialize llm_core plugin.

    注入能力句柄：管道面把它交给同进程适配服务面（``route="gateway"``），
    适配面据此跨进程调用 llm_service 的 ``llm.complete_stream``（唯一 llm 服务
    面，契约冻结；llm_core 不直连 LLM API）。随后预热构建 LLMCore 单例。
    """
    set_capability_caller(
        lambda method, params_, timeout=None: plugin.get_capability(
            "tool-executor"
        ).call(method, params_, timeout)
    )
    get_instance()  # 预热：注入配置 shim + 构建 LLMCore（保持原 on_load 构造时机）


@plugin.on_unload
async def _on_unload(params: dict) -> None:
    """Cleanup llm_core plugin."""
    set_capability_caller(None)
    get_instance.cache_clear()
    # 适配面：单例槽位清空 + wire 连接池整池关闭（不留半开会话）
    llm_adapter.reset_face()
    await _root_api._llm_wire_stack.aclose_shared_client()


@plugin.tool(
    name="llm_core.execute",
    schema={
        "type": "object",
        "properties": {
            "state": {"type": "object", "description": "Pipeline state dict"},
            "config": {"type": "object", "default": {}, "description": "Plugin config overrides"},
        },
        "required": ["state"],
    },
    description="Execute LLM Core pipeline plugin",
)
async def execute(state: dict, config: dict | None = None) -> dict:
    """Execute the llm_core pipeline plugin.

    Args:
        state: Pipeline state dictionary.
        config: Optional plugin config overrides.

    Returns:
        Execution result containing state updates and optional route signal.
    """
    from agentos_plugin_sdk.pipeline_types import PluginContext, create_initial_state  # noqa: PLC0415

    merged_state = create_initial_state(**state)
    ctx = PluginContext(state=merged_state, config=config or {})

    # 观察出口桥接（原 track 插件 server.py 同款，2026-09-15 随统计并入）：
    # 每轮 token 用量经 frontend.emit 推前端（cost_update）、经 metrics.record
    # 上报内核聚合器。两个 capability 句柄挂在 AgentOSPlugin 实例上，插件逻辑
    # 经 ctx.get_service 访问——此处注入 ctx._services。旧内核未声明对应
    # capability 时 from_plugin 返回 None，不注入（插件侧静默跳过出口）。
    from agentos_plugin_sdk import FrontendEmitter, MetricsReporter  # noqa: PLC0415

    _emitter = FrontendEmitter.from_plugin(plugin)
    if _emitter is not None:
        ctx._services["frontend"] = _emitter

    _metrics = MetricsReporter.from_plugin(plugin)
    if _metrics is not None:
        ctx._services["metrics"] = _metrics

    result = await get_instance().execute(ctx)

    # Core 插件（LLMCore）返回 state_updates dict（含 raw_result 等），
    # 需包成 {"state_updates": <dict>} 供内核反序列化为 PluginResult。
    if isinstance(result, dict):
        return {"state_updates": result}

    data: dict = {"state_updates": result.state_updates}
    if getattr(result, "skip_remaining", False):
        data["skip_remaining"] = True
    return data


# ── 适配服务面入口（llm_adapter.execute）───────────────────────────────
# 能力声明 = plugin.json capabilities.services（G2 双写校验：input_schema 与
# 本工具 schema 必须逐字段同形）。服务入口为新增面，管道步骤 id 不变
# （llm_core.execute 冻结）。
_LLM_ADAPTER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "model": {
            "type": "string",
            "description": "Model id (llm.yaml models key; model_name forms are normalized)",
        },
        "messages": {
            "type": "array",
            "items": {"type": "object"},
            "description": "Chat messages array",
        },
        "tools": {
            "type": "array",
            "items": {"type": "object"},
            "description": "Optional tool schemas for function calling",
        },
        "stream": {
            "type": "boolean",
            "description": "True = SSE streaming (production path); False = non-streaming",
        },
        "dialect": {
            "type": "string",
            "description": "Explicit dialect key; empty = resolve from providers.<name>.type",
        },
        "params": {
            "type": "object",
            "description": "Sampling/thinking params (override llm.yaml model default_params)",
        },
        "route": {
            "type": "string",
            "enum": ["wire", "gateway"],
            "description": (
                "Exit route: wire = dialect wire execution (default, service face); "
                "gateway = same-host in-process relay to llm.complete_stream "
                "(production pipeline path)"
            ),
        },
    },
    "required": ["model", "messages"],
}
_LLM_ADAPTER_DESCRIPTION = (
    "LLM adapter service face (pipeline_llm_core role 2): two exits — wire (dialect "
    "routing + wire execution + stream consumption) or gateway (in-process relay to "
    "llm.complete_stream; production pipeline path). Returns the llm.complete_stream-"
    "shaped aggregate plus 'dialect' on the wire route (partial snapshot on "
    "interruption/cancel)."
)


@plugin.tool(
    name="llm_adapter.execute",
    schema=_LLM_ADAPTER_SCHEMA,
    description=_LLM_ADAPTER_DESCRIPTION,
)
async def llm_adapter_execute(
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    stream: bool = True,
    dialect: str = "",
    params: dict[str, Any] | None = None,
    route: str = llm_adapter.ROUTE_WIRE,
    **kwargs: Any,
) -> dict[str, Any]:
    """适配服务面入口：按路线执行 LLM 调用并返回聚合响应。

    Args:
        model: 模型 id（llm.yaml models 段 key）。
        messages: 对话消息列表。
        tools: 工具 schema（可选）。
        stream: True=SSE 流式（生产路径）；False=非流式（仅 wire 路线）。
        dialect: 显式方言键（空=providers.<name>.type 解析；仅 wire 路线）。
        params: 采样/思考参数（显式优先）。
        route: ``wire``（方言 wire 直发，缺省）/ ``gateway``（网关出口；仅同宿主
            进程内可用——MCP 调用方无网关句柄，传 gateway 即 fail-closed）。

    Returns:
        ``llm_adapter.LLMAdapterFace.execute`` 的聚合 dict（wire 路线增 dialect；
        partial 非 None 表示中断/取消）。
    """
    return await llm_adapter.execute(
        model,
        messages,
        tools=tools,
        stream=stream,
        dialect=dialect,
        params=params,
        route=route,
        **kwargs,
    )


if __name__ == "__main__":
    plugin.run()
