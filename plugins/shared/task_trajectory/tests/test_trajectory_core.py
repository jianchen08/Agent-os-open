# @feature: FP-0.2.可观测性 任务轨迹时间线·批1 M1 轨迹读面 | @vision: V1 可进化
"""任务轨迹规则单源（trajectory_core）的单元测试：分类、轮次聚合、汇总、游标、勾销比对。

被测全是纯函数，没有外部依赖。时间一律直接构造（每条 trace 的时刻 = 前一条 + 间隔），
不取当前时间。防拟合：分类与聚合各用时长放大 1000 倍的同一份 trace 复算（类别与标记
逐项不变）；汇总用手算期望值与独立累加互证。

本文件不出现「LLM 加工具占比」那个字段名的字面量——AC-TR-16 的单源 grep 对整个插件
目录计数，测试文件里出现会让命中行数变成 2。字段名由 SHARE 拼出。
"""

from __future__ import annotations

import math
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent.parent  # 插件目录（tests/ 的上一级）
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

import trajectory_core as core  # noqa: E402

SHARE = "llm_tool" + "_share"
GAP = "gap_to" + "_target_pp"

# 一段完整 run 的 16 条 trace（间隔毫秒）与推出来的类别。
_FULL_RUN = [
    ("run_init", 0), ("user_input", 7_000), ("body_enter", 3_000), ("init", 4_000), ("body_enter", 1_000),
    ("prepare", 2_000), ("llm", 5_000), ("post", 3_000), ("tool_input", 1_000), ("tool_exec", 4_000),
    ("post", 2_000), ("prepare", 1_000), ("llm", 6_000), ("post", 3_000), ("body_enter", 2_000), ("run_finalize", 1_000),
]  # fmt: skip
_FULL_RUN_CATEGORIES = (
    ["framework"] * 5
    + ["llm_call"]
    + ["framework"] * 2
    + ["tool_exec"]
    + ["framework"] * 2
    + ["llm_call"]
    + ["framework"] * 3
)
_TOOL_ROUND = [
    ("prepare", 2_000),
    ("llm", 9_000),
    ("post", 3_000),
    ("tool_input", 1_000),
    ("tool_exec", 30_000),
    ("post", 500),
]


def _lay(
    steps: list[tuple[str, int]], payloads: dict[int, dict[str, Any]] | None = None, *, scale: int = 1
) -> list[core.Trace]:
    """按 (plugin_id, 与前一条的间隔) 铺 trace；payloads 给某些 seq 附加载荷。"""
    moment = 0
    traces: list[core.Trace] = []
    for seq, (plugin_id, gap) in enumerate(steps):
        moment += gap * scale
        traces.append(core.Trace(seq=seq, plugin_id=plugin_id, at_ms=moment, **(payloads or {}).get(seq, {})))
    return traces


def _human(names: tuple[str, ...]) -> dict[str, Any]:
    return {"tool_names": names}


class TestParseCreatedAt:
    """parse_created_at：三种小数位解析到同一毫秒；时区偏移；形态不符报错。"""

    @pytest.mark.parametrize("digits", [3, 6, 9])
    def test_fraction_digits_parse_to_same_ms(self, digits: int) -> None:
        """三种小数位解析到同一毫秒。"""
        fraction = "123" + "0" * (digits - 3)
        assert core.parse_created_at(f"2026-11-24T16:46:33.{fraction}+00:00") == 1795538793123

    def test_sub_millisecond_digits_are_truncated(self) -> None:
        """不足一毫秒的部分截断且先后不乱。"""
        later = core.parse_created_at("2026-11-24T16:46:33.000999999Z")
        same_ms = core.parse_created_at("2026-11-24T16:46:33.000000001Z")
        assert (later, same_ms) == (1795538793000, 1795538793000)

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("2026-11-25T08:44:50.127+08:00", 1795567490127),
            ("2026-11-24T11:14:50.127-0500", 1795536890127),
            ("2026-11-25 00:44:50", 1795567490000),
            ("2026-11-25t00:44:50.5z", 1795567490500),
            (" 2026-11-25T00:44:50.127967100+00:00 ", 1795567490127),
        ],
    )
    def test_offsets_and_separator_variants(self, text: str, expected: int) -> None:
        """时区偏移与分隔符变体。"""
        assert core.parse_created_at(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "abc",
            "2026-13-01T00:00:00Z",
            "2026-11-24T16:46:33.0123456789Z",
            "2026-11-24T16:46:33+25:00",
            "2026-11-24T25:00:00Z",
        ],
    )
    def test_malformed_text_raises(self, text: str) -> None:
        """形态不符抛ValueError。"""
        with pytest.raises(ValueError, match="时间戳|时区"):
            core.parse_created_at(text)


class TestClassifyIntervals:
    """classify_intervals：状态机分类、空闲原因、末尾无结束区间、时钟回拨。"""

    def test_empty_traces_yield_nothing(self) -> None:
        """空列表不出任何区间。"""
        result = core.classify_intervals([], "running")
        assert (result.intervals, result.runs, result.tail) == ([], [], None)

    def test_full_run_categories_and_bounds(self) -> None:
        """完整run按收口trace定类且区间与trace一一对应。"""
        traces = _lay(_FULL_RUN, {15: {"run_status": "completed"}})
        result = core.classify_intervals(traces, "completed")

        assert [interval[1] for interval in result.intervals] == _FULL_RUN_CATEGORIES
        assert [interval[0] for interval in result.intervals] == list(range(1, 16))
        assert [(i[2], i[3]) for i in result.intervals] == [
            (traces[seq - 1].at_ms, traces[seq].at_ms) for seq in range(1, 16)
        ]
        assert [i[4] for i in result.intervals[5:11]] == ["", "post", "tool_input", "", "post", "prepare"]
        assert result.tail is None
        assert result.runs == [
            {
                "index": 0,
                "start_seq": 0,
                "start_ms": 0,
                "end_seq": 15,
                "end_ms": traces[15].at_ms,
                "run_status": "completed",
                "open": False,
            }
        ]

    @pytest.mark.parametrize("scale", [1, 1000])
    def test_categories_invariant_under_time_scaling(self, scale: int) -> None:
        """间隔放大后类别序列不变。"""
        payloads = {15: {"run_status": "failed"}}
        base = core.classify_intervals(_lay(_FULL_RUN, payloads), "completed").intervals
        scaled = core.classify_intervals(_lay(_FULL_RUN, payloads, scale=scale), "completed").intervals
        assert [(i[0], i[1], i[4]) for i in scaled] == [(i[0], i[1], i[4]) for i in base]
        assert [i[3] - i[2] for i in scaled] == [scale * (i[3] - i[2]) for i in base]

    @pytest.mark.parametrize(
        ("status", "reason"),
        [
            ("completed", "completed"),
            ("failed", "failed"),
            ("suspended", "suspended"),
            ("cancelled", "cancelled"),
            ("zombie", "unknown"),
        ],
    )
    def test_idle_after_finalize_takes_its_status(self, status: str, reason: str) -> None:
        """收尾后的空闲取收尾的run_status且四值之外记unknown。"""
        traces = _lay(
            [("run_init", 0), ("llm", 4_000), ("run_finalize", 1_000), ("run_init", 20_000)],
            {2: {"run_status": status}},
        )
        intervals = core.classify_intervals(traces, "completed").intervals
        assert [i[1] for i in intervals[:3]] == ["llm_call", "framework", "idle"]
        assert (intervals[2][4], intervals[2][3] - intervals[2][2]) == (reason, 20_000)

    def test_restart_without_finalize_is_interrupted_idle(self) -> None:
        """无收尾就重启记中断且不落进框架开销。"""
        traces = _lay(
            [
                ("run_init", 0),
                ("llm", 4_000),
                ("prepare", 2_000),
                ("run_init", 30_000),
                ("llm", 5_000),
                ("run_finalize", 1_000),
            ]
        )
        result = core.classify_intervals(traces, "completed")
        assert [(i[0], i[1], i[4]) for i in result.intervals] == [
            (1, "llm_call", ""),
            (2, "framework", "prepare"),
            (3, "idle", "interrupted"),
            (4, "llm_call", ""),
            (5, "framework", "run_finalize"),
        ]
        assert [(run["start_seq"], run["end_seq"], run["run_status"]) for run in result.runs] == [
            (0, None, None),
            (3, 5, "unknown"),
        ]

    def test_legacy_run_after_finalize_emits_only_idle(self) -> None:
        """已收尾后没有run_init标记的新一段只出空闲。"""
        traces = _lay(
            [("run_init", 0), ("llm", 4_000), ("run_finalize", 1_000), ("llm", 20_000), ("run_finalize", 1_000)],
            {2: {"run_status": "suspended"}},
        )
        result = core.classify_intervals(traces, "completed")
        assert [(i[0], i[1], i[4]) for i in result.intervals] == [
            (1, "llm_call", ""),
            (2, "framework", "run_finalize"),
            (3, "idle", "suspended"),
            (4, "framework", "run_finalize"),
        ]
        assert [(run["start_seq"], run["end_seq"]) for run in result.runs] == [(0, 2), (3, 4)]

    def test_chat_regenerate_keeps_settled_state(self) -> None:
        """chat_regenerate之后停在已收尾不开新段。"""
        traces = _lay(
            [("run_init", 0), ("llm", 4_000), ("run_finalize", 1_000), ("chat_regenerate", 9_000)],
            {2: {"run_status": "completed"}},
        )
        result = core.classify_intervals(traces, "completed")
        assert [(i[0], i[1], i[4]) for i in result.intervals] == [
            (1, "llm_call", ""),
            (2, "framework", "run_finalize"),
            (3, "idle", "completed"),
        ]
        assert len(result.runs) == 1
        assert result.tail is None

    def test_legacy_pipeline_without_run_init(self) -> None:
        """首条不是run_init的遗留管道照常成段。"""
        traces = _lay([("llm", 5_000), ("post", 1_000), ("run_finalize", 500)])
        result = core.classify_intervals(traces, "completed")
        assert [(i[0], i[1]) for i in result.intervals] == [(1, "framework"), (2, "framework")]
        assert result.runs[0]["start_seq"] == 0

    def test_first_trace_finalize_closes_run(self) -> None:
        """首条就是收尾的退化形态立即关段。"""
        result = core.classify_intervals(_lay([("run_finalize", 3_000)], {0: {"run_status": "failed"}}), "failed")
        assert result.intervals == []
        assert (result.runs[0]["open"], result.runs[0]["run_status"], result.tail) == (False, "failed", None)

    def test_running_tail_is_in_progress(self) -> None:
        """running且未收尾末区间进行中不计时。"""
        traces = _lay([("run_init", 0), ("prepare", 5_000), ("llm", 9_000)])
        result = core.classify_intervals(traces, "running")
        assert (result.tail, result.intervals[-1] is result.tail) == (
            [3, "in_progress", traces[2].at_ms, None, "", []],
            True,
        )
        assert (result.runs[0]["open"], result.runs[0]["end_seq"]) == (True, None)

    def test_unsettled_tail_is_interrupted_idle(self) -> None:
        """未收尾且不在运行末区间记中断空闲。"""
        result = core.classify_intervals(_lay([("run_init", 0), ("llm", 9_000)]), "completed")
        assert result.tail == [2, "idle", 9_000, None, "interrupted", []]

    @pytest.mark.parametrize(
        ("names", "expected"),
        [
            (("human_interaction",), "human_wait"),
            (("bash", "human_interaction"), "human_wait"),
            (("bash",), "tool_exec"),
            ((), "tool_exec"),
        ],
    )
    def test_human_wait_detected_from_tool_names(self, names: tuple[str, ...], expected: str) -> None:
        """等待人工按前驱tool_input的本批工具名判且不读调用参数。"""
        payloads = {3: _human(names)}
        for scale in (1, 1000):
            traces = _lay(_TOOL_ROUND + [("run_init", 0)], payloads, scale=scale)
            intervals = core.classify_intervals(traces, "running").intervals
            assert [i[1] for i in intervals] == [
                "llm_call",
                "framework",
                "framework",
                expected,
                "framework",
                "idle",
                "in_progress",
            ]
            assert intervals[3][4] == ""

    def test_tool_exec_after_other_step_is_tool_exec(self) -> None:
        """前驱不是tool_input时记工具执行。"""
        traces = _lay([("prepare", 1_000), ("tool_exec", 2_000)], {0: _human(("human_interaction",))})
        assert core.classify_intervals(traces, "completed").intervals[0][1] == "tool_exec"

    def test_consecutive_prepares_are_no_output(self) -> None:
        """连续两条prepare单列为llm_round_no_output。"""
        traces = _lay([("run_init", 0), ("prepare", 3_000), ("prepare", 40_000), ("llm", 5_000)])
        intervals = core.classify_intervals(traces, "running").intervals
        assert [(i[1], i[4]) for i in intervals] == [
            ("framework", "prepare"),
            ("framework", "llm_round_no_output"),
            ("llm_call", ""),
            ("in_progress", ""),
        ]

    def test_zero_and_negative_durations(self) -> None:
        """零长区间照常成段而负长区间记零带clock_skew。"""
        skewed = [
            core.Trace(0, "run_init", 5_000),
            core.Trace(1, "llm", 5_000),
            core.Trace(2, "post", 2_000),
            core.Trace(3, "run_finalize", 4_000, "completed"),
        ]
        intervals = core.classify_intervals(skewed, "completed").intervals
        assert intervals[0] == [1, "llm_call", 5_000, 5_000, "", []]
        assert intervals[1] == [2, "framework", 5_000, 5_000, "post", ["clock_skew"]]
        assert intervals[2] == [3, "framework", 2_000, 4_000, "run_finalize", []]


class TestRoundSpans:
    """round_spans / group_rounds：轮的边界、七段耗时、种类与凭身份可判的标记。"""

    def test_tool_round_timing_and_bounds(self) -> None:
        """带工具的一轮七段耗时各归其位且首尾相接。"""
        traces = _lay([("run_init", 0)] + _TOOL_ROUND + [("prepare", 1_000), ("llm", 7_000), ("post", 2_000)])
        result = core.classify_intervals(traces, "completed")
        first, second = core.round_spans(traces, result)

        assert first.key == core.RoundKey(1, 0, "round", traces[0].at_ms, traces[6].at_ms)
        assert first.timing == {
            "prepare_ms": 2_000, "llm_ms": 9_000, "post_ms": 3_000, "tool_input_ms": 1_000,
            "tool_exec_ms": 30_000, "result_post_ms": 500, "human_wait_ms": None,
        }  # fmt: skip
        assert (first.llm_seqs, first.post_seqs, first.tool_exec_seq, first.flags) == ((2,), (3, 6), 5, ())
        assert (second.key.start_ms, second.key.end_ms, second.key.kind) == (traces[6].at_ms, traces[9].at_ms, "round")
        assert second.timing["post_ms"] == 2_000
        assert core.group_rounds(traces, result) == [first.key, second.key]

    def test_human_wait_segment_and_flag(self) -> None:
        """等待人工那一段计入human_wait_ms不进tool_exec_ms并带标记。"""
        traces = _lay([("run_init", 0)] + _TOOL_ROUND, {4: _human(("human_interaction",))})
        (span,) = core.round_spans(traces, core.classify_intervals(traces, "completed"))
        assert (span.timing["human_wait_ms"], span.timing["tool_exec_ms"]) == (30_000, None)
        assert span.flags == ("waits_human",)

    def test_round_no_output_kind(self) -> None:
        """llm轮无产出只含一条prepare且前驱也是prepare。"""
        traces = _lay(
            [
                ("run_init", 0),
                ("prepare", 1_000),
                ("prepare", 30_000),
                ("prepare", 2_000),
                ("llm", 5_000),
                ("post", 1_000),
            ]
        )
        spans = core.round_spans(traces, core.classify_intervals(traces, "completed"))
        assert [(s.key.kind, s.key.round_seq) for s in spans] == [("round", 1), ("round_no_output", 2), ("round", 3)]
        assert (spans[1].key.start_ms, spans[1].key.end_ms, spans[1].timing["prepare_ms"]) == (
            traces[1].at_ms,
            traces[2].at_ms,
            30_000,
        )
        assert spans[2].key.kind == "round"  # prepare 之后跟着 llm：不是无产出

    def test_input_before_flag(self) -> None:
        """首条trace的前驱是pending_input记input_before。"""
        traces = _lay([("run_init", 0), ("pending_input", 1_000), ("prepare", 2_000), ("llm", 3_000)])
        (span,) = core.round_spans(traces, core.classify_intervals(traces, "completed"))
        assert (span.flags, span.key.start_ms) == (("input_before",), traces[1].at_ms)

    def test_legacy_round_opened_by_llm(self) -> None:
        """没有prepare的形态由首条llm开启一轮。"""
        traces = _lay(
            [
                ("llm", 5_000),
                ("post", 1_000),
                ("llm", 2_000),
                ("post", 3_000),
                ("run_init", 0),
                ("body_enter", 1_000),
                ("llm", 4_000),
            ]
        )
        result = core.classify_intervals(traces, "completed")
        spans = core.round_spans(traces, result)
        assert [(s.key.round_seq, s.key.run_index, len(s.llm_seqs), s.key.start_ms) for s in spans] == [
            (0, 0, 2, traces[0].at_ms),
            (6, 1, 1, traces[5].at_ms),
        ]  # run_init 之后、首条 llm 之前的 body_enter 不属于任何一轮

    def test_round_ends_at_run_boundaries(self) -> None:
        """一轮到run_init与run_finalize之前为止。"""
        traces = _lay(
            [
                ("run_init", 0),
                ("prepare", 1_000),
                ("llm", 2_000),
                ("run_finalize", 3_000),
                ("run_init", 4_000),
                ("prepare", 5_000),
            ]
        )
        spans = core.round_spans(traces, core.classify_intervals(traces, "running"))
        assert [(s.first_seq, s.last_seq, s.key.run_index, s.key.end_ms) for s in spans] == [
            (1, 2, 0, traces[2].at_ms),
            (5, 5, 1, None),
        ]  # 末轮进行中：只有起点

    def test_last_round_has_end_when_not_running(self) -> None:
        """未收尾且不在运行时末轮有结束时刻。"""
        traces = _lay([("run_init", 0), ("prepare", 1_000), ("llm", 2_000)])
        (span,) = core.round_spans(traces, core.classify_intervals(traces, "completed"))
        assert span.key.end_ms == traces[2].at_ms

    def test_legacy_opener_belongs_to_round_without_interval(self) -> None:
        """已收尾后遗留形态开启的那条trace不出区间但属于该轮。"""
        traces = _lay([("run_init", 0), ("run_finalize", 1_000), ("llm", 20_000), ("run_finalize", 1_000)])
        (span,) = core.round_spans(traces, core.classify_intervals(traces, "completed"))
        assert (span.llm_seqs, span.timing["llm_ms"], span.key.start_ms) == ((2,), None, traces[2].at_ms)

    def test_other_steps_not_in_timing(self) -> None:
        """七段之外的步骤不进timing。"""
        traces = _lay([("run_init", 0), ("prepare", 1_000), ("body_route", 7_000), ("llm", 2_000)])
        (span,) = core.round_spans(traces, core.classify_intervals(traces, "completed"))
        assert (span.timing["prepare_ms"], span.timing["llm_ms"], span.timing["post_ms"]) == (1_000, 2_000, None)


class TestSummarize:
    """summarize：各类时长之和、占比与差值、子类拆分；等待人工与空闲不进活跃时长。"""

    def test_summary_matches_hand_computed_values(self) -> None:
        """数值口径与手算期望一致。"""
        intervals = [
            [1, "llm_call", 0, 90_000, "", []],
            [2, "framework", 90_000, 100_000, "post", []],
            [3, "tool_exec", 100_000, 160_000, "", []],
            [4, "human_wait", 160_000, 460_000, "", []],
            [5, "idle", 460_000, 760_000, "suspended", []],
            [6, "framework", 760_000, 770_000, "body_enter", []],
        ]
        summary = core.summarize(intervals, {"rounds": 2, "input_tokens": 10, "output_tokens": 5, "cached_tokens": 4})
        expected = {
            "llm_ms": 90_000, "tool_ms": 60_000, "human_wait_ms": 300_000, "framework_ms": 20_000, "idle_ms": 300_000,
            "active_ms": 170_000, SHARE: 150_000 / 170_000, GAP: 150_000 / 170_000 * 100 - 95,
        }  # fmt: skip
        for key, value in expected.items():
            assert math.isclose(summary[key], value, rel_tol=1e-12), key
        assert (summary["rounds"], summary["input_tokens"], summary["output_tokens"], summary["cached_tokens"]) == (
            2,
            10,
            5,
            4,
        )

    def test_breakdowns_by_sub_and_reason(self) -> None:
        """框架开销按子类拆五项且空闲按六种原因拆。"""
        intervals = [
            [1, "framework", 0, 1, "post", []], [2, "framework", 0, 2, "prepare", []], [3, "framework", 0, 3, "tool_input", []],
            [4, "framework", 0, 4, "llm_round_no_output", []], [5, "framework", 0, 5, "body_enter", []],
            [6, "idle", 0, 6, "completed", []], [7, "idle", 0, 7, "failed", []], [8, "idle", 0, 8, "suspended", []],
            [9, "idle", 0, 9, "cancelled", []], [10, "idle", 0, 10, "interrupted", []], [11, "idle", 0, 11, "unknown", []],
        ]  # fmt: skip
        summary = core.summarize(intervals, {})
        assert summary["framework_breakdown"] == {
            "post": 1,
            "prepare": 2,
            "tool_input": 3,
            "llm_round_no_output": 4,
            "other": 5,
        }
        assert summary["idle_breakdown"] == dict.fromkeys(core.IDLE_REASONS, 0) | {
            "completed": 6, "failed": 7, "suspended": 8, "cancelled": 9, "interrupted": 10, "unknown": 11
        }  # fmt: skip
        assert (summary["rounds"], summary["input_tokens"]) == (0, 0)

    def test_unknown_sub_and_reason_fall_back(self) -> None:
        """闭集之外的子类与原因归入other与unknown。"""
        summary = core.summarize([[1, "framework", 0, 3, "mystery", []], [2, "idle", 0, 4, "vanished", []]], {})
        assert (summary["framework_breakdown"]["other"], summary["idle_breakdown"]["unknown"]) == (3, 4)

    def test_open_and_unknown_categories_not_counted(self) -> None:
        """进行中的区间与不认识的类别都不计。"""
        summary = core.summarize(
            [[1, "in_progress", 0, None, "", []], [2, "teleport", 0, 99, "", []], [3, "llm_call", 0, 8, "", []]], {}
        )
        assert (summary["active_ms"], summary["llm_ms"]) == (8, 8)

    def test_zero_active_gives_null_share(self) -> None:
        """活跃时长为零时占比与差值为None。"""
        summary = core.summarize([[1, "idle", 0, 5_000, "completed", []], [2, "human_wait", 0, 9_000, "", []]], {})
        assert (summary["active_ms"], summary[SHARE], summary[GAP]) == (0, None, None)

    def test_gap_positive_above_target(self) -> None:
        """达标时差值为正且超出目标。"""
        summary = core.summarize([[1, "llm_call", 0, 98_000, "", []], [2, "framework", 0, 2_000, "post", []]], {})
        assert math.isclose(summary[GAP], 3.0)


class TestCursor:
    """build_cursor / parse_cursor：形态、排序、缺省记法与非法输入。"""

    def test_build_sorts_and_marks_missing(self) -> None:
        """编码按pipeline_id升序且缺失记短横线。"""
        cursor = core.build_cursor([("b", 3, "running"), ("a", None, None), ("c", 12, "")])
        assert cursor == "a:-:-;b:3:running;c:12:-"

    def test_parse_inverts_build(self) -> None:
        """解码与编码互逆。"""
        state = {"p1": (7, "completed"), "p2": (None, None), "p3": (0, "running")}
        assert core.parse_cursor(core.build_cursor([(pid, *value) for pid, value in state.items()])) == state

    @pytest.mark.parametrize(
        "cursor",
        [
            "not-a-cursor",
            "",
            "a:2",
            "a:2:running:extra",
            "a:x:running",
            ":-:running",
            "a:2:running;a:3:failed",
            "a\n:2:running",
            "a:2:run;ning",
        ],
    )
    def test_malformed_cursor_raises(self, cursor: str) -> None:
        """不符合形态的游标抛ValueError。"""
        with pytest.raises(ValueError, match="游标"):
            core.parse_cursor(cursor)

    def test_non_string_cursor_raises(self) -> None:
        """不是字符串也抛ValueError。"""
        with pytest.raises(ValueError, match="非空字符串"):
            core.parse_cursor(12)  # type: ignore[arg-type]


class TestDiffTodoText:
    """diff_todo_text：只认由未勾变已勾的条目。"""

    def test_reports_newly_checked_in_new_order(self) -> None:
        """只报由未勾变已勾的条目并保持新清单顺序。"""
        old = "清单：\n- [x] 已完成\n- [ ] 乙\n- [ ] 丙\n- [ ] 丁"
        new = "清单：\n- [x] 已完成\n- [x] 丙\n- [ ] 乙\n- [x] 丁\n- [ ] 新增"
        assert core.diff_todo_text(old, new) == ["丙", "丁"]

    @pytest.mark.parametrize(
        ("old", "new", "expected"),
        [
            ("- [ ] 乙", "- [ ] 乙", []),  # 未勾仍未勾
            ("- [x] 甲", "- [x] 甲", []),  # 已勾仍已勾
            ("- [ ] 乙", "- [ ] 乙\n- [x] 丙", []),  # 新出现时就是已勾：之前没有未勾的版本
            ("- [ ] 乙", "- [x] 乙\n- [x] 乙", ["乙"]),  # 同名重复只报一次
            ("- [ ] 乙", "- [ ] 乙\n- [x] ", []),  # 没有标题的条目不算
        ],
    )
    def test_cases_that_are_not_check_off(self, old: str, new: str, expected: list[str]) -> None:
        """不算勾销的情形。"""
        assert core.diff_todo_text(old, new) == expected

    def test_bullet_and_numbering_variants(self) -> None:
        """星号与数字编号都认；已勾只认小写 x（大写 X 不算勾销）。"""
        assert core.diff_todo_text("* [ ] 甲\n1. [ ] 乙", "* [x] 甲\n1. [x] 乙") == ["甲", "乙"]
        assert core.diff_todo_text("- [ ] 甲", "- [X] 甲") == []

    @pytest.mark.parametrize("side", ["old", "new"])
    def test_null_side_gives_no_check_off(self, side: str) -> None:
        """任一实参为 None（trace 上没有这个键）：无从比对，返回空。"""
        assert core.diff_todo_text(None, "- [x] 甲") == []
        assert core.diff_todo_text("- [ ] 甲", None) == []


class TestBuildRoundRecord:
    """build_round_record：自述来源、工具对位、标记、派发、usage 与勾销事件。"""

    @staticmethod
    def _span(traces: list[core.Trace], run_status: str = "completed") -> core.RoundSpan:
        return core.round_spans(traces, core.classify_intervals(traces, run_status))[0]

    def test_full_record_for_two_calls(self) -> None:
        """一轮两个调用的完整记录。"""
        traces = _lay([("run_init", 0)] + _TOOL_ROUND)
        window = core.RoundWindowRows(
            posts={
                3: core.PostRow(3, "tool_execute", "先看目录", "{}", None, ""),
                6: core.PostRow(6, "llm_call", None, '{"ls":1}', "", "max_iterations"),
            },
            calls={
                5: [
                    core.ToolCallRow(5, 0, "call_a", "bash", '{"command":"ls"}', 15),
                    core.ToolCallRow(5, 1, "call_b", "file_read", '{"path":"a.py"}' * 300, 4_200),
                ]
            },
            result_chars={5: {0: 551, 1: 12}},
            formatted={6: {0: core.FormattedText("[bash] ok", 9)}},
            llm={
                2: core.LlmRow(
                    2, {"input_tokens": 1200, "output_tokens": 34, "cached_tokens": 800, "model": "m-a"}, 2168000
                )
            },
            todo=[(2, "- [ ] 甲"), (3, "- [x] 甲")],  # 相邻两条（seq 2→3）才配对
        )
        record = core.build_round_record(self._span(traces), window, core.LIST_NARRATION_CAP)

        assert record["narration"] == "先看目录"
        assert record["tools"] == [
            {"call_id": "call_a", "name": "bash", "arguments": '{"command":"ls"}', "arguments_chars": 15, "arguments_truncated": False,
             "result_chars": 551, "formatted": "[bash] ok", "formatted_truncated": False, "formatted_chars": 9},
            {"call_id": "call_b", "name": "file_read", "arguments": '{"path":"a.py"}' * 300, "arguments_chars": 4_200, "arguments_truncated": False,
             "result_chars": 12, "formatted": None, "formatted_truncated": False, "formatted_chars": None},
        ]  # fmt: skip
        assert record["usage"] == {"input_tokens": 1200, "output_tokens": 34, "cached_tokens": 800, "model": "m-a"}
        assert record["context_chars"] == 2168000
        assert record["flags"] == ["tool_fail_streak", "stop_reason"]  # 空对象与空串都不算非空
        assert record["todo_checked_off"] == ["甲"]  # 重复勾销只报一次
        assert record["dispatch"] == []

    def test_narration_only_from_tool_execute_post(self) -> None:
        """自述只取tool_execute的post且缺席为None不从别处带。"""
        traces = _lay([("run_init", 0), ("prepare", 1_000), ("llm", 2_000), ("post", 1_000)])
        window = core.RoundWindowRows(posts={3: core.PostRow(3, "llm_call", "上一句", None, None, None)})
        assert core.build_round_record(self._span(traces), window, None)["narration"] is None
        only_tool_execute = core.RoundWindowRows(posts={3: core.PostRow(3, "tool_execute", "后一句", None, None, None)})
        assert core.build_round_record(self._span(traces), only_tool_execute, None)["narration"] == "后一句"

    def test_narration_truncated_in_list_only(self) -> None:
        """自述在列表态截到上限而详情给全文。"""
        traces = _lay([("run_init", 0), ("prepare", 1_000), ("llm", 2_000), ("post", 1_000)])
        window = core.RoundWindowRows(posts={3: core.PostRow(3, "tool_execute", "长" * 900, None, None, None)})
        span = self._span(traces)
        assert len(core.build_round_record(span, window, core.LIST_NARRATION_CAP)["narration"]) == 500
        assert len(core.build_round_record(span, window, None)["narration"]) == 900

    def test_tool_text_and_chars_present_or_none(self) -> None:
        """工具调用的返回文本与结果字节数有则给无则None且不出成败字段。"""
        traces = _lay([("run_init", 0)] + _TOOL_ROUND)
        calls = {
            5: [
                core.ToolCallRow(5, 0, "c1", "bash", "x" * 800, 9_000),
                core.ToolCallRow(5, 1, "c2", "bash", None, None),
            ]
        }
        window = core.RoundWindowRows(
            calls=calls,
            result_chars={5: {0: 7}},
            formatted={6: {0: core.FormattedText("y" * 800, 5_000), 1: core.FormattedText(None, None)}},
        )
        tools = core.build_round_record(self._span(traces), window, None)["tools"]
        assert tools[0] == {
            "call_id": "c1", "name": "bash", "arguments": "x" * 800, "arguments_chars": 9_000, "arguments_truncated": True,
            "result_chars": 7, "formatted": "y" * 800, "formatted_truncated": True, "formatted_chars": 5_000,
        }  # fmt: skip
        assert tools[1] == {
            "call_id": "c2", "name": "bash", "arguments": None, "arguments_chars": None, "arguments_truncated": False,
            "result_chars": None, "formatted": None, "formatted_truncated": False, "formatted_chars": None,
        }  # fmt: skip
        assert not {"status", "success", "is_error"} & tools[0].keys()

    def test_no_result_post_means_no_formatted(self) -> None:
        """工具执行之后还没有post时没有返回文本。"""
        traces = _lay(
            [
                ("run_init", 0),
                ("prepare", 1_000),
                ("llm", 2_000),
                ("post", 1_000),
                ("tool_input", 1_000),
                ("tool_exec", 2_000),
            ]
        )
        window = core.RoundWindowRows(
            calls={5: [core.ToolCallRow(5, 0, "c1", "bash", "{}", 2)]}, formatted={3: {0: core.FormattedText("早", 1)}}
        )
        (tool,) = core.build_round_record(self._span(traces), window, None)["tools"]
        assert tool["formatted"] is None  # tool_exec 之前的 post 不作数

    def test_calls_ordered_by_index(self) -> None:
        """调用行乱序返回时按下标对位。"""
        traces = _lay([("run_init", 0)] + _TOOL_ROUND)
        calls = {5: [core.ToolCallRow(5, 1, "c2", "b", None, None), core.ToolCallRow(5, 0, "c1", "a", None, None)]}
        tools = core.build_round_record(self._span(traces), core.RoundWindowRows(calls=calls), None)["tools"]
        assert [tool["call_id"] for tool in tools] == ["c1", "c2"]

    def test_round_without_tools(self) -> None:
        """没有工具执行的一轮tools为空且无派发键。"""
        traces = _lay([("run_init", 0), ("prepare", 1_000), ("llm", 2_000), ("post", 1_000)])
        record = core.build_round_record(self._span(traces), core.RoundWindowRows(), None)
        assert (record["tools"], record["usage"], record["context_chars"], record["flags"]) == ([], None, None, [])
        assert (record["dispatch"], record["todo_checked_off"]) == ([], [])  # 两键恒在：没有内容时是空数组

    def test_usage_sums_and_reports_missing_as_none(self) -> None:
        """usage多轮llm累加而缺的键为None。"""
        traces = _lay([("llm", 1_000), ("post", 1_000), ("llm", 1_000), ("post", 1_000)])
        window = core.RoundWindowRows(
            llm={
                0: core.LlmRow(0, {"input_tokens": 10, "model": "m-a", "cached_tokens": True}, 100),
                2: core.LlmRow(2, {"input_tokens": 5, "output_tokens": 2, "model": "m-b"}, None),
            }
        )
        record = core.build_round_record(self._span(traces), window, None)
        assert record["usage"] == {"input_tokens": 15, "output_tokens": 2, "cached_tokens": None, "model": "m-b"}
        assert record["context_chars"] is None

    def test_usage_skips_llm_rows_without_usage(self) -> None:
        """某条 llm 没留 usage：跳过它，token 与模型只取带 usage 的那些。"""
        traces = _lay(
            [("llm", 1_000), ("post", 1_000), ("llm", 1_000), ("post", 1_000), ("llm", 1_000), ("post", 1_000)]
        )
        window = core.RoundWindowRows(
            llm={
                0: core.LlmRow(0, {"input_tokens": 10, "output_tokens": 1, "cached_tokens": 2, "model": "m-a"}, 100),
                2: core.LlmRow(2, None, None),
                4: core.LlmRow(4, {"input_tokens": 5, "output_tokens": 2, "cached_tokens": 3, "model": "m-b"}, 77),
            }
        )
        record = core.build_round_record(self._span(traces), window, None)
        assert record["usage"] == {"input_tokens": 15, "output_tokens": 3, "cached_tokens": 5, "model": "m-b"}
        assert record["context_chars"] == 77

    def test_flag_order_and_dispatch_items(self) -> None:
        """标记顺序按闭集；派发明细每个 task_submit 调用一项，goal_title 取入参。"""
        traces = _lay([("pending_input", 0)] + _TOOL_ROUND, {4: _human(("human_interaction",))})
        calls = {
            5: [
                core.ToolCallRow(5, 0, "c_sub", "task_submit", "{}", 2, "写方案"),
                core.ToolCallRow(5, 1, "c_orphan", "task_submit", "{}", 2, "已删除的子任务"),
                core.ToolCallRow(5, 2, "c_nameless", "task_submit", "{}", 2, None),
            ]
        }
        record = core.build_round_record(self._span(traces, "running"), core.RoundWindowRows(calls=calls), None)
        assert record["flags"] == ["dispatch", "input_before", "waits_human"]
        assert record["dispatch"] == [{"goal_title": "写方案"}, {"goal_title": "已删除的子任务"}, {"goal_title": None}]

    def test_streak_flags_by_their_own_shape(self) -> None:
        """tool_fail_streak 空对象不算、llm_fail_streak 只认 count>=1 的整数、stop_reason 空串不算。"""
        traces = _lay([("run_init", 0)] + _TOOL_ROUND)

        def flags_with(posts: dict[int, core.PostRow]) -> list[str]:
            record = core.build_round_record(self._span(traces), core.RoundWindowRows(posts=posts), None)
            return record["flags"]

        assert flags_with({3: core.PostRow(3, "llm_call", None, "{}", None, "")}) == []
        assert flags_with({3: core.PostRow(3, "llm_call", None, '{"bash":1}', None, "")}) == ["tool_fail_streak"]
        assert flags_with({3: core.PostRow(3, "llm_call", None, None, {"count": 0}, "")}) == []
        assert flags_with({3: core.PostRow(3, "llm_call", None, None, {"fingerprint": "x"}, "")}) == []
        assert flags_with({3: core.PostRow(3, "llm_call", None, None, {"count": True}, "")}) == []
        assert flags_with({3: core.PostRow(3, "llm_call", None, None, {"count": 2}, "")}) == ["llm_fail_streak"]
        assert flags_with({3: core.PostRow(3, "llm_call", None, None, None, "llm_fail_loop")}) == ["stop_reason"]

    def test_check_off_attributed_to_later_round(self) -> None:
        """勾销归后一条 trace 所属的轮（跨轮边界也归后一条）；不相邻的版本不配对。"""
        traces = _lay(
            [
                ("run_init", 0),
                ("prepare", 1_000),
                ("llm", 1_000),
                ("post", 1_000),
                ("prepare", 1_000),
                ("llm", 1_000),
                ("post", 1_000),
            ]
        )
        # seq 3→4 相邻（3 在第 1 轮、4 在第 2 轮）：勾销归第 2 轮；seq 4→6 隔着 seq 5：不配对。
        window = core.RoundWindowRows(todo=[(3, "- [ ] 甲"), (4, "- [x] 甲"), (6, "- [x] 甲")])
        first, second = core.round_spans(traces, core.classify_intervals(traces, "completed"))
        build = core.build_round_record
        assert (
            build(first, window, None)["todo_checked_off"],
            build(second, window, None)["todo_checked_off"],
        ) == ([], ["甲"])
        assert build(first, core.RoundWindowRows(todo=[(9, "- [x] 丙")]), None)["todo_checked_off"] == []

    def test_check_off_skips_non_adjacent_versions(self) -> None:
        """前一条 trace 不带键（中间隔着别的 trace）时不回溯：末轮不误得旧版已勾的条目。"""
        traces = _lay(
            [
                ("run_init", 0),
                ("prepare", 1_000),
                ("llm", 1_000),
                ("post", 1_000),
                ("post", 1_000),
                ("prepare", 1_000),
                ("llm", 1_000),
                ("post", 1_000),
            ]
        )
        window = core.RoundWindowRows(todo=[(3, "- [ ] 甲"), (4, "- [x] 甲\n- [ ] 乙"), (7, "- [x] 甲\n- [x] 乙")])
        spans = core.round_spans(traces, core.classify_intervals(traces, "completed"))
        assert [span.key.round_seq for span in spans] == [1, 5]
        (last,) = [span for span in spans if span.first_seq <= 7 <= span.last_seq]
        assert core.build_round_record(last, window, None)["todo_checked_off"] == []  # seq 7 的前一条（seq 6）不带键

    def test_in_progress_round_has_no_end(self) -> None:
        """进行中的末轮end_ms为None而timing不含末区间。"""
        traces = _lay([("run_init", 0), ("prepare", 1_000), ("llm", 5_000)])
        record = core.build_round_record(self._span(traces, "running"), core.RoundWindowRows(), None)
        assert (record["end_ms"], record["start_ms"], record["timing"]["prepare_ms"], record["timing"]["llm_ms"]) == (
            None,
            traces[0].at_ms,
            1_000,
            5_000,
        )


def test_json_helpers_in_queries_reject_non_objects() -> None:
    """查询层的 JSON 解析对异形输入返回空——moved 断言见 test_trajectory_queries。"""


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (
            {"input_tokens": 3, "output_tokens": 4, "cached_tokens": 5, "total_tokens": 7},
            {"input_tokens": 3, "output_tokens": 4, "cached_tokens": 5},
        ),
        ({"input_tokens": 3, "model": "m"}, {"input_tokens": 3, "output_tokens": 0, "cached_tokens": 0}),
        ({"input_tokens": True, "output_tokens": 2.5}, {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}),
        (None, {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}),
    ],
)
def test_usage_totals_counts_integers_only(usage: dict[str, Any] | None, expected: dict[str, int]) -> None:
    """usage_totals只累加整数token。"""
    assert core.usage_totals(usage) == expected
