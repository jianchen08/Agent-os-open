"""pim direct 档日程后台定向提醒器——零轮询、零 LLM 消耗、全局推送。

每个活跃的 direct 档 todo/event 对应一个定向 asyncio.Task：
- 睡到下一次到点时刻（长延迟按 1h 分段，避免系统休眠/时钟漂移后睡过头）；
- 到点复查 store 真值（仍活跃 + 仍为 direct + 未被 ack），经 ``frontend.emit``
  推送 ``pim_reminder`` 帧 → 前端弹出应用内通知与 OS 原生系统通知，无需打开
  「今日」面板；
- repeat 事项推送或挂起后自动排程下一次发生时刻；
- 推送时尚无可用真实会话路由坐标（thread_id）则暂存 pending，待收到
  ``session.created`` / ``session.active_changed`` 时复查真值补发。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from pim_parse import parse_iso_dt
from pim_recurrence import first_scheduled_slot, next_occurrence
from pim_runtime import (
    FrontendEmitterProtocol,
    NotifierRuntime,
    StateCallerFn,
    as_aware,
    find_main_pipeline_route,
    local_zone,
)
from pim_store import EVENT_ACTIVE_STATUSES, TODO_ACTIVE_STATUSES, PimStore

logger = logging.getLogger(__name__)

_ENTITIES = ("todo", "event")
_MAX_SLEEP_SECONDS = 3600.0
_RECENT_PAST_WINDOW = timedelta(minutes=5)


class PimDirectNotifier:
    """按 direct 档 todo/event 的到点时刻定向推送 ``pim_reminder`` 前端事件。"""

    def __init__(
        self,
        store: PimStore,
        frontend_emitter: FrontendEmitterProtocol | None = None,
        *,
        state_caller: StateCallerFn | None = None,
        runtime: NotifierRuntime | None = None,
    ) -> None:
        rt = runtime or NotifierRuntime()
        self._store = store
        self._emitter = frontend_emitter
        self._clock = rt.clock
        self._sleep = rt.sleep
        self._state_call = state_caller
        self._tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._notified: dict[tuple[str, str], str] = {}
        self._pending_delivery: dict[tuple[str, str], dict[str, Any]] = {}
        self._deliver_lock = asyncio.Lock()
        self._latest_thread_id = ""
        self._latest_pipeline_id = ""
        self._closed = False

    @property
    def scheduled_keys(self) -> frozenset[tuple[str, str]]:
        """当前已排程的 ``(entity, item_id)`` 只读集合。"""
        return frozenset(self._tasks)

    @property
    def pending_keys(self) -> frozenset[tuple[str, str]]:
        """当前挂起等待会话路由补发的 ``(entity, item_id)`` 只读集合。"""
        return frozenset(self._pending_delivery)

    @property
    def active_thread_id(self) -> str:
        """当前追踪到的活跃会话 ``thread_id``（无则空串）。"""
        return self._latest_thread_id

    async def wait_task(self, entity: str, item_id: str) -> None:
        """等待指定事项当前的单次排程任务结束（未排程则立即返回）。"""
        task = self._tasks.get((entity, item_id))
        if task is not None:
            await task

    async def wait_all(self) -> None:
        """等待当前所有在途排程任务结束（快照集合）。"""
        tasks = list(self._tasks.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def start(self) -> None:
        """启动：为 store 中所有活跃 direct 事项排程下一次到点提醒（幂等）。"""
        if self._closed:
            return
        for entity in _ENTITIES:
            for record in self._store.list_records(entity):
                item_id = str(record.get("id") or "")
                if item_id:
                    self._schedule_item(entity, item_id, record, from_startup=True)

    async def stop(self) -> None:
        """停机：取消全部在途定向提醒任务。"""
        self._closed = True
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def on_change(
        self,
        entity: str,
        key: str,
        before: dict[str, Any] | None,
        after: dict[str, Any] | None,
    ) -> None:
        """store 变更观察者：活跃 direct 事项重排，其余取消并清理待投递与已通知记录。"""
        del before, after
        if entity not in _ENTITIES:
            return
        task_key = (entity, key)
        record = self._store.get(entity, key)
        if record is None or not self._is_direct_active(entity, record):
            self._cancel(task_key)
            self._pending_delivery.pop(task_key, None)
            self._notified.pop(task_key, None)
            return
        self._schedule_item(entity, key, record, from_startup=False)

    async def on_domain_event(self, params: dict[str, Any]) -> None:
        """记录活跃会话路由坐标，并补发挂起的 direct 提醒。"""
        event = str(params.get("event") or "")
        if event in ("session.created", "session.active_changed"):
            pipeline_id = str(params.get("pipeline_id") or "")
            session_id = str(params.get("session_id") or "")
            if pipeline_id:
                self._latest_pipeline_id = pipeline_id
            if session_id:
                self._latest_thread_id = session_id
            await self._flush_pending_deliveries()
            return
        if event == "session.deleted":
            if str(params.get("session_id") or "") == self._latest_thread_id:
                self._latest_thread_id = ""
                self._latest_pipeline_id = ""

    def _schedule_item(
        self,
        entity: str,
        item_id: str,
        record: dict[str, Any],
        *,
        from_startup: bool,
    ) -> None:
        if self._closed:
            return
        task_key = (entity, item_id)
        self._cancel(task_key)
        if not self._is_direct_active(entity, record):
            return
        target = self._next_target(entity, record, from_startup=from_startup)
        if target is None:
            return
        occurrence, target_dt = target
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._tasks[task_key] = loop.create_task(
            self._wait_and_fire(entity, item_id, occurrence, target_dt)
        )

    def _next_target(
        self,
        entity: str,
        record: dict[str, Any],
        *,
        from_startup: bool,
    ) -> tuple[str, datetime] | None:
        """计算该事项下一次待推送的 (occurrence, target_dt)。"""
        zone = local_zone()
        now = self._clock()
        now_aware = as_aware(now, zone)
        item_id = str(record.get("id") or "")
        ack_for = str(record.get("reminder_ack_for") or "")
        repeat = str(record.get("repeat") or "") if entity == "todo" else ""
        field = "due" if entity == "todo" else "at"
        raw_time = str(record.get(field) or "")

        # 1) 刚到点未确认（距今 <= 5 分钟或非启动新落盘的已到点一次性事项）→ 立即推送
        effective = str(self._store.effective_occurrence(record).get("_occurrence_effective") or "")
        if (
            effective
            and effective != ack_for
            and not self._is_notified(entity, item_id, effective)
            and not self._is_pending_occurrence(entity, item_id, effective)
        ):
            eff_dt = parse_iso_dt(effective)
            if eff_dt is not None:
                eff_aware = as_aware(eff_dt, zone)
                within_window = (now_aware - eff_aware) <= _RECENT_PAST_WINDOW
                if within_window or (not from_startup and not repeat):
                    return (effective, now_aware)

        # 2) 未来明确时刻
        if raw_time:
            dt = parse_iso_dt(raw_time)
            if dt is not None:
                dt_aware = as_aware(dt, zone)
                if dt_aware > now_aware:
                    return (raw_time, dt_aware)
                if repeat:
                    nxt = next_occurrence(repeat, raw_time, now)
                    nxt_dt = parse_iso_dt(nxt) if nxt else None
                    if nxt and nxt_dt is not None:
                        return (nxt, as_aware(nxt_dt, zone))
            return None

        # 3) 无结构化时刻的 repeat 事项 → 默认槽（当日 09:00 起首个未来槽）
        if repeat:
            base = now.replace(hour=9, minute=0, second=0, microsecond=0)
            slot = first_scheduled_slot(repeat, base)
            if slot is None:
                return None
            slot_str = slot.strftime("%Y-%m-%d %H:%M")
            slot_aware = as_aware(slot, zone)
            if slot_aware > now_aware:
                return (slot_str, slot_aware)
            nxt = next_occurrence(repeat, slot_str, now)
            nxt_dt = parse_iso_dt(nxt) if nxt else None
            if nxt and nxt_dt is not None:
                return (nxt, as_aware(nxt_dt, zone))
        return None

    async def _wait_and_fire(
        self,
        entity: str,
        item_id: str,
        occurrence: str,
        target_dt: datetime,
    ) -> None:
        task_key = (entity, item_id)
        current_task = asyncio.current_task()
        try:
            zone = local_zone()
            while True:
                now_aware = as_aware(self._clock(), zone)
                remaining = (target_dt - now_aware).total_seconds()
                if remaining <= 0:
                    break
                await self._sleep(min(remaining, _MAX_SLEEP_SECONDS))

            if self._closed or self._tasks.get(task_key) is not current_task:
                return
            record = self._store.get(entity, item_id)
            if record is None or not self._is_direct_active(entity, record):
                self._notified.pop(task_key, None)
                return
            if str(record.get("reminder_ack_for") or "") == occurrence:
                if self._tasks.get(task_key) is current_task:
                    self._tasks.pop(task_key, None)
                    self._reschedule_if_repeat(entity, item_id, record)
                return

            already_notified = self._is_notified(entity, item_id, occurrence)
            delivered = False
            if not already_notified:
                delivered = await self._deliver(entity, item_id, occurrence)

            if self._closed or self._tasks.get(task_key) is not current_task:
                return
            latest_record = self._store.get(entity, item_id)
            if latest_record is None or not self._is_direct_active(entity, latest_record):
                self._notified.pop(task_key, None)
                return
            should_reschedule = (
                delivered
                or already_notified
                or self._is_notified(entity, item_id, occurrence)
                or self._is_pending_occurrence(entity, item_id, occurrence)
            )
            if should_reschedule and self._tasks.get(task_key) is current_task:
                self._tasks.pop(task_key, None)
                self._reschedule_if_repeat(entity, item_id, latest_record)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — 单事项失败不拖垮其余提醒
            logger.exception(
                "[pim_direct_notifier] 定向提醒执行失败 | entity=%s id=%s",
                entity,
                item_id,
            )
        finally:
            if self._tasks.get(task_key) is current_task:
                self._tasks.pop(task_key, None)

    def _reschedule_if_repeat(self, entity: str, item_id: str, record: dict[str, Any]) -> None:
        if entity == "todo" and str(record.get("repeat") or ""):
            self._schedule_item(entity, item_id, record, from_startup=True)

    async def _deliver(
        self,
        entity: str,
        item_id: str,
        occurrence: str,
    ) -> bool:
        task_key = (entity, item_id)
        async with self._deliver_lock:
            if self._closed:
                return False
            record = self._store.get(entity, item_id)
            if record is None or not self._is_direct_active(entity, record):
                self._pending_delivery.pop(task_key, None)
                self._notified.pop(task_key, None)
                return False
            if (
                str(record.get("reminder_ack_for") or "") == occurrence
                or self._is_notified(entity, item_id, occurrence)
            ):
                self._pending_delivery.pop(task_key, None)
                return False
            if self._emitter is None:
                return False
            route = await self._resolve_route(record)
            payload = {
                "entity": entity,
                "item_id": item_id,
                "title": str(record.get("title") or "日程提醒"),
                "occurrence": occurrence,
            }
            if route is None:
                self._pending_delivery[task_key] = payload
                return False
            thread_id, pipeline_id = route
            frame = {**payload, "thread_id": thread_id, "pipeline_id": pipeline_id}
            await self._emitter.emit("pim_reminder", frame)
            self._notified[task_key] = occurrence
            self._pending_delivery.pop(task_key, None)
            logger.info(
                "[pim_direct_notifier] direct 日程提醒已推送 | entity=%s id=%s occurrence=%s thread=%s",
                entity,
                item_id,
                occurrence,
                thread_id,
            )
            return True

    async def _flush_pending_deliveries(self) -> None:
        if not self._pending_delivery:
            return
        for (entity, item_id), item in list(self._pending_delivery.items()):
            record = self._store.get(entity, item_id)
            occurrence = str(item.get("occurrence") or "")
            if (
                record is None
                or not self._is_direct_active(entity, record)
                or str(record.get("reminder_ack_for") or "") == occurrence
                or self._is_notified(entity, item_id, occurrence)
            ):
                self._pending_delivery.pop((entity, item_id), None)
                if record is None or not self._is_direct_active(entity, record):
                    self._notified.pop((entity, item_id), None)
                continue
            try:
                await self._deliver(entity, item_id, occurrence)
            except Exception:  # noqa: BLE001 — 单条补发失败不阻断其余挂起项
                logger.exception(
                    "[pim_direct_notifier] 待投递提醒补发失败 | entity=%s id=%s",
                    entity,
                    item_id,
                )

    async def _resolve_route(self, record: dict[str, Any]) -> tuple[str, str] | None:
        """解析前端 WS 路由坐标 (thread_id, pipeline_id)；无真实 thread_id 返回 None。"""
        source_pid = str(record.get("source_pipeline_id") or "")
        if self._latest_thread_id:
            return (self._latest_thread_id, source_pid or self._latest_pipeline_id)
        if self._state_call is None:
            return None
        try:
            rows = await self._state_call("list", {})
        except Exception as exc:  # noqa: BLE001 — 探测失败等待会话事件
            logger.warning(
                "[pim_direct_notifier] pipeline-state.list 探测失败 | err=%s", exc
            )
            return None
        preferred_pid = source_pid or self._latest_pipeline_id
        route = find_main_pipeline_route(
            rows,
            preferred_pipeline_id=preferred_pid,
            require_thread_id=True,
        )
        if route is None:
            return None
        thread_id, pipeline_id = route
        return (thread_id, pipeline_id or preferred_pid)

    def _is_notified(self, entity: str, item_id: str, occurrence: str) -> bool:
        return self._notified.get((entity, item_id)) == occurrence

    def _is_pending_occurrence(self, entity: str, item_id: str, occurrence: str) -> bool:
        pending = self._pending_delivery.get((entity, item_id))
        return isinstance(pending, dict) and str(pending.get("occurrence") or "") == occurrence

    def _cancel(self, task_key: tuple[str, str]) -> None:
        task = self._tasks.pop(task_key, None)
        if task is not None:
            task.cancel()

    @staticmethod
    def _is_direct_active(entity: str, record: dict[str, Any]) -> bool:
        if str(record.get("reminder_mode") or "direct") != "direct":
            return False
        if entity == "todo":
            return str(record.get("status") or "") in TODO_ACTIVE_STATUSES
        return str(record.get("status") or "") in EVENT_ACTIVE_STATUSES
