# @feature: FP-INTERACT 交互能力 | @vision: V2 全能闭环 | @ci: python-coverage
"""判断卡载荷契约测试（FP-INTERACT E1 · P3 界面层）。

判断页三区（需求描述 / 判定条件 / 产物）的数据面契约：判定条件与产物经
interaction 创建链透传——service 记录落位 + notify_request payload 透传 +
两条创建路径（服务工具 interaction.create / LLM 工具 human_interaction）
同一数据面。

- 需求描述原文复用既有 description 字段（判断页第一区，不另造双字段）；
- judgment_criteria = 判定条件原文（判断页第二区，可选 markdown 字符串）；
- artifacts = 结构化产物项列表（kind/label/target，跑不起来的写 reason——
  AC-7 呈现降级链「跑不起来时写明原因」的判断依据）；
- 缺省键整体省略，不落空值污染（同来源四元组契约，见
  test_interaction_origin_payload.py）。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from test_human_payload_common import (  # noqa: E402 —— pytest prepend 同目录可达
    _FakeBus,
    _FakePlugin,
    _last_request_payload,
    _run,
    load_server,
)

pytestmark = pytest.mark.unit

_JUDGMENT_MOD_NAME = "human_judgment_payload_under_test"


@pytest.fixture
def seeded(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, _FakeBus]:
    """环境收敛（choice 等待上限 0.2s 防阻塞）+ 真实 service + 假 bus。"""
    monkeypatch.setenv("HUMAN_INTERACTION_CHOICE_MAX_WAIT_SECONDS", "0.2")
    mod = load_server(_JUDGMENT_MOD_NAME)
    bus = _FakeBus()
    _run(mod._on_load({}))
    assert mod._service is not None
    mod._service.set_notifier(mod._EventBusNotifier(_FakePlugin({"event-bus": bus})))
    return mod, bus


# 带区分度的两组产物形状：文件/链接（可直点型）与截图（降级型带 reason）
ARTIFACTS_DIRECT: list[dict[str, Any]] = [
    {"kind": "file", "label": "设计文档", "target": "docs/req/judgment.md"},
    {"kind": "link", "label": "本地预览", "target": "http://localhost:6390"},
]
ARTIFACTS_DEGRADED: list[dict[str, Any]] = [
    {
        "kind": "screenshot",
        "label": "运行截图",
        "target": "shots/app.png",
        "reason": "构建失败，运行实例无法启动",
    },
]


def test_judgment_fields_relay_through_service(seeded: tuple[Any, _FakeBus]) -> None:
    """service 建卡带判定条件与产物：记录 message_data 落位 + payload 透传。"""
    mod, bus = seeded
    svc = mod._service

    async def _create_and_settle() -> str:
        # 建卡与 0.2s 超时计时器收敛同循环（同 test_interaction_origin_payload 约定），
        # 环关闭前让 _setup_timeout 的 handler 走完，不留悬置协程
        rid = await svc.create_interaction_request(
            session_id="sess-j1", thread_id="sess-j1", tab_id="pipe-j",
            title="验收判断: 判断卡界面层",
            description="判断页须含需求描述原文，不可折叠",
            options=[{"id": "pass", "label": "通过"}, {"id": "fail", "label": "不通过"}],
            artifacts=ARTIFACTS_DIRECT,
            judgment_criteria="AC-2 判断页三区齐备",
            presentation="conversation",
        )
        await asyncio.sleep(0.25)
        return rid

    rid = _run(_create_and_settle())

    record = _run(svc.get_request(rid))
    assert record is not None
    msg = record["message_data"]
    assert msg["artifacts"] == ARTIFACTS_DIRECT
    assert msg["judgment_criteria"] == "AC-2 判断页三区齐备"

    payload = _last_request_payload(bus)
    assert payload["artifacts"] == ARTIFACTS_DIRECT
    assert payload["judgment_criteria"] == "AC-2 判断页三区齐备"


def test_judgment_fields_absent_by_default(seeded: tuple[Any, _FakeBus]) -> None:
    """缺省（未传判定条件/产物）：键整体省略，不落空值污染。"""
    mod, bus = seeded
    svc = mod._service

    async def _create_and_settle() -> str:
        rid = await svc.create_interaction_request(
            session_id="sess-j2", thread_id="sess-j2", tab_id="pipe-j2",
            title="普通交互卡（无判断材料）",
            options=[{"id": "ok", "label": "确认"}],
            presentation="conversation",
        )
        await asyncio.sleep(0.25)
        return rid

    rid = _run(_create_and_settle())

    record = _run(svc.get_request(rid))
    msg = record["message_data"]
    assert "artifacts" not in msg
    assert "judgment_criteria" not in msg

    payload = _last_request_payload(bus)
    assert "artifacts" not in payload
    assert "judgment_criteria" not in payload


def test_interaction_create_tool_relays_judgment_fields(
    seeded: tuple[Any, _FakeBus],
) -> None:
    """服务工具通道（interaction.create）：判定条件与产物透传到 payload。"""
    mod, bus = seeded

    async def _create_and_settle() -> str:
        rid = (await mod.interaction_create(
            session_id="sess-j3", thread_id="sess-j3", tab_id="t3", title="服务通道判断卡",
            options=[{"id": "a", "label": "批准"}],
            artifacts=ARTIFACTS_DEGRADED,
            judgment_criteria="AC-7 跑不起来须写明原因",
            category="decision",
        ))["request_id"]
        await asyncio.sleep(0.25)
        return rid

    rid = _run(_create_and_settle())
    assert rid

    payload = _last_request_payload(bus)
    assert payload["artifacts"] == ARTIFACTS_DEGRADED
    assert payload["artifacts"][0]["reason"] == "构建失败，运行实例无法启动"
    assert payload["judgment_criteria"] == "AC-7 跑不起来须写明原因"


def test_llm_tool_relays_judgment_fields(seeded: tuple[Any, _FakeBus]) -> None:
    """LLM 工具通道（human_interaction）：判定条件与产物透传；decision 类非阻塞
    立即返回 submitted（AC-1 非阻塞形态不因新增载荷键改变）。"""
    mod, bus = seeded

    async def _call() -> dict[str, Any]:
        result = await mod.human_interaction(
            title="小说第二章是否达标",
            description="需求描述原文：章节须衔接第一章伏笔",
            options=["达标", "不达标"],
            artifacts=ARTIFACTS_DIRECT,
            judgment_criteria="情节衔接完整且无时间线断裂",
            session_id="sess-j4", pipeline_id="pipe-j4",
            category="decision",
        )
        # 非阻塞提交后仍挂 0.2s 超时计时器：同循环收敛其 handler，
        # 不留悬置协程（同本文件其余用例约定）
        await asyncio.sleep(0.25)
        return result

    result = _run(_call())
    # decision 类非阻塞：立即 submitted（AC-1 非阻塞形态回归保护）
    assert result["status"] == "submitted"

    payload = _last_request_payload(bus)
    assert payload["artifacts"] == ARTIFACTS_DIRECT
    assert payload["judgment_criteria"] == "情节衔接完整且无时间线断裂"
    assert payload["description"] == "需求描述原文：章节须衔接第一章伏笔"
