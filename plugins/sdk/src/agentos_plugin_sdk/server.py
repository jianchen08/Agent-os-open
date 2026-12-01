"""MCP 服务端（官方 mcp SDK v2 承载）。

传输/协议层复用官方 ``mcp`` 包（``mcp.server.lowlevel.Server`` + stdio transport），
与 Rust 内核 rmcp 同源不同实现，协议合规由官方维护。AgentOS 私有协议扩展以
最小侵入方式挂接：

- **initialize 依赖注入**：内核在标准 initialize params 之外附送 ``capabilities``
  （可反调的内核能力命名空间）与 ``config``（插件配置）。经 ServerMiddleware
  观察原始 params（pydantic 校验前，自定义字段不受模型约束），回调
  ``on_initialize`` 完成 CapabilityHandle 注入。
- **生命周期通知**：内核以自定义通知 ``notifications/<hook>`` 推送生命周期事件
  （on_load / on_unload / on_pipeline_start / on_pipeline_end /
  on_error），经 ``add_notification_handler`` 注册分发。params 为任意 JSON
  （config / tags），从 ``ctx.params`` 原始 mapping 读取。
- **反向 capability 调用**：插件通过 KernelChannel 持连接级 ``Outbound`` 通道，
  以 ``send_raw_request("<capability>.<method>")`` / ``notify`` 发起反向调用，
  内核 reader loop 路由回写——与内核 ``McpClient::handle_incoming_request``
  对齐。请求/响应关联、并发分发、stdout 串行化均由官方 SDK 的 dispatcher 负责。

入站请求（tools/call 等）由官方 dispatcher 每消息独立 task 分发，工具 handler
内部发起的反向调用不会被读循环阻塞（无死锁）。

``AgentOSPlugin`` 基类 API 不变；插件代码零改动。

[来源: docs/tasks/task_08_python_sdk.md AC-07-2]
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
from typing import Any

import mcp_types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import MCPError
from mcp_types.jsonrpc import INVALID_PARAMS

from agentos_plugin_sdk.capability import bind_reverse_call_identity, reset_reverse_call_identity
from agentos_plugin_sdk.failure_breaker import ToolFailureBreaker
from agentos_plugin_sdk.step_dispatch import dispatch_pipe_hook_registry
from agentos_plugin_sdk.types import LifecycleEvent, ResourceDef, ToolDef

logger = logging.getLogger(__name__)

SERVER_NAME = "agentos-plugin-sdk"
SERVER_VERSION = "0.2.0"

# 约定字段——内核在 execute 调用的 config 中注入，SDK 据此分发（提案 §3.4/§3.6）：
# - _step_method：具名步骤调用（str = manifest capabilities.steps 的步骤 name）
# - _pipe_hook：管道钩子调用（{"event": <str>, "payload": {...}}）
_STEP_METHOD_KEY = "_step_method"
_PIPE_HOOK_KEY = "_pipe_hook"

# 调用瞬态键：内核把步骤级 config（inputs/_step_method/_pipe_hook）合并进注入
# 命名空间下发，逐调用不同但不属于配置面——配置变更对比时剔除（invoker
# merge_injected_with_step_config 的合并契约）。
CALL_CONFIG_TRANSIENT_KEYS = frozenset({"inputs", _STEP_METHOD_KEY, _PIPE_HOOK_KEY})


def _augment_description(description: str, output_schema: dict[str, Any] | None) -> str:
    """声明了 output_schema 时，description 追加单行输出契约摘要。

    模型/客户端不解析结构化 outputSchema 字段时，仍能从描述读到输出形状
    （task_dsh_plugin_adapter 任务 1：输出契约"模型可读"）。
    """
    if not output_schema:
        return description
    try:
        compact = json.dumps(output_schema, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return description
    line = f"Output contract: {compact}"
    return f"{description}\n{line}" if description else line


def _object_output_schema(output_schema: dict[str, Any] | None) -> dict[str, Any] | None:
    """MCP ``outputSchema`` 仅在根 ``type: "object"`` 时下发。

    MCP 握手版本（2024-11-05..2025-11-25）把 outputSchema 限定为根
    ``type: "object"`` 的 schema（协议模型 ``OutputSchema.type`` 是
    ``Literal["object"]`` 且必填）；官方 runner 按协商版本序列化
    ``ListToolsResult`` 时，array/string/缺 type 的声明触发 pydantic
    校验失败，整条 tools/list 以 -32603 应答——同宿主全部工具不可见。

    非 object 声明仍完整保留在 ToolDef（输出契约声明、service 调用方语义
    都以它为准），模型侧输出形状由 ``_augment_description`` 的契约摘要承载。
    """
    if isinstance(output_schema, dict) and output_schema.get("type") == "object":
        return output_schema
    return None


# 反向 capability 调用等待内核响应的超时：86400s=24h（BUG-60 审批族统一值，
# 与内核 mcp client 默认及 human interaction.create 声明对齐）。本值经 meta 随请求
# 传递、仅作提示（内核不读 meta.timeout），实际等待界在内核侧；长等待方法
# （human-interaction.wait_for_choice 等）历史上靠显式传大值避免 30s 误断。
CAPABILITY_CALL_TIMEOUT_S = 86400.0


def _bind_log_context(log_ctx: dict[str, Any]) -> contextlib.AbstractContextManager[Any]:
    """将内核注入的 per-request 上下文绑定到当前 async 上下文的日志追踪字段。

    优先复用 ``agentos_plugin_sdk.logging.LogContext``（contextvars，async 安全）；不可用时
    返回 no-op context manager（降级场景，绑定信息丢失但日志仍正常输出）。

    返回一个 context manager：进入时 bind，退出时自动恢复（防并发污染）。
    """
    # 仅保留非空字段（None / "-" 视为未设置）
    fields = {k: str(v) for k, v in log_ctx.items() if v not in (None, "", "-")}
    if not fields:
        from contextlib import nullcontext

        return nullcontext()

    try:
        from agentos_plugin_sdk.logging import LogContext  # noqa: PLC0415

        return LogContext.scoped(**fields)
    except Exception:  # noqa: BLE001
        from contextlib import nullcontext

        return nullcontext()


def _filter_handler_kwargs(handler: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    """按 handler 签名过滤工具参数，避免内部注入字段污染纯函数工具。

    param_inject 插件会向所有工具参数注入内部上下文字段（parent_agent_level、
    timestamp 等）。task 系工具签名含 **kwargs（VAR_KEYWORD），依赖
    parent_agent_level 做权限校验，必须全量透传；纯函数工具无 **kwargs，
    只传签名中声明的参数名，内部注入字段被过滤。

    Args:
        handler: 工具 handler。
        arguments: 内核透传的工具参数（_log_ctx 已由调用方 pop）。

    Returns:
        过滤后的参数 dict。签名获取失败时回退全量透传（保持旧行为）。
    """
    try:
        sig = inspect.signature(handler)
    except (ValueError, TypeError):
        return arguments
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return arguments
    return {k: v for k, v in arguments.items() if k in sig.parameters}


def _coerce_args_by_schema(schema: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    """按 schema 把字符串数值参数强制转为数值类型。

    LLM 经常把数值参数生成成字符串（如 ``"start_line": "5"``、``"limit": "20"``），
    而 JSON Schema 声明的是 integer/number。SDK 分发层若不转换，handler 内的算术
    或比较（``start_line - 1``、``len(lines) - tail``）会抛 TypeError，导致整段功能
    不可用。仅对 schema 中声明为 integer/number 且实际值为 str 的参数做 best-effort
    转换，转换失败则保留原值（不破坏既有行为，也绝不静默吞掉真实类型错误）。
    """
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(props, dict):
        return arguments
    coerced = dict(arguments)
    for key, decl in props.items():
        if key not in coerced or not isinstance(decl, dict):
            continue
        val = coerced[key]
        if not isinstance(val, str):
            continue
        declared = decl.get("type")
        declared = declared if isinstance(declared, list) else [declared]
        if "integer" in declared:
            try:
                coerced[key] = int(val)
            except (ValueError, TypeError):
                pass
        elif "number" in declared:
            try:
                coerced[key] = float(val)
            except (ValueError, TypeError):
                pass
    return coerced


class KernelChannel:
    """sidecar→内核反向调用通道。

    插件通过 CapabilityHandle.call()/notify() 发起反向调用时，本通道经
    官方 SDK 的连接级 ``Outbound``（与入站共用同一 stdio 连接）发出：

    - request（``send_raw_request``）：method 形如 ``<capability>.<method>``
      （如 ``pipeline-executor.resume``），内核 reader loop 识别后路由到
      CapabilityRouter 并回写响应，SDK dispatcher 自动完成 id 关联。
    - notification（``notify``）：fire-and-forget（如 ``event-bus.emit`` 流式
      chunk 推送），内核不回响应。

    通道在首条入站消息（initialize）到达时由 McpServer 的 middleware 绑定；
    此前调用会抛 RuntimeError（与旧通道"未连接"语义一致）。
    """

    def __init__(self) -> None:
        self._outbound: Any | None = None

    def attach(self, outbound: Any) -> None:
        """绑定连接级 Outbound 通道（由 McpServer middleware 在首条消息时调用）。"""
        self._outbound = outbound

    def is_attached(self) -> bool:
        """通道是否已绑定（initialize 握手后为 True）。"""
        return self._outbound is not None

    def _require_outbound(self) -> Any:
        if self._outbound is None:
            raise RuntimeError("kernel channel not attached (initialize handshake not received)")
        return self._outbound

    async def send_request(self, method: str, params: dict[str, Any], timeout: float | None = None) -> Any:
        """向内核发起一次反向 capability 调用，等待响应。

        Args:
            method: 形如 "pipeline-executor.resume" 的命名空间方法名
            params: 调用参数
            timeout: 等待响应超时（秒）；None 用 CAPABILITY_CALL_TIMEOUT_S
                （86400s，BUG-60 审批族统一值；仅作提示，内核不读）。

        Returns:
            内核返回的 result（dict；内核对非 object 返回值包 {"__raw__": value}
            传输，此处解包还原原始形状——list/标量等）。

        Raises:
            RuntimeError: 内核返回 error、超时（timeout / CAPABILITY_CALL_TIMEOUT_S），
                或通道未绑定（initialize 前）。
        """
        outbound = self._require_outbound()
        try:
            resp = await outbound.send_raw_request(
                method,
                params or {},
                {"timeout": timeout if timeout is not None else CAPABILITY_CALL_TIMEOUT_S},
            )
        except MCPError as e:
            raise RuntimeError(f"kernel capability call failed [{e.error.code}] {method}: {e.error.message}") from None
        # 对称解包（见内核 mcp/client.rs handle_incoming_request）：官方 SDK 的
        # JSONRPCResponse.result 契约是 object，内核把数组/标量包成 {"__raw__": v}
        # 传输。恰好只含 __raw__ 单键的 dict 视为信封还原；真业务数据以其它
        # 键为准，不受影响。
        if isinstance(resp, dict) and set(resp.keys()) == {"__raw__"}:
            return resp["__raw__"]
        return resp

    async def send_notification(self, method: str, params: dict[str, Any]) -> None:
        """向内核发起一次 fire-and-forget 的 capability 通知（不等响应）。

        用于流式 chunk 推送：sidecar 每生成一个 chunk 就发一个 notification，
        内核收到后直接推前端。不等响应避免每个 chunk 阻塞（send_request
        不可用于高频流式）。无 id，内核不回 response。

        Args:
            method: 形如 "event-bus.emit" 的命名空间方法名
            params: 通知参数（如 {"event": "stream_chunk", "thread_id": ..., "chunk": ...}）

        Raises:
            RuntimeError: 通道未绑定（initialize 前）。
        """
        outbound = self._require_outbound()
        await outbound.notify(method, params or {})


class McpServer:
    """MCP 服务端（官方 ``mcp.server.lowlevel.Server`` 门面）。

    把 AgentOSPlugin 注册的 tools / resources / lifecycle handlers 桥接到
    官方 SDK 的 handler 体系，通过 stdio transport 与 Rust 内核 McpClient 对接。

    私有协议扩展的挂接点：
    - initialize 依赖注入：middleware 观察 initialize 原始 params
    - 生命周期通知：``notifications/<hook>`` 自定义通知分发
    - 反向调用通道：initialize 时绑定 KernelChannel
    """

    def __init__(
        self,
        tools: dict[str, ToolDef],
        resources: dict[str, ResourceDef],
        lifecycle_handlers: dict[str, Any],
        on_initialize: Any | None = None,
        kernel_channel: KernelChannel | None = None,
        steps: dict[str, Any] | None = None,
        pipe_hooks: dict[str, list[Any]] | None = None,
        request_handlers: dict[str, tuple[type, Any]] | None = None,
        on_call_config: Any | None = None,
    ) -> None:
        self._tools = tools
        self._resources = resources
        self._lifecycle_handlers = lifecycle_handlers
        self._on_initialize = on_initialize
        self._kernel_channel = kernel_channel
        # 每调用 config 感知回调（AgentOSPlugin._apply_call_config /
        # CohostServer._route_call_config）：调用边界刷新注入配置视图并按需
        # 触发 on_config_changed 钩子；签名 (config, tool_name)，见分发点注释
        self._on_call_config = on_call_config
        self._steps: dict[str, Any] = steps or {}
        self._pipe_hooks: dict[str, list[Any]] = pipe_hooks or {}
        # 同步 handler 串行锁（按插件粒度）：下放线程池后仍保持单插件内调用串行，
        # 避免历史「同步 handler 在事件循环内天然排队」语义被并发打破。
        self._handler_locks: dict[str, asyncio.Lock] = {}
        # 同签名工具失败熔断器（run 生命周期防线③b，监控台账 198-200 轮
        # 91 连败实锤）：失败出口计数，达阈值后失败返回带 retryable:false
        # 聚合诊断；同点成功清零。经 _breaker() 惰性取（测试桩绕过 __init__
        # 时兜底自建），见该方法注释。
        self._failure_breaker: ToolFailureBreaker | None = None
        self._sdk = self._build_sdk_server()
        # AgentOS 私有扩展请求（如合宿 agentos/reload_member）：方法名 →
        # (params 模型, handler)。模型校验同官方 handler 体系；原始 mapping
        # 经 ctx.params 取（模型只声明 _meta，自定义字段不落模型）。
        for method, (params_type, handler) in (request_handlers or {}).items():
            self._sdk.add_request_handler(method, params_type, handler)

    # ── 官方 SDK 装配 ────────────────────────────────────

    def _build_sdk_server(self) -> Server:
        """构建官方 low-level Server 并挂接 AgentOS 私有扩展。"""
        server: Server = Server(
            SERVER_NAME,
            version=SERVER_VERSION,
            on_list_tools=self._on_list_tools,
            on_call_tool=self._on_call_tool,
            on_list_resources=self._on_list_resources,
            on_read_resource=self._on_read_resource,
        )
        server.middleware.append(self._kernel_bridge_middleware)
        for event in LifecycleEvent:
            server.add_notification_handler(
                f"notifications/{event.value}",
                types.NotificationParams,
                self._make_lifecycle_handler(event.value),
            )
        return server

    async def _kernel_bridge_middleware(self, ctx: Any, call_next: Any) -> Any:
        """AgentOS 私有扩展与官方协议的桥接 middleware。

        覆盖每条入站消息（含 initialize）：

        1. 首条消息到达时，把连接级 Outbound 绑定到 KernelChannel（此后插件
           可发起反向 capability 调用）。stdio 单连接生命周期内只需绑一次。
        2. initialize 握手时，把原始 params（内核附送 capabilities/config 自定义
           字段，pydantic 模型会忽略、原始 mapping 保留全量）回调给
           ``on_initialize`` 完成依赖注入。

        注意：initialize 由官方 runner inline 处理（读循环停靠等待），此处
        绝不能 await 反向请求（会死锁）——仅做同步引用记录，安全。
        """
        if self._kernel_channel is not None and not self._kernel_channel.is_attached():
            # ServerSession 未公开 connection，经 _connection 取连接级通道
            # （与 ServerSession.send_request 无 related_request_id 时同一通道）。
            connection = getattr(ctx.session, "_connection", None)
            if connection is not None:
                self._kernel_channel.attach(connection.outbound)

        if ctx.method == "initialize" and self._on_initialize is not None:
            raw = dict(ctx.params) if ctx.params else {}
            self._on_initialize(raw)

        return await call_next(ctx)

    # ── tools/list · tools/call ──────────────────────────

    async def _on_list_tools(self, ctx: Any, params: Any) -> types.ListToolsResult:
        """tools/list——返回已注册工具（schema 以 ToolDef 声明为准，不从签名推导）。

        output_schema 经 MCP 标准 ``outputSchema`` 字段下发（2025-06-18 结构化输出），
        但仅限根 ``type: "object"`` 的声明（MCP 线格式约束，见
        ``_object_output_schema``）；render 意图经 ``_meta`` 透传（协议安全通道）。
        声明了 output_schema 的工具，description 追加单行输出契约摘要——消费端
        （模型/客户端）不读结构化字段也能知道输出形状（task_dsh_plugin_adapter
        任务 1）。
        """
        tools: list[types.Tool] = []
        for td in self._tools.values():
            tool = types.Tool(
                name=td.name,
                description=_augment_description(td.description, td.output_schema),
                input_schema=td.schema,
            )
            output_schema = _object_output_schema(td.output_schema)
            if output_schema is not None:
                tool.output_schema = output_schema
            elif td.output_schema is not None:
                # 非 object 声明不下发（否则整组 tools/list 非法）；留痕定位声明
                # 缺陷——真实输出形状仍在 description 的契约摘要里。
                logger.warning(
                    "[mcp] 工具 %s 的 output_schema 根 type=%r 非 object，"
                    "MCP outputSchema 不下发（契约摘要见 description）",
                    td.name,
                    td.output_schema.get("type"),
                )
            if td.render is not None:
                tool.meta = {"render": td.render}
            tools.append(tool)
        return types.ListToolsResult(tools=tools)

    async def _on_call_tool(self, ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        """tools/call——调用指定工具并返回结果（原始 dict 分发层见 _handle_tools_call）。"""
        return await self._handle_tools_call({"name": params.name, "arguments": dict(params.arguments or {})})

    def _breaker(self) -> ToolFailureBreaker:
        """同签名失败熔断器（惰性单例）。

        __init__ 正常装配 ``_failure_breaker``；测试桩绕过 ``__init__`` 构造
        （test_env_face.py 风格 _FakeServer）时此处兜底自建，分发路径不因
        缺属性而炸。
        """
        breaker = getattr(self, "_failure_breaker", None)
        if breaker is None:
            breaker = ToolFailureBreaker()
            self._failure_breaker = breaker
        return breaker

    def _tool_failure_result(self, name: str, error_code: str, base_error: str) -> types.CallToolResult:
        """工具分发失败出口单点（run 生命周期防线③）。

        三件事一次做齐：①env_face 增强（原错误保留 + 执行面定向诊断，失败
        返回自包含「在哪执行+意味着什么+怎么修」）；②同签名失败计数（熔断
        阈值面）；③熔断标记态（计数已达阈值）追加聚合诊断 + ``retryable:
        False`` 语义标记（强制熔断上报——调用照常执行，标记只升级失败返回，
        修复后的首次调用仍可到达并清零计数）。
        """
        breaker = self._breaker()
        breaker_open = breaker.breaker_open(name)
        breaker.record_failure(name, f"{error_code}: {base_error}")
        from agentos_plugin_sdk.env_face import enrich_error_message

        error_text = enrich_error_message(base_error)
        if breaker_open:
            error_text = f"{error_text}\n{breaker.aggregated_diagnosis(name)}"
            logger.error(
                "[mcp] 工具 %s 失败（连败 %d 达熔断阈值 %d，已带 retryable=false）: %s",
                name,
                breaker.streak(name),
                breaker.threshold,
                base_error,
            )
        else:
            logger.error("[mcp] 工具 %s 执行失败（已附执行面诊断）: %s", name, error_text)
        payload: dict[str, Any] = {
            "success": False,
            "error": error_text,
            "error_code": error_code,
        }
        if breaker_open:
            payload["retryable"] = False
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=json.dumps(payload, default=str),
                )
            ],
            is_error=True,
        )

    def _mark_business_failure(self, name: str, result: dict[str, Any]) -> dict[str, Any]:
        """业务级 ``success: False`` 结果的增强面（防线③①：结构化失败返回过
        env_face）+ 熔断计数（与异常出口同签名同阈值；91 连败事故形态正是
        业务级失败——工具执行返回失败信封而非抛异常）。

        豁免（2026-11-24 裁定，承接 duplicate_check 2026-11-11 同一信号）：
        信封 metadata 带 int ``exit_code`` = 命令进程已跑完且退出码非零——
        失败语义在命令本身（grep 无匹配、目录不存在、测试失败），不是工具
        可用性问题：信封原样透传，不过 env_face 增强、不计熔断连败。
        spawn/依赖类失败（SPAWN_NO_FIRST_LINE/BACKEND_UNHEALTHY 等无
        exit_code）保持全能力：增强 + 计数 + 达阈值带 retryable=False。

        不改 is_error（保持 False）：内核 normalize 按 success 字段判失败，
        结构化增强字段（retryable/聚合诊断）随 dict 原样透传到 agent。
        """
        metadata = result.get("metadata")
        exit_code = metadata.get("exit_code") if isinstance(metadata, dict) else None
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            return result
        breaker = self._breaker()
        breaker_open = breaker.breaker_open(name)
        error_val = result.get("error")
        breaker.record_failure(
            name,
            error_val if isinstance(error_val, str) and error_val else json.dumps(result, default=str),
        )
        marked = dict(result)
        if isinstance(error_val, str) and error_val:
            from agentos_plugin_sdk.env_face import enrich_error_message

            error_val = enrich_error_message(error_val)
        if breaker_open:
            error_val = f"{error_val if error_val else ''}\n{breaker.aggregated_diagnosis(name)}".strip()
            marked["retryable"] = False
        if error_val:
            marked["error"] = error_val
        return marked

    async def _handle_tools_call(self, params: dict[str, Any]) -> types.CallToolResult:
        """分发 tools/call 到已注册 handler（保留旧分发语义，供单测直调）。

        约定字段优先（提案 §3.4/§3.6，与 ``tool_call_json`` 同构先例的第二次
        应用）：config 携带 ``_step_method``/``_pipe_hook`` 时，本次调用是
        具名步骤/管道钩子，直接按注册表分发，不落入工具表。
        """
        name = params.get("name", "")
        arguments = dict(params.get("arguments") or {})

        # 反向调用身份透传（刀1）：内核在 invocation arguments 顶部注入
        # `_identity`（执行上下文身份原头，tenant_id/session_id）。此处捕获到
        # contextvar（官方 dispatcher 每消息独立 task，天然 per-invocation
        # 隔离），该次调用内发起的 capability 反调自动回带 `_tenant_id`/
        # `_session_id`（plugin._make_call_fn 出站附加）；调用边界 finally 复位
        # 防跨调用残留。保留键即刻从 arguments 移除，不泄漏给任何分发路径
        # （工具/具名步骤/管道钩子）的 handler 参数。
        identity_token = bind_reverse_call_identity(arguments.pop("_identity", None))
        try:
            return await self._dispatch_tools_call(name, arguments)
        finally:
            reset_reverse_call_identity(identity_token)

    async def _invoke_tool_handler(self, name: str, handler: Any, kwargs: dict[str, Any]) -> Any:
        """工具 handler 调用：协程函数直接 await，同步函数下放线程池。"""
        return await self._invoke_callable(name, handler, **kwargs)

    async def _invoke_callable(self, lock_key: str, handler: Any, *args: Any, **kwargs: Any) -> Any:
        """调用可能同步阻塞的 handler，不冻住事件循环。

        同步 handler 直接在事件循环执行时，长阻塞（评估器 subprocess、目录
        全扫等）会冻住合宿宿主心跳；watchdog 30s 判停滞后整组 ``os._exit``，
        同宿无关成员（如 llm 服务）在飞调用全部 ``response channel closed``。
        下放线程池保证事件循环持续打点；按 ``lock_key``（合宿为 plugin_id）
        的异步串行锁保持单插件内「同步 handler 天然排队」的既有语义。
        """
        if inspect.iscoroutinefunction(handler):
            return await handler(*args, **kwargs)
        async with self._handler_lock(lock_key):
            result = await asyncio.to_thread(handler, *args, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result

    def _handler_lock(self, lock_key: str) -> asyncio.Lock:
        """同步 handler 串行锁：合宿工具名 ``{plugin_id}.{tool}`` 按插件聚合。"""
        key = lock_key.split(".", 1)[0] if "." in lock_key else lock_key
        lock = self._handler_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._handler_locks[key] = lock
        return lock

    async def _dispatch_tools_call(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        """tools/call 主体（身份绑定后）：约定分发 → 工具表分发。"""

        # 配置变更感知（调用边界，先于任何分发）：内核每调用现算注入 config，
        # 此处刷新插件配置视图并按需触发 on_config_changed 钩子。回调签名
        # (config, tool_name)：独占形态全体工具同属本插件（忽略 tool_name）；
        # 合宿形态按工具名 `{plugin_id}.` 前缀路由到属主成员（每调用配置按
        # 调用方成员现算，不路由则成员配置冻结在握手快照——2026-09-29
        # security_rules 注入链失效直接根因之一）。
        if self._on_call_config is not None:
            await self._on_call_config(arguments.get("config"), name)

        convention = await self._dispatch_convention(arguments)
        if convention is not None:
            return convention

        td = self._tools.get(name)
        if td is None:
            raise MCPError(code=INVALID_PARAMS, message=f"tool not found: {name}")

        # 内核在 tool_args 注入 _log_ctx（per-request 上下文：pipeline_id 等）。
        # 在调 handler 前绑定到日志上下文（contextvars，async 安全），请求结束自动恢复。
        # 从 arguments 移除，避免作为工具参数传给 handler（handler 只期望 state/config）。
        log_ctx = arguments.pop("_log_ctx", None) or {}

        with _bind_log_context(log_ctx):
            arguments = _coerce_args_by_schema(td.schema, arguments)
            kwargs = _filter_handler_kwargs(td.handler, arguments)
            # 预校验形参绑定：必填参数缺失时（如 trigger_review 的 task_id 未到达
            # sidecar），Python 会在调用处抛裸 TypeError（"missing positional
            # argument"）。提前用 signature.bind 探测并转为结构化错误，避免崩溃
            # 冒泡为未捕获异常。bind 只校验形参绑定、不执行 handler 体，因此不会
            # 吞掉 handler 内部的真实 TypeError。签名不可内省（部分内置/动态
            # handler，inspect 抛 ValueError）时跳过，回退到直接调用。
            try:
                inspect.signature(td.handler).bind(**kwargs)
            except ValueError:
                pass
            except TypeError as e:
                logger.warning("[mcp] 工具 %s 参数绑定失败: %s | kwargs=%s", name, e, list(kwargs))
                # 结构化失败出口过 env_face 增强 + 熔断计数（防线③，与异常
                # 出口同签名——参数绑定失败是确定性失败，必计入）。
                return self._tool_failure_result(name, "INVALID_ARGUMENTS", f"参数不匹配: {e}")
            try:
                result = await self._invoke_tool_handler(name, td.handler, kwargs)
            except Exception as exc:
                # 工具契约增强（用户裁定 2026-11-15）：失败返回必须自包含「在哪执行
                # + 这错意味着什么 + 怎么修」——单点包装（一处修全部工具受益），
                # 内核零改动。不吞异常语义：错误文本原样保留，仅追加执行面档案与
                # 命中修复提示。熔断计数与标记见 _tool_failure_result（防线③）。
                return self._tool_failure_result(name, "TOOL_EXECUTION_FAILED", f"{type(exc).__name__}: {exc}")

        # ToolResult 等携带 to_dict() 的结果对象必须序列化为 JSON 对象
        # （内核 invoker 按 content[0].text 的 JSON 对象解析 success/output/metadata），
        # 否则 default=str 会退化成字符串，丢失结构。
        if hasattr(result, "to_dict") and callable(result.to_dict):
            result = result.to_dict()

        # 业务级失败信封（success: False）：env_face 增强 + 熔断计数/标记
        # （防线③①+③②）；其余完成态（含非 dict 业务数据——内核包 success
        # 信封）按成功清零同签名计数。
        if isinstance(result, dict) and result.get("success") is False:
            result = self._mark_business_failure(name, result)
        else:
            self._breaker().record_success(name)

        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result, default=str))],
            is_error=False,
        )

    # ── 约定字段分发（步骤服务化，提案 §3.4/§3.6）─────────

    async def _dispatch_convention(self, arguments: dict[str, Any]) -> types.CallToolResult | None:
        """按 config 中的约定字段分发具名步骤/管道钩子；无约定字段返回 None。

        内核把调用意图注入 ``arguments["config"]``：
        - ``_step_method``：具名步骤调用。命中已注册 handler → 以
          state/config 原样调用；未命中 → 抛 StepNotFoundError（fail-closed，
          文案含步骤名与已注册清单），绝不静默退回默认 execute。
        - ``_pipe_hook``：管道钩子调用，分发到该事件的注册 handler 列表，
          收集非空返回。
        - 均未注入：返回 None，调用方走原默认工具分发路径（存量插件零感知）。
        """
        config = arguments.get("config")
        if not isinstance(config, dict):
            return None

        step_name = config.get(_STEP_METHOD_KEY)
        if isinstance(step_name, str):
            return await self._dispatch_step(step_name, arguments)

        hook_spec = config.get(_PIPE_HOOK_KEY)
        if isinstance(hook_spec, dict):
            return await self._dispatch_hook(hook_spec, arguments)

        return None

    async def _dispatch_step(self, step_name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        """具名步骤分发：命中注册表直接调用；未注册抛 StepNotFoundError。"""
        from agentos_plugin_sdk.exceptions.step import StepNotFoundError

        handler = self._steps.get(step_name)
        if handler is None:
            raise StepNotFoundError(step_name, declared_steps=sorted(self._steps))
        result = await self._invoke_callable(
            f"step:{step_name}", handler, arguments.get("state"), arguments.get("config")
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result, default=str))],
            is_error=False,
        )

    async def _dispatch_hook(self, hook_spec: dict[str, Any], arguments: dict[str, Any]) -> types.CallToolResult:
        """管道钩子分发：``_pipe_hook = {"event": <str>, "payload": {...}}``。

        payload 优先取约定字段（内核经 config 注入），缺省回退到 execute 的
        ``arguments`` 直传负载（与约定字段注入点无关的旧式调用形态）。
        """
        event = hook_spec.get("event")
        payload = hook_spec.get("payload")
        if isinstance(payload, dict):
            results = await self.dispatch_pipe_hook(str(event), payload)
        else:
            results = await self.dispatch_pipe_hook(str(event), dict(arguments))
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(results, default=str))],
            is_error=False,
        )

    async def dispatch_pipe_hook(self, event: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """公开分发入口：顺序 await 该事件的全部钩子 handler，收集非空返回。

        结构化否决指令（``{"decision": "terminate", "reason": ...}``）与普通
        观察结果同列返回，多决策并存由内核裁决；无注册者返回空列表。
        """
        return await dispatch_pipe_hook_registry(self._pipe_hooks, event, payload)

    async def _on_list_resources(self, ctx: Any, params: Any) -> types.ListResourcesResult:
        """resources/list——返回已注册资源。"""
        resources = [
            types.Resource(
                uri=rd.uri,
                name=rd.name or rd.uri,
                description=rd.description or None,
                mime_type=rd.mime_type,
            )
            for rd in self._resources.values()
        ]
        return types.ListResourcesResult(resources=resources)

    # ── resources/read ───────────────────────────────────

    async def _on_read_resource(self, ctx: Any, params: types.ReadResourceRequestParams) -> types.ReadResourceResult:
        """resources/read——读取指定资源。"""
        return await self._handle_resources_read({"uri": str(params.uri)})

    async def _handle_resources_read(self, params: dict[str, Any]) -> types.ReadResourceResult:
        """分发 resources/read（保留旧分发语义，供单测直调）。"""
        uri = params.get("uri", "")
        rd = self._resources.get(uri)
        if rd is None:
            raise MCPError(code=INVALID_PARAMS, message=f"resource not found: {uri}")

        result = rd.handler()
        if asyncio.iscoroutine(result):
            result = await result

        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri=uri,
                    mime_type=rd.mime_type,
                    text=json.dumps(result, default=str),
                )
            ],
        )

    # ── 生命周期通知 ─────────────────────────────────────

    def _make_lifecycle_handler(self, event_value: str) -> Any:
        """构造 notifications/<hook> 处理器（闭包捕获事件名）。

        params 从 ctx.params 原始 mapping 读取——内核推送的 config/tags 是
        任意 JSON，NotificationParams 模型只声明 _meta，校验模型会丢弃
        其余字段。
        """

        async def _handler(ctx: Any, params: Any) -> None:
            handler = self._lifecycle_handlers.get(event_value)
            if handler is None:
                return
            raw = dict(ctx.params) if ctx.params else {}
            result = handler(raw)
            if asyncio.iscoroutine(result):
                await result

        return _handler

    async def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        """分发生命周期通知（保留旧入口，供单测直调）。

        非生命周期方法（含协议通知 notifications/initialized）安全忽略。
        """
        event_map = {
            "notifications/on_load": LifecycleEvent.ON_LOAD,
            "notifications/on_unload": LifecycleEvent.ON_UNLOAD,
            "notifications/on_pipeline_start": LifecycleEvent.ON_PIPELINE_START,
            "notifications/on_pipeline_end": LifecycleEvent.ON_PIPELINE_END,
            "notifications/on_error": LifecycleEvent.ON_ERROR,
            "notifications/domain_event": LifecycleEvent.DOMAIN_EVENT,
        }

        event = event_map.get(method)
        if event is None:
            return

        handler = self._lifecycle_handlers.get(event.value)
        if handler is not None:
            result = handler(dict(params))
            if asyncio.iscoroutine(result):
                await result

    # ── 启动 ─────────────────────────────────────────────

    async def run(self) -> None:
        """启动服务端——官方 stdio transport，阻塞运行直到 stdin EOF。

        Windows 兼容由官方 stdio_server 保证：底层以线程池包裹阻塞 IO，
        不依赖 ProactorEventLoop 的 pipe 支持；服务期间 fd0/fd1 重定向
        （fd1 → stderr 副本），插件代码的 stray print 不会污染协议通道。
        """
        async with stdio_server() as (read_stream, write_stream):
            await self._sdk.run(
                read_stream,
                write_stream,
                self._sdk.create_initialization_options(),
                raise_exceptions=False,
            )
