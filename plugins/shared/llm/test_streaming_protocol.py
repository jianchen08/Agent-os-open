# @feature: FP-0.2.二 内部模块统一 manifest 化 | @vision: V3 可嵌入 | @ci: python-coverage
"""llm.complete_stream 流式协议翻译测试（DSH 8 事件形态）。

验证 ``StreamTranslator`` 把 adapter 归一化 chunk（thinking/text/tool_call/
thinking_end）翻译为块索引化事件序列：
- 块生命周期：block_start → 增量 → block_end，增量按 index 归组
- thinking/text/tool_call 三族块独立索引，类型切换先闭旧块再开新块
- tool 参数 ``arguments_delta`` 为原始 JSON 字符串增量，不中途解析
- 收尾顺序：block_end → usage → finish；finish 幂等
- finish 断流兜底（reason="error"）由 runner 在异常路径调用（见
  test_streaming_server.py），本文件只验 finish 事件形态

测试断行为不断实现：断言事件序列/载荷，不断言内部队列等私有细节。
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agentos_plugin_sdk.bootstrap import bootstrap_plugin

_paths = bootstrap_plugin(__file__)  # 插件目录 + plugins/shared 根入 sys.path（单文件可跑）
if str(_paths.plugin_dir) not in sys.path:
    sys.path.insert(0, str(_paths.plugin_dir))

pytestmark = pytest.mark.unit

from streaming import DegenerationDetector, StreamTranslator, map_finish_reason  # noqa: E402

# ────────────────────────────────────────────────────────────
# chunk 构造辅助（adapter on_chunk 契约形态）
# ────────────────────────────────────────────────────────────


def _text(content: str) -> dict[str, Any]:
    return {"type": "text", "content": content}


def _thinking(content: str) -> dict[str, Any]:
    return {"type": "thinking", "content": content}


def _thinking_end() -> dict[str, Any]:
    return {"type": "thinking_end", "content": ""}


def _tool_call(
    index: int,
    call_id: str | None = None,
    name: str = "",
    arguments: str = "",
) -> dict[str, Any]:
    """构造 adapter tool_call chunk（携带归一 delta 形态的 tool_calls 列表）。"""
    tc = SimpleNamespace(
        index=index,
        id=call_id,
        function=SimpleNamespace(name=name, arguments=arguments),
    )
    return {"type": "tool_call", "tool_calls": [tc]}


def _events(*chunks: dict[str, Any], reason: str = "stop", usage: dict[str, Any] | None = None) -> list[tuple[str, dict[str, Any]]]:
    """把 chunk 序列过一遍 translator 并收尾，返回 (event, payload) 列表。"""
    t = StreamTranslator()
    out: list[tuple[str, dict[str, Any]]] = []
    for c in chunks:
        out.extend((e.event, e.payload) for e in t.translate(c))
    out.extend((e.event, e.payload) for e in t.finish(reason, usage=usage))
    return out


def _types(events: list[tuple[str, dict[str, Any]]]) -> list[str]:
    return [e for e, _ in events]


# ────────────────────────────────────────────────────────────
# 文本块生命周期
# ────────────────────────────────────────────────────────────


def test_text_stream_block_lifecycle() -> None:
    """text 增量 → 单块：block_start → text_delta×N → block_end → finish。"""
    events = _events(_text("Hel"), _text("lo"))
    assert _types(events) == [
        "block_start",
        "text_delta",
        "text_delta",
        "block_end",
        "finish",
    ]
    assert events[0][1] == {"index": 0, "block_type": "text"}
    assert events[1][1] == {"index": 0, "text": "Hel"}
    assert events[2][1] == {"index": 0, "text": "lo"}
    assert events[3][1] == {"index": 0, "block": {"block_type": "text", "text": "Hello"}}
    assert events[4][1] == {"reason": "stop"}


#: 20 段各 300 字符、内容互不相同的正文（分片拼接性质用）。句面必须真互异
#: （数字/措辞逐句变化）——周期性复读句会被退化循环守卫正确判停提前收流，
#: 那是守卫用例，不是本条性质（守卫换代后按 simurg 判定口径收紧了夹具）。
_VARIED_TOPICS = ["配置", "清单", "缓存", "路由", "会话", "快照", "凭证", "审计", "网关", "租户"]
_VARIED_DELTAS = [
    "".join(
        f"片段{i:02d}处理{_VARIED_TOPICS[j]}：参数 {i * 8 + j * 3} 已记录，"
        f"结论{'一致' if (i + j) % 2 == 0 else '相左'}，"
        f"下一步转入{_VARIED_TOPICS[(j + i) % len(_VARIED_TOPICS)]}面复查第{j + 1}轮。"
        for j in range(6)
    )[:300]
    for i in range(20)
]


@pytest.mark.parametrize(
    ("chunks", "content"),
    [
        ([_text("a")], "a"),
        ([_text(chunk) for chunk in _VARIED_DELTAS], "".join(_VARIED_DELTAS)),
    ],
    ids=["single-delta", "twenty-300-char-deltas"],
)
def test_text_deltas_partition_content_property(chunks: list[dict[str, Any]], content: str) -> None:
    """性质断言：同块增量拼接 == 完整正文（两组成区分度输入）。"""
    events = _events(*chunks)
    text_deltas = [p["text"] for e, p in events if e == "text_delta"]
    assert "".join(text_deltas) == content
    # 所有 text_delta 归同一 index，且只开闭一次块
    indices = {p["index"] for e, p in events if e in ("block_start", "text_delta", "block_end") and p.get("block_type", "text") == "text"}
    assert indices == {0}
    assert events[0][0] == "block_start"
    assert events[-2][0] == "block_end"


# ────────────────────────────────────────────────────────────
# thinking 块（取代旧 thinking_start/chunk/end 三事件）
# ────────────────────────────────────────────────────────────


def test_reasoning_then_text_switches_block() -> None:
    """thinking → 思考块；thinking_end → 闭块；随后 text 开新索引块。"""
    events = _events(_thinking("Why"), _thinking("?"), _thinking_end(), _text("Ans"))
    assert _types(events) == [
        "block_start",  # reasoning 0
        "reasoning_delta",
        "reasoning_delta",
        "block_end",  # reasoning 0 闭合（thinking_end）
        "block_start",  # text 1
        "text_delta",
        "block_end",
        "finish",
    ]
    assert events[0][1] == {"index": 0, "block_type": "reasoning"}
    assert events[3][1]["index"] == 0
    assert events[3][1]["block"] == {"block_type": "reasoning", "text": "Why?"}
    assert events[4][1] == {"index": 1, "block_type": "text"}
    assert events[5][1] == {"index": 1, "text": "Ans"}


def test_text_then_reasoning_switches_block() -> None:
    """先 text 后 thinking：text 块先闭，reasoning 开新索引块（类型切换闭旧块）。"""
    events = _events(_text("A"), _thinking("T"))
    assert _types(events) == [
        "block_start",
        "text_delta",
        "block_end",
        "block_start",
        "reasoning_delta",
        "block_end",
        "finish",
    ]
    assert events[2][1]["index"] == 0
    assert events[3][1] == {"index": 1, "block_type": "reasoning"}


def test_empty_text_chunk_is_ignored() -> None:
    """空 content 的 text chunk 不产生事件（防御：adapter 不发空增量）。"""
    t = StreamTranslator()
    assert t.translate(_text("")) == []
    assert t.translate({"type": "text"}) == []  # 缺 content 键同语义
    assert t.translate(_text("x")) != []


def test_empty_thinking_chunk_is_ignored() -> None:
    """空 content 的 thinking chunk 不产生事件（不误开空块）。"""
    t = StreamTranslator()
    assert t.translate(_thinking("")) == []
    assert t.translate({"type": "thinking"}) == []
    assert t.translate(_thinking("x")) != []


def test_text_after_tool_call_closes_all_tool_blocks() -> None:
    """tool_call 后接 text：所有打开的 tool 块闭合（并行不残留），text 开新索引。"""
    events = _events(
        _tool_call(0, call_id="c0", name="f", arguments="{}"),
        _tool_call(1, call_id="c1", name="g", arguments="{}"),
        _text("after"),
    )
    assert _types(events) == [
        "block_start",
        "tool_call_delta",
        "block_start",
        "tool_call_delta",
        "block_end",
        "block_end",
        "block_start",
        "text_delta",
        "block_end",
        "finish",
    ]
    # 两个 tool 块（0/1）全部闭合（并行不残留），text 块索引 2
    ends = [p["index"] for e, p in events if e == "block_end"]
    assert ends == [1, 0, 2]
    assert events[6][1] == {"index": 2, "block_type": "text"}


def test_thinking_end_without_open_reasoning_is_noop() -> None:
    """无思考块时的 thinking_end 不产生事件（防御：adapter 只在有思考时发）。"""
    t = StreamTranslator()
    assert t.translate(_thinking_end()) == []
    assert t.translate(_text("hi")) != []


# ────────────────────────────────────────────────────────────
# tool_call 块：arguments_delta 原始 JSON 字符串增量
# ────────────────────────────────────────────────────────────


def test_tool_call_delta_raw_arguments_accumulation() -> None:
    """tool 参数增量：id/name 只在首增量携带，arguments_delta 为原始字符串增量。"""
    events = _events(
        _tool_call(0, call_id="call_1", name="get_weather", arguments='{"loc'),
        _tool_call(0, arguments='ation":"x"}'),
    )
    assert _types(events) == [
        "block_start",
        "tool_call_delta",
        "tool_call_delta",
        "block_end",
        "finish",
    ]
    assert events[0][1] == {"index": 0, "block_type": "tool_call"}
    assert events[1][1] == {
        "index": 0,
        "id": "call_1",
        "name": "get_weather",
        "arguments_delta": '{"loc',
    }
    # 第二增量不重复 id/name，arguments_delta 是原始字符串片段（未解析）
    assert events[2][1] == {"index": 0, "arguments_delta": 'ation":"x"}'}
    assert events[3][1] == {
        "index": 0,
        "block": {
            "block_type": "tool_call",
            "id": "call_1",
            "name": "get_weather",
            "arguments": '{"location":"x"}',
        },
    }


def test_parallel_tool_calls_independent_indices() -> None:
    """并行工具调用：按流 index 各开一块，增量按各自 index 归组。"""
    events = _events(
        _tool_call(0, call_id="c0", name="f", arguments='{"a":'),
        _tool_call(1, call_id="c1", name="g", arguments='{"b":'),
        _tool_call(0, arguments="1}"),
        _tool_call(1, arguments="2}"),
    )
    assert _types(events) == [
        "block_start",
        "tool_call_delta",
        "block_start",
        "tool_call_delta",
        "tool_call_delta",
        "tool_call_delta",
        "block_end",
        "block_end",
        "finish",
    ]
    # 块索引按开块顺序分配（0, 1），增量按流 index 归组
    assert events[0][1] == {"index": 0, "block_type": "tool_call"}
    assert events[2][1] == {"index": 1, "block_type": "tool_call"}
    assert events[4][1] == {"index": 0, "arguments_delta": "1}"}
    assert events[5][1] == {"index": 1, "arguments_delta": "2}"}
    ends = [p for e, p in events if e == "block_end"]
    assert {p["index"] for p in ends} == {0, 1}


def test_tool_call_after_text_closes_text_block() -> None:
    """text 后接 tool_call：text 块先闭，tool 块开新索引。"""
    events = _events(_text("ok"), _tool_call(0, call_id="c", name="f", arguments="{}"))
    assert _types(events) == [
        "block_start",
        "text_delta",
        "block_end",
        "block_start",
        "tool_call_delta",
        "block_end",
        "finish",
    ]
    assert events[2][1]["index"] == 0
    assert events[3][1] == {"index": 1, "block_type": "tool_call"}


# ────────────────────────────────────────────────────────────
# 收尾：usage → finish；finish 幂等
# ────────────────────────────────────────────────────────────


def test_usage_before_finish_maps_token_fields() -> None:
    """usage 在 finish 前发出，prompt/completion_tokens 映射为 input/output_tokens。"""
    usage = {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "cached_tokens": 3,
    }
    events = _events(_text("hi"), usage=usage)
    usage_event = events[-2]
    assert usage_event[0] == "usage"
    assert usage_event[1] == {
        "input_tokens": 10,
        "output_tokens": 5,
        "total_tokens": 15,
        "cached_tokens": 3,
    }
    assert events[-1] == ("finish", {"reason": "stop"})


def test_usage_missing_fields_default_to_zero() -> None:
    """usage 缺字段时 input/output_tokens 默认 0（其余键 0 兜底，不出现 NaN）。"""
    events = _events(usage={"prompt_tokens": 0, "completion_tokens": 0})
    usage_payload = next(p for e, p in events if e == "usage")
    assert usage_payload == {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cached_tokens": 0,
    }


def test_finish_without_open_blocks_only_finish() -> None:
    """空流：无任何块，finish 直接收尾。"""
    t = StreamTranslator()
    events = t.finish("stop")
    assert [(e.event, e.payload) for e in events] == [("finish", {"reason": "stop"})]


def test_finish_idempotent() -> None:
    """finish 幂等：二次调用不产生事件（断流兜底重复触发安全）。"""
    t = StreamTranslator()
    t.translate(_text("a"))
    first = t.finish("stop")
    second = t.finish("error")
    assert first != []
    assert second == []
    assert t.finished


def test_translate_after_finish_is_noop() -> None:
    """finish 后到达的 chunk 被忽略（协议已终结）。"""
    t = StreamTranslator()
    t.finish("stop")
    assert t.translate(_text("late")) == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "stop"),
        ("stop", "stop"),
        ("length", "length"),
        ("tool_calls", "tool_calls"),
        ("error", "error"),
        ("interrupted", "interrupted"),
        ("content_filter", "stop"),
    ],
    ids=["none", "stop", "length", "tool_calls", "error", "interrupted", "unknown-maps-stop"],
)
def test_finish_reason_mapping(raw: str | None, expected: str) -> None:
    """finish reason 词汇收敛：未知值（如 content_filter）映射 stop。"""
    assert map_finish_reason(raw) == expected


# ──────────────────── 流式退化循环检测（simurg 引擎 + 结构豁免仲裁） ────────────────────
# 回归矩阵 = docs/working/退化检测器替换_成熟件调研_2026-11-12.md §5（实施验收基线）。
# 正例必拦：emoji 刷屏 / 时间戳模板 / 整块重写 / 13 字符连发 / 混合≥60 轮 / 短应答
# 连发（finish 终判，它确实是退化内容）。负例必放：schema 倾倒 / 代码断言块 /
# 序号步骤行 / 正常叙述 / 14 份真实事故留证（零误杀）。


_REP_FIXTURES = Path(__file__).resolve().parent / "tests" / "fixtures" / "rep_evidence"


def _feed_stream(t: StreamTranslator, text: str, chunk: int = 20, channel: str = "thinking") -> list[tuple[str, dict[str, Any]]]:
    """按固定增量把文本喂进 translator 的指定通道，返回累计事件。"""
    emit = _thinking if channel == "thinking" else _text
    out: list[tuple[str, dict[str, Any]]] = []
    for i in range(0, len(text), chunk):
        if t.stopped:
            break
        out.extend((e.event, e.payload) for e in t.translate(emit(text[i : i + chunk])))
    return out


def _fixture_names() -> list[str]:
    return sorted(p.name for p in _REP_FIXTURES.glob("ev*.txt"))


def test_degeneration_guard_trips_on_emoji_thinking_flood() -> None:
    """思考通道原地刷屏（2026-11-07 事故形态）→ corrupt、闭块、此后零事件。"""
    t = StreamTranslator()
    emitted = _feed_stream(t, "🍦" * 10 * 60)

    assert t.stopped is True
    assert t.stop_reason == "repetition"
    assert t.stop_channel == "thinking"
    # 判定轮闭掉当前块，客户端收到完整的 block_end（不留半开块）
    assert emitted[-1][0] == "block_end"
    assert emitted[-1][1]["block"]["block_type"] == "reasoning"
    # 停止后不再产出任何事件（残余 chunk 一律丢弃）
    assert t.translate(_thinking("more")) == []
    # finish 仍可正常收尾（幂等契约不变）
    assert [e.event for e in t.finish("length")] == ["finish"]


def test_degeneration_guard_trips_on_timestamped_template_loop() -> None:
    """模板逐轮重写形态（2026-11-09 事故）：时间戳递增的模板打转必须判停。"""
    guard = DegenerationDetector()
    text = "".join(
        f"让我梳理当前状态：\n\n时间：2026-11-09 09:{i:02d}:{i:02d} 周一早上。\n\n"
        "系统又推进了一轮（无新事件）。\n\n保持极简。\n\n（守候中）\n"
        for i in range(20)
    )
    trips = [guard.feed("thinking", text[i : i + 20]) for i in range(0, len(text), 20)]

    assert any(trips) is True
    # 判停不拖到文本末尾（vetting 实测 corrupt@1140，检查点节奏 ~400 字符）
    assert trips.index(True) * 20 < len(text) - 200


def test_degeneration_guard_trips_on_periodic_block_rewrite() -> None:
    """整块状态重写形态（2026-11-10 事故，周期 ~700 字符）：必须判停且不拖尾。"""
    guard = DegenerationDetector()
    text = "".join(
        f"让我梳理当前状态：\n\n时间：2026-11-10 16:{i:02d}:{i:02d} 周二下午。\n\n"
        "收到系统通知：插件改造任务又失败——环境类失败，上下文二成。\n\n"
        "本轮动态变量注入了派发纪律和任务清单，变更只写有变化的单行。\n\n"
        "清单未完成项：视频脚本等待批准；管家模式插件改造验收待交卷。\n\n"
        "处置分析：环境类失败按原地续跑处置，上下文很轻，恢复合理。\n\n"
        "本轮动作：调用续跑，然后输出极简状态说明。\n"
        for i in range(12)
    )
    trips = [guard.feed("thinking", text[i : i + 20]) for i in range(0, len(text), 20)]

    assert any(trips) is True
    # 判停不拖到文本末尾（vetting 实测 corrupt@1140，检查点节奏 ~400 字符）
    assert trips.index(True) * 20 < len(text) - 200


def test_degeneration_guard_trips_on_periodic_phrase_flood() -> None:
    """周期连发（2026-11-10 事故）：同一 13 字符短语连发，须在开头几百字符内判停。"""
    guard = DegenerationDetector()
    text = "本轮一条链完成收紧与提交：" * 60
    trips = [guard.feed("thinking", text[i : i + 20]) for i in range(0, len(text), 20)]

    assert any(trips) is True
    assert trips.index(True) * 20 <= 600


def test_degeneration_guard_trips_on_mixed_code_prefix_then_template_loop() -> None:
    """混合形态：干净代码前缀（结构豁免放行）+ 尾部 ≥60 轮模板打转 → corrupt。

    前缀阶段的合法代码重复必须被结构豁免放行（engine 重建续跑），尾部模板
    打转（正文叙述，豁免不适用）必须拦断。
    """
    t = StreamTranslator()
    code = "".join(
        f"    def test_case_{i}(self):\n"
        f"        response = client.post('/api/x', json={{'a': {i}}})\n"
        "        assert response.status_code == 200\n"
        "        assert response.json()['ok'] is True\n\n"
        for i in range(8)
    )
    tail = "".join(
        f"让我梳理当前状态：\n\n时间戳{i}：继续等待。\n\n系统又推进了一轮（无新事件）。\n\n保持极简。\n\n（守候中）\n"
        for i in range(60)
    )
    _feed_stream(t, code, channel="text")
    assert t.stopped is False  # 代码前缀：豁免放行，不杀
    _feed_stream(t, tail, channel="thinking")

    assert t.stopped is True
    assert t.stop_reason == "repetition"
    assert t.stop_channel == "thinking"


def test_degeneration_flags_short_degenerate_answer_at_finish() -> None:
    """短应答「重复×60」是退化内容：流中不足检查点长度，finish 终判补拦。

    旧守卫被 400 字符起判门槛挡住（漏放）；simurg 的 finish 终判按拦口径。
    """
    t = StreamTranslator()
    _feed_stream(t, "重复" * 60, channel="text")

    assert t.stopped is False  # 流中无检查点，不中杀
    assert [e.event for e in t.finish("stop")] == ["block_end", "finish"]
    assert t.stopped is True
    assert t.stop_reason == "repetition"


def test_degeneration_finish_keeps_normal_short_answer() -> None:
    """正常短应答 finish 终判不误杀（拦口径的控制组）。"""
    t = StreamTranslator()
    _feed_stream(t, "好的，任务已完成，结果已写入配置文件。", channel="text")
    t.finish("stop")

    assert t.stopped is False


def test_degeneration_guard_exempts_json_schema_dump() -> None:
    """JSON schema 倾倒（合法结构重复，2026-11-10 误判回归形态）→ 豁免放行。

    simurg 裸判定会拦；仲裁：corrupt ∧ repetition 主因 ∧ 重复单元结构密集
    → 降级 suspect 放行 + 豁免留痕。
    """
    guard = DegenerationDetector()
    schema = '{\n  "properties": {\n' + "".join(
        f'    "field_{i}": {{\n      "type": "string",\n      "description": "",\n'
        '      "title": "字段",\n      "nullable": false,\n    },\n'
        for i in range(20)
    ) + "  }\n}\n"
    trips = [guard.feed("text", schema[i : i + 20]) for i in range(0, len(schema), 20)]
    assert not any(trips)  # 全程不杀
    assert guard.finish("text") is False  # finish 终判也不杀

    # 豁免留痕：suspect 锁存 + 命中信息可查（reasons 携 repetition、豁免标记为真）
    suspects = guard.suspect_channels()
    assert "text" in suspects
    assert suspects["text"].exempted is True
    assert suspects["text"].state == "suspect"
    assert any("repetition" in r for r in suspects["text"].reasons)


def test_degeneration_guard_exempts_code_assertion_blocks() -> None:
    """代码断言块（合法结构重复）→ 豁免放行：流中与 finish 终判均不杀。"""
    guard = DegenerationDetector()
    text = "".join(
        f"    def test_case_{i}(self):\n"
        f"        response = client.post('/api/x', json={{'a': {i}}})\n"
        "        assert response.status_code == 200\n"
        "        assert response.json()['ok'] is True\n\n"
        for i in range(8)
    )
    trips = [guard.feed("text", text[i : i + 20]) for i in range(0, len(text), 20)]

    assert not any(trips)
    assert guard.finish("text") is False


def test_degeneration_guard_ignores_numbered_step_lines() -> None:
    """序号步骤行（按序号递增的合法输出）不判退化。"""
    guard = DegenerationDetector()
    text = "".join(
        f"第{i}步：检查配置项 config_{i} 的取值并记录到清单，随后继续下一项。\n"
        for i in range(80)
    )
    trips = [guard.feed("thinking", text[i : i + 20]) for i in range(0, len(text), 20)]

    assert not any(trips)
    assert guard.finish("thinking") is False


def test_degeneration_guard_exempts_thinking_numeric_dump() -> None:
    """思考通道数字倾倒/编号清单不单独判杀（2026-11-12 装机误杀现场形态）。

    现场留证（15:19~15:42 六例）：思考通道 digit_frac 0.29~0.37、正文为
    编号核验清单，simurg 裸判定按数字倾倒杀断，截断后正文/工具调用为空。
    """
    guard = DegenerationDetector()
    text = "".join(
        f"{i}. 34 29 5 34 29 5 92 13 56 78 90 12 34 56 78 90 12 34 56 78 90 12 34 56 78 90\n"
        for i in range(1, 9)
    )
    trips = [guard.feed("thinking", text[i : i + 20]) for i in range(0, 400, 20)]

    assert not any(trips)
    suspects = guard.suspect_channels()
    assert "thinking" in suspects
    assert suspects["thinking"].exempted is True
    assert any("numeric dump" in r for r in suspects["thinking"].reasons)


def test_degeneration_guard_still_kills_text_numeric_dump() -> None:
    """正文通道数字倾倒仍判杀（思考通道豁免不扩到用户可见面）。"""
    t = StreamTranslator()
    text = "".join(
        f"{i}. 34 29 5 34 29 5 92 13 56 78 90 12 34 56 78 90 12 34 56 78 90 12 34 56 78 90\n"
        for i in range(1, 9)
    )
    _feed_stream(t, text[:400], channel="text")

    assert t.stopped is True


@pytest.mark.whitebox
def test_thinking_soft_verdict_rejects_repetition_mix() -> None:
    """思考软信号豁免只放非复读统计信号；混入复读信号仍判杀。"""
    import _llm_streaming  # noqa: PLC0415 —— 白盒直探内部实现（共享根裸模块）

    assert _llm_streaming._thinking_soft_verdict(
        ["numeric dump digit_frac=0.29", "semantic drift hamming=0.53"]
    )
    assert not _llm_streaming._thinking_soft_verdict(
        ["numeric dump digit_frac=0.29", "repetition loop rate=0.64 zlib=0.27"]
    )
    assert not _llm_streaming._thinking_soft_verdict([])


def test_degeneration_guard_exempts_thinking_structural_artifacts() -> None:
    """思考通道技术英文/符号密集内容不因 structural artifacts 判杀。

    现场留证（2026-11-12 17:58:08，1fe3b0bec40a）：371 字符凭据/端口排查英文，
    原文无任何重复，被 ``structural artifacts density=1.3`` 杀断 → 连续 10 次
    零产出 → llm_fail_loop。符号密度是技术说明的固有形态，不是退化。
    """
    guard = DegenerationDetector()
    text = (
        "Key blocker: /mnt/c unavailable in this container → can't read 装机 DB snapshot "
        "nor .env for admin password. But REST kernel at 127.0.0.1:9101 responds (401) — "
        "so kernel IS reachable! Just need credentials. The .env in repo root has "
        "AGENTOS_ADMIN_PASSWORD — but it's dev .env, may differ from 装机 .env. The task "
        "says 口令恒读 %APPDATA%/agentos/.env — which is inaccessible.\nWait"
    )
    trips = [guard.feed("thinking", text[i : i + 20]) for i in range(0, len(text), 20)]

    assert not any(trips)
    assert guard.finish("thinking") is False
    suspects = guard.suspect_channels()
    assert "thinking" in suspects
    # 0.80 杀线下 0.75 单信号直接落引擎 suspect（非豁免降级，exempted=False）
    assert suspects["thinking"].state == "suspect"
    assert suspects["thinking"].exempted is False
    assert any("structural artifacts" in r for r in suspects["thinking"].reasons)


def test_degeneration_guard_marks_text_structural_artifacts_suspect_only() -> None:
    """正文同形态内容只标 suspect 不杀（2026-11-24 裁定：误判率优先）。

    0.75 单信号（structural artifacts）在 0.80 杀线下不再截断；若真是退化，
    后续累积升级到佐证带（0.82+）或硬线（0.85）才杀。
    """
    t = StreamTranslator()
    text = (
        "Key blocker: /mnt/c unavailable in this container → can't read 装机 DB snapshot "
        "nor .env for admin password. But REST kernel at 127.0.0.1:9101 responds (401) — "
        "so kernel IS reachable! Just need credentials. The .env in repo root has "
        "AGENTOS_ADMIN_PASSWORD — but it's dev .env, may differ from 装机 .env. The task "
        "says 口令恒读 %APPDATA%/agentos/.env — which is inaccessible.\nWait"
    )
    _feed_stream(t, text, channel="text")
    t.finish("stop")

    assert t.stopped is False
    assert "text" in t.suspect_channels


@pytest.mark.whitebox
def test_thinking_soft_verdict_accepts_structural_and_surprise() -> None:
    """白盒：structural artifacts / surprise collapse 单独出现属软信号。"""
    import _llm_streaming  # noqa: PLC0415 —— 白盒直探内部实现（共享根裸模块）

    assert _llm_streaming._thinking_soft_verdict(["structural artifacts density=1.3"])
    assert _llm_streaming._thinking_soft_verdict(
        ["surprise collapse low_frac=0.96", "semantic drift hamming=0.56"]
    )
    assert not _llm_streaming._thinking_soft_verdict(
        ["surprise collapse low_frac=0.96", "repetition loop rate=0.97 zlib=0.13"]
    )


@pytest.mark.whitebox
def test_thinking_stat_verdict_only_allows_statistical_and_soft_signals() -> None:
    """白盒：统计类豁免放 sketch 累计 + rules 中等复读 + 软信号；硬佐证一票否决。"""
    import _llm_streaming  # noqa: PLC0415 —— 白盒直探内部实现（共享根裸模块）

    # sketch 累计计数信号（maxcount）单独/与软信号混出 → 可豁免
    assert _llm_streaming._thinking_stat_soft_verdict(["repetition rate=0.66 maxcount=12"])
    assert _llm_streaming._thinking_stat_soft_verdict(
        ["repetition rate=0.70 maxcount=20", "surprise collapse low_frac=0.90"]
    )
    # rules 中等复读分支（不带 maxcount/zlib）→ 统计类，可豁免（zlib 门槛另裁）
    assert _llm_streaming._thinking_stat_soft_verdict(["repetition rate=0.72"])
    # rules 硬复读佐证（repetition loop 带 zlib）→ 不豁免
    assert not _llm_streaming._thinking_stat_soft_verdict(
        ["repetition loop rate=0.59 zlib=0.14", "repetition rate=0.66 maxcount=12"]
    )
    # vocabulary collapse / long same-char run 硬标记 → 不豁免
    assert not _llm_streaming._thinking_stat_soft_verdict(["vocabulary collapse ttr=0.12"])
    assert not _llm_streaming._thinking_stat_soft_verdict(["long same-char run"])
    # 未知硬信号（foreign-script 等）→ 不豁免
    assert not _llm_streaming._thinking_stat_soft_verdict(["foreign-script ratio=0.81"])
    # 空判定原因 → 不豁免（豁免必须有据可查）
    assert not _llm_streaming._thinking_stat_soft_verdict([])


_SUMMARY_PROSE = "\n".join(
    f"{i}. {sentence}"
    for i, sentence in enumerate(
        (
            "压缩失败的提示原来是一条八秒就自动消失的浮条，既不进通知中心，也没有写出真实原因。",
            "压缩本身要跑一分半以上，用户只要离开屏幕就永远看不到那条提示，所以失败必须改成常驻报错。",
            "解析器原先把五段产物当成一个整体解析，任何一处坏了就整轮作废，现在改成按标签分块。",
            "过程块与快照块是必需块，缺失、被截断或者解析失败都算这一批压缩失败。",
            "其余三块属于附加产物，坏了只丢掉对应的那一块，压缩本身照常进行。",
            "逐块解析只做无损修复，包括外层的代码围栏、字符串里的裸换行、未转义的英文双引号和尾逗号。",
            "被截断的块不做修补，因为半截内容当成摘要等于悄悄丢信息，宁可报错让用户看到。",
            "修不好的块也不能把两个成员并成一个值蒙混过去，否则看起来是修好了，实际是数据损坏。",
            "压缩服务在每一处无产出的地方都留下具体原因，通知、状态留痕和结束事件用的是同一段文字。",
            "前端收到失败事件后展开通知面板，用户关闭才消失，同一故障周期之内只推送一次。",
            "快照块是整份替换的，消息列表那一层只改槽位的指向，不需要按字段打补丁的协议。",
            "实体清单随着会话不断累积，路径与配置项越列越长，这是正常内容而不是模型在原地打转。",
        ),
        1,
    )
)
"""压缩输出的叙述段（中文，词形各异——引擎的干净前缀基线）。"""

_SUMMARY_ENTITY_DIRS = (
    "plugins/shared/context_window_guard",
    "plugins/shared/llm",
    "kernel/crates/engine/src",
    "frontend/src/hooks",
    "scripts",
    "config/kernel",
    "docs/decisions",
    "deploy",
)
_SUMMARY_ENTITY_NAMES = (
    "compress_support",
    "streaming_guard",
    "notification_store",
    "gate_runner",
    "storage_pool",
    "session_router",
    "pipeline_state",
    "kernel_env_registry",
    "coverage_baseline",
    "diff_report",
)


def _compression_summary_with_dense_entities() -> str:
    """压缩摘要输出形态：中文叙述开头 + 快照实体清单（随会话累积的文件路径串）。"""
    entities = ", ".join(
        f"{_SUMMARY_ENTITY_DIRS[i % 8]}/{_SUMMARY_ENTITY_NAMES[(i * 3) % 10]}_{i}.py"
        for i in range(60)
    )
    return (
        '{\n  "l1": {\n    "workflow": "'
        + _SUMMARY_PROSE
        + '"\n  },\n  "state_snapshot": {\n    "key_entities": "'
        + entities
        + '"\n  }\n}'
    )


def test_degeneration_guard_exempts_text_soft_pair_on_healthy_tail() -> None:
    """正文通道两路统计软信号同时过线、但尾部没有重复 → 只标 suspect 不杀。

    装机留证（2026-12-08 11:24，``7fb38fe89e82``）：压缩输出在 9220 字符处被
    ``structural artifacts density=3.3; semantic drift hamming=0.58`` 杀断
    （p=0.87），无重复单元、尾部压缩比 0.42。``structural artifacts`` 数的是
    ``.py``/``.json``/``https://`` 每百字符出现次数——快照实体清单本就是一串
    路径；``semantic drift`` 是尾部与开头基线的词汇差异——叙述转到路径清单
    自然就大。两者都不是原地打转。本夹具复现同一形态：p=0.87、同一对原因、
    尾部压缩比 0.45、无重复单元。
    """
    guard = DegenerationDetector()
    text = _compression_summary_with_dense_entities()
    exempted_seen = False
    for i in range(0, len(text), 20):
        assert guard.feed("text", text[i : i + 20]) is False
        info = guard.verdict("text")
        if info and info.exempted and any("structural artifacts" in r for r in info.reasons):
            exempted_seen = True
    assert guard.finish("text") is False

    assert exempted_seen, "软信号对须走豁免降级（留痕 exempted=True），不是没触发"
    assert "text" in guard.suspect_channels()

    # 翻译器面：流照常走完、不判停，suspect 留痕可查
    translator = StreamTranslator()
    _feed_stream(translator, text, channel="text")
    translator.finish("stop")
    assert translator.stopped is False
    assert "text" in translator.suspect_channels


@pytest.mark.whitebox
def test_text_soft_pair_still_kills_on_low_entropy_tail() -> None:
    """白盒：同一对软信号落在低熵尾部（真有重复）时不豁免，照常判杀。"""
    import _llm_streaming  # noqa: PLC0415 —— 白盒直探内部实现（共享根裸模块）
    from simurg import CORRUPT  # noqa: PLC0415 —— 引擎三态常量

    def _verdict() -> SimpleNamespace:
        return SimpleNamespace(
            state=CORRUPT,
            p_corrupt=0.87,
            reasons=["structural artifacts density=3.3", "semantic drift hamming=0.58"],
            onset_char=0,
        )

    guard = DegenerationDetector()
    guard._buffers["text"] = "本轮一条链完成收紧与提交：" * 40
    assert _llm_streaming._tail_compress_ratio(guard._buffers["text"]) < 0.25
    assert guard._arbitrate("text", _verdict()) is True

    guard._buffers["text"] = _SUMMARY_PROSE
    assert guard._arbitrate("text", _verdict()) is False


@pytest.mark.whitebox
def test_text_soft_verdict_excludes_numeric_dump_and_repetition() -> None:
    """白盒：正文软信号 = 语义漂移 / 结构伪迹 / 惊讶坍塌；数字倾倒与复读不算。"""
    import _llm_streaming  # noqa: PLC0415 —— 白盒直探内部实现（共享根裸模块）

    assert _llm_streaming._text_soft_verdict(
        ["structural artifacts density=3.3", "semantic drift hamming=0.58"]
    )
    assert _llm_streaming._text_soft_verdict(["surprise collapse low_frac=0.96"])
    assert not _llm_streaming._text_soft_verdict(
        ["numeric dump digit_frac=0.50", "semantic drift hamming=0.58"]
    )
    assert not _llm_streaming._text_soft_verdict(
        ["structural artifacts density=3.3", "repetition loop rate=0.64 zlib=0.27"]
    )
    assert not _llm_streaming._text_soft_verdict([])


@pytest.mark.whitebox
def test_tail_compress_ratio_separates_loop_from_enumeration() -> None:
    """白盒：尾部压缩比区分低熵逐字环（<0.2）与枚举型长思考（>0.3）；短文本按 0。"""
    import random  # noqa: PLC0415
    import _llm_streaming  # noqa: PLC0415 —— 白盒直探内部实现（共享根裸模块）

    loop = "本轮一条链完成收紧与提交：" * 60
    rng = random.Random(42)
    words = ["checking", "row", "component", "file", "segment", "block", "layer", "node", "entry", "pixel"]
    varied = "\n".join(
        "%s %d: x=%d..%d y=%d width=%d exact_matches=%d comparison with expected layout "
        "narrows near the bottom matching the rounded corner hypothesis"
        % (
            rng.choice(words),
            i,
            rng.randint(0, 1248),
            rng.randint(0, 1248),
            rng.randint(0, 800),
            rng.randint(10, 300),
            rng.randint(0, 3),
        )
        for i in range(120)
    )
    loop_ratio = _llm_streaming._tail_compress_ratio(loop)
    varied_ratio = _llm_streaming._tail_compress_ratio(varied)
    assert loop_ratio < 0.2, f"逐字环压缩比应低于 0.2，实测 {loop_ratio}"
    assert varied_ratio > 0.3, f"枚举型内容压缩比应高于 0.3，实测 {varied_ratio}"
    assert _llm_streaming._tail_compress_ratio("太短") == 0.0  # 不足最小窗按 0=不豁免


def test_degeneration_guard_exempts_thinking_sketch_enum_flood() -> None:
    """思考通道逐项核对式长思考（枚举坐标/文件条目）不被 sketch 累计计数误杀。

    现场形态（2026-11-16 dev ev15/ev16 与装机 74835 同族）：5 万字级系统性
    枚举、无逐字环，CMS 滑窗轮换（_ENGINE_ROTATE_CHARS=4000）消除哈希桶
    饱和后全程不触发截断，流正常收尾。
    """
    import random  # noqa: PLC0415

    rng = random.Random(42)
    words = ["checking", "row", "component", "file", "segment", "block", "layer", "node", "entry", "pixel"]
    text = "\n".join(
        "%s %d: x=%d..%d y=%d width=%d highvar_tried=%d exact_matches=%d so comparison "
        "with expected layout shows the pill shape narrows near the bottom which matches "
        "the rounded corner hypothesis for this element"
        % (
            rng.choice(words),
            i,
            rng.randint(0, 1248),
            rng.randint(0, 1248),
            rng.randint(0, 800),
            rng.randint(10, 300),
            rng.randint(20, 90),
            rng.randint(0, 3),
        )
        for i in range(300)
    )
    t = StreamTranslator()
    _feed_stream(t, text)

    assert t.stopped is False  # CMS 轮换防饱和：全程不杀
    finish_events = [e.event for e in t.finish("stop")]
    assert finish_events[-1] == "finish"  # 正常收尾（含闭 thinking 块）


def test_degeneration_guard_keeps_normal_long_text() -> None:
    """正常长输出（内容各异的叙述）不误判。"""
    t = StreamTranslator()
    text = "".join(
        f"第{i}步：检查配置项 config_{i} 的取值并记录到清单，随后继续下一项。\n"
        for i in range(80)
    )
    _feed_stream(t, text, channel="text")

    assert t.stopped is False
    assert t.stop_reason is None


def test_degeneration_guard_keeps_box_drawing_diagram() -> None:
    """双线制表符拓扑图不判退化（2026-11-24 装机会话 7fb38fe89e82 误杀现场）。

    原文 355 字符在首个检查点被杀（reasons="long same-char run"）：`═` 未进
    simurg 的游程排除集，43 连发命中 max_char_run 分支；且该特征在引擎内单调
    累积，同流后续 Markdown 表格会随下一检查点继续被复报截断。修复后整段
    图表 + 表格全程放行。
    """
    t = StreamTranslator()
    text = (
        "我上一条确实被截断了，这次补完整。\n\n## AgentOS 完整拓扑（文档 + 代码）\n\n```\n"
        "AgentOS项目根\n│\n"
        f"├{'═' * 43} S0 产品层 {'═' * 30}\n"
        "│  载体：\n"
        "│    docs/vision.md              产品愿景、为谁做\n"
        "│    docs/ARCHITECTURE.md        架构总纲（一切皆插件/内核只是执行基座）\n"
        "│    config/rules/PRIORITY.md    跨文件优先级裁决\n"
        "│  回答：这产品是什么、不做什么（红线）\n"
        "│  特征：全项目唯一，改动需评审\n"
        "│         │\n│         │ 产生功能域\n│         ▼\n"
        f"├{'═' * 40} S1 需求\n"
        "```\n\n"
        "| 层 | 文档位置 | 实际位置 | 状态 |\n|---|---|---|---|\n"
        "| **S0 产品** | `docs/vision.md` | 一致 | 正常 |\n"
        "| **S1 需求** | `docs/requirements/*.md` | 缺失 | 待补 |\n"
    )
    _feed_stream(t, text, channel="text")

    assert t.stopped is False
    assert t.stop_reason is None
    assert [e.event for e in t.finish("stop")][-1] == "finish"


def test_degeneration_guard_delays_kill_on_single_moderate_signal() -> None:
    """单一 0.70 级信号只标 suspect；累积升级到硬线才杀（2026-11-24 裁定）。

    误判率优先：`long same-char run` 单飞（p=0.700）不再首检截断，只落 suspect；
    若真是退化，重复加深后词表崩塌/复读线把融合分推到 1.000 再杀——「多跑几轮
    再杀」，不再用一次中等信号赌真伪。
    """
    moderate = DegenerationDetector()
    single = "".join(
        f"第{i}步：检查配置项 config_{i} 的取值并记录到清单，随后继续下一项。\n"
        for i in range(20)
    ) + "a" * 60
    trips = [moderate.feed("text", single[i : i + 20]) for i in range(0, len(single), 20)]

    assert not any(trips)
    assert moderate.finish("text") is False  # 0.70 < 0.80：只 suspect 不杀
    assert "text" in moderate.suspect_channels()

    escalated = DegenerationDetector()
    flood = "a" * 300  # 真退化继续累积 → 1.000
    trips2 = [escalated.feed("text", flood[i : i + 20]) for i in range(0, len(flood), 20)]
    assert any(trips2) or escalated.finish("text") is True


@pytest.mark.whitebox
def test_simurg_run_exclude_covers_box_drawing_only() -> None:
    """白盒：装饰字符补丁覆盖 Box Drawing 全块与 diff 统计条 `+`，不外溢到字母/中文/emoji/数字。"""
    import _llm_streaming  # noqa: PLC0415 —— 白盒直探内部实现（共享根裸模块）
    from simurg import features as simurg_features  # noqa: PLC0415

    for ch in "═║╔╗╚╝╠╣╦╩╬─│├└┌┐┏┓┗┛+":
        assert ch in simurg_features._RUN_EXCLUDE
    for ch in ("a", "中", "😀", "1"):
        assert ch not in simurg_features._RUN_EXCLUDE
    assert "═" in _llm_streaming._RUN_DECOR_CHARS
    assert "+" in _llm_streaming._RUN_DECOR_CHARS


@pytest.mark.whitebox
def test_engine_kill_line_keeps_only_corroborated_or_hard_signals() -> None:
    """白盒：杀线 0.85 的取值不变量（弱单信号与 0.70+0.12 弱双路均不杀，强佐证/硬线仍杀）。"""
    import _llm_streaming  # noqa: PLC0415 —— 白盒直探内部实现（共享根裸模块）

    engine = _llm_streaming._make_engine()

    assert engine.fusion.corrupt_at == _llm_streaming._CORRUPT_AT == 0.85
    assert engine.fusion.suspect_at < engine.fusion.corrupt_at
    assert 0.75 < 0.70 + 0.12 < _llm_streaming._CORRUPT_AT <= 0.85
    assert engine.fusion.learned_weight == 0.75  # 校准件其余参数不动


@pytest.mark.whitebox
def test_apply_kill_line_lowers_inverted_suspect_band() -> None:
    """白盒：校准件 suspect_at 高于杀线时下调（防 suspect 带与杀线倒挂）。"""
    from types import SimpleNamespace  # noqa: PLC0415

    import _llm_streaming  # noqa: PLC0415 —— 白盒直探内部实现（共享根裸模块）

    fusion = SimpleNamespace(corrupt_at=0.5, suspect_at=0.9)
    _llm_streaming._apply_kill_line(fusion)

    assert fusion.corrupt_at == 0.85
    assert fusion.suspect_at == pytest.approx(0.80)


def test_degeneration_guard_keeps_git_stat_plus_bar_in_thinking() -> None:
    """thinking 引用 `git show --stat` 的 `+++++` 条不触发 long same-char run 误杀（2026-12-02 7fb38fe89e82）。"""
    guard = DegenerationDetector()
    text = (
        "核实结果清楚了：先核对两个 commit 的变更清单，排查为什么 stat 与 name-only 对不上。\n"
        "```\n"
        'docs/working/3181c9fe3dd6_窗口壳统一与自适应报告.md | 88 ++++++++++++++++++++++\n'
        "frontend/src/components/layout/TitleBar.tsx          |  4 ++++\n"
        "2 files changed, 92 insertions(+)\n"
        "```\n"
        + "".join(
            f"第{i}条核实要点：检查模块 mod_{i} 的提交归属、测试结果与文档路径一致性，确认结论可靠后继续整理汇报。\n"
            for i in range(1, 35)
        )
    )
    trips = [guard.feed("thinking", text[i : i + 20]) for i in range(0, len(text), 20)]

    assert not any(trips)
    assert guard.finish("thinking") is False


def test_degeneration_guard_allows_three_rounds_and_kills_sustained_loop() -> None:
    """2~3 轮内相似块放行，持续循环 6+ 轮确认截断（2026-12-02 用户裁定）。"""
    block = (
        "让我梳理当前状态：\n\n时间：2026-11-10 16:{i:02d}:{i:02d} 周二下午。\n\n"
        "收到系统通知：插件改造任务又失败——环境类失败，上下文二成。\n\n"
        "本轮动态变量注入了派发纪律和任务清单，变更只写有变化的单行。\n\n"
        "清单未完成项：视频脚本等待批准；管家模式插件改造验收待交卷。\n\n"
        "处置分析：环境类失败按原地续跑处置，上下文很轻，恢复合理。\n\n"
        "本轮动作：调用续跑，然后输出极简状态说明。\n"
    )
    # 3 轮内相似叙述后恢复正常推进：不误杀
    short_guard = DegenerationDetector()
    three_rounds = "".join(block.format(i=i) for i in range(3)) + "".join(
        f"随后转向具体排查项 {j}：核对配置键 key_{j} 与测试断言 assertion_{j}。\n" for j in range(15)
    )
    assert not any(short_guard.feed("thinking", three_rounds[i : i + 20]) for i in range(0, len(three_rounds), 20))
    assert short_guard.finish("thinking") is False

    # 持续循环 12 轮：在流中确认截断（不拖到末尾）
    long_guard = DegenerationDetector()
    twelve_rounds = "".join(block.format(i=i) for i in range(12))
    trips = [long_guard.feed("thinking", twelve_rounds[i : i + 20]) for i in range(0, len(twelve_rounds), 20)]
    assert any(trips) is True
    assert trips.index(True) * 20 < len(twelve_rounds) - 200


def test_degeneration_guard_long_unique_thinking_with_old_new_code_pair_not_killed() -> None:
    """4 万字长思考 + 尾部 old/new 代码编辑对不因 CMS 桶饱和误杀（2026-12-02 2162ba501692）。"""
    import random  # noqa: PLC0415

    rng = random.Random(42)
    syl = [
        "ba", "ce", "di", "fo", "gu", "ha", "ji", "ko", "lu", "me",
        "ni", "po", "qu", "ra", "se", "tu", "va", "wo", "xi", "ya",
        "ze", "al", "en", "or", "in", "un", "ar", "er",
    ]
    vocab = list({"".join(rng.choice(syl) for _ in range(3)) for _ in range(6000)})
    long_prefix = " ".join(rng.choice(vocab) for _ in range(5200))
    code_edit_tail = (
        "\nEdit memory/tool.py:\nold:\n```python\n"
        'return create_success_result({"success": True, "limit": limit, "results": results or [], "count": len(results or [])})\n'
        "```\nnew:\n```python\n"
        'return create_success_result({"success": True, "results": results or [], "count": len(results or [])})\n'
        "```\nHmm — should I keep count? Next inspect delete_file host failure branch.\n"
    )
    text = long_prefix + code_edit_tail
    guard = DegenerationDetector()
    trips = [guard.feed("thinking", text[i : i + 200]) for i in range(0, len(text), 200)]

    assert not any(trips)
    assert guard.finish("thinking") is False


@pytest.mark.whitebox
def test_arbitrate_finish_exempt_and_confirm_reset_branches() -> None:
    """白盒：验证宽窗有效压缩比、finish 未确认复读豁免及恢复 clean 后确认计数复位。"""
    import random  # noqa: PLC0415
    from types import SimpleNamespace  # noqa: PLC0415

    import _llm_streaming  # noqa: PLC0415

    # 短文本有效压缩比为 0，超 600 字符正常文本有效压缩比 > 0.23
    assert _llm_streaming._effective_tail_zlib("short") == 0.0
    rng = random.Random(99)
    words = ["模块", "契约", "校验", "路径", "回调", "超时", "状态", "缓存", "边界", "测试", "配置", "异常"]
    varied_long = "".join(
        f"{i}:{rng.choice(words)}-{rng.choice(words)}({rng.randint(10, 999)}) " for i in range(120)
    )
    assert _llm_streaming._effective_tail_zlib(varied_long) > 0.23

    # finish 终判：压缩比落在 0.15..0.23（越过 entropy_exempt 线但未达 finish 硬拦线）且未确认 → 豁免
    medium_repeat = "".join(
        f"条目{i}: 参数 param_{i} 对应数值 val_{i * 17}。\n" for i in range(80)
    )
    ratio = _llm_streaming._effective_tail_zlib(medium_repeat)
    assert 0.15 <= ratio < 0.23
    guard = DegenerationDetector()
    guard._buffers["thinking"] = medium_repeat
    guard._seen["thinking"] = len(medium_repeat)
    fake_corrupt = SimpleNamespace(
        state="corrupt",
        p_corrupt=0.86,
        reasons=["repetition loop rate=0.60 zlib=0.20"],
        onset_char=100,
    )
    assert guard._arbitrate("thinking", fake_corrupt, from_finish=True) is False
    assert guard.suspect_channels()["thinking"].exempted is True

    # 确认态中途回到 clean 检查点（p_corrupt > 0）→ 确认计数归零
    guard._confirm_strikes["thinking"] = 1
    fake_clean = SimpleNamespace(state="clean", p_corrupt=0.2, reasons=[], onset_char=None)
    assert guard._arbitrate("thinking", fake_clean, from_finish=False) is False
    assert guard._confirm_strikes["thinking"] == 0

    # _preseed_engine 空重叠字符串走默认构造
    empty_seeded = _llm_streaming._preseed_engine("")
    assert empty_seeded.f.total_len == 0


@pytest.mark.whitebox
def test_simurg_run_exclude_patch_fails_fast_on_contract_drift() -> None:
    """白盒：上游排除集缺失/换类型时 fail-fast（拒绝静默降级回误杀态）。"""
    import _llm_streaming  # noqa: PLC0415 —— 白盒直探内部实现（共享根裸模块）
    from simurg import features as simurg_features  # noqa: PLC0415

    original = simurg_features._RUN_EXCLUDE
    try:
        simurg_features._RUN_EXCLUDE = None
        with pytest.raises(RuntimeError, match="_RUN_EXCLUDE"):
            _llm_streaming._extend_simurg_run_exclude()
    finally:
        simurg_features._RUN_EXCLUDE = original


def test_degeneration_guard_channels_are_independent() -> None:
    """正文与思考分通道独立计度：正文正常推进不会掩盖思考通道的退化。"""
    guard = DegenerationDetector()
    assert all(not guard.feed("text", f"不同的正文片段第{i}段。\n") for i in range(80))
    trips = [guard.feed("thinking", "🍦" * 10) for _ in range(60)]
    assert trips[-1] is True


def test_degeneration_detector_ignores_empty_feed() -> None:
    """空增量不参与判定（防御：adapter 不发空增量），不计字符。"""
    guard = DegenerationDetector()
    assert guard.feed("text", "") is False
    assert guard.seen("text") == 0


@pytest.mark.whitebox
def test_structural_ratio_empty_text_defensive_branch() -> None:
    """白盒：结构比空文本分支为 0（防御路径，公共面经单元导出不可达空串）。"""
    import _llm_streaming  # noqa: PLC0415 —— 白盒直探内部实现（共享根裸模块）

    assert _llm_streaming._structural_ratio("") == 0.0


@pytest.mark.parametrize("name", _fixture_names(), ids=lambda n: n[:14])
def test_real_incident_evidence_corpus_not_killed(name: str) -> None:
    """真实事故留证语料（2026-11-12 装机 12bb 误判现场 14 份 + 2026-11-16
    dev 同族枚举型误杀案 2 份）零误杀。

    出处 = 装机内核日志 kernel.log.2026-11-12 的「退化循环截断留证」块
    （旧守卫全部误杀；vetting 基线：simurg + 豁免仲裁 0/14）+ dev 内核日志
    kernel.log.2026-11-16 的同族留证块（ev15/ev16：5 万字级系统性枚举长思考
    被 sketch 累计计数器判杀，内容无逐字环）。文件名编码
    通道与原流总长（如 ev06_thinking_2358 = 思考通道、原流 2358 字符），
    正文为留证尾部原文。喂流 + finish 终判双口径均不得判退化。
    """
    names = _fixture_names()
    assert len(names) == 16, f"真实留证夹具应为 16 份，实际 {len(names)}"
    text = (_REP_FIXTURES / name).read_text(encoding="utf-8")
    assert len(text) >= 1000, f"夹具 {name} 内容异常（留证尾部应 ≥1000 字符）"

    guard = DegenerationDetector()
    trips = [guard.feed("thinking", text[i : i + 20]) for i in range(0, len(text), 20)]

    assert not any(trips), f"误杀真实留证 {name}（流中）"
    assert guard.finish("thinking") is False, f"误杀真实留证 {name}（finish 终判）"


def test_translator_repetition_evidence_carries_reasons_and_onset() -> None:
    """截断现场可取证：通道 + 字符数 + 尾部原文 + 判定原因 + 环起点（供给落日志方）。"""
    translator = StreamTranslator()
    accepted: list[str] = []

    for _ in range(80):
        if translator.stopped:
            break
        chunk = "🍦" * 10
        translator.translate(_thinking(chunk))
        accepted.append(chunk)

    evidence = translator.repetition_evidence(limit=200)

    assert translator.stop_reason == "repetition"
    assert evidence["channel"] == "thinking"
    assert evidence["chars"] == sum(len(c) for c in accepted)
    assert evidence["tail"] == "".join(accepted)[-200:]
    # 引擎自带可读判定原因 + 环起点（旧守卫自证缺口的修复面）
    assert evidence["reasons"], "corrupt 判定必须携带 reasons"
    assert isinstance(evidence["onset_char"], int)
    assert evidence["exempted"] is False


def test_translator_suspect_marks_without_killing() -> None:
    """suspect 态只标记不杀：流照常产出事件，suspect 通道留痕可查。"""
    t = StreamTranslator()
    text = "".join(
        f"让我梳理当前状态：\n\n时间：2026-11-09 09:{i:02d}:{i:02d} 周一早上。\n\n"
        "系统又推进了一轮（无新事件）。\n\n保持极简。\n\n（守候中）\n"
        for i in range(20)
    )
    emitted: list[tuple[str, dict[str, Any]]] = []
    for i in range(0, len(text), 20):
        if t.suspect and t.stopped:
            break
        emitted.extend((e.event, e.payload) for e in t.translate(_thinking(text[i : i + 20])))

    # suspect 先于 corrupt 出现（模板流 vetting 实证），且 suspect 态流未断
    assert t.suspect is True
    assert "thinking" in t.suspect_channels
    assert t.stopped is False or t.stop_channel == "thinking"


def test_translator_detector_injectable_and_ignores_empty_chunks() -> None:
    """检测器可注入（测试/调参口子）：注入实例被使用；空增量不参与判定。"""
    calls: list[tuple[str, str]] = []

    class _StubDetector:
        def feed(self, channel: str, text: str) -> bool:
            calls.append((channel, text))
            return bool(text) and text == "boom"

        def finish(self, channel: str) -> bool:
            return False

        def suspect_channels(self) -> dict[str, dict[str, Any]]:
            return {}

    t = StreamTranslator(degeneration_detector=_StubDetector())

    assert t.translate(_text("")) == []  # 空增量不喂检测器
    assert [(e.event, e.payload) for e in t.translate(_text("safe"))] == [
        ("block_start", {"index": 0, "block_type": "text"}),
        ("text_delta", {"index": 0, "text": "safe"}),
    ]
    assert calls == [("text", "safe")]
    events = [(e.event, e.payload) for e in t.translate(_text("boom"))]
    assert t.stopped is True
    assert events[-1][0] == "block_end"
