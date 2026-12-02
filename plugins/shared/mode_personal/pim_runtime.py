"""mode_personal 运行时公共辅助：时区对齐、主管道发现与类型契约。

供 ``pim_direct_notifier`` 与 ``pim_trigger_sync`` 共用，避免时区解析和
``pipeline-state.list`` 主管道筛选规则跨模块复制漂移。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from agentos_plugin_sdk import get_settings

ClockFn = Callable[[], datetime]
SleepFn = Callable[[float], Awaitable[Any]]
StateCallerFn = Callable[[str, dict[str, Any]], Awaitable[Any]]
CapabilityCallerFn = Callable[[str, dict[str, Any]], Awaitable[Any]]
SessionCreatorFn = Callable[[str], Awaitable[dict[str, Any] | None]]


class FrontendEmitterProtocol(Protocol):
    """前端 WS 事件发射最小协议（兼容 SDK FrontendEmitter 与测试替身）。"""

    async def emit(self, event: str, payload: dict[str, Any]) -> Any: ...


@dataclass(frozen=True)
class NotifierRuntime:
    """定向提醒器时钟/睡眠注入容器（生产走系统默认，测试注入确定性时钟与睡眠）。"""

    clock: ClockFn = datetime.now
    sleep: SleepFn = asyncio.sleep


def local_zone() -> tzinfo:
    """APP_TIMEZONE 时区；配置不可用回退系统本地时区（最后 UTC）。"""
    try:
        return ZoneInfo(get_settings().timezone)
    except Exception:  # noqa: BLE001 — 时区缺失不阻断提醒/触发器排程
        return datetime.now().astimezone().tzinfo or UTC


def as_aware(dt: datetime, zone: tzinfo) -> datetime:
    """将无时区 datetime 绑定到指定时区；已带时区信息则原样返回。"""
    return dt.replace(tzinfo=zone) if dt.tzinfo is None else dt


def is_main_pipeline_row(row: Any) -> bool:
    """判断 pipeline-state 行是否属于主 agent（agentos）且非任务管道。"""
    if not isinstance(row, dict):
        return False
    agent_id = str(row.get("agent.id") or row.get("agent_id") or "")
    if agent_id != "agentos":
        return False
    return not (row.get("task.id") or row.get("task.status"))


def find_main_pipeline_route(
    rows: Any,
    *,
    preferred_pipeline_id: str = "",
    require_thread_id: bool = False,
) -> tuple[str, str] | None:
    """从 pipeline-state.list 结果中筛选主管道路由 ``(thread_id, pipeline_id)``。

    筛选口径：兼容 ``agent.id`` / ``agent_id == "agentos"``，排除带
    ``task.id`` / ``task.status`` 的后台任务管道；优先级为
    ``source == "memory"`` > 匹配 ``preferred_pipeline_id`` > 先序行。
    ``require_thread_id=True`` 时仅匹配具备真实非空 ``thread_id`` 的行。
    """
    if not isinstance(rows, list):
        return None
    best_rank: tuple[int, int, int] | None = None
    best_route: tuple[str, str] | None = None
    for idx, row in enumerate(rows):
        if not is_main_pipeline_row(row):
            continue
        pid = str(row.get("pipeline_id") or "")
        tid = str(row.get("thread_id") or "")
        if require_thread_id:
            if not tid:
                continue
        elif not pid:
            continue
        is_mem = 0 if str(row.get("source") or "") == "memory" else 1
        matches_pref = 0 if (preferred_pipeline_id and pid == preferred_pipeline_id) else 1
        rank = (is_mem, matches_pref, idx)
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_route = (tid, pid)
    return best_route
