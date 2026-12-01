"""任务级硬超时兜底接线测试（任务书 91c0e6883e46 AC5 / f9e86ac54f7c 实施轮第 2 步）。

兜底语义（进展检测为主判据后的最终防线，防判据失效时永久卡住）：
- 任务总墙钟按 agent_level 分级，L2/L3 统一 86400s（24h，人类介入量级），
  L1（主调度层）不设限；
- run.started 时挂载（幂等：已有活跃 timer 不重置——总墙钟跨 run 累计，
  重启→resume 打转循环不吃重置红利）；
- run 真终态（completed/failed 派生）与用户停止（run.cancelled→stopped）时取消；
- 超时到点裁决：非终态任务行写 failed + failure_class=hard_timeout + 可解释
  reason（含超时秒数），经 event-bus 派生 task_failed 唤醒上级 + 父挂号清除
  （复用既有终态通路）；真终态与用户侧裁决（stopped/deleted）不覆盖。
"""
# @feature: FP-0.2.〇 管道引擎 | @vision: V2 全能闭环 | @ci: python-coverage
from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_DIR = Path(__file__).resolve().parent
_EVICT_NAMES = (
    "task_types",
    "timer_manager",
    "events",
)


@pytest.fixture(autouse=True)
def _isolate_plugin_modules():
    """裸名逐出（timer_manager/events 平铺裸名，防兄弟测试代际串扰）。"""
    d = str(_DIR)
    was = d in sys.path
    if not was:
        sys.path.insert(0, d)
    saved: dict[str, Any] = {}
    for name in _EVICT_NAMES:
        for key in [name, f"tasks.{name}"]:
            if key in sys.modules:
                saved[key] = sys.modules.pop(key)
    yield
    for key in [name for name in _EVICT_NAMES if f"tasks.{name}" in sys.modules]:
        sys.modules.pop(key, None)
    if not was and d in sys.path:
        sys.path.remove(d)
    for key, mod in saved.items():
        sys.modules[key] = mod


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, str(_DIR / f"{name}.py"))
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_tm = _load("timer_manager")
_ev = _load("events")


class _FakeCap:
    """pipeline-state / event-bus 桩：记录调用，list 返回预置行。"""

    def __init__(self, rows: list[dict[str, Any]] | None = None):
        self.rows = rows or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, method: str, params: dict[str, Any]) -> Any:
        self.calls.append((method, params))
        if method == "list":
            return self.rows
        return {}


def _row(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "pipeline_id": "task-abc",
        "task.id": "task-abc",
        "task.status": "running",
        "agent_level": "L2",
        "lineage.parent_pipeline_id": "parent-1",
        "task.goal": "干活",
    }
    base.update(over)
    return base


def _session_row() -> dict[str, Any]:
    """会话主管道行：task.* 自身键与血缘键全空（D1 身份判据两侧皆空）。

    注意：is_task_state 以「非空值」为声明判据，只置 task.id=None 不构成
    会话行——task.status/task.goal 等兄弟键非空仍算任务行。
    """
    return {
        "pipeline_id": "chat-1",
        "task.id": None,
        "task.status": None,
        "task.goal": None,
        "lineage.parent_pipeline_id": None,
    }


class TestBackstopValues:
    def test_by_level_extended_to_24h(self) -> None:
        _tm.TimerManager.reset_instance()
        try:
            mgr = _tm.TimerManager.get_instance()
            assert mgr.task_max_duration_for_level("L1") is None
            assert mgr.task_max_duration_for_level("L2") == 86400
            assert mgr.task_max_duration_for_level("L3") == 86400
        finally:
            _tm.TimerManager.reset_instance()


class TestArmCancel:
    def test_arm_creates_timer_with_level_value(self) -> None:
        _tm.TimerManager.reset_instance()
        try:
            mgr = _tm.TimerManager.get_instance()
            ok = asyncio.run(_ev.arm_task_hard_timeout("task-abc", _FakeCap([_row()])))
            assert ok is True
            timer = mgr.get_timer_status("task-abc")
            assert timer is not None
            assert timer.timeout_duration == 86400.0
        finally:
            _tm.TimerManager.reset_instance()

    def test_arm_unknown_level_falls_back_to_task_scale(self) -> None:
        # 缺失/未知 agent_level 按 L2 档（任务量级 24h）兜底——1h 兼容缺省
        # 对合法长任务是误杀面。
        _tm.TimerManager.reset_instance()
        try:
            mgr = _tm.TimerManager.get_instance()
            ok = asyncio.run(
                _ev.arm_task_hard_timeout(
                    "task-abc", _FakeCap([_row(agent_level=None)])
                )
            )
            assert ok is True
            timer = mgr.get_timer_status("task-abc")
            assert timer is not None
            assert timer.timeout_duration == 86400.0
        finally:
            _tm.TimerManager.reset_instance()

    def test_arm_l1_not_limited(self) -> None:
        _tm.TimerManager.reset_instance()
        try:
            mgr = _tm.TimerManager.get_instance()
            ok = asyncio.run(
                _ev.arm_task_hard_timeout(
                    "task-abc", _FakeCap([_row(agent_level="L1")])
                )
            )
            assert ok is False
            assert mgr.get_timer_status("task-abc") is None
        finally:
            _tm.TimerManager.reset_instance()

    def test_arm_idempotent_never_resets(self) -> None:
        # 总墙钟语义：run 重启（resume 循环）重挂载不得重置剩余墙钟。
        _tm.TimerManager.reset_instance()
        try:
            mgr = _tm.TimerManager.get_instance()
            asyncio.run(_ev.arm_task_hard_timeout("task-abc", _FakeCap([_row()])))
            first = mgr.get_timer_status("task-abc")
            assert first is not None
            ok2 = asyncio.run(_ev.arm_task_hard_timeout("task-abc", _FakeCap([_row()])))
            assert ok2 is False
            again = mgr.get_timer_status("task-abc")
            assert again is first, "重复挂载必须复用原 timer（不重置总墙钟）"
        finally:
            _tm.TimerManager.reset_instance()

    def test_arm_skips_session_row(self) -> None:
        _tm.TimerManager.reset_instance()
        try:
            ok = asyncio.run(
                _ev.arm_task_hard_timeout("chat-1", _FakeCap([_session_row()]))
            )
            assert ok is False
        finally:
            _tm.TimerManager.reset_instance()

    def test_arm_skips_unknown_pipeline(self) -> None:
        _tm.TimerManager.reset_instance()
        try:
            ok = asyncio.run(_ev.arm_task_hard_timeout("ghost", _FakeCap([])))
            assert ok is False
        finally:
            _tm.TimerManager.reset_instance()

    def test_cancel_removes_timer(self) -> None:
        _tm.TimerManager.reset_instance()
        try:
            mgr = _tm.TimerManager.get_instance()
            asyncio.run(_ev.arm_task_hard_timeout("task-abc", _FakeCap([_row()])))
            asyncio.run(_ev.cancel_task_hard_timeout("task-abc"))
            assert mgr.get_timer_status("task-abc") is None
        finally:
            _tm.TimerManager.reset_instance()


class TestExpiryVerdict:
    def test_expiry_writes_failed_and_emits_task_failed(self) -> None:
        _tm.TimerManager.reset_instance()
        try:
            state_cap = _FakeCap([_row()])
            bus_cap = _FakeCap()
            asyncio.run(_ev.arm_task_hard_timeout("task-abc", state_cap, bus_cap))
            mgr = _tm.TimerManager.get_instance()
            timer = mgr.get_timer_status("task-abc")
            assert timer is not None
            assert timer.callback is not None
            # 手动触发超时回调（既有 test_timer_manager 同款，不真等 24h）。
            # 回调在无运行循环上下文同步跑完裁决（asyncio.run 通路），
            # 断言即时有效，无需事件循环收尾。
            timer.callback("task-abc")
            updates = [p for m, p in state_cap.calls if m == "update"]
            assert updates, "超时裁决必须写终态"
            fields = updates[-1]["fields"]
            assert fields["task.status"] == "failed"
            assert fields["task.failure_class"] == "hard_timeout"
            reason = str(fields["task.failure_reason"])
            assert "86400" in reason, "reason 必须写明超时秒数（可解释）"
            # 父管道挂号键先于投影清除（信号③回执，updates[0]）
            assert "task.subtasks_pending.task-abc" in updates[0]["fields"]
            emits = [p for m, p in bus_cap.calls if m == "emit_domain"]
            assert emits
            assert emits[-1]["event"] == "task_failed"
            tags = emits[-1]["tags"]
            assert tags["pipeline_id"] == "task-abc"
            assert tags["parent_pipeline_id"] == "parent-1"
            assert tags["failure_class"] == "hard_timeout"
        finally:
            _tm.TimerManager.reset_instance()

    def test_expiry_skips_completed(self) -> None:
        # 终态不可覆盖：已完成任务到点不写不派生。
        _tm.TimerManager.reset_instance()
        try:
            state_cap = _FakeCap([_row(**{"task.status": "completed"})])
            bus_cap = _FakeCap()
            asyncio.run(_ev.arm_task_hard_timeout("task-abc", state_cap, bus_cap))
            mgr = _tm.TimerManager.get_instance()
            timer = mgr.get_timer_status("task-abc")
            assert timer is not None
            assert timer.callback is not None
            timer.callback("task-abc")
            assert not [p for m, p in state_cap.calls if m == "update"]
            assert not [p for m, p in bus_cap.calls if m == "emit_domain"]
        finally:
            _tm.TimerManager.reset_instance()

    def test_expiry_skips_failed(self) -> None:
        # failed 同为真终态：不覆盖（防上一轮死因被墙钟裁决改写）。
        _tm.TimerManager.reset_instance()
        try:
            state_cap = _FakeCap([_row(**{"task.status": "failed"})])
            bus_cap = _FakeCap()
            asyncio.run(_ev.arm_task_hard_timeout("task-abc", state_cap, bus_cap))
            timer = _tm.TimerManager.get_instance().get_timer_status("task-abc")
            assert timer is not None
            assert timer.callback is not None
            timer.callback("task-abc")
            assert not [p for m, p in state_cap.calls if m == "update"]
            assert not [p for m, p in bus_cap.calls if m == "emit_domain"]
        finally:
            _tm.TimerManager.reset_instance()

    def test_expiry_skips_session_row(self) -> None:
        _tm.TimerManager.reset_instance()
        try:
            state_cap = _FakeCap([_session_row()])
            bus_cap = _FakeCap()
            # 会话行 arm 已跳过（无 timer），直接驱动裁决函数验证防御
            asyncio.run(_ev._hard_timeout_expiry("chat-1", state_cap, bus_cap))
            assert not [p for m, p in state_cap.calls if m == "update"]
            assert not [p for m, p in bus_cap.calls if m == "emit_domain"]
        finally:
            _tm.TimerManager.reset_instance()
