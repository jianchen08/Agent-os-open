# @feature: FP-0.2.五 审批闭环 | @vision: V2 全能闭环 | @ci: plugins-coverage
# @ac: AC-14 审批操作面选项与默认输入
"""审批操作面的自由输入（FP-APV AC-14）。

「输入」是前端为每条待决票据追加的默认选项；提交走既有自由文本应答
（answered + feedback，无 selected_option）。本文件钉死后端语义：

- 非阻塞票：ticket status=replied（不是 approved/cancelled），决定消息以
  「已回复」开头并携带回复原文（feedback 或 answers）；
- 权限放行判定不认自由输入（阻塞票的拒绝裁决由 approval 侧承接，见
  plugins/shared/approval/test_free_reply.py）。

测试直接驱动 HumanInteractionService（外部依赖 state-writer / deliverer 用
fake 桩），不断言内部实现。
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
_TOOLS_DIR = _PLUGIN_DIR.parent


def _load_service() -> Any:
    if str(_TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(_TOOLS_DIR))
    sys.modules.pop("human", None)
    name = "human_service_input_reply"
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, _PLUGIN_DIR / "service.py")
    assert spec is not None
    assert spec.loader is not None, "cannot load human/service.py"
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


async def _drain_delivery(svc: Any) -> None:
    """排空 fire-and-forget 决定回传任务（测试收口）。"""
    for _ in range(50):
        tasks = list(svc._delivery_tasks)
        if not tasks:
            return
        await asyncio.gather(*tasks, return_exceptions=True)


async def _cancel_timeouts(svc: Any) -> None:
    for task in list(svc._timeout_tasks.values()):
        task.cancel()
    await asyncio.sleep(0)


def _ticket_written(writes: list[tuple[str, dict[str, Any]]], request_id: str) -> dict[str, Any]:
    for _pipeline_id, fields in reversed(writes):
        ticket = fields.get(f"approval.tickets.{request_id}")
        if ticket:
            return ticket
    raise AssertionError("ticket 未写入 state")


@pytest.mark.asyncio
async def test_free_reply_ticket_status_and_message() -> None:
    """feedback 自由回复：ticket=replied，决定消息「已回复」+「用户回复」原文。"""
    mod = _load_service()
    svc = mod.HumanInteractionService()
    writes: list[tuple[str, dict[str, Any]]] = []
    delivered: list[tuple[str, str]] = []

    async def writer(pipeline_id: str, fields: dict[str, Any]) -> None:
        writes.append((pipeline_id, fields))

    async def deliver(pipeline_id: str, message: str) -> None:
        delivered.append((pipeline_id, message))

    svc.set_state_writer(writer)
    svc.set_decision_deliverer(deliver)
    try:
        rid = await svc.create_interaction_request(
            session_id="s1",
            thread_id="t1",
            tab_id="tab1",
            title="部署确认",
            options=[{"id": "ok", "label": "批准", "semantics": "approve_once"}],
            pipeline_id="p1",
            category="decision",
        )
        assert await svc.submit_response(
            rid, response_type="answered", feedback="先不要部署，等回归结果"
        ) is True
        await _drain_delivery(svc)

        ticket = _ticket_written(writes, rid)
        assert ticket["status"] == "replied"
        assert ticket["decision"]["selected_option"] is None
        assert ticket["decision"]["feedback"] == "先不要部署，等回归结果"
        assert delivered == [
            ("p1", "【审批决定】部署确认：已回复\n用户回复：先不要部署，等回归结果")
        ]
    finally:
        await _cancel_timeouts(svc)


@pytest.mark.asyncio
async def test_answers_reply_marks_replied_and_carries_text() -> None:
    """answers 型自由回复同样落 replied（既有文本答复路径不回归）。"""
    mod = _load_service()
    svc = mod.HumanInteractionService()
    writes: list[tuple[str, dict[str, Any]]] = []
    delivered: list[tuple[str, str]] = []

    async def writer(pipeline_id: str, fields: dict[str, Any]) -> None:
        writes.append((pipeline_id, fields))

    async def deliver(pipeline_id: str, message: str) -> None:
        delivered.append((pipeline_id, message))

    svc.set_state_writer(writer)
    svc.set_decision_deliverer(deliver)
    try:
        rid = await svc.create_interaction_request(
            session_id="s1",
            thread_id="t1",
            tab_id="tab1",
            title="方案确认",
            options=[{"id": "a", "label": "方案A"}],
            pipeline_id="p1",
            category="decision",
        )
        assert await svc.submit_response(
            rid, response_type="answered", answers=["用方案B，补充压测数据"]
        ) is True
        await _drain_delivery(svc)

        ticket = _ticket_written(writes, rid)
        assert ticket["status"] == "replied"
        assert delivered == [
            ("p1", "【审批决定】方案确认：已回复\n用户回复：用方案B，补充压测数据")
        ]
    finally:
        await _cancel_timeouts(svc)
