# @feature: FP-0.2.可观测性 任务轨迹时间线·批1 M1 轨迹读面 | @vision: V1 可进化
"""任务轨迹读面的查询层（trajectory_queries）集成测试：真 SQL 落在按内核 DDL 建的临时库上。

外部依赖只有一个：真的 SQLite（建表语句取自内核 schema.rs）。db-read 用共享测试替身
FakeDbRead，按契约把 SQL 包一层租户收窄再执行——「投影了真实租户列」「内层带租户谓词」
这些契约要求在这里是被真跑出来的，不是读源码推断的。

四组判据：
- 查询的返回形状与取值（范围、骨架、末条 seq、最早轨迹、token 合计、轮窗口）；
- 租户收窄：他租户的行对本租户不可见；
- 失败不回空：能力未注入 / 调用抛错 / 信封非 200 / 信封异形，一律 ReadFailure；
- SQL 纪律：每条常量以 select 起头、不含分号（契约的语句级校验）；patch_data 只作
  json_extract / json_each / length 的实参；原形与包装形的执行计划都走索引。
"""

from __future__ import annotations

import itertools
import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.integration]

_PLUGIN_DIR = Path(__file__).resolve().parent.parent  # 插件目录（tests/ 的上一级）
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

import trajectory_core as core  # noqa: E402
import trajectory_queries as queries  # noqa: E402

TENANT = "default"
OTHER_TENANT = "tenant-b"

_CONST_NAME = re.compile(r"_?[A-Z][A-Z0-9_]*")
_SQL_HEAD = re.compile(r"(?is)^\s*select\b")
_SQL_TABLE = re.compile(r"(?is)\bfrom\s+(?:traces|pipeline_state)\b")
_FRAGMENT_HEAD = re.compile(r"(?i)(?:json_extract|json_each|length)\s*\(\s*(?:[a-z_][a-z0-9_]*\s*\.\s*)?$")
_PATCH_DATA = re.compile(r"(?<![\w$.])patch_data\b")
_PLACEHOLDER = re.compile(r"(?<![:\w]):([A-Za-z_][A-Za-z0-9_]*)")
_SQL_STRING = re.compile(r"'(?:[^']|'')*'")
_INDEX_USE = re.compile(r"\bUSING (?:COVERING )?INDEX\b")
_FULL_SCAN = re.compile(r"\bSCAN\s+(?:traces|pipeline_state|t)\b")
_STEP = tuple[str, dict[str, Any], int]


def _sql_constants() -> dict[str, str]:
    """模块里长得像 SQL 的大写常量（与签发测试的发现口径一致：按内容，不按名字）。"""
    return {
        name: value
        for name, value in vars(queries).items()
        if isinstance(value, str)
        and _CONST_NAME.fullmatch(name)
        and _SQL_HEAD.match(value)
        and _SQL_TABLE.search(value)
    }


def _call(call_id: str, name: str, arguments: str = '{"command":"ls"}') -> dict[str, Any]:
    return {"id": call_id, "name": name, "args": json.loads(arguments), "arguments": arguments}


def _usage(model: str = "m") -> dict[str, Any]:
    return {"input_tokens": 10, "output_tokens": 2, "cached_tokens": 4, "model": model}


_LONG_TEXT = "x" * 1_000
_ONE_TOOL_ROUND: list[_STEP] = [
    ("post", {"core_type": "llm_call", "context.todo_text": "- [ ] 甲"}, 5),
    ("prepare", {}, 5),
    ("llm", {"llm_usage": _usage(), "track.messages_chars": 321}, 5),
    ("post", {"core_type": "tool_execute", "router.last_response_text": "先看", "router.tool_fail_streak": {"bash": 1}}, 5),
    ("tool_exec", {"_executed_tool_calls": [_call("call_a", "bash"), _call("call_b", "file_read")], "_full_tool_results": {"items": [{"chars": 551}, {"chars": 12}]}}, 5),
    ("tool_input", {"schema_validated": [_call("call_a", "bash")]}, 5),
    ("post", {"core_type": "llm_call", "tool.formatted_results": [{"content": _LONG_TEXT}, {"content": "短"}], "context.todo_text": "- [x] 甲"}, 5),
]  # fmt: skip


def _bind_values(sql: str) -> Iterator[dict[str, Any]]:
    """给一条 SQL 的占位符配值：按语义配已知的，其余逐种试。"""
    known: dict[str, Any] = {}
    unknown: list[str] = []
    for name in _PLACEHOLDER.findall(_SQL_STRING.sub("''", sql)):
        if name in known or name in unknown:
            continue
        if name == "__tenant__" or name in ("t", "tt") or "tenant" in name:
            known[name] = TENANT
        elif name in ("from_seq", "hi", "lo") or "seq" in name:
            known[name] = 1
        elif name == "cap":
            known[name] = 800
        elif name == "ids":
            known[name] = '["p0001"]'
        else:
            unknown.append(name)
    for pick in itertools.product(("p0001", 1), repeat=len(unknown)):
        yield {**known, **dict(zip(unknown, pick, strict=True))}


class TestScopeQueries:
    """范围查询：任务定位、子管道、标量键——都按租户收窄。"""

    async def test_task_pipeline_and_children_are_tenant_scoped(self, harness: Any) -> None:
        db = harness.db
        db.pipeline("root", task_id="t-1")
        db.pipeline("a", task_id="task/a", parent="root")
        db.pipeline("b", task_id="task/b", parent="a")
        db.pipeline("alien", task_id="t-1", parent="nowhere", tenant=OTHER_TENANT)
        read, fake = harness.read()

        assert await queries.fetch_task_pipeline(read, TENANT, "t-1") == "root"
        assert await queries.fetch_task_pipeline(read, TENANT, "no-such") is None
        assert [await queries.fetch_children(read, TENANT, parent) for parent in ("root", "a", "b")] == [
            ["a"],
            ["b"],
            [],
        ]
        assert fake.calls[0] == {
            "face": "pipeline_state",
            "sql": queries.SQL_TASK_PIPELINE,
            "params": {"t": TENANT, "task_id": "t-1"},
            "_authorization": "Bearer tok-default",
        }
        other, _ = harness.read(OTHER_TENANT)
        assert await queries.fetch_task_pipeline(other, OTHER_TENANT, "t-1") == "alien"
        assert await queries.fetch_children(other, OTHER_TENANT, "root") == []

    async def test_special_characters_only_reach_sql_as_bound_values(self, harness: Any) -> None:
        odd_id = "t'x;y\"\\z"
        harness.db.pipeline("odd", task_id=odd_id)
        read, _ = harness.read()
        assert await queries.fetch_task_pipeline(read, TENANT, odd_id) == "odd"
        assert await queries.fetch_task_pipeline(read, TENANT, "x' OR '1'='1") is None

    async def test_pipeline_fields_return_only_the_declared_keys(self, harness: Any) -> None:
        created = harness.db.T0 - 5_000
        harness.db.pipeline("root", task_id="t-1", created_at_ms=created, run_status="running", agent_id="agent/root")
        harness.db.pipeline("a", parent="root")
        read, fake = harness.read()

        fields = await queries.fetch_pipeline_fields(read, TENANT, ["root", "a", "ghost"])
        assert fields == {
            "root": {
                "task.status": "completed",
                "agent.id": "agent/root",
                "run_status": "running",
                "task.created_at": harness.db.ts(created, 6),
            },
            "a": {
                "task.status": "completed",
                "agent.id": "agent/main",
                "run_status": "completed",
            },
        }  # task.id 与血缘键不在取用面内；没有行的管道不出现
        asked_pipelines = [call["params"]["p"] for call in fake.calls]
        assert asked_pipelines == ["root", "a", "ghost"]  # 每管道一条等值点查（并发）
        assert len({call["sql"] for call in fake.calls}) == 1  # 同一条常量
        assert await queries.fetch_pipeline_fields(read, TENANT, []) == {}
        assert len(fake.calls) == 3  # 空列表不追加查询


class TestTraceQueries:
    """traces 查询：最早轨迹、末条 seq、骨架、token 合计。"""

    async def test_earliest_trace_is_per_tenant(self, harness: Any) -> None:
        early, late = harness.db.T0 - 50_000, harness.db.T0 + 50_000
        harness.db.traces("p", [("llm", {}, 0)], base=late)
        harness.db.traces("old", [("llm", {}, 0)], base=early)
        harness.db.traces("alien", [("llm", {}, 0)], base=early - 999_999, tenant=OTHER_TENANT)
        read, _ = harness.read()
        other, _ = harness.read(OTHER_TENANT)
        assert await queries.fetch_earliest_trace_ms(read, TENANT) == early
        assert await queries.fetch_earliest_trace_ms(other, OTHER_TENANT) == early - 999_999

    async def test_earliest_trace_is_none_without_any_trace(self, harness: Any) -> None:
        read, _ = harness.read()
        assert await queries.fetch_earliest_trace_ms(read, TENANT) is None

    async def test_last_seq_reads_the_tail_only(self, harness: Any) -> None:
        harness.db.traces("p", [("prepare", {}, 0), ("llm", {}, 0), ("post", {}, 0)])
        read, _ = harness.read()
        assert await queries.fetch_last_seq(read, TENANT, "p") == 2
        assert await queries.fetch_last_seq(read, TENANT, "silent") is None

    async def test_skeleton_carries_time_and_the_two_payloads(self, harness: Any) -> None:
        steps: list[_STEP] = [
            ("run_init", {"run_started_at": "x"}, 0),
            (
                "tool_input",
                {"schema_validated": [_call("c1", "bash"), _call("c2", "human_interaction")], "tool_action_stats": {}},
                1_000,
            ),
            ("prepare", {"tool_schemas": []}, 2_000),
            ("tool_input", {"tool_action_stats": {"bash||prefill_rejected": 1}}, 500),
            ("run_finalize", {"run_status": "completed"}, 1_000),
        ]
        harness.db.traces("p", steps)
        read, fake = harness.read()

        t0 = harness.db.T0
        assert await queries.fetch_skeleton(read, TENANT, "p", 0) == [
            core.Trace(0, "run_init", t0),
            core.Trace(1, "tool_input", t0 + 1_000, tool_names=("bash", "human_interaction")),
            core.Trace(2, "prepare", t0 + 3_000),
            core.Trace(3, "tool_input", t0 + 3_500),  # 没有 schema_validated：本批工具名为空
            core.Trace(4, "run_finalize", t0 + 4_500, run_status="completed"),
        ]
        assert [trace.seq for trace in await queries.fetch_skeleton(read, TENANT, "p", 2)] == [2, 3, 4]
        assert fake.calls[-1]["params"] == {"p": "p", "t": TENANT, "from_seq": 2}

    async def test_traces_of_other_tenant_are_invisible(self, harness: Any) -> None:
        harness.db.traces("p", [("llm", {}, 0)], tenant=OTHER_TENANT)
        read, _ = harness.read()
        assert await queries.fetch_skeleton(read, TENANT, "p", 0) == []
        assert await queries.fetch_last_seq(read, TENANT, "p") is None

    async def test_llm_usage_sums_tokens_from_from_seq(self, harness: Any) -> None:
        steps: list[_STEP] = [
            ("llm", {"llm_usage": _usage()}, 0),
            ("llm", {}, 0),
            ("llm", {"llm_usage": {"input_tokens": 5, "cached_tokens": 1}}, 0),
            ("post", {}, 0),
        ]
        harness.db.traces("p", steps)
        read, _ = harness.read()
        assert await queries.fetch_llm_usage(read, TENANT, "p", 0) == {
            "input_tokens": 15,
            "output_tokens": 2,
            "cached_tokens": 5,
        }
        assert await queries.fetch_llm_usage(read, TENANT, "p", 2) == {
            "input_tokens": 5,
            "output_tokens": 0,
            "cached_tokens": 1,
        }


class TestRoundWindow:
    """轮窗口：五个范围查询的返回形状、截断上限、清单前驱。"""

    async def test_rows_are_grouped_by_seq_with_calls_parsed_from_the_array(self, harness: Any) -> None:
        """调用/结果/返回文本三个数组整键取回、按 seq 归组、下标与截断在解析层完成。"""
        harness.db.traces("p", _ONE_TOOL_ROUND)
        read, fake = harness.read()

        window = await queries.fetch_round_window(read, TENANT, "p", 1, 6, core.LIST_CAPS)
        assert window.posts == {
            3: core.PostRow(3, "tool_execute", "先看", '{"bash":1}', None, None),
            6: core.PostRow(6, "llm_call", None, None, None, None),
        }
        assert [
            (call.index, call.call_id, call.name, call.arguments, call.arguments_chars, call.goal_title)
            for call in window.calls[4]
        ] == [
            (0, "call_a", "bash", '{"command":"ls"}', 16, None),
            (1, "call_b", "file_read", '{"command":"ls"}', 16, None),
        ]
        assert window.result_chars == {4: {0: 551, 1: 12}}
        assert window.formatted == {6: {0: core.FormattedText("x" * 800, 1_000), 1: core.FormattedText("短", 1)}}
        assert window.llm == {2: core.LlmRow(2, _usage(), 321)}
        assert window.todo == [(6, "- [x] 甲")]  # 窗口首条带键是 seq 6；紧邻前驱（seq 5）不带键：无前驱
        asked = {call["sql"]: call["params"] for call in fake.calls}
        assert all("cap" not in params for params in asked.values())  # 截断在解析层做，SQL 无 cap 占位

    async def test_detail_caps_keep_more_text(self, harness: Any) -> None:
        harness.db.traces("p", _ONE_TOOL_ROUND)
        read, _ = harness.read()
        window = await queries.fetch_round_window(read, TENANT, "p", 1, 6, core.DETAIL_CAPS)
        assert window.formatted[6][0] == core.FormattedText(_LONG_TEXT, 1_000)

    async def test_window_starting_at_zero_has_no_lookback(self, harness: Any) -> None:
        harness.db.traces("p", _ONE_TOOL_ROUND)
        read, fake = harness.read()

        window = await queries.fetch_round_window(read, TENANT, "p", 0, 6, core.LIST_CAPS)
        assert window.todo == [(0, "- [ ] 甲"), (6, "- [x] 甲")]  # 首条带键 seq 为 0：不发前驱查询
        assert len(fake.calls) == 5  # 五个范围查询

    async def test_array_json_that_is_not_a_list_is_dropped(self) -> None:
        """整键取回的 JSON 不是数组（异形/键缺席）：该 trace 不产出调用与文本条目。"""

        async def canned(face: str, sql: str, params: dict[str, Any]) -> dict[str, Any]:
            del face, params
            rows = {
                queries.SQL_WINDOW_POSTS: [],
                queries.SQL_WINDOW_CALLS: [
                    [4, '{"boom": 1}', TENANT],  # 不是数组
                    [5, None, TENANT],  # 键缺席
                    [
                        6,
                        '[{"id":"a","name":"task_submit","args":{"goal_title":"写方案"}},'
                        '{"id":"b","name":"bash","arguments":"{}"},'
                        '["不是对象"],'
                        '{"id":"c","name":"file_read","args":"不是对象"}]',
                        TENANT,
                    ],
                ],
                queries.SQL_WINDOW_RESULT_CHARS: [[6, '[{"chars": 7}]', TENANT]],
                queries.SQL_WINDOW_FORMATTED: [
                    [
                        6,
                        '[{"content": "长文本"}, {"no_content": 1}, {"content": 7}, ["不是对象"], {"content": "很长很长超出上限"}]',
                        TENANT,
                    ]
                ],
                queries.SQL_WINDOW_LLM: [],
            }
            return {"status": 200, "body": {"columns": [], "rows": rows[sql]}}

        window = await queries.fetch_round_window(canned, TENANT, "p", 2, 6, (5, 5))
        # 数组里不是对象的项跳过但下标保位；args 不是对象时 goal_title 为 None。
        assert [(seq, [call.index for call in calls]) for seq, calls in window.calls.items()] == [(6, [0, 1, 3])]
        assert (window.calls[6][0].goal_title, window.calls[6][0].arguments, window.calls[6][0].arguments_chars) == (
            "写方案",
            '{"goa',
            21,
        )  # 无 arguments 键：用 args 的 JSON 文本（ensure_ascii=False）
        assert (window.calls[6][1].call_id, window.calls[6][1].arguments, window.calls[6][1].arguments_chars) == (
            "b",
            "{}",
            2,
        )
        assert (window.calls[6][2].call_id, window.calls[6][2].goal_title, window.calls[6][2].index) == ("c", None, 3)
        assert window.result_chars == {6: {0: 7}}
        assert window.formatted == {
            6: {
                0: core.FormattedText("长文本", 3),
                1: core.FormattedText(None, None),  # 缺 content 键：产出 None 保位
                # content 不是字符串的项跳过（下标 3 缺席）；下标 4 超出上限截断
                4: core.FormattedText("很长很长超", 8),
            }
        }

    async def test_adjacent_prev_with_todo_text_joins_the_pairing(self, harness: Any) -> None:
        """窗口首条带键 trace 的紧邻前驱也带键：作为配对的前驱取回（跨窗口边界相邻配对）。"""
        new_text = "- [x] 旧\n- [ ] 新"
        steps = [
            ("post", {"core_type": "llm_call", "context.todo_text": "- [ ] 旧"}, 1),
            ("post", {"core_type": "llm_call", "context.todo_text": "- [x] 旧"}, 1),
            ("prepare", {}, 1),
            ("post", {"core_type": "llm_call", "context.todo_text": new_text}, 1),
        ]
        harness.db.traces("p", steps)
        read, fake = harness.read()

        # 窗口从 seq 1 开始：seq 1 的紧邻前驱（seq 0）带键 → 进配对序列
        window = await queries.fetch_round_window(read, TENANT, "p", 1, 3, core.LIST_CAPS)
        assert window.todo == [(0, "- [ ] 旧"), (1, "- [x] 旧"), (3, new_text)]
        # seq 3 的前一条是 prepare（seq 2）不带键：窗口含 seq 2 时 seq 3 无前驱
        inside = await queries.fetch_round_window(read, TENANT, "p", 2, 3, core.LIST_CAPS)
        assert inside.todo == [(3, new_text)]
        assert fake.calls[-1]["params"]["prev_seq"] == 2  # 前驱查询按 seq-1 精确点查

    async def test_dotted_top_level_keys_need_a_quoted_json_path(self, harness: Any) -> None:
        """名字带点的顶层键：不加引号的 JSON 路径是两级路径，取出来恒为空。"""
        patch = {
            "core_type": "tool_execute",
            "router.last_response_text": "先看",
            "context.todo_text": "- [ ] 甲",
            "track.messages_chars": 7,
        }
        harness.db.traces("p", [("post", patch, 0)])
        read, _ = harness.read()

        window = await queries.fetch_round_window(read, TENANT, "p", 0, 0, core.LIST_CAPS)
        assert (window.posts[0].narration, window.todo) == ("先看", [(0, "- [ ] 甲")])
        quoted = harness.db.conn.execute(
            "SELECT json_extract(patch_data, '$.\"router.last_response_text\"'), json_extract(patch_data, '$.\"track.messages_chars\"') FROM traces"
        ).fetchone()
        unquoted = harness.db.conn.execute(
            "SELECT json_extract(patch_data, '$.router.last_response_text'), json_extract(patch_data, '$.track.messages_chars') FROM traces"
        ).fetchone()
        assert (quoted, unquoted) == (("先看", 7), (None, None))


class TestReadFailure:
    """库读拿不到行时一律抛 ReadFailure，不回空。"""

    @pytest.mark.parametrize(
        ("kind", "reason"),
        [
            ("not injected", "storage_unavailable"),
            ("raises", "storage_error"),
            ("non-200 envelope", "storage_error"),
            ("malformed envelope", "storage_error"),
            ("not a dict", "storage_error"),
        ],
    )
    async def test_failures_map_to_their_reason(self, harness: Any, kind: str, reason: str) -> None:
        async def malformed(face: str, sql: str, params: dict[str, Any]) -> dict[str, Any]:
            del face, sql, params
            return {"status": 200, "body": {"columns": []}}

        async def not_a_dict(face: str, sql: str, params: dict[str, Any]) -> None:
            del face, sql, params

        raising, _ = harness.read(fail=RuntimeError("通道异常"))
        broken: Any = {
            "not injected": None,
            "raises": raising,
            "non-200 envelope": harness.unmapped(),
            "malformed envelope": malformed,
            "not a dict": not_a_dict,
        }[kind]
        with pytest.raises(queries.ReadFailure) as caught:
            await queries.fetch_last_seq(broken, TENANT, "p")
        assert (caught.value.reason, caught.value.message) == (reason, str(caught.value))


class TestSqlDiscipline:
    """SQL 常量满足契约的语句级校验与投影纪律；执行计划走索引。"""

    @pytest.mark.parametrize("name", sorted(_sql_constants()))
    def test_statement_rules(self, name: str) -> None:
        sql = _sql_constants()[name]
        assert sql.strip().lower().startswith("select")  # 契约只收以 select 起头的单条语句
        assert ";" not in sql
        bare = [match.start() for match in _PATCH_DATA.finditer(sql) if not _FRAGMENT_HEAD.search(sql[: match.start()])]
        assert bare == []
        assert "tenant_id" in sql  # 包装形要投影真实租户列

    @pytest.mark.parametrize("name", sorted(_sql_constants()))
    def test_every_constant_uses_an_index_in_both_forms(self, harness: Any, name: str) -> None:
        sql = _sql_constants()[name]
        forms = (
            ("原形", sql, {}),
            ("包装形", f"select * from ({sql}) as _scoped where tenant_id = :__tenant__", {"__tenant__": TENANT}),
        )
        for form, text, extra in forms:
            plans = [
                "\n".join(
                    str(row[3]) for row in harness.db.conn.execute("EXPLAIN QUERY PLAN " + text, {**values, **extra})
                )
                for values in _bind_values(sql)
            ]
            passing = [
                plan
                for plan in plans
                if _INDEX_USE.search(plan) and not _FULL_SCAN.search(plan) and "TEMP B-TREE" not in plan
            ]
            assert passing, (form, plans[0])


def test_value_conversion_guards() -> None:
    """外部数据的类型防御：bool 与小数不算整数 token / 字节数；非对象 JSON 不当 usage；
    数组 JSON 的解析对异形输入返回空。"""
    assert (queries._count(True), queries._count(2.5), queries._count(None), queries._count(7)) == (None, None, None, 7)
    assert queries._json_object(None) is None
    assert queries._json_object("[1]") is None
    assert queries._json_object('{"a": 1}') == {"a": 1}
    assert (
        queries._json_array(None),
        queries._json_array('{"a": 1}'),
        queries._json_array('[1, "x"]'),
    ) == ([], [], [1, "x"])
    assert (queries._tool_names(None), queries._tool_names('[{"name": "bash"}, {}, {"name": 3}]')) == ((), ("bash",))
    with pytest.raises(json.JSONDecodeError):
        queries._json_object("坏")
    with pytest.raises(json.JSONDecodeError):
        queries._json_array("坏")


def test_public_surface_lists_the_fetchers() -> None:
    assert {
        "fetch_task_pipeline",
        "fetch_children",
        "fetch_pipeline_fields",
        "fetch_earliest_trace_ms",
        "fetch_skeleton",
        "fetch_last_seq",
        "fetch_round_window",
    } <= set(queries.__all__)
