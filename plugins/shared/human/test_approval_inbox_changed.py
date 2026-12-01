# @feature: FP-0.2.五 | @ci: plugins-coverage
"""approval_inbox_changed 事件链测试（审查 MF-3：ticket 写面变更广播）。

设计真值：docs/working/3a9cc256c6d7_审批非阻塞方案设计.md §5.8.4——
ticket 写面（创建 / 决策回写 / 超时）变更后插件经 event-bus emit
``approval_inbox_changed``（携带 ticket_id + 新状态 + inbox_rev），前端订阅后
重拉对账；审批面板挂载后新建的审批（含权限类 blocking 卡）不再只能靠一次性
inbox 拉取（MF-3：此前全仓无 emit 无订阅，挂载后新建的审批永不进列表）。

装配层语义（human/server.py _on_load 包裹 state-writer）：state 写面成功后
广播，fire-and-forget——通知失败不影响 state 持久化主链；event-bus 能力缺席
时持久化照常、仅停通知。

覆盖：
1. on_load 装配 → create_interaction_request 落 ticket → emit（payload 含
   ticket_id / status / inbox_rev / pipeline_id）
2. submit_response 决策回写 → 再次 emit（status 翻转为 approved）
3. event-bus 缺席 → 持久化照常、不 emit、不抛
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
_TOOLS_DIR = _PLUGIN_DIR.parent
# SDK 显式路径（human/server.py 依赖 agentos_plugin_sdk；同 test_approval_m1 范式）
_REPO_ROOT = _PLUGIN_DIR.parents[2]
_SDK_DIR = _REPO_ROOT / "plugins" / "sdk" / "src"
for _p in (_TOOLS_DIR, _SDK_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _load_server() -> Any:
    """importlib 显式路径 + 唯一模块名加载 server.py（_service 全局互不污染）。"""
    if str(_TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(_TOOLS_DIR))
    sys.modules.pop("human", None)
    name = "human_server_inbox_changed_test"
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, _PLUGIN_DIR / "server.py")
    assert spec is not None, "cannot load human/server.py"
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class FakePlugin:
    """get_capability 按注入表返回，缺失抛 KeyError（同 SDK 语义）。"""

    def __init__(self, caps: dict[str, Any]) -> None:
        self._caps = caps

    def get_capability(self, name: str) -> Any:
        cap = self._caps.get(name)
        if cap is None:
            raise KeyError(name)
        return cap


class FakeStateCap:
    """假 pipeline-state capability：update 成功返回（不落真库）。"""

    async def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}


class FakeBus:
    """记录 emit 调用的伪 event-bus capability handle。"""

    def __init__(self) -> None:
        self.emits: list[tuple[str, dict[str, Any]]] = []

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        self.emits.append((method, params))


def _inbox_changed_payloads(bus: FakeBus) -> list[dict[str, Any]]:
    return [
        params.get("payload") or {}
        for method, params in bus.emits
        if method == "emit" and (params.get("event")) == "approval_inbox_changed"
    ]


def _cleanup_pending_tasks(server: Any) -> None:
    """取消 service 持有的后台超时任务（防 Task destroyed 噪音，同既有范式）。"""
    svc = server._service
    if svc is None:
        return
    for task in list(svc._timeout_tasks.values()):
        task.cancel()


async def test_ticket_create_emits_inbox_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """创建 ticket 落盘 → emit approval_inbox_changed（MF-3：挂载后新建可见）。"""
    server = _load_server()
    bus = FakeBus()
    monkeypatch.setattr(
        server, "plugin",
        FakePlugin({"pipeline-state": FakeStateCap(), "event-bus": bus}),
    )
    await server._on_load({})
    try:
        rid = await server._service.create_interaction_request(
            session_id="s-1",
            thread_id="th-1",
            tab_id="t-1",
            title="安全审批: bash",
            options=[{"id": "once", "label": "仅本次"}],
            pipeline_id="pipe-x",
            category="permission",
        )
        emits = _inbox_changed_payloads(bus)
        assert len(emits) == 1, f"expect 1 inbox_changed emit, got {len(emits)}"
        payload = emits[0]
        assert payload["ticket_id"] == rid
        assert payload["status"] == "pending"
        assert payload["pipeline_id"] == "pipe-x"
        assert payload["inbox_rev"] >= 1
        # M2a审查回归 MF-1：内核透传腿（forward_unmatched_event）只从 payload
        # 读路由坐标——payload 缺 thread_id 时事件被判「无路由坐标」整条丢弃，
        # 前端定点移除/重拉对账永不触发（params 顶层的 thread_id 进不了 payload）
        assert payload["thread_id"] == "th-1"
    finally:
        _cleanup_pending_tasks(server)
        await server._on_unload({})


async def test_decide_emits_inbox_changed_with_new_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """决策回写 → 再次 emit 且 status 翻转 approved（§5.8.4 两处同源移除）。"""
    server = _load_server()
    bus = FakeBus()
    monkeypatch.setattr(
        server, "plugin",
        FakePlugin({"pipeline-state": FakeStateCap(), "event-bus": bus}),
    )
    await server._on_load({})
    try:
        rid = await server._service.create_interaction_request(
            session_id="s-2",
            thread_id="th-2",
            tab_id="t-2",
            title="决策审批",
            options=[{"id": "a", "label": "批准"}],
            pipeline_id="pipe-y",
            category="decision",
        )
        ok = await server._service.submit_response(rid, "answered", selected_option="a")
        assert ok is True
        emits = _inbox_changed_payloads(bus)
        assert len(emits) == 2, f"expect create+decide two emits, got {len(emits)}"
        assert emits[-1]["ticket_id"] == rid
        assert emits[-1]["status"] == "approved"
    finally:
        _cleanup_pending_tasks(server)
        await server._on_unload({})


async def test_no_event_bus_state_persist_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """event-bus 缺席 → 持久化照常（writer 照装）、不 emit、不抛。"""
    server = _load_server()
    monkeypatch.setattr(server, "plugin", FakePlugin({"pipeline-state": FakeStateCap()}))
    await server._on_load({})
    try:
        rid = await server._service.create_interaction_request(
            session_id="s-3",
            thread_id="th-3",
            tab_id="t-3",
            title="t",
            options=[{"id": "a", "label": "A"}],
            pipeline_id="pipe-z",
        )
        assert rid, "state 持久化链不应因 event-bus 缺席受损"
    finally:
        _cleanup_pending_tasks(server)
        await server._on_unload({})
