# @feature: FP-0.2.二 mode_personal 到点触发器同步 | @ci: python-coverage
"""存量对账（启动补扫 + 会话事件双向对账）、过期 repeat 滚动与异步竞态测试。"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PKG = Path(__file__).resolve().parents[1]
_SHARED = _PKG.parent


def _load(name: str, mod_name: str) -> Any:
    for d in (_PKG, _SHARED):
        if str(d) not in sys.path:
            sys.path.insert(0, str(d))
    path = _PKG / f"{name}.py"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


pim_store = _load("pim_store", "mode_personal_test_reconcile_store")
pim_trigger_sync = _load("pim_trigger_sync", "mode_personal_test_reconcile_sync")

NOW = datetime(2026, 12, 2, 10, 0, 0)


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


class FakeCaller:
    """最小 trigger-control 服务面（记录调用 + 维护触发器表）。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.triggers: dict[str, dict[str, Any]] = {}

    async def __call__(self, method: str, params: dict[str, Any]) -> Any:
        self.calls.append((method, params))
        if method == "list":
            item_id = str(params.get("item_id") or "")
            items = [
                dict(trigger)
                for trigger in self.triggers.values()
                if not item_id
                or str((trigger.get("metadata") or {}).get("item_id") or "") == item_id
            ]
            return {"success": True, "items": items}
        if method == "register":
            trigger_id = str(params["trigger_id"])
            self.triggers[trigger_id] = {**params, "status": "active"}
            return {"success": True, "trigger_id": trigger_id}
        if method == "unregister":
            trigger = self.triggers.get(str(params["trigger_id"]))
            if trigger is not None:
                trigger["status"] = "cancelled"
            return {"success": True}
        if method == "retarget":
            trigger = self.triggers.get(str(params["trigger_id"]))
            if trigger is not None:
                trigger["pipeline_id"] = params["pipeline_id"]
            return {"success": True}
        return {"success": False, "error": f"unknown method: {method}"}

    def register_payloads(self) -> list[dict[str, Any]]:
        return [p for m, p in self.calls if m == "register"]


class FakeStateCaller:
    """最小 pipeline-state 标准能力面。"""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows: list[dict[str, Any]] = rows or []

    async def __call__(self, method: str, params: dict[str, Any]) -> Any:
        del params
        assert method == "list"
        return self.rows


@pytest.fixture
def env(tmp_path: Path) -> tuple[Any, FakeClock]:
    clock = FakeClock(NOW)
    st = pim_store.PimStore(tmp_path / "data", clock=clock)
    return st, clock


async def _activate(
    sync: Any, pipeline_id: str = "pipe-1", session_id: str = "thread-1"
) -> None:
    await sync.on_domain_event(
        {
            "event": "session.created",
            "pipeline_id": pipeline_id,
            "session_id": session_id,
        }
    )


class TestStartupAndBidirectionalReconcile:
    """启动补扫 + 会话事件双向对账：触发器表清空后仍自动武装 store 存量日程。"""

    async def test_startup_registers_existing_items_and_skips_task_pipelines(
        self, env: tuple[Any, FakeClock]
    ) -> None:
        store, clock = env
        caller = FakeCaller()
        state = FakeStateCaller(
            [
                {"pipeline_id": "pipe-task", "agent_id": "agentos", "task.id": "t-1"},
                {"pipeline_id": "pipe-main", "agent_id": "agentos", "thread_id": "th-1"},
            ]
        )
        store.create(
            "todo",
            {
                "title": "普通日常事项",
                "due": "2026-12-02 15:00",
                "reminder_mode": "agent_classified",
            },
        )
        store.create(
            "todo",
            {
                "title": "无明确时间但有重复规则的卡",
                "repeat": "daily",
                "reminder_mode": "agent_classified",
            },
        )
        sync = pim_trigger_sync.PimTriggerSync(
            store, caller, clock=clock, state_caller=state
        )
        await sync.reconcile_store()
        payloads = caller.register_payloads()
        assert len(payloads) == 2
        assert all(p["pipeline_id"] == "pipe-main" for p in payloads)
        assert all(p["trigger_type"] == "schedule" for p in payloads)

    async def test_startup_without_pipeline_does_not_mass_create_sessions(
        self, env: tuple[Any, FakeClock]
    ) -> None:
        store, clock = env
        caller = FakeCaller()
        created: list[str] = []

        async def creator(title: str) -> dict[str, Any]:
            created.append(title)
            return {"pipeline_ids": ["pipe-new"]}

        store.create(
            "todo",
            {"title": "存量A", "due": "2026-12-02 15:00", "reminder_mode": "agent_classified"},
        )
        sync = pim_trigger_sync.PimTriggerSync(
            store, caller, clock=clock, session_creator=creator, state_caller=FakeStateCaller([])
        )
        await sync.reconcile_store()
        assert created == []
        assert caller.register_payloads() == []
        assert len(sync.pending_keys) == 1

    async def test_session_reconcile_arms_store_items_when_trigger_list_empty(
        self, env: tuple[Any, FakeClock]
    ) -> None:
        """triggers_ext 恢复为 0 条时，收到会话事件应双向对账把 store 存量全部补武装。"""
        store, clock = env
        caller = FakeCaller()
        state = FakeStateCaller([{"pipeline_id": "pipe-1", "agent.id": "agentos"}])
        store.create(
            "todo",
            {"title": "存量事项1", "due": "2026-12-02 18:00", "reminder_mode": "agent_classified"},
        )
        store.create(
            "event",
            {"title": "存量会议", "at": "2026-12-02 20:00", "reminder_mode": "agent_classified"},
        )
        sync = pim_trigger_sync.PimTriggerSync(
            store, caller, clock=clock, state_caller=state
        )
        await _activate(sync, "pipe-1", "thread-1")
        payloads = caller.register_payloads()
        assert len(payloads) == 2
        assert {p["metadata"]["item_title"] for p in payloads} == {"存量事项1", "存量会议"}

    async def test_start_and_stop_lifecycle_clean(self, env: tuple[Any, FakeClock]) -> None:
        store, clock = env
        caller = FakeCaller()
        state = FakeStateCaller([{"pipeline_id": "pipe-1", "agent.id": "agentos"}])
        store.create(
            "todo",
            {"title": "启动项", "due": "2026-12-02 15:00", "reminder_mode": "agent_classified"},
        )
        sync = pim_trigger_sync.PimTriggerSync(
            store, caller, clock=clock, state_caller=state
        )
        sync.start()
        await asyncio.wait_for(sync.wait_startup(), timeout=1.0)
        assert len(caller.register_payloads()) == 1
        assert sync.active_pipeline_id == "pipe-1"
        await sync.stop()


class TestExpiredRepeatRolling:
    """过期 repeat 卡自动推进到 >now 最近槽位，避免启动连发陈年提醒。"""

    async def test_stale_daily_rolls_to_today_future_slot(
        self, env: tuple[Any, FakeClock]
    ) -> None:
        store, clock = env
        caller = FakeCaller()
        state = FakeStateCaller([{"pipeline_id": "pipe-1", "agent.id": "agentos"}])
        todo, _ = store.create(
            "todo",
            {
                "title": "每日晚间计划",
                "due": "2026-11-12 18:00",
                "repeat": "daily",
                "reminder_mode": "agent_classified",
            },
        )
        sync = pim_trigger_sync.PimTriggerSync(
            store, caller, clock=clock, state_caller=state
        )
        await sync.reconcile_store()
        assert store.get("todo", todo["id"])["due"] == "2026-12-02 18:00"
        payloads = caller.register_payloads()
        assert len(payloads) == 1
        assert payloads[0]["trigger_type"] == "schedule"
        assert payloads[0]["metadata"]["occurrence"] == "2026-12-02 18:00"

    async def test_stale_daily_past_today_rolls_to_tomorrow(
        self, env: tuple[Any, FakeClock]
    ) -> None:
        store, clock = env
        caller = FakeCaller()
        state = FakeStateCaller([{"pipeline_id": "pipe-1", "agent.id": "agentos"}])
        todo, _ = store.create(
            "todo",
            {
                "title": "每日早间计划",
                "due": "2026-11-12 08:30",
                "repeat": "daily",
                "reminder_mode": "agent_classified",
            },
        )
        sync = pim_trigger_sync.PimTriggerSync(
            store, caller, clock=clock, state_caller=state
        )
        await sync.reconcile_store()
        assert store.get("todo", todo["id"])["due"] == "2026-12-03 08:30"
        payloads = caller.register_payloads()
        assert len(payloads) == 1
        assert payloads[0]["trigger_type"] == "schedule"
        assert payloads[0]["metadata"]["occurrence"] == "2026-12-03 08:30"

    async def test_one_shot_past_due_still_registers_delay(
        self, env: tuple[Any, FakeClock]
    ) -> None:
        """非 repeat 一次性过期事项保持 delay=1s 立即补提醒，不静默跳过。"""
        store, clock = env
        caller = FakeCaller()
        state = FakeStateCaller([{"pipeline_id": "pipe-1", "agent.id": "agentos"}])
        store.create(
            "todo",
            {
                "title": "一次性截止任务",
                "due": "2026-12-01 18:00",
                "reminder_mode": "agent_classified",
            },
        )
        sync = pim_trigger_sync.PimTriggerSync(
            store, caller, clock=clock, state_caller=state
        )
        await sync.reconcile_store()
        payloads = caller.register_payloads()
        assert len(payloads) == 1
        assert payloads[0]["trigger_type"] == "delay"
        assert payloads[0]["delay_seconds"] == 1

    async def test_advance_repeat_due_idempotent_and_missing_key_noop(
        self, env: tuple[Any, FakeClock]
    ) -> None:
        store, _ = env
        todo, _ = store.create("todo", {"title": "重复项", "due": "2026-12-02 12:00", "repeat": "daily"})
        store.advance_repeat_due("todo", "nonexistent", "2026-12-03 12:00")
        store.advance_repeat_due("todo", todo["id"], "2026-12-02 12:00")
        store.advance_repeat_due("todo", todo["id"], "2026-12-03 12:00")
        assert store.get("todo", todo["id"])["due"] == "2026-12-03 12:00"

    async def test_startup_reconcile_survives_state_error_and_sync_error(
        self, env: tuple[Any, FakeClock], caplog: pytest.LogCaptureFixture
    ) -> None:
        store, clock = env

        async def broken_state(method: str, params: dict[str, Any]) -> Any:
            del method, params
            raise RuntimeError("state offline")

        async def broken_call(method: str, params: dict[str, Any]) -> Any:
            del method, params
            raise RuntimeError("trigger offline")

        store.create(
            "todo",
            {"title": "故障容错", "due": "2026-12-02 15:00", "reminder_mode": "agent_classified"},
        )
        sync = pim_trigger_sync.PimTriggerSync(
            store, broken_call, clock=clock, state_caller=broken_state
        )
        with caplog.at_level("WARNING"):
            sync.start()
            await asyncio.wait_for(sync.wait_startup(), timeout=1.0)
        assert sync.active_pipeline_id == ""
        assert any("pipeline-state.list 不可用" in rec.message for rec in caplog.records)


class TestAsyncRaceFixes:
    """S-2：三处异步竞态修复回归（discover 重检 / _dirty 按键保留 / _flush_pending 持锁）。"""

    async def test_reconcile_store_does_not_overwrite_newer_session_pipeline(
        self, env: tuple[Any, FakeClock]
    ) -> None:
        """discover 挂起期间收到 session.created，返回后不得被旧 discovered 覆盖。"""
        store, clock = env
        caller = FakeCaller()
        discover_entered = asyncio.Event()
        release_discover = asyncio.Event()
        calls = 0

        async def racing_state(method: str, params: dict[str, Any]) -> Any:
            nonlocal calls
            del method, params
            calls += 1
            if calls == 1:
                discover_entered.set()
                await release_discover.wait()
                return [{"pipeline_id": "pipe-stale", "agent.id": "agentos"}]
            return [{"pipeline_id": "pipe-fresh", "agent.id": "agentos"}]

        store.create(
            "todo",
            {"title": "竞态项", "due": "2026-12-02 16:00", "reminder_mode": "agent_classified"},
        )
        sync = pim_trigger_sync.PimTriggerSync(
            store, caller, clock=clock, state_caller=racing_state
        )
        reconcile_task = asyncio.create_task(sync.reconcile_store())
        await asyncio.wait_for(discover_entered.wait(), timeout=1.0)

        await _activate(sync, "pipe-fresh", "thread-fresh")
        assert sync.active_pipeline_id == "pipe-fresh"

        release_discover.set()
        await asyncio.wait_for(reconcile_task, timeout=1.0)
        assert sync.active_pipeline_id == "pipe-fresh"
        assert all(p["pipeline_id"] == "pipe-fresh" for p in caller.register_payloads())

    async def test_batch_reconcile_preserves_on_change_allow_session_create(
        self, env: tuple[Any, FakeClock]
    ) -> None:
        """批量对账(False)不得覆盖 on_change 新建事项的 allow_session_create(True)。"""
        store, clock = env
        caller = FakeCaller()
        created_titles: list[str] = []

        async def creator(title: str) -> dict[str, Any]:
            created_titles.append(title)
            return {"pipeline_ids": [f"pipe-auto-{len(created_titles)}"]}

        existing, _ = store.create(
            "todo",
            {"title": "旧存量", "due": "2026-12-02 15:00", "reminder_mode": "agent_classified"},
        )
        sync = pim_trigger_sync.PimTriggerSync(
            store, caller, clock=clock, session_creator=creator, state_caller=FakeStateCaller([])
        )
        # 用户新建事项触发 on_change（入 dirty=True），紧接着同 tick 跑批量对账（入 dirty=False）
        store.set_on_change(sync.on_change)
        fresh, _ = store.create(
            "todo",
            {"title": "新用户事项", "due": "2026-12-02 16:00", "reminder_mode": "agent_classified"},
        )
        await sync.reconcile_store(allow_session_create=False)

        assert created_titles == ["日程承载：新用户事项"]
        assert ("todo", existing["id"]) in sync.pending_keys
        assert ("todo", fresh["id"]) not in sync.pending_keys
        assert len(caller.register_payloads()) == 1
        assert caller.register_payloads()[0]["metadata"]["item_id"] == fresh["id"]
        await sync.stop()

    async def test_flush_pending_serialized_with_concurrent_reconcile(
        self, env: tuple[Any, FakeClock]
    ) -> None:
        """_flush_pending 纳入 self._lock，与并发 reconcile 不产生并发重入 register。"""
        store, clock = env
        in_flight = 0
        max_in_flight = 0

        class SerializedCheckCaller(FakeCaller):
            async def __call__(self, method: str, params: dict[str, Any]) -> Any:
                nonlocal in_flight, max_in_flight
                if method == "register":
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                    try:
                        await asyncio.sleep(0)
                        return await super().__call__(method, params)
                    finally:
                        in_flight -= 1
                return await super().__call__(method, params)

        caller = SerializedCheckCaller()
        state = FakeStateCaller([])
        store.create(
            "todo",
            {"title": "待补发A", "due": "2026-12-02 15:00", "reminder_mode": "agent_classified"},
        )
        sync = pim_trigger_sync.PimTriggerSync(
            store, caller, clock=clock, state_caller=state
        )
        await sync.reconcile_store()
        assert len(sync.pending_keys) == 1

        state.rows = [{"pipeline_id": "pipe-1", "agent.id": "agentos"}]
        await asyncio.gather(
            _activate(sync, "pipe-1", "th-1"),
            sync.reconcile_store(),
        )
        assert max_in_flight == 1
        assert sync.pending_keys == frozenset()
        await sync.stop()
