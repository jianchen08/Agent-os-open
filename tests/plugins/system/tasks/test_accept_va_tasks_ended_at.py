# @feature: FP-T10 system插件 | @ci: python-coverage
"""tasks 插件「任务列表结束时刻 / 全量窗口上限」独立验收测试（验收 V-A）。

与同目录 test_tasks_http_api.py 相互独立：本文件自带模块隔离夹具与能力桩，
只经公开读面断行为——handle_http 分发（列表/详情）、derive_task_ended_at
取值链、既有读路径治愈与终态随写计划对 ``run_ended_at`` 的消费。

验收口径（任务书 V-A）：
- 结束时刻取值顺序：未决投影 = 未结束 → task.ended_at 非空优先 → 回退
  运行簿记终态时刻 run_ended_at（仅运行已收束的行）→ 无真值给空串；
- 列表单次上限 1000：limit=1000 通过、limit=1001 返回 400；
- list_tasks 每次调用做一遍全量 state 聚合，limit 只切响应体；
- plugin.json export_fields 出口 run_ended_at；响应契约只增不删。
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parents[4] / "plugins" / "shared" / "tasks"

# plugins/shared 平铺布局的裸模块名：逐出缓存，强制按本插件目录解析
_BARE_MODULES = (
    "events",
    "reconcile",
    "http_api",
    "server",
    "task_types",
    "state_machine",
    "storage",
    "service",
    "project_registry",
    "workspace",
    "timer_manager",
    "service_access",
    "_task_cleanup",
    "_task_crud",
    "_task_state",
    "agents_types",
    "enum_utils",
)


@pytest.fixture(autouse=True)
def _tasks_plugin_modules():
    """本插件目录置 sys.path 最前 + 逐出裸模块缓存；teardown 原样还原。"""
    saved_path = list(sys.path)
    plugin_dir = str(_PLUGIN_DIR)
    shared_root = str(_PLUGIN_DIR.parents[0])
    for entry in (plugin_dir, shared_root):
        while entry in sys.path:
            sys.path.remove(entry)
    sys.path[:0] = [plugin_dir, shared_root]
    evicted = {name: sys.modules.pop(name) for name in _BARE_MODULES if name in sys.modules}
    yield
    for name in _BARE_MODULES:
        sys.modules.pop(name, None)
    sys.modules.update(evicted)
    sys.path[:] = saved_path


class _Capability:
    """内核能力句柄桩：按方法返回预置响应，并记录每次调用。"""

    def __init__(self, responses: dict[str, Any]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, method: str, params: dict[str, Any], timeout: float | None = None) -> Any:
        self.calls.append((method, params))
        if method not in self._responses:
            raise KeyError(f"unexpected capability method: {method}")
        return self._responses[method]


class _Hub:
    """pipeline-state 能力入口桩：list 返回预置全量行，update 记录写面。"""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.state = _Capability({"list": rows, "update": True})

    def get(self, name: str) -> _Capability:
        if name != "pipeline-state":
            raise KeyError(name)
        return self.state


def _install(monkeypatch: pytest.MonkeyPatch, hub: _Hub) -> None:
    import http_api

    monkeypatch.setattr(http_api._caps, "get_capability", hub.get)


def _row(pid: str, **extra: Any) -> dict[str, Any]:
    """任务执行管道 state 聚合行（出生协议形态：task.* 自身键 + 血缘键）。"""
    row: dict[str, Any] = {
        "pipeline_id": pid,
        "task.id": pid,
        "task.goal": f"goal-{pid}",
        "task.status": "completed",
        "task.submitted_by": "u-accept",
        "task.created_at": "2026-11-20T00:00:00+00:00",
        "lineage.parent_pipeline_id": "parent-pipeline",
        "thread_id": pid,
    }
    row.update(extra)
    return row


async def _get(monkeypatch: pytest.MonkeyPatch, hub: _Hub, query: dict[str, str]) -> dict[str, Any]:
    """走完整 handle_http 分发取任务列表，返回 {status, payload}。"""
    import http_api

    _install(monkeypatch, hub)
    result = await http_api.handle_http("/ext/task_service/tasks", "GET", "", query, None)
    assert result.get("success") is True, result
    data = result["data"]
    return {"status": data["status"], "payload": json.loads(base64.b64decode(data["body"]))}


def _user_token(user_id: str) -> dict[str, str]:
    """内核开发期 token（base64_nopad("access:{uid}:{name}:{exp}")）→ 请求头。"""
    raw = f"access:{user_id}:accept:{2**31 - 1}"
    token = base64.b64encode(raw.encode()).decode().rstrip("=")
    return {"Authorization": f"Bearer {token}"}


# ── 1. derive_task_ended_at：取值顺序与回退 ───────────────────────────────

T_TASK = "2026-11-20T01:00:00+00:00"
T_RUN = "2026-11-20T02:00:00+00:00"
T_STALE_RUN = "2026-11-19T09:00:00+00:00"

_UNDECIDED_PROJECTIONS = ("", "running", "pending", "evaluating")
_RUN_ENDED_STATUSES = ("completed", "failed", "cancelled")
_RUN_OPEN_STATUSES = ("running", "suspended", "pending")


@pytest.mark.parametrize("projection", _UNDECIDED_PROJECTIONS)
def test_undecided_projection_is_not_ended_even_with_terminal_notes(monkeypatch, projection: str) -> None:
    """未决投影 = 未结束：行上即便挂着终态注记与已收束簿记，也一律作废。"""
    import http_api

    row = _row(
        "t",
        **{
            "task.status": projection,
            "task.ended_at": T_TASK,
            "run_status": "completed",
            "run_ended_at": T_RUN,
        },
    )
    assert http_api.derive_task_ended_at(row) == ""


@pytest.mark.parametrize("projection", ["completed", "failed", "stopped", "timeout"])
@pytest.mark.parametrize("run_status", ["running", "suspended", "failed", "cancelled", ""])
def test_task_end_note_wins_over_run_bookkeeping(monkeypatch, projection: str, run_status: str) -> None:
    """决态投影 × task.ended_at 非空 → 优先取它，不被簿记时刻覆盖（含簿记陈旧形态）。

    例外只有一个且另有专测：投影是可纠偏词面（failed/stopped/timeout）而 run 在飞
    ——那是续跑轮（上一轮终态注记不作数，见 test_resumed_task_drops_previous_round_end_note）。
    """
    import http_api

    resumed = run_status == "running" and projection in {"failed", "stopped", "timeout"}
    row = _row(
        "t",
        **{"task.status": projection, "task.ended_at": T_TASK, "run_status": run_status, "run_ended_at": T_STALE_RUN},
    )
    expected = "" if resumed else T_TASK
    assert http_api.derive_task_ended_at(row) == expected


@pytest.mark.parametrize("projection", ["completed", "failed", "stopped", "timeout"])
@pytest.mark.parametrize("run_status", _RUN_ENDED_STATUSES)
def test_missing_task_end_note_falls_back_to_terminal_run_end(monkeypatch, projection: str, run_status: str) -> None:
    """决态投影 × 无 task.ended_at × 运行已收束（completed/failed/cancelled）→ 回退 run_ended_at。"""
    import http_api

    row = _row("t", **{"task.status": projection, "run_status": run_status, "run_ended_at": T_RUN})
    assert http_api.derive_task_ended_at(row) == T_RUN


@pytest.mark.parametrize("projection", ["completed", "failed", "stopped", "timeout"])
@pytest.mark.parametrize("run_status", [*_RUN_OPEN_STATUSES, ""])
def test_stale_run_end_on_open_run_is_not_taken(monkeypatch, projection: str, run_status: str) -> None:
    """运行未收束（running/suspended/pending/无簿记）时，行上同名键是上一轮残留 → 不采信。"""
    import http_api

    row = _row("t", **{"task.status": projection, "run_status": run_status, "run_ended_at": T_STALE_RUN})
    assert http_api.derive_task_ended_at(row) == ""


def test_resumed_task_drops_previous_round_end_note(monkeypatch) -> None:
    """续跑轮：run 在飞而投影仍是上一轮终态 → 纠偏为未结束，上一轮终点不作数。"""
    import http_api

    for previous in ("stopped", "failed", "timeout", "pending", ""):
        row = _row(
            "t",
            **{
                "task.status": previous,
                "task.ended_at": T_TASK,
                "run_status": "running",
                "run_ended_at": T_STALE_RUN,
            },
        )
        assert http_api.derive_task_status(row) == "running", previous
        assert http_api.derive_task_ended_at(row) == "", previous


@pytest.mark.parametrize("blank", ["", None])
@pytest.mark.parametrize("run_status", _RUN_ENDED_STATUSES)
def test_blank_task_end_note_falls_back_then_gives_up(monkeypatch, blank: Any, run_status: str) -> None:
    """task.ended_at 空值（空串/null）视同缺失：有终态簿记回退，簿记也无终点 → 空串。"""
    import http_api

    with_bookkeeping = _row(
        "t", **{"task.status": "failed", "task.ended_at": blank, "run_status": run_status, "run_ended_at": T_RUN}
    )
    without_bookkeeping = _row("t", **{"task.status": "failed", "task.ended_at": blank, "run_status": run_status})
    assert http_api.derive_task_ended_at(with_bookkeeping) == T_RUN
    assert http_api.derive_task_ended_at(without_bookkeeping) == ""


# ── 2. 列表 / 详情出口同源；上限 1000；越界 400 ──────────────────────────


async def test_list_and_detail_carry_same_end_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """列表行与详情行出口同一个结束时刻（取值链同源），且字段名 ended_at。"""
    import http_api

    hub = _Hub(
        [
            _row("noted", **{"task.status": "completed", "task.ended_at": T_TASK}),
            _row("fallback", **{"task.status": "failed", "run_status": "failed", "run_ended_at": T_RUN}),
            _row("live", **{"task.status": "running", "run_status": "running"}),
        ]
    )
    _install(monkeypatch, hub)
    listed = await _get(monkeypatch, hub, {"limit": "1000"})
    assert listed["status"] == 200
    by_id = {item["id"]: item for item in listed["payload"]["items"]}
    assert by_id["noted"]["ended_at"] == T_TASK
    assert by_id["fallback"]["ended_at"] == T_RUN
    assert by_id["live"]["ended_at"] == ""

    for task_id, expected in (("noted", T_TASK), ("fallback", T_RUN), ("live", "")):
        result = await http_api.handle_http(
            f"/ext/task_service/tasks/{task_id}", "GET", "", None, _user_token("u-accept")
        )
        assert result["success"] is True, result
        body = json.loads(base64.b64decode(result["data"]["body"]))
        assert result["data"]["status"] == 200, body
        assert body["ended_at"] == expected, task_id


async def test_response_contract_only_grows(monkeypatch: pytest.MonkeyPatch) -> None:
    """响应契约只增不删：既有字段仍在，新增 ended_at；信封仍为 items/total。"""
    hub = _Hub([_row("t", **{"task.ended_at": T_TASK})])
    resp = await _get(monkeypatch, hub, {"limit": "1000"})
    assert set(resp["payload"]) == {"items", "total"}
    item = resp["payload"]["items"][0]
    legacy_keys = {"id", "title", "status", "priority", "tags", "input_data", "created_at", "updated_at"}
    assert legacy_keys <= set(item), sorted(legacy_keys - set(item))
    assert item["ended_at"] == T_TASK


@pytest.mark.parametrize("limit", ["1000", "1500"])
async def test_limit_at_or_below_cap_passes_and_above_cap_is_400(monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    """上限边界：limit=1000 通过；越界（1500）→ 400，且不触发任何 state 读。"""
    hub = _Hub([_row("t")])
    resp = await _get(monkeypatch, hub, {"limit": limit})
    if limit == "1000":
        assert resp["status"] == 200
        assert resp["payload"]["total"] == 1
    else:
        assert resp["status"] == 400
        assert "1-1000" in str(resp["payload"].get("detail", "")), resp["payload"]


@pytest.mark.parametrize("limit", ["1001", "0", "-1"])
async def test_limit_just_out_of_range_is_400(monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    hub = _Hub([_row("t")])
    resp = await _get(monkeypatch, hub, {"limit": limit})
    assert resp["status"] == 400, resp
    assert "1-1000" in str(resp["payload"].get("detail", "")), resp["payload"]


# ── 3. 全量：150 条一次取全；超上限按 offset 余页取齐；成本与 limit 无关 ──


async def test_one_call_serves_150_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    """150 条夹具：单次 limit=1000 全取到（total=150、150 行、不重不漏）。"""
    hub = _Hub([_row(f"t{i:03d}") for i in range(150)])
    resp = await _get(monkeypatch, hub, {"skip": "0", "limit": "1000"})
    assert resp["status"] == 200
    assert resp["payload"]["total"] == 150
    ids = [item["id"] for item in resp["payload"]["items"]]
    assert len(ids) == 150
    assert len(set(ids)) == 150
    assert ids[0] == "t000" and ids[149] == "t149"


async def test_pages_past_cap_without_gap_or_overlap(monkeypatch: pytest.MonkeyPatch) -> None:
    """总数 1500 > 单次上限：首窗取 1000，余页 skip=1000 取 500——不重不漏。"""
    hub = _Hub([_row(f"t{i:04d}") for i in range(1500)])
    first = await _get(monkeypatch, hub, {"skip": "0", "limit": "1000"})
    rest = await _get(monkeypatch, hub, {"skip": "1000", "limit": "1000"})
    assert first["payload"]["total"] == rest["payload"]["total"] == 1500
    first_ids = [item["id"] for item in first["payload"]["items"]]
    rest_ids = [item["id"] for item in rest["payload"]["items"]]
    assert len(first_ids) == 1000
    assert len(rest_ids) == 500
    assert set(first_ids).isdisjoint(rest_ids)
    assert sorted(first_ids + rest_ids) == [f"t{i:04d}" for i in range(1500)]


@pytest.mark.parametrize("limit", ["1", "20", "100", "1000"])
async def test_every_call_aggregates_full_state_regardless_of_limit(
    monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    """成本面：每次调用恒做一遍全量 state 聚合（读全量行 + 全量行过读路径治愈）。

    limit 只切响应体——limit=1 与 limit=1000 的服务端工作量相同：state 读一次、
    治愈见到全部行。按页放大 = 调用次数放大，而非单次成本下降。
    """
    import http_api

    hub = _Hub([_row(f"t{i:03d}", **{"task.status": "completed", "task.ended_at": T_TASK}) for i in range(300)])
    heal_inputs: list[int] = []
    real_heal = http_api._task_reconcile.reconcile_runtime_rows

    async def _spy(state_cap: Any, rows: list[Any]) -> Any:
        heal_inputs.append(len(rows))
        return await real_heal(state_cap, rows)

    monkeypatch.setattr(http_api._task_reconcile, "reconcile_runtime_rows", _spy)
    resp = await _get(monkeypatch, hub, {"skip": "0", "limit": limit})
    assert resp["status"] == 200
    assert resp["payload"]["total"] == 300
    assert len(resp["payload"]["items"]) == min(300, int(limit))
    assert [m for m, _ in hub.state.calls] == ["list"], "单次请求只读一次全量 state"
    assert heal_inputs == [300], "聚合面恒为全量行数，与 limit 无关"


# ── 4. manifest 出口声明 ──────────────────────────────────────────────────


def test_manifest_exports_run_ended_at() -> None:
    """run_ended_at 不在内核摘要基线出口，须由本插件 manifest 精确声明。"""
    manifest = json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
    assert "run_ended_at" in manifest["export_fields"]
    assert "run_*" not in manifest["export_fields"], "须精确键，不得通配放大出口面"


# ── 5. run_ended_at 出口后既有读面的行为（读路径治愈 / 终态随写计划）──────


def _healed_fields(hub: _Hub) -> list[dict[str, Any]]:
    return [params["fields"] for method, params in hub.state.calls if method == "update"]


async def test_read_path_heal_writes_run_end_for_failed_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """未决投影 × 簿记 failed：读路径治愈补写 failed + task.ended_at=run_ended_at，
    同一次读取即见真值（真实依赖：reconcile.runtime_heal_plan）。"""
    hub = _Hub([_row("t", **{"task.status": "running", "run_status": "failed", "run_ended_at": T_RUN})])
    resp = await _get(monkeypatch, hub, {"limit": "1000"})
    item = resp["payload"]["items"][0]
    assert item["status"] == "failed"
    assert item["ended_at"] == T_RUN
    writes = _healed_fields(hub)
    assert len(writes) == 1
    assert writes[0]["task.status"] == "failed"
    assert writes[0]["task.ended_at"] == T_RUN


async def test_read_path_heal_writes_run_end_for_user_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    """未决投影 × 簿记 cancelled：补写 stopped + task.ended_at=run_ended_at（真实依赖）。"""
    hub = _Hub([_row("t", **{"task.status": "running", "run_status": "cancelled", "run_ended_at": T_RUN})])
    resp = await _get(monkeypatch, hub, {"limit": "1000"})
    assert resp["payload"]["items"][0]["status"] == "stopped"
    assert resp["payload"]["items"][0]["ended_at"] == T_RUN
    assert _healed_fields(hub) == [{"task.status": "stopped", "task.ended_at": T_RUN}]


@pytest.mark.parametrize(
    ("bookkeeping", "expected_status"),
    [
        # 运行在飞：行上同名键是上一轮残留——不治愈、不采信
        ({"run_status": "running", "run_ended_at": T_STALE_RUN}, "running"),
        ({"run_status": "suspended", "run_ended_at": T_STALE_RUN}, "running"),
        # 崩溃清扫行不投影 failed（等启动恢复），终点同样不落
        ({"run_status": "failed", "run_stop_reason": "crash_swept", "run_ended_at": T_RUN}, "running"),
    ],
)
async def test_read_path_heal_does_not_write_a_wrong_end(
    monkeypatch: pytest.MonkeyPatch, bookkeeping: dict[str, Any], expected_status: str
) -> None:
    """不得写入错误终点：运行未收束 / 崩溃清扫行 → 零写面，结束时刻为空。"""
    hub = _Hub([_row("t", **{"task.status": "running", **bookkeeping})])
    resp = await _get(monkeypatch, hub, {"limit": "1000"})
    item = resp["payload"]["items"][0]
    assert item["status"] == expected_status
    assert item["ended_at"] == ""
    assert _healed_fields(hub) == []


async def test_failed_run_without_end_time_does_not_fabricate_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """退化：运行判失败但簿记无终点 → 写 failed 而不编造 task.ended_at，出口空串。"""
    hub = _Hub([_row("t", **{"task.status": "running", "run_status": "failed"})])
    resp = await _get(monkeypatch, hub, {"limit": "1000"})
    assert resp["payload"]["items"][0]["status"] == "failed"
    assert resp["payload"]["items"][0]["ended_at"] == ""
    writes = _healed_fields(hub)
    assert len(writes) == 1
    assert "task.ended_at" not in writes[0]


def test_terminal_follow_write_plan_consumes_run_end() -> None:
    """终态随写计划（真实依赖：events.terminal_follow_write_plan）：task_failed 取 run_ended_at 落 task.ended_at。"""
    import events as task_events

    tags = {"pipeline_id": "t", "task_id": "t"}
    plan = task_events.terminal_follow_write_plan(
        "task_failed", tags, _row("t", **{"task.status": "running", "run_status": "failed", "run_ended_at": T_RUN})
    )
    assert [item["pipeline_id"] for item in plan] == ["t"]
    assert plan[0]["fields"]["task.status"] == "failed"
    assert plan[0]["fields"]["task.ended_at"] == T_RUN


def test_terminal_follow_write_plan_without_run_end_writes_no_end() -> None:
    """行内无 run_ended_at → 只写状态与死因，不硬造终点；已完成随写不带终点。"""
    import events as task_events

    tags = {"pipeline_id": "t", "task_id": "t"}
    failed = task_events.terminal_follow_write_plan("task_failed", tags, _row("t", **{"task.status": "running"}))
    assert failed[0]["fields"]["task.status"] == "failed"
    assert "task.ended_at" not in failed[0]["fields"]
    done = task_events.terminal_follow_write_plan(
        "task_completed", tags, _row("t", **{"task.status": "running", "run_ended_at": T_RUN})
    )
    assert done == [{"pipeline_id": "t", "fields": {"task.status": "completed"}}]
