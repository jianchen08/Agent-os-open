#!/usr/bin/env python3
# @feature: FP-0.2.内核内存治理 同负载基准测量脚手架（场景与时间轴） | @ci: scripts-lint
"""同负载基准：场景矩阵、负载内容固定件与开环发车时刻表（纯逻辑，零 I/O）。

设计真值 = docs/working/perf_20261209/基准场景与测量规程.md。时间轴以负载起点
t0 为零点：[0, warmup_s) 是热身段不取数，[warmup_s, warmup_s + measure_s) 是
取数窗，区间一律左闭右开。发车是开环的——固定周期、固定错峰偏移，不随系统
快慢变化，修复前后两次测量的名义负载逐时刻相同；系统跟不上时由执行面记
「超期跳过」，不补发、不堆积。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from enum import StrEnum


class Phase(StrEnum):
    """负载时间轴分段。"""

    WARMUP = "warmup"
    MEASURE = "measure"
    DONE = "done"


#: 轮次标记：BENCH-P<槽号>-R<轮号>，随用户消息进入对话历史，上游替身据此认出
#: 是哪个槽的第几轮；消息、工具参数、应答三处都带它，逐轮互不相同。
_TAG_RE = re.compile(r"BENCH-P(\d+)-R(\d+)")


def run_tag(slot: int, run_no: int) -> str:
    return f"BENCH-P{slot:02d}-R{run_no:04d}"


def parse_run_tag(text: str) -> tuple[int, int] | None:
    """从一段文本里取轮次标记，返回 (槽号, 轮号)；取不到返回 None。"""
    match = _TAG_RE.search(text)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


@dataclass(frozen=True)
class WorkloadSpec:
    """负载内容固定件：同一组提示词与工具调用序列、同一上游时延。

    上游时延常量按 WP-H 实测 p50 取（供应商首包 2,967 ms、首包到流结束
    9,615 ms），凑整为 3,000 ms + 10 片 × 1,000 ms。
    """

    tool_name: str = "file_read"
    tool_rounds: int = 1
    ttft_ms: int = 3000
    chunks: int = 10
    chunk_interval_ms: int = 1000
    message_template: str = "{tag} 请列出当前目录里文件名匹配本轮标记的条目，再用一句话汇报结果。"
    text_template: str = "{tag} 已完成第 {run} 轮目录核查，本轮没有发现异常条目。"
    tool_path: str = "."
    tool_pattern_template: str = "{run_tag}*"

    def __post_init__(self) -> None:
        if self.tool_rounds < 0:
            raise ValueError(f"tool_rounds 必须为非负整数，现 {self.tool_rounds!r}")
        if self.ttft_ms < 0:
            raise ValueError(f"ttft_ms 必须为非负整数，现 {self.ttft_ms!r}")
        if self.chunks < 1:
            raise ValueError(f"chunks 必须 ≥ 1，现 {self.chunks!r}")
        if self.chunk_interval_ms < 0:
            raise ValueError(f"chunk_interval_ms 必须为非负整数，现 {self.chunk_interval_ms!r}")
        if "{tag}" not in self.message_template:
            raise ValueError("message_template 必须含 {tag}（上游替身靠它认轮次）")
        if "{tag}" not in self.text_template:
            raise ValueError("text_template 必须含 {tag}（应答逐轮不同，才不触发重复输出判定）")

    def message(self, slot: int, run_no: int) -> str:
        return self.message_template.format(tag=run_tag(slot, run_no))

    def tool_args(self, run_no: int) -> dict[str, str]:
        """工具调用参数：带轮次标记，逐轮签名不同（内核重复检查按工具名+参数签名计数）。"""
        return {
            "path": self.tool_path,
            "pattern": self.tool_pattern_template.format(run_tag=f"r{run_no:04d}"),
        }

    def text(self, slot: int, run_no: int) -> str:
        return self.text_template.format(tag=run_tag(slot, run_no), run=run_no)

    @property
    def stream_ms(self) -> int:
        """一次上游调用的流式段时长（毫秒）。"""
        return self.chunks * self.chunk_interval_ms

    @property
    def call_ms(self) -> int:
        """一次上游调用的桩内总时长（毫秒）= 首包延迟 + 流式段。"""
        return self.ttft_ms + self.stream_ms


@dataclass(frozen=True)
class Timing:
    """固定时长与固定节奏：热身 300 s、取数 600 s、采样 5 s、发车周期 60 s。"""

    warmup_s: float = 300.0
    measure_s: float = 600.0
    sample_interval_s: float = 5.0
    pipeline_period_s: float = 60.0
    query_period_s: float = 60.0

    def __post_init__(self) -> None:
        if not self._finite(self.warmup_s) or self.warmup_s < 0:
            raise ValueError(f"warmup_s 必须为非负有限数，现 {self.warmup_s!r}")
        for name in ("measure_s", "sample_interval_s", "pipeline_period_s", "query_period_s"):
            value = float(getattr(self, name))
            if not self._finite(value) or value <= 0:
                raise ValueError(f"{name} 必须为正的有限数，现 {value!r}")

    @staticmethod
    def _finite(value: float) -> bool:
        return math.isfinite(value)

    @property
    def total_s(self) -> float:
        """负载总时长 = 热身 + 取数。"""
        return self.warmup_s + self.measure_s


def phase_at(t_rel: float, timing: Timing) -> Phase:
    """t_rel（自负载起点 t0 起的秒数）落在哪一段。"""
    if t_rel < 0:
        raise ValueError(f"t_rel 不能为负，现 {t_rel!r}")
    if t_rel < timing.warmup_s:
        return Phase.WARMUP
    if t_rel < timing.total_s:
        return Phase.MEASURE
    return Phase.DONE


def in_measure_window(t_rel: float, timing: Timing) -> bool:
    """时刻是否落在取数窗 [warmup_s, warmup_s + measure_s) 内。"""
    return timing.warmup_s <= t_rel < timing.total_s


def stagger_offset(index: int, count: int, period: float) -> float:
    """第 index 个同类负载源的错峰偏移：把一个周期均分给 count 个源。"""
    if count <= 0:
        raise ValueError(f"count 必须 ≥ 1，现 {count!r}")
    if not 0 <= index < count:
        raise ValueError(f"index 须落在 [0, count)，现 index={index!r} count={count!r}")
    return index * period / count


def issue_times(period: float, start: float, end: float, offset: float = 0.0) -> list[float]:
    """开环发车时刻表：start + offset + k·period 落在 [start, end) 内的全部时刻。

    时刻用乘法累加（不做浮点连加），同一 (period, start, offset) 永远得到同一张表。
    """
    if not math.isfinite(period) or period <= 0:
        raise ValueError(f"period 必须为正的有限数，现 {period!r}")
    if not 0 <= offset < period:
        raise ValueError(f"offset 须落在 [0, period)，现 offset={offset!r} period={period!r}")
    if end < start:
        raise ValueError(f"end 不能小于 start，现 start={start!r} end={end!r}")
    out: list[float] = []
    k = 0
    while (t := start + offset + k * period) < end:
        out.append(t)
        k += 1
    return out


#: 多管道场景的管道数：WP-F 窗 D 实测用户日常负载里同时活跃的管道数上限是 4，
#: 且低于 llm.yaml 的 concurrency.max_concurrent_pipelines: 5。
MULTI_PIPELINES_DEFAULT = 4


@dataclass(frozen=True)
class Scenario:
    """一个受控负载场景：管道数 × 前端查询端数。"""

    id: str
    pipelines: int
    query_clients: int
    note: str = ""

    def __post_init__(self) -> None:
        for name in ("pipelines", "query_clients"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{name} 必须为非负整数，现 {value!r}")


def make_scenario(scenario_id: str, pipelines: int, query_clients: int, note: str = "") -> Scenario:
    """按显式管道数 × 查询端数造一个场景（标准集之外的组合走这里）。"""
    return Scenario(scenario_id, pipelines, query_clients, note)


#: 标准场景集（规程的场景矩阵表）。
STANDARD_SCENARIOS: tuple[Scenario, ...] = (
    Scenario("S0", 0, 0, "空闲：0 管道 0 查询端"),
    Scenario("S1", 1, 0, "单管道"),
    Scenario("S2", MULTI_PIPELINES_DEFAULT, 0, "多管道"),
    Scenario("S3", 0, 1, "单查询端"),
    Scenario("S4", 1, 1, "单管道 + 单查询端"),
)


#: 高负载压力场景（发布前车道专用，规程 §12）：标准集之外的阶梯组合。
#: 时序与标准场景不同——热身 180 s + 取数 420 s + 停载恢复 120 s（见下）。
STRESS_SCENARIOS: tuple[Scenario, ...] = (
    Scenario("S5", 8, 0, "高负载：8 管道 + 0 查询端"),
    Scenario("S6", 16, 4, "高负载：16 管道 + 4 查询端"),
)

#: 压力场景时序（具名常量；恢复窗从负载停止后另计）。
STRESS_TIMING = Timing(warmup_s=180.0, measure_s=420.0)

#: 压力场景停载恢复观察窗（秒）。
STRESS_RECOVERY_S: float = 120.0


def find_scenario(scenario_id: str) -> Scenario:
    for scenario in STANDARD_SCENARIOS:
        if scenario.id == scenario_id:
            return scenario
    raise KeyError(f"未登记的标准场景：{scenario_id}")


def find_stress_scenario(scenario_id: str) -> Scenario:
    for scenario in STRESS_SCENARIOS:
        if scenario.id == scenario_id:
            return scenario
    raise KeyError(f"未登记的压力场景：{scenario_id}")


@dataclass(frozen=True)
class Plan:
    """一次场景运行的发车计划：每个管道槽 / 每个查询端一张时刻表（t_rel 秒）。"""

    scenario: Scenario
    timing: Timing
    pipeline_issues: tuple[tuple[float, ...], ...]
    query_issues: tuple[tuple[float, ...], ...]

    @property
    def pipeline_issue_count(self) -> int:
        return sum(len(row) for row in self.pipeline_issues)

    @property
    def query_issue_count(self) -> int:
        return sum(len(row) for row in self.query_issues)

    def measure_issue_counts(self) -> tuple[int, int]:
        """取数窗内发车的 (管道轮数, 查询轮数)。"""
        return (
            sum(1 for row in self.pipeline_issues for t in row if in_measure_window(t, self.timing)),
            sum(1 for row in self.query_issues for t in row if in_measure_window(t, self.timing)),
        )


def build_plan(scenario: Scenario, timing: Timing) -> Plan:
    """由场景与时长排出整张发车计划：同类负载源在一个周期内均分错峰。"""
    n, q = scenario.pipelines, scenario.query_clients
    pipeline_issues = tuple(
        tuple(
            issue_times(
                timing.pipeline_period_s,
                0.0,
                timing.total_s,
                stagger_offset(i, n, timing.pipeline_period_s),
            )
        )
        for i in range(n)
    )
    query_issues = tuple(
        tuple(
            issue_times(
                timing.query_period_s,
                0.0,
                timing.total_s,
                stagger_offset(j, q, timing.query_period_s),
            )
        )
        for j in range(q)
    )
    return Plan(scenario, timing, pipeline_issues, query_issues)
