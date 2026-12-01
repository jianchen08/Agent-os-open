# @feature: FP-0.2.二 内部模块manifest | @vision: V3 可嵌入 | @ci: python-coverage
"""mem_watch 采样循环事件循环活性锁（1.4s 工具调用地板定案修复，py-spy 实证主犯）。

背景（2026-12-01 插件调用 1.4s 地板定案）：合宿宿主全部成员共享主线程单一
asyncio 事件循环，工具请求 handler 必须在该循环上排队。mem_watch._loop 把
``collect_sample()``（psutil.process_iter 同步扫全系统进程，Windows 单轮
~1.7s）直接跑在循环线程上——py-spy 45s 窗 857 样本中 88% 落在该调用，工具
请求平均等待 ~半轮扫描即 1.4s 地板本体。

锁面（断行为，时序不变量）：
- 采样执行期间心跳协程持续打点（采样经 to_thread 下放后 max_gap ≪ 采样时长）；
- 快/慢两组输入防拟合：慢采样 0.25s（修复前必破 MAX_TICK_GAP）、快采样 0.02s；
- 采样确实发生（假身调用计数 ≥1，防实现走形成"不采样"）。
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[4]
_MON_DIR = _REPO_ROOT / "plugins" / "shared" / "monitoring"
_SHARED_ROOT = _REPO_ROOT / "plugins" / "shared"
for _p in (str(_MON_DIR), str(_SHARED_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import mem_watch  # noqa: E402
from _libs.testing.loop_liveness import MAX_TICK_GAP, LoopTicker  # noqa: E402

pytestmark = pytest.mark.unit


def _install_slow_sample(
    monkeypatch: Any, delay: float, calls: list[float]
) -> None:
    """collect_sample 假身：同步阻塞 delay 秒（真实 process_iter 的可控缩比）。"""

    def fake_sample() -> dict[str, Any]:
        start = time.monotonic()
        time.sleep(delay)
        calls.append(time.monotonic() - start)
        return {
            "ts": "T",
            "sys_used_pct": 1.0,
            "sys_avail_mb": 1.0,
            "procs": [],
        }

    monkeypatch.setattr(mem_watch, "collect_sample", fake_sample)


async def _run_loop_with_ticker(
    watch: mem_watch.MemWatch, window: float
) -> float:
    """在 LoopTicker 观测下跑 watch._loop 一个采样轮，返回最大心跳间隔。

    顺序铁律：先进入 ticker 上下文（拿到基线 tick），再 start() 触发采样——
    首个同步阻塞若发生在首个基线 tick 之前，间隙测量对它天然失明
    （实测：先 create_task 后进 ticker 时 0.25s 阻塞测得 max_gap≈0.01s）。
    """
    async with LoopTicker() as ticker:
        await watch.start()
        await asyncio.sleep(window)
    await watch.stop()
    return ticker.max_gap


async def test_slow_sample_does_not_starve_event_loop(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """慢采样（0.25s）期间循环保持响应：max_gap < MAX_TICK_GAP。

    修复前 collect_sample 同步执行 0.25s，ticker 心跳被饿 ≥0.25s 必红；
    修复后采样下放线程池，心跳间隔趋近 ticker 自身 interval。
    """
    calls: list[float] = []
    _install_slow_sample(monkeypatch, delay=0.25, calls=calls)
    watch = mem_watch.MemWatch(log_path=tmp_path / "mem_watch.jsonl", interval_secs=60.0)
    max_gap = await _run_loop_with_ticker(watch, window=0.45)
    assert max_gap < MAX_TICK_GAP, f"采样阻塞事件循环 {max_gap:.3f}s ≥ {MAX_TICK_GAP}s"
    assert calls, "采样未执行（实现走形：不采样）"


async def test_fast_sample_still_samples_and_loops(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """快采样（0.02s）对照：采样正常发生、循环活性语义不因修复走形。"""
    calls: list[float] = []
    _install_slow_sample(monkeypatch, delay=0.02, calls=calls)
    watch = mem_watch.MemWatch(log_path=tmp_path / "mem_watch.jsonl", interval_secs=60.0)
    max_gap = await _run_loop_with_ticker(watch, window=0.2)
    assert max_gap < MAX_TICK_GAP
    assert calls, "采样未执行（实现走形：不采样）"
    assert calls[0] >= 0.0
