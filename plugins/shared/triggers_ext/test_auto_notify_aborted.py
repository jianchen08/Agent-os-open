# @feature: FP-0.2.〇 管道引擎 | @ci: python-coverage
"""triggers_ext 异常终止通知（task_run_aborted）单元测试。

缺陷实证（装机 2026-12-09 a52b9218c846）：已完成任务的追加 run 以
dropped_tool_calls 终止，上级零通知。

契约：task_run_aborted 事件携带非空 parent_pipeline_id → 向投递目标注入
「运行异常终止」通知——措辞不得读作任务失败（任务终态保持 completed）；
``[系统通知]`` 前缀与 ``(ID: <task_id>)`` 锚保留在前（出站衰减契约，ADR
2026-09-30）；注入器、投递目标解析与自激熔断同 task_completed/task_failed。
真值 = docs/req/M-ENGINE/FP-TASK/FP-TASK.md AC-20。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent  # plugins/shared/triggers_ext/
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

from triggers.manager import TriggerManager  # noqa: E402

_ABORTED_REASON = "运行终止（工具调用被丢弃）"
_NOTICE_PREFIX = "[系统通知] 子任务 '写周报' (ID: t_aborted)"


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class FakeClock:
    """可推进单调钟：熔断窗口经显式推进断言，非 sleep。"""

    def __init__(self) -> None:
        self.now = 1000.0

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def __call__(self) -> float:
        return self.now


class AbortedHarness:
    """异常终止通知驱动器：发 task_run_aborted 域事件，收集父管道注入。"""

    def __init__(self) -> None:
        self.clock = FakeClock()
        self.received: list[tuple[str, str, str]] = []
        self.mgr = TriggerManager(clock=self.clock)

        async def fake_injector(pipeline_id: str, message: str, user_id: str, state: dict | None = None) -> str:
            self.received.append((pipeline_id, message, user_id))
            return "ok"

        self.mgr.set_injector(fake_injector)

    def fire(self, event: str = "task_run_aborted", times: int = 1, **overrides: Any) -> None:
        data = {
            "pipeline_id": "child_pipe",
            "task_id": "t_aborted",
            "parent_pipeline_id": "parent_pipe",
            "user_id": "u_admin",
            "title": "写周报",
            "failure_reason": _ABORTED_REASON,
        }
        data.update(overrides)
        for _ in range(times):
            _run(self.mgr.handle_domain_event(event, data))


def test_aborted_notice_injected_to_parent_and_reads_as_aborted_not_failed() -> None:
    """核心复现（装机 2026-12-09）：此前该 run 的终止对上级零通知。"""
    h = AbortedHarness()
    h.fire()
    assert len(h.received) == 1
    target, message, user_id = h.received[0]
    assert target == "parent_pipe"
    assert user_id == "u_admin"
    # 衰减锚：前缀与 (ID: <task_id>) 必须在消息最前
    assert message.startswith(_NOTICE_PREFIX)
    assert "异常终止" in message
    assert _ABORTED_REASON in message
    assert "completed" in message, "必须言明任务终态未被推翻"
    assert "失败 ❌" not in message, "不得读作任务失败"
    assert "已完成 ✅" not in message


def test_aborted_notice_without_reason_still_names_the_task() -> None:
    """死因缺席（署名未随事件带出）不得吞掉通知本身。"""
    h = AbortedHarness()
    h.fire(failure_reason="")
    assert len(h.received) == 1
    assert "异常终止" in h.received[0][1]
    assert _ABORTED_REASON not in h.received[0][1]


def test_aborted_notice_targets_wakeup_target_with_bubble_hint() -> None:
    """事件带 wakeup_target_pipeline_id → 注入冒泡终点，尾部附上送提示
    （[系统通知] 前缀与 ID 锚原样在前）。"""
    h = AbortedHarness()
    h.fire(wakeup_target_pipeline_id="pipe_grand")
    assert len(h.received) == 1
    target, message, _ = h.received[0]
    assert target == "pipe_grand"
    assert message.startswith(_NOTICE_PREFIX)
    assert "（经由已终态父任务 parent_pipe 上送）" in message


def test_aborted_notice_without_parent_is_not_injected() -> None:
    """无父锚点（根任务）→ 无投递目标，不注入。"""
    h = AbortedHarness()
    h.fire(parent_pipeline_id="")
    assert h.received == []


def test_aborted_notice_third_onward_breaks_within_window() -> None:
    """自激熔断：与完成/失败通知同一闸，窗内第 3 次起不再注入。"""
    h = AbortedHarness()
    h.fire(times=5)
    assert len(h.received) == 2, "窗内第 3 次起不再注入"


def test_completed_notice_does_not_consume_aborted_key() -> None:
    """熔断键 (parent, task, event)：完成通知不占异常终止通知的额度。"""
    h = AbortedHarness()
    h.fire("task_completed")
    h.fire()
    assert len(h.received) == 2
    assert "第 2 次" not in h.received[1][1], "异常终止通知是该键窗内第 1 次"


def test_aborted_notice_window_rolling_restores_injection() -> None:
    h = AbortedHarness()
    h.fire(times=3)
    h.clock.advance(601.0)
    h.fire()
    assert len(h.received) == 3, "窗滚过后重新计数"
