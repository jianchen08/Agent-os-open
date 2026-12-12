# @feature: FP-T07 llm api | @ci: python-coverage
"""LLM 线材机器共享件——wire 薄客户端与诊断面注入开关行为测试。

断行为不断实现：build_body 请求词汇/SSE 归一/非流式归一/HTTP 失败契约/
_WireStream 生命周期（重入防护 + 关后释放）/payload 诊断双重门控（进程注入
开关缺省关 = 适配面零双写者；SDK settings 用户旋钮）。每组行为 ≥2 组有
区分度输入（防拟合：字面值配性质断言）。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SHARED_ROOT = _REPO_ROOT / "plugins" / "shared"
if str(_SHARED_ROOT) not in sys.path:
    sys.path.insert(0, str(_SHARED_ROOT))

import httpx  # noqa: E402

import _llm_wire_stack.diagnostics as diag  # noqa: E402
from _llm_wire_stack import wire as wire_mod  # noqa: E402


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _diag_seam_reset() -> Any:
    """诊断开关是进程级单态：每个用例前后强制回缺省关。"""
    diag.disable()
    yield
    diag.disable()


# ─────────────────────────── build_body：请求词汇统一 ───────────────────────────


def test_build_body_stream_minimal_vs_full_extra() -> None:
    """流式缺省形态 vs 全量形态：stream_options 键与 extra 平铺两面对照。"""
    body_min = wire_mod.build_body("m1", [{"role": "user", "content": "hi"}])
    assert body_min == {
        "model": "m1",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
        "stream_options": {"include_usage": True},
    }

    tools = [{"type": "function", "function": {"name": "bash"}}]
    body_full = wire_mod.build_body(
        "m2",
        [{"role": "user", "content": "go"}],
        tools=tools,
        extra={"temperature": 0.3, "max_tokens": None, "thinking": {"type": "enabled"}},
    )
    assert body_full["tools"] == tools
    assert body_full["temperature"] == 0.3
    assert body_full["thinking"] == {"type": "enabled"}
    # None 值参数不外发上游（外发触发参数拒绝）
    assert "max_tokens" not in body_full


def test_build_body_non_stream_has_no_stream_keys() -> None:
    """非流式形态不携带 stream/stream_options（wire_body 剥离契约的构造面）。"""
    body = wire_mod.build_body("m3", [{"role": "user", "content": "x"}], stream=False)
    assert "stream" not in body
    assert "stream_options" not in body
    assert body["model"] == "m3"


# ─────────────────────────── 归一形状：SSE chunk / 非流式响应 ───────────────────────────


def test_parse_sse_chunk_text_vs_tool_call_usage_tail() -> None:
    """文本 delta 形态 vs tool_call + usage 尾块形态 → 归一 chunk 形状。"""
    text_chunk = wire_mod._parse_sse_chunk(  # noqa: SLF001
        {"choices": [{"delta": {"content": "答"}, "finish_reason": None}]}
    )
    assert text_chunk.choices[0].delta.content == "答"
    assert text_chunk.choices[0].delta.reasoning_content is None
    assert text_chunk.choices[0].delta.tool_calls == []
    assert text_chunk.usage is None

    usage_detail = {"prompt_tokens_details": {"cached_tokens": 7}}
    tc_chunk = wire_mod._parse_sse_chunk(  # noqa: SLF001
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [{"index": 2, "id": "c9", "function": {"name": "bash", "arguments": "{\"x"}}]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8, **usage_detail},
        }
    )
    tc = tc_chunk.choices[0].delta.tool_calls[0]
    assert (tc.index, tc.id, tc.function.name, tc.function.arguments) == (2, "c9", "bash", "{\"x")
    assert tc_chunk.choices[0].finish_reason == "tool_calls"
    assert (tc_chunk.usage.prompt_tokens, tc_chunk.usage.total_tokens) == (3, 8)
    assert tc_chunk.usage.prompt_tokens_details.cached_tokens == 7
    # usage 非 dict（OpenAI 尾块 null）→ None，下游「空尾 usage 块跳过」消费
    no_usage = wire_mod._parse_sse_chunk({"choices": [], "usage": None})  # noqa: SLF001
    assert no_usage.usage is None


def test_nonstream_ns_message_vs_tool_calls() -> None:
    """纯文本响应 vs 结构化 tool_calls 响应 → 归一响应形状。"""
    text_resp = wire_mod._nonstream_ns(  # noqa: SLF001
        {"choices": [{"message": {"content": "ok", "reasoning_content": "想"}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
         "model": "mx"}
    )
    assert text_resp.choices[0].message.content == "ok"
    assert text_resp.choices[0].message.reasoning_content == "想"
    assert text_resp.choices[0].message.tool_calls == []
    assert text_resp.model == "mx"

    tool_resp = wire_mod._nonstream_ns(  # noqa: SLF001
        {"choices": [{"message": {"content": None, "tool_calls": [{"id": "t1", "function": {"name": "f", "arguments": "{}"}}]},
                      "finish_reason": "tool_calls"}]}
    )
    tc = tool_resp.choices[0].message.tool_calls[0]
    assert (tc.id, tc.function.name, tc.function.arguments) == ("t1", "f", "{}")


# ─────────────────────────── HTTP 失败契约 ───────────────────────────


def test_wire_http_error_status_kind_mapping() -> None:
    """状态码 → 失败契约 code：限流/认证族 vs 未知服务降级；显式 kind 覆盖。"""
    assert wire_mod.WireHTTPError(429, "slow").code == "rate_limit"
    assert wire_mod.WireHTTPError(401, "bad key").code == "auth"
    assert wire_mod.WireHTTPError(400, "no").code == "bad_request"
    # 映射表外状态码（如 503）→ service_down（冷却机消费面闭合）
    fallback = wire_mod.WireHTTPError(503, "down")
    assert fallback.code == "service_down"
    assert fallback.status_code == 503
    assert wire_mod.WireHTTPError(500, "x", kind="quota").code == "quota"
    assert "wire http 429" in str(wire_mod.WireHTTPError(429, "slow"))


# ─────────────────────────── _WireStream 生命周期 ───────────────────────────


class _FakeResponse:
    """假 httpx 流式响应：行脚本 + aclose 计数。"""

    def __init__(self, lines: list[str], *, aclose_error: BaseException | None = None) -> None:
        self._lines = lines
        self._aclose_error = aclose_error
        self.aclose_calls = 0

    async def aiter_lines(self) -> Any:
        for line in self._lines:
            yield line

    async def aclose(self) -> None:
        self.aclose_calls += 1
        if self._aclose_error is not None:
            raise self._aclose_error


def _sse(payload: str) -> str:
    return f"data: {payload}"


async def _collect(stream: Any) -> list[Any]:
    out: list[Any] = []
    async for chunk in stream:
        out.append(chunk)
    return out


def test_wire_stream_yields_normalized_chunks_and_stops_at_done() -> None:
    """SSE 行 → 归一 chunk；[DONE] 哨兵终止；注释行/空行/坏 JSON 行跳过。"""
    resp = _FakeResponse(
        [
            ": keepalive",
            "",
            _sse("{\"choices\":[{\"delta\":{\"content\":\"a\"}}]}"),
            _sse("not-json{{"),
            _sse("{\"choices\":[{\"delta\":{\"content\":\"b\"}}]}"),
            _sse("[DONE]"),
            _sse("{\"choices\":[{\"delta\":{\"content\":\"after-done\"}}]}"),
        ]
    )
    ws = wire_mod._WireStream(resp, "label-x")  # noqa: SLF001
    got = _run(_collect(ws))
    assert [c.choices[0].delta.content for c in got] == ["a", "b"]


def test_wire_stream_aclose_idempotent_releases_references() -> None:
    """aclose 双次只关一次（重入防护）；关闭后响应/行迭代器引用释放（§8 条款2）。"""
    resp = _FakeResponse([_sse("{\"choices\":[{\"delta\":{\"content\":\"a\"}}]}")])
    ws = wire_mod._WireStream(resp, "l")  # noqa: SLF001
    _run(ws.aclose())
    _run(ws.aclose())
    assert resp.aclose_calls == 1
    # 关后引用释放：行迭代器与响应句柄不再持有（输出完即清）
    assert ws._response is None  # noqa: SLF001
    assert ws._lines is None  # noqa: SLF001
    # 关闭态读取：__anext__ 直接终止（StopAsyncIteration，不触达已释放引用）
    with pytest.raises(StopAsyncIteration):
        _run(ws.__anext__())


def test_wire_stream_line_iter_closed_state_asserts() -> None:
    """aclose 后直读行迭代器 → AssertionError（关闭态由 __anext__ 拦截的底线）。"""
    ws = wire_mod._WireStream(_FakeResponse([]), "l")  # noqa: SLF001
    _run(ws.aclose())
    with pytest.raises(AssertionError):
        ws._line_iter()  # noqa: SLF001


def test_wire_stream_upstream_break_translates_to_stop() -> None:
    """上游中途断流（RemoteProtocolError）→ StopAsyncIteration 半截语义。"""
    import httpx

    class _Broken(_FakeResponse):
        async def aiter_lines(self) -> Any:
            yield _sse("{\"choices\":[{\"delta\":{\"content\":\"a\"}}]}")
            raise httpx.RemoteProtocolError("peer closed")

    ws = wire_mod._WireStream(_Broken([]), "l")  # noqa: SLF001

    async def _collect() -> list[Any]:
        out = []
        async for chunk in ws:
            out.append(chunk)
        return out

    assert len(_run(_collect())) == 1  # 断流前已产出的 chunk 不丢


# ─────────────────────────── payload 诊断：双重门控（单写者语义） ───────────────────────────


class _FakeClient:
    """假 httpx 客户端：stream_chat（build_request+send）与 post_chat（post）两路。"""

    def __init__(self, response: Any) -> None:
        self._response = response

    def build_request(self, *args: Any, **kwargs: Any) -> str:
        return "req"

    async def send(self, _req: str, *, stream: bool = False) -> Any:
        assert stream is True  # 流式发送契约：send(stream=True)
        return self._response

    async def post(self, _url: str, **_kw: Any) -> Any:
        return self._response


def _fake_stream_response() -> Any:
    return SimpleNamespace(status_code=200, aread=None, aclose=None)


def test_stream_chat_payload_diag_gated_by_injection_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    """注入开关关（适配面缺省）→ 发送路径零诊断调用；开（网关）→ 按契约取 model_label。"""
    calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(wire_mod, "capture_payload_diag", lambda m, b: calls.append((m, b)))
    monkeypatch.setattr(wire_mod, "_get_client", lambda: _FakeClient(_fake_stream_response()))
    body = {"model": "mx", "messages": [{"role": "user", "content": "hi"}]}

    _run(wire_mod.stream_chat("http://x", "k", dict(body), timeout=5.0, model_label="lbl/mx"))
    assert calls == []  # 缺省关：零双写者

    diag.enable_gateway_diagnostics()
    _run(wire_mod.stream_chat("http://x", "k", dict(body), timeout=5.0, model_label="lbl/mx"))
    assert len(calls) == 1
    # 流式路径以 model_label 优先（与网关复制件契约一致）
    assert calls[0][0] == "lbl/mx"
    assert calls[0][1] == body


def test_post_chat_payload_diag_gated_and_uses_wire_body(monkeypatch: pytest.MonkeyPatch) -> None:
    """非流式路径：开关关零调用；开时落盘对象 = 剥离 stream 键后的 wire_body。"""
    calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(wire_mod, "capture_payload_diag", lambda m, b: calls.append((m, b)))

    ok_resp = SimpleNamespace(status_code=200, json=lambda: {"choices": [], "model": "mx"})
    monkeypatch.setattr(wire_mod, "_get_client", lambda: _FakeClient(ok_resp))
    body = {"model": "mx", "messages": [], "stream": True, "stream_options": {"include_usage": True}}

    result = _run(wire_mod.post_chat("http://x/", "k", dict(body), timeout=5.0))
    assert calls == []  # 缺省关
    assert result.choices == []

    diag.enable_gateway_diagnostics()
    _run(wire_mod.post_chat("http://x/", "k", dict(body), timeout=5.0))
    assert len(calls) == 1
    # 非流式诊断对象 = wire_body（stream/stream_options 剥离后）
    assert calls[0][1] == {"model": "mx", "messages": []}
    assert calls[0][0] == "mx"


def test_capture_payload_diag_settings_gate_and_file_contract(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SDK settings 旋钮（用户侧）：关 = 零落盘；开 = 文件名/内容契约（对端 monitoring）。"""
    import agentos_plugin_sdk.diagnostics_settings as sdk_diag

    monkeypatch.setattr(sdk_diag, "payload_diag_dir", lambda: str(tmp_path))
    monkeypatch.setattr(sdk_diag, "read_diagnostics", lambda: {"payload_diag": False})
    body = {"model": "m-1", "messages": [{"role": "user", "content": "hi"}]}
    wire_mod.capture_payload_diag("m-1", body)  # noqa: SLF001
    assert list(tmp_path.glob("*.json")) == []

    monkeypatch.setattr(sdk_diag, "read_diagnostics", lambda: {"payload_diag": True})
    wire_mod.capture_payload_diag("m 1/x", body)  # noqa: SLF001
    files = list(tmp_path.glob("*.json"))
    assert len(files) == 1
    # 文件名契约：{ts毫秒}__{model 净化}__{msgs_hash}__{N}msg.json
    name = files[0].name
    parts = name.split("__")
    assert len(parts) == 4
    assert parts[0].isdigit()
    assert parts[1] == "m_1_x"  # 非法段净化为单下划线
    assert parts[3] == "1msg.json"
    # 内容契约：顶层即真实 HTTP body（model/messages 原样不重排）
    assert json.loads(files[0].read_text(encoding="utf-8")) == body


def test_capture_payload_diag_failure_never_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """诊断面失败不影响主路径（落盘异常吞掉不外抛）。"""
    import agentos_plugin_sdk.diagnostics_settings as sdk_diag

    monkeypatch.setattr(sdk_diag, "payload_diag_dir", lambda: str(tmp_path / "blocked"))
    monkeypatch.setattr(sdk_diag, "read_diagnostics", lambda: {"payload_diag": True})
    monkeypatch.setattr(
        Path, "write_text", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full"))
    )
    # 不抛即为过（主路径不受诊断面故障牵连）
    wire_mod.capture_payload_diag("m", {"messages": []})  # noqa: SLF001


def test_stream_post_chat_payload_diag_offloaded_with_file_contract(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """发送路径落盘走线程池下放（async-blocking 执法口径），文件契约不变。

    包装真实 capture 记录执行线程：stream_chat/post_chat 开启网关诊断后，
    capture 不得在事件循环线程执行（to_thread 下放）；端到端落盘文件名
    ``{ts毫秒}__{model}__{msgs_hash}__{N}msg.json`` 与「顶层即真实 HTTP
    body」内容契约保持（对端 monitoring/前端读面）。
    """
    import threading

    import agentos_plugin_sdk.diagnostics_settings as sdk_diag

    real_capture = wire_mod.capture_payload_diag
    loop_thread = threading.get_ident()
    seen_threads: list[int] = []

    def _capture(model: str, body: dict[str, Any]) -> None:
        seen_threads.append(threading.get_ident())
        real_capture(model, body)

    monkeypatch.setattr(wire_mod, "capture_payload_diag", _capture)
    monkeypatch.setattr(sdk_diag, "payload_diag_dir", lambda: str(tmp_path))
    monkeypatch.setattr(sdk_diag, "read_diagnostics", lambda: {"payload_diag": True})
    monkeypatch.setattr(wire_mod, "_get_client", lambda: _FakeClient(_fake_stream_response()))
    diag.enable_gateway_diagnostics()

    body = {"model": "mx", "messages": [{"role": "user", "content": "hi"}]}
    _run(wire_mod.stream_chat("http://x", "k", dict(body), timeout=5.0, model_label="lbl/mx"))

    ok_resp = SimpleNamespace(status_code=200, json=lambda: {"choices": [], "model": "mx"})
    monkeypatch.setattr(wire_mod, "_get_client", lambda: _FakeClient(ok_resp))
    _run(wire_mod.post_chat("http://x/", "k", dict(body), timeout=5.0))

    assert len(seen_threads) == 2
    # 下放证明：两次 capture 均不在事件循环线程执行
    assert all(t != loop_thread for t in seen_threads)
    # 文件契约：两路各落一份，文件名四段、顶层即真实 body
    files = sorted(tmp_path.glob("*.json"))
    assert len(files) == 2
    for f in files:
        parts = f.name.split("__")
        assert len(parts) == 4
        assert parts[0].isdigit()
        assert parts[3].endswith("msg.json")
        assert json.loads(f.read_text(encoding="utf-8")) == body


def test_diagnostics_seam_defaults_and_idempotence() -> None:
    """注入开关契约：缺省关；enable/disable 幂等；enabled() 只读判定。"""
    assert diag.enabled() is False
    diag.enable_gateway_diagnostics()
    diag.enable_gateway_diagnostics()
    assert diag.enabled() is True
    diag.disable()
    diag.disable()
    assert diag.enabled() is False


# ─────────────────── wire 行为补全（llm_core 复制件测试收编，批 3） ───────────────────
# 来源 = plugins/shared/llm_core/test_llm_wire_copy.py 中共享件未覆盖的用例
# （字段序契约 / 连接池语义 / MockTransport 全链路 / close 兜底），路径切共享件。


@pytest.fixture(autouse=True)
def _reset_shared_client(monkeypatch: pytest.MonkeyPatch) -> Any:
    """每个用例独立连接池槽位；旧池关闭，避免跨用例串用 transport。"""
    monkeypatch.setattr(wire_mod, "_shared_client", None)
    yield
    client = wire_mod._shared_client
    if client is not None:
        asyncio.run(client.aclose())
    wire_mod._shared_client = None


def test_build_body_key_order_and_messages_identity() -> None:
    """字段序契约：model/messages 在前，stream + include_usage 齐备；messages 原样。"""
    messages = [{"role": "user", "content": "hi"}]
    body = wire_mod.build_body("up-model", messages)
    assert list(body) == ["model", "messages", "stream", "stream_options"]
    assert body["model"] == "up-model"
    assert body["messages"] is messages
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}


def test_build_body_non_stream_empty_tools_and_zero_value_extra() -> None:
    """非流式：tools 空不出现；extra 0.0 不被过滤（仅 None 过滤）、thinking 平铺。"""
    body = wire_mod.build_body(
        "m",
        [{"role": "user", "content": "x"}],
        tools=[],
        stream=False,
        extra={"temperature": 0.0, "max_tokens": None, "thinking": {"type": "disabled"}},
    )
    assert "stream" not in body
    assert "stream_options" not in body
    assert "tools" not in body
    assert body["temperature"] == 0.0  # 0.0 不是 None——不得被过滤
    assert "max_tokens" not in body
    assert body["thinking"] == {"type": "disabled"}


def test_wire_stream_aclose_falls_back_to_close() -> None:
    """底层无 aclose（同步 close 形态）→ close 兜底。"""
    closed = {"count": 0}

    class _CloseLess:
        def close(self) -> None:
            closed["count"] += 1

    stream = wire_mod._WireStream(_CloseLess(), "l")  # noqa: SLF001
    _run(stream.aclose())
    assert closed["count"] == 1


def test_shared_client_is_singleton_with_bounded_stateless_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """连接池无状态（§8 条款 4）：单例、有界 32/16、trust_env=False 出口直连。"""
    captured: dict[str, Any] = {}
    real_client = httpx.AsyncClient

    def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        captured.update(kwargs)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(wire_mod.httpx, "AsyncClient", _factory)
    client = wire_mod._get_client()
    assert wire_mod._get_client() is client
    assert client.trust_env is False
    limits = captured["limits"]
    assert limits.max_connections == 32
    assert limits.max_keepalive_connections == 16


def test_aclose_shared_client_is_idempotent_and_rebuilds() -> None:
    """关闭幂等；关闭后再次取用重建活池（无残留会话）。"""
    wire_mod._get_client()
    asyncio.run(wire_mod.aclose_shared_client())
    assert wire_mod._shared_client is None
    asyncio.run(wire_mod.aclose_shared_client())  # 无池可关也不报错
    rebuilt = wire_mod._get_client()
    assert rebuilt.is_closed is False


def _mock_client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    ("status", "kind"),
    [(400, "bad_request"), (401, "auth"), (403, "auth"), (404, "bad_request"), (429, "rate_limit"), (500, "service_down")],
)
def test_stream_chat_http_status_maps_failure_code(
    monkeypatch: pytest.MonkeyPatch, status: int, kind: str
) -> None:
    """HTTP 非 200 → WireHTTPError（状态码译失败契约 code，冷却机直接消费）。"""

    async def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="upstream says no", request=request)

    monkeypatch.setattr(wire_mod, "_shared_client", _mock_client(_handler))

    async def _run_case() -> None:
        with pytest.raises(wire_mod.WireHTTPError) as ei:
            await wire_mod.stream_chat("http://gw.test/v1", "sk-1", {"model": "m"}, timeout=5.0)
        assert ei.value.status_code == status
        assert ei.value.code == kind

    asyncio.run(_run_case())


def test_stream_chat_sends_authorized_openai_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """stream_chat 发 POST {base}/chat/completions，Bearer 鉴权，body 原样。"""
    seen: dict[str, Any] = {}

    async def _handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["content_type"] = request.headers.get("content-type")
        seen["body"] = json.loads(request.content.decode("utf-8"))

        async def _body() -> Any:
            yield (_sse("{\"choices\":[{\"delta\":{\"content\":\"ok\"}}]}") + "\n\n").encode()
            yield b"data: [DONE]\n\n"

        return httpx.Response(200, content=_body(), request=request)

    monkeypatch.setattr(wire_mod, "_shared_client", _mock_client(_handler))

    body = {"model": "up", "messages": [{"role": "user", "content": "hi"}], "stream": True}

    async def _run_case() -> Any:
        stream = await wire_mod.stream_chat("http://gw.test/v1", "sk-1", body, timeout=5.0, model_label="m")
        first = await stream.__anext__()
        await stream.aclose()
        return first

    first = asyncio.run(_run_case())
    assert first.choices[0].delta.content == "ok"
    assert seen["method"] == "POST"
    assert seen["url"] == "http://gw.test/v1/chat/completions"
    assert seen["auth"] == "Bearer sk-1"
    assert seen["content_type"] == "application/json"
    assert seen["body"] == body


def test_post_chat_http_error_maps_service_down(monkeypatch: pytest.MonkeyPatch) -> None:
    """post_chat 非 200 → WireHTTPError（未知状态归 service_down，冷却面闭合）。"""

    async def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down", request=request)

    monkeypatch.setattr(wire_mod, "_shared_client", _mock_client(_handler))
    with pytest.raises(wire_mod.WireHTTPError) as ei:
        asyncio.run(wire_mod.post_chat("http://gw.test/v1", "k", {"model": "m"}, timeout=1.0))
    assert ei.value.code == "service_down"


def test_wire_timeout_error_is_runtime_error() -> None:
    """WireTimeoutError 是 RuntimeError 子类（上层错误链按传输类判别）。"""
    assert issubclass(wire_mod.WireTimeoutError, RuntimeError)
