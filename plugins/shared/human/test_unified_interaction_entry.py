# @feature: FP-0.2.五 审批闭环 | @vision: V2 全能闭环 | @ci: python-coverage
"""统一交互入口守卫（2026-12-01 用户裁定）：两模式合一 + blocking 派生收归单点。

钉死五条契约（防同构复发——M1 事故根因是同一判据落在两个站点）：
1. 服务签名无 blocking 参数、旧双方法不存在——调用方无从自行判阻塞
   （类型面排除漂移站点）；
2. record/ticket 的 blocking 恒等 SDK derive_blocking(category)（单点结论，
   四形态参数化：permission/decision/generic/缺省）；
3. 答案形态不影响阻塞语义（同 category 下有/无 options 判定完全一致）；
4. 自由文本（无 options）与选项（有 options）两条作答路径端到端可用；
5. 前端数据面不破坏：interaction_mode 照旧落记录与事件 payload（呈现层消费），
   capability 方法面 create_choice → create 同步 manifest。
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from agentos_plugin_sdk.approval_contract import derive_blocking

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
_TOOLS_DIR = _PLUGIN_DIR.parent


def _load_service() -> Any:
    """importlib 显式路径 + 唯一模块名加载 service.py（簇 J 范式）。"""
    if str(_TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(_TOOLS_DIR))
    sys.modules.pop("human", None)
    name = "human_service_unified_entry"
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, _PLUGIN_DIR / "service.py")
    assert spec is not None and spec.loader is not None, "cannot load human/service.py"
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def svc_mod() -> Any:
    return _load_service()


@pytest.fixture
async def make_svc(svc_mod: Any) -> Any:
    """构造服务实例，测试结束时取消残留的后台超时任务（防 loop 关闭噪音）。"""
    services: list[Any] = []

    def _make(**kwargs: Any) -> Any:
        svc = svc_mod.HumanInteractionService(**kwargs)
        services.append(svc)
        return svc

    yield _make

    for svc in services:
        for task in list(svc._timeout_tasks.values()):
            task.cancel()
    await asyncio.sleep(0)


class TestSignatureGuard:
    """统一入口签名守卫：调用方无法注入自判的 blocking 结论。"""

    def test_unified_signature_has_no_blocking_param(self, svc_mod: Any) -> None:
        """签名无 blocking 参数——类型面排除「调用方自行判阻塞」的漂移站点。"""
        sig = inspect.signature(svc_mod.HumanInteractionService.create_interaction_request)
        assert "blocking" not in sig.parameters
        # 统一入口 = 一个方法；旧双方法必须不存在（兼容性一刀切，不留薄封装）
        cls = svc_mod.HumanInteractionService
        assert not hasattr(cls, "create_choice_request"), "旧 choice 方法必须删除"
        assert not hasattr(cls, "create_conversation_request"), "旧 conversation 方法必须删除"

    def test_capability_method_surface_renamed(self) -> None:
        """capability 方法面：create_choice → create（manifest provides.methods 同步）。"""
        manifest = json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        methods = manifest["provides"]["capabilities"][0]["methods"]
        assert "create" in methods
        assert "create_choice" not in methods


class TestBlockingSinglePoint:
    """blocking 派生单点：record 与 ticket 恒等 SDK derive_blocking 结论。"""

    @pytest.mark.parametrize(
        ("category", "expected"),
        [
            pytest.param(None, False, id="default-generic"),
            pytest.param("generic", False, id="explicit-generic"),
            pytest.param("decision", False, id="decision"),
            pytest.param("permission", True, id="permission"),
        ],
    )
    async def test_record_and_ticket_match_single_point(
        self, make_svc: Any, svc_mod: Any, category: str | None, expected: bool
    ) -> None:
        svc = make_svc()
        written: dict[str, Any] = {}

        async def _writer(pipeline_id: str, fields: dict[str, Any]) -> None:
            written.update(fields)

        svc.set_state_writer(_writer)
        kwargs: dict[str, Any] = dict(
            session_id="s1", thread_id="t1", tab_id="tab1", title="审批", pipeline_id="p1"
        )
        if category is not None:
            kwargs["category"] = category
        rid = await svc.create_interaction_request(**kwargs)

        # 单点函数结论 = 本测试期望（派生规则变化必须显式改 SDK 契约表）
        assert svc_mod.derive_blocking(category) is expected
        record = await svc.get_request(rid)
        assert record is not None
        assert record["message_data"]["blocking"] is expected
        ticket = written[f"approval.tickets.{rid}"]
        assert ticket["blocking"] is expected, "ticket 与 record 必须同源（同一派生结论）"

    @pytest.mark.parametrize("category", [None, "generic", "decision", "permission"])
    async def test_answer_form_does_not_affect_blocking(
        self, make_svc: Any, category: str | None
    ) -> None:
        """答案形态不影响阻塞语义：同 category 下有/无 options 判定完全一致。"""
        svc = make_svc()
        kwargs: dict[str, Any] = dict(session_id="s", thread_id="t", tab_id="tab", title="问")
        if category is not None:
            kwargs["category"] = category
        rid_opts = await svc.create_interaction_request(
            **kwargs, options=[{"id": "a", "label": "A"}]
        )
        rid_free = await svc.create_interaction_request(**kwargs, presentation="conversation")
        b_opts = (await svc.get_request(rid_opts))["message_data"]["blocking"]
        b_free = (await svc.get_request(rid_free))["message_data"]["blocking"]
        assert b_opts == b_free


class TestAnswerPaths:
    """两种答案形态端到端可用（permission 阻塞语义下走完整等待-作答环）。"""

    async def test_free_text_path_completes_with_answers(self, make_svc: Any) -> None:
        """自由文本路径：无 options 建卡 → 用户文本回复 → wait 收敛 answers。"""
        svc = make_svc()
        rid = await svc.create_interaction_request(
            session_id="s1", thread_id="t1", tab_id="tab1", title="补充说明？",
            description="请直接回复",
            pipeline_id="p1",
            presentation="conversation",
            category="permission",
        )
        task = asyncio.ensure_future(svc.wait_for_choice(rid, timeout=5))
        await asyncio.sleep(0.05)
        assert await svc.submit_response(rid, response_type="answered", answers=["用方案B"]) is True
        result = await asyncio.wait_for(task, timeout=5)
        assert result["response_type"] == "answered"
        assert result["answers"] == ["用方案B"]

    async def test_options_path_completes_with_selection(self, make_svc: Any) -> None:
        """选项路径：有 options 建卡 → 用户点选 → wait 收敛 selected_option。"""
        svc = make_svc()
        rid = await svc.create_interaction_request(
            session_id="s1", thread_id="t1", tab_id="tab1", title="批准？",
            options=[{"id": "ok", "label": "批准"}],
            pipeline_id="p1",
            category="permission",
        )
        task = asyncio.ensure_future(svc.wait_for_choice(rid, timeout=5))
        await asyncio.sleep(0.05)
        assert await svc.submit_response(rid, response_type="answered", selected_option="ok") is True
        result = await asyncio.wait_for(task, timeout=5)
        assert result["selected_option"] == "ok"


class _RecordingNotifier:
    """记录调用的假通知器（断 payload 数据面，不依赖前端通道）。"""

    def __init__(self) -> None:
        self.request_calls: list[Any] = []
        self.conversation_calls: list[dict[str, Any]] = []

    async def notify_request(self, request: Any) -> bool:
        self.request_calls.append(request)
        return True

    async def notify_conversation_start(
        self, thread_id: str, tab_id: str, title: str, request_id: str = "",
        initial_message: str | None = None, suggestions: list[str] | None = None,
    ) -> bool:
        self.conversation_calls.append(dict(
            thread_id=thread_id, tab_id=tab_id, title=title, request_id=request_id,
            initial_message=initial_message, suggestions=suggestions,
        ))
        return True


class TestFrontendDataFace:
    """前端无破坏（呈现层消费面不变）：记录与事件的 interaction_mode 契约保持。"""

    @pytest.mark.parametrize(
        ("presentation", "mode_value"),
        [("choice", "choice"), ("conversation", "conversation")],
    )
    async def test_interaction_mode_preserved_in_record_and_event(
        self, make_svc: Any, presentation: str, mode_value: str
    ) -> None:
        """interaction_mode 照旧落记录与通知 payload（前端卡片 features 数据源）。"""
        notifier = _RecordingNotifier()
        svc = make_svc(notifier=notifier)
        rid = await svc.create_interaction_request(
            session_id="s1", thread_id="t1", tab_id="tab1", title="问",
            options=[{"id": "a", "label": "A"}],
            presentation=presentation,
            initial_message="hello" if presentation == "conversation" else None,
        )
        record = await svc.get_request(rid)
        assert record is not None
        assert record["message_data"]["interaction_mode"] == mode_value
        # 事件 payload 同面：notify_request 收到的记录即前端 interaction_request
        # 事件的数据源（interaction_mode 驱动卡片 features：navigate 等）
        assert len(notifier.request_calls) == 1
        assert notifier.request_calls[0]["message_data"]["interaction_mode"] == mode_value
        if presentation == "conversation":
            assert notifier.conversation_calls, "conversation 呈现面发 conversation_start"
        else:
            assert not notifier.conversation_calls, "choice 呈现面不发 conversation_start"
