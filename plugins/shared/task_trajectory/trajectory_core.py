"""任务轨迹时间线的规则单源：区间分类、轮次聚合、汇总、游标与待办勾销比对。

本模块是纯函数集合：不做 I/O，只依赖标准库。读面（trajectory_service）、后续的
轨迹页签与度量脚本都只调用这里的函数，不各自实现分类、聚合或汇总。

形状约定（时刻一律是整数 epoch 毫秒）：

- Trace：分类器从一条 trace 只取 seq、plugin_id、时刻，以及两种 trace 各带的一个
  载荷——run_finalize 的 run_status、tool_input 的本批工具名。
- 区间（Interval）：``[seq, category, start_ms, end_ms, sub, flags]``，即响应里的原样
  形状。seq 是收口那条 trace 的 seq；end_ms 为 None 表示进行中或未收尾；sub 对
  framework 是收口 trace 的 plugin_id 或 llm_round_no_output，对 idle 是原因，其余是
  空串；flags 是 {clock_skew} 的子集。
- 轮（RoundKey）：round_seq、run_index、kind、start_ms、end_ms。一轮的 [start_ms,
  end_ms] 是归入该轮的全部区间的并集：从前一条 trace 的时刻（prepare 步开始）到
  该轮末条 trace 的时刻（进行中为 None）。

契约出处：docs/project/任务轨迹时间线/方案.md §三、§四、§8.1。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

CATEGORIES: tuple[str, ...] = ("llm_call", "tool_exec", "human_wait", "framework", "idle", "in_progress")
IDLE_REASONS: tuple[str, ...] = ("completed", "failed", "suspended", "cancelled", "interrupted", "unknown")
ROUND_KINDS: tuple[str, ...] = ("round", "round_no_output")
ROUND_FLAGS: tuple[str, ...] = (
    "dispatch",
    "input_before",
    "waits_human",
    "tool_fail_streak",
    "llm_fail_streak",
    "stop_reason",
)
COVERAGE: tuple[str, ...] = ("complete", "partial", "unknown")

#: 列表态与详情态的截断上限：(arguments, formatted)。
LIST_CAPS: tuple[int, int] = (800, 800)
DETAIL_CAPS: tuple[int, int] = (65536, 20000)
#: 列表态自述上限（详情给全文）。
LIST_NARRATION_CAP = 500
#: 「LLM 加工具占比」的目标值（百分比）。
LLM_TOOL_TARGET_PCT = 95.0
#: 单管道骨架最多取的 trace 条数（取 seq 最大的这些）。
SKELETON_CAP = 50_000
#: 血缘深度上限：depth 0 到 8 在范围内，更深的截断。
MAX_SCOPE_DEPTH = 8

HUMAN_INTERACTION_TOOL = "human_interaction"
DISPATCH_TOOL = "task_submit"

# 步骤 id（traces.plugin_id）与聚合时归并出的子类名。
RUN_INIT = "run_init"
RUN_FINALIZE = "run_finalize"
PREPARE = "prepare"
LLM = "llm"
POST = "post"
TOOL_INPUT = "tool_input"
TOOL_EXEC = "tool_exec"
PENDING_INPUT = "pending_input"
CHAT_REGENERATE = "chat_regenerate"
LLM_ROUND_NO_OUTPUT = "llm_round_no_output"

RUNNING = "running"
INTERRUPTED = "interrupted"
UNKNOWN_REASON = "unknown"

Interval = list[Any]
Run = dict[str, Any]
Summary = dict[str, Any]

_SETTLED_STATUSES: tuple[str, ...] = ("completed", "failed", "suspended", "cancelled")
_FRAMEWORK_BREAKDOWN: tuple[str, ...] = ("post", "prepare", "tool_input", LLM_ROUND_NO_OUTPUT, "other")
_CATEGORY_MS: tuple[tuple[str, str], ...] = (
    ("llm_call", "llm_ms"),
    ("tool_exec", "tool_ms"),
    ("human_wait", "human_wait_ms"),
    ("framework", "framework_ms"),
    ("idle", "idle_ms"),
)
_TIMING_KEYS: tuple[str, ...] = (
    "prepare_ms",
    "llm_ms",
    "post_ms",
    "tool_input_ms",
    "tool_exec_ms",
    "result_post_ms",
    "human_wait_ms",
)
_TOKEN_KEYS: tuple[str, ...] = ("input_tokens", "output_tokens", "cached_tokens")
# 轮的七段耗时各自由哪一步收口的区间累计；(工具执行之后的 post 记 result_post)。
_TIMING_FIELD: tuple[tuple[str, str], ...] = (
    (PREPARE, "prepare_ms"),
    (LLM, "llm_ms"),
    (TOOL_INPUT, "tool_input_ms"),
)

_BEFORE_FIRST, _IN_RUN, _SETTLED = 0, 1, 2


# ── 数据形状 ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Trace:
    """分类器看到的一条 trace：seq、plugin_id、时刻，加两种 trace 各带的一个载荷。"""

    seq: int
    plugin_id: str
    at_ms: int
    run_status: str | None = None
    tool_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class IntervalResult:
    """一次分类的输出：区间序列、每段 run 一项、末尾那个没有结束时刻的区间（没有则 None）。"""

    intervals: list[Interval]
    runs: list[Run]
    tail: Interval | None


@dataclass(frozen=True)
class RoundKey:
    """一轮的标识：round_seq 是该轮首条 trace 的 seq。"""

    round_seq: int
    run_index: int
    kind: str
    start_ms: int
    end_ms: int | None


@dataclass(frozen=True)
class RoundSpan:
    """一轮在骨架上的事实：覆盖的 trace 区间、七段耗时、凭身份可判的标记与各步的 seq。"""

    key: RoundKey
    first_seq: int
    last_seq: int
    timing: Mapping[str, int | None]
    flags: tuple[str, ...]
    llm_seqs: tuple[int, ...]
    post_seqs: tuple[int, ...]
    tool_exec_seq: int | None


@dataclass(frozen=True)
class PostRow:
    """一轮 post trace 的摘要。tool_fail_streak 是按工具名计数的对象文本；llm_fail_streak
    是带 count 的对象（已解析）；stop_reason 是文本。键不在时都是 None。"""

    seq: int
    core_type: str | None
    narration: str | None
    tool_fail_streak: str | None
    llm_fail_streak: Mapping[str, Any] | None
    stop_reason: str | None


@dataclass(frozen=True)
class ToolCallRow:
    """tool_exec trace 的第 index 个调用；arguments 已按上限截断，arguments_chars 是原长度。"""

    seq: int
    index: int
    call_id: str | None
    name: str | None
    arguments: str | None
    arguments_chars: int | None
    goal_title: str | None = None


@dataclass(frozen=True)
class FormattedText:
    content: str | None
    content_chars: int | None


@dataclass(frozen=True)
class LlmRow:
    seq: int
    usage: Mapping[str, Any] | None
    messages_chars: int | None


@dataclass(frozen=True)
class RoundWindowRows:
    """一个 seq 窗口里的轮内容，按收口的 seq 归组。

    calls 与 result_chars 以 tool_exec trace 的 seq 为键，formatted 以 post trace 的
    seq 为键，键下再按调用在数组里的下标归组。todo 是窗口内含待办清单文本的 trace
    （seq 升序），前面带一条窗口之前最近的那条——没有它，窗口里第一处变更无从比对。
    """

    posts: Mapping[int, PostRow] = field(default_factory=dict)
    calls: Mapping[int, Sequence[ToolCallRow]] = field(default_factory=dict)
    result_chars: Mapping[int, Mapping[int, int | None]] = field(default_factory=dict)
    formatted: Mapping[int, Mapping[int, FormattedText]] = field(default_factory=dict)
    llm: Mapping[int, LlmRow] = field(default_factory=dict)
    todo: Sequence[tuple[int, str]] = ()


# ── 时间戳 ──────────────────────────────────────────────────────────────────

_CREATED_AT = re.compile(
    r"(?P<date>\d{4}-\d{2}-\d{2})[Tt ](?P<clock>\d{2}:\d{2}:\d{2})(?:\.(?P<frac>\d{1,9}))?"
    r"(?:(?P<zulu>[Zz])|(?P<sign>[+-])(?P<hour>\d{2}):?(?P<minute>\d{2}))?"
)
_EPOCH_DAY = datetime(1970, 1, 1)


def parse_created_at(text: str) -> int:
    """RFC 3339 时间戳解析成 epoch 毫秒；小数位 0 到 9 位都接受，不足 1 毫秒的部分截断。

    没有时区偏移按 UTC 计。形态不符抛 ValueError。
    """
    match = _CREATED_AT.fullmatch(text.strip())
    if match is None:
        raise ValueError(f"无法解析的时间戳: {text!r}")
    try:
        moment = datetime.fromisoformat(f"{match['date']}T{match['clock']}")
    except ValueError as exc:
        raise ValueError(f"无法解析的时间戳: {text!r}") from exc
    offset = 0
    if match["sign"]:
        hour, minute = int(match["hour"]), int(match["minute"])
        if hour > 23 or minute > 59:
            raise ValueError(f"时区偏移越界: {text!r}")
        offset = (hour * 60 + minute) * 60 * (1 if match["sign"] == "+" else -1)
    seconds = (moment - _EPOCH_DAY).days * 86_400 + moment.hour * 3_600 + moment.minute * 60 + moment.second
    milliseconds = int((match["frac"] or "")[:3].ljust(3, "0"))
    return (seconds - offset) * 1_000 + milliseconds


# ── 区间分类（状态机）────────────────────────────────────────────────────────


@dataclass
class _Walk:
    intervals: list[Interval] = field(default_factory=list)
    runs: list[Run] = field(default_factory=list)
    state: int = _BEFORE_FIRST
    settled: str | None = None


def _make_interval(seq: int, category: str, start_ms: int, end_ms: int, sub: str) -> Interval:
    """一段区间：时长是收口时刻减前一条的时刻，为负时结束时刻取起点并带 clock_skew。"""
    flags: list[str] = []
    if end_ms < start_ms:
        end_ms = start_ms
        flags.append("clock_skew")
    return [seq, category, start_ms, end_ms, sub, flags]


def _open_run(walk: _Walk, trace: Trace) -> None:
    walk.runs.append(
        {
            "index": len(walk.runs),
            "start_seq": trace.seq,
            "start_ms": trace.at_ms,
            "end_seq": None,
            "end_ms": None,
            "run_status": None,
            "open": True,
        }
    )
    walk.state = _IN_RUN


def _close_run(walk: _Walk, trace: Trace) -> None:
    status = trace.run_status if trace.run_status in _SETTLED_STATUSES else UNKNOWN_REASON
    walk.runs[-1].update(end_seq=trace.seq, end_ms=trace.at_ms, run_status=status, open=False)
    walk.state = _SETTLED
    walk.settled = status


def _idle_reason(walk: _Walk) -> str:
    """空闲原因：上一状态是「已收尾」取它的 run_status，否则 interrupted。"""
    if walk.state == _SETTLED and walk.settled is not None:
        return walk.settled
    return INTERRUPTED


def _step_interval(trace: Trace, prev: Trace) -> Interval:
    kind = trace.plugin_id
    if kind == LLM:
        return _make_interval(trace.seq, "llm_call", prev.at_ms, trace.at_ms, "")
    if kind == TOOL_EXEC:
        waiting = prev.plugin_id == TOOL_INPUT and HUMAN_INTERACTION_TOOL in prev.tool_names
        return _make_interval(trace.seq, "human_wait" if waiting else "tool_exec", prev.at_ms, trace.at_ms, "")
    no_output = kind == PREPARE and prev.plugin_id == PREPARE
    return _make_interval(trace.seq, "framework", prev.at_ms, trace.at_ms, LLM_ROUND_NO_OUTPUT if no_output else kind)


def _walk_trace(walk: _Walk, trace: Trace, prev: Trace) -> None:
    """并入一条有前驱的 trace：出一段区间并推进状态机。"""
    kind = trace.plugin_id
    if kind == RUN_INIT:
        walk.intervals.append(_make_interval(trace.seq, "idle", prev.at_ms, trace.at_ms, _idle_reason(walk)))
        _open_run(walk, trace)
    elif walk.state == _SETTLED:
        walk.intervals.append(_make_interval(trace.seq, "idle", prev.at_ms, trace.at_ms, _idle_reason(walk)))
        if kind != CHAT_REGENERATE:
            _open_run(walk, trace)  # 没有 run_init 标记的新一段：本条不出区间
    else:
        walk.intervals.append(_step_interval(trace, prev))
    if kind == RUN_FINALIZE and walk.state == _IN_RUN:
        _close_run(walk, trace)


def classify_intervals(traces: Sequence[Trace], run_status: str | None) -> IntervalResult:
    """把一个管道按 seq 升序的 trace 列表切成区间，并给出每段 run 与末尾的无结束区间。

    判类只用 trace 的身份、tool_input trace 记录的本批工具名、trace 内的 run_status 与
    管道的 run_status，不用时长，也不读调用参数。首条 trace 没有前驱，不成区间。
    """
    walk = _Walk()
    prev: Trace | None = None
    for trace in traces:
        if prev is None:
            _open_run(walk, trace)
            if trace.plugin_id == RUN_FINALIZE:
                _close_run(walk, trace)
        else:
            _walk_trace(walk, trace, prev)
        prev = trace
    tail: Interval | None = None
    if prev is not None and walk.state == _IN_RUN:
        running = run_status == RUNNING
        tail = [
            prev.seq + 1,
            "in_progress" if running else "idle",
            prev.at_ms,
            None,
            "" if running else INTERRUPTED,
            [],
        ]
        walk.intervals.append(tail)
    return IntervalResult(intervals=walk.intervals, runs=walk.runs, tail=tail)


# ── 轮次聚合 ─────────────────────────────────────────────────────────────────


class _RoundBuilder:
    """累积一轮的事实：成员 trace、七段耗时、凭身份可判的标记、各步的 seq。"""

    def __init__(self, trace: Trace, run_index: int, prev: Trace | None, interval: Interval | None) -> None:
        self.first = trace
        self.last = trace
        self.run_index = run_index
        # 轮从归入它的第一段区间的起点开始（prepare 步开始）。首条 trace 不出区间（窗口的
        # 第一条），或它收口的是空闲区间（遗留形态里没有 run_init 标记的新一段）时，从它自己
        # 的时刻开始。
        self.start_ms = trace.at_ms if interval is None or interval[1] == "idle" else int(interval[2])
        self.after_prepare = prev is not None and prev.plugin_id == PREPARE
        self.input_before = prev is not None and prev.plugin_id == PENDING_INPUT
        self.count = 1
        # 七段恒在：该轮没有某一段时为 None，有这一段而时长为 0 时为 0。
        self.timing: dict[str, int | None] = dict.fromkeys(_TIMING_KEYS)
        self.waits_human = False
        self.llm_seqs: list[int] = []
        self.post_seqs: list[int] = []
        self.tool_exec_seq: int | None = None
        self._absorb(trace, interval)

    def add(self, trace: Trace, interval: Interval | None) -> None:
        self.count += 1
        self.last = trace
        self._absorb(trace, interval)

    def _absorb(self, trace: Trace, interval: Interval | None) -> None:
        """记下这条 trace 的 seq 与它收口的区间时长。"""
        kind = trace.plugin_id
        if kind == LLM:
            self.llm_seqs.append(trace.seq)
        elif kind == POST:
            self.post_seqs.append(trace.seq)
        elif kind == TOOL_EXEC:
            self.tool_exec_seq = trace.seq
        if interval is None or interval[3] is None or interval[1] == "idle":
            return  # 进行中的末区间没有结束时刻，不计时；空闲区间不归任何一轮
        name = self._timing_name(kind, interval[1])
        if name is not None:
            span = int(interval[3]) - int(interval[2])
            held = self.timing[name]
            self.timing[name] = span if held is None else held + span

    def _timing_name(self, kind: str, category: str) -> str | None:
        """收口在这一步的区间计入哪一段；步骤之外（body_enter 等）的区间不进七段。"""
        if kind == TOOL_EXEC:
            if category == "human_wait":
                self.waits_human = True
                return "human_wait_ms"
            return "tool_exec_ms"
        if kind == POST:
            return "result_post_ms" if self.tool_exec_seq is not None else "post_ms"
        return dict(_TIMING_FIELD).get(kind)

    def span(self, in_progress: bool) -> RoundSpan:
        alone_prepare = self.count == 1 and self.first.plugin_id == PREPARE and self.after_prepare
        flags: list[str] = []
        if self.input_before:
            flags.append("input_before")
        if self.waits_human:
            flags.append("waits_human")
        key = RoundKey(
            round_seq=self.first.seq,
            run_index=self.run_index,
            kind="round_no_output" if alone_prepare else "round",
            start_ms=self.start_ms,
            end_ms=None if in_progress else self.last.at_ms,
        )
        return RoundSpan(
            key=key,
            first_seq=self.first.seq,
            last_seq=self.last.seq,
            timing=self.timing,
            flags=tuple(flags),
            llm_seqs=tuple(self.llm_seqs),
            post_seqs=tuple(self.post_seqs),
            tool_exec_seq=self.tool_exec_seq,
        )


def _place_trace(
    current: _RoundBuilder | None,
    trace: Trace,
    prev: Trace | None,
    run_index: int,
    closing: Mapping[int, Interval],
    spans: list[RoundSpan],
) -> _RoundBuilder | None:
    """把一条 trace 归入轮：prepare 开启一轮；没有 prepare 的形态由首条 llm 开启；
    一轮到下一条 prepare、run_init 或 run_finalize 之前为止。"""
    kind = trace.plugin_id
    opens = kind == PREPARE or (kind == LLM and current is None)
    if current is not None and (opens or kind in (RUN_INIT, RUN_FINALIZE)):
        spans.append(current.span(in_progress=False))
        current = None
    if opens:
        return _RoundBuilder(trace, run_index, prev, closing.get(trace.seq))
    if current is not None:
        current.add(trace, closing.get(trace.seq))
    return current


def round_spans(traces: Sequence[Trace], interval_result: IntervalResult) -> list[RoundSpan]:
    """在分类结果上划出每一轮，并给出每轮的七段耗时与凭身份可判的标记。"""
    closing = {interval[0]: interval for interval in interval_result.intervals}
    runs = interval_result.runs
    in_progress = interval_result.tail is not None and interval_result.tail[1] == "in_progress"
    spans: list[RoundSpan] = []
    current: _RoundBuilder | None = None
    run_ptr = 0
    run_index = -1
    prev: Trace | None = None
    for trace in traces:
        while run_ptr < len(runs) and runs[run_ptr]["start_seq"] <= trace.seq:
            run_index = runs[run_ptr]["index"]
            run_ptr += 1
        current = _place_trace(current, trace, prev, run_index, closing, spans)
        prev = trace
    if current is not None:
        spans.append(current.span(in_progress))
    return spans


def group_rounds(traces: Sequence[Trace], interval_result: IntervalResult) -> list[RoundKey]:
    """每一轮的标识，按 round_seq 升序。"""
    return [span.key for span in round_spans(traces, interval_result)]


def _result_post_seq(tool_exec_seq: int, post_seqs: Sequence[int]) -> int | None:
    """工具执行之后的那条 post（带格式化返回文本）；没有则 None。"""
    later = [seq for seq in post_seqs if seq > tool_exec_seq]
    return max(later) if later else None


def _tool_view(call: ToolCallRow, chars: int | None, text: FormattedText | None) -> dict[str, Any]:
    arguments = call.arguments or ""
    formatted = text.content if text is not None else None
    text_chars = text.content_chars if text is not None else None
    return {
        "call_id": call.call_id,
        "name": call.name,
        "arguments": call.arguments,
        "arguments_chars": call.arguments_chars,
        "arguments_truncated": call.arguments_chars is not None and len(arguments) < call.arguments_chars,
        "result_chars": chars,
        "formatted": formatted,
        "formatted_truncated": text_chars is not None and len(formatted or "") < text_chars,
        "formatted_chars": text_chars,
    }


def _token_count(value: Any) -> int | None:
    """token 数只认整数（bool 是 int 的子类，不算）。"""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def usage_totals(usage: Mapping[str, Any] | None) -> dict[str, int]:
    """一条 llm_usage 的三个 token 数（没报的计 0）。"""
    if not isinstance(usage, Mapping):
        return dict.fromkeys(_TOKEN_KEYS, 0)
    return {key: _token_count(usage.get(key)) or 0 for key in _TOKEN_KEYS}


def _usage_view(rows: Sequence[LlmRow]) -> dict[str, Any] | None:
    """该轮 llm trace 的 token 与模型；一轮里没有一条带 usage 时为 None。

    多条 llm 的 token 累加，模型取最后一条的。该轮没有任何一条报过的 token 数如实为 None。
    """
    view: dict[str, Any] | None = None
    for row in rows:
        if not isinstance(row.usage, Mapping):
            continue
        if view is None:
            view = dict.fromkeys(_TOKEN_KEYS)
            view["model"] = None
        for key in _TOKEN_KEYS:
            count = _token_count(row.usage.get(key))
            if count is not None:
                view[key] = count if view[key] is None else view[key] + count
        view["model"] = row.usage.get("model")
    return view


def _non_empty_text(value: str | None) -> bool:
    """文本的「非空」（stop_reason）：None 与空串都算空。"""
    return value is not None and value != ""


def _non_empty_object(value: str | None) -> bool:
    """对象文本的「非空」（tool_fail_streak，按工具名计数）：None 与空对象都算空。"""
    return value is not None and value not in ("", "{}")


def _llm_failures(value: Mapping[str, Any] | None) -> bool:
    """llm_fail_streak 的「非空」：count 是不小于 1 的整数。"""
    if not isinstance(value, Mapping):
        return False
    count = _token_count(value.get("count"))
    return count is not None and count >= 1


def _dispatch_views(calls: Sequence[ToolCallRow]) -> list[dict[str, Any]]:
    """本轮的派发：每个 task_submit 调用一项，按调用顺序；goal_title 取调用入参（未截断）。"""
    return [
        {"goal_title": call.goal_title}
        for call in sorted(calls, key=lambda call: call.index)
        if call.name == DISPATCH_TOOL
    ]


def _checked_off(span: RoundSpan, todo: Sequence[tuple[int, str]]) -> list[str]:
    """只在相邻两条都带清单文本的 trace 之间比对新旧两版；勾销归后一条 trace 所属的轮。

    traces 的 seq 连续：配对判据是两条 trace 的 seq 恰差 1——前一条不带键（或隔着别的
    trace）就不配对，不回溯到更早的版本。
    """
    titles: list[str] = []
    for (prev_seq, old_text), (seq, new_text) in zip(todo, todo[1:], strict=False):
        if seq != prev_seq + 1:
            continue
        if span.first_seq <= seq <= span.last_seq:
            titles.extend(title for title in diff_todo_text(old_text, new_text) if title not in titles)
    return titles


def _narration_of(posts: Sequence[PostRow], cap: int | None) -> str | None:
    """自述只取该轮 core_type=tool_execute 的 post 里的 router.last_response_text，缺席即 None。"""
    narration: str | None = None
    for post in posts:
        if post.core_type == "tool_execute" and post.narration is not None:
            narration = post.narration
    if narration is not None and cap is not None:
        return narration[:cap]
    return narration


def build_round_record(span: RoundSpan, window: RoundWindowRows, narration_cap: int | None) -> dict[str, Any]:
    """把一轮在骨架上的事实与窗口里的内容行合成一条轮记录（不含 pipeline_id）。

    timing 的七个键恒在：该轮没有某一段时为 None，有这一段而时长为 0 时为 0。
    读面不输出任何工具成败字段：traces 里没有成败位，返回文本与结果字节数是有则给、
    无则 None。dispatch（没有派发时是空数组）与 todo_checked_off（没有勾销时是空数组）
    两个键恒在。
    """
    posts = [window.posts[seq] for seq in span.post_seqs if seq in window.posts]
    calls: Sequence[ToolCallRow] = ()
    chars: Mapping[int, int | None] = {}
    texts: Mapping[int, FormattedText] = {}
    if span.tool_exec_seq is not None:
        calls = window.calls.get(span.tool_exec_seq, ())
        chars = window.result_chars.get(span.tool_exec_seq, {})
        result_post = _result_post_seq(span.tool_exec_seq, span.post_seqs)
        if result_post is not None:
            texts = window.formatted.get(result_post, {})
    tools = [
        _tool_view(call, chars.get(call.index), texts.get(call.index)) for call in sorted(calls, key=lambda c: c.index)
    ]

    flags = list(span.flags)
    dispatch = _dispatch_views(calls)
    if dispatch:
        flags.insert(0, "dispatch")
    if any(_non_empty_object(post.tool_fail_streak) for post in posts):
        flags.append("tool_fail_streak")
    if any(_llm_failures(post.llm_fail_streak) for post in posts):
        flags.append("llm_fail_streak")
    if any(_non_empty_text(post.stop_reason) for post in posts):
        flags.append("stop_reason")

    llm_rows = [window.llm[seq] for seq in span.llm_seqs if seq in window.llm]
    return {
        "round_seq": span.key.round_seq,
        "run_index": span.key.run_index,
        "start_ms": span.key.start_ms,
        "end_ms": span.key.end_ms,
        "kind": span.key.kind,
        "narration": _narration_of(posts, narration_cap),
        "tools": tools,
        "usage": _usage_view(llm_rows),
        "timing": dict(span.timing),
        "flags": flags,
        "dispatch": dispatch,
        "context_chars": llm_rows[-1].messages_chars if llm_rows else None,
        "todo_checked_off": _checked_off(span, window.todo),
    }


# ── 汇总 ────────────────────────────────────────────────────────────────────


def summarize(intervals: Iterable[Interval], tokens: Mapping[str, int]) -> Summary:
    """把一组区间按类别求和（只计有结束时刻的区间），给出占比与相对目标的差值。

    active_ms 只含 LLM 调用、工具执行与框架开销；等待人工与空闲一样不计入活跃时长。
    tokens 是同一组区间上的合计（rounds 与三个 token 数，缺的键计 0）。
    """
    by_category: dict[str, int] = {category: 0 for category, _name in _CATEGORY_MS}
    framework: dict[str, int] = dict.fromkeys(_FRAMEWORK_BREAKDOWN, 0)
    idle: dict[str, int] = dict.fromkeys(IDLE_REASONS, 0)
    for _seq, category, start_ms, end_ms, sub, _flags in intervals:
        if end_ms is None:
            continue
        span = int(end_ms) - int(start_ms)
        if category not in by_category:
            continue
        by_category[category] += span
        if category == "framework":
            framework[sub if sub in framework else "other"] += span
        elif category == "idle":
            idle[sub if sub in idle else UNKNOWN_REASON] += span
    active_ms = by_category["llm_call"] + by_category["tool_exec"] + by_category["framework"]
    share = (by_category["llm_call"] + by_category["tool_exec"]) / active_ms if active_ms else None
    summary: Summary = {name: by_category[category] for category, name in _CATEGORY_MS}
    summary.update(
        active_ms=active_ms,
        llm_tool_share=share,
        gap_to_target_pp=share * 100 - LLM_TOOL_TARGET_PCT if share is not None else None,
        framework_breakdown=framework,
        idle_breakdown=idle,
        rounds=int(tokens.get("rounds", 0)),
    )
    for key in _TOKEN_KEYS:
        summary[key] = int(tokens.get(key, 0))
    return summary


# ── 游标 ────────────────────────────────────────────────────────────────────

_CURSOR_SEGMENT = re.compile(
    r"(?P<pipeline_id>[^:;\x00-\x1f\x7f]+):(?P<last_seq>-|[0-9]+):(?P<run_status>-|[^:;\x00-\x1f\x7f]+)"
)


def build_cursor(pipeline_states: Iterable[tuple[str, int | None, str | None]]) -> str:
    """把各管道的 (pipeline_id, last_seq, run_status) 编码成游标：每管道一段
    ``<pipeline_id>:<last_seq 或 ->:<run_status 或 ->``，段间用 ``;``，按 pipeline_id 升序。
    没有轨迹的管道 last_seq 记 ``-``；run_status 缺失或为空串记 ``-``。"""
    ordered = sorted(pipeline_states, key=lambda item: item[0])
    return ";".join(
        f"{pid}:{seq if seq is not None else '-'}:{status if status else '-'}" for pid, seq, status in ordered
    )


def parse_cursor(cursor: str) -> dict[str, tuple[int | None, str | None]]:
    """游标解码成 {pipeline_id: (last_seq, run_status)}；不符合形态抛 ValueError。"""
    if not isinstance(cursor, str) or not cursor:
        raise ValueError("游标须是非空字符串")
    state: dict[str, tuple[int | None, str | None]] = {}
    for segment in cursor.split(";"):
        match = _CURSOR_SEGMENT.fullmatch(segment)
        if match is None or match["pipeline_id"] in state:
            raise ValueError(f"游标段不符合形态: {segment!r}")
        seq = None if match["last_seq"] == "-" else int(match["last_seq"])
        status = None if match["run_status"] == "-" else match["run_status"]
        state[match["pipeline_id"]] = (seq, status)
    return state


# ── 待办勾销 ────────────────────────────────────────────────────────────────

_TODO_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\[(?P<mark>[ x])]\s*(?P<title>.*?)\s*$", re.MULTILINE)


def diff_todo_text(old_text: str | None, new_text: str | None) -> list[str]:
    """两版待办清单之间由未勾（``- [ ]``）变已勾（``- [x]``，只认小写）的条目标题，按新清单的顺序。

    任一实参为 None（trace 上没有这个键）时返回空——没有前版或新版本，无从比对。
    """
    if old_text is None or new_text is None:
        return []
    unchecked = {match["title"] for match in _TODO_ITEM.finditer(old_text) if match["mark"] == " "}
    checked_off: list[str] = []
    for match in _TODO_ITEM.finditer(new_text):
        title = match["title"]
        if match["mark"] != " " and title and title in unchecked and title not in checked_off:
            checked_off.append(title)
    return checked_off


__all__ = [
    "CATEGORIES",
    "COVERAGE",
    "DETAIL_CAPS",
    "HUMAN_INTERACTION_TOOL",
    "IDLE_REASONS",
    "IntervalResult",
    "LIST_CAPS",
    "LIST_NARRATION_CAP",
    "LLM_TOOL_TARGET_PCT",
    "MAX_SCOPE_DEPTH",
    "ROUND_FLAGS",
    "ROUND_KINDS",
    "RoundKey",
    "RoundSpan",
    "RoundWindowRows",
    "SKELETON_CAP",
    "Summary",
    "Trace",
    "build_cursor",
    "build_round_record",
    "classify_intervals",
    "diff_todo_text",
    "group_rounds",
    "parse_created_at",
    "parse_cursor",
    "round_spans",
    "summarize",
    "usage_totals",
]
