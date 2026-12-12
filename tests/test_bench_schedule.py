# @feature: FP-0.2.内核内存治理 同负载基准测量脚手架（场景与时间轴） | @ci: timing
"""bench_schedule 行为测试：场景矩阵、开环发车时刻表、热身/取数分段、负载模板。

全部是纯函数输入时刻，不读真实时钟。钉的是规程口径（左闭右开、固定周期、
错峰、逐轮签名不同），不是实现细节。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_BENCH_DIR = Path(__file__).resolve().parents[1] / "scripts" / "perf_baseline"
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

import bench_schedule as sched  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.timing]


def test_standard_scenarios_cover_required_combinations() -> None:
    ids = [s.id for s in sched.STANDARD_SCENARIOS]
    assert ids == ["S0", "S1", "S2", "S3", "S4"]
    by_id = {s.id: s for s in sched.STANDARD_SCENARIOS}
    # 用户点名的三类 + 调度方要求的空闲与“单管道 + 单查询端同时跑”
    assert (by_id["S0"].pipelines, by_id["S0"].query_clients) == (0, 0)
    assert (by_id["S1"].pipelines, by_id["S1"].query_clients) == (1, 0)
    assert by_id["S2"].pipelines == sched.MULTI_PIPELINES_DEFAULT > 1
    assert by_id["S2"].query_clients == 0
    assert (by_id["S3"].pipelines, by_id["S3"].query_clients) == (0, 1)
    assert (by_id["S4"].pipelines, by_id["S4"].query_clients) == (1, 1)


def test_find_scenario_unknown_id_raises() -> None:
    assert sched.find_scenario("S2").pipelines == sched.MULTI_PIPELINES_DEFAULT
    with pytest.raises(KeyError):
        sched.find_scenario("S9")


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"pipelines": -1}, "pipelines"),
        ({"query_clients": -1}, "query_clients"),
        ({"pipelines": 1.5}, "pipelines"),
        ({"pipelines": True}, "pipelines"),
    ],
)
def test_scenario_rejects_negative_or_non_integer(kwargs: dict[str, object], field: str) -> None:
    base: dict[str, object] = {"scenario_id": "Sx", "pipelines": 1, "query_clients": 1}
    base.update(kwargs)
    with pytest.raises(ValueError, match=field):
        sched.make_scenario(**base)  # type: ignore[arg-type]


def test_timing_rejects_non_positive_and_non_finite() -> None:
    assert sched.Timing().warmup_s == 300.0
    assert sched.Timing().measure_s == 600.0
    assert sched.Timing(warmup_s=0).warmup_s == 0.0  # 热身允许为 0
    with pytest.raises(ValueError, match="measure_s"):
        sched.Timing(measure_s=0)
    with pytest.raises(ValueError, match="sample_interval_s"):
        sched.Timing(sample_interval_s=-1)
    with pytest.raises(ValueError, match="pipeline_period_s"):
        sched.Timing(pipeline_period_s=float("nan"))
    with pytest.raises(ValueError, match="warmup_s"):
        sched.Timing(warmup_s=float("inf"))


@pytest.mark.parametrize(
    ("t_rel", "expected"),
    [
        (0.0, sched.Phase.WARMUP),
        (299.999, sched.Phase.WARMUP),
        (300.0, sched.Phase.MEASURE),
        (899.999, sched.Phase.MEASURE),
        (900.0, sched.Phase.DONE),
    ],
)
def test_phase_boundaries_are_half_open(t_rel: float, expected: sched.Phase) -> None:
    timing = sched.Timing(warmup_s=300.0, measure_s=600.0)
    assert sched.phase_at(t_rel, timing) is expected
    assert sched.in_measure_window(t_rel, timing) is (expected is sched.Phase.MEASURE)


def test_phase_at_negative_time_raises() -> None:
    with pytest.raises(ValueError, match="t_rel"):
        sched.phase_at(-0.001, sched.Timing())


def test_issue_times_is_a_fixed_open_loop_grid() -> None:
    assert sched.issue_times(60.0, 0.0, 300.0) == [0.0, 60.0, 120.0, 180.0, 240.0]
    assert sched.issue_times(60.0, 0.0, 300.0, offset=30.0) == [30.0, 90.0, 150.0, 210.0, 270.0]
    # 末端恰好落在 end 上的那一班不发（左闭右开）；取数窗内发车同理
    assert sched.issue_times(60.0, 300.0, 900.0)[-1] == 840.0
    assert len(sched.issue_times(60.0, 300.0, 900.0)) == 10


@pytest.mark.parametrize(
    ("period", "offset"),
    [(0.0, 0.0), (-5.0, 0.0), (60.0, 60.0), (60.0, -0.1), (float("inf"), 0.0)],
)
def test_issue_times_rejects_bad_period_or_offset(period: float, offset: float) -> None:
    with pytest.raises(ValueError, match="period|offset"):
        sched.issue_times(period, 0.0, 300.0, offset=offset)


def test_stagger_spreads_sources_over_one_period() -> None:
    assert sched.stagger_offset(0, 4, 60.0) == 0.0
    assert sched.stagger_offset(3, 4, 60.0) == 45.0
    with pytest.raises(ValueError, match="index"):
        sched.stagger_offset(4, 4, 60.0)
    with pytest.raises(ValueError, match="count"):
        sched.stagger_offset(0, 0, 60.0)


def test_build_plan_issues_same_count_per_slot_and_no_shared_instant() -> None:
    plan = sched.build_plan(sched.find_scenario("S2"), sched.Timing())
    # 900 s / 60 s = 15 班；四个槽错峰 15 s，任一时刻至多一个槽发车
    assert [len(row) for row in plan.pipeline_issues] == [15, 15, 15, 15]
    firsts = [row[0] for row in plan.pipeline_issues]
    assert firsts == [0.0, 15.0, 30.0, 45.0]
    flat = [t for row in plan.pipeline_issues for t in row]
    assert len(set(flat)) == len(flat) == 60
    assert max(flat) < 900.0
    assert plan.query_issues == ()
    assert plan.pipeline_issue_count == 60
    # 取数窗 [300, 900) 内每槽 10 班
    assert plan.measure_issue_counts() == (40, 0)


def test_build_plan_scales_with_scenario_shape() -> None:
    idle = sched.build_plan(sched.find_scenario("S0"), sched.Timing())
    assert idle.pipeline_issues == ()
    assert idle.query_issues == ()
    single = sched.build_plan(sched.find_scenario("S1"), sched.Timing(pipeline_period_s=30.0))
    assert [len(row) for row in single.pipeline_issues] == [30]
    two_clients = sched.build_plan(sched.make_scenario("SX", 0, 2), sched.Timing(query_period_s=60.0))
    assert [row[0] for row in two_clients.query_issues] == [0.0, 30.0]
    assert two_clients.measure_issue_counts() == (0, 20)


def test_workload_templates_are_distinct_per_run() -> None:
    spec = sched.WorkloadSpec()
    assert spec.tool_name == "file_read"
    # 消息、工具参数、应答三样都带轮次标记：内核重复检查按工具名+参数签名、
    # 应答前 500 字符签名计数，逐轮必须不同才不会被判成重复
    assert spec.message(0, 1) != spec.message(0, 2)
    assert spec.tool_args(1) != spec.tool_args(2)
    assert spec.text(0, 1) != spec.text(0, 2)
    assert spec.tool_args(7) == {"path": ".", "pattern": "r0007*"}
    assert sched.run_tag(0, 7) in spec.message(0, 7)
    assert sched.run_tag(0, 7) in spec.text(0, 7)
    # 同一轮两次渲染结果一致（固定可复现）
    assert spec.message(3, 9) == spec.message(3, 9)
    # 上游时延是固定常量
    assert (spec.ttft_ms, spec.chunks, spec.chunk_interval_ms, spec.tool_rounds) == (3000, 10, 1000, 1)


def test_run_tag_roundtrip() -> None:
    assert sched.run_tag(0, 7) == "BENCH-P00-R0007"
    assert sched.parse_run_tag("xx BENCH-P03-R0128 yy") == (3, 128)
    assert sched.parse_run_tag("没有标记") is None


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"tool_rounds": -1}, "tool_rounds"),
        ({"ttft_ms": -1}, "ttft_ms"),
        ({"chunks": 0}, "chunks"),
        ({"chunk_interval_ms": -1}, "chunk_interval_ms"),
        ({"message_template": "没有标记位"}, "message_template"),
        ({"text_template": "也没有"}, "text_template"),
    ],
)
def test_workload_spec_rejects_inconsistent_values(kwargs: dict[str, object], field: str) -> None:
    with pytest.raises(ValueError, match=field):
        sched.WorkloadSpec(**kwargs)  # type: ignore[arg-type]


def test_stress_scenarios_and_timing_are_registered() -> None:
    shapes = {s.id: (s.pipelines, s.query_clients) for s in sched.STRESS_SCENARIOS}
    assert shapes == {"S5": (8, 0), "S6": (16, 4)}
    assert sched.STRESS_TIMING.warmup_s == 180.0
    assert sched.STRESS_TIMING.measure_s == 420.0
    assert sched.STRESS_RECOVERY_S == 120.0
    # 标准集不被压力场景污染：S0–S4 仍是 5 个（规程 §1 与 §12 分表）
    assert [s.id for s in sched.STANDARD_SCENARIOS] == ["S0", "S1", "S2", "S3", "S4"]
    assert sched.find_stress_scenario("S6").query_clients == 4


def test_stress_plan_builds_with_expected_source_counts() -> None:
    s5 = sched.build_plan(sched.find_stress_scenario("S5"), sched.STRESS_TIMING)
    assert len(s5.pipeline_issues) == 8
    assert len(s5.query_issues) == 0
    s6 = sched.build_plan(sched.find_stress_scenario("S6"), sched.STRESS_TIMING)
    assert len(s6.pipeline_issues) == 16
    assert len(s6.query_issues) == 4
    assert s6.pipeline_issue_count > 0 and s6.query_issue_count > 0
