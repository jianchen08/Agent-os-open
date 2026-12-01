# @feature: FP-0.2.二 内部模块manifest | @vision: V3 可嵌入 | @ci: python-coverage
"""performance_monitor 采样段事件循环活性锁（1.4s 工具调用地板修复，从犯）。

背景（2026-12-01 定案）：``PerformanceMonitor._monitor_loop``/``detect_bottlenecks``
直调 ``get_system_metrics``，其内部 ``psutil.cpu_percent(interval=0.1)`` 同步睡
~100ms（每次调用两处：本体 + detect_bottlenecks 二次采样）跑在合宿宿主事件循环
线程上，与工具请求 handler 排队争用同一循环（py-spy 实证 ~12/857 样本）。

锁面（断行为，时序不变量）：
- get_system_metrics 执行期间心跳协程持续打点（采样下放后 max_gap ≪ 采样时长）；
- 快/慢两组输入防拟合：慢采样 0.25s（修复前必破 MAX_TICK_GAP）、快采样 0.02s；
- 采样确实发生（SystemMetrics 数值来自假身而非全零默认）。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[4]
_MON_DIR = _REPO_ROOT / "plugins" / "shared" / "monitoring"
_SHARED_ROOT = _REPO_ROOT / "plugins" / "shared"
for _p in (str(_MON_DIR), str(_SHARED_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import performance_monitor  # noqa: E402
from _libs.testing.loop_liveness import MAX_TICK_GAP, LoopTicker  # noqa: E402

pytestmark = pytest.mark.unit


def _make_monitor_with_slow_psutil(
    monkeypatch: Any, delay: float, calls: list[float]
) -> performance_monitor.PerformanceMonitor:
    """假 psutil：cpu_percent 同步睡 delay 秒（真实 interval=0.1 的可控缩比），
    其余采样面返回常数（不触碰真实系统调用）。"""
    monitor = performance_monitor.PerformanceMonitor()

    def fake_cpu_percent(interval: float | None = None) -> float:
        start = time.monotonic()
        time.sleep(delay)
        calls.append(time.monotonic() - start)
        return 42.0

    fake_psutil = SimpleNamespace(
        cpu_percent=fake_cpu_percent,
        virtual_memory=lambda: SimpleNamespace(percent=1.0),
        disk_usage=lambda _p: SimpleNamespace(percent=1.0),
        net_io_counters=lambda: SimpleNamespace(bytes_sent=1, bytes_recv=1),
    )
    monkeypatch.setattr(performance_monitor, "psutil", fake_psutil)
    return monitor


@pytest.mark.parametrize("delay", [0.25, 0.02])
async def test_get_system_metrics_does_not_starve_event_loop(
    monkeypatch: Any, delay: float
) -> None:
    """采样执行期间循环保持响应：max_gap < MAX_TICK_GAP（快/慢两组输入）。"""
    calls: list[float] = []
    monitor = _make_monitor_with_slow_psutil(monkeypatch, delay, calls)
    async with LoopTicker() as ticker:
        metrics = await monitor.get_system_metrics()
    assert ticker.max_gap < MAX_TICK_GAP, (
        f"cpu_percent(delay={delay}s) 阻塞事件循环 {ticker.max_gap:.3f}s"
    )
    assert calls, "采样未执行（实现走形：不采样）"
    assert metrics.cpu_usage == 42.0, "采样数值未来自 psutil（实现走形）"
