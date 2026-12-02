# @feature: FP-0.2.二 mode_personal direct 日程后台定向提醒 | @ci: python-coverage
"""PimDirectNotifier 行为单测：定向推送、repeat 重排、ack 拦截、路由安全与并发互斥。"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from datetime import datetime, timedelta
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


pim_runtime = _load("pim_runtime", "mode_personal_test_direct_runtime")
pim_store = _load("pim_store", "mode_personal_test_direct_store")
pim_direct_notifier = _load("pim_direct_notifier", "mode_personal_test_direct_notifier")


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class FakeEmitter:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, dict[str, Any]]] = []
        self._notify = asyncio.Event()

    async def emit(self, event: str, payload: dict[str, Any]) -> None:
        self.emitted.append((event, dict(payload)))
        self._notify.set()

    async def wait_count(self, count: int) -> None:
        while len(self.emitted) < count:
            self._notify.clear()
            await self._notify.wait()


class FakeStateCaller:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows: list[dict[str, Any]] = rows or []
        self.calls: int = 0
        self.called = asyncio.Event()

    async def __call__(self, method: str, params: dict[str, Any]) -> Any:
        del params
        assert method == "list"
        self.calls += 1
        self.called.set()
        return self.rows


def _make_sleep(clock: FakeClock, gate: asyncio.Event | None = None) -> Any:
    async def _sleep(seconds: float) -> None:
        if gate is not None:
            await gate.wait()
        clock.advance(seconds)
        await asyncio.sleep(0)

    return _sleep


class TestDirectReminderDelivery:
    async def test_future_direct_todo_emits_pim_reminder_on_due(self, tmp_path: Path) -> None:
        clock = FakeClock(datetime(2026, 12, 2, 10, 0, 0))
        store = pim_store.PimStore(tmp_path / "data", clock=clock)
        emitter = FakeEmitter()
        notifier = pim_direct_notifier.PimDirectNotifier(
            store,
            emitter,
            runtime=pim_runtime.NotifierRuntime(clock=clock, sleep=_make_sleep(clock)),
        )
        store.set_on_change(notifier.on_change)
        await notifier.on_domain_event(
            {"event": "session.active_changed", "session_id": "thread-1", "pipeline_id": "pipe-1"}
        )

        todo, _ = store.create("todo", {"title": "开产品会", "due": "2026-12-02 10:30"})
        await asyncio.wait_for(emitter.wait_count(1), timeout=1.0)
        await asyncio.wait_for(notifier.wait_task("todo", todo["id"]), timeout=1.0)

        assert len(emitter.emitted) == 1
        event_name, payload = emitter.emitted[0]
        assert event_name == "pim_reminder"
        assert payload["entity"] == "todo"
        assert payload["item_id"] == todo["id"]
        assert payload["title"] == "开产品会"
        assert payload["occurrence"] == "2026-12-02 10:30"
        assert payload["thread_id"] == "thread-1"
        assert payload["pipeline_id"] == "pipe-1"
        await notifier.stop()

    async def test_repeat_direct_without_due_fires_and_reschedules(self, tmp_path: Path) -> None:
        clock = FakeClock(datetime(2026, 12, 2, 8, 30, 0))
        store = pim_store.PimStore(tmp_path / "data", clock=clock)
        emitter = FakeEmitter()
        sleep_calls: list[float] = []
        second_sleep_entered = asyncio.Event()

        async def controlled_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)
            if len(sleep_calls) >= 2:
                second_sleep_entered.set()
                await asyncio.Event().wait()
            clock.advance(seconds)
            await asyncio.sleep(0)

        notifier = pim_direct_notifier.PimDirectNotifier(
            store,
            emitter,
            state_caller=FakeStateCaller(
                [{"pipeline_id": "pipe-main", "agent_id": "agentos", "thread_id": "th-main"}]
            ),
            runtime=pim_runtime.NotifierRuntime(clock=clock, sleep=controlled_sleep),
        )
        store.set_on_change(notifier.on_change)
        todo, _ = store.create("todo", {"title": "每日喝水", "repeat": "daily"})
        await asyncio.wait_for(second_sleep_entered.wait(), timeout=1.0)

        assert len(emitter.emitted) == 1
        assert emitter.emitted[0][1]["occurrence"] == "2026-12-02 09:00"
        assert emitter.emitted[0][1]["thread_id"] == "th-main"
        assert ("todo", todo["id"]) in notifier.scheduled_keys
        assert sleep_calls[0] == pytest.approx(1800.0)
        assert sleep_calls[1] == pytest.approx(3600.0)
        await notifier.stop()

    async def test_repeat_direct_without_session_pends_once_and_reschedules_next_day(
        self, tmp_path: Path
    ) -> None:
        """M-1：repeat=daily + direct 在无会话场景下不自旋，仅挂起一次并排程次日槽位。"""
        clock = FakeClock(datetime(2026, 12, 2, 8, 30, 0))
        store = pim_store.PimStore(tmp_path / "data", clock=clock)
        emitter = FakeEmitter()
        state = FakeStateCaller([])
        sleep_calls: list[float] = []
        second_sleep_entered = asyncio.Event()

        async def controlled_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)
            if len(sleep_calls) >= 2:
                second_sleep_entered.set()
                await asyncio.Event().wait()
            clock.advance(seconds)
            await asyncio.sleep(0)

        notifier = pim_direct_notifier.PimDirectNotifier(
            store,
            emitter,
            state_caller=state,
            runtime=pim_runtime.NotifierRuntime(clock=clock, sleep=controlled_sleep),
        )
        store.set_on_change(notifier.on_change)
        todo, _ = store.create("todo", {"title": "每日早报", "repeat": "daily"})
        await asyncio.wait_for(second_sleep_entered.wait(), timeout=1.0)

        # 仅探测/挂起一次，未在 5 分钟窗口内死循环自旋，且已排程到次日 09:00（分段 3600s）
        assert state.calls == 1
        assert emitter.emitted == []
        assert ("todo", todo["id"]) in notifier.pending_keys
        assert ("todo", todo["id"]) in notifier.scheduled_keys
        assert sleep_calls == [pytest.approx(1800.0), pytest.approx(3600.0)]

        # 会话激活后补发该次挂起提醒且不重复
        await notifier.on_domain_event(
            {"event": "session.active_changed", "session_id": "th-1", "pipeline_id": "p-1"}
        )
        assert len(emitter.emitted) == 1
        assert emitter.emitted[0][1]["occurrence"] == "2026-12-02 09:00"
        assert notifier.pending_keys == frozenset()
        await notifier.stop()

    async def test_repeat_direct_without_emitter_does_not_spin(self, tmp_path: Path) -> None:
        """M-1：frontend_emitter=None 时不以 now_aware 反复重排当前 occurrence。"""
        clock = FakeClock(datetime(2026, 12, 2, 8, 55, 0))
        store = pim_store.PimStore(tmp_path / "data", clock=clock)
        sleep_calls: list[float] = []

        async def tracking_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)
            clock.advance(seconds)
            await asyncio.sleep(0)

        notifier = pim_direct_notifier.PimDirectNotifier(
            store,
            None,
            runtime=pim_runtime.NotifierRuntime(clock=clock, sleep=tracking_sleep),
        )
        store.set_on_change(notifier.on_change)
        todo, _ = store.create("todo", {"title": "无发射器重复项", "repeat": "daily"})
        await asyncio.wait_for(notifier.wait_task("todo", todo["id"]), timeout=1.0)

        assert len(sleep_calls) == 1
        assert ("todo", todo["id"]) not in notifier.scheduled_keys
        assert notifier.pending_keys == frozenset()
        await notifier.stop()

    async def test_completed_or_switched_mode_cancels_reminder(self, tmp_path: Path) -> None:
        clock = FakeClock(datetime(2026, 12, 2, 10, 0, 0))
        store = pim_store.PimStore(tmp_path / "data", clock=clock)
        emitter = FakeEmitter()
        gate = asyncio.Event()
        notifier = pim_direct_notifier.PimDirectNotifier(
            store,
            emitter,
            runtime=pim_runtime.NotifierRuntime(clock=clock, sleep=_make_sleep(clock, gate)),
        )
        store.set_on_change(notifier.on_change)
        await notifier.on_domain_event(
            {"event": "session.created", "session_id": "th-1", "pipeline_id": "p-1"}
        )

        todo, _ = store.create("todo", {"title": "待完成", "due": "2026-12-02 10:15"})
        assert ("todo", todo["id"]) in notifier.scheduled_keys
        store.complete_todo(todo["id"])
        assert ("todo", todo["id"]) not in notifier.scheduled_keys

        todo2, _ = store.create("todo", {"title": "改档项", "due": "2026-12-02 10:20"})
        assert ("todo", todo2["id"]) in notifier.scheduled_keys
        store.update("todo", todo2["id"], {"reminder_mode": "agent_classified"})
        assert ("todo", todo2["id"]) not in notifier.scheduled_keys

        gate.set()
        await asyncio.wait_for(notifier.wait_all(), timeout=1.0)
        assert emitter.emitted == []
        await notifier.stop()

    async def test_pending_delivery_flushes_when_session_becomes_active(
        self, tmp_path: Path
    ) -> None:
        clock = FakeClock(datetime(2026, 12, 2, 10, 0, 0))
        store = pim_store.PimStore(tmp_path / "data", clock=clock)
        emitter = FakeEmitter()
        notifier = pim_direct_notifier.PimDirectNotifier(
            store,
            emitter,
            state_caller=FakeStateCaller([]),
            runtime=pim_runtime.NotifierRuntime(clock=clock, sleep=_make_sleep(clock)),
        )
        store.set_on_change(notifier.on_change)

        todo, _ = store.create("todo", {"title": "无会话到达", "due": "2026-12-02 10:05"})
        await asyncio.wait_for(notifier.wait_task("todo", todo["id"]), timeout=1.0)
        assert emitter.emitted == []
        assert ("todo", todo["id"]) in notifier.pending_keys

        await notifier.on_domain_event(
            {"event": "session.active_changed", "session_id": "th-late", "pipeline_id": "p-late"}
        )
        assert len(emitter.emitted) == 1
        assert emitter.emitted[0][1]["thread_id"] == "th-late"
        assert notifier.pending_keys == frozenset()
        await notifier.stop()

    async def test_startup_skips_stale_past_reminder_flood_but_fires_recent(
        self, tmp_path: Path
    ) -> None:
        clock = FakeClock(datetime(2026, 12, 2, 10, 2, 0))
        store = pim_store.PimStore(tmp_path / "data", clock=clock)
        store.create("todo", {"title": "上月过期卡", "due": "2026-11-01 09:00"})
        recent, _ = store.create("todo", {"title": "刚刚到点卡", "due": "2026-12-02 10:00"})

        emitter = FakeEmitter()
        notifier = pim_direct_notifier.PimDirectNotifier(
            store,
            emitter,
            state_caller=FakeStateCaller(
                [{"pipeline_id": "p-1", "agent.id": "agentos", "thread_id": "th-1"}]
            ),
            runtime=pim_runtime.NotifierRuntime(clock=clock, sleep=_make_sleep(clock)),
        )
        notifier.start()
        await asyncio.wait_for(notifier.wait_all(), timeout=1.0)

        assert [p["item_id"] for _, p in emitter.emitted] == [recent["id"]]
        await notifier.stop()

    async def test_ack_before_pending_flush_skips_delivery(self, tmp_path: Path) -> None:
        clock = FakeClock(datetime(2026, 12, 2, 10, 0, 0))
        store = pim_store.PimStore(tmp_path / "data", clock=clock)
        emitter = FakeEmitter()
        notifier = pim_direct_notifier.PimDirectNotifier(
            store,
            emitter,
            state_caller=FakeStateCaller([]),
            runtime=pim_runtime.NotifierRuntime(clock=clock, sleep=_make_sleep(clock)),
        )
        store.set_on_change(notifier.on_change)

        todo, _ = store.create("todo", {"title": "提前确认", "due": "2026-12-02 10:05"})
        await asyncio.wait_for(notifier.wait_task("todo", todo["id"]), timeout=1.0)
        assert ("todo", todo["id"]) in notifier.pending_keys

        store.ack_reminder("todo", todo["id"])
        await notifier.on_domain_event(
            {"event": "session.active_changed", "session_id": "th-1", "pipeline_id": "p-1"}
        )
        assert emitter.emitted == []
        assert notifier.pending_keys == frozenset()
        await notifier.stop()


class TestDirectReminderLifecycleAndSafety:
    """M-2 / M-3 / S-1 / N-1：停机不泄漏、并发更新不反杀、路由不误用与投递异常隔离。"""

    async def test_stop_cancels_in_flight_delivery_without_leak(self, tmp_path: Path) -> None:
        """M-2：_deliver 阻塞在 emit 期间调用 stop() 能取消在途任务且不泄漏重排。"""
        clock = FakeClock(datetime(2026, 12, 2, 8, 55, 0))
        store = pim_store.PimStore(tmp_path / "data", clock=clock)
        emit_entered = asyncio.Event()
        cancelled = False

        class BlockingEmitter:
            async def emit(self, event: str, payload: dict[str, Any]) -> None:
                nonlocal cancelled
                del event, payload
                emit_entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled = True
                    raise

        notifier = pim_direct_notifier.PimDirectNotifier(
            store,
            BlockingEmitter(),
            runtime=pim_runtime.NotifierRuntime(clock=clock, sleep=_make_sleep(clock)),
        )
        store.set_on_change(notifier.on_change)
        await notifier.on_domain_event(
            {"event": "session.created", "session_id": "th-1", "pipeline_id": "p-1"}
        )

        todo, _ = store.create("todo", {"title": "停机测试", "repeat": "daily"})
        await asyncio.wait_for(emit_entered.wait(), timeout=1.0)
        assert ("todo", todo["id"]) in notifier.scheduled_keys

        await notifier.stop()
        assert cancelled is True
        assert notifier.scheduled_keys == frozenset()

    async def test_concurrent_complete_during_delivery_does_not_resurrect_repeat(
        self, tmp_path: Path
    ) -> None:
        """M-2：_deliver 挂起期间事项被完成，旧任务返回后读最新真值，不重排已失活项。"""
        clock = FakeClock(datetime(2026, 12, 2, 8, 55, 0))
        store = pim_store.PimStore(tmp_path / "data", clock=clock)
        emit_entered = asyncio.Event()
        release_emit = asyncio.Event()

        class GatedEmitter:
            def __init__(self) -> None:
                self.emitted: list[dict[str, Any]] = []

            async def emit(self, event: str, payload: dict[str, Any]) -> None:
                del event
                emit_entered.set()
                await release_emit.wait()
                self.emitted.append(dict(payload))

        emitter = GatedEmitter()
        notifier = pim_direct_notifier.PimDirectNotifier(
            store,
            emitter,
            runtime=pim_runtime.NotifierRuntime(clock=clock, sleep=_make_sleep(clock)),
        )
        # 故意不经 on_change 取消，专门验证 _deliver 返回后重读最新 store 真值不复活
        await notifier.on_domain_event(
            {"event": "session.created", "session_id": "th-1", "pipeline_id": "p-1"}
        )
        todo, _ = store.create("todo", {"title": "并发完成项", "repeat": "daily"})
        notifier.start()

        await asyncio.wait_for(emit_entered.wait(), timeout=1.0)
        store.complete_todo(todo["id"])
        release_emit.set()
        await asyncio.wait_for(notifier.wait_all(), timeout=1.0)

        assert notifier.scheduled_keys == frozenset()
        await notifier.stop()

    async def test_route_never_uses_pipeline_id_as_thread_id_and_prefers_memory_source(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """M-3：不把 source_pipeline_id 当 thread_id；优先 source=memory + source_pid 真实 thread_id；异常打 warning。"""
        clock = FakeClock(datetime(2026, 12, 2, 10, 0, 0))
        store = pim_store.PimStore(tmp_path / "data", clock=clock)
        emitter = FakeEmitter()
        state = FakeStateCaller(
            [
                # 无真实 thread_id 的主管道行：不得把 pipeline_id 当 thread_id
                {"pipeline_id": "pipe-src", "agent.id": "agentos"},
            ]
        )
        notifier = pim_direct_notifier.PimDirectNotifier(
            store,
            emitter,
            state_caller=state,
            runtime=pim_runtime.NotifierRuntime(clock=clock, sleep=_make_sleep(clock)),
        )
        store.set_on_change(notifier.on_change)
        await notifier.on_domain_event(
            {"event": "session.created", "session_id": "th-old", "pipeline_id": "p-old"}
        )
        await notifier.on_domain_event({"event": "session.deleted", "session_id": "th-old"})
        assert notifier.active_thread_id == ""

        ev, _ = store.create(
            "event",
            {"title": "团队评审", "at": "2026-12-02 10:10", "source_pipeline_id": "pipe-src"},
        )
        await asyncio.wait_for(notifier.wait_task("event", ev["id"]), timeout=1.0)
        # 无真实 thread_id → 不误用 pipe-src 当 thread_id，而是进入挂起等待补发
        assert emitter.emitted == []
        assert ("event", ev["id"]) in notifier.pending_keys

        # 现在 state 返回多行：任务行、db 历史行、memory 其他行、memory+source_pid 精确行
        state.rows = [
            {"pipeline_id": "pipe-task", "agent.id": "agentos", "task.id": "t-1", "thread_id": "th-task", "source": "memory"},
            {"pipeline_id": "pipe-src", "agent.id": "agentos", "thread_id": "th-db", "source": "db"},
            {"pipeline_id": "pipe-other", "agent.id": "agentos", "thread_id": "th-other", "source": "memory"},
            {"pipeline_id": "pipe-src", "agent.id": "agentos", "thread_id": "th-real-src", "source": "memory"},
        ]
        ev2, _ = store.create(
            "event",
            {"title": "精确路由评审", "at": "2026-12-02 10:15", "source_pipeline_id": "pipe-src"},
        )
        await asyncio.wait_for(notifier.wait_task("event", ev2["id"]), timeout=1.0)
        assert len(emitter.emitted) == 1
        assert emitter.emitted[0][1]["thread_id"] == "th-real-src"
        assert emitter.emitted[0][1]["pipeline_id"] == "pipe-src"
        await notifier.stop()

        # state_caller 故障时记录 WARNING 日志并安全挂起
        async def broken_state(method: str, params: dict[str, Any]) -> Any:
            del method, params
            raise RuntimeError("state down")

        clock2 = FakeClock(datetime(2026, 12, 2, 10, 0, 0))
        store2 = pim_store.PimStore(tmp_path / "data2", clock=clock2)
        emitter2 = FakeEmitter()
        notifier2 = pim_direct_notifier.PimDirectNotifier(
            store2,
            emitter2,
            state_caller=broken_state,
            runtime=pim_runtime.NotifierRuntime(clock=clock2, sleep=_make_sleep(clock2)),
        )
        store2.set_on_change(notifier2.on_change)
        with caplog.at_level("WARNING"):
            t_err, _ = store2.create("todo", {"title": "探测失败项", "due": "2026-12-02 10:05"})
            await asyncio.wait_for(notifier2.wait_task("todo", t_err["id"]), timeout=1.0)
        assert ("todo", t_err["id"]) in notifier2.pending_keys
        assert any("pipeline-state.list 探测失败" in rec.message for rec in caplog.records)
        await notifier2.stop()

    async def test_flush_isolates_single_error_and_serializes_concurrent_events(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """S-1：单条补发异常不阻断后续项；并发会话事件经投递锁互斥不双发。"""
        clock = FakeClock(datetime(2026, 12, 2, 10, 0, 0))
        store = pim_store.PimStore(tmp_path / "data", clock=clock)

        class FlakySlowEmitter:
            def __init__(self, fail_id: str) -> None:
                self.fail_id = fail_id
                self.emitted: list[dict[str, Any]] = []

            async def emit(self, event: str, payload: dict[str, Any]) -> None:
                del event
                await asyncio.sleep(0)
                if payload["item_id"] == self.fail_id:
                    raise RuntimeError("ws frame send failed")
                self.emitted.append(dict(payload))

        t1, _ = store.create("todo", {"title": "坏帧项", "due": "2026-12-02 10:01"})
        t2, _ = store.create("todo", {"title": "好帧项", "due": "2026-12-02 10:02"})
        emitter = FlakySlowEmitter(fail_id=t1["id"])
        notifier = pim_direct_notifier.PimDirectNotifier(
            store,
            emitter,
            state_caller=FakeStateCaller([]),
            runtime=pim_runtime.NotifierRuntime(clock=clock, sleep=_make_sleep(clock)),
        )
        notifier.start()
        await asyncio.wait_for(notifier.wait_all(), timeout=1.0)
        assert notifier.pending_keys == frozenset({("todo", t1["id"]), ("todo", t2["id"])})

        # 并发触发两次 session.active_changed：t1 抛错被隔离并打日志，t2 只补发 1 次
        with caplog.at_level("ERROR"):
            await asyncio.gather(
                notifier.on_domain_event(
                    {"event": "session.active_changed", "session_id": "th-1", "pipeline_id": "p-1"}
                ),
                notifier.on_domain_event(
                    {"event": "session.active_changed", "session_id": "th-1", "pipeline_id": "p-1"}
                ),
            )
        assert [p["item_id"] for p in emitter.emitted] == [t2["id"]]
        assert any(t1["id"] in rec.message and "entity=todo" in rec.message for rec in caplog.records)
        await notifier.stop()

    async def test_non_entity_change_stale_repeat_and_reopen_clears_notified(
        self, tmp_path: Path
    ) -> None:
        """N-1：非 todo/event 忽略；陈年 repeat 排明日；事项完成清理已通知记录，重开后可再提醒。"""
        clock = FakeClock(datetime(2026, 12, 2, 10, 0, 0))
        store = pim_store.PimStore(tmp_path / "data", clock=clock)
        emitter = FakeEmitter()
        gate = asyncio.Event()
        notifier = pim_direct_notifier.PimDirectNotifier(
            store,
            emitter,
            runtime=pim_runtime.NotifierRuntime(clock=clock, sleep=_make_sleep(clock, gate)),
        )
        notifier.on_change("habit", "h1", None, {"id": "h1"})
        assert notifier.scheduled_keys == frozenset()

        # 已过当日时刻的 repeat 卡启动时直接排程明日槽位（不轰炸历史）
        todo_stale, _ = store.create(
            "todo", {"title": "晨会", "due": "2026-11-12 08:30", "repeat": "daily"}
        )
        notifier.start()
        assert ("todo", todo_stale["id"]) in notifier.scheduled_keys
        await notifier.stop()

        # 验证 N-1：已通知事项完成后再重开为活跃状态，同坐标可重新提醒（证明旧已通知条目已清理）
        clock2 = FakeClock(datetime(2026, 12, 2, 10, 0, 0))
        store2 = pim_store.PimStore(tmp_path / "data2", clock=clock2)
        emitter2 = FakeEmitter()
        notifier2 = pim_direct_notifier.PimDirectNotifier(
            store2,
            emitter2,
            runtime=pim_runtime.NotifierRuntime(clock=clock2, sleep=_make_sleep(clock2)),
        )
        store2.set_on_change(notifier2.on_change)
        await notifier2.on_domain_event(
            {"event": "session.created", "session_id": "th-1", "pipeline_id": "p-1"}
        )
        todo, _ = store2.create("todo", {"title": "重开验证", "due": "2026-12-02 10:02"})
        await asyncio.wait_for(notifier2.wait_task("todo", todo["id"]), timeout=1.0)
        assert len(emitter2.emitted) == 1

        store2.complete_todo(todo["id"])
        store2.update("todo", todo["id"], {"status": "today"})
        await asyncio.wait_for(notifier2.wait_task("todo", todo["id"]), timeout=1.0)
        assert len(emitter2.emitted) == 2
        await notifier2.stop()
