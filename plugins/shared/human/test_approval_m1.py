"""审批非阻塞 M1 测试（ticket 写入 / mode=async / 决定回传 / inbox 端点）。

按需求 docs/req/features/RQ-APV-01.md（回传机制 = ADR
docs/decisions/2026-12-08-approval-decision-delivered-as-message.md）：
- ticket 落 pipeline_state（approval.tickets.<id> + approval.inbox_rev），经
  注入的 state-writer 回调走 pipeline-state.update 单一路径（审计铁律）；
- 决定回传：非阻塞票决定落定后以一条消息经 chat.send_message 发给该管道
  agent，送达后 delete_keys 清票；待决项只进审批队列，不进 agent 上下文；
- fold 注入步（approval.fold → prompt.dynamic_vars）退役守卫；
- inbox 端点只返回未决 + 短暂已决窗口（consumed_at 置位后即从输出消失）；
- mode=async 非阻塞：立即返回 submitted，不建等待事件。

测试经 importlib 显式加载模块（簇 J 范式），fake 桩替代外部依赖
（pipeline-state capability / notifier / human-interaction capability），
断言可观察行为（调用参数/返回值/副作用），不断言内部实现细节。
"""

# @feature: FP-0.2.〇 管道引擎 | @vision: V2 全能闭环 | @ci: plugins-coverage
from __future__ import annotations

import asyncio
import importlib.util
import json
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[3]
_HUMAN_DIR = _REPO_ROOT / "plugins" / "shared" / "human"
_APPROVAL_DIR = _REPO_ROOT / "plugins" / "shared" / "approval"
_SECURITY_DIR = _REPO_ROOT / "plugins" / "shared" / "security_check"
_SHARED_ROOT = _REPO_ROOT / "plugins" / "shared"
_SDK_DIR = _REPO_ROOT / "plugins" / "sdk" / "src"

for _p in (_HUMAN_DIR, _APPROVAL_DIR, _SECURITY_DIR, _SHARED_ROOT, _SDK_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _libs.testing.db_read_fake import FakeDbRead  # noqa: E402
from _libs.testing.state_slice import manifest_reads  # noqa: E402


def _load(module_path: Path, name: str) -> Any:
    """按显式路径加载模块（唯一名，模块级状态互不污染）。"""
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, module_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class FakeStateCap:
    """假 pipeline-state capability：list 返回预置行，update 记录调用，get 按 id 点查。

    delete 真删语义模拟：记录 delete_keys 并从预置行中移除对应键
    （内核 handle_pipeline_state_update 的可观察行为镜像）。``list_calls``
    记 list 被问次数——approval.fold 只读引擎投喂的 state，不得问它。
    """

    def __init__(self, rows: list[dict[str, Any]] | None = None, fail_delete: bool = False):
        self.rows = rows or []
        self.updates: list[dict[str, Any]] = []
        self.fail_delete = fail_delete
        self.list_calls = 0
        self.get_calls: list[dict[str, Any]] = []

    async def call(self, method: str, params: dict[str, Any]) -> Any:
        if method == "list":
            self.list_calls += 1
            return self.rows
        if method == "get":
            # 内核 handle_pipeline_state_get 的可观察行为镜像：按 id 出行、行内
            # 只带请求键（缺键不造）+ pipeline_id/source；查无（他租户/不存在）
            # 不出行不报错
            self.get_calls.append(params)
            pid = params.get("pipeline_id", "")
            row = next((r for r in self.rows if r.get("pipeline_id") == pid), None)
            if row is None:
                return []
            picked = {k: row[k] for k in params.get("keys") or [] if k in row}
            return [{**picked, "pipeline_id": pid, "source": row.get("source", "memory")}]
        if method == "update":
            self.updates.append(params)
            pid = params.get("pipeline_id", "")
            fields = params.get("fields") or {}
            delete_keys = params.get("delete_keys") or []
            if self.fail_delete and delete_keys:
                raise RuntimeError("db busy (fake)")
            row = next((r for r in self.rows if r.get("pipeline_id") == pid), None)
            if row is not None:
                for k, v in fields.items():
                    row[k] = v
                for k in delete_keys:
                    row.pop(k, None)
            return {"ok": True, "deleted": delete_keys}
        raise ValueError(f"unexpected method: {method}")

    def written_fields(self) -> list[dict[str, Any]]:
        return [u.get("fields") or {} for u in self.updates]


def _make_ticket_row(
    pipeline_id: str, tickets: dict[str, dict[str, Any]], extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    """构造一管道的票面键扁平行（approval.tickets.<id> → ticket）。

    TestInboxEndpoint 把它落成测试库的 pipeline_state 表行，供收件箱按键前缀查询。
    """
    row: dict[str, Any] = {"pipeline_id": pipeline_id, "thread_id": pipeline_id, "source": "memory"}
    for k, v in tickets.items():
        row[f"approval.tickets.{k}"] = v
    if extra:
        row.update(extra)
    return row


def _pending_ticket(tid: str, title: str = "合并分支", **over: Any) -> dict[str, Any]:
    t: dict[str, Any] = {
        "ticket_id": tid,
        "category": "decision",
        "blocking": False,
        "title": title,
        "status": "pending",
        "pipeline_id": "p1",
        "decision": None,
        "consumed_at": None,
    }
    t.update(over)
    return t


# ══ human service/server：ticket 写入 ════════════════════════════════


class TestTicketWrite:
    """create_interaction_request 写 ticket：键形态/字段/category 三类/blocking。"""

    @pytest.fixture
    def service(self) -> Any:
        mod = _load(_HUMAN_DIR / "service.py", "human_service_m1")
        svc = mod.HumanInteractionService()
        cap = FakeStateCap()
        svc.set_state_writer(lambda: None) if False else None

        async def _writer(pipeline_id: str, fields: dict[str, Any]) -> None:
            await cap.call("update", {"pipeline_id": pipeline_id, "fields": fields})

        svc.set_state_writer(_writer)
        svc._fake_cap = cap
        return svc

    async def test_ticket_written_on_create(self, service: Any) -> None:
        """创建 choice 请求后 ticket 落 state：键 = approval.tickets.<id>，
        同批写 approval.inbox_rev（变更检测版本号）。"""
        rid = await service.create_interaction_request(
            session_id="s1", thread_id="s1", tab_id="p1", title="批准合并",
            options=[{"id": "approve", "label": "批准"}],
            pipeline_id="p1", agent_name="L1 编排",
        )
        fields_list = service._fake_cap.written_fields()
        assert fields_list, "state_writer 未被调用"
        ticket = fields_list[0][f"approval.tickets.{rid}"]
        assert ticket["ticket_id"] == rid
        assert ticket["title"] == "批准合并"
        assert ticket["status"] == "pending"
        assert ticket["options"] == [{"id": "approve", "label": "批准"}]
        assert ticket["pipeline_id"] == "p1"
        assert "approval.inbox_rev" in fields_list[0]

    @pytest.mark.parametrize("category", ["decision", "permission"])
    async def test_category_explicit_pass_through(self, service: Any, category: str) -> None:
        """发起方显式传 category（decision/permission）→ ticket 如实携带，
        不由后端按标题猜测（设计 §5.8.2）。"""
        rid = await service.create_interaction_request(
            session_id="s1", thread_id="s1", tab_id="p1", title="t",
            options=[{"id": "a", "label": "A"}], pipeline_id="p1", category=category,
        )
        ticket = service._fake_cap.written_fields()[0][f"approval.tickets.{rid}"]
        assert ticket["category"] == category

    async def test_category_default_generic(self, service: Any) -> None:
        """未传 category 缺省 generic（其余交互）。"""
        rid = await service.create_interaction_request(
            session_id="s1", thread_id="s1", tab_id="p1", title="t",
            options=[{"id": "a", "label": "A"}], pipeline_id="p1",
        )
        ticket = service._fake_cap.written_fields()[0][f"approval.tickets.{rid}"]
        assert ticket["category"] == "generic"

    @pytest.mark.parametrize(
        ("category", "expected_blocking"),
        [("decision", False), ("permission", True), (None, False)],
    )
    async def test_blocking_derived_from_category(
        self, service: Any, category: str | None, expected_blocking: bool
    ) -> None:
        """blocking 按 category 派生（M2a 修复轮用户裁定）：决策=非阻塞队列
        （False）、权限=须当场处理（True）、缺省 generic=False——「须当场处理」
        只在权限审批行出现。旧实现（硬编码 True）下 decision/generic 两组必红。"""
        kwargs: dict[str, Any] = {}
        if category is not None:
            kwargs["category"] = category
        rid = await service.create_interaction_request(
            session_id="s1", thread_id="s1", tab_id="p1", title="t",
            options=[{"id": "a", "label": "A"}], pipeline_id="p1", **kwargs,
        )
        ticket = service._fake_cap.written_fields()[0][f"approval.tickets.{rid}"]
        assert ticket["blocking"] is expected_blocking

    async def test_state_writer_failure_does_not_block_create(self, service: Any) -> None:
        """state 写失败（DB 忙等）不阻断审批主链（非核心 best-effort：
        日志带上下文，request_id 照常返回）。"""

        async def _boom(pipeline_id: str, fields: dict[str, Any]) -> None:
            raise RuntimeError("db busy")

        service.set_state_writer(_boom)
        rid = await service.create_interaction_request(
            session_id="s1", thread_id="s1", tab_id="p1", title="t",
            options=[{"id": "a", "label": "A"}], pipeline_id="p1",
        )
        assert rid, "主链仍返回 request_id"

    async def test_no_ticket_without_pipeline_id(self, service: Any) -> None:
        """无 pipeline_id（无归属管道）不写 ticket——无落点，主链不受影响。"""
        rid = await service.create_interaction_request(
            session_id="s1", thread_id="s1", tab_id="", title="t",
            options=[{"id": "a", "label": "A"}],
        )
        assert rid
        assert service._fake_cap.updates == []


# ══ human service/server：mode=async 非阻塞 ══════════════════════════


class TestAsyncMode:
    """mode=async：立即返回 submitted，不等待；阻塞路径行为不变。"""

    @pytest.fixture
    def server(self) -> Any:
        mod = _load(_HUMAN_DIR / "server.py", "human_server_m1")
        svc_mod = _load(_HUMAN_DIR / "service.py", "human_service_m1_async")
        svc = svc_mod.HumanInteractionService()

        async def _writer(pipeline_id: str, fields: dict[str, Any]) -> None:
            return None

        svc.set_state_writer(_writer)
        mod._service = svc
        return mod

    async def test_async_returns_submitted_immediately(self, server: Any) -> None:
        """mode=async：立即返回 status=submitted + ticket_id，不等待用户。

        性质断言：返回耗时远小于 timeout（1s 内完成，timeout 3600s 未触发）。
        """
        import time

        started = time.monotonic()
        result = await server.human_interaction(
            title="合并分支", description="d",
            options=[{"id": "approve", "label": "批准"}],
            pipeline_id="p1", session_id="p1",
            timeout_seconds=3600, mode="async",
        )
        elapsed = time.monotonic() - started
        assert result["status"] == "submitted"
        assert result.get("ticket_id"), "返回含 ticket_id"
        assert elapsed < 1.0, f"非阻塞应立即返回，实测 {elapsed:.2f}s"

    async def test_async_no_pending_event(self, server: Any) -> None:
        """async 模式不建等待事件（_pending_events 无该 rid）——工具不占等待位。"""
        result = await server.human_interaction(
            title="t", options=[{"id": "a", "label": "A"}],
            pipeline_id="p1", session_id="p1", mode="async",
        )
        rid = result["ticket_id"]
        assert rid not in server._service._pending_events

    async def test_decision_default_nonblocking_without_async_mode(
        self, server: Any
    ) -> None:
        """M2b 行为面强制化（SR-01）：不带 mode（LLM 生产实态）的决策审批也
        立即返回 submitted——审批阻塞性按 category 派生，不再依赖 LLM 显式传
        mode=async（2026-11-30 装机实测 b5be9bdd 挂起根因：LLM 未传 mode，
        工具走缺省阻塞路径）。"""
        result = await server.human_interaction(
            title="t", options=[{"id": "a", "label": "A"}],
            pipeline_id="p1", session_id="p1", timeout_seconds=0.3,
        )
        assert result["status"] == "submitted"
        assert result["ticket_id"] not in server._service._pending_events

    async def test_generic_default_nonblocking(self, server: Any) -> None:
        """generic 缺省同样非阻塞（RQ-APV-01 范围：generic 交互缺省归非阻塞
        队列）——用户实测卡未传 category 落 generic，按派生规则须非阻塞。"""
        result = await server.human_interaction(
            title="t", options=[{"id": "a", "label": "A"}],
            pipeline_id="p1", session_id="p1", timeout_seconds=0.3,
            category="generic",
        )
        assert result["status"] == "submitted"

    async def test_permission_category_still_blocks(self, server: Any) -> None:
        """SR-02：permission 类别保留阻塞（当场答复语义，不被非阻塞化误伤）：
        等待用户作答后返回 completed。"""
        task = asyncio.ensure_future(server.human_interaction(
            title="t", options=[{"id": "a", "label": "A"}],
            pipeline_id="p1", session_id="p1", timeout_seconds=30,
            category="permission",
        ))
        await asyncio.sleep(0.05)
        records = list(server._service._requests.values())
        assert records, "permission 阻塞路径创建请求"
        await server._service.submit_response(
            records[0]["id"], response_type="answered", selected_option="a",
        )
        result = await asyncio.wait_for(task, timeout=5)
        assert result["status"] == "completed"
        assert result["selected_option"] == "a"

    async def test_async_ticket_blocking_false(self, server: Any) -> None:
        """async 路径的 ticket blocking=False（非阻塞）。"""
        cap = FakeStateCap()
        svc = server._service

        async def _writer(pipeline_id: str, fields: dict[str, Any]) -> None:
            await cap.call("update", {"pipeline_id": pipeline_id, "fields": fields})

        svc.set_state_writer(_writer)
        result = await server.human_interaction(
            title="t", options=[{"id": "a", "label": "A"}],
            pipeline_id="p1", session_id="p1", mode="async",
        )
        ticket = cap.written_fields()[0][f"approval.tickets.{result['ticket_id']}"]
        assert ticket["blocking"] is False


# ══ human service：submit_response 回写 ticket（T1 决定面）════════════


class TestDecisionWriteback:
    """决定发生时回写 ticket 状态（不删键——两阶段第一段）。"""


    async def test_submit_response_updates_ticket_status(self) -> None:
        """submit_response 后 ticket status 变已决（approved/denied），
        键仍在 state（fold 下轮可读）——G4 第一段。"""
        mod = _load(_HUMAN_DIR / "service.py", "human_service_m1_dec2")
        svc = mod.HumanInteractionService()
        updates: list[tuple[str, dict[str, Any]]] = []

        async def _writer(pipeline_id: str, fields: dict[str, Any]) -> None:
            updates.append((pipeline_id, fields))

        svc.set_state_writer(_writer)
        rid = await svc.create_interaction_request(
            session_id="s1", thread_id="s1", tab_id="p1", title="t",
            options=[{"id": "approve", "label": "批准"}], pipeline_id="p1",
        )
        updates.clear()
        await svc.submit_response(rid, response_type="answered", selected_option="approve")
        assert updates, "决定面写 ticket"
        fields = updates[-1][1]
        ticket = fields[f"approval.tickets.{rid}"]
        assert ticket["status"] == "approved"
        assert ticket["decision"] is not None
        # 键仍在：回写不删（fold 注入后才删）
        assert "delete_keys" not in str(fields)

    async def test_deny_writes_denied_status(self) -> None:
        """拒绝路径 ticket status=denied（含 decision 详情）。"""
        mod = _load(_HUMAN_DIR / "service.py", "human_service_m1_dec3")
        svc = mod.HumanInteractionService()
        last_fields: dict[str, Any] = {}

        async def _writer(pipeline_id: str, fields: dict[str, Any]) -> None:
            last_fields.clear()
            last_fields.update(fields)

        svc.set_state_writer(_writer)
        rid = await svc.create_interaction_request(
            session_id="s1", thread_id="s1", tab_id="p1", title="t",
            options=[{"id": "deny", "label": "拒绝"}], pipeline_id="p1",
        )
        await svc.submit_response(rid, response_type="denied")
        ticket = last_fields[f"approval.tickets.{rid}"]
        assert ticket["status"] == "denied"

    async def test_timeout_writes_expired_never_approved(self) -> None:
        """超时回写 expired——绝不出现 timeout→approved 分支（G5）。"""
        mod = _load(_HUMAN_DIR / "service.py", "human_service_m1_dec4")
        svc = mod.HumanInteractionService()
        last_fields: dict[str, Any] = {}

        async def _writer(pipeline_id: str, fields: dict[str, Any]) -> None:
            last_fields.clear()
            last_fields.update(fields)

        svc.set_state_writer(_writer)
        rid = await svc.create_interaction_request(
            session_id="s1", thread_id="s1", tab_id="p1", title="t",
            options=[{"id": "a", "label": "A"}], pipeline_id="p1",
            timeout_seconds=1,
        )
        await asyncio.sleep(1.3)
        ticket = last_fields.get(f"approval.tickets.{rid}") or {}
        assert ticket.get("status") == "expired"


# ══ 决定回传（RQ-APV-01 SR-03：非阻塞票决定落定后以消息发给 agent）═════════


class FakeChatCap:
    """假 chat capability：记录 send_message 入参；``fail`` 时拒绝派发。"""

    def __init__(self, fail: bool = False) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail = fail

    async def call(self, method: str, params: dict[str, Any]) -> Any:
        assert method == "send_message", f"unexpected method: {method}"
        if self.fail:
            raise RuntimeError("chat.send_message 派发失败 (fake)")
        self.sent.append(params)
        return {"status": "dispatched", "pipeline_id": params["pipeline_id"]}


class _AnomalyRecorder:
    """假 notifier：其余通知一律 no-op，只记录 anomaly 告警（送达失败的可观测面）。"""

    def __init__(self) -> None:
        self.anomalies: list[tuple[str, str, str, str]] = []

    async def _noop(self, *args: Any, **kwargs: Any) -> bool:
        return True

    notify_request = _noop
    notify_cancel = _noop
    notify_timeout = _noop
    notify_timeout_reminder = _noop
    notify_conversation_start = _noop
    notify_settled = _noop

    async def notify_anomaly(
        self, request_id: str, *, anomaly: str, detail: str, thread_id: str = ""
    ) -> bool:
        self.anomalies.append((request_id, anomaly, detail, thread_id))
        return True


class TestDecisionDelivery:
    """submit_response 决定落定后：一条决定消息发给该管道的 agent，送达后清票。

    断言面：发消息只发生在「非阻塞票 + 真实决定」组合——阻塞票（唤醒归
    Event/挂起恢复链）、超时/取消路径、无 pipeline_id、「进入对话」形态
    均不发；chat 能力缺席静默跳过、发送失败不破坏响应提交。
    """

    def _make_service(self, *, deliverer_fail: bool = False, deleter_fail: bool = False) -> Any:
        mod = _load(_HUMAN_DIR / "service.py", "human_service_deliver")
        svc = mod.HumanInteractionService()
        cap = FakeStateCap(rows=[_make_ticket_row("p1", {})])
        notifier = _AnomalyRecorder()
        sent: list[tuple[str, str]] = []
        deleted: list[str] = []

        async def _writer(pipeline_id: str, fields: dict[str, Any]) -> None:
            await cap.call("update", {"pipeline_id": pipeline_id, "fields": fields})

        async def _deliver(pipeline_id: str, message: str) -> None:
            if deliverer_fail:
                raise RuntimeError("chat.send_message 派发失败 (fake)")
            sent.append((pipeline_id, message))

        async def _delete(pipeline_id: str, ticket_id: str) -> None:
            if deleter_fail:
                raise RuntimeError("db busy (fake)")
            deleted.append(ticket_id)
            await cap.call(
                "update",
                {"pipeline_id": pipeline_id, "fields": {}, "delete_keys": [f"approval.tickets.{ticket_id}"]},
            )

        svc.set_notifier(notifier)
        svc.set_state_writer(_writer)
        svc.set_decision_deliverer(_deliver)
        svc.set_ticket_deleter(_delete)
        svc._fake_cap = cap
        svc._sent = sent
        svc._deleted = deleted
        svc._anomalies = notifier.anomalies
        return svc

    async def _drain(self, svc: Any) -> None:
        """等待在飞回传任务收口（fire-and-forget create_task 的测试观测面）。

        不 drain 则正例断言假红（任务未跑）、反例断言假绿（误触发未观测）。
        """
        if svc._delivery_tasks:
            await asyncio.gather(*svc._delivery_tasks)

    async def _create(
        self, svc: Any, *, category: str = "decision", pipeline_id: str | None = "p1",
        options: list[dict[str, Any]] | None = None,
    ) -> str:
        return await svc.create_interaction_request(
            session_id="s1",
            thread_id="s1",
            tab_id="t1",
            title="合并分支",
            options=options if options is not None else [{"id": "opt-yes", "label": "批准"}],
            pipeline_id=pipeline_id,
            category=category,
            presentation="conversation",
        )

    def _ticket_key(self, svc: Any, rid: str) -> str:
        return f"approval.tickets.{rid}"

    async def test_nonblocking_decision_sent_as_message_then_ticket_removed(self) -> None:
        """非阻塞票决定落定 → 一条决定消息发给该管道 agent → 票从 state 清除。"""
        svc = self._make_service()
        rid = await self._create(svc)
        ok = await svc.submit_response(
            rid, "answered", selected_option="opt-yes", feedback="回归通过，可以上"
        )
        assert ok is True
        await self._drain(svc)
        assert svc._sent == [
            ("p1", "【审批决定】合并分支：已批准（选项：批准）\n用户备注：回归通过，可以上")
        ]
        assert svc._deleted == [rid]
        row = svc._fake_cap.rows[0]
        assert self._ticket_key(svc, rid) not in row, "送达后票已清除"

    async def test_denied_decision_sent_without_option_clause(self) -> None:
        """拒绝同样回传；未选选项则无选项子句。"""
        svc = self._make_service()
        rid = await self._create(svc)
        assert await svc.submit_response(rid, "denied", feedback="方向不对") is True
        await self._drain(svc)
        assert svc._sent == [("p1", "【审批决定】合并分支：已拒绝\n用户备注：方向不对")]

    async def test_no_feedback_no_remark_line(self) -> None:
        """无备注时消息只有决定行。"""
        svc = self._make_service()
        rid = await self._create(svc)
        assert await svc.submit_response(rid, "answered", selected_option="opt-yes") is True
        await self._drain(svc)
        assert svc._sent == [("p1", "【审批决定】合并分支：已批准（选项：批准）")]

    async def test_option_label_resolved_from_ticket_options(self) -> None:
        """选项文案取票面 options 的 label（id 对人不可读）；票面无 options 回落原词形。"""
        svc = self._make_service()
        rid = await self._create(svc, options=[{"id": "0", "label": "方案甲"}, {"id": "1", "label": "方案乙"}])
        assert await svc.submit_response(rid, "answered", selected_option="方案乙") is True
        rid2 = await self._create(svc, options=[{"id": "opt-x", "label": "旧卡"}])
        svc._requests[rid2]["message_data"]["options"] = None
        assert await svc.submit_response(rid2, "answered", selected_option="opt-x") is True
        await self._drain(svc)
        assert [m.splitlines()[0] for _, m in svc._sent] == [
            "【审批决定】合并分支：已批准（选项：方案乙）",
            "【审批决定】合并分支：已批准（选项：opt-x）",
        ]

    async def test_blocking_decision_not_sent(self) -> None:
        """阻塞票（permission）唤醒归 Event/挂起恢复链，不发消息。"""
        svc = self._make_service()
        rid = await self._create(svc, category="permission")
        assert await svc.submit_response(rid, "answered", selected_option="opt-yes") is True
        await self._drain(svc)
        assert svc._sent == []
        assert svc._deleted == []

    async def test_user_arrived_form_skips_delivery(self) -> None:
        """「进入对话」形态（approved 无选项）：run 已对话挂起等用户消息，不发。"""
        svc = self._make_service()
        rid = await self._create(svc)
        assert await svc.submit_response(rid, "approved") is True
        await self._drain(svc)
        assert svc._sent == []

    async def test_timeout_does_not_send(self) -> None:
        """超时裁决不发消息（用户长时间不批不误触发）。"""
        svc = self._make_service()
        rid = await self._create(svc)
        await svc._handle_timeout(rid)
        await self._drain(svc)
        assert svc._sent == []

    async def test_cancel_does_not_send(self) -> None:
        """取消路径不发消息。"""
        svc = self._make_service()
        rid = await self._create(svc)
        assert await svc.cancel_request(rid, reason="测试取消") is True
        await self._drain(svc)
        assert svc._sent == []

    async def test_no_pipeline_id_skips_delivery(self) -> None:
        """无 pipeline_id（票未落 state）：消息无处投递，不发。"""
        svc = self._make_service()
        rid = await self._create(svc, pipeline_id=None)
        assert await svc.submit_response(rid, "answered", selected_option="opt-yes") is True
        await self._drain(svc)
        assert svc._sent == []

    async def test_pending_ticket_creation_sends_nothing(self) -> None:
        """待决项只进审批队列，不以任何消息进 agent 上下文。"""
        svc = self._make_service()
        await self._create(svc)
        await self._drain(svc)
        assert svc._sent == []
        assert any(
            k.startswith("approval.tickets.") for k in svc._fake_cap.rows[0]
        ), "票照常落审批队列"

    async def test_chat_capability_missing_degrades(self) -> None:
        """回传面未装配（chat 能力缺席）：决定照常落 state，静默跳过。"""
        mod = _load(_HUMAN_DIR / "service.py", "human_service_deliver_nocap")
        svc = mod.HumanInteractionService()
        cap = FakeStateCap()

        async def _writer(pipeline_id: str, fields: dict[str, Any]) -> None:
            await cap.call("update", {"pipeline_id": pipeline_id, "fields": fields})

        svc.set_state_writer(_writer)
        rid = await self._create(svc)
        assert await svc.submit_response(rid, "answered", selected_option="opt-yes") is True
        assert any(
            "approval.tickets." in k for f in cap.written_fields() for k in f
        ), "票照常落 state"

    async def test_delivery_failure_keeps_ticket_and_notifies_anomaly(self) -> None:
        """发送失败（内核拒派发等）：响应提交不受影响，票保留备查，发 anomaly 告警。"""
        svc = self._make_service(deliverer_fail=True)
        rid = await self._create(svc)
        assert await svc.submit_response(rid, "answered", selected_option="opt-yes") is True
        await self._drain(svc)
        assert svc._deleted == [], "未送达不得清票"
        assert self._ticket_key(svc, rid) in svc._fake_cap.rows[0]
        assert len(svc._anomalies) == 1
        got_rid, anomaly, detail, thread_id = svc._anomalies[0]
        assert (got_rid, anomaly, thread_id) == (rid, "decision_delivery_failed", "s1")
        assert "p1" in detail
        assert "合并分支" in detail

    async def test_ticket_delete_failure_after_delivery_does_not_raise(self) -> None:
        """送达后清票失败：消息已送达为既成事实，任务不外抛。"""
        svc = self._make_service(deleter_fail=True)
        rid = await self._create(svc)
        assert await svc.submit_response(rid, "answered", selected_option="opt-yes") is True
        await self._drain(svc)  # 外抛会在此炸出
        assert len(svc._sent) == 1

    # ── 回传目标收尾闸（FP-TASK AC-21）：任务已收尾的管道不接收直发消息 ──

    @pytest.mark.parametrize("task_status", ["completed", "failed"])
    async def test_decision_for_finished_task_not_delivered_ticket_kept(
        self, task_status: str
    ) -> None:
        """目标任务已收尾：决定不投递（不往收尾任务灌消息起 run），票保留
        备查，发 anomaly 告警；响应提交本身不受影响、卡照样结算。"""
        svc = self._make_service()
        asked: list[str] = []

        async def _reader(pipeline_id: str) -> str | None:
            asked.append(pipeline_id)
            return task_status

        svc.set_task_status_reader(_reader)
        rid = await self._create(svc)
        ok = await svc.submit_response(rid, "answered", selected_option="opt-yes", feedback="可以上")
        assert ok is True
        await self._drain(svc)
        assert asked == ["p1"], "投递前按票所属管道读一次目标任务状态"
        assert svc._sent == []
        assert svc._deleted == [], "未送达不得清票"
        assert self._ticket_key(svc, rid) in svc._fake_cap.rows[0]
        assert svc._requests[rid]["status"] == "completed", "卡照样结算，不留悬挂卡"
        assert [(a[0], a[1]) for a in svc._anomalies] == [
            (rid, "decision_not_delivered_task_finished")
        ]
        _, _, detail, thread_id = svc._anomalies[0]
        assert thread_id == "s1"
        assert "p1" in detail
        assert "合并分支" in detail

    @pytest.mark.parametrize(
        ("task_status", "why"),
        [("running", "任务在跑"), (None, "查无/非任务管道"), ("stopped", "表外状态")],
    )
    async def test_target_not_finished_delivers(self, task_status: str | None, why: str) -> None:
        """目标任务不在收尾集：照常投递并清票。"""
        svc = self._make_service()

        async def _reader(pipeline_id: str) -> str | None:
            return task_status

        svc.set_task_status_reader(_reader)
        rid = await self._create(svc)
        assert await svc.submit_response(rid, "answered", selected_option="opt-yes") is True
        await self._drain(svc)
        assert len(svc._sent) == 1, why
        assert svc._deleted == [rid]
        assert svc._anomalies == []

    async def test_status_reader_failure_does_not_block_delivery(self) -> None:
        """状态读面异常：按未收尾照常投递——守卫失效不退化成决定丢失。"""
        svc = self._make_service()

        async def _reader(pipeline_id: str) -> str | None:
            raise RuntimeError("pipeline-state.get 读失败 (fake)")

        svc.set_task_status_reader(_reader)
        rid = await self._create(svc)
        assert await svc.submit_response(rid, "answered", selected_option="opt-yes") is True
        await self._drain(svc)
        assert len(svc._sent) == 1
        assert svc._deleted == [rid]

    @pytest.mark.parametrize(
        ("category", "response_args"),
        [
            ("permission", {"response_type": "answered", "selected_option": "opt-yes"}),
            ("decision", {"response_type": "approved"}),
        ],
        ids=["blocking-ticket", "user-arrived-form"],
    )
    async def test_status_reader_not_consulted_when_nothing_would_send(
        self, category: str, response_args: dict[str, Any]
    ) -> None:
        """不发消息的形态（阻塞票 / 「进入对话」）不读目标任务状态。"""
        svc = self._make_service()
        asked: list[str] = []

        async def _reader(pipeline_id: str) -> str | None:
            asked.append(pipeline_id)
            return "completed"

        svc.set_task_status_reader(_reader)
        rid = await self._create(svc, category=category)
        assert await svc.submit_response(rid, **response_args) is True
        await self._drain(svc)
        assert asked == []
        assert svc._anomalies == []


# ══ 回传接线（server.on_load 用内核注入的 chat / pipeline-state 装配）═══════


class TestDecisionDeliveryWiring:
    def _load_server(self, name: str, *, with_chat: bool = True) -> tuple[Any, FakeStateCap, FakeChatCap]:
        server = _load(_HUMAN_DIR / "server.py", name)
        state_cap = FakeStateCap(rows=[_make_ticket_row("p1", {})])
        chat_cap = FakeChatCap()
        server.plugin._capabilities["pipeline-state"] = state_cap  # type: ignore[attr-defined]
        if with_chat:
            server.plugin._capabilities["chat"] = chat_cap  # type: ignore[attr-defined]
        else:
            server.plugin._capabilities.pop("chat", None)  # type: ignore[attr-defined]
        return server, state_cap, chat_cap

    async def _decide(self, server: Any, *, notifier: Any = None) -> str:
        await server._on_load({})
        svc = server._service
        if notifier is not None:
            svc.set_notifier(notifier)
        rid = await svc.create_interaction_request(
            session_id="s1",
            thread_id="s1",
            tab_id="t1",
            title="合并分支",
            options=[{"id": "opt-yes", "label": "批准"}],
            pipeline_id="p1",
            category="decision",
            presentation="conversation",
        )
        assert await svc.submit_response(rid, "answered", selected_option="opt-yes") is True
        await asyncio.gather(*svc._delivery_tasks)
        return rid

    async def test_on_load_wires_send_message_and_ticket_cleanup(self) -> None:
        """线上链路：决定 → chat.send_message 注入该管道 → delete_keys 清票。"""
        server, state_cap, chat_cap = self._load_server("human_server_deliver_wire")
        rid = await self._decide(server)
        assert chat_cap.sent == [
            {
                "message": "【审批决定】合并分支：已批准（选项：批准）",
                "user_id": "",
                "pipeline_id": "p1",
            }
        ]
        assert f"approval.tickets.{rid}" not in state_cap.rows[0], "送达后票已清除"
        assert state_cap.list_calls == 0, "回传不读聚合面"

    async def test_send_message_user_id_mirrors_injected_identity(self) -> None:
        """形参 user_id 镜像内核注入的反调身份（形参不可指派：无注入身份即留空）。"""
        from agentos_plugin_sdk.capability import bind_reverse_call_identity, reset_reverse_call_identity

        server, _state_cap, chat_cap = self._load_server("human_server_deliver_identity")
        token = bind_reverse_call_identity({"tenant_id": "t-9", "session_id": "s1", "user_id": "u-9"})
        try:
            await self._decide(server)
        finally:
            reset_reverse_call_identity(token)
        assert chat_cap.sent[0]["user_id"] == "u-9"

    async def test_chat_capability_missing_keeps_decision_in_state(self) -> None:
        """chat 未注入：决定落 state，不发消息，不抛。"""
        server, state_cap, chat_cap = self._load_server("human_server_deliver_nocap", with_chat=False)
        rid = await self._decide(server)
        assert chat_cap.sent == []
        assert f"approval.tickets.{rid}" in state_cap.rows[0]

    @pytest.mark.parametrize("task_status", ["completed", "failed"])
    async def test_on_load_probe_blocks_delivery_to_finished_task(self, task_status: str) -> None:
        """线上链路：目标管道 task.status 已收尾 → 点查命中 → 不发消息、票保留、告警。"""
        server, state_cap, chat_cap = self._load_server("human_server_deliver_finished")
        state_cap.rows[0].update({"task.id": "p1", "task.status": task_status})
        anomalies = _AnomalyRecorder()
        rid = await self._decide(server, notifier=anomalies)
        assert chat_cap.sent == []
        assert f"approval.tickets.{rid}" in state_cap.rows[0], "未送达票保留"
        assert state_cap.get_calls == [
            {"pipeline_id": "p1", "keys": ["task.id", "task.status"]}
        ]
        assert state_cap.list_calls == 0, "探针走点查，不读聚合面"
        assert [(a[0], a[1]) for a in anomalies.anomalies] == [
            (rid, "decision_not_delivered_task_finished")
        ]

    @pytest.mark.parametrize(
        ("row_extra", "why"),
        [
            ({"task.id": "p1", "task.status": "running"}, "任务在跑"),
            ({"task.id": "p1"}, "行无 task.status"),
            ({"task.status": "completed"}, "非任务管道（无 task.id，如会话管道）"),
            ({}, "行无任务键"),
        ],
        ids=["running", "no-status", "not-a-task", "bare"],
    )
    async def test_on_load_probe_lets_open_or_non_task_target_through(
        self, row_extra: dict[str, Any], why: str
    ) -> None:
        server, state_cap, chat_cap = self._load_server("human_server_deliver_open")
        state_cap.rows[0].update(row_extra)
        rid = await self._decide(server)
        assert state_cap.get_calls == [
            {"pipeline_id": "p1", "keys": ["task.id", "task.status"]}
        ], "投递前点查过目标任务状态"
        assert len(chat_cap.sent) == 1, why
        assert f"approval.tickets.{rid}" not in state_cap.rows[0], "送达后清票"

    async def test_on_load_probe_target_row_missing_delivers(self) -> None:
        """目标管道查无行（查无不出行不报错）：按未收尾投递。"""
        server, state_cap, chat_cap = self._load_server("human_server_deliver_norow")
        state_cap.rows[:] = [r for r in state_cap.rows if r.get("pipeline_id") != "p1"]
        rid = await self._decide(server)
        assert state_cap.get_calls == [
            {"pipeline_id": "p1", "keys": ["task.id", "task.status"]}
        ]
        assert len(chat_cap.sent) == 1
        assert rid


# ══ fold 注入步退役守卫 ════════════════════════════════════════════════════


class TestFoldRetired:
    """决定不再经 prompt.dynamic_vars 进上下文、待决项不进 prompt（用户裁定 2026-12-08）。"""

    def test_fold_step_not_registered(self) -> None:
        server = _load(_HUMAN_DIR / "server.py", "human_server_fold_retired")
        assert "approval.fold" not in server.plugin.get_declared_steps()
        manifest = json.loads((_HUMAN_DIR / "plugin.json").read_text(encoding="utf-8"))
        declared = (manifest.get("capabilities") or {}).get("steps") or []
        assert "approval.fold" not in [s.get("name") for s in declared]

    def test_manifest_declares_no_prompt_reads(self) -> None:
        assert "prompt.dynamic_vars" not in manifest_reads(_HUMAN_DIR)

    def test_sources_do_not_touch_dynamic_vars(self) -> None:
        for name in ("service.py", "server.py"):
            source = (_HUMAN_DIR / name).read_text(encoding="utf-8")
            assert "prompt.dynamic_vars" not in source, f"{name} 仍写读 prompt.dynamic_vars"

    @pytest.mark.parametrize(
        "config_name",
        sorted(p.name for p in (_REPO_ROOT / "config" / "pipelines").glob("*.yaml")),
    )
    def test_pipeline_configs_do_not_mount_fold(self, config_name: str) -> None:
        text = (_REPO_ROOT / "config" / "pipelines" / config_name).read_text(encoding="utf-8")
        assert "approval.fold" not in text, f"{config_name} 仍挂载 approval.fold"


# ══ inbox 只读端点（approval/server.py http.handle 分发）══════════════

# db-read 身份链测试令牌（token → 租户，仿内核复权后的收窄值）
_INBOX_TOKEN = "Bearer tok-inbox"
_INBOX_TENANT = "default"


def _decode_http(data: dict[str, Any]) -> Any:
    """解开 HttpHandleResponse（body base64 JSON）→ dict。"""
    import base64
    import json

    assert isinstance(data, dict)
    assert "body" in data
    return json.loads(base64.b64decode(data["body"]).decode("utf-8"))


class TestInboxEndpoint:
    """GET /ext/approval_service/approval/inbox：聚合读面。"""

    def _load_server(self) -> Any:
        return _load(_APPROVAL_DIR / "server.py", "approval_server_m1")

    async def _handle(self, server: Any, cap: FakeStateCap, query: dict[str, str]) -> Any:
        """收件箱经 db-read 契约查 pipeline_state 表行：票面键落测试自有 sqlite 文件。"""
        rows = [
            (str(row["pipeline_id"]), key, json.dumps(value, sort_keys=True), "json", _INBOX_TENANT)
            for row in cap.rows
            for key, value in row.items()
            if key.startswith("approval.tickets.")
        ]
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "agentos_kernel.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE pipeline_state (pipeline_id TEXT NOT NULL, field_key TEXT NOT NULL,"
                " value TEXT NOT NULL, value_kind TEXT NOT NULL, tenant_id TEXT NOT NULL,"
                " updated_at TEXT NOT NULL, PRIMARY KEY (pipeline_id, field_key, tenant_id))"
            )
            conn.executemany(
                "INSERT INTO pipeline_state VALUES (?, ?, ?, ?, ?, '2026-12-09T00:00:00Z')", rows
            )
            conn.commit()
            conn.close()
            server.plugin._capabilities["db-read"] = FakeDbRead(  # type: ignore[attr-defined]
                db_path, {_INBOX_TOKEN: _INBOX_TENANT}
            )
            res = await server.http_handle(
                path="/ext/approval_service/approval/inbox",
                method="GET",
                query=query,
                headers={"authorization": _INBOX_TOKEN},
            )
        assert res.get("success") is True
        return _decode_http(res["data"])

    async def test_inbox_returns_pending_grouped_by_pipeline(self) -> None:
        """聚合形态：按管道分组的未决 ticket（未决优先 + category 字段透出）。"""
        server = self._load_server()
        rows = [
            _make_ticket_row("p1", {
                "ap-1": _pending_ticket("ap-1", "合并 12 个文件"),
                "ap-2": _pending_ticket("ap-2", "删除 build", category="permission", blocking=True),
            }),
            _make_ticket_row("p2", {"ap-3": _pending_ticket("ap-3", "发布第 3 章")}),
        ]
        cap = FakeStateCap(rows=rows)
        # 缺省（无 pipeline_id）= 全部管道各自成组（过滤语义由
        # test_inbox_filters_by_pipeline_id 单独锚定）；本测断言聚合形态
        payload = await self._handle(server, cap, {})
        assert payload["pipelines"], "返回管道分组"
        p1 = next(p for p in payload["pipelines"] if p["pipeline_id"] == "p1")
        titles = [t["title"] for t in p1["tickets"]]
        assert "合并 12 个文件" in titles
        assert "删除 build" in titles
        cats = {t["category"] for t in p1["tickets"]}
        assert cats == {"decision", "permission"}
        assert "ap-3" not in str(p1["tickets"]), "不带 pipeline_id 时不含他管道？——缺省全量，p2 应单独成组"
        p2 = next((p for p in payload["pipelines"] if p["pipeline_id"] == "p2"), None)
        assert p2 is not None, "缺省（无 pipeline_id）返回全部管道"

    async def test_inbox_filters_by_pipeline_id(self) -> None:
        """?pipeline_id= 只返回该管道。"""
        server = self._load_server()
        rows = [
            _make_ticket_row("p1", {"ap-1": _pending_ticket("ap-1")}),
            _make_ticket_row("p2", {"ap-2": _pending_ticket("ap-2")}),
        ]
        cap = FakeStateCap(rows=rows)
        payload = await self._handle(server, cap, {"pipeline_id": "p2"})
        assert [p["pipeline_id"] for p in payload["pipelines"]] == ["p2"]

    async def test_inbox_excludes_consumed(self) -> None:
        """已消费（consumed_at 非空）不进 inbox——state 无残留堆积的读面证据。"""
        server = self._load_server()
        consumed = _pending_ticket("ap-7", "旧决定")
        consumed["status"] = "approved"
        consumed["consumed_at"] = "2026-11-20T10:00:00+08:00"
        rows = [_make_ticket_row("p1", {
            "ap-7": consumed,
            "ap-1": _pending_ticket("ap-1", "还在等"),
        })]
        cap = FakeStateCap(rows=rows)
        payload = await self._handle(server, cap, {})
        p1 = next(p for p in payload["pipelines"] if p["pipeline_id"] == "p1")
        titles = [t["title"] for t in p1["tickets"]]
        assert "旧决定" not in titles
        assert "还在等" in titles

    async def test_inbox_includes_decided_unconsumed_window(self) -> None:
        """短暂已决窗口：已决未消费的条目仍在 inbox（决定后到 fold 注入前，
        fold 要读它；前端按 status 呈现）。"""
        server = self._load_server()
        decided = _pending_ticket("ap-9", "刚批完")
        decided["status"] = "approved"
        decided["decision"] = {"selected_option": "approve"}
        rows = [_make_ticket_row("p1", {"ap-9": decided})]
        cap = FakeStateCap(rows=rows)
        payload = await self._handle(server, cap, {})
        p1 = payload["pipelines"][0]
        assert p1["tickets"][0]["status"] == "approved"

    async def test_inbox_empty_when_no_tickets(self) -> None:
        """无 ticket：pipelines 空数组，不报错。"""
        server = self._load_server()
        cap = FakeStateCap(rows=[{"pipeline_id": "p1", "thread_id": "p1"}])
        payload = await self._handle(server, cap, {})
        assert payload["pipelines"] == []

    async def test_inbox_capability_missing_degrades(self) -> None:
        """db-read 能力缺席：空 inbox（读面降级不崩）。"""
        server = self._load_server()
        server.plugin._capabilities.pop("db-read", None)  # type: ignore[attr-defined]
        res = await server.http_handle(
            path="/ext/approval_service/approval/inbox",
            method="GET",
            query={},
            headers={"authorization": _INBOX_TOKEN},
        )
        assert res.get("success") is True
        assert _decode_http(res["data"]) == {"pipelines": []}


# ══ approval / security_check：category 参数透传 ══════════════════════


class FakeHiCap:
    """假 human-interaction capability：记录 create（统一入口）参数，wait 立即超时。"""

    def __init__(self, wait_result: dict[str, Any] | None = None):
        self.create_calls: list[dict[str, Any]] = []
        self._wait_result = wait_result or {"error": "timeout", "error_code": "INTERACTION_TIMEOUT"}

    async def call(self, method: str, params: dict[str, Any]) -> Any:
        if method == "create":
            self.create_calls.append(params)
            return {"request_id": "req-x1", "status": "pending"}
        if method == "wait_for_choice":
            return self._wait_result
        return {}


class TestCategoryPassthrough:
    """approval 传 decision、security_check 三处传 permission。"""

    def _approval_server(self) -> Any:
        return _load(_APPROVAL_DIR / "server.py", "approval_server_m1_cat")

    async def test_approval_create_choice_passes_decision(self) -> None:
        """approval.create_choice → human 统一入口（interaction.create）带 category=decision。"""
        server = self._approval_server()
        hi = FakeHiCap()
        server.plugin._capabilities["human-interaction"] = hi  # type: ignore[attr-defined]
        server.plugin._capabilities.pop("event-bus", None)  # type: ignore[attr-defined]
        server.plugin._capabilities.pop("pipeline-executor", None)  # type: ignore[attr-defined]
        await server.create_choice(
            title="合并 12 个文件", options=["批准", "拒绝"],
            option_semantics=["approve_once", "deny"],
        )
        assert hi.create_calls, "统一入口 create 被调"
        assert hi.create_calls[0].get("category") == "decision"

    def _security_plugin(self) -> Any:
        return _load(_SECURITY_DIR / "plugin.py", "security_plugin_m1")

    async def test_security_check_approval_passes_permission(self) -> None:
        """security_check 安全审批（_await_approval）→ category=permission。"""
        plugin_mod = self._security_plugin()
        hi = FakeHiCap()
        plugin_mod.set_human_interaction_cap(hi)
        inst = plugin_mod.SecurityCheckPlugin()
        ctx = _make_security_ctx()
        await inst._await_approval(ctx, "bash", "危险命令", signatures=["sig-x"])
        assert hi.create_calls, "安全审批 create_choice 被调"
        assert hi.create_calls[0].get("category") == "permission"

    async def test_security_check_zone_grant_passes_permission(self) -> None:
        """security_check 写区授权卡（_authorize_grant_card）→ category=permission。"""
        plugin_mod = self._security_plugin()
        hi = FakeHiCap()
        plugin_mod.set_human_interaction_cap(hi)
        inst = plugin_mod.SecurityCheckPlugin()
        ctx = _make_security_ctx()
        await inst._authorize_grant_card(
            ctx, tool_name="bash", args={}, resolved=Path("/tmp/zone"),
            zone_updates={}, write=True,
        )
        assert hi.create_calls, "写区授权 create_choice 被调"
        assert hi.create_calls[0].get("category") == "permission"

    async def test_security_check_mode_switch_passes_permission(self) -> None:
        """security_check 模式切换确认（server._confirm_switch）→ category=permission。"""
        server = _load(_SECURITY_DIR / "server.py", "security_server_m1")
        hi = FakeHiCap()
        server.plugin._capabilities["human-interaction"] = hi  # type: ignore[attr-defined]
        await server._confirm_switch(session_id="s1", mode="auto", user_id="u1")
        assert hi.create_calls, "模式切换 create_choice 被调"
        assert hi.create_calls[0].get("category") == "permission"


def _make_security_ctx() -> Any:
    """security_check execute 上下文最小桩（state dict 形态，StateKeys 键值）。"""
    from types import SimpleNamespace

    return SimpleNamespace(state={
        "session_id": "s1",
        "user_id": "u1",
        "agent.id": "agent-1",
        "agent_level": "L2",
        "pipeline_id": "p1",
        "context.agent_name": "执行者",
        "raw_tool_calls": [],
    })
