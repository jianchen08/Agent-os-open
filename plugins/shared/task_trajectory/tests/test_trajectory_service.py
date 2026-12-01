# @feature: FP-0.2.可观测性 任务轨迹时间线·批1 M1 轨迹读面 | @vision: V1 可进化
"""任务轨迹读面的用例层（trajectory_service）测试：三个用例的编排、分页、截断与错误映射。

签发测试（tests/signed/）对每条 AC 已有逐字段判据，这里不重复它，只钉签发测试没有覆盖、
而入口层与前端要依赖的行为：

- 响应能原样过 JSON（入口层直接序列化），且任何层级都不出现工具成败键；
- 多管道时任务级汇总等于各管道明细之和；范围按 (深度, pipeline_id) 排序；
- 游标短路时不读骨架；骨架封顶只留最近的 trace 并标 truncated；
- 分页一页页翻到头不重不漏；列表态与详情态的截断上限不同；
- 检查顺序与失败映射的其余分支（非字符串入参、超上限的整数、库读中途失败、范围成环与截断）。

外部依赖：真的 SQLite（内核 DDL 的临时库）经共享替身 FakeDbRead，契约同式收窄。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.integration]

_PLUGIN_DIR = Path(__file__).resolve().parent.parent  # 插件目录（tests/ 的上一级）
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

import trajectory_core as core  # noqa: E402
import trajectory_queries as queries  # noqa: E402
import trajectory_service as service  # noqa: E402

TENANT = "default"
OTHER_TENANT = "tenant-b"
TASK = "t-1"
ROOT = "root"
_STEP = tuple[str, dict[str, Any], int]
_USAGE = {"input_tokens": 10, "output_tokens": 2, "cached_tokens": 4, "model": "m", "total_tokens": 12}
_OUTCOME_KEYS = {"status", "success", "is_error"}
_OVERVIEW_KEYS = [
    "task_id",
    "unchanged",
    "cursor",
    "server_time_ms",
    "coverage",
    "unavailable_before_ms",
    "scope_truncated",
    "pipelines",
    "intervals",
    "runs",
    "summary",
]


def _call(call_id: str, name: str, arguments: str = '{"command":"ls"}') -> dict[str, Any]:
    return {"id": call_id, "name": name, "args": json.loads(arguments), "arguments": arguments}


def _llm_round(gaps: tuple[int, int, int] = (3, 5, 2), usage: dict[str, Any] | None = None) -> list[_STEP]:
    return [
        ("prepare", {}, gaps[0]),
        ("llm", {"llm_usage": dict(usage)} if usage else {}, gaps[1]),
        ("post", {"core_type": "llm_call"}, gaps[2]),
    ]


def _tool_round(
    gaps: tuple[int, int, int, int, int, int] = (2, 9, 3, 1, 30, 5),
    calls: list[dict[str, Any]] | None = None,
    text: str | None = None,
) -> list[_STEP]:
    batch = calls if calls is not None else [_call("c1", "bash")]
    result_post: dict[str, Any] = {"core_type": "llm_call"}
    if text is not None:
        result_post["tool.formatted_results"] = [{"content": text}]
    return [
        ("prepare", {}, gaps[0]),
        ("llm", {"llm_usage": dict(_USAGE)}, gaps[1]),
        ("post", {"core_type": "tool_execute", "router.last_response_text": "先看目录"}, gaps[2]),
        ("tool_input", {"schema_validated": batch}, gaps[3]),
        ("tool_exec", {"_executed_tool_calls": batch}, gaps[4]),
        ("post", result_post, gaps[5]),
    ]


def _history(count: int) -> list[_STEP]:
    """一段完整 run，内含 count 轮不带工具调用的轮次；每轮三条 trace，轮首 prepare 的 seq 是 1 + 3k。"""
    return [
        ("run_init", {"run_started_at": "x"}, 0),
        *(step for _ in range(count) for step in _llm_round()),
        ("run_finalize", {"run_status": "completed"}, 1),
    ]


def _all_keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | set().union(*(_all_keys(item) for item in value.values()))
    if isinstance(value, list):
        return set().union(*(_all_keys(item) for item in value)) if value else set()
    return set()


def _two_lane_history() -> list[_STEP]:
    return [
        ("run_init", {"run_started_at": "x"}, 0),
        *_tool_round(),
        *_llm_round(),
        ("run_finalize", {"run_status": "failed"}, 1),
    ]


class TestOverview:
    """overview：响应形状、汇总一致性、范围排序、游标短路、骨架封顶、覆盖度。"""

    async def test_full_response_shape_and_scope_summary_equals_sum_of_lanes(self, harness: Any) -> None:
        db = harness.db
        day = 86_400_000
        db.pipeline(ROOT, task_id=TASK, agent_id="agent/root", run_status="failed", created_at_ms=db.T0 - day)
        db.pipeline("child", task_id="task/child", parent=ROOT, agent_id="agent/child")
        db.pipeline("sibling", task_id="task/sibling", parent=ROOT)
        db.traces(ROOT, _two_lane_history())
        db.traces("child", _llm_round(usage=_USAGE))
        db.traces("ancient", [("llm", {}, 0)], base=db.T0 - 2 * day)  # 本租户最早的轨迹早于任务创建
        read, _ = harness.read()

        body = await service.overview(read, TENANT, TASK, None)

        assert list(body) == _OVERVIEW_KEYS
        assert (body["task_id"], body["unchanged"], body["cursor"]) == (
            TASK,
            False,
            f"child:2:completed;{ROOT}:10:failed;sibling:-:completed",
        )
        assert [item["pipeline_id"] for item in body["pipelines"]] == [
            ROOT,
            "child",
            "sibling",
        ]  # (深度, pipeline_id) 升序
        assert [(item["depth"], item["parent_pipeline_id"], item["has_traces"]) for item in body["pipelines"]] == [
            (0, None, True),
            (1, ROOT, True),
            (1, ROOT, False),
        ]
        assert (
            body["pipelines"][0]["agent_id"],
            body["pipelines"][0]["task_status"],
            body["pipelines"][0]["run_status"],
        ) == ("agent/root", "completed", "failed")
        assert (
            body["runs"][ROOT][0]["run_status"],
            body["runs"][ROOT][0]["open"],
            body["runs"][ROOT][0]["end_seq"],
        ) == ("failed", False, 10)
        assert (body["coverage"], body["unavailable_before_ms"], body["scope_truncated"]) == ("complete", None, False)
        assert isinstance(body["server_time_ms"], int)
        assert body["server_time_ms"] > 1_700_000_000_000

        scope, by_pipeline = body["summary"]["scope"], body["summary"]["by_pipeline"]
        assert set(by_pipeline) == set(body["intervals"]) == set(body["runs"]) == {ROOT, "child"}
        for key in (
            "llm_ms",
            "tool_ms",
            "human_wait_ms",
            "framework_ms",
            "idle_ms",
            "active_ms",
            "rounds",
            "input_tokens",
            "output_tokens",
            "cached_tokens",
        ):
            assert scope[key] == sum(lane[key] for lane in by_pipeline.values()), key
        assert (scope["rounds"], scope["input_tokens"], scope["tool_ms"], scope["human_wait_ms"]) == (3, 20, 30, 0)
        assert (by_pipeline[ROOT]["framework_breakdown"]["post"], by_pipeline["child"]["idle_ms"]) == (10, 0)

    async def test_response_round_trips_through_json_and_has_no_outcome_keys(self, harness: Any) -> None:
        harness.db.pipeline(ROOT, task_id=TASK)
        harness.db.traces(ROOT, _two_lane_history())
        read, _ = harness.read()
        body = await service.overview(read, TENANT, TASK, None)
        page = await service.rounds(read, TENANT, TASK, ROOT, None, None)
        detail = await service.round_detail(read, TENANT, TASK, ROOT, 1)
        for payload in (body, page, detail):
            assert json.loads(json.dumps(payload, ensure_ascii=False)) == payload
            assert not _OUTCOME_KEYS & _all_keys(payload)

    async def test_unchanged_cursor_skips_the_skeleton(self, harness: Any) -> None:
        harness.db.pipeline(ROOT, task_id=TASK, run_status="running")
        harness.db.traces(ROOT, [("run_init", {}, 0), ("prepare", {}, 5), ("llm", {}, 10)])
        read, fake = harness.read()
        first = await service.overview(read, TENANT, TASK, None)

        before = len(fake.calls)
        again = await service.overview(read, TENANT, TASK, first["cursor"])
        asked = [call["sql"] for call in fake.calls[before:]]

        assert again == {"task_id": TASK, "unchanged": True, "cursor": f"{ROOT}:2:running"}
        assert {queries.SQL_SKELETON, queries.SQL_LLM_USAGE}.isdisjoint(asked)  # 无变化时不碰表行

    async def test_cursor_follows_run_status_and_new_traces(self, harness: Any) -> None:
        harness.db.pipeline(ROOT, task_id=TASK, run_status="running")
        harness.db.traces(ROOT, [("run_init", {}, 0)])
        read, _ = harness.read()
        stale = (await service.overview(read, TENANT, TASK, None))["cursor"]
        harness.db.set_run_status(ROOT, "suspended")
        after_status = await service.overview(read, TENANT, TASK, stale)
        harness.db.traces(ROOT, [("llm", {}, 4)])
        after_trace = await service.overview(read, TENANT, TASK, after_status["cursor"])
        assert (after_status["cursor"], after_trace["cursor"], after_trace["unchanged"]) == (
            f"{ROOT}:0:suspended",
            f"{ROOT}:1:suspended",
            False,
        )

    async def test_lane_without_traces_has_no_intervals(self, harness: Any) -> None:
        harness.db.pipeline(ROOT, task_id=TASK)
        read, _ = harness.read()
        body = await service.overview(read, TENANT, TASK, None)
        assert body["pipelines"] == [
            {
                "pipeline_id": ROOT,
                "depth": 0,
                "parent_pipeline_id": None,
                "agent_id": "agent/main",
                "task_status": "completed",
                "run_status": "completed",
                "has_traces": False,
                "trace_count": 0,
                "first_seq": None,
                "last_seq": None,
                "truncated": False,
                "span_start_ms": None,
                "span_end_ms": None,
            }
        ]
        assert (body["intervals"], body["runs"], body["summary"]["by_pipeline"]) == ({}, {}, {})
        assert body["summary"]["scope"]["active_ms"] == 0

    async def test_skeleton_keeps_only_the_most_recent_traces(
        self, harness: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """骨架封顶：只取 seq 最大的那些 trace，并标 truncated；末条 seq 仍是真实末条。"""
        monkeypatch.setattr(core, "SKELETON_CAP", 4)
        harness.db.pipeline(ROOT, task_id=TASK)
        harness.db.traces(ROOT, _history(3))  # 11 条：seq 0 到 10
        read, _ = harness.read()
        body = await service.overview(read, TENANT, TASK, None)
        (lane,) = body["pipelines"]
        assert (lane["truncated"], lane["trace_count"], lane["first_seq"], lane["last_seq"]) == (True, 4, 7, 10)
        assert [interval[0] for interval in body["intervals"][ROOT]] == [8, 9, 10]
        assert body["summary"]["scope"]["rounds"] == 1  # 窗口里只剩 seq 7 那一条 prepare 开的轮

    @pytest.mark.parametrize(
        ("setup", "expected"),
        [("missing", "unknown"), ("malformed", "unknown"), ("present", "complete"), ("older than earliest", "partial")],
    )
    async def test_coverage_by_created_at_against_the_tenant_earliest_trace(
        self, harness: Any, setup: str, expected: str
    ) -> None:
        """任务没有创建时刻、或创建时刻早于本租户最早轨迹之外的情形：只有最后一种判部分不可用。"""
        day = 86_400_000
        created = {
            "missing": None,
            "malformed": None,
            "present": harness.db.T0 - day,
            "older than earliest": harness.db.T0 - 3 * day,
        }[setup]
        if setup == "malformed":
            harness.db.pipeline(ROOT, task_id=TASK, created_at_ms=harness.db.T0 - day)
            harness.db.conn.execute(
                "UPDATE pipeline_state SET value = 'not-a-timestamp' WHERE field_key = 'task.created_at'"
            )
        else:
            harness.db.pipeline(ROOT, task_id=TASK, created_at_ms=created)
        harness.db.traces(ROOT, _llm_round())
        harness.db.traces("ancient", [("llm", {}, 0)], base=harness.db.T0 - 2 * day)
        read, _ = harness.read()

        body = await service.overview(read, TENANT, TASK, None)
        unavailable = harness.db.T0 - 2 * day if expected == "partial" else None
        assert (body["coverage"], body["unavailable_before_ms"]) == (expected, unavailable)

    async def test_trace_disappearing_between_queries_is_reported_as_no_traces(self, harness: Any) -> None:
        """末条 seq 读到之后轨迹被清掉（两步之间没有事务）：按没有轨迹报，不出空壳区间。"""
        harness.db.pipeline(ROOT, task_id=TASK)
        harness.db.traces(ROOT, _llm_round())
        read, _ = harness.read()

        async def racy(face: str, sql: str, params: dict[str, Any]) -> dict[str, Any]:
            if sql == queries.SQL_SKELETON:
                return {"status": 200, "body": {"columns": [], "rows": []}}
            return await read(face, sql, params)  # type: ignore[no-any-return]

        body = await service.overview(racy, TENANT, TASK, None)
        assert (body["pipelines"][0]["has_traces"], body["pipelines"][0]["last_seq"], body["intervals"]) == (
            False,
            None,
            {},
        )


class TestRounds:
    """rounds / round_detail：分页不重不漏、before_seq 过滤、两种截断上限、进行中的轮。"""

    @pytest.mark.parametrize("limit", [1, 2, 5, 100])
    async def test_pages_tile_every_round_without_overlap_or_gap(self, harness: Any, limit: int) -> None:
        harness.db.pipeline(ROOT, task_id=TASK)
        harness.db.traces(ROOT, _history(12))
        read, _ = harness.read()
        seen: list[int] = []
        before: int | None = None
        for _ in range(20):  # 上限 20 页，防翻页死循环
            page = await service.rounds(read, TENANT, TASK, ROOT, before, limit)
            seen += [record["round_seq"] for record in page["rounds"]]
            assert [record["round_seq"] for record in page["rounds"]] == sorted(
                record["round_seq"] for record in page["rounds"]
            )  # 页内升序
            before = page["next_before_seq"]
            if before is None:
                break
        every_round = [1 + 3 * index for index in range(12)]
        assert sorted(seen) == every_round  # 页间倒序、页内升序：并集不重不漏
        assert len(seen) == len(every_round)
        assert (page["task_id"], page["pipeline_id"], len(page)) == (TASK, ROOT, 4)

    async def test_before_seq_filters_strictly_and_limit_defaults_to_100(self, harness: Any) -> None:
        harness.db.pipeline(ROOT, task_id=TASK)
        harness.db.traces(ROOT, _history(103))
        read, _ = harness.read()
        default = await service.rounds(read, TENANT, TASK, ROOT, None, None)
        ahead = await service.rounds(read, TENANT, TASK, ROOT, 999, 3)
        exact = await service.rounds(read, TENANT, TASK, ROOT, 7, 5)  # before_seq 本身那一轮不返回
        assert (len(default["rounds"]), default["next_before_seq"]) == (100, 1 + 3 * 3)
        assert [record["round_seq"] for record in ahead["rounds"]] == [301, 304, 307]
        assert [record["round_seq"] for record in exact["rounds"]] == [1, 4]

    async def test_lane_without_traces_gives_an_empty_page(self, harness: Any) -> None:
        harness.db.pipeline(ROOT, task_id=TASK)
        read, _ = harness.read()
        assert await service.rounds(read, TENANT, TASK, ROOT, None, None) == {
            "task_id": TASK,
            "pipeline_id": ROOT,
            "rounds": [],
            "next_before_seq": None,
        }

    async def test_list_and_detail_use_different_caps(self, harness: Any) -> None:
        arguments = '{"command":"' + "x" * 70_000 + '"}'
        text = "y" * 25_000
        harness.db.pipeline(ROOT, task_id=TASK)
        harness.db.traces(ROOT, [("run_init", {}, 0), *_tool_round(calls=[_call("big", "bash", arguments)], text=text)])
        read, _ = harness.read()
        (listed,) = (await service.rounds(read, TENANT, TASK, ROOT, None, None))["rounds"]
        detail = await service.round_detail(read, TENANT, TASK, ROOT, 1)
        for record, size in ((listed, 800), (detail, 65_536)):
            tool = record["tools"][0]
            assert (len(tool["arguments"]), tool["arguments_truncated"], tool["arguments_chars"]) == (
                size,
                True,
                len(arguments),
            )
        assert (len(listed["tools"][0]["formatted"]), len(detail["tools"][0]["formatted"])) == (800, 20_000)
        assert (listed["tools"][0]["formatted_chars"], detail["tools"][0]["formatted_truncated"]) == (25_000, True)
        assert (listed["narration"], detail["narration"]) == ("先看目录", "先看目录")

    async def test_round_still_running_has_only_a_start(self, harness: Any) -> None:
        harness.db.pipeline(ROOT, task_id=TASK, run_status="running")
        harness.db.traces(ROOT, [("run_init", {}, 0), *_tool_round(), ("prepare", {}, 2), ("llm", {}, 7)])
        read, _ = harness.read()
        records = (await service.rounds(read, TENANT, TASK, ROOT, None, None))["rounds"]
        detail = await service.round_detail(read, TENANT, TASK, ROOT, records[-1]["round_seq"])
        assert (len(records), records[0]["end_ms"] is None, records[1]["end_ms"], detail["end_ms"]) == (
            2,
            False,
            None,
            None,
        )
        assert records[1]["timing"]["llm_ms"] == 7
        assert records[1]["timing"]["post_ms"] is None  # post 还没收口

    async def test_dispatch_title_survives_list_truncation(self, harness: Any) -> None:
        arguments = '{"goal_description":"' + "甲" * 1_000 + '","goal_title":"标题在截断点之后"}'
        harness.db.pipeline(ROOT, task_id=TASK)
        harness.db.traces(ROOT, [("run_init", {}, 0), *_tool_round(calls=[_call("s", "task_submit", arguments)])])
        read, _ = harness.read()
        (record,) = (await service.rounds(read, TENANT, TASK, ROOT, None, None))["rounds"]
        assert (record["flags"], record["dispatch"], record["tools"][0]["arguments_truncated"]) == (
            ["dispatch"],
            [{"goal_title": "标题在截断点之后"}],
            True,
        )


class TestErrors:
    """检查顺序、入参格式、失败映射的其余分支。"""

    @pytest.mark.parametrize("endpoint", ["overview", "rounds", "round_detail"])
    @pytest.mark.parametrize(
        ("mode", "reason"), [("fail", "storage_error"), ("unmapped", "storage_error"), ("none", "storage_unavailable")]
    )
    async def test_storage_failures_are_503_on_every_endpoint(
        self, harness: Any, endpoint: str, mode: str, reason: str
    ) -> None:
        harness.db.pipeline(ROOT, task_id=TASK)
        harness.db.traces(ROOT, _history(1))
        broken, _ = harness.read(fail=RuntimeError("通道异常") if mode == "fail" else None)
        if mode == "unmapped":
            broken = harness.unmapped()  # 契约回 403 信封：不是 200
        if mode == "none":
            broken = None  # 库读能力未注入
        call, extra = {
            "overview": (service.overview, (None,)),
            "rounds": (service.rounds, (ROOT, None, None)),
            "round_detail": (service.round_detail, (ROOT, 1)),
        }[endpoint]
        with pytest.raises(service.TrajectoryError) as caught:
            await call(broken, TENANT, TASK, *extra)
        assert (caught.value.status, caught.value.reason, caught.value.message != "") == (503, reason, True)

    async def test_check_order_tenant_then_format_then_task_then_pipeline_then_round(self, harness: Any) -> None:
        harness.db.pipeline(ROOT, task_id=TASK)
        harness.db.pipeline("stranger", task_id="task/stranger")
        harness.db.traces(ROOT, _history(1))
        read, fake = harness.read()
        attempts = (
            (service.overview, (None, "", None)),
            (service.rounds, ("", "", ROOT, None, 0)),
            (service.overview, (TENANT, "no-such-task", None)),
            (service.rounds, (TENANT, "no-such-task", "stranger", None, None)),
            (service.rounds, (TENANT, TASK, "stranger", None, None)),
            (service.round_detail, (TENANT, TASK, ROOT, -1)),
            (service.round_detail, (TENANT, TASK, ROOT, 0)),
            (service.round_detail, (TENANT, TASK, ROOT, 5)),
        )
        reported: list[tuple[int, str]] = []
        calls_after_each: list[int] = []
        for call, extra in attempts:
            with pytest.raises(service.TrajectoryError) as caught:
                await call(read, *extra)
            reported.append((caught.value.status, caught.value.reason))
            calls_after_each.append(len(fake.calls))
        assert reported == [
            (403, "missing_tenant"),
            (403, "missing_tenant"),
            (404, "task_not_found"),
            (404, "task_not_found"),
            (404, "pipeline_not_in_scope"),
            (400, "invalid_round_seq"),
            (404, "round_not_found"),  # 0 是合法格式（裁定 R-4 更正），夹具里没有 seq 0 那一轮
            (404, "round_not_found"),
        ]
        # 缺租户与格式错误零查询；任务定位 1 次；解析范围 = 定位 + 子管道 + 标量键（3 次）；
        # 再取一轮 = 末条 seq + 骨架（再 2 次）。
        assert calls_after_each == [0, 0, 1, 2, 5, 5, 10, 15]

    @pytest.mark.parametrize(
        ("value", "reason"),
        [
            (7, "invalid_task_id"),
            (None, "invalid_task_id"),
            ("x" * 129, "invalid_task_id"),
            ("a\x00b", "invalid_task_id"),
            ("a\x1fb", "invalid_task_id"),
        ],
    )
    async def test_task_id_shapes(self, harness: Any, value: Any, reason: str) -> None:
        harness.db.pipeline(ROOT, task_id=TASK)
        read, fake = harness.read()
        with pytest.raises(service.TrajectoryError) as caught:
            await service.overview(read, TENANT, value, None)
        assert (caught.value.status, caught.value.reason, fake.calls) == (400, reason, [])

    @pytest.mark.parametrize("tenant", [None, "", 7])
    async def test_tenant_must_be_a_non_empty_string(self, harness: Any, tenant: Any) -> None:
        read, fake = harness.read()
        with pytest.raises(service.TrajectoryError) as caught:
            await service.round_detail(read, tenant, TASK, ROOT, 1)
        assert (caught.value.status, caught.value.reason, fake.calls) == (403, "missing_tenant", [])

    @pytest.mark.parametrize(
        ("kwargs", "reason"),
        [
            ({"before_seq": True}, "invalid_before_seq"),
            ({"before_seq": 2.0}, "invalid_before_seq"),
            ({"before_seq": "1e3"}, "invalid_before_seq"),
            ({"before_seq": " 1"}, "invalid_before_seq"),
            ({"before_seq": 2**63}, "invalid_before_seq"),
            ({"limit": True}, "invalid_limit"),
            ({"limit": 10**20}, "invalid_limit"),
            ({"limit": 201}, "invalid_limit"),
            ({"limit": "201"}, "invalid_limit"),
            ({"limit": "-3"}, "invalid_limit"),
            ({"limit": ""}, "invalid_limit"),
        ],
    )
    async def test_numeric_arguments_that_are_not_usable_integers(
        self, harness: Any, kwargs: dict[str, Any], reason: str
    ) -> None:
        harness.db.pipeline(ROOT, task_id=TASK)
        read, _ = harness.read()
        with pytest.raises(service.TrajectoryError) as caught:
            await service.rounds(read, TENANT, TASK, ROOT, kwargs.get("before_seq"), kwargs.get("limit", 100))
        assert (caught.value.status, caught.value.reason) == (400, reason)

    @pytest.mark.parametrize("round_seq", [None, "", -1, 2.5, "abc", True, "+1", "-1", " 1", "1.0"])
    async def test_round_seq_must_be_a_non_negative_integer(self, harness: Any, round_seq: Any) -> None:
        harness.db.pipeline(ROOT, task_id=TASK)
        read, _ = harness.read()
        with pytest.raises(service.TrajectoryError) as caught:
            await service.round_detail(read, TENANT, TASK, ROOT, round_seq)
        assert (caught.value.status, caught.value.reason) == (400, "invalid_round_seq")

    @pytest.mark.parametrize("round_seq", [0, "0"])
    async def test_round_seq_zero_is_valid_format(self, harness: Any, round_seq: Any) -> None:
        """裁定 R-4 更正：traces 的 seq 从 0 起，0 是合法轮号；夹具里没有这一轮时是 404。"""
        harness.db.pipeline(ROOT, task_id=TASK)
        harness.db.traces(ROOT, _history(1))
        read, _ = harness.read()
        with pytest.raises(service.TrajectoryError) as caught:
            await service.round_detail(read, TENANT, TASK, ROOT, round_seq)
        assert (caught.value.status, caught.value.reason) == (404, "round_not_found")

    async def test_legacy_pipeline_first_round_has_round_seq_zero(self, harness: Any) -> None:
        """首条 trace 是 llm 的遗留管道：首轮 round_seq=0，详情取得到。"""
        harness.db.pipeline(ROOT, task_id=TASK)
        harness.db.traces(ROOT, [("llm", {"llm_usage": dict(_USAGE)}, 5), ("post", {"core_type": "llm_call"}, 1)])
        read, _ = harness.read()
        detail = await service.round_detail(read, TENANT, TASK, ROOT, 0)
        # 首条 trace 没有前驱、不成区间：llm 那一段没有时长（null），post 段是 1
        assert (
            detail["round_seq"],
            detail["usage"]["model"],
            detail["timing"]["llm_ms"],
            detail["timing"]["post_ms"],
        ) == (0, "m", None, 1)

    @pytest.mark.parametrize("pipeline_id", [None, 7, "", "a\x00b", "x" * 129])
    async def test_pipeline_id_shape_errors_are_invalid_pipeline_id(self, harness: Any, pipeline_id: Any) -> None:
        harness.db.pipeline(ROOT, task_id=TASK)
        read, fake = harness.read()
        with pytest.raises(service.TrajectoryError) as caught:
            await service.rounds(read, TENANT, TASK, pipeline_id, None, None)
        assert (caught.value.status, caught.value.reason, fake.calls) == (400, "invalid_pipeline_id", [])

    async def test_pipeline_id_format_precedes_task_existence(self, harness: Any) -> None:
        """检查顺序：入参格式先于任务存在——pipeline_id 非法时任务不存在也不查库。"""
        read, fake = harness.read()
        with pytest.raises(service.TrajectoryError) as caught:
            await service.round_detail(read, TENANT, "no-such-task", "", 1)
        assert (caught.value.status, caught.value.reason, fake.calls) == (400, "invalid_pipeline_id", [])

    async def test_pipeline_outside_the_task_scope(self, harness: Any) -> None:
        harness.db.pipeline(ROOT, task_id=TASK)
        harness.db.pipeline("stranger", task_id="task/stranger")
        read, _ = harness.read()
        with pytest.raises(service.TrajectoryError) as caught:
            await service.rounds(read, TENANT, TASK, "stranger", None, None)
        assert (caught.value.status, caught.value.reason) == (404, "pipeline_not_in_scope")

    async def test_numeric_strings_are_accepted(self, harness: Any) -> None:
        harness.db.pipeline(ROOT, task_id=TASK)
        harness.db.traces(ROOT, _history(3))
        read, _ = harness.read()
        page = await service.rounds(read, TENANT, TASK, ROOT, "4", "2")
        detail = await service.round_detail(read, TENANT, TASK, ROOT, "1")
        assert ([record["round_seq"] for record in page["rounds"]], detail["round_seq"]) == ([1], 1)

    @pytest.mark.parametrize("cursor", ["not-a-cursor", "", "a:2", 7])
    async def test_malformed_cursor_is_rejected_before_any_query(self, harness: Any, cursor: Any) -> None:
        harness.db.pipeline(ROOT, task_id=TASK)
        harness.db.traces(ROOT, _history(1))
        read, fake = harness.read()
        with pytest.raises(service.TrajectoryError) as caught:
            await service.overview(read, TENANT, TASK, cursor)
        assert (caught.value.status, caught.value.reason, fake.calls) == (400, "invalid_cursor", [])

    async def test_lineage_cycle_is_taken_once_and_depth_is_capped(
        self, harness: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(core, "MAX_SCOPE_DEPTH", 2)
        db = harness.db
        db.pipeline(ROOT, task_id=TASK, parent="a")  # 成环：root 的父是自己的后代
        db.pipeline("a", task_id="task/a", parent=ROOT)
        db.pipeline("b", task_id="task/b", parent="a")
        db.pipeline("c", task_id="task/c", parent="b")
        db.traces(ROOT, _llm_round())
        read, _ = harness.read()
        body = await service.overview(read, TENANT, TASK, None)
        assert [(item["pipeline_id"], item["depth"], item["parent_pipeline_id"]) for item in body["pipelines"]] == [
            (ROOT, 0, None),
            ("a", 1, ROOT),
            ("b", 2, "a"),
        ]
        assert body["scope_truncated"] is True

    async def test_exact_depth_limit_is_not_truncation(self, harness: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(core, "MAX_SCOPE_DEPTH", 1)
        db = harness.db
        db.pipeline(ROOT, task_id=TASK)
        db.pipeline("a", task_id="task/a", parent=ROOT)
        read, _ = harness.read()
        body = await service.overview(read, TENANT, TASK, None)
        assert (len(body["pipelines"]), body["scope_truncated"]) == (2, False)

    async def test_other_tenant_never_sees_this_task(self, harness: Any) -> None:
        harness.db.pipeline(ROOT, task_id=TASK)
        harness.db.traces(ROOT, _history(1))
        read, fake = harness.read(OTHER_TENANT)
        with pytest.raises(service.TrajectoryError) as caught:
            await service.round_detail(read, OTHER_TENANT, TASK, ROOT, 1)
        assert (caught.value.status, caught.value.reason) == (404, "task_not_found")
        assert fake.calls[0]["_authorization"] == "Bearer tok-tenant-b"  # 身份随可调用对象带入，租户不由调用方指派
