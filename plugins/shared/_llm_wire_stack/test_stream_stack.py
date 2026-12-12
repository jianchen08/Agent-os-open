# @feature: FP-T07 llm api | @ci: python-coverage
"""LLM 线材机器共享件——流式消费机行为测试。

断行为不断实现（时序用显式小超时，无长 sleep）：
- 流式聚合主路径：正文/思考/``<think/>`` 标签状态机/工具调用增量合并/usage/
  finish_reason 观察/输出完即清；
- 截断路径：消费方 stop 信号（退化守卫）与思考超限两通道；
- 超时与取消：空流转 WireTimeoutError、停止信号中断（StreamCancelledError）；
- 诊断面开关（单写者语义）：关（缺省）= 零诊断产出；开（网关）= 速度统计
  与接收明细日志在岗；
- 非流式解析（含 <think/> 正文提取）与 minimax 正文工具调用恢复两形态；
- provider 适配器选择与 rc 回放档位解析。
"""

from __future__ import annotations

import asyncio
import json
import logging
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

import _llm_wire_stack.diagnostics as diag  # noqa: E402
from _llm_wire_stack import (  # noqa: E402
    minimax as minimax_mod,
    stream as stream_mod,
    wire as wire_mod,
)
from _llm_wire_stack.provider_adapters import (  # noqa: E402
    DeepSeekAdapter,
    MiniMaxAdapter,
    get_provider_adapter,
    resolve_replay_reasoning,
)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _diag_seam_reset() -> Any:
    """诊断开关是进程级单态：每个用例前后强制回缺省关。"""
    diag.disable()
    yield
    diag.disable()


def _chunk(
    *,
    content: str | None = None,
    reasoning: str | None = None,
    tool: tuple[str | None, str, str] | None = None,
    finish: str | None = None,
    usage: Any = None,
) -> Any:
    """构造归一 chunk（与 wire 层 _parse_sse_chunk 产物同形）。"""
    delta = SimpleNamespace(content=content, reasoning_content=reasoning, tool_calls=[])
    if tool is not None:
        tool_id, name, args = tool
        delta.tool_calls = [
            SimpleNamespace(index=0, id=tool_id, function=SimpleNamespace(name=name, arguments=args))
        ]
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish)], usage=usage)


def _usage_ns(prompt: int = 4, completion: int = 2, cached: int = 1) -> Any:
    return SimpleNamespace(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
        prompt_tokens_details=SimpleNamespace(cached_tokens=cached),
    )


class _StubStream:
    """脚本化 async 流：逐 chunk 返回；aclose 可计数/可抛/可延迟；可中途出错。"""

    def __init__(
        self,
        chunks: list[Any],
        *,
        delays: list[float] | None = None,
        aclose_error: BaseException | None = None,
        aclose_delay: float = 0.0,
        error: BaseException | None = None,
        error_after: int | None = None,
        prefetched: Any = None,
    ) -> None:
        self._chunks = list(chunks)
        self._delays = list(delays or [])
        self._idx = 0
        self.aclose_calls = 0
        self._aclose_error = aclose_error
        self._aclose_delay = aclose_delay
        self._error = error
        self._error_after = error_after
        self.iter_calls = 0
        self.closed = False
        if prefetched is not None:
            self._prefetched_first_chunk = prefetched

    def __aiter__(self) -> _StubStream:
        return self

    async def __anext__(self) -> Any:
        self.iter_calls += 1
        if self._idx < len(self._delays):
            await asyncio.sleep(self._delays[self._idx])
        if self._error is not None and self._error_after is not None and self._idx >= self._error_after:
            raise self._error
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    async def aclose(self) -> None:
        if self._aclose_delay:
            await asyncio.sleep(self._aclose_delay)
        self.closed = True
        self.aclose_calls += 1
        if self._aclose_error is not None:
            raise self._aclose_error


class _Adapter(stream_mod.WireStreamAdapter):
    """测试适配器：``_do_completion`` 回放脚本流 / 抛预设异常。"""

    def __init__(self, stream_obj: Any = None, *, exc: BaseException | None = None) -> None:
        self._stream_obj = stream_obj
        self._exc = exc
        self.calls: list[dict[str, Any]] = []

    async def _do_completion(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._exc is not None:
            raise self._exc
        return self._stream_obj


class _ListHandler(logging.Handler):
    """收集 _stream_logger 记录（propagate=False，caplog 不可达，直挂 handler）。"""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record.getMessage())


# ─────────────────────────── 流式聚合主路径 ───────────────────────────


def test_stream_aggregates_text_thinking_tools_and_usage() -> None:
    """正文/思考/工具增量/usage 聚合 + conduit 事件序列（thinking_end 收口）。"""
    stream_obj = _StubStream(
        [
            _chunk(reasoning="想一想"),
            _chunk(content="答"),
            _chunk(tool=(None, "bash", '{"cmd"')),
            # finish_reason 挂在带 tool_calls 的后续块（观察契约：后续块仅同 chunk
            # 携带 tool_calls 才更新观察值；纯 usage 尾块的 finish 不被观察）
            _chunk(tool=("call_real", "", ': "ls"}'), finish="tool_calls"),
            _chunk(usage=_usage_ns(prompt=4, completion=2, cached=1)),
        ]
    )
    events: list[dict[str, Any]] = []
    adapter = _Adapter(stream_obj)
    result = _run(
        adapter.completion("m", [{"role": "user", "content": "q"}], stream=True, on_chunk=events.append)
    )
    assert result.text == "答"
    assert result.thinking_text == "想一想"
    assert result.tool_calls == [{"id": "call_real", "name": "bash", "arguments": '{"cmd": "ls"}'}]
    assert result.finish_reason == "tool_calls"
    assert result.stream_repetition is False
    assert result.usage == {
        "prompt_tokens": 4,
        "completion_tokens": 2,
        "total_tokens": 6,
        "cached_tokens": 1,
    }
    # 占位 id 被迟到的真实 id 收编（单一关联键，不以两个 id 分叉）
    types = [e["type"] for e in events]
    assert "thinking_end" in types  # thinking→tool_calls 过渡收口
    assert "tool_call" in types
    # 消费完底层流已限时关闭（连接回收）
    assert stream_obj.aclose_calls >= 1


def test_stream_cross_chunk_think_tag_routes_two_channels() -> None:
    """``<think/>`` 标签两形态：跨 chunk（开标签整块/闭标签整块）与同 chunk 开闭。"""
    stream_obj = _StubStream(
        [
            _chunk(content="<think>想"),
            _chunk(content="一想</think>正"),
            _chunk(content="文"),
        ]
    )
    events: list[dict[str, Any]] = []
    result = _run(
        _Adapter(stream_obj).completion(
            "minimax/x", [{"role": "user", "content": "q"}], stream=True, on_chunk=events.append
        )
    )
    assert result.thinking_text == "想一想"
    assert result.text == "正文"
    thinking = [e["content"] for e in events if e["type"] == "thinking"]
    assert thinking == ["想", "一想"]
    assert {"type": "thinking_end", "content": ""} in events  # 闭标签处收口

    # 同 chunk 开闭标签：inner 直落 thinking、闭后正文直发
    result2 = _run(
        _Adapter(
            _StubStream([_chunk(content="<think>全</think>后")])
        ).completion(
            "minimax/y", [{"role": "user", "content": "q"}], stream=True, on_chunk=lambda _e: None
        )
    )
    assert result2.thinking_text == "全"
    assert result2.text == "后"


def test_stream_stop_signal_truncates_and_converges_finish_reason() -> None:
    """消费方 stop 信号：触发块文本已收、后续 chunk 不再消费 + finish_reason 收敛 length。"""
    stream_obj = _StubStream(
        [
            _chunk(content="第一句"),
            _chunk(content="重复"),
            _chunk(finish="stop", usage=_usage_ns()),  # 触发后不应到达
        ]
    )

    def _on_chunk(event: dict[str, Any]) -> Any:
        if event["type"] == "text" and event["content"] == "重复":
            return "stop"
        return None

    result = _run(
        _Adapter(stream_obj).completion(
            "m", [{"role": "user", "content": "q"}], stream=True, on_chunk=_on_chunk
        )
    )
    # 触发块自身文本已收（emit 先于 stop 上报，两栈原实现同此）；后续 chunk 截断
    assert result.text == "第一句重复"
    assert result.stream_repetition is True
    assert result.finish_reason == "length"  # 无上游收尾可循 → 收敛截断语义
    assert result.usage is None  # 收尾 usage 块未被消费


def test_stream_thinking_limit_truncates() -> None:
    """思考超限（max_thinking_chars）：thinking_truncated 置位，正文通道不再消费。"""
    stream_obj = _StubStream(
        [
            _chunk(reasoning="x" * 40),  # 首 chunk：预读面消费，截断在首 chunk 处不中断循环
            _chunk(reasoning="yy"),  # 再次超限 → 中断
            _chunk(content="永远不该到达"),
        ]
    )
    result = _run(
        _Adapter(stream_obj).completion(
            "m",
            [{"role": "user", "content": "q"}],
            stream=True,
            max_thinking_chars=10,
        )
    )
    assert result.thinking_text == "x" * 40 + "yy"
    assert result.thinking_truncated is True
    assert result.text is None  # 中断后残余载荷不再消费


def test_stream_release_buffers_clears_state_after_return() -> None:
    """输出完即清（§8 条款2）：请求边界后状态缓冲与回调引用不驻留。"""
    holder: dict[str, Any] = {}
    original_build = stream_mod.WireStreamAdapter._build_streaming_response

    def _spy_build(self: Any, state: Any) -> Any:
        holder["state"] = state
        return original_build(self, state)

    stream_mod.WireStreamAdapter._build_streaming_response = _spy_build  # type: ignore[method-assign]
    try:
        stream_obj = _StubStream([_chunk(content="a"), _chunk(finish="stop")])
        _run(
            _Adapter(stream_obj).completion(
                "m", [{"role": "user", "content": "q"}], stream=True, on_chunk=lambda _e: None
            )
        )
    finally:
        stream_mod.WireStreamAdapter._build_streaming_response = original_build  # type: ignore[method-assign]
    state = holder["state"]
    assert state.result_parts == []
    assert state.thinking_parts == []
    assert state.tool_calls_map == {}
    assert state.stream_usage is None
    assert state.on_chunk is None


# ─────────────────────────── 超时与取消 ───────────────────────────


def test_empty_stream_raises_wire_timeout_and_closes() -> None:
    """建连成功但零 chunk（过早 EOF）→ WireTimeoutError + 底层流已关。"""
    stream_obj = _StubStream([])
    with pytest.raises(wire_mod.WireTimeoutError, match="premature EOF"):
        _run(
            _Adapter(stream_obj).completion(
                "m", [{"role": "user", "content": "q"}], stream=True, first_chunk_timeout=2.0
            )
        )
    assert stream_obj.aclose_calls >= 1


def test_first_chunk_timeout_translates_to_wire_timeout() -> None:
    """首块超时（含建连窗）→ WireTimeoutError（分类面单点，供冷却机归类）。"""
    stream_obj = _StubStream([_chunk(content="late")], delays=[5.0])
    with pytest.raises(wire_mod.WireTimeoutError, match="first chunk timeout"):
        _run(
            _Adapter(stream_obj).completion(
                "m", [{"role": "user", "content": "q"}], stream=True, first_chunk_timeout=0.2
            )
        )


def test_cancel_event_interrupts_stream_with_stream_cancelled_error() -> None:
    """停止信号置位：等待与信号竞速 → StreamCancelledError（上游静默也即时中断）。"""
    cancel = asyncio.Event()
    stream_obj = _StubStream([_chunk(content="a"), _chunk(content="b")], delays=[0.05, 5.0])

    async def _scenario() -> Any:
        adapter = _Adapter(stream_obj)

        async def _cancel_soon() -> None:
            await asyncio.sleep(0.15)
            cancel.set()

        task = asyncio.ensure_future(_cancel_soon())
        try:
            return await adapter.completion(
                "m",
                [{"role": "user", "content": "q"}],
                stream=True,
                on_chunk=lambda _e: None,
                cancel_event=cancel,
                first_chunk_timeout=5.0,
                inter_chunk_timeout=5.0,
            )
        finally:
            task.cancel()

    with pytest.raises(stream_mod.StreamCancelledError):
        _run(_scenario())


# ─────────────────────────── 诊断面开关（单写者语义） ───────────────────────────


def _run_stream_capture_records() -> tuple[Any, list[str]]:
    """跑同一脚本流，返回 (result, _stream_logger 捕获记录)。"""
    handler = _ListHandler()
    target = stream_mod._stream_logger  # noqa: SLF001
    old_level = target.level
    target.addHandler(handler)
    target.setLevel(logging.DEBUG)
    try:
        stream_obj = _StubStream(
            [
                _chunk(reasoning="想", tool=("c1", "f", "{}")),
                _chunk(finish="stop", usage=_usage_ns()),
            ]
        )
        result = _run(
            _Adapter(stream_obj).completion(
                "m", [{"role": "user", "content": "q"}], stream=True, on_chunk=lambda _e: None
            )
        )
    finally:
        target.removeHandler(handler)
        target.setLevel(old_level)
    return result, handler.records


def test_diag_seam_off_produces_zero_diag_records() -> None:
    """开关关（缺省=适配面进程）：速度统计/接收明细/chunk 流动日志零产出。"""
    assert diag.enabled() is False
    chunk_flow_handler = _ListHandler()
    diag_target = stream_mod._diag_logger  # noqa: SLF001
    diag_target.addHandler(chunk_flow_handler)
    try:
        _result, records = _run_stream_capture_records()
    finally:
        diag_target.removeHandler(chunk_flow_handler)
    diag_records = [
        r
        for r in records + chunk_flow_handler.records
        if "[STREAM][DONE]" in r or "[STREAM][STATS]" in r or "[STREAM][RECV]" in r or "chunk #" in r
    ]
    assert diag_records == []


def test_diag_seam_on_restores_gateway_diag_records() -> None:
    """开关开（网关进程声明）：速度统计与接收明细在岗（与网关复制件现状一致）。"""
    diag.enable_gateway_diagnostics()
    _result, records = _run_stream_capture_records()
    assert any("[STREAM][DONE]" in r and "tok/s" in r for r in records)
    assert any("[STREAM][STATS]" in r for r in records)
    assert any("[STREAM][RECV]" in r for r in records)


# ─────────────────────────── 非流式解析 ───────────────────────────


def _nonstream_response(
    *,
    content: str | None,
    reasoning: str | None = None,
    tool_calls: list[Any] | None = None,
    finish: str = "stop",
) -> Any:
    message = SimpleNamespace(
        content=content, reasoning_content=reasoning, tool_calls=tool_calls or []
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason=finish)],
        usage=_usage_ns(prompt=1, completion=2, cached=0),
    )


def test_nonstream_plain_vs_think_tag_vs_tool_calls() -> None:
    """非流式三形态：纯文本 / ``<think/>`` 正文提取 / 结构化 tool_calls。"""
    plain = _run(
        _Adapter(_nonstream_response(content="答案")).completion("glm-5", [], stream=False)
    )
    assert plain.text == "答案"
    assert plain.thinking_text is None
    assert plain.finish_reason == "stop"

    tagged = _run(
        _Adapter(
            _nonstream_response(content="<think>内心</think>外在")
        ).completion("glm-5", [], stream=False)
    )
    assert tagged.thinking_text == "内心"
    assert tagged.text == "外在"

    tools = [SimpleNamespace(id="t9", function=SimpleNamespace(name="f", arguments='{"a":1}'))]
    with_tools = _run(
        _Adapter(_nonstream_response(content=None, tool_calls=tools, finish="tool_calls")).completion(
            "glm-5", [], stream=False
        )
    )
    assert with_tools.tool_calls == [{"id": "t9", "name": "f", "arguments": '{"a":1}'}]
    assert with_tools.finish_reason == "tool_calls"


def test_nonstream_reasoning_content_becomes_text_when_body_missing() -> None:
    """reasoning_content 在场且正文缺席 → rc 兜底为 result_text（历史契约）。"""
    result = _run(
        _Adapter(_nonstream_response(content=None, reasoning="只想不说")).completion(
            "deepseek-r", [], stream=False
        )
    )
    assert result.text == "只想不说"
    assert result.thinking_text == "只想不说"


def test_minimax_recover_text_tool_calls_two_forms() -> None:
    """minimax 正文工具调用兜底：invoke/parameter 标签形态与裸 JSON 形态。"""
    adapter = _Adapter(_nonstream_response(content="前言 <minimax:tool_call><invoke name=\"bash\">"
                                                     "<parameter name=\"cmd\">ls</parameter></invoke>"
                                                     "</minimax:tool_call>"))
    result = _run(adapter.completion("minimax/m2", [], stream=False))
    assert result.tool_calls[0]["name"] == "bash"
    assert json.loads(result.tool_calls[0]["arguments"]) == {"cmd": "ls"}
    assert "minimax:tool_call" not in (result.text or "")

    bare = _run(
        _Adapter(
            _nonstream_response(
                content='<minimax:tool_call>{"name": "fs", "arguments": {"p": "v"}}</minimax:tool_call>'
            )
        ).completion("minimax/m3", [], stream=False)
    )
    assert bare.tool_calls[0]["name"] == "fs"
    assert bare.tool_calls[0]["arguments"] == '{"p": "v"}'
    assert bare.text is None  # 正文剥离调用块后无残余


def test_minimax_parse_no_block_passthrough() -> None:
    """无可识别调用块 → ([], 原文)（不误吞无法解读的正文）。"""
    tool_calls, cleaned = minimax_mod.parse_minimax_native_tool_calls("普通正文，无标记")
    assert tool_calls == []
    assert cleaned == "普通正文，无标记"


# ─────────────────────────── provider 适配器 ───────────────────────────


def test_get_provider_adapter_selection() -> None:
    """前缀子串选择：deepseek/minimax 命中专属适配器，其余回落基类。"""
    assert isinstance(get_provider_adapter("deepseek-v4-pro"), DeepSeekAdapter)
    assert isinstance(get_provider_adapter("minimax/MiniMax-M2"), MiniMaxAdapter)
    assert type(get_provider_adapter("glm-5")).__name__ == "ProviderAdapter"
    assert type(get_provider_adapter("")).__name__ == "ProviderAdapter"


def test_resolve_replay_reasoning_precedence() -> None:
    """档位解析：条目显式声明 > provider 名单 > 默认折叠。"""
    assert resolve_replay_reasoning({"replay_reasoning": False}) is False
    assert resolve_replay_reasoning({"replay_reasoning": True}) is True
    assert resolve_replay_reasoning({"replay_reasoning": "fold"}) == "fold"
    assert resolve_replay_reasoning({"provider": "zhipu_coding"}) is True
    assert resolve_replay_reasoning({"provider": "cpa_gateway"}) == "fold"
    assert resolve_replay_reasoning(None) == "fold"


def test_deepseek_sampling_preserves_first_of_window() -> None:
    """DeepSeek 采样保留（interval=3）：窗口首条全量保留，其余清空但保键。"""
    msgs: list[dict[str, Any]] = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "tool_calls": [{"id": "1"}], "reasoning_content": "r1"},
        {"role": "assistant", "tool_calls": [{"id": "2"}], "reasoning_content": "r2"},
        {"role": "assistant", "tool_calls": [{"id": "3"}], "reasoning_content": "r3"},
        {"role": "assistant", "tool_calls": [{"id": "4"}], "reasoning_content": "r4"},
    ]
    out = DeepSeekAdapter().adapt_messages_before_send(
        msgs, replay_reasoning=True, reasoning_retention={"sample_interval": 3}
    )
    assert out[1]["reasoning_content"] == "r1"  # 窗口首条保留
    assert out[2]["reasoning_content"] == ""
    assert out[3]["reasoning_content"] == ""
    assert out[4]["reasoning_content"] == "r4"  # 第 4 条 = 下一窗口首条
    # 原数据不被改写（新列表新 dict）
    assert msgs[1]["reasoning_content"] == "r1"
    assert len(msgs) == 5


def test_deepseek_strip_mode_keeps_rc_key() -> None:
    """DeepSeek 剥离档：rc 内容清空但键保留（thinking 模式缺键 400 防线）。"""
    msgs = [{"role": "assistant", "tool_calls": [{"id": "1"}], "reasoning_content": "secret"}]
    out = DeepSeekAdapter().adapt_messages_before_send(msgs, replay_reasoning=False)
    assert out[0]["reasoning_content"] == ""
    assert "reasoning_content" in out[0]


# ───────────── DeepSeek 采样分档矩阵（批 4 自 llm 复制件测试并档） ─────────────


def _tc_assistant(rc: str | None = None) -> dict[str, Any]:
    """assistant(tool_calls) 消息；reasoning_content 缺省缺失（历史重建形态）。"""
    msg: dict[str, Any] = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "call_1", "function": {"name": "f", "arguments": "{}"}}],
    }
    if rc is not None:
        msg["reasoning_content"] = rc
    return msg


def _plain_assistant() -> dict[str, Any]:
    return {"role": "assistant", "content": "done"}


def _user() -> dict[str, Any]:
    return {"role": "user", "content": "hi"}


@pytest.mark.parametrize(
    ("interval_cfg", "expected_rcs"),
    [
        # interval=3：第 1/4/7…个 tool_calls 轮保留，其余清空
        ({"sample_interval": 3}, ["r1", "", "", "r4", ""]),
        # interval=1：全量保留
        ({"sample_interval": 1}, ["r1", "r2", "r3", "r4", "r5"]),
        # interval=0：全部清空
        ({"sample_interval": 0}, ["", "", "", "", ""]),
        # interval=2：第 1/3/5…个保留（区分度：偶数间隔的保留相位不同）
        ({"sample_interval": 2}, ["r1", "", "r3", "", "r5"]),
    ],
)
def test_sample_interval_tiers_control_retention(
    interval_cfg: dict[str, Any], expected_rcs: list[str]
) -> None:
    """sample_interval 三档语义：0 清空 / 1 保留 / N 采样，保留相位恒为首轮。"""
    messages = [_user(), _tc_assistant("r1"), _tc_assistant("r2"), _tc_assistant("r3"),
                _tc_assistant("r4"), _tc_assistant("r5")]
    out = DeepSeekAdapter().adapt_messages_before_send(
        messages, replay_reasoning=True, reasoning_retention=interval_cfg
    )

    rcs = [m.get("reasoning_content") for m in out if m.get("tool_calls")]
    assert rcs == expected_rcs


def test_default_interval_is_three_when_retention_absent() -> None:
    """未传 reasoning_retention → 默认 3 轮采样（与显式 3 等效）。"""
    messages = [_tc_assistant("r1"), _tc_assistant("r2"), _tc_assistant("r3"), _tc_assistant("r4")]

    default_out = DeepSeekAdapter().adapt_messages_before_send(messages, replay_reasoning=True)
    explicit_out = DeepSeekAdapter().adapt_messages_before_send(
        messages, replay_reasoning=True, reasoning_retention={"sample_interval": 3}
    )

    assert [m["reasoning_content"] for m in default_out] == ["r1", "", "", "r4"]
    assert [m["reasoning_content"] for m in explicit_out] == [m["reasoning_content"] for m in default_out]


@pytest.mark.parametrize("non_dict", [None, "full", 7, ["1"]])
def test_non_dict_retention_falls_back_to_default(non_dict: Any) -> None:
    """retention 非 dict（坏配置形态）→ 不炸，回落默认 3 轮采样。"""
    messages = [_tc_assistant("r1"), _tc_assistant("r2"), _tc_assistant("r3"), _tc_assistant("r4")]

    out = DeepSeekAdapter().adapt_messages_before_send(
        messages, replay_reasoning=True, reasoning_retention=non_dict
    )

    assert [m["reasoning_content"] for m in out] == ["r1", "", "", "r4"]


@pytest.mark.parametrize("interval_cfg", [{"sample_interval": 0}, {"sample_interval": 1}, {"sample_interval": 3}])
def test_tool_call_assistant_always_carries_rc_key(interval_cfg: dict[str, Any]) -> None:
    """性质：任何分档下 assistant(tool_calls) 必带 reasoning_content 键——
    缺失补空串（历史恢复/压缩重建的消息直接透传会 400）。"""
    messages = [_tc_assistant(), _user(), _tc_assistant("kept")]

    out = DeepSeekAdapter().adapt_messages_before_send(
        messages, replay_reasoning=True, reasoning_retention=interval_cfg
    )

    for m in out:
        if m.get("tool_calls"):
            assert "reasoning_content" in m
            assert isinstance(m["reasoning_content"], str)


def test_plain_assistant_gets_empty_rc_without_rc_loss() -> None:
    """普通 assistant（无 tool_calls）：interval<=0/1 分档补 rc 空串；已有 rc 不丢。"""
    messages = [_plain_assistant(), {"role": "assistant", "content": "x", "reasoning_content": "th"}]

    out = DeepSeekAdapter().adapt_messages_before_send(
        messages, replay_reasoning=True, reasoning_retention={"sample_interval": 1}
    )

    assert out[0]["reasoning_content"] == ""
    assert out[1]["reasoning_content"] == "th"


def test_user_message_left_untouched() -> None:
    """user 消息不注入 rc 键（DeepSeek 仅强制 assistant 面）。"""
    messages = [_user()]

    out = DeepSeekAdapter().adapt_messages_before_send(
        messages, replay_reasoning=True, reasoning_retention={"sample_interval": 0}
    )

    assert "reasoning_content" not in out[0]


def test_deepseek_input_messages_not_mutated() -> None:
    """清空/补键都落在副本上：原 messages 逐字保留（保护 state["messages"]）。"""
    messages = [_tc_assistant("r1"), _tc_assistant(), _user()]
    snapshot = [
        {k: (list(v) if isinstance(v, list) else v) for k, v in m.items()} for m in messages
    ]

    out = DeepSeekAdapter().adapt_messages_before_send(
        messages, replay_reasoning=True, reasoning_retention={"sample_interval": 0}
    )

    assert out is not messages
    assert messages == snapshot  # 原 rc 值与键位不被改写
    assert out[0]["reasoning_content"] == ""  # 副本上已清空


def test_deepseek_other_kwargs_accepted_without_effect() -> None:
    """default_params 的其余键（temperature 等）透传不炸、不影响 rc 语义。"""
    messages = [_tc_assistant("r1"), _tc_assistant("r2")]

    out = DeepSeekAdapter().adapt_messages_before_send(
        messages,
        replay_reasoning=True,
        reasoning_retention={"sample_interval": 1},
        temperature=0.5,
    )

    assert [m["reasoning_content"] for m in out] == ["r1", "r2"]


def test_minimax_adapter_system_role_fix_and_strip() -> None:
    """MiniMax 适配：非首位 system→user；剥离档去掉 rc 键。"""
    msgs = [
        {"role": "system", "content": "s"},
        {"role": "system", "content": "s2", "name": "n", "reasoning_content": "rc"},
        {"role": "user", "content": "u"},
    ]
    out = MiniMaxAdapter().adapt_messages_before_send(msgs, replay_reasoning=False)
    assert out[1]["role"] == "user"
    assert "name" not in out[1]
    assert "reasoning_content" not in out[1]
    assert out[0]["role"] == "system"  # 首位 system 保留


def test_base_adapter_fold_merges_rc_into_content() -> None:
    """基类折叠档：rc 以 <think> 块并入正文并去掉 rc 字段（未实测 provider 通道）。"""
    from _llm_wire_stack.provider_adapters import ProviderAdapter

    msgs = [
        {"role": "assistant", "content": "答", "reasoning_content": "想"},
        {"role": "assistant", "content": "", "reasoning_content": "只"},
    ]
    out = ProviderAdapter().adapt_messages_before_send(msgs, replay_reasoning="fold")
    assert out[0]["content"] == "<think>\n想\n</think>\n答"
    assert "reasoning_content" not in out[0]
    assert out[1]["content"] == "<think>\n只\n</think>"


# ─────────────────────────── 时序工具常量 ─────────────────────────--


def test_normalize_timeout_keys_precedence_two_groups() -> None:
    """配置键归一：内部键优先、配置键补位、双缺不动。"""
    kwargs = {"first_chunk_timeout": 5, "stream_idle_timeout": 9}
    stream_mod._normalize_timeout_keys(kwargs)  # noqa: SLF001
    assert kwargs == {"first_chunk_timeout": 5, "inter_chunk_timeout": 9}

    kwargs2 = {"first_token_timeout": 3}
    stream_mod._normalize_timeout_keys(kwargs2)  # noqa: SLF001
    assert kwargs2 == {"first_chunk_timeout": 3}

    kwargs3 = {"model": "m"}
    stream_mod._normalize_timeout_keys(kwargs3)  # noqa: SLF001
    assert kwargs3 == {"model": "m"}


def test_health_check_reflects_choices_and_failure() -> None:
    """health_check：choices 在场 = 健康；异常 = 不健康且不外抛。"""
    ok = _run(_Adapter(_nonstream_response(content="x")).health_check("m"))
    assert ok is True
    assert _run(_Adapter(exc=RuntimeError("boom")).health_check("m")) is False


def test_prefetch_first_chunk_timeout_translation_two_paths() -> None:
    """首块预读归类律：TimeoutError → WireTimeoutError（预读面单点，限时到点）。"""
    import time as _time

    class _LateStream:
        def __aiter__(self) -> Any:
            return self

        async def __anext__(self) -> Any:
            await asyncio.sleep(5.0)
            return "x"

    started = _time.monotonic()
    with pytest.raises(wire_mod.WireTimeoutError, match="first chunk timeout"):
        _run(stream_mod._prefetch_first_chunk(_LateStream(), 0.2, "m"))  # noqa: SLF001
    assert _time.monotonic() - started < 2.0  # 限时到点，不干等 5s


# ─────────────────── 消费机行为补全（llm_core 复制件测试收编，批 3） ───────────────────
# 来源 = plugins/shared/llm_core/test_llm_stream_copy.py 等复制基线测试中共享件
# 未覆盖的用例，随复制件退役收编入共享件自带单测（行为断言不变，路径切共享件）。


def test_stream_first_chunk_finish_reason_observed() -> None:
    """首 chunk 的 finish_reason 被观察并透出（length=截断语义）。"""
    stream_obj = _StubStream([_chunk(content="截断", finish="length")])
    response = _run(_Adapter(stream_obj).completion(model="m", messages=[], stream=True))
    assert response.finish_reason == "length"
    assert response.stream_repetition is False


def test_stream_without_on_chunk_still_builds_response() -> None:
    """on_chunk 缺席：不产出事件但聚合结果不变（无回调分支）。"""
    stream_obj = _StubStream([_chunk(content="a"), _chunk(content="b")])
    response = _run(_Adapter(stream_obj).completion(model="m", messages=[], stream=True))
    assert response.text == "ab"


def test_stream_stop_signal_on_first_text_chunk_not_judged() -> None:
    """首块 on_chunk 返回 stop 不参与中断判定（源契约：首块在进入循环前处理），
    后续块触发才截断 + stream_repetition 置位。"""
    chunks: list[dict[str, Any]] = []

    def _hook(chunk: dict[str, Any]) -> str | None:
        chunks.append(chunk)
        return "stop" if chunk.get("type") == "text" else None

    stream_obj = _StubStream([_chunk(content="重复"), _chunk(content="重复")])
    response = _run(_Adapter(stream_obj).completion(model="m", messages=[], stream=True, on_chunk=_hook))
    assert response.stream_repetition is True
    assert response.finish_reason == "length"
    assert response.text == "重复重复"


def test_stream_usage_only_chunk_collects_usage_without_text() -> None:
    """usage-only / 空 choices chunk 不计正文（只收 usage；details 缺席 cached=0）。"""
    adapter = _Adapter(_StubStream([]))
    state = stream_mod._StreamState()  # noqa: SLF001
    usage_only = SimpleNamespace(
        choices=[],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2, total_tokens=3, prompt_tokens_details=None),
    )
    assert _run(adapter._process_chunk(usage_only, state)) is False  # noqa: SLF001
    assert state.stream_usage == {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3, "cached_tokens": 0}


@pytest.mark.parametrize(
    "prefix",
    [
        pytest.param([], id="empty-reply"),
        pytest.param([_chunk(tool=(None, "get_time", "{}"), finish="tool_calls")], id="tool-call-only"),
    ],
)
def test_diag_on_usage_only_tail_chunk_keeps_stream_alive(prefix: list[Any]) -> None:
    """诊断开（网关进程）遇到 usage-only 尾帧（choices 为空）：流照常收尾。

    零正文零思考的回复（空回复 / 纯工具调用）到达尾帧时片段计数为 0，正落在
    「前 2 个 chunk 记摘要」窗口内；摘要不得因 choices 为空而取下标炸流，
    usage 照常收集、摘要照常产出。
    """
    tail = SimpleNamespace(
        choices=[],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2, total_tokens=3, prompt_tokens_details=None),
    )
    diag.enable_gateway_diagnostics()
    handler = _ListHandler()
    diag_target = stream_mod._diag_logger  # noqa: SLF001
    old_level = diag_target.level
    diag_target.addHandler(handler)
    diag_target.setLevel(logging.DEBUG)
    try:
        response = _run(_Adapter(_StubStream([*prefix, tail])).completion(model="m", messages=[], stream=True))
        tail_summary = [r for r in handler.records if "chunk #" in r and "usage=Y" in r]
    finally:
        diag_target.removeHandler(handler)
        diag_target.setLevel(old_level)
    assert response.usage == {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3, "cached_tokens": 0}
    assert tail_summary


def test_think_tag_without_closing_gt_keeps_thinking() -> None:
    """闭标签缺 '>'（截断形态）：思考片段不泄漏为正文，流正常收尾。"""
    stream_obj = _StubStream([_chunk(content="<think>想</think")])
    response = _run(_Adapter(stream_obj).completion(model="m", messages=[], stream=True))
    assert response.thinking_text == "想"
    assert response.text is None


def test_inter_chunk_silence_timeout_maps_to_wire_timeout() -> None:
    """块间静默超时 → WireTimeoutError（上游冻结不干等）。"""
    stream_obj = _StubStream([_chunk(content="a"), _chunk(content="b")], delays=[0.0, 0.3])
    with pytest.raises(wire_mod.WireTimeoutError, match="inter-chunk timeout"):
        _run(_Adapter(stream_obj).completion(model="m", messages=[], stream=True, inter_chunk_timeout=0.02))


def test_await_with_escape_timeout_and_abort() -> None:
    """通用等待器：超时抛 TimeoutError；停止信号胜出抛 StreamCancelledError。"""

    async def _slow() -> None:
        await asyncio.sleep(0.3)

    async def _run_async() -> None:
        with pytest.raises(TimeoutError, match="probe"):
            await stream_mod._await_with_escape(_slow(), 0.02, what="probe")  # noqa: SLF001

        # 超时 + 未触发的停止信号：两条后台等待都取消（含 abort_task 分支）
        idle_abort = asyncio.Event()
        with pytest.raises(TimeoutError, match="probe-idle"):
            await stream_mod._await_with_escape(  # noqa: SLF001
                _slow(), 0.02, what="probe-idle", abort_event=idle_abort
            )

        abort = asyncio.Event()
        abort.set()
        with pytest.raises(stream_mod.StreamCancelledError):
            await stream_mod._await_with_escape(_slow(), 5.0, what="probe2", abort_event=abort)  # noqa: SLF001

    asyncio.run(_run_async())


def test_await_with_escape_diag_timer_logs_when_loop_frozen(caplog: pytest.LogCaptureFixture) -> None:
    """事件循环被同步阻塞冻住时，独立线程诊断到点打日志（不依赖循环调度）。"""

    import time as _time

    async def _freeze() -> str:
        _time.sleep(0.3)  # 同步阻塞冻住事件循环，asyncio 超时回调无法执行
        return "ok"

    async def _run_async() -> str:
        return await stream_mod._await_with_escape(_freeze(), 0.02, what="frozen")  # noqa: SLF001

    with caplog.at_level(logging.ERROR, logger=stream_mod.logger.name):
        assert asyncio.run(_run_async()) == "ok"
    # 诊断线程 0.02s 到点打日志，事件循环 0.3s 才解冻——返回时日志必然已落
    assert "独立线程诊断" in caplog.text
    assert "what=frozen" in caplog.text


def test_reraise_if_outer_cancel_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    """外层任务级取消在飞 → 重抛 CancelledError；无取消/无任务时静默。"""

    class _CancelledTask:
        def cancelling(self) -> int:
            return 1

    def _cancelled_task() -> Any:
        return _CancelledTask()

    monkeypatch.setattr(stream_mod.asyncio, "current_task", lambda: None)
    stream_mod._reraise_if_outer_cancel_pending()  # noqa: SLF001

    monkeypatch.setattr(stream_mod.asyncio, "current_task", _cancelled_task)
    with pytest.raises(asyncio.CancelledError):
        stream_mod._reraise_if_outer_cancel_pending()  # noqa: SLF001


def test_aclose_timeout_in_finally_is_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """finally aclose 超时（半死 socket）→ 放弃关闭、不掩盖主路径。"""
    monkeypatch.setattr(stream_mod, "_ACLOSE_TIMEOUT_SECONDS", 0.02)
    stream_obj = _StubStream([_chunk(content="ok")], aclose_delay=0.3)
    response = _run(_Adapter(stream_obj).completion(model="m", messages=[], stream=True))
    assert response.text == "ok"
    assert stream_obj.closed is False


def test_aclose_generic_error_in_finally_is_swallowed() -> None:
    """finally aclose 非超时异常 → 忽略并保留聚合结果。"""
    stream_obj = _StubStream([_chunk(content="ok")], aclose_error=RuntimeError("close boom"))
    response = _run(_Adapter(stream_obj).completion(model="m", messages=[], stream=True))
    assert response.text == "ok"


def test_close_stream_quietly_variants() -> None:
    """限时关闭：无 aclose 直接返回；异常吞掉；取消语义穿透。"""

    class _NoAclose:
        pass

    class _Boom:
        async def aclose(self) -> None:
            raise RuntimeError("boom")

    class _Cancelled:
        async def aclose(self) -> None:
            raise asyncio.CancelledError

    async def _run_async() -> None:
        await stream_mod._close_stream_quietly(_NoAclose())  # noqa: SLF001
        await stream_mod._close_stream_quietly(_Boom())  # noqa: SLF001
        with pytest.raises(asyncio.CancelledError):
            await stream_mod._close_stream_quietly(_Cancelled())  # noqa: SLF001

    asyncio.run(_run_async())


def test_prefetch_first_chunk_error_closes_stream_and_reraises() -> None:
    """首块预读非超时异常：关闭底层流后原异常上抛（连接回收）。"""

    async def _run_async() -> None:
        broken = _StubStream([_chunk(content="x")], error=RuntimeError("bad"), error_after=0)
        with pytest.raises(RuntimeError, match="bad"):
            await stream_mod._prefetch_first_chunk(broken, 1.0, "m")  # noqa: SLF001
        assert broken.closed is True

    asyncio.run(_run_async())


def test_track_background_task_cleans_up_and_consumes_exception() -> None:
    """后台任务登记：完成即移除并消费异常（无 never-retrieved 告警）。"""

    async def _run_async() -> None:
        async def _boom() -> None:
            raise RuntimeError("boom")

        before = len(stream_mod._background_tasks)  # noqa: SLF001
        task = asyncio.ensure_future(_boom())
        stream_mod._track_background_task(task)  # noqa: SLF001
        assert len(stream_mod._background_tasks) == before + 1  # noqa: SLF001
        await asyncio.sleep(0.01)
        assert len(stream_mod._background_tasks) == before  # noqa: SLF001

    asyncio.run(_run_async())


def test_stream_heartbeat_exits_on_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    """心跳探针：周期日志（首轮执行）→ CancelledError 退出（不泄漏任务）。"""
    sleeps: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        if sleeps:
            raise asyncio.CancelledError
        sleeps.append(seconds)

    monkeypatch.setattr(stream_mod.asyncio, "sleep", _fake_sleep)
    adapter = _Adapter(_StubStream([]))
    _run(adapter._stream_heartbeat("m", 90.0, lambda: 1.0, lambda: 2, SimpleNamespace(is_closed=False)))  # noqa: SLF001
    assert sleeps == [30.0]


def test_hard_timeout_armed_reset_and_disarmed(monkeypatch: pytest.MonkeyPatch) -> None:
    """独立线程硬超时：每个 chunk 重置、收尾必 disarm（chunk 间隔语义）。"""
    created: list[Any] = []

    class _FakeHardTimeout:
        def __init__(self, response: Any, loop: Any, timeout: float) -> None:
            self.armed = False
            self.disarmed = False
            self.resets = 0
            created.append(self)

        def arm(self) -> None:
            self.armed = True

        def reset(self) -> None:
            self.resets += 1

        def disarm(self) -> None:
            self.disarmed = True

    monkeypatch.setattr(stream_mod, "StreamHardTimeout", _FakeHardTimeout)
    stream_obj = _StubStream([_chunk(content="a"), _chunk(content="b"), _chunk(content="c")])
    response = _run(_Adapter(stream_obj).completion(model="m", messages=[], stream=True))
    assert response.text == "abc"
    assert len(created) == 1
    assert created[0].armed is True
    assert created[0].resets == 2
    assert created[0].disarmed is True


def test_prefetched_first_chunk_skips_extra_read() -> None:
    """首块预读面：已预读的流不再从迭代器取首块（KeyPool 契约兼容）。

    迭代器只服务第二块 + EOF 两次取值（未预读时为三次：首块/第二块/EOF）。
    """
    first = _chunk(content="first")
    stream_obj = _StubStream([_chunk(content="second")], prefetched=first)
    response = _run(_Adapter(stream_obj).completion(model="m", messages=[], stream=True))
    assert response.text == "firstsecond"
    assert stream_obj.iter_calls == 2


def test_non_stream_minimax_recovery_early_returns() -> None:
    """恢复兜底不越权：已有结构化调用/非 minimax 模型均不改写。"""
    tool_calls = [SimpleNamespace(id="c1", function=SimpleNamespace(name="f", arguments="{}"))]
    with_tools = _run(
        _Adapter(_nonstream_response(content="正文", tool_calls=tool_calls)).completion(
            "minimax", [], stream=False
        )
    )
    assert with_tools.text == "正文"
    assert len(with_tools.tool_calls) == 1

    non_minimax = _run(
        _Adapter(_nonstream_response(content='<tool_call><invoke name="x"></invoke></tool_call>')).completion(
            "glm", [], stream=False
        )
    )
    assert non_minimax.tool_calls == []


def test_do_completion_abstract_raises() -> None:
    with pytest.raises(NotImplementedError):
        _run(stream_mod.WireStreamAdapter()._do_completion())  # noqa: SLF001


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"first_chunk_timeout": 3, "first_token_timeout": 7}, {"first_chunk_timeout": 3}),
        ({"inter_chunk_timeout": 4, "stream_idle_timeout": 9}, {"inter_chunk_timeout": 4}),
    ],
)
def test_normalize_timeout_keys_internal_key_wins(kwargs: dict[str, Any], expected: dict[str, Any]) -> None:
    """内部键与配置键同传时内部键优先，配置键弹出（不外发上游）。"""
    stream_mod._normalize_timeout_keys(kwargs)  # noqa: SLF001
    assert kwargs == expected


def test_ensure_minimax_role_safety_fixes_non_first_system() -> None:
    """minimax 最后防线：非首位 system → user（name 移除）；非 minimax 不动。"""
    messages = [
        {"role": "system", "content": "s1"},
        {"role": "user", "content": "u"},
        {"role": "system", "content": "s2", "name": "n"},
    ]
    out = stream_mod.WireStreamAdapter._ensure_minimax_role_safety("MiniMax-M3", messages)  # noqa: SLF001
    assert out[2]["role"] == "user"
    assert "name" not in out[2]
    other = [{"role": "user", "content": "u"}, {"role": "system", "content": "s2"}]
    assert stream_mod.WireStreamAdapter._ensure_minimax_role_safety("glm", other) is other  # noqa: SLF001


# ─────────────────── <think/> 状态机定向补测（区分度分支） ───────────────────


def _state(hook: Any = None) -> Any:
    return stream_mod._StreamState(on_chunk=hook)  # noqa: SLF001


def test_handle_delta_in_think_thinking_stop_interrupts() -> None:
    """标签内 + 闭标签：思考段触发 stop → 中断且不再发正文（None 语义）。"""
    disabled = _state(lambda chunk: "stop" if chunk["type"] == "thinking" else None)
    disabled.in_think_tag = True
    assert _Adapter(_StubStream([]))._handle_delta_content("前</think>后", disabled) is True  # noqa: SLF001
    assert disabled.in_think_tag is False
    assert disabled.result_parts == []


def test_handle_delta_in_think_text_stop_interrupts() -> None:
    """标签内 + 闭标签：残余正文触发 stop → 中断并置退化标记。"""
    stop_text = _state(lambda chunk: "stop" if chunk["type"] == "text" else None)
    stop_text.in_think_tag = True
    assert _Adapter(_StubStream([]))._handle_delta_content("前</think>后", stop_text) is True  # noqa: SLF001
    assert stop_text.result_parts == ["后"]
    assert stop_text.stream_repetition is True


def test_handle_delta_in_think_keeps_appending_without_close() -> None:
    """标签内无闭标签：继续累积思考（enforce_limit 档位）。"""
    state = _state()
    state.in_think_tag = True
    assert _Adapter(_StubStream([]))._handle_delta_content("继续想", state) is False  # noqa: SLF001
    assert state.thinking_parts == ["继续想"]


def test_handle_delta_open_tag_with_prefix_text() -> None:
    """标签外开标签：前缀发正文事件、标签内文本入思考通道。"""
    state = _state()
    assert _Adapter(_StubStream([]))._handle_delta_content("前缀<think>想", state) is False  # noqa: SLF001
    assert state.result_parts == ["前缀"]
    assert state.thinking_parts == ["想"]
    assert state.in_think_tag is True


def test_handle_delta_open_and_close_same_chunk_thinking_stop() -> None:
    """开/闭标签同 chunk：思考段 stop → 中断（残留正文不发）。"""
    state = _state(lambda chunk: "stop" if chunk["type"] == "thinking" else None)
    assert _Adapter(_StubStream([]))._handle_delta_content("<think>前</think>后", state) is True  # noqa: SLF001
    assert state.result_parts == []


def test_handle_delta_open_and_close_same_chunk_text_stop() -> None:
    """开/闭标签同 chunk：残余正文 stop → 中断并置退化标记。"""
    state = _state(lambda chunk: "stop" if chunk["type"] == "text" else None)
    assert _Adapter(_StubStream([]))._handle_delta_content("<think>前</think>后", state) is True  # noqa: SLF001
    assert state.result_parts == ["后"]
    assert state.stream_repetition is True


def test_handle_delta_think_tags_without_on_chunk_stays_quiet() -> None:
    """无 on_chunk：<think/> 文本分通道且不发事件（无回调分支）。"""
    stream_obj = _StubStream([_chunk(content="<think>想</think>正文")])
    response = _run(_Adapter(stream_obj).completion(model="m", messages=[], stream=True))
    assert response.thinking_text == "想"
    assert response.text == "正文"


def test_thinking_stop_signal_sets_repetition_flag() -> None:
    """思考通道 on_chunk 返回 stop → stream_repetition（与正文通同等对待）。"""
    stream_obj = _StubStream([_chunk(reasoning="一"), _chunk(reasoning="二")])
    response = _run(
        _Adapter(stream_obj).completion(
            model="m",
            messages=[],
            stream=True,
            on_chunk=lambda chunk: "stop" if chunk["type"] == "thinking" else None,
        )
    )
    assert response.stream_repetition is True
    assert response.thinking_text == "一二"


def test_non_stream_forwards_tools_schema() -> None:
    """非流式同样透传 tools（wire body 携带工具面）。"""
    adapter = _Adapter(_nonstream_response(content="ok"))
    tools = [{"type": "function", "function": {"name": "bash"}}]
    _run(adapter.completion(model="m", messages=[], stream=False, tools=tools))
    assert adapter.calls[0]["tools"] is tools


def test_fallback_notice_precedes_content_chunk() -> None:
    """降级通知先于内容 chunk 投递（fallback_notice 通道）。"""
    stream_obj = _StubStream([_chunk(content="x")])
    stream_obj.keypool_fallback_notice = {"provider": "p", "model": "m", "message": "fallback"}
    chunks: list[dict[str, Any]] = []
    _run(_Adapter(stream_obj).completion(model="m", messages=[], stream=True, on_chunk=chunks.append))
    assert chunks[0]["type"] == "fallback_notice"
    assert chunks[0]["message"] == "fallback"


def test_first_chunk_error_with_failing_aclose_preserves_error() -> None:
    """首块异常 + aclose 也异常：原异常优先传播（关闭失败被抑制）。"""
    stream_obj = _StubStream(
        [_chunk(content="x")],
        error=RuntimeError("bad first"),
        error_after=0,
        aclose_error=RuntimeError("close boom"),
    )
    with pytest.raises(RuntimeError, match="bad first"):
        _run(_Adapter(stream_obj).completion(model="m", messages=[], stream=True))
    assert stream_obj.closed is True


def test_diag_recv_chunk_swallows_structural_errors() -> None:
    """接收端点观察：结构异常吞掉但计数保留（不影响流处理的尽力而为面）。"""

    class _BadChunk:
        @property
        def choices(self) -> Any:
            raise RuntimeError("bad shape")

    state = _state()
    stream_mod.WireStreamAdapter()._diag_recv_chunk(_BadChunk(), state, first=True)  # noqa: SLF001
    assert state.recv_seq == 1


# ─────────────────── provider 适配器补全（llm_core 复制件测试收编） ───────────────────


def _pa_msgs() -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": "sys"},
        {"role": "assistant", "content": "答", "reasoning_content": "想", "tool_calls": [{"id": "c1"}]},
        {"role": "user", "content": "继续"},
    ]


def test_base_true_mode_copies_without_mutating_input() -> None:
    """True=字段回放：返回等值新列表新 dict，原 messages 不被改写。"""
    from _llm_wire_stack.provider_adapters import ProviderAdapter

    original = _pa_msgs()
    out = ProviderAdapter().adapt_messages_before_send(original, replay_reasoning=True)
    assert out == original
    assert out is not original
    assert out[0] is not original[0]
    assert original[1]["reasoning_content"] == "想"


def test_base_fold_mode_without_rc_or_with_list_content() -> None:
    """折叠档边界：无 rc 原样保留内容；content 为空/list 时只写 think 块。"""
    from _llm_wire_stack.provider_adapters import ProviderAdapter

    out = ProviderAdapter().adapt_messages_before_send(
        [
            {"role": "assistant", "content": "无思考"},
            {"role": "assistant", "content": "", "reasoning_content": "想"},
            {"role": "tool", "content": [{"type": "text", "text": "x"}], "reasoning_content": "想"},
        ],
        replay_reasoning="fold",
    )
    assert out[0]["content"] == "无思考"
    assert out[1]["content"] == "<think>\n想\n</think>"
    assert out[2]["content"] == "<think>\n想\n</think>"
    assert "reasoning_content" not in out[2]


def test_base_false_mode_strips_reasoning_content() -> None:
    """False=剥离：rc 字段移除，其余字段保留。"""
    from _llm_wire_stack.provider_adapters import ProviderAdapter

    out = ProviderAdapter().adapt_messages_before_send(_pa_msgs(), replay_reasoning=False)
    assert all("reasoning_content" not in m for m in out)
    assert out[1]["tool_calls"] == [{"id": "c1"}]


def test_adapter_default_replay_uses_class_default() -> None:
    """未显式传档位 → 沿用类属性默认档（True=字段回放）。"""
    from _llm_wire_stack.provider_adapters import ProviderAdapter

    msgs = [{"role": "assistant", "content": "答", "reasoning_content": "想"}]
    out = ProviderAdapter().adapt_messages_before_send(msgs)
    assert out[0]["reasoning_content"] == "想"
    assert out[0]["content"] == "答"


def test_deepseek_interval_one_keeps_and_backfills_rc_key() -> None:
    """interval=1（全量保留）：assistant 缺 rc 键补空串，已有内容原样。"""
    out = DeepSeekAdapter().adapt_messages_before_send(
        [
            {"role": "assistant", "content": "a"},
            {"role": "assistant", "content": "b", "reasoning_content": "想"},
            {"role": "user", "content": "u"},
        ],
        replay_reasoning=True,
        reasoning_retention={"sample_interval": 1},
    )
    assert out[0]["reasoning_content"] == ""
    assert out[1]["reasoning_content"] == "想"
    assert "reasoning_content" not in out[2]


def test_deepseek_interval_zero_clears_tool_call_turns_only() -> None:
    """interval=0：带 tool_calls 的 assistant 清空 rc 内容但键保留。"""
    out = DeepSeekAdapter().adapt_messages_before_send(
        [
            {"role": "assistant", "content": "a", "tool_calls": [{"id": "c"}], "reasoning_content": "想"},
            {"role": "assistant", "content": "b", "reasoning_content": "想"},
        ],
        replay_reasoning=True,
        reasoning_retention={"sample_interval": 0},
    )
    assert out[0]["reasoning_content"] == ""
    assert out[1]["reasoning_content"] == "想"


def test_deepseek_retention_default_interval_used_when_absent() -> None:
    """未配置 retention → 默认间隔 3（前两个 tool 轮只保留第 1 个）。"""
    out = DeepSeekAdapter().adapt_messages_before_send(
        [
            {"role": "assistant", "content": "1", "tool_calls": [{"id": "c1"}], "reasoning_content": "r1"},
            {"role": "assistant", "content": "2", "tool_calls": [{"id": "c2"}], "reasoning_content": "r2"},
        ],
        replay_reasoning=True,
    )
    assert out[0]["reasoning_content"] == "r1"
    assert out[1]["reasoning_content"] == ""


# ─────────────────── minimax 正文解析直测补全（复制件测试收编） ───────────────────


def test_extract_thinking_no_gt_open_tag_form() -> None:
    """MiniMax 形态：开标签无 '>'（``<think\\n...``）。"""
    thinking, cleaned = minimax_mod._extract_thinking_from_content("<think\n推理中\n</think/>正文")  # noqa: SLF001
    assert thinking == "推理中"
    assert cleaned == "正文"


def test_minimax_bare_json_plain_container_form() -> None:
    """裸 JSON 形态（无 minimax: 前缀容器）：{"name": ..., "arguments": {…}}。"""
    body = json.dumps({"name": "file_read", "arguments": {"path": "a.txt"}})
    calls, cleaned = minimax_mod.parse_minimax_native_tool_calls(f"<tool_call>{body}</tool_call>")
    assert calls[0]["name"] == "file_read"
    assert json.loads(calls[0]["arguments"]) == {"path": "a.txt"}
    assert cleaned == ""


def test_parse_native_tool_calls_escaped_dump_form_and_truncated_close() -> None:
    """转义倾倒形态 + 缺闭合（截断流）：调用意图仍被解析、不丢参数。"""
    text = (
        ']<]minimax[>[<tool_call>]<]minimax[>[<invoke name="bash">'
        ']<]minimax[>[<parameter name="command">pwd'
    )
    calls, _cleaned = minimax_mod.parse_minimax_native_tool_calls(text)
    assert calls
    assert calls[0]["name"] == "bash"
    assert json.loads(calls[0]["arguments"])["command"] == "pwd"


def test_parse_native_tool_calls_container_without_valid_body_keeps_text() -> None:
    """容器在但体内既非 invoke 也非合法 JSON → 不产出调用（正文保留容器原文）。"""
    text = "<tool_call>not-json-and-no-invoke</tool_call>"
    calls, cleaned = minimax_mod.parse_minimax_native_tool_calls(text)
    assert calls == []
    assert cleaned == text


def test_parse_bare_json_tool_call_rejects_non_object_and_missing_name() -> None:
    assert minimax_mod._parse_bare_json_tool_call("[1, 2]") is None  # noqa: SLF001
    assert minimax_mod._parse_bare_json_tool_call('{"arguments": {}}') is None  # noqa: SLF001


# ───────────── 独有断言收编（批34 自 tests/ 树退役测试移植，载体=共享件） ─────────────


@pytest.mark.parametrize(
    ("content", "expect_thinking", "expect_cleaned"),
    [
        (None, None, None),
        ("", None, ""),
        ("纯正文", None, "纯正文"),
        ("<think>想法</think>正文", "想法", "正文"),
        ("<think >想法</think >正文", "想法", "正文"),
        # MiniMax 形态：开标签无 >，但 <think 后带空白
        ("<think 想法</think>正文", "想法", "正文"),
        # 多段标签合并
        ("<think>a</think>mid<think>b</think>end", "a\nb", "midend"),
        # 纯思考无正文：cleaned 为 None
        ("<think>只想想</think>", "只想想", None),
    ],
)
def test_extract_thinking_from_content_matrix(
    content: str | None, expect_thinking: str | None, expect_cleaned: str | None
) -> None:
    """``_extract_thinking_from_content`` 全形态矩阵：None/空/纯正文直通、
    闭标签两形态（标准/带空格）、MiniMax 无 ``>`` 开标签、多段合并、纯思考。

    非 <think/> 分支此前的独占载体是 tests/test_llm_adapter_units.py（随
    ㉛ 收敛退役），矩阵移植至此——非流式 <think/> 提取的既有共享件测试只
    钉标准形态与无 ``>`` 开标签两案，其余形态（带空格闭标签/多段合并/纯
    思考 cleaned=None）此前无进程内断言。"""
    thinking, cleaned = minimax_mod._extract_thinking_from_content(content)  # noqa: SLF001
    assert thinking == expect_thinking
    assert cleaned == expect_cleaned


def test_parse_and_normalize_tool_calls_empty_boundaries() -> None:
    """空输入边界：``_parse_tool_calls(None)`` / ``_normalize_tool_calls({})``
    均回空列表（不炸不产出占位）。"""
    assert stream_mod.WireStreamAdapter._parse_tool_calls(None, None) == []  # noqa: SLF001
    assert stream_mod.WireStreamAdapter._normalize_tool_calls(None, {}) == []  # noqa: SLF001


def test_normalize_tool_calls_orders_by_index_and_fills_id() -> None:
    """``_normalize_tool_calls``：按 index 升序输出（乱序入参），id 缺失按
    解析序回退 call_N（与 _parse_tool_calls 的回退语义同族）。"""
    out = stream_mod.WireStreamAdapter._normalize_tool_calls(  # noqa: SLF001
        None,
        {
            2: {"id": "", "name": "b", "arguments": "{}"},
            0: {"id": "c0", "name": "a", "arguments": ""},
        },
    )
    assert [tc["id"] for tc in out] == ["c0", "call_2"]
    assert [tc["name"] for tc in out] == ["a", "b"]


def test_non_stream_usage_mapping_and_call_kwargs_contract() -> None:
    """非流式 usage 归一映射 + call_kwargs 组装契约。

    usage 四键映射（total 由上游给值直传；cached 取
    ``prompt_tokens_details.cached_tokens``）；kwargs 契约：timeout 恒
    float、drop_params=True、流式专属参数（first_chunk_timeout /
    max_thinking_chars）剥除不外发、显式 stream=False。此前独占载体
    tests/test_llm_adapter_units.py（随 ㉛ 收敛退役），移植至此。"""
    resp = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="answer", reasoning_content=None, tool_calls=[]),
                finish_reason="stop",
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            prompt_tokens_details=SimpleNamespace(cached_tokens=3),
        ),
    )
    adapter = _Adapter(resp)
    result = _run(adapter.completion("m", [{"role": "user", "content": "hi"}], stream=False))

    assert result.text == "answer"
    assert result.thinking_text is None
    assert result.finish_reason == "stop"
    assert result.usage == {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "cached_tokens": 3,
    }
    call_kwargs = adapter.calls[0]
    assert isinstance(call_kwargs["timeout"], float)
    assert call_kwargs["stream"] is False
    assert call_kwargs["drop_params"] is True
    assert "first_chunk_timeout" not in call_kwargs
    assert "max_thinking_chars" not in call_kwargs
