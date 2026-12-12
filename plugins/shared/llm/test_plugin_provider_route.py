# @feature: FP-T07 llm api | @ci: python-coverage
"""网关 provider 插件路由分支测试（2026-11-04 网关化第二步）。

契约（ADR 2026-11-04-llm-default-gateway-and-provider-plugins，DSH 要求对照）：
- providers.<name>.via=plugin 的模型改调 llm_provider.<provider_type>.* 契约方
  （传输在插件）；路由/池化/兜底/用量留网关
- 凭据两形态：provider 有 keys=网关托管（逐 slot 试、失败契约翻译自有
  异常进既有冷却/换 key 机）；无 keys=插件自持（单次调用，plugin 自理上游）
- 失败契约=data.llm_failure{code,message,retry_after?,request_id?} → 网关翻译
  结构化失败异常（复用 classify_error/冷却机制）
- via 未声明 → 内置直连路径原样（零迁移）；caller 未注入 → fail-closed
- _plugin_call_ctx 由 server 层携带（流事件信封），仅插件路径下发、内置路径
  必须弹出（不外泄上游）

外部依赖全桩（caller/route 查表/wire 层），绝不触网。
"""

from __future__ import annotations

import importlib
import random
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
_s = str(_PLUGIN_DIR)
while _s in sys.path:
    sys.path.remove(_s)
sys.path.insert(0, _s)

for _bare in ("adapter", "exceptions", "key_pool", "router_factory"):
    sys.modules.pop(_bare, None)

import adapter as adapter_mod  # noqa: E402
import router_factory as _rf_mod  # noqa: E402

# ─────────────────────────── 桩件 ───────────────────────────


class _StubCaller:
    """provider 插件 caller 桩：记录 (ns, method, params) 并按队列出参。"""

    def __init__(self, results: list[Any]) -> None:
        self._results = list(results)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def __call__(
        self, ns: str, method: str, params: dict[str, Any], timeout: float | None = None
    ) -> Any:
        self.calls.append((ns, method, dict(params)))
        result = self._results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def _ok_data(text: str = "答复") -> dict[str, Any]:
    return {
        "status": "streamed",
        "text": text,
        "tool_calls": [],
        "thinking_text": None,
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        "finish_reason": "stop",
    }


def _fail_data(code: str, message: str = "上游故障") -> dict[str, Any]:
    return {"status": "error", "llm_failure": {"code": code, "message": message}}


def _make_adapter(caller: Any) -> adapter_mod.KeyPoolAdapter:
    ad = adapter_mod.KeyPoolAdapter(router=None)
    ad.set_plugin_provider_caller(caller)
    return ad


def _route(model_id: str, provider_type: str = "sample") -> dict[str, str]:
    return {"provider_type": provider_type}


def _patch_route(monkeypatch: pytest.MonkeyPatch, model_id: str | None, provider_type: str = "sample") -> None:
    """钉住路由查表：model_id 命中 → via plugin；None → 未声明（恒 None）。"""
    monkeypatch.setattr(
        _rf_mod,
        "get_plugin_provider_route",
        lambda mid: _route(mid, provider_type) if (model_id and mid == model_id) else None,
    )
    monkeypatch.setattr(_rf_mod, "get_provider_for_model", lambda mid: "sample-prov" if (model_id and mid == model_id) else "")
    monkeypatch.setattr(_rf_mod, "get_key_pool", lambda _p: None)


def _base_kwargs(**extra: Any) -> dict[str, Any]:
    kw: dict[str, Any] = {
        "model": "sample-model",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
        "_plugin_call_ctx": {"stream_id": "stream_x", "pipeline_id": "p1"},
    }
    kw.update(extra)
    return kw


def _rich_data() -> dict[str, Any]:
    return {
        "status": "streamed",
        "text": "正文",
        "tool_calls": [{"id": "call_1", "name": "lookup", "arguments": '{"q": 1}'}],
        "thinking_text": "先想",
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5, "cached_tokens": 1},
        "finish_reason": "tool_calls",
    }


async def _stream(ad: Any, **extra: Any) -> tuple[Any, list[dict[str, Any]]]:
    """经真实流式消费机跑一次 via=plugin 调用，返回 (最终响应, on_chunk 事件序列)。"""
    events: list[dict[str, Any]] = []
    resp = await ad._call_streaming(
        "sample-model",
        [{"role": "user", "content": "hi"}],
        on_chunk=events.append,
        inter_chunk_timeout=30,
        first_chunk_timeout=5,
        **extra,
    )
    return resp, events


def _load_server() -> Any:
    """按显式路径加载 llm 插件 server 模块（唯一模块名隔离同名 server.py）。"""
    mod_name = "llm_server_plugin_route_test"
    sys.modules.pop(mod_name, None)
    spec = importlib.util.spec_from_file_location(mod_name, _PLUGIN_DIR / "server.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


class _Bus:
    """伪 event-bus capability handle：记录出站事件。"""

    def __init__(self) -> None:
        self.emits: list[tuple[str, dict[str, Any]]] = []

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        self.emits.append((method, params))


# ─────────────────────────── 路由分支 ───────────────────────────


async def test_via_plugin_routes_to_caller_and_returns_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """via 声明模型 → 调 llm_provider.<type>.complete_stream；聚合响应经消费机
    还原成流事件与最终响应；stream_ctx（流事件信封）下发插件；_plugin_call_ctx
    不残留进上游参数面。"""
    _patch_route(monkeypatch, "sample-model")
    caller = _StubCaller([_ok_data("来自插件")])
    ad = _make_adapter(caller)

    resp, events = await _stream(ad, _plugin_call_ctx={"stream_id": "stream_x", "pipeline_id": "p1"})

    assert resp.text == "来自插件"
    assert resp.finish_reason == "stop"
    assert events == [{"type": "text", "content": "来自插件"}]
    assert len(caller.calls) == 1
    ns, method, params = caller.calls[0]
    assert ns == "llm_provider.sample"
    assert method == "complete_stream"
    assert params["model"] == "sample-model"
    assert params["messages"] == [{"role": "user", "content": "hi"}]
    assert params["stream_ctx"]["stream_id"] == "stream_x"
    assert "_plugin_call_ctx" not in params


async def test_via_absent_uses_builtin_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """via 未声明 → 不进插件分支（无 caller 调用；无 pool 落 Router 原路径）。"""
    _patch_route(monkeypatch, None)
    caller = _StubCaller([_ok_data()])
    ad = _make_adapter(caller)

    with pytest.raises(RuntimeError, match="缺 api_base"):
        await ad._do_completion(**_base_kwargs())
    assert len(caller.calls) == 0


async def test_missing_caller_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """via 声明但 caller 未注入（提供方未装载）→ fail-closed 显式报错。"""
    _patch_route(monkeypatch, "sample-model")
    ad = adapter_mod.KeyPoolAdapter(router=None)  # 不注入 caller

    with pytest.raises(RuntimeError, match="fail-closed|provider caller"):
        await ad._do_completion(**_base_kwargs())


# ─────────────────────────── 失败契约翻译 ───────────────────────────


@pytest.mark.parametrize(
    ("code", "expected_code"),
    [
        ("rate_limit", "rate_limit"),
        ("auth", "auth"),
        ("quota", "quota"),
        ("service_down", "service_down"),
        ("bad_request", "bad_request"),
    ],
)
async def test_failure_contract_translated_to_own_exception(
    monkeypatch: pytest.MonkeyPatch, code: str, expected_code: str
) -> None:
    """llm_failure{code} → _PluginProviderFailure（自有失败词汇，kind 结构化
    供 KeySlot 冷却机直接消费，无第三方异常依赖）。未知 code 兜底
    service_down。"""
    _patch_route(monkeypatch, "sample-model")
    caller = _StubCaller([_fail_data(code)])
    ad = _make_adapter(caller)

    with pytest.raises(adapter_mod._PluginProviderFailure) as ei:
        await ad._do_completion(**_base_kwargs())
    assert ei.value.code == expected_code


# ─────────────────────────── 凭据两形态 ───────────────────────────


async def test_plugin_managed_no_pool_single_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """插件自持（provider 无 keys → 无 pool）：单次调用，不查 slot。"""
    _patch_route(monkeypatch, "sample-model")
    caller = _StubCaller([_ok_data("来自插件")])
    ad = _make_adapter(caller)
    monkeypatch.setattr(_rf_mod, "get_key_pool", lambda _provider: None)

    resp, _events = await _stream(ad)
    assert resp.text == "来自插件"
    assert "api_key" not in caller.calls[0][2]
    assert "api_base" not in caller.calls[0][2]


async def test_gateway_managed_keys_inject_slot_and_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """网关托管（provider 有 keys → pool）：slot 的 api_base/api_key 注入插件
    参数；首 key 失败（rate_limit 冷却）换次 key 重试成功。"""

    class _FakeSlot:
        def __init__(self, key_id: str, key: str, base: str) -> None:
            self.key_id = key_id
            self.api_key = key
            self.api_base = base
            self.handled: list[Any] = []
            self.released = False

        def release(self) -> None:
            self.released = True

        def on_success(self) -> None:
            pass

        def handle_error(self, info: Any) -> None:
            self.handled.append(info)

    slots = [_FakeSlot("k1", "sk-first", "https://first.example"), _FakeSlot("k2", "sk-second", "https://second.example")]

    class _FakePool:
        def __init__(self, slots: list[Any]) -> None:
            self.slots = slots
            self._i = 0

        async def acquire_slot(self) -> Any:
            slot = self.slots[self._i]
            self._i += 1
            return slot

    _patch_route(monkeypatch, "sample-model")
    caller = _StubCaller([_fail_data("rate_limit", "首 key 限流"), _ok_data("次 key 成功")])
    ad = _make_adapter(caller)
    fake_pool = _FakePool(slots)
    monkeypatch.setattr(_rf_mod, "get_key_pool", lambda provider: fake_pool if provider == "sample-prov" else None)
    monkeypatch.setattr(_rf_mod, "get_provider_for_model", lambda mid: "sample-prov" if mid == "sample-model" else "")

    resp, _events = await _stream(ad)

    assert resp.text == "次 key 成功"
    assert caller.calls[0][2]["api_key"] == "sk-first"
    assert caller.calls[1][2]["api_key"] == "sk-second"
    assert caller.calls[1][2]["api_base"] == "https://second.example"
    assert slots[0].handled  # 首 key 进了冷却策略
    assert slots[0].released
    assert slots[1].released


# ─────────────────────────── 路由查表（router_factory 面） ───────────────────────────


def test_plugin_provider_route_from_provider_via(monkeypatch: pytest.MonkeyPatch) -> None:
    """build_router 按 providers.<name>.via=plugin 填路由表；重置后下一代整体替换。"""
    data = {
        "models": {
            "m-plugin": {"provider": "prov-x", "model_name": "m-plugin"},
            "m-direct": {"provider": "prov-y", "model_name": "m-direct"},
        },
        "providers": {
            "prov-x": {"type": "openai", "via": "plugin", "provider_type": "sample"},
            "prov-y": {"type": "openai"},
        },
    }

    class _FakeLoader:
        def __init__(self, d: Any) -> None:
            self._d = d

        def load_llm_data(self) -> Any:
            return self._d

    try:
        _rf_mod.build_router(model_loader=_FakeLoader(data))
        assert _rf_mod.get_plugin_provider_route("m-plugin") == {"provider_type": "sample"}
        assert _rf_mod.get_plugin_provider_route("m-direct") is None
        assert _rf_mod.get_plugin_provider_route("unknown") is None
    finally:
        _rf_mod.reset_router()
    # 重置只丢单例槽位：读侧仍解析上一代完整表（审计 P2-12 读侧无空窗）
    assert _rf_mod.get_plugin_provider_route("m-plugin") == {"provider_type": "sample"}
    # 下一代按新配置整体替换（配置真正变更生效）
    _rf_mod.build_router(model_loader=_FakeLoader({"models": {}, "providers": {}}))
    assert _rf_mod.get_plugin_provider_route("m-plugin") is None


async def test_via_plugin_repetition_flag_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """provider 插件回传 stream_repetition → 最终响应照常透出（网关不吞插件侧退化信号）。"""
    _patch_route(monkeypatch, "sample-model")
    caller = _StubCaller([{**_ok_data("半截"), "stream_repetition": True}])
    ad = _make_adapter(caller)

    resp, _events = await _stream(ad)

    assert resp.text == "半截"
    assert resp.stream_repetition is True


# ─────────────────────────── 聚合响应还原成消费机可消费形态 ───────────────────────────
# 回归：provider 插件按聚合契约一次返回整体结果，网关消费机按上游原始形状取数——
# 流式在首块预读处对聚合对象调 __aiter__、非流式取 .choices[0]，均当场 AttributeError
# （仓内默认配置下 cpa_gateway 名下三条模型车道自 2026-11-21 切 via=plugin 起全断）。


async def test_via_plugin_streaming_replays_aggregated_as_chunk_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """聚合响应还原成归一 chunk 流：思考 / 正文 / 工具调用 / usage / finish_reason
    经真实消费机照常出事件并聚合成最终响应。"""
    _patch_route(monkeypatch, "sample-model")
    ad = _make_adapter(_StubCaller([_rich_data()]))

    resp, events = await _stream(ad)

    types = [e["type"] for e in events]
    # thinking_end 是通道切换信号（进正文、进工具调用各补一次），不计入内容通道次序
    assert [t for t in types if t != "thinking_end"] == ["thinking", "text", "tool_call"]
    assert types.index("thinking_end") < types.index("text")
    assert resp.text == "正文"
    assert resp.thinking_text == "先想"
    assert resp.tool_calls == [{"id": "call_1", "name": "lookup", "arguments": '{"q": 1}'}]
    assert resp.usage == {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5, "cached_tokens": 1}
    assert resp.finish_reason == "tool_calls"


async def test_via_plugin_text_only_response_keeps_finish_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无工具调用的纯文本聚合：finish_reason 也不丢（与带工具调用的落点不同）。"""
    _patch_route(monkeypatch, "sample-model")
    data = {**_ok_data("答复"), "finish_reason": "length"}
    ad = _make_adapter(_StubCaller([data]))

    resp, _events = await _stream(ad)

    assert resp.finish_reason == "length"
    assert resp.usage == {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5, "cached_tokens": 0}


async def test_via_plugin_empty_aggregated_response_keeps_usage_and_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """零内容的聚合响应：不落「首块为空」超时，usage 与 finish_reason 照常回到响应。"""
    _patch_route(monkeypatch, "sample-model")
    ad = _make_adapter(_StubCaller([{**_ok_data(""), "text": None, "thinking_text": None}]))

    resp, events = await _stream(ad)

    assert events == []
    assert resp.text is None
    assert resp.finish_reason == "stop"
    assert resp.usage == {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5, "cached_tokens": 0}


@pytest.mark.parametrize(("chars", "expect_multiple"), [(5000, True), (10, False)])
async def test_via_plugin_long_text_is_replayed_in_bounded_pieces(
    monkeypatch: pytest.MonkeyPatch, chars: int, expect_multiple: bool
) -> None:
    """长正文按有界片段重放（单个流事件体量封顶），短正文不拆；拼接后逐字一致。"""
    _patch_route(monkeypatch, "sample-model")
    text = "字" * chars
    ad = _make_adapter(_StubCaller([_ok_data(text)]))

    resp, events = await _stream(ad)

    pieces = [e["content"] for e in events if e["type"] == "text"]
    assert "".join(pieces) == text == resp.text
    if expect_multiple:
        assert len(pieces) > 1
        assert max(map(len, pieces)) < len(text)  # 没有任何事件独占全文
    else:
        assert len(pieces) == 1


async def test_via_plugin_non_streaming_returns_parsed_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非流式聚合：按上游原始响应形状交给解析路径，四字段原样回到 LLMResponse。"""
    _patch_route(monkeypatch, "sample-model")
    ad = _make_adapter(_StubCaller([_rich_data()]))

    resp = await ad._call_non_streaming("sample-model", [{"role": "user", "content": "hi"}])

    assert resp.text == "正文"
    assert resp.thinking_text == "先想"
    assert resp.tool_calls == [{"id": "call_1", "name": "lookup", "arguments": '{"q": 1}'}]
    assert resp.usage == {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5, "cached_tokens": 1}
    assert resp.finish_reason == "tool_calls"


async def test_via_plugin_complete_stream_end_to_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """服务面全链路：via=plugin 模型经 llm.complete_stream 正常 streamed 返回，
    流事件与 finish 照常出站（修复前在首块预读处 AttributeError）。"""
    _patch_route(monkeypatch, "sample-model")
    ad = _make_adapter(_StubCaller([_ok_data("来自插件")]))
    mod = _load_server()
    bus = _Bus()
    mod.plugin.get_capability = lambda _n: bus  # type: ignore[method-assign]
    mod._adapter = ad

    result = await mod.llm_complete_stream(model="sample-model", messages=[{"role": "user", "content": "hi"}])

    assert result["status"] == "streamed"
    assert result["text"] == "来自插件"
    assert result["partial"] is None
    emitted = [p.get("event") for _m, p in bus.emits]
    assert "text_delta" in emitted  # 正文确以流事件出站，不是只在返回值里
    assert emitted[-1] == "finish"


def _natural_text(chars: int) -> str:
    """无复读结构的自然文本对照（不同词混排，种子固定，长度有下界）。"""
    words = ("配置", "状态", "快照", "证据", "内核", "插件", "the", "kernel", "stream", "guard", "01", "42")
    rng = random.Random(20261211)
    out: list[str] = []
    while sum(map(len, out)) < chars:
        out.append(rng.choice(words) + (" " if rng.random() < 0.2 else ""))
    return "".join(out)


@pytest.mark.parametrize(
    ("channel", "expect_stopped"), [("text", True), ("thinking", True), ("natural", False)]
)
async def test_via_plugin_replay_runs_repetition_guard(
    monkeypatch: pytest.MonkeyPatch, channel: str, expect_stopped: bool
) -> None:
    """聚合体走网关重放路径：退化内容由共享翻译器判停（截断 + 一次通知 + 透出标志），
    自然长文零误伤。

    契约门禁认「聚合契约」这条路的依据（ADR 2026-11-07 调和注）：provider 不产流事件，
    守卫在网关侧重放时生效——provider 自己回传 stream_repetition 的通路替代不了它。
    """
    _patch_route(monkeypatch, "sample-model")
    degenerate = "🍦" * 5000
    text, thinking = {
        "text": (degenerate, None),
        "thinking": ("", degenerate),
        "natural": (_natural_text(6000), None),
    }[channel]
    ad = _make_adapter(_StubCaller([{**_ok_data(text), "thinking_text": thinking}]))
    mod = _load_server()
    bus = _Bus()
    mod.plugin.get_capability = lambda _n: bus  # type: ignore[method-assign]
    mod._adapter = ad

    # 路由键齐备通知才会推送（缺 thread_id / pipeline_id 的直连调用显式不发）
    result = await mod.llm_complete_stream(
        model="sample-model",
        messages=[{"role": "user", "content": "hi"}],
        _call_context={"thread_id": "thread_x", "pipeline_id": "pipe_x", "message_id": "msg_x"},
    )

    notices = [
        p["payload"]["error"]
        for _m, p in bus.emits
        if p.get("event") == "plugin_error" and p["payload"].get("error", {}).get("code") == "LLM_STREAM_REPETITION"
    ]
    if expect_stopped:
        assert result["stream_repetition"] is True
        # 判停后出站的是有界前缀，退化全文不放行；通知恰好一条（禁静默截断、不重复）
        assert 0 < len(result["text"] or "") + len(result["thinking_text"] or "") < len(degenerate)
        assert len(notices) == 1
        assert notices[0]["retryable"] is False
    else:
        assert result["stream_repetition"] is False
        assert result["text"] == text
        assert notices == []
