"""LLM Adapter 中间层 — 网关编排面（KeyPool 聚合 / 预算 / 冷却 / 兜底链）。

流消费机器（``LLMResponse`` / ``_StreamState`` / 消费基类 /
``StreamCancelledError`` / ``_prefetch_first_chunk`` / ``_await_with_escape``
等线材消费机）已收敛至 Tier1 共享件 ``plugins/shared/_llm_wire_stack/``
（㉛批 4，经 ``_root_api`` 显式出口消费；复制件 ``wire_client`` /
``adapter_minimax`` / ``provider_adapters`` 同批退役）。
``KeyPoolAdapter`` 改继承共享件基类 ``WireStreamAdapter``，流式/非流式
消费编排走基类；本文件只留网关编排面：KeyPool 逐 key 重试 + SERVICE_DOWN
加试位 + 拨号拒绝族快退避 + 兜底全程预算（L3）+ provider 插件契约分支
（via=plugin）+ prompt 审计出站。

KeyPool 场景：
- 请求前从 KeyPool 选一个最优 key（余量最多）
- 通过该 key 的信号量控制并发
- 成功后记录 usage，429 后冷却该 key
- key 全败后走自路由兜底链（fallback_chain）

无 KeyPool 的 provider 走自路由兜底链（不限流）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time as _time
from logging.handlers import RotatingFileHandler
from typing import Any

import _root_api
import httpx
from plugin_response_replay import AggregatedChunkStream, aggregated_as_raw

from agentos_plugin_sdk.diagnostics_settings import (
    read_diagnostics,
    user_root,
)
from agentos_plugin_sdk.error_classifier import ErrorKind, classify_error

logger = logging.getLogger(__name__)

# E2 显式出口（批 4 单源）：线材机器共享件模块绑定经 _root_api 出口取包模块
# 对象（PEP 562 转发；模块级别名持有对象引用，属性面与 from-import 同观感）。
_wire_stack = _root_api._llm_wire_stack
# 基类/流状态单名别名（批 4）：共享件出口是 PEP 562 动态面（_root_api.__getattr__
# 转发），mypy 对类型上下文（基类/注解/别名右侧）中的点分属性链按符号表整名
# 查找，静态不可见即报 name-defined/valid-type——运行时同一对象，行为零影响，
# inline ignore 带码标注此缝。
_WireStreamAdapter = _wire_stack.WireStreamAdapter  # type: ignore[name-defined]
_StreamState = _wire_stack.stream._StreamState  # type: ignore[name-defined]  # noqa: SLF001

# （payload 诊断捕获在 wire 层构造点就近落盘，见 _wire_stack.capture_payload_diag）

_prompt_logger = logging.getLogger(__name__ + "._prompt")
_prompt_logger.propagate = False


# 兜底全程预算（L3 公式运行时镜像，ADR 2026-11-05-timeout-taxonomy-and-merge）：
# 跳数 × 单跳界 ≤ 声明预算——兜底循环内剩余预算不足一跳时按结构化失败收尾，
# 防「逐跳烧预算撞传输界」的同族倒挂。静态对表门禁 =
# scripts/check_llm_call_timeout_formula.py（本常数与其缺省同源，改须双边）。
_BUDGET_SLOT_WAIT_SECS: float = 60.0  # B5 key 槽排队界（key_pool.acquire_slot 缺省同值）
_BUDGET_MARGIN_SECS: float = 60.0  # 余量


def _declare_fallback_budget(hops: int, per_hop: float) -> float:
    """L3 公式求值：跳数 × 单跳界 + 跳数 × B5 排队界 + 余量（与静态门禁同形）。"""
    return hops * per_hop + hops * _BUDGET_SLOT_WAIT_SECS + _BUDGET_MARGIN_SECS


def _parse_per_hop(kwargs: dict[str, Any]) -> float:
    """单跳界解析：kwargs["timeout"] 由上层按阶段显式注入（流式=首块窗 /
    非流式=整体窗）；非数值形态落 180s 兜底（与直连路径同值）。"""
    try:
        return float(kwargs.get("timeout") or 180.0)
    except (TypeError, ValueError):
        return 180.0


class _PluginProviderFailure(RuntimeError):
    """provider 插件失败契约异常（自带结构化分类，不过文本猜测）。

    DSH bounded-llm-request-recovery 对齐：失败归一 JSON 载荷
    {code, message, retry_after?, request_id?}，重试/冷却策略留网关。
    kind/retry_after 直接供 KeySlot.handle_error 的 ErrorInfo 消费。
    """

    _KIND_MAP = {
        "rate_limit": "rate_limit",
        "quota": "quota",
        "auth": "auth",
        "service_down": "service_down",
        "bad_request": "bad_request",
    }

    def __init__(self, model_id: str, failure: dict[str, Any]) -> None:
        from agentos_plugin_sdk.error_classifier import ErrorKind  # noqa: PLC0415

        code = str(failure.get("code") or "service_down")
        kind_map = {
            "rate_limit": ErrorKind.RATE_LIMIT,
            "quota": ErrorKind.QUOTA_EXHAUSTED,
            "auth": ErrorKind.AUTH_FAILED,
            "service_down": ErrorKind.SERVICE_DOWN,
            "bad_request": ErrorKind.BAD_REQUEST,
        }
        self.code = code if code in self._KIND_MAP else "service_down"
        self.kind = kind_map.get(self.code, ErrorKind.SERVICE_DOWN)
        self.retry_after = failure.get("retry_after")
        self.failure = dict(failure)
        self.model_id = model_id
        message = str(failure.get("message") or f"provider 插件调用失败: {self.code}")
        super().__init__(f"[llm_failure code={self.code}] {message}")


class _BudgetExhaustedFailure(_PluginProviderFailure):
    """L3 预算收尾终态：剩余预算不足一跳的结构化失败（类型面可辨，防文本嗅探）。

    兜底循环预算耗尽时的 deliberate 终态——tail 异常裁决必须让它胜出
    （裸 last_exc 替换掉它 = 撞传输界形态回归）。
    """


def _budget_exhausted(model_id: str, message: str) -> _BudgetExhaustedFailure:
    """构造预算收尾终态（消息含剩余/单跳界数值供归因）。"""
    return _BudgetExhaustedFailure(model_id, {"code": "service_down", "message": message})


#: SERVICE_DOWN 加试位（2026-11-06 装机实证：单 key 泳道 max_retries=len(slots)=1，
#: SERVICE_DOWN 池内零重试——「退避重试 (attempt 1/1)」名不副实，CPA 上游泳道
#: 拨号拒绝全天直接判死）。加试位仅供 SERVICE_DOWN 消费（循环头闸门执法），
#: 其余错误类到槽位数即快败，重试面与原 len(slots) 语义一致。
_SERVICE_DOWN_EXTRA_ATTEMPTS = 2
#: 拨号拒绝族退避：毫秒级确死且零副作用，指数梯度不换概率；亚秒级快退避让
#: 第二发立刻吃对端的换道/冷却收益。
_CONN_REFUSED_BACKOFF_S = 0.3
#: 拒连正文标记。CPA 自身拒连 = httpx.ConnectError；CPA 上游泳道拒连 = wire 500
#: 内嵌拨号错误正文——后者状态码与普通 500 同形，只能认正文区分。
_CONN_REFUSED_MARKERS: tuple[str, ...] = (
    "dial tcp",
    "connectex",
    "connection refused",
    "econnrefused",
)


def _is_conn_refused(exc: BaseException) -> bool:
    """拨号拒绝族判定：本机或上游建连被拒（重试零成本、恢复靠对端换道）。"""
    if isinstance(exc, httpx.ConnectError):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in _CONN_REFUSED_MARKERS)


def _slot_cooling(slot: Any) -> bool:
    """槽位冷却判定（KeySlot.is_cooling 为 property；测试桩缺席视为未冷却）。"""
    return bool(getattr(slot, "is_cooling", False))


def _sync_prompt_handlers() -> None:
    """惰性初始化 prompt 审计 logger 的独立文件 handler。

    与 _diag_logger 不同，这里挂独立的 RotatingFileHandler（不复用父 logger 的
    handler），确保即便父 logger 未被 setup_logging 配置，prompt 审计仍能落盘。
    幂等：已挂则跳过。
    """
    if _prompt_logger.handlers:
        return
    # 落盘路径：优先 env AGENTOS_LOG_PROMPT_FILE，默认用户空间 logs/prompt_audit.log
    # （SDK user_root 单源；cwd/位置推导已退役——sidecar cwd 漂移会让审计日志
    # 落到任意插件目录，裁定 2026-11-02）
    log_path = os.getenv("AGENTOS_LOG_PROMPT_FILE") or _resolve_prompt_log_path()
    try:
        os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
        handler = RotatingFileHandler(
            log_path, maxBytes=20 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        _prompt_logger.addHandler(handler)
        _prompt_logger.setLevel(logging.DEBUG)
    except OSError:
        # 路径不可写时静默降级（不阻断 LLM 调用主路径）。
        _prompt_logger.disabled = True


def _resolve_prompt_log_path() -> str:
    """prompt_audit.log 路径（SDK user_root 单源）：用户空间 logs/ 下。

    cwd 向上探测 data/logs 已退役（裁定 2026-11-02，与 payload_diag 同刀）：
    sidecar cwd 漂移会让审计日志落到任意插件目录，用户空间是日志唯一锚。
    """
    return str(user_root() / "logs" / "prompt_audit.log")


# ── 脱敏 ────────────────────────────────────────────────────
# 请求体含 api_key、用户隐私。基础脱敏：掩码常见密钥/token 形态。
# 非穷举——文档明确警告"开启=信任本地存储"，PII 库可后续接入。
_REDACT_PATTERNS = [
    # OpenAI/Anthropic 风格 key：sk-... / sk-ant-...（保留前 6 位）
    (re.compile(r"(sk-[A-Za-z0-9]{4})[A-Za-z0-9_-]+"), r"\1..."),
    # Bearer token（保留前 8 位）
    (re.compile(r"(Bearer\s+[A-Za-z0-9._-]{6})[A-Za-z0-9._-]+"), r"\1..."),
    # "api_key": "value" / api_key=value 形式（值替换为掩码）
    (re.compile(r'("(?:api_key|api-key|apikey|authorization)"\s*:\s*")[^"]+(")'), r"\1***\2"),
]


def _redact_prompt(text: str) -> str:
    """对序列化后的 prompt 文本做基础脱敏。"""
    for pattern, repl in _REDACT_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def _log_prompt_body(model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, **kwargs: Any) -> None:
    """记录完整 prompt 请求体到审计日志（开关关闭时零开销直接返回）。

    在 completion() provider 适配后、stream 分发前调用，记录的是真正发往远端
    API 边界的请求体。kwargs 中的 api_key 等敏感值一并记录但经脱敏。
    """
    if not read_diagnostics()["prompt_audit"]:
        return
    _sync_prompt_handlers()
    if _prompt_logger.disabled:
        return
    payload = {
        "model": model,
        "messages": messages,
        "tools": tools,
        # kwargs 含 temperature/max_tokens/api_base/api_key 等——脱敏后记录
        "params": {k: v for k, v in kwargs.items() if k not in ("on_chunk",)},
    }
    serialized = json.dumps(payload, ensure_ascii=False, default=str)
    _prompt_logger.debug("PROMPT %s", _redact_prompt(serialized))


# ---------------------------------------------------------------------------
# KeyPool 适配器 — 多 key 聚合 + RPM 限流 + 薄客户端直连
# ---------------------------------------------------------------------------


class KeyPoolAdapter(_WireStreamAdapter):  # type: ignore[valid-type,misc]
    """基于 KeyPool 的 LLM 调用适配器（消费编排继承共享件 WireStreamAdapter）。

    按 API key 做并发控制（一个 key 一个信号量 + RPM + 配额）。

    多 key 场景下：
    - 请求前从 KeyPool 选一个最优 key（余量最多）
    - 通过该 key 的信号量控制并发
    - 成功后记录 usage，429 后冷却该 key
    - key 全败后走自路由兜底链（fallback_chain）

    无 KeyPool 的 provider 走自路由兜底链（不限流）。
    """

    def __init__(
        self,
        router: Any,
        *,
        default_max_concurrent: int = 2,
    ) -> None:
        self._router = router
        self._default_max_concurrent = default_max_concurrent
        # provider 插件契约调用方（2026-11-04 网关化第二步）：server 层注入，
        # 形态 async (ns, method, params, timeout=None) -> dict；None = 未注入
        # （via=plugin 模型调用时 fail-closed）。
        self._plugin_provider_caller: Any = None

    def set_plugin_provider_caller(self, caller: Any) -> None:
        """注入 provider 插件契约调用方（server on_load 装配）。"""
        self._plugin_provider_caller = caller

    def _resolve_provider(self, model: str) -> str:
        """从 model_id 查找 provider 名称。

        优先用 router_factory 的映射表（model_id → provider），
        未命中映射表按 model id 直查。
        """
        from router_factory import (  # noqa: PLC0415
            get_key_pool,
            get_provider_for_model,
        )

        # 去掉 provider 前缀（"zai/glm-5.1" → "glm-5.1"）
        model_id = model.split("/", 1)[1] if "/" in model else model

        # 直接查映射表
        provider = get_provider_for_model(model_id)
        if provider and get_key_pool(provider):
            return provider
        return ""

    def _extract_model_name(self, kwargs: dict[str, Any]) -> str:
        """从 kwargs 中提取 model_name（去掉 provider 前缀）。"""
        model = kwargs.get("model", "")
        if "/" in model:
            return model.split("/", 1)[1]
        return model

    def _hops_for_model(self, model_id: str) -> int:
        """本次调用的兜底全程跳数（L3 预算面输入）。

        跳数 = key 槽数（逐 key 重试）+ 1（key 全败后的自路由兜底首候选）+
        len(兜底链)——与 _do_completion/_route_call 的实际循环展开一一对应。
        """
        from router_factory import (  # noqa: PLC0415
            get_fallback_models,
            get_key_pool,
            get_provider_for_model,
        )

        provider = get_provider_for_model(model_id)
        pool = get_key_pool(provider) if provider else None
        slots_n = len(pool.slots) if pool else 0
        return slots_n + 1 + len(get_fallback_models(model_id))

    async def _establish_first_chunk(
        self,
        model: str,
        call_kwargs: dict[str, Any],
        first_chunk_timeout: float,
        *,
        total_budget: float | None = None,
        abort_event: asyncio.Event | None = None,
    ) -> tuple[Any, Any]:
        """establish 伞预算展宽（L3 运行时镜像）+ 预算面注入。

        基类单窗伞（= 单跳首块界）会把首跳超时后的全部重试饿死——多 key ×
        兜底链的逐跳重试需要 跳数 × 首块窗 + 跳数 × B5 + 余量 的全程预算；
        同一 deadline 注入 call_kwargs 供 _do_completion/_route_call 循环内
        做「剩余预算不足一跳 → 结构化收尾」检测。显式 total_budget（基类
        契约参数）作为预算下限被采纳。abort_event（调用方停止信号）原样
        透传基类——取消穿透逐 key 重试树，首 token 预取期间停止即时生效。
        """
        model_id = model.split("/", 1)[1] if "/" in model else model
        budget = _declare_fallback_budget(self._hops_for_model(model_id), first_chunk_timeout)
        if total_budget is not None:
            budget = max(budget, total_budget)
        call_kwargs["_budget_deadline"] = _time.monotonic() + budget
        return await super()._establish_first_chunk(
            model, call_kwargs, first_chunk_timeout, total_budget=budget, abort_event=abort_event
        )

    async def _consume_stream(
        self,
        response: Any,
        first_chunk: Any,
        state: _StreamState,  # type: ignore[valid-type]
        model: str,
        inter_chunk_timeout: float,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        """via=plugin 聚合重放流：provider 侧退化标记并入本状态，其余照基类消费。

        重放流的内容已整体到达，无从中途截断，也就不产 "stop" 信号——provider
        回传的 ``stream_repetition`` 不并入就会丢（网关不吞 provider 侧的退化信号）。
        """
        aggregated = getattr(response, "aggregated", None)
        if getattr(aggregated, "stream_repetition", False):
            state.stream_repetition = True
        await super()._consume_stream(
            response, first_chunk, state, model, inter_chunk_timeout, cancel_event=cancel_event
        )

    # ─────────── provider 插件契约分支（2026-11-04 网关化第二步） ───────────

    @staticmethod
    def _plugin_failure_exc(model_id: str, failure: dict[str, Any]) -> Any:
        """llm_failure{code,message,...} → 自有失败异常（带 ErrorKind 供冷却机）。

        DSH bounded-llm-request-recovery 对齐：失败归一 JSON 载荷，重试/冷却
        策略留网关——本异常携带结构化 kind，插件分支循环直接消费（不过
        classify_error 文本猜测）。
        """
        return _PluginProviderFailure(model_id, failure)

    @staticmethod
    def _plugin_response(data: dict[str, Any]) -> Any:
        """契约聚合响应 → LLMResponse（网关用量/结果组装照常消费）。

        ``stream_repetition`` 由 provider 插件按契约回传（插件侧共享翻译器
        判定后在 translate 后收流并把标记写进聚合响应），网关据此对上层
        如实透出，不吞 provider 侧的退化信号。
        """
        return _wire_stack.LLMResponse(
            text=data.get("text"),
            tool_calls=data.get("tool_calls") or [],
            thinking_text=data.get("thinking_text"),
            usage=data.get("usage") or {},
            finish_reason=data.get("finish_reason") or "stop",
            stream_repetition=bool(data.get("stream_repetition", False)),
        )

    async def _call_plugin_provider(
        self,
        model_id: str,
        *,
        route: dict[str, str],
        pool: Any,
        **kwargs: Any,
    ) -> Any:
        """via=plugin 模型的契约调用（传输在插件，池化/兜底/冷却在此编排）。

        凭据两形态：pool 在场=网关托管（slot 注入 api_key/api_base，逐 key
        重试+冷却，复用既有语义）；无 pool=插件自持（单次调用，上游凭据插件
        自理——DSH request-level-llm-config-credentials 形态）。
        """
        caller = self._plugin_provider_caller
        if caller is None:
            raise RuntimeError(
                f"模型 {model_id} 声明 via=plugin 但网关未注入 provider caller"
                f"（llm_provider.{route['provider_type']} 未装载或装配缺失，fail-closed）"
            )
        ns = f"llm_provider.{route['provider_type']}"
        stream_ctx = kwargs.pop("_plugin_call_ctx", None) or {}
        call_ctx = kwargs.pop("_call_context", None)
        timeout = float(kwargs.pop("call_timeout", 1800) or 1800) + 60.0

        params: dict[str, Any] = {
            "model": model_id,
            "model_name": model_id,
            "messages": kwargs.get("messages") or [],
            "tools": kwargs.get("tools"),
            "stream": bool(kwargs.get("stream")),
            # 透传模型参数（default_params 回填后的 temperature/max_tokens 等，
            # 专属默认值归插件自持——网关不钳制不别名）
            "params": {
                k: v
                for k, v in kwargs.items()
                if k not in ("messages", "tools", "stream", "model", "api_key", "api_base")
            },
            "stream_ctx": stream_ctx,
        }
        if call_ctx is not None:
            params["call_context"] = call_ctx

        from router_factory import get_fallback_models, get_model_name_for_id  # noqa: PLC0415

        params["model_name"] = get_model_name_for_id(model_id)

        async def _once(extra: dict[str, Any]) -> Any:
            payload = {**params, **extra}
            data = await caller(ns, "complete_stream", payload, timeout=timeout)
            if isinstance(data, dict) and data.get("status") == "error":
                raise self._plugin_failure_exc(model_id, data.get("llm_failure") or {})
            aggregated = self._plugin_response(data if isinstance(data, dict) else {})
            # 聚合契约响应还原成消费机认识的形状：流式要流对象，非流式要上游原始响应
            if kwargs.get("stream"):
                return AggregatedChunkStream(aggregated)
            return aggregated_as_raw(aggregated)

        if pool is None:
            # 插件自持凭据：单次调用
            return await _once({})

        # 网关托管：逐 slot 注入 + 失败冷却/换 key（复用既有语义）
        from exceptions import LLMKeyUnresolvedError  # noqa: PLC0415

        from agentos_plugin_sdk.error_classifier import ErrorKind  # noqa: PLC0415

        max_retries = len(pool.slots)
        last_exc: Exception | None = None
        # 兜底全程预算（L3 运行时镜像）：跳数 = 槽数 + 1（深度限 1 的兜底递归）
        budget_deadline = _time.monotonic() + _declare_fallback_budget(
            len(pool.slots) + 1, timeout
        )
        for attempt in range(max_retries):
            remaining = budget_deadline - _time.monotonic()
            if remaining < timeout:
                raise _budget_exhausted(
                    model_id,
                    f"兜底预算耗尽：剩余 {remaining:.0f}s 不足再试一跳"
                    f"（单跳界 {timeout:.0f}s），已试 {attempt}/{max_retries}"
                    " 个凭据，按预算约束结构化收尾",
                )
            slot = await pool.acquire_slot()
            logger.info(
                "[KeyPoolAdapter] provider 插件 %s 选用 key=%s (api_key=%s...) attempt=%d/%d",
                ns,
                slot.key_id,
                slot.api_key[:6],
                attempt + 1,
                max_retries,
            )
            if "${" in slot.api_key:
                slot.release()
                raise LLMKeyUnresolvedError(model_id, ns, slot.api_key)
            try:
                result = await _once({"api_key": slot.api_key, "api_base": slot.api_base or ""})
                slot.on_success()
                return result
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 —— 契约失败直接用；未知异常兜底 service_down
                from agentos_plugin_sdk.error_classifier import ErrorInfo  # noqa: PLC0415

                if not isinstance(exc, _PluginProviderFailure):
                    exc = _PluginProviderFailure(
                        model_id, {"code": "service_down", "message": str(exc)[:200]}
                    )
                if exc.kind == ErrorKind.BAD_REQUEST:
                    logger.warning(
                        "[KeyPoolAdapter] provider 插件 BAD_REQUEST 不可恢复 → key=%s: %s",
                        slot.key_id,
                        str(exc)[:200],
                    )
                    raise
                slot.handle_error(
                    ErrorInfo(kind=exc.kind, retry_after=exc.retry_after, original=exc)
                )
                last_exc = exc
                logger.info(
                    "[KeyPoolAdapter] provider 插件 %s（%s）→ key=%s 处理 (attempt %d/%d)",
                    exc.kind.value,
                    ns,
                    slot.key_id,
                    attempt + 1,
                    max_retries,
                )
            finally:
                slot.release()

        # 全 key 失败 → 兜底链（插件模型与普通模型同池参与 fallback_chain；
        # 深度限 1 防环）——chain 未引用本模型时原样上抛末次异常。
        depth = int(kwargs.pop("_plugin_fallback_depth", 0) or 0)
        fallbacks = get_fallback_models(model_id) if depth == 0 else []
        for fb_id in fallbacks:
            logger.warning(
                "[KeyPoolAdapter] provider 插件 %s 全 key 失败，兜底链切换 → %s",
                model_id,
                fb_id,
            )
            try:
                return await self._do_completion(
                    **{**kwargs, "model": fb_id, "_plugin_fallback_depth": 1}
                )
            except Exception as fb_exc:  # noqa: BLE001 —— 链式兜底：逐个尝试
                last_exc = last_exc or fb_exc
        if last_exc is not None:
            raise last_exc
        raise _PluginProviderFailure(
            model_id,
            {"code": "service_down", "message": f"provider 插件 {ns} 所有凭据均失败且无兜底链"},
        )

    async def _do_completion(self, **kwargs: Any) -> Any:  # noqa: PLR0912,PLR0915
        from _config_models import normalize_model_id  # noqa: PLC0415
        from key_pool import KeySlot  # noqa: PLC0415
        from router_factory import get_key_pool, get_plugin_provider_route  # noqa: PLC0415

        # 模型 id 归一（模型路由唯一标识，单点执法）：kwargs["model"] 契约是
        # model_id（yaml key）——下游 get_provider_for_model / get_model_name_for_id
        # 全按 id 查。调用方传了上游模型名（model_name）时，不归一就查不到
        # provider → 跳过 KeyPool 直连 → 落 Router 报「no healthy
        # deployments」（2026-10-28 装机实证：压缩链路传模型名致压缩整链失效）。
        model_str = normalize_model_id(str(kwargs.get("model", "")))
        kwargs["model"] = model_str
        provider_name = self._resolve_provider(model_str)
        pool = get_key_pool(provider_name) if provider_name else None

        # provider 插件路由分支（2026-11-04 网关化第二步）：via=plugin 模型
        # 改调 llm_provider.<type>.* 契约方——传输在插件；池化/冷却/兜底留网关。
        plugin_route = get_plugin_provider_route(model_str)
        if plugin_route is not None:
            return await self._call_plugin_provider(
                model_str, route=plugin_route, pool=pool, **kwargs
            )

        # 单跳界与兜底全程预算（L3 运行时镜像）：establish 覆写已注入 deadline
        # 时沿用同一预算面；直入路径（非流式）在此自声明。
        per_hop = _parse_per_hop(kwargs)
        budget_deadline = kwargs.pop("_budget_deadline", None)
        if budget_deadline is None:
            budget_deadline = _time.monotonic() + _declare_fallback_budget(
                self._hops_for_model(model_str), per_hop
            )

        if pool is None:
            # 无 KeyPool，直接走自路由兜底链（预算面随行）
            kwargs["_budget_deadline"] = budget_deadline
            return await self._route_call(**kwargs)

        # 尝试每个可用 key，失败后自动换下一个重试。max_retries 含 SERVICE_DOWN
        # 专用加试位（见 _SERVICE_DOWN_EXTRA_ATTEMPTS 注释）：其余错误类在循环
        # 头部槽位数闸门处快败，实际重试面与原 len(slots) 语义一致。
        slot_count = len(pool.slots)
        max_retries = slot_count + _SERVICE_DOWN_EXTRA_ATTEMPTS
        allow_extra = False
        last_exc: Exception | None = None

        from exceptions import KeyPoolExhaustedError, LLMKeyUnresolvedError  # noqa: PLC0415

        try:
            for attempt in range(max_retries):
                if attempt >= slot_count and not allow_extra:
                    # 加试位闸门：只放行「上一次失败是 SERVICE_DOWN 且槽未冷却」
                    # 的续发——其余错误类到槽位数即止（原语义）；SERVICE_DOWN
                    # 槽位进冷却同样止步（select 拿不到槽，续发纯空转），
                    # 收尾交 Router 兜底链（既有出线不变）。
                    break
                remaining = budget_deadline - _time.monotonic()
                if remaining < per_hop:
                    # L3 补接：剩余预算不足一跳 → 结构化失败收尾（不启动注定
                    # 撞传输界的下一跳）
                    raise _budget_exhausted(
                        model_str,
                        f"兜底预算耗尽：剩余 {remaining:.0f}s 不足再试一跳"
                        f"（单跳界 {per_hop:.0f}s），已试 {attempt}/{max_retries}"
                        " 个 key，按预算约束结构化收尾",
                    )
                slot: KeySlot = await pool.acquire_slot()
                logger.info(
                    "[KeyPoolAdapter] provider=%s 选用 key=%s (api_key=%s...) attempt=%d/%d",
                    provider_name,
                    slot.key_id,
                    slot.api_key[:6],
                    attempt + 1,
                    max_retries,
                )
                if "${" in slot.api_key:
                    # fail-closed：占位符未解析（进程环境与 .env 均无值）时，
                    # 字面量 ${VAR} 作为 key 发往上游只会得到无法排查的 401，
                    # 发起 HTTP 前直接报配置错误。
                    slot.release()
                    raise LLMKeyUnresolvedError(model_str, provider_name, slot.api_key)
                # 信号量释放：流式路径的真正传输在调用方消费 stream wrapper 期间，
                # 故 release 推迟到 stream.aclose；非流式 finally 立即 release。
                # 用 _defer_release 标志区分两条路径。
                _defer_release = False
                try:
                    key_kwargs = dict(kwargs)
                    key_kwargs["api_key"] = slot.api_key
                    if slot.api_base:
                        key_kwargs.setdefault("api_base", slot.api_base)

                    result = await self._direct_call_with_slot(slot=slot, **key_kwargs)

                    # L5 首块预读：超时异常必须在本循环内到点（冷却/换 key/
                    # 兜底链才接得住）——预读首 chunk 挂流对象，消费层直接取用。
                    if kwargs.get("stream") and hasattr(result, "__aiter__"):
                        result._prefetched_first_chunk = await _wire_stack.stream._prefetch_first_chunk(
                            result, per_hop, model_str
                        )

                    slot.on_success()
                    # 流式返回值是 async iterator（CustomStreamWrapper），其流式
                    # 传输尚未发生——把 release 绑定到 aclose，由消费方在流结束后触发。
                    if hasattr(result, "__aiter__"):
                        _defer_release = True
                        self._bind_release_to_stream(result, slot)
                    return result
                except asyncio.CancelledError:
                    # 用户取消：不冷却，直接抛
                    raise
                except Exception as exc:
                    # 统一异常处理：自有 wire 异常按结构化词汇直译（不进文本
                    # 猜测），再统一成 ErrorInfo 按 kind 决策
                    if isinstance(exc, _wire_stack.WireHTTPError):
                        from agentos_plugin_sdk.error_classifier import ErrorInfo  # noqa: PLC0415

                        exc = _PluginProviderFailure(
                            model_str,
                            {"code": exc.code, "message": str(exc)[:300]},
                        )
                        info = ErrorInfo(kind=exc.kind, retry_after=exc.retry_after, original=exc)
                    elif isinstance(exc, (_wire_stack.WireTimeoutError, httpx.TimeoutException)):
                        # L5 超时归类（可重试类）：整窗无响应/过早 EOF → 该 key
                        # 立即冷却（证据等级高于快败 503，第 1 次即冷却——否则
                        # select() 下一轮原样选回同 key 再烧一窗）→ 换 key → 兜底链
                        slot.handle_timeout(per_hop)
                        logger.warning(
                            "[KeyPoolAdapter] 首块/流超时 → key=%s 冷却 %.0fs (attempt %d/%d): %s",
                            slot.key_id,
                            per_hop,
                            attempt + 1,
                            max_retries,
                            str(exc)[:150],
                        )
                        allow_extra = False
                        last_exc = exc
                        continue
                    elif isinstance(exc, httpx.TransportError):
                        # 建连被拒/传输断裂：SERVICE_DOWN 结构化分类（退避 +
                        # 连败冷却既有机制承载），不再落 UNKNOWN 无处置漂移
                        from agentos_plugin_sdk.error_classifier import ErrorInfo  # noqa: PLC0415

                        info = ErrorInfo(
                            kind=ErrorKind.SERVICE_DOWN, retry_after=None, original=exc
                        )
                    else:
                        info = classify_error(exc)
                    # 只采纳 Exception 子类 original：裸 BaseException（SystemExit 等）
                    # 不替换被捕获异常，避免外层 last_exc: Exception 类型面失真
                    exc = info.original if isinstance(info.original, Exception) else exc

                    # BAD_REQUEST 是不可恢复的参数错误，直接抛（不换 key）
                    if info.kind == ErrorKind.BAD_REQUEST:
                        logger.warning(
                            "[KeyPoolAdapter] BAD_REQUEST 不可恢复 → key=%s: %s",
                            slot.key_id,
                            str(exc)[:200],
                        )
                        raise

                    # SERVICE_DOWN：上游临时挂，退避后重试。
                    # handle_error 会从第 2 次起给 key 置短冷却，所以 finally 的
                    # release + 下一轮 acquire_slot 中，select() 会暂时绕开这个
                    # key（单 key 场景则等到冷却到期再重试），避免无限选回坏 key。
                    if info.kind == ErrorKind.SERVICE_DOWN:
                        if _is_conn_refused(exc):
                            # 拨号拒绝族（CPA 自身拒连 / CPA 上游泳道拒连正文）：
                            # 毫秒级确死且零副作用，指数梯度不换概率——亚秒级
                            # 快退避让第二发立刻吃对端的换道/冷却收益。
                            backoff = _CONN_REFUSED_BACKOFF_S
                        else:
                            backoff = min(2.0 * (2**slot._consecutive_down), 16.0)
                        logger.warning(
                            "[KeyPoolAdapter] SERVICE_DOWN → key=%s 退避 %.1fs 重试 (attempt %d/%d)%s: %s",
                            slot.key_id,
                            backoff,
                            attempt + 1,
                            max_retries,
                            " [加试]" if attempt + 1 > slot_count else "",
                            str(exc)[:150],
                        )
                        slot.handle_error(info)
                        # 加试通行证：槽位未被冷却（select 立刻拿得到）才续发；
                        # 已冷却即止步（循环头闸门收口），收尾交 Router 兜底链。
                        allow_extra = not _slot_cooling(slot)
                        await asyncio.sleep(backoff)
                        last_exc = exc
                    else:
                        # 其他可恢复错误：交给 KeySlot 统一策略处理（冷却/降级/不
                        # 冷却）；不占 SERVICE_DOWN 加试位
                        allow_extra = False
                        slot.handle_error(info)
                        logger.info(
                            "[KeyPoolAdapter] %s → key=%s 处理 (attempt %d/%d)",
                            info.kind.value,
                            slot.key_id,
                            attempt + 1,
                            max_retries,
                        )
                        last_exc = exc
                finally:
                    # 流式成功路径已把 release 延迟到 stream.aclose，这里跳过；
                    # 其余路径（异常/非流式成功）立即释放，保证换 key 重试时槽位归还。
                    if not _defer_release:
                        slot.release()
        except KeyPoolExhaustedError as exc:
            # 所有 key 不可用且等待超时：不可恢复的资源耗尽，
            # 转成业务可读的 RateLimitError，保留原始异常链（backend_rules §3.1）。
            logger.error(
                "[KeyPoolAdapter] key 池耗尽 provider=%s model=%s: %s",
                provider_name,
                model_str,
                exc,
            )
            last_exc = _PluginProviderFailure(
                model_str,
                {
                    "code": "rate_limit",
                    "message": f"所有 API key 不可用且等待超时（{exc.timeout:.0f}s）；不可用 key 诊断: {exc.unavailable}",
                },
            )
            last_exc.__cause__ = exc

        # 所有 key 都试过了或 pool 已耗尽 → 尝试 Router fallback
        # 走 router.acompletion() 利用 llm.yaml 的 fallback_chain 配置
        # 切换到备用模型（如 deepseek-v4-pro → minimax-m3）
        logger.warning(
            "[KeyPoolAdapter] 所有 key 均失败 provider=%s model=%s，尝试 Router fallback...",
            provider_name,
            model_str,
        )
        try:
            result = await self._route_call(**{**kwargs, "_budget_deadline": budget_deadline})
        except Exception as fb_exc:
            logger.error(
                "[KeyPoolAdapter] Router fallback 也失败: %s",
                fb_exc,
            )
            if isinstance(fb_exc, _BudgetExhaustedFailure):
                # L3 预算收尾是 deliberate 结构化终态：必须胜出（裸 last_exc
                # 替换它 = 裸穿超时回归，撞传输界形态复活）
                raise fb_exc  # noqa: B904
            if last_exc is not None:
                raise last_exc  # noqa: B904
            raise fb_exc  # noqa: B904
        # 降级标记（观测C，禁静默降级）：fallback 接管的调用在返回值上携带
        # 通知载体，流式消费方（基类 _call_streaming）据此发用户可见信号。
        notice = {
            "provider": provider_name or "",
            "model": model_str,
            "message": "部分 API key 暂不可用，已自动切换备用",
        }
        try:
            result.keypool_fallback_notice = notice
        except AttributeError:
            # 上游对象禁挂 attr（__slots__ 族）：调用本体已成功，信号是增强面
            logger.debug("[KeyPoolAdapter] 降级标记挂载失败（对象不支持 attr）")
        return result

    async def _route_call(self, **kwargs: Any) -> Any:
        """无 KeyPool 时的自路由兜底链路径。

        兜底链=router_factory.build_fallbacks 展平表（主模型 id → 兜底 id 列表，
        llm.yaml defaults.tiers.fallback_chain）：主模型先薄客户端直连，失败
        逐兜底模型递归 _do_completion（深度限 1 防环）。链未配置/全失败 →
        末次异常上抛（无静默吞错）。KeyPool 直连失败的全 key 兜底同样落此表
        （插件分支已接；本方法服务无 pool 的普通 provider）。
        """
        from _config_models import normalize_model_id  # noqa: PLC0415
        from exceptions import LLMKeyUnresolvedError  # noqa: PLC0415
        from router_factory import (  # noqa: PLC0415
            get_fallback_models,
            get_key_pool,
            get_provider_conf,
            get_provider_for_model,
        )

        model_str = normalize_model_id(str(kwargs.get("model", "")))
        kwargs["model"] = model_str
        model_id = model_str.split("/", 1)[1] if "/" in model_str else model_str
        provider = get_provider_for_model(model_id)
        pool = get_key_pool(provider) if provider else None
        # fail-closed：占位符 key 调用前报配置错误（同池路径契约）——
        # 显式 kwargs > 模型级 api_key > provider 槽首键（旧 Router 烘入口径）
        from _config_models import get_model_config_loader  # noqa: PLC0415

        model_conf = get_model_config_loader().get_model_config(model_id)
        slot_key = (pool.slots[0].api_key or "") if (pool and pool.slots) else ""
        model_key = str((model_conf or {}).get("api_key", "") or "")
        effective_key = str(kwargs.get("api_key", "") or "") or model_key or slot_key
        if "${" in effective_key:
            raise LLMKeyUnresolvedError(model_str, provider, effective_key)
        if "api_key" not in kwargs and effective_key:
            kwargs["api_key"] = effective_key
        if "api_base" not in kwargs:
            conf = get_provider_conf(provider) or {}
            conf_base = conf.get("api_base")
            if conf_base:
                kwargs["api_base"] = conf_base

        last_exc: Exception | None = None
        # 兜底全程预算（L3 补接）：establish/_do_completion 注入的 deadline 在此
        # 消费——剩余预算不足一跳时结构化收尾，候选不启动（防逐跳烧预算撞传输界）
        budget_deadline = kwargs.pop("_budget_deadline", None)
        per_hop = _parse_per_hop(kwargs)
        depth = int(kwargs.pop("_wire_fallback_depth", 0) or 0)
        chain = [model_id, *get_fallback_models(model_id)] if depth == 0 else [model_id]
        for candidate in chain:
            if budget_deadline is not None:
                remaining = budget_deadline - _time.monotonic()
                if remaining < per_hop:
                    raise _budget_exhausted(
                        model_id,
                        f"兜底预算耗尽：剩余 {remaining:.0f}s 不足再试一跳"
                        f"（单跳界 {per_hop:.0f}s），兜底候选 {candidate} 未尝试，"
                        "按预算约束结构化收尾",
                    )
            try:
                result = await self._direct_call_no_pool(
                    candidate, **{**kwargs, "model": candidate}
                )
                # L5 首块预读：链上每跳的首块超时在本循环内到点 → 下一候选接管
                if kwargs.get("stream") and hasattr(result, "__aiter__"):
                    result._prefetched_first_chunk = await _wire_stack.stream._prefetch_first_chunk(
                        result, per_hop, candidate
                    )
                return result
            except Exception as exc:  # noqa: BLE001 —— 链式兜底逐个尝试
                last_exc = last_exc or exc
                logger.warning(
                    "[KeyPoolAdapter] 无池直连失败 model=%s，兜底链继续 (%s)",
                    candidate,
                    str(exc)[:150],
                )
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"模型 {model_id} 无池直连失败且无兜底链")

    async def _direct_call_no_pool(self, model_id: str, **kwargs: Any) -> Any:
        """无 pool provider 的薄客户端直连（api_base/provider conf 解析）。"""
        from router_factory import (  # noqa: PLC0415
            get_model_name_for_id,
            get_provider_conf,
            get_provider_for_model,
        )

        conf = get_provider_conf(get_provider_for_model(model_id)) or {}
        base_url = str(kwargs.pop("api_base", None) or conf.get("api_base") or "")
        if not base_url:
            raise RuntimeError(f"provider {conf.get('via', '') or '?'} 缺 api_base（模型 {model_id}）")
        api_key = str(kwargs.pop("api_key", "") or "")
        model_name = get_model_name_for_id(model_id)
        body = _wire_stack.build_body(
            model_name,
            kwargs.get("messages") or [],
            tools=kwargs.get("tools"),
            stream=bool(kwargs.get("stream")),
            extra={
                k: v
                for k, v in kwargs.items()
                if k
                not in (
                    "model", "messages", "tools", "stream", "stream_options",
                    "api_key", "api_base", "num_retries", "timeout",
                    "first_chunk_timeout", "inter_chunk_timeout", "drop_params",
                    "_wire_fallback_depth", "on_chunk",
                )
            },
        )
        try:
            timeout = float(kwargs.get("timeout") or kwargs.get("first_chunk_timeout") or 180.0)
        except (TypeError, ValueError):
            timeout = float(kwargs.get("first_chunk_timeout") or 180.0)
        if kwargs.get("stream"):
            return await _wire_stack.stream_chat(
                base_url, api_key, body, timeout=timeout, model_label=model_id
            )
        return await _wire_stack.post_chat(base_url, api_key, body, timeout=timeout)

    @staticmethod
    def _bind_release_to_stream(stream: Any, slot: Any) -> None:
        """把 slot.release() 绑定到 stream.aclose()，流关闭时释放并发许可。

        流式调用返回的 stream wrapper 是惰性对象，
        真正的流式传输发生在调用方消费它期间。信号量许可必须覆盖整段传输，
        故 release 推迟到 stream 被关闭（基类 _call_streaming 的 finally 调用
        aclose）。

        用一次性标志保证 release 只执行一次（消费方可能多次调用 aclose）。

        original_aclose 用超时包裹：Windows 上半死 SSL socket 会让
        httpx/httpcore 的 aclose 永久阻塞，导致 _call_streaming 的 finally 不
        返回 → _run_loop 永久卡死（其他管道因 slot.release 已执行而不受影响，
        但本管道僵死需重启才能恢复）。超时后放弃关闭，协程得以返回。
        ★ 用共享件 _await_with_escape：即使 aclose 吞掉取消挂死，也能到点返回，
        异常不掩盖 finally 主路径。
        """
        original_aclose = getattr(stream, "aclose", None)
        released = False

        async def _aclose_with_release() -> None:
            nonlocal released
            if not released:
                released = True
                slot.release()
            if original_aclose is not None:
                try:
                    await _wire_stack.stream._await_with_escape(
                        original_aclose(),
                        timeout=_wire_stack.stream._ACLOSE_TIMEOUT_SECONDS,
                        what="stream.aclose",
                    )
                except TimeoutError:
                    logger.warning(
                        "[%s] stream.aclose 超时 %.0fs（半死 socket 放弃优雅关闭），"
                        "残留连接交由 GC 回收",
                        KeyPoolAdapter.__name__,
                        _wire_stack.stream._ACLOSE_TIMEOUT_SECONDS,
                    )
                except Exception:
                    # aclose 自身异常（非超时）不阻断 finally 返回
                    logger.debug("[%s] stream.aclose 异常（已忽略）", KeyPoolAdapter.__name__)

        stream.aclose = _aclose_with_release  # type: ignore[method-assign]

    async def _direct_call_with_slot(self, slot: Any, **kwargs: Any) -> Any:
        """用指定 slot 的 key 经薄客户端直连上游。

        不经过任何中间层，直接构建 OpenAI wire body，确保使用 slot 的 key。
        关键：kwargs["model"] 此时是 model_id（yaml key），不是 model_name；
        需反查 model_name 发上游（上游只认 model_name）。

        返回契约（下游消费面零改动）：
        - stream=True → _WireStream（归一 chunk 异步迭代器，aclose 语义同旧
          stream wrapper——KeyPool 循环把 slot.release 绑到 aclose）
        - stream=False → 归一响应对象（choices[].message + usage）
        """
        from router_factory import (  # noqa: PLC0415
            get_model_name_for_id,
            get_provider_conf,
            get_provider_for_model,
        )

        model_id = kwargs.get("model", "")
        bare = model_id.split("/", 1)[1] if "/" in model_id else model_id
        provider = get_provider_for_model(bare)
        conf = get_provider_conf(provider) or {}
        model_name = get_model_name_for_id(bare)

        base_url = str(slot.api_base or conf.get("api_base") or kwargs.get("api_base") or "")
        if not base_url:
            raise RuntimeError(f"provider {provider or '?'} 缺 api_base（模型 {model_id}，slot/配置均未提供）")

        # prompt 审计与 wire body 构建都是同步 CPU/序列化：大历史下整份
        # json.dumps + 脱敏可达秒级（2026-11-12 第 39 轮取证栈
        # `adapter.py:418 _log_prompt_body`），必须出事件循环。
        await asyncio.to_thread(
            _log_prompt_body,
            model_id,
            kwargs.get("messages") or [],
            kwargs.get("tools"),
        )
        try:
            timeout = float(kwargs.get("timeout") or kwargs.get("first_chunk_timeout") or 180.0)
        except (TypeError, ValueError):
            timeout = float(kwargs.get("first_chunk_timeout") or 180.0)
        body = await asyncio.to_thread(
            _wire_stack.build_body,
            model_name,
            kwargs.get("messages") or [],
            tools=kwargs.get("tools"),
            stream=bool(kwargs.get("stream", True)),
            extra={
                k: v
                for k, v in kwargs.items()
                if k
                not in (
                    "model", "messages", "tools", "stream", "stream_options",
                    "api_key", "api_base", "num_retries", "timeout",
                    "first_chunk_timeout", "inter_chunk_timeout", "drop_params",
                    "_wire_fallback_depth", "on_chunk",
                )
            },
        )
        if kwargs.get("stream", True):
            return await _wire_stack.stream_chat(
                base_url, slot.api_key, body, timeout=timeout, model_label=model_id
            )
        return await _wire_stack.post_chat(base_url, slot.api_key, body, timeout=timeout)
