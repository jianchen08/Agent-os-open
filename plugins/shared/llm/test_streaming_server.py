# @feature: FP-0.2.二 内部模块统一 manifest 化 | @vision: V3 可嵌入 | @ci: python-coverage
"""llm.complete_stream 服务端行为测试（断流兜底 / 信封 / 返回值）。

验证：
- stream=True 调用 adapter，chunk 经 event-bus.emit 推送，信封含
  thread_id/pipeline_id/message_id/sequence
- 正常结束：usage → finish{reason:stop} 由服务端收尾；返回 {"status":"streamed","stream_id":...}
- 异常/断流：finish 前抛错 → 兜底补发 finish{reason:error}，异常不吞
- event-bus 未注入（KeyError）→ 服务仍可调用（流式推送降级，返回值照常）
- 流式推送失败（notify 抛错）不阻断主流程（fire-and-forget 语义）
- keepalive：流静默超过阈值时发心跳（不打断块序列）
- llm.complete 已退役：注册表无该工具、模块无处理器

测试断行为不断实现：断言事件序列/载荷/返回值，不断言内部队列等私有细节。
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))


def _load_server() -> Any:
    """按显式路径加载 llm 插件 server 模块（唯一模块名隔离同名 server.py）。"""
    mod_name = "llm_server_streaming_test"
    if mod_name in sys.modules:
        del sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, _PLUGIN_DIR / "server.py")
    assert spec is not None, "cannot load llm plugin server.py"
    assert spec.loader is not None, "cannot load llm plugin server.py"
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


class FakeBus:
    """记录 emit 调用的伪 event-bus capability handle。"""

    def __init__(self, fail: bool = False) -> None:
        self.emits: list[tuple[str, dict[str, Any]]] = []
        self._fail = fail

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        if self._fail:
            raise RuntimeError("bus down")
        self.emits.append((method, params))


class FakeAdapter:
    """伪 adapter：按 on_chunk 契约投递归一化 chunk，返回伪 LLMResponse。

    与真实 adapter（_BaseLLMAdapter._call_streaming）的行为对齐：
    completion 内部迭代并把归一化 chunk 逐条调 on_chunk，随后返回
    usage/finish_reason。``connect_exc`` 在首 chunk 前抛（建连失败）；
    ``mid_stream_exc`` 在发送 ``mid_stream_after`` 个 chunk 后抛（流中断）。
    """

    def __init__(
        self,
        chunks: list[dict[str, Any]] | None = None,
        connect_exc: BaseException | None = None,
        mid_stream_exc: BaseException | None = None,
        mid_stream_after: int = 0,
        usage: dict[str, Any] | None = None,
        finish_reason: str | None = "stop",
        chunk_delay: float = 0.0,
        text: str | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        thinking_text: str | None = None,
    ) -> None:
        self._chunks = list(chunks or [])
        self._connect_exc = connect_exc
        self._mid_stream_exc = mid_stream_exc
        self._mid_stream_after = mid_stream_after
        self._usage = usage
        self._finish_reason = finish_reason
        self._chunk_delay = chunk_delay
        self._text = text
        self._tool_calls = tool_calls
        self._thinking_text = thinking_text
        self.calls: list[dict[str, Any]] = []

    async def completion(self, **kwargs: Any) -> Any:
        from types import SimpleNamespace

        self.calls.append(kwargs)
        if self._connect_exc is not None:
            raise self._connect_exc
        on_chunk = kwargs.get("on_chunk")
        for i, c in enumerate(self._chunks):
            if self._mid_stream_exc is not None and i >= self._mid_stream_after:
                raise self._mid_stream_exc
            if on_chunk is not None:
                on_chunk(c)
            if self._chunk_delay:
                await asyncio.sleep(self._chunk_delay)
        if self._mid_stream_exc is not None:
            raise self._mid_stream_exc
        return SimpleNamespace(
            text=self._text,
            tool_calls=self._tool_calls or [],
            thinking_text=self._thinking_text,
            usage=self._usage,
            finish_reason=self._finish_reason,
        )

    async def health_check(self, model: str) -> bool:
        return True


def _text(content: str) -> dict[str, Any]:
    return {"type": "text", "content": content}


def _inject(module: Any, name: str, handle: Any) -> None:
    """把伪 capability 注入插件（覆盖 get_capability 的返回）。"""
    original = module.plugin.get_capability
    module.plugin.get_capability = lambda n: handle if n == name else original(n)  # type: ignore[method-assign]


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


_ENVELOPE_KEYS = {"thread_id", "pipeline_id", "message_id", "sequence"}
_STREAM_EVENTS = {
    "block_start",
    "text_delta",
    "reasoning_delta",
    "tool_call_delta",
    "block_end",
    "usage",
    "finish",
    "keepalive",
}


class TestCompleteStream:
    """llm.complete_stream 行为测试。"""

    def _call(
        self,
        module: Any,
        bus: FakeBus,
        adapter: FakeAdapter,
        *,
        model: str = "glm-5.2",
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        _inject(module, "event-bus", bus)
        module._adapter = adapter
        return _run(
            module.llm_complete_stream(
                model=model,
                messages=[{"role": "user", "content": "hi"}],
                tools=tools,
            )
        )

    def test_streams_via_event_bus_with_envelope(self) -> None:
        """text 流：chunk 经 event-bus.emit 推送，信封含 thread_id/pipeline_id/message_id/sequence。"""
        mod = _load_server()
        bus = FakeBus()
        result = self._call(mod, bus, FakeAdapter(chunks=[_text("He"), _text("llo")]))

        assert result["status"] == "streamed"
        assert result["stream_id"]

        # 事件序列：block_start → text_delta×2 → block_end → finish
        events = [p["event"] for _, p in bus.emits]
        assert events == ["block_start", "text_delta", "text_delta", "block_end", "finish"]

        # 信封：thread_id/pipeline_id/message_id/sequence 全量存在
        assert len(bus.emits) == 5
        for _, params in bus.emits:
            assert params["event"] in _STREAM_EVENTS
            payload = params["payload"]
            assert payload.keys() >= _ENVELOPE_KEYS
            assert payload["thread_id"] == ""
            assert payload["pipeline_id"] == ""
            assert payload["message_id"] == ""
        sequences = [params["payload"]["sequence"] for _, params in bus.emits]
        assert sequences == list(range(5))

        # stream=True 传给 adapter
        assert mod._adapter.calls[0]["stream"] is True
        assert mod._adapter.calls[0]["on_chunk"] is not None

    def test_text_deltas_concatenate_to_full_content(self) -> None:
        """性质断言：同块 text 增量拼接 == 完整正文（事件载荷带 index）。"""
        mod = _load_server()
        bus = FakeBus()
        content = "a" * 50
        self._call(mod, bus, FakeAdapter(chunks=[_text(content) for _ in range(4)]))
        text = "".join(
            params["payload"].get("text", "")
            for _, params in bus.emits
            if params["event"] == "text_delta"
        )
        assert text == content * 4
        indices = {params["payload"]["index"] for _, params in bus.emits if params["event"] == "text_delta"}
        assert indices == {0}

    def test_key_fallback_notice_emits_plugin_error_visible_signal(self) -> None:
        """观测C（R7）：key 失败→Router fallback 必须用户可见——流内 fallback_notice
        翻译为现役 plugin_error 契约事件（非终止信号，前端只弹通知中心，零新事件
        类型）；警告不混入正文/半截快照。"""
        mod = _load_server()
        bus = FakeBus()
        adapter = FakeAdapter(
            chunks=[
                {
                    "type": "fallback_notice",
                    "provider": "minimax",
                    "model": "MiniMax-M3",
                    "message": "部分 API key 暂不可用，已自动切换备用",
                },
                _text("He"),
                _text("llo"),
            ]
        )
        _inject(mod, "event-bus", bus)
        mod._adapter = adapter
        result = _run(
            mod.llm_complete_stream(
                model="glm-5.2",
                messages=[{"role": "user", "content": "hi"}],
                _call_context={
                    "thread_id": "thread-1",
                    "pipeline_id": "pipe-1",
                    "message_id": "a_" + "0" * 32,
                },
            )
        )

        assert result["status"] == "streamed"
        plugin_errors = [p for _, p in bus.emits if p["event"] == "plugin_error"]
        assert len(plugin_errors) == 1, "fallback 轮 WS 面必须有可见信号在案"
        payload = plugin_errors[0]["payload"]
        assert payload["thread_id"] == "thread-1"
        assert payload["pipeline_id"] == "pipe-1"
        assert payload["plugin_id"] == "llm_service"
        err = payload["error"]
        assert err["code"] == "LLM_KEY_FALLBACK"
        assert err["source"] == "llm"
        assert err["retryable"] is True
        assert "部分 API key 暂不可用" in err["message"]
        assert err["details"]["provider"] == "minimax"
        # message_id 命名空间：非 conduit 插件 → p_（网关 plugin-owner 执法）
        assert re.fullmatch(r"p_[0-9a-z_-]{1,63}", payload["message_id"])
        # 警告不进正文：text_delta 只含两个 text chunk
        text = "".join(
            p["payload"].get("text", "")
            for _, p in bus.emits
            if p["event"] == "text_delta"
        )
        assert text == "Hello"
        assert result["partial"] is None

    def test_fallback_notice_without_thread_context_skips_emit(self) -> None:
        """无 _call_context（直连调用，缺 WS 路由键）→ 不发 plugin_error 也不炸
        （网关按缺路由键必丢，与其发不可达事件不如显式跳过）。"""
        mod = _load_server()
        bus = FakeBus()
        adapter = FakeAdapter(
            chunks=[
                {"type": "fallback_notice", "provider": "minimax", "model": "m",
                 "message": "部分 API key 暂不可用，已自动切换备用"},
                _text("ok"),
            ]
        )
        result = self._call(mod, bus, adapter)

        assert result["status"] == "streamed"
        assert all(p["event"] != "plugin_error" for _, p in bus.emits)

    def test_finish_reason_error_on_mid_stream_exception(self) -> None:
        """流中途异常：已累积内容 → 返回 error dict + partial 快照（异常不传播）。"""
        mod = _load_server()
        bus = FakeBus()

        class Boom(Exception):
            pass

        adapter = FakeAdapter(chunks=[_text("par"), _text("tial")], mid_stream_exc=Boom("boom"), mid_stream_after=1)
        _inject(mod, "event-bus", bus)
        mod._adapter = adapter

        result = _run(
            mod.llm_complete_stream(
                model="glm-5.2",
                messages=[{"role": "user", "content": "hi"}],
            )
        )

        # 已推 chunk 照常 + 补发 finish{reason:error}
        events = [p["event"] for _, p in bus.emits]
        assert "block_start" in events
        assert events[-1] == "finish"
        assert bus.emits[-1][1]["payload"]["reason"] == "error"
        assert events.count("finish") == 1
        # 半截内容经返回值交付：partial 快照 + 语义字段
        assert result["status"] == "error"
        assert result["finish_reason"] == "error"
        assert result["partial"]["text"] == "par"
        assert result["partial"]["thinking_text"] is None
        assert result["partial"]["tool_calls"] == []
        assert result["llm_error_info"]["error_type"] == "Boom"
        assert "boom" in result["llm_error_info"]["error_message"]

    def test_finish_reason_error_on_connect_exception(self) -> None:
        """断流兜底（第二组）：adapter.completion 直接抛错（零累积）→ 异常照常传播。"""
        mod = _load_server()
        bus = FakeBus()

        class Boom(Exception):
            pass

        adapter = FakeAdapter(connect_exc=Boom("conn lost"))
        _inject(mod, "event-bus", bus)
        mod._adapter = adapter

        with pytest.raises(Boom):
            _run(
                mod.llm_complete_stream(
                    model="glm-5.2",
                    messages=[{"role": "user", "content": "hi"}],
                )
            )
        events = [p["event"] for _, p in bus.emits]
        assert events == ["finish"]
        assert bus.emits[0][1]["payload"]["reason"] == "error"

    def test_zero_accumulation_auth_error_classified(self) -> None:
        """零累积 HTTP 401 失败 → LLMProviderError（分类摘要 + 根因尾部 + __cause__）。

        异常文本经 MCP 错误链透传后，内核折叠文案 280 字截断保头部——分类
        摘要必须位于 str() 开头才能在用户可见文本中存活。
        """
        # plugins/conftest 每测逐出裸名缓存：函数内 import 与被测 server.py
        # 同批装载，类对象同一实例（模块级 import 会持有逐出前的旧类）。
        import exceptions as module_exceptions
        from _root_api import _llm_wire_stack as module_wire  # noqa: PLC0415

        mod = _load_server()
        bus = FakeBus()
        adapter = FakeAdapter(
            connect_exc=module_wire.WireHTTPError(401, "Error code: 401 - Invalid API key")
        )
        with pytest.raises(Exception) as exc_info:  # noqa: PT011,BLE001 —— 断言具体类型在下方
            self._call(mod, bus, adapter)
        err = exc_info.value
        assert isinstance(err, module_exceptions.LLMProviderError)
        assert err.category.startswith("认证失败"), err.category
        assert err.model == "glm-5.2"
        assert "WireHTTPError" in err.cause
        assert "401" in err.cause
        # 性质断言：分类摘要在 str() 头部（截断存活），根因尾部可读。
        text = str(err)
        assert text.startswith("LLM 供应商调用失败[认证失败（"), text
        assert "（model=glm-5.2）" in text
        assert isinstance(err.__cause__, module_wire.WireHTTPError)

    def test_zero_accumulation_timeout_maps_to_timeout_category(self) -> None:
        """第二组区分输入：超时 → 超时分类（L5 零裸穿——RuntimeError 形态不得穿透边界）。

        装机 2026-11-05 反面：WireTimeoutError（RuntimeError 子类）炸穿 MCP
        tools/call——本断言即该形态的边界回归面。
        """
        import exceptions as module_exceptions  # 同批装载见首测注释
        from _root_api import _llm_wire_stack as module_wire  # noqa: PLC0415

        mod = _load_server()
        bus = FakeBus()
        adapter = FakeAdapter(
            connect_exc=module_wire.WireTimeoutError(
                "Stream first chunk timeout (incl. connect): no response for 180s"
            )
        )
        with pytest.raises(Exception) as exc_info:  # noqa: PT011,BLE001
            self._call(mod, bus, adapter)
        err = exc_info.value
        assert isinstance(err, module_exceptions.LLMProviderError)
        assert err.category.startswith("LLM 调用超时"), err.category
        assert isinstance(err.__cause__, module_wire.WireTimeoutError)
        assert not isinstance(err, module_wire.WireTimeoutError)  # 零裸穿：类型已换发

    def test_zero_accumulation_unclassified_exception_passthrough(self) -> None:
        """未命中分类表的异常原样上抛（类型不换、不误归因）。"""
        mod = _load_server()
        bus = FakeBus()

        class Boom(Exception):
            pass

        adapter = FakeAdapter(connect_exc=Boom("conn lost"))
        with pytest.raises(Boom):
            self._call(mod, bus, adapter)

    def test_usage_emitted_before_finish(self) -> None:
        """usage 事件在 finish 前发出（token 字段映射为 input/output_tokens）。"""
        mod = _load_server()
        bus = FakeBus()
        usage = {
            "prompt_tokens": 7,
            "completion_tokens": 3,
            "total_tokens": 10,
            "cached_tokens": 2,
        }
        self._call(mod, bus, FakeAdapter(chunks=[_text("hi")], usage=usage))
        events = [p["event"] for _, p in bus.emits]
        assert events == ["block_start", "text_delta", "block_end", "usage", "finish"]
        usage_payload = bus.emits[-2][1]["payload"]
        assert usage_payload["input_tokens"] == 7
        assert usage_payload["output_tokens"] == 3
        assert bus.emits[-1][1]["payload"]["reason"] == "stop"

    def test_keepalive_during_slow_stream(self) -> None:
        """心跳：chunk 间隔超过阈值时发 keepalive（不打断块序列）。"""
        mod = _load_server()
        bus = FakeBus()
        adapter = FakeAdapter(chunks=[_text("x") for _ in range(3)], chunk_delay=0.08)
        _inject(mod, "event-bus", bus)
        mod._adapter = adapter
        old_interval = mod.KEEPALIVE_INTERVAL_SECONDS
        mod.KEEPALIVE_INTERVAL_SECONDS = 0.05
        try:
            result = _run(
                mod.llm_complete_stream(
                    model="glm-5.2",
                    messages=[{"role": "user", "content": "hi"}],
                )
            )
        finally:
            mod.KEEPALIVE_INTERVAL_SECONDS = old_interval
        assert result["status"] == "streamed"
        events = [p["event"] for _, p in bus.emits]
        assert "keepalive" in events
        assert events.index("block_start") < events.index("finish")
        # keepalive 无业务载荷（仅信封）
        ka = next(params for _, params in bus.emits if params["event"] == "keepalive")
        assert ka["payload"].keys() == _ENVELOPE_KEYS

    def test_stream_without_event_bus_still_returns(self) -> None:
        """event-bus 未注入 → 流式推送降级，服务仍返回 streamed（不抛 KeyError）。"""
        mod = _load_server()
        # 不注入 event-bus（get_capability 抛 KeyError → 内部降级）
        mod._adapter = FakeAdapter(chunks=[_text("hi")])
        result = _run(
            mod.llm_complete_stream(
                model="glm-5.2",
                messages=[{"role": "user", "content": "hi"}],
            )
        )
        assert result["status"] == "streamed"
        assert result["stream_id"]

    def test_bus_notify_failure_does_not_break_stream(self) -> None:
        """notify 抛错 → fire-and-forget 语义，不阻断流式调用与返回。"""
        mod = _load_server()
        bus = FakeBus(fail=True)
        result = self._call(mod, bus, FakeAdapter(chunks=[_text("hi")]))
        assert result["status"] == "streamed"
        assert mod._adapter.calls[0]["stream"] is True

    # ── 返回值聚合契约：完整 LLMResponse 同构字段 ────────────────

    def test_return_carries_full_text_response(self) -> None:
        """纯文本响应：返回 dict 含 text/tool_calls/thinking_text/usage/finish_reason。"""
        mod = _load_server()
        bus = FakeBus()
        usage = {"prompt_tokens": 5, "completion_tokens": 9, "total_tokens": 14, "cached_tokens": 0}
        result = self._call(
            mod,
            bus,
            FakeAdapter(
                chunks=[_text("He"), _text("llo")],
                text="Hello",
                thinking_text="plan",
                usage=usage,
                finish_reason="stop",
            ),
        )

        assert result["status"] == "streamed"
        assert result["stream_id"].startswith("stream_")
        assert result["text"] == "Hello"
        assert result["tool_calls"] == []
        assert result["thinking_text"] == "plan"
        assert result["usage"] == usage
        assert result["finish_reason"] == "stop"
        # 流式推送保留（逐字事件不因聚合返回而消失；usage 在 finish 前）
        events = [p["event"] for _, p in bus.emits]
        assert events == ["block_start", "text_delta", "text_delta", "block_end", "usage", "finish"]

    def test_return_carries_full_tool_call_response(self) -> None:
        """工具调用响应（区分度输入）：tool_calls/finish_reason=tool_calls 如实回传。"""
        mod = _load_server()
        bus = FakeBus()
        tool_calls = [
            {
                "id": "call_001",
                "name": "bash",
                "arguments": '{"cmd": "ls"}',
            }
        ]
        result = self._call(
            mod,
            bus,
            FakeAdapter(
                chunks=[_text("x")],
                text=None,
                tool_calls=tool_calls,
                thinking_text=None,
                usage=None,
                finish_reason="tool_calls",
            ),
        )

        assert result["text"] is None
        assert result["tool_calls"] == tool_calls
        assert result["thinking_text"] is None
        assert result["usage"] == {}
        assert result["finish_reason"] == "tool_calls"

    def test_return_maps_unknown_finish_reason_and_none_usage(self) -> None:
        """未知 finish_reason 收敛为 stop、无 usage 空 dict（协议四值契约）。"""
        mod = _load_server()
        bus = FakeBus()
        result = self._call(
            mod,
            bus,
            FakeAdapter(
                chunks=[_text("hi")],
                text="hi",
                tool_calls=[],
                thinking_text=None,
                usage=None,
                finish_reason="content_filter",
            ),
        )
        assert result["finish_reason"] == "stop"
        assert result["usage"] == {}

    def test_agent_level_passthrough_sets_priority(self) -> None:
        """agent_level 经 kwargs 透传 → 本进程 KeyPool 优先级落位（跨进程透传契约）。"""
        mod = _load_server()
        bus = FakeBus()

        from key_pool import get_agent_priority

        # 在 adapter 调用时（与 complete_stream 同一协程上下文）读优先级：
        # contextvar 只在任务上下文内可见，测试侧读不到跨任务写入。
        captured: dict[str, int] = {}

        class _RecordingAdapter(FakeAdapter):
            async def completion(self, **kwargs: Any) -> Any:
                captured["priority"] = get_agent_priority()
                return await super().completion(**kwargs)

        _inject(mod, "event-bus", bus)
        mod._adapter = _RecordingAdapter(chunks=[_text("hi")], text="hi")

        result = _run(
            mod.llm_complete_stream(
                model="glm-5.2",
                messages=[{"role": "user", "content": "hi"}],
                agent_level="L1",
            )
        )
        assert result["status"] == "streamed"
        assert captured["priority"] == 1  # L1 → 1
        # 透传键不得泄漏给 adapter（上游请求体不认 agent_level）
        assert "agent_level" not in mod._adapter.calls[0]

    def test_thinking_param_passthrough_to_adapter(self) -> None:
        """llm.yaml default_params 的 thinking 经 kwargs 透传 → adapter 收到。

        server 调 adapter.completion 时 default_params 整体随 kwargs 透传，
        adaptive thinking 配置在 adapter 侧生效（漏传即退化为模型默认思考预算）。
        """
        mod = _load_server()
        bus = FakeBus()
        captured: dict[str, Any] = {}

        class _RecordingAdapter(FakeAdapter):
            async def completion(self, **kwargs: Any) -> Any:
                captured.update(kwargs)
                return await super().completion(**kwargs)

        _inject(mod, "event-bus", bus)
        mod._adapter = _RecordingAdapter(chunks=[_text("hi")], text="hi")

        result = _run(
            mod.llm_complete_stream(
                model="minimax/MiniMax-M3",
                messages=[{"role": "user", "content": "hi"}],
                thinking={"type": "adaptive"},
                _call_context={"thread_id": "t1"},
            )
        )
        assert result["status"] == "streamed"
        assert captured.get("thinking") == {"type": "adaptive"}
        # 内核路由信封非模型参数，不得透传给 adapter/上游
        assert "_call_context" not in captured

    # ── 取消轮询：run suspended → interrupted 半截返回 ──────────────


class TestModelDefaultParamsFill:
    """llm.complete_stream 服务侧参数回填（单一真值 = llm.yaml 模型条目）。

    契约（2026-09-03 用户裁定）：调用方（llm_core/压缩等）只需给模型名；
    未显式传的参数由本服务按模型条目 default_params 补齐；显式传参恒优先；
    模型条目未配置的键不发——不发明 0.7/4096 之类的兜底值，上游按模型
    自身默认运行。
    """

    def _set_models(self, monkeypatch: Any, models: dict[str, Any]) -> None:
        """把伪 llm.yaml models 段注入 _config_models（monkeypatch 自动还原）。"""
        import _config_models

        monkeypatch.setattr(
            _config_models, "_config", {"llm": {"models": models}}
        )

    def _run_call(
        self,
        mod: Any,
        *,
        model: str,
        call_kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        """调用 llm_complete_stream 并返回 RecordingAdapter 捕获的完成参数。"""

        class _RecordingAdapter(FakeAdapter):
            captured: dict[str, Any] = {}

            async def completion(self, **kwargs: Any) -> Any:
                self.captured = dict(kwargs)
                return await super().completion(**kwargs)

        rec = _RecordingAdapter(chunks=[_text("ok")], text="ok")
        _inject(mod, "event-bus", FakeBus())
        mod._adapter = rec
        result = _run(
            mod.llm_complete_stream(
                model=model,
                messages=[{"role": "user", "content": "hi"}],
                **call_kwargs,
            )
        )
        assert result["status"] == "streamed"
        return rec.captured

    @pytest.mark.parametrize(
        ("model_id", "default_params"),
        [
            (
                "fill-model-a",
                {
                    "temperature": 0.3,
                    "max_tokens": 555,
                    "thinking": {"type": "enabled"},
                },
            ),
            ("fill-model-b", {"temperature": 1.2, "max_tokens": 77, "top_p": 0.5}),
            ("fill-model-c", {"temperature": 0.5}),
        ],
        ids=["full-params", "with-top-p", "temperature-only"],
    )
    def test_omitted_params_filled_from_model_entry(
        self,
        monkeypatch: Any,
        model_id: str,
        default_params: dict[str, Any],
    ) -> None:
        """调用方未传的参数按模型条目 default_params 逐键补齐。

        fill-model-c 只有 temperature——max_tokens 必须缺席而非回退 4096
        （不发明模型条目未配置的值）。
        """
        mod = _load_server()
        self._set_models(
            monkeypatch,
            {model_id: {"provider": "p", "model_name": "m", "default_params": default_params}},
        )
        captured = self._run_call(mod, model=model_id, call_kwargs={})
        for key, value in default_params.items():
            assert captured.get(key) == value
        # 性质：temperature/max_tokens 只在模型条目写了时才出现在请求里
        for key in ("temperature", "max_tokens"):
            if key not in default_params:
                assert key not in captured

    def test_explicit_params_override_model_entry(self, monkeypatch: Any) -> None:
        """调用方显式传参恒优先；未显式传的键仍按模型条目回填。"""
        mod = _load_server()
        self._set_models(
            monkeypatch,
            {
                "fill-model-x": {
                    "provider": "p",
                    "model_name": "m",
                    "default_params": {
                        "temperature": 0.3,
                        "max_tokens": 555,
                        "thinking": {"type": "enabled"},
                    },
                }
            },
        )
        captured = self._run_call(
            mod,
            model="fill-model-x",
            call_kwargs={"temperature": 0.9, "max_tokens": 123},
        )
        assert captured["temperature"] == 0.9
        assert captured["max_tokens"] == 123
        assert captured["thinking"] == {"type": "enabled"}

    @pytest.mark.parametrize(
        "models",
        [
            {"fill-model-naked": {"provider": "p", "model_name": "m"}},
            {},
        ],
        ids=["entry-without-default-params", "unknown-model"],
    )
    def test_no_default_params_sends_no_sampling_args(
        self, monkeypatch: Any, models: dict[str, Any]
    ) -> None:
        """模型条目缺 default_params 或模型未知 → 不发任何采样参数。

        此前函数签名默认 temperature=0.7/max_tokens=4096 恒发送——调用方
        （如压缩）的请求参数与 llm.yaml 模型配置脱钩且不可辨识来源。
        """
        mod = _load_server()
        self._set_models(monkeypatch, models)
        captured = self._run_call(
            mod, model="fill-model-naked", call_kwargs={}
        )
        assert "temperature" not in captured
        assert "max_tokens" not in captured


class _FakeRunStatus:
    """伪 pipeline-executor 能力句柄：get_run_status 按预设序列返回。"""

    def __init__(self, statuses: list[dict[str, Any]]) -> None:
        self._statuses = list(statuses)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((method, params))
        if self._statuses:
            return self._statuses.pop(0)
        return {"status": "running"}


class TestCancelPolling:
    """complete_stream 取消轮询：run suspended → interrupted 半截返回。"""

    def test_run_suspended_mid_stream_returns_interrupted(self) -> None:
        """流式期间轮询见 suspended → on_chunk 中断 → interrupted 返回 + partial 快照。"""
        mod = _load_server()
        bus = FakeBus()
        # 起手 running → 首个轮询 suspended（chunk 间隔内停止）
        run_status = _FakeRunStatus([{"status": "running"}, {"status": "suspended"}])
        _inject(mod, "event-bus", bus)
        _inject(mod, "pipeline-executor", run_status)
        adapter = FakeAdapter(chunks=[_text("He"), _text("llo")], chunk_delay=0.1)
        mod._adapter = adapter
        old_interval = mod.CANCEL_POLL_INTERVAL_SECONDS
        mod.CANCEL_POLL_INTERVAL_SECONDS = 0.02
        try:
            result = _run(
                mod.llm_complete_stream(
                    model="glm-5.2",
                    messages=[{"role": "user", "content": "hi"}],
                    run_id="run-abc",
                )
            )
        finally:
            mod.CANCEL_POLL_INTERVAL_SECONDS = old_interval

        assert result["status"] == "interrupted"
        assert result["finish_reason"] == "interrupted"
        # 中断发生在第二个 chunk 处：两段均已累积（accumulate 先于取消检查）
        assert result["partial"]["text"] == "Hello"
        # run_id 不透传给 adapter（llm_service 内部消费键）
        assert "run_id" not in adapter.calls[0]
        # 轮询按 run_id 查询
        assert run_status.calls[0][0] == "get_run_status"
        assert run_status.calls[0][1] == {"run_id": "run-abc"}

    def test_run_suspended_at_start_skips_llm_call(self) -> None:
        """起手检查即 suspended → 不起 LLM 调用，直接 interrupted 返回。"""
        mod = _load_server()
        bus = FakeBus()
        run_status = _FakeRunStatus([{"status": "suspended"}])
        _inject(mod, "event-bus", bus)
        _inject(mod, "pipeline-executor", run_status)
        adapter = FakeAdapter(chunks=[_text("x")])
        mod._adapter = adapter

        result = _run(
            mod.llm_complete_stream(
                model="glm-5.2",
                messages=[{"role": "user", "content": "hi"}],
                run_id="run-abc",
            )
        )
        assert result["status"] == "interrupted"
        assert result["partial"]["text"] is None
        # 未调用 adapter（不起空 LLM 调用）
        assert adapter.calls == []
        # 兜底 finish 已发（消费端终止等待）
        events = [p["event"] for _, p in bus.emits]
        assert events == ["finish"]

    def test_run_precheck_failure_continues_best_effort(self) -> None:
        """起手检查通道故障（get_run_status 抛错）→ 按未取消继续，LLM 调用照常。

        取消感知是增强能力，检查通道故障不阻断流式主流程（best-effort 契约）。
        """

        class _BrokenRunStatus:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, Any]]] = []

            async def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
                self.calls.append((method, params))
                raise RuntimeError("poll channel down")

        mod = _load_server()
        bus = FakeBus()
        run_status = _BrokenRunStatus()
        _inject(mod, "event-bus", bus)
        _inject(mod, "pipeline-executor", run_status)
        adapter = FakeAdapter(chunks=[_text("ok")])
        mod._adapter = adapter

        result = _run(
            mod.llm_complete_stream(
                model="glm-5.2",
                messages=[{"role": "user", "content": "hi"}],
                run_id="run-abc",
            )
        )
        assert result["status"] == "streamed"
        assert adapter.calls, "起手检查失败不应跳过 LLM 调用"
        assert run_status.calls[0][0] == "get_run_status"

    def test_run_polling_disabled_without_run_id(self) -> None:
        """无 run_id → 不启动轮询（域门控），正常流式返回。"""
        mod = _load_server()
        bus = FakeBus()
        run_status = _FakeRunStatus([{"status": "suspended"}])
        _inject(mod, "event-bus", bus)
        _inject(mod, "pipeline-executor", run_status)
        adapter = FakeAdapter(chunks=[_text("hi")], text="hi")
        mod._adapter = adapter

        result = _run(
            mod.llm_complete_stream(
                model="glm-5.2",
                messages=[{"role": "user", "content": "hi"}],
            )
        )
        assert result["status"] == "streamed"
        assert result["partial"] is None
        # pipeline-executor 未被调用（门控生效）
        assert run_status.calls == []
        events = [p["event"] for _, p in bus.emits]
        assert events[-1] == "finish"

    def test_partial_none_on_normal_completion(self) -> None:
        """正常完成：partial 恒为 None（半截快照只在异常/取消路径返回）。"""
        mod = _load_server()
        bus = FakeBus()
        _inject(mod, "event-bus", bus)
        mod._adapter = FakeAdapter(chunks=[_text("hi")], text="hi")
        result = _run(
            mod.llm_complete_stream(
                model="glm-5.2",
                messages=[{"role": "user", "content": "hi"}],
            )
        )
        assert result["status"] == "streamed"
        assert result["partial"] is None


class TestCompleteRetired:
    """llm.complete 退役：注册表无该工具、模块无处理器。"""

    def test_complete_not_registered(self) -> None:
        mod = _load_server()
        assert "llm.complete" not in mod.plugin._tools
        assert "llm.complete_stream" in mod.plugin._tools
        assert "llm.health_check" in mod.plugin._tools
        assert "http.handle" in mod.plugin._tools

    def test_complete_handler_removed(self) -> None:
        """server.py 不再导出 llm_complete 处理器（服务方法已退役）。"""
        mod = _load_server()
        assert not hasattr(mod, "llm_complete")
        assert hasattr(mod, "llm_complete_stream")

    def test_health_check_still_registered(self) -> None:
        """health_check 保留（不受退役影响）。"""
        mod = _load_server()
        assert "llm.health_check" in mod.plugin._tools


class TestHttpHandleDispatch:
    """http.handle 工具必须绑定域分发器 http_handle（60ef33d02 回归：装饰器
    错挂 _handle_thinking_mode 致 config/llm 段全 404——sub 按 thinking-mode
    前缀截取成 dels/faults/空串）。"""

    def test_bound_to_domain_dispatcher(self) -> None:
        """注册的 http.handle handler 是域分发器而非 thinking-mode 单域处理器。"""
        mod = _load_server()
        handler = mod.plugin._tools["http.handle"].handler
        assert handler.__name__ == "http_handle"

    def test_config_domain_returns_200_through_registered_handler(self) -> None:
        """经注册 handler 打 config/llm 路径返回 200（直呼 http_handle 会绕开注册面）。"""
        mod = _load_server()
        handler = mod.plugin._tools["http.handle"].handler
        for path in (
            "/ext/llm_service/config/llm/presets",
            "/ext/llm_service/config/llm/provider-types",
        ):
            result = _run(handler(path=path, method="GET", raw_body=""))
            assert result["success"] is True
            assert result["data"]["status"] == 200, path


class TestManifestServices:
    """plugin.json 服务声明与实现一致（G2 双写对照）。"""

    def test_manifest_services_names(self) -> None:
        """plugin.json capabilities.services 名单：complete_stream 在、complete 不在。"""
        manifest = json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        services = [s["name"] for s in manifest["capabilities"]["services"]]
        assert "llm.complete_stream" in services
        assert "llm.complete" not in services
        assert "llm.health_check" in services
        assert "http.handle" in services

    def test_manifest_schema_matches_complete_old_schema(self) -> None:
        """complete_stream 的 input_schema 与退役前 llm.complete 相同（model/messages/tools/...）。"""
        manifest = json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        svc = next(s for s in manifest["capabilities"]["services"] if s["name"] == "llm.complete_stream")
        schema = svc["input_schema"]
        props = schema["properties"]
        assert set(props.keys()) == {"model", "messages", "tools", "temperature", "max_tokens"}
        assert schema["required"] == ["model", "messages"]
        assert props["model"]["type"] == "string"
        assert props["messages"]["type"] == "array"
        assert props["tools"]["type"] == "array"
        assert props["temperature"]["type"] == "number"
        assert props["max_tokens"]["type"] == "integer"
