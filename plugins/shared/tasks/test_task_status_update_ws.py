# @feature: FP-0.2.〇 管道引擎与插件执行模型 | @ci: python-coverage
"""task_status_update 中间态 WS 推送腿契约（现象 A：任务状态更新不及时）。

根因：TaskService._emit_state_change 的回调链零注册者——前端
useRealtimeEvents 的 task_status_update 订阅与消费逻辑完整在位，但后端
从未接通推送腿（ws_events.yaml 注释「待 SDK frontend.emit 落地恢复」——
frontend.emit 已随 P-19/U-1 终态腿落地，中间态腿未接），中间态变更
（pending→running 等）只能等 5s/30s 轮询兜底 → 界面滞后。

契约（行为断言：状态转换 → WS 帧副作用，不钉内部实现）：
- 帧构造纯函数：携带 task_id/old_status/new_status + 路由键
  thread_id/pipeline_id（任务管道出生协议 task.id=pipeline_id，
  task_terminal_ws_frame 同款）；空 task_id 不出帧
- 接线行为：真实 TaskService 注册推送腿后，start_task 触发 emitter.emit
  收到 task_status_update 帧（emitter duck-typed 替身 = 外部依赖边界桩）
- 降级：emitter 缺席（旧内核）→ 转换成功、零推送、不抛
- 隔离：回调异常不阻断状态转换主流程（_emit_state_change 既有契约）
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
_REPO_SHARED_ROOT = _PLUGIN_DIR.parent
_SDK_SRC = _REPO_SHARED_ROOT.parent / "sdk" / "src"

_EVICT_NAMES = (
    "task_types",
    "state_machine",
    "storage",
    "service",
    "timer_manager",
    "agents_types",
    "enum_utils",
    "workspace",
    "service_access",
    "_task_cleanup",
    "_task_crud",
    "_task_state",
    "events",
    "tasks",
    "tasks.service",
)


@pytest.fixture(autouse=True)
def _isolate_tasks_plugin_modules():
    """裸名逐出 + 代际还原（同 test_server_gaps_tasks.py，串扰防线）；
    并补齐插件目录 / plugins/shared 根 / SDK src 三条解析路径，退出时还原。"""
    added_paths: list[str] = []
    for p in (str(_REPO_SHARED_ROOT), str(_SDK_SRC)):
        if p not in sys.path:
            sys.path.insert(0, p)
            added_paths.append(p)
    d = str(_PLUGIN_DIR)
    was_present = d in sys.path
    if was_present:
        sys.path.remove(d)
    sys.path.insert(0, d)
    evicted: dict[str, ModuleType] = {}
    for m in _EVICT_NAMES:
        if m in sys.modules:
            evicted[m] = sys.modules.pop(m)
    yield
    if d in sys.path:
        sys.path.remove(d)
    if was_present:
        sys.path.insert(0, d)
    for p in added_paths:
        if p in sys.path:
            sys.path.remove(p)
    for m in _EVICT_NAMES:
        if m in evicted:
            sys.modules[m] = evicted[m]
        else:
            sys.modules.pop(m, None)


def _load_events() -> Any:
    """按显式路径加载 events 模块（唯一模块名隔离）。"""
    mod_name = "tasks_status_ws_events_test"
    if mod_name in sys.modules:
        del sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, str(_PLUGIN_DIR / "events.py"))
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


class _FakeEmitter:
    """duck-typed frontend.emit 发射器替身（外部依赖边界桩）。

    与 SDK FrontendEmitter 的消费面同构：available 属性 + async emit(event,
    payload)。生产接线 = server.py on_load 注入 FrontendEmitter.from_plugin。
    """

    def __init__(self, *, available: bool = True, fail_with: Exception | None = None) -> None:
        self.emits: list[tuple[str, dict[str, Any]]] = []
        self.available = available
        self._fail_with = fail_with

    async def emit(self, event: str, payload: dict[str, Any]) -> None:
        if self._fail_with is not None:
            raise self._fail_with
        self.emits.append((event, payload))


def _make_service(tmp_path: Path) -> Any:
    """构造走真实 TaskStorage 的 TaskService（tmp data_dir 真依赖）。"""
    from tasks.service import TaskService

    return TaskService(data_dir=str(tmp_path))


# ════════════════════════════════════════════════════════════
# 帧构造纯函数契约
# ════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    ("task_id", "old_status", "new_status"),
    [
        ("pipe_t1", "pending", "running"),
        ("pipe_t2", "running", "stopped"),
        ("pipe_t3", "running", "evaluating"),
    ],
)
def test_frame_carries_status_and_route_keys(
    task_id: str, old_status: str, new_status: str
):
    """非终态转换帧携带 task_id/old_status/new_status 与路由键（thread_id=pipeline_id=task_id）。"""
    events = _load_events()
    frame = events.task_status_update_frame(task_id, old_status, new_status)
    assert frame is not None
    (event, payload) = frame
    assert event == "task_status_update"
    assert payload["task_id"] == task_id
    assert payload["old_status"] == old_status
    assert payload["new_status"] == new_status
    # 路由键：frontend.emit 内核侧 thread_id 空即丢帧（capability_router）
    assert payload["thread_id"] == task_id
    assert payload["pipeline_id"] == task_id


@pytest.mark.parametrize(
    ("task_id", "old_status", "new_status"),
    [
        ("", "pending", "running"),
        ("pipe_empty_status", "pending", ""),
    ],
)
def test_frame_requires_task_id_and_new_status(
    task_id: str, old_status: str, new_status: str
):
    """空 task_id 或空 new_status 均不出帧。"""
    events = _load_events()
    assert events.task_status_update_frame(task_id, old_status, new_status) is None


@pytest.mark.parametrize(
    "terminal_status",
    ["completed", "failed", "deleted", "cancelled"],
)
def test_terminal_statuses_return_none_and_do_not_emit(terminal_status: str):
    """终态（completed/failed/deleted/cancelled）由专用终态帧负责，不经本信道重复推送。"""
    events = _load_events()
    assert events.task_status_update_frame("pipe_term", "running", terminal_status) is None

    emitter = _FakeEmitter()
    pusher = events.make_task_status_pusher(emitter)
    asyncio.run(pusher("pipe_term", "running", terminal_status))
    assert emitter.emits == []


# ════════════════════════════════════════════════════════════
# 接线行为：状态转换 → WS 帧副作用
# ════════════════════════════════════════════════════════════


def test_start_task_pushes_status_frame(tmp_path):
    """pending→running 转换 → 注册的推送腿经 emitter.emit 发出 task_status_update 帧。"""
    events = _load_events()
    emitter = _FakeEmitter()
    svc = _make_service(tmp_path)
    svc.register_state_callback(events.make_task_status_pusher(emitter))

    task = asyncio.run(svc.create_task(title="状态推送"))
    asyncio.run(svc.start_task(task.id))

    status_frames = [payload for (event, payload) in emitter.emits if event == "task_status_update"]
    assert len(status_frames) >= 1, "start_task 应触发 task_status_update 帧"
    last = status_frames[-1]
    assert last["task_id"] == task.id
    assert last["new_status"] == "running"
    assert last["thread_id"] == task.id


def test_missing_emitter_conversion_still_succeeds(tmp_path):
    """emitter 缺席（旧内核）：零推送、转换成功、不抛（静默降级）。"""
    events = _load_events()
    svc = _make_service(tmp_path)
    svc.register_state_callback(events.make_task_status_pusher(None))

    task = asyncio.run(svc.create_task(title="降级路径"))
    asyncio.run(svc.start_task(task.id))  # 不抛即通过

    stored = svc.get_task(task.id)  # get_task 同步（_task_crud 契约）
    assert stored is not None
    assert stored.status.value == "running"


def test_unavailable_emitter_no_push(tmp_path):
    """emitter available=False（frontend 能力缺席形态）：零推送、不抛。"""
    events = _load_events()
    emitter = _FakeEmitter(available=False)
    svc = _make_service(tmp_path)
    svc.register_state_callback(events.make_task_status_pusher(emitter))

    task = asyncio.run(svc.create_task(title="不可用通道"))
    asyncio.run(svc.start_task(task.id))

    assert emitter.emits == []


def test_callback_exception_does_not_block_transition(tmp_path):
    """回调异常不阻断状态转换主流程（_emit_state_change 既有契约不劣化）。"""

    async def _broken(task_id: str, old: str, new: str) -> None:
        raise RuntimeError("push channel down")

    svc = _make_service(tmp_path)
    svc.register_state_callback(_broken)

    task = asyncio.run(svc.create_task(title="异常隔离"))
    asyncio.run(svc.start_task(task.id))

    stored = svc.get_task(task.id)
    assert stored is not None
    assert stored.status.value == "running"


def test_pusher_emit_exception_does_not_block_transition(tmp_path):
    """make_task_status_pusher 内部 emitter.emit 抛错时，状态转换仍正常完成不外抛。"""
    events = _load_events()
    emitter = _FakeEmitter(fail_with=RuntimeError("ws emit failed"))
    svc = _make_service(tmp_path)
    svc.register_state_callback(events.make_task_status_pusher(emitter))

    task = asyncio.run(svc.create_task(title="推送异常隔离"))
    asyncio.run(svc.start_task(task.id))

    stored = svc.get_task(task.id)
    assert stored is not None
    assert stored.status.value == "running"
