"""
人类交互服务实现（纯内存版）。

使用内存 dict 存储请求和响应，无外部数据库依赖。

本服务是审批/交互的**唯一持卡方与结算单点**（ADR 2026-10-01）：
- 语义归一点在 respond/submit_response 入口——任何通道（前端卡/HTTP 路由/
  自动化器）的应答先按创建方 options 的 semantics 声明归一为封闭枚举
  （id/label/历史别名一律收敛于此），归一结果（规范 id + 语义）落响应记录；
  消费方只读语义。未知词形 fail-closed 按取消处理并发告警事件，不静默吞。
- response_type fail-closed：未知值按取消处理 + 告警，废"其余=answered"宽口径。
- 拒绝记忆仅显式拒绝武装（超时≠拒绝），记忆键 (session, memory_key or title)。
- 结算（应答/取消/超时）即广播 ``approval.taken``，配合多端对账。

暴露接口：
- get_human_interaction_service：获取全局单例
- set_human_interaction_service：设置全局单例
- reset_human_interaction_service：重置全局单例
- HumanInteractionService：人类交互服务类
- InteractionTimeoutError：交互超时异常
- InteractionCancelledError：交互取消异常
- InteractionDeniedError：交互拒绝异常
"""

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from human.interfaces import (
    IHumanInteractionService,
    IInteractionNotifier,
)
from human.models import (
    InteractionMode,
    InteractionStatus,
    Priority,
    ResponseType,
)

from agentos_plugin_sdk.approval_contract import (
    OptionSemantics,
    derive_blocking,
    is_valid_semantics,
)

logger = logging.getLogger(__name__)

# choice 请求拒绝记忆的硬上限：异常灌写下逐出最旧（长驻 sidecar 无界增长治理）。
_REJECT_MEMORY_MAX_ENTRIES = 1024

# 拒绝记忆命中时自动拒绝的终局反馈（经 InteractionDeniedError.reason 透传给调用方，
# 最终进入模型的 tool_result 反馈载荷）。
REJECT_MEMORY_FEEDBACK = (
    "该命令/操作已被用户拒绝，不要再次尝试相同或变体命令；"
    "如确有需要，请先向用户说明理由并获得新的明确指示。"
)

# 旧卡回退 label 表（ADR 2026-10-01 决策 2：无 semantics 声明的历史 pending 卡）。
# 仅服务升级过渡期消费：契约卡（options 带 semantics）永远走声明归一，不进本表。
# 已知词形覆盖 security_check 审批卡/授权卡两族与 approval_service 别名路由；
# 表外词形（LLM 自选卡等非契约卡）不造语义，透传原词形。
_LEGACY_OPTION_SEMANTICS: dict[str, str] = {
    "approved_once": OptionSemantics.APPROVE_ONCE.value,
    "仅本次执行": OptionSemantics.APPROVE_ONCE.value,
    "approved_remember": OptionSemantics.APPROVE_AND_REMEMBER.value,
    "本管道内同命令免批": OptionSemantics.APPROVE_AND_REMEMBER.value,
    "approved_pipeline_scope": OptionSemantics.APPROVE_PIPELINE_SCOPE.value,
    "本管道后续免审批": OptionSemantics.APPROVE_PIPELINE_SCOPE.value,
    "approved_permanent_whitelist": OptionSemantics.APPROVE_PERMANENT_WHITELIST.value,
    "将该命令加入永久免审批白名单": OptionSemantics.APPROVE_PERMANENT_WHITELIST.value,
    "本次命令全部加入永久免审批白名单": OptionSemantics.APPROVE_PERMANENT_WHITELIST.value,
    "denied": OptionSemantics.DENY.value,
    "拒绝执行": OptionSemantics.DENY.value,
    "pipeline": OptionSemantics.GRANT_WRITE.value,
    "仅本管道": OptionSemantics.GRANT_WRITE.value,
    "仅当前会话": OptionSemantics.GRANT_WRITE.value,
    "permanent": OptionSemantics.GRANT_WRITE_PERMANENT.value,
    "永久写入配置": OptionSemantics.GRANT_WRITE_PERMANENT.value,
}

# 历史别名表（ADR 2026-10-01 决策 3 的事故词形：approval_service HTTP 便利路由
# 固定提交 approve/approved——入口收敛为语义，消费方永不再见裸别名）。
_LEGACY_ALIASES: dict[str, str] = {
    "approve": OptionSemantics.APPROVE_ONCE.value,
    "approved": OptionSemantics.APPROVE_ONCE.value,
}


def _response_types() -> frozenset[str]:
    """合法 response_type 词形集（ResponseType 枚举值）。"""
    return frozenset(rt.value for rt in ResponseType)


def _read_env_seconds(name: str, default: float) -> float:
    """读取秒数配置（环境变量），非法值回退默认；0/负值表示关闭对应机制。"""
    raw = os.environ.get(name, "")
    if not raw:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _option_semantics(opt: dict[str, Any]) -> str:
    """单选项的生效语义：声明值合法即用；未声明/非法回退旧卡 label 表，表外为空。"""
    raw = opt.get("semantics")
    if is_valid_semantics(raw):
        return str(raw)
    oid = str(opt.get("id", ""))
    label = str(opt.get("label", ""))
    return _LEGACY_OPTION_SEMANTICS.get(oid) or _LEGACY_OPTION_SEMANTICS.get(label) or ""


_DECISION_WORDS = {
    "approved": "已批准",
    "denied": "已拒绝",
    "replied": "已回复",
    "expired": "已过期",
    "withdrawn": "已撤回",
    "cancelled": "已取消",
}

# 回传目标收尾态（FP-TASK AC-21）：任务已 completed / failed 的管道不接收决定
# 消息——收尾任务的 run 已结束，灌消息只会起一轮被 task_reminder 当轮掐断的
# 空 run（任务终态不动、上级零知情）。返工走上级 task_manage continue。
FINISHED_TASK_STATUSES = frozenset({"completed", "failed"})


def _option_label(ticket: dict[str, Any], option_id: str) -> str:
    """选项文案：按规范 id 查票面 options 的 label；查不到回落原词形。"""
    for opt in ticket.get("options") or []:
        if isinstance(opt, dict) and str(opt.get("id", "")) == option_id:
            return str(opt.get("label") or option_id)
    return option_id


def _format_decision_message(ticket: dict[str, Any]) -> str:
    """决定消息正文（以用户消息发给 agent）。

    首行 ``【审批决定】<标题>：<结论>``；选了选项带 ``（选项：<文案>）``；
    自由文本回复另起 ``用户回复``；有用户备注另起一行。
    """
    decision = ticket.get("decision") or {}
    status = str(ticket.get("status") or "")
    title = str(ticket.get("title") or ticket.get("ticket_id") or "")
    line = f"【审批决定】{title}：{_DECISION_WORDS.get(status, status)}"
    selected = decision.get("selected_option")
    if selected:
        line += f"（选项：{_option_label(ticket, str(selected))}）"
    reply_lines: list[str] = []
    answers = decision.get("answers")
    if isinstance(answers, list):
        reply_lines = [str(a).strip() for a in answers if str(a).strip()]
    if reply_lines:
        line += "\n用户回复：" + "\n".join(reply_lines)
    feedback = decision.get("feedback")
    if feedback and str(feedback).strip() not in reply_lines:
        label = "用户回复" if status == "replied" and not reply_lines else "用户备注"
        line += f"\n{label}：{feedback}"
    return line


class InteractionTimeoutError(Exception):
    """交互超时异常。"""

    def __init__(self, request_id: str, timeout: float):
        self.request_id = request_id
        self.timeout = timeout
        super().__init__(f"交互超时: {request_id} (超时时间: {timeout}秒)")


class InteractionCancelledError(Exception):
    """交互取消异常。"""

    def __init__(self, request_id: str, reason: str | None = None):
        self.request_id = request_id
        self.reason = reason
        message = f"交互取消: {request_id}"
        if reason:
            message += f" (原因: {reason})"
        super().__init__(message)


class InteractionDeniedError(Exception):
    """交互拒绝异常。"""

    def __init__(self, request_id: str, reason: str | None = None):
        self.request_id = request_id
        self.reason = reason
        message = f"交互拒绝: {request_id}"
        if reason:
            message += f" (原因: {reason})"
        super().__init__(message)


class HumanInteractionService(IHumanInteractionService):
    """
    人类交互服务（纯内存版）。

    使用内存 dict 存储 InteractionRecord，通过 asyncio.Event
    实现请求-响应的异步等待。

    支持：
    - 选择模式：审批确认、澄清问题、方案选择
    - 对话模式：跳转到对话标签页
    """

    def __init__(
        self,
        notifier: IInteractionNotifier | None = None,
        default_timeout: float = 86400.0,
        remind_before_seconds: int = 300,
        choice_max_wait_seconds: float | None = None,
        reject_memory_ttl_seconds: float | None = None,
    ):
        self._notifier = notifier
        self._default_timeout = default_timeout
        self._remind_before_seconds = remind_before_seconds
        # BUG-14 有界等待：choice 请求（审批卡）等待上限，默认 86400s=24h
        # （BUG-40 用户裁定由 600s 放宽），可经
        # HUMAN_INTERACTION_CHOICE_MAX_WAIT_SECONDS 覆盖；非正值 = 关闭上限。
        # 上限同时作用于创建（记录 timeout_seconds + 后台超时任务 + 前端倒计时）
        # 与等待（调用方传更大 timeout 也被收敛），两处同源。
        self._choice_max_wait_seconds = (
            _read_env_seconds("HUMAN_INTERACTION_CHOICE_MAX_WAIT_SECONDS", 86400.0)
            if choice_max_wait_seconds is None
            else choice_max_wait_seconds
        )
        # BUG-14 拒绝记忆：同 (session_id, title) 的 choice 请求被用户拒绝（或
        # 超时按拒绝裁决）后，TTL 内重试不再弹卡、直接按拒绝裁决并回终局反馈。
        # 会话+标题作用域隔离（跨会话/跨标题不受牵连），TTL 滑动刷新（持续重试
        # 期间压制不失效，模型停止后到期恢复），默认 1800s，非正值 = 关闭记忆。
        self._reject_memory_ttl_seconds = (
            _read_env_seconds("HUMAN_INTERACTION_REJECT_MEMORY_TTL_SECONDS", 1800.0)
            if reject_memory_ttl_seconds is None
            else reject_memory_ttl_seconds
        )
        # (session_id, title) → 最近一次拒绝判定的单调时间戳
        self._reject_memory: dict[tuple[str, str], float] = {}
        self._pending_events: dict[str, asyncio.Event] = {}
        self._pending_event_loops: dict[str, asyncio.AbstractEventLoop] = {}
        self._timeout_tasks: dict[str, asyncio.Task] = {}
        self._lock = asyncio.Lock()
        self._requests: dict[str, dict[str, Any]] = {}
        self._responses: dict[str, dict[str, Any]] = {}
        # 审批 ticket 持久写面（M1 审批非阻塞）：经内核 pipeline-state.update
        # 单一路径落 pipeline_state（审计铁律——所有 state 变更经 update 留痕）。
        # 回调签名 (pipeline_id, fields)；server.py on_load 注入，测试可替换。
        self._state_writer: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None
        # ticket 版本号（approval.inbox_rev 单调递增，前端变更检测）
        self._inbox_rev: int = 0
        # 决定回传面（RQ-APV-01 SR-03）：非阻塞票决定落定后以一条消息发给该
        # 管道的 agent。签名 (pipeline_id, message)；server.py on_load 注入
        # （chat.send_message 注入分支），测试可替换。
        self._decision_deliverer: Callable[[str, str], Awaitable[None]] | None = None
        # 清票面：决定送达后真删 approval.tickets.<id>。签名 (pipeline_id,
        # ticket_id)；server.py on_load 注入（pipeline-state.update delete_keys）。
        self._ticket_deleter: Callable[[str, str], Awaitable[None]] | None = None
        # 回传目标任务状态读面：签名 (pipeline_id) → task.status 词（None = 查无
        # 行/非任务管道）；server.py on_load 注入（pipeline-state.get 点查），测试
        # 可替换。收尾判定（哪些状态算收尾）归本类 FINISHED_TASK_STATUSES。
        self._task_status_reader: Callable[[str], Awaitable[str | None]] | None = None
        # 在飞回传任务（测试收口用：await gather 断言前排空）
        self._delivery_tasks: set[asyncio.Task[None]] = set()

    def set_decision_deliverer(
        self, deliverer: Callable[[str, str], Awaitable[None]] | None
    ) -> None:
        """注入决定回传面（server.py on_load 装配；None = 卸载）。"""
        self._decision_deliverer = deliverer

    def set_ticket_deleter(self, deleter: Callable[[str, str], Awaitable[None]] | None) -> None:
        """注入清票面（server.py on_load 装配；None = 卸载）。"""
        self._ticket_deleter = deleter

    def set_task_status_reader(
        self, reader: Callable[[str], Awaitable[str | None]] | None
    ) -> None:
        """注入回传目标任务状态读面（server.py on_load 装配；None = 卸载）。"""
        self._task_status_reader = reader

    async def _deliver_decision_checked(self, pipeline_id: str, ticket: dict[str, Any]) -> None:
        """投递前查目标任务：已收尾（FINISHED_TASK_STATUSES）则不投递。

        不投递时票保留备查（决定已落、未送达），并发
        ``decision_not_delivered_task_finished`` anomaly 告警。读面缺席/异常按
        未收尾照常投递——守卫失效不退化成决定丢失。
        """
        status: str | None = None
        if self._task_status_reader is not None:
            try:
                status = await self._task_status_reader(pipeline_id)
            except Exception:
                logger.exception(
                    "[HumanInteraction] 回传目标任务状态读取失败（按未收尾照常投递）"
                    "| pipeline_id=%s",
                    pipeline_id,
                )
        if (status or "") in FINISHED_TASK_STATUSES:
            ticket_id = str(ticket.get("ticket_id") or "")
            await self._notify_anomaly(
                ticket_id,
                anomaly="decision_not_delivered_task_finished",
                detail=(
                    f"审批决定未送达：任务已收尾（task.status={status}），不接收"
                    f"直发消息（pipeline_id={pipeline_id}）："
                    f"{ticket.get('title') or ticket_id}；返工请上级 continue"
                ),
                thread_id=str(ticket.get("thread_id") or ""),
            )
            return
        self._deliver_decision(pipeline_id, ticket)

    def _deliver_decision(self, pipeline_id: str, ticket: dict[str, Any]) -> None:
        """fire-and-forget：决定以消息发给 agent，送达后清票（非核心旁路：
        失败不破坏响应提交）。

        发送失败：票保留在 state（决定已落、未送达，备查），并发
        ``decision_delivery_failed`` anomaly 告警。清票失败：消息已送达为
        既成事实，仅日志留痕。
        """
        if self._decision_deliverer is None or not pipeline_id:
            return
        ticket_id = str(ticket.get("ticket_id") or "")
        message = _format_decision_message(ticket)

        async def _run() -> None:
            try:
                await self._decision_deliverer(pipeline_id, message)  # type: ignore[misc]
            except Exception:
                logger.exception(
                    "[HumanInteraction] 决定回传失败（决定已落 state，未送达 agent）"
                    "| pipeline_id=%s | ticket_id=%s",
                    pipeline_id,
                    ticket_id,
                )
                await self._notify_anomaly(
                    ticket_id,
                    anomaly="decision_delivery_failed",
                    detail=(
                        f"审批决定未能送达 agent（pipeline_id={pipeline_id}）："
                        f"{ticket.get('title') or ticket_id}"
                    ),
                    thread_id=str(ticket.get("thread_id") or ""),
                )
                return
            if self._ticket_deleter is None:
                return
            try:
                await self._ticket_deleter(pipeline_id, ticket_id)  # type: ignore[misc]
            except Exception:
                logger.warning(
                    "[HumanInteraction] 决定已送达，清票失败（票残留 state，不影响决定）"
                    "| pipeline_id=%s | ticket_id=%s",
                    pipeline_id,
                    ticket_id,
                    exc_info=True,
                )

        task = asyncio.create_task(_run())
        self._delivery_tasks.add(task)
        task.add_done_callback(self._delivery_tasks.discard)

    def set_state_writer(
        self, writer: Callable[[str, dict[str, Any]], Awaitable[None]] | None
    ) -> None:
        """注入 ticket 持久写面（server.py on_load 装配；None = 卸载）。"""
        self._state_writer = writer

    async def _write_ticket_state(self, pipeline_id: str, fields: dict[str, Any]) -> None:
        """经 state-writer 走 pipeline-state.update 写 ticket（best-effort）。

        写失败不阻断审批主链（非核心旁路：卡仍会弹、等待仍进行；日志带
        pipeline_id 与键集留痕，fold/inbox 侧读不到该 ticket 属可观测降级）。
        """
        if self._state_writer is None or not pipeline_id:
            return
        try:
            await self._state_writer(pipeline_id, fields)
        except Exception:
            logger.exception(
                "[HumanInteraction] ticket state 写入失败（主链不受影响）| pipeline_id=%s | keys=%s",
                pipeline_id,
                sorted(fields.keys()),
            )

    def _make_ticket(self, record: dict[str, Any]) -> dict[str, Any]:
        """从请求记录构造审批 ticket（state 落盘形态，设计 §四）。

        category 由发起方显式传（decision/permission/generic 缺省），不由
        后端按标题猜测；blocking 按 category 派生（permission=True 须当场
        处理，decision/generic=False 非阻塞队列——M2a 修复轮用户裁定）。
        """
        msg = record.get("message_data") or {}
        return {
            "ticket_id": record.get("id", ""),
            "category": str(msg.get("category") or "generic"),
            "blocking": bool(msg.get("blocking", False)),
            "title": msg.get("title", ""),
            "description": msg.get("description", ""),
            "options": msg.get("options"),
            "status": record.get("status", "pending"),
            "session_id": record.get("session_id", ""),
            "thread_id": msg.get("thread_id", ""),
            "pipeline_id": msg.get("pipeline_id", ""),
            "agent_id": msg.get("agent_id", ""),
            "agent_level": msg.get("agent_level", ""),
            "agent_name": msg.get("agent_name", ""),
            "created_at": str(record.get("created_at") or ""),
            "deadline_at": msg.get("deadline_at"),
            "decision": None,
            "consumed_at": None,
        }

    async def _persist_ticket(self, pipeline_id: str, ticket: dict[str, Any]) -> None:
        """单 ticket upsert 写面（含 inbox_rev 递增，经 pipeline-state.update 单一路径）。

        真删不在本写面做——非阻塞票的决定送达 agent 后经 ticket-deleter
        （pipeline-state.update 的 delete_keys）清票。
        """
        if self._state_writer is None or not pipeline_id:
            return
        self._inbox_rev += 1
        fields = {
            f"approval.tickets.{ticket['ticket_id']}": ticket,
            "approval.inbox_rev": self._inbox_rev,
        }
        await self._write_ticket_state(pipeline_id, fields)

    def _set_event_threadsafe(self, request_id: str) -> None:
        """线程安全地设置 Event，确保跨事件循环时也能正确唤醒等待方。

        当 wait_for_choice() 在引擎线程的事件循环中等待，
        而 submit_response() 在 API 路由的事件循环中调用 set() 时，
        直接调用 Event.set() 无法唤醒另一个循环中的 wait()。
        需要通过 call_soon_threadsafe 将 set 操作调度到等待方的事件循环。
        """
        event = self._pending_events.get(request_id)
        if event is None:
            logger.warning(
                "[HumanInteraction] Event NOT found | request_id=%s | pending_keys=%s",
                request_id,
                list(self._pending_events.keys())[:5],
            )
            return

        target_loop = self._pending_event_loops.get(request_id)
        current_loop: asyncio.AbstractEventLoop | None = None
        with contextlib.suppress(RuntimeError):
            current_loop = asyncio.get_running_loop()

        if target_loop is not None and target_loop.is_running() and current_loop is not target_loop:
            logger.info(
                "[HumanInteraction] Event.set() via call_soon_threadsafe | request_id=%s | target_loop=%s | current_loop=%s",
                request_id,
                id(target_loop),
                id(current_loop) if current_loop else None,
            )
            target_loop.call_soon_threadsafe(event.set)
        else:
            logger.info(
                "[HumanInteraction] Event.set() direct | request_id=%s | target_loop=%s | current_loop=%s",
                request_id,
                id(target_loop) if target_loop else None,
                id(current_loop) if current_loop else None,
            )
            event.set()

    async def send_notification(
        self,
        session_id: str,
        thread_id: str,
        title: str,
        message: str = "",
        priority: Priority = Priority.NORMAL,
        progress: float | None = None,
        agent_id: str | None = None,
        file_paths: list[str] | None = None,
        user_id: str | None = None,
        agent_level: str | None = None,
        pipeline_id: str | None = None,
    ) -> str:
        """发送非阻塞通知，不等待用户响应，立即返回 request_id。"""
        request_id = str(uuid4())
        record = self._make_request_record(
            request_id=request_id,
            session_id=session_id,
            mode=InteractionMode.NOTIFICATION,
            title=title,
            description=message,
            thread_id=thread_id,
            tab_id="",
            user_id=user_id,
            agent_id=agent_id,
            extra={
                "progress": progress,
                "priority": priority.value,
                "file_paths": file_paths,
                **({"agent_level": agent_level} if agent_level else {}),
                **({"pipeline_id": pipeline_id} if pipeline_id else {}),
            },
        )
        self._requests[request_id] = record
        # 不创建 asyncio.Event，不等待 —— 非阻塞核心逻辑
        if self._notifier:
            await self._notifier.notify_request(record)

        logger.info(
            "[HumanInteraction] 发送通知 | request_id=%s | title=%s",
            request_id,
            title,
        )
        return request_id

    async def create_interaction_request(
        self,
        session_id: str,
        thread_id: str,
        tab_id: str,
        title: str,
        description: str = "",
        options: list[dict[str, Any]] | None = None,
        timeout_seconds: int | None = None,
        priority: Priority = Priority.NORMAL,
        user_id: str | None = None,
        agent_id: str | None = None,
        file_paths: list[str] | None = None,
        agent_level: str | None = None,
        pipeline_id: str | None = None,
        agent_name: str | None = None,
        memory_key: str | None = None,
        category: str | None = None,
        presentation: str = "choice",
        initial_message: str | None = None,
        suggestions: list[str] | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        judgment_criteria: str | None = None,
    ) -> str:
        """创建交互请求（统一入口，全仓唯一创建站点），返回 request_id。

        统一交互入口（用户裁定 2026-12-01）：问题 + 可选 options——options
        为空 = 自由文本回复卡，非空 = 选项回复卡；``presentation`` 只承载
        呈现面（choice=审批卡 chrome / conversation=统一交互卡含「进入对话」
        通道），与阻塞语义无关——答案形态不影响 blocking 判定。

        blocking 派生收归单点（SDK approval_contract.derive_blocking）：本签名
        无 blocking 参数，permission=True 须当场处理，decision/generic（含缺省）
        =False 非阻塞队列（M2a 修复轮用户裁定）；任何调用方不得自行判断阻塞性。

        BUG-14 有界等待：timeout_seconds 收敛到 choice 等待上限（默认
        86400s=24h，BUG-40 放宽），审批卡不再永久等待；超时按拒绝裁决
        （见 wait_for_choice/_handle_timeout）。BUG-14 拒绝记忆（仅 choice
        呈现面——审批族发起方语义）：同记忆作用域的请求在拒绝记忆窗口内
        重试时不再弹卡，直接落已拒绝终态——wait_for_choice 对其立即抛
        InteractionDeniedError。记忆作用域（ADR 2026-10-01 决策 6 精确化）：
        memory_key（工具+指纹）优先，回退 (session, title)。options 契约
        （决策 2，只增不改）：选项可携带 semantics 封闭枚举声明，应答归一点
        据此映射；无声明的历史卡回退 label 表。

        创建后 ticket 经 state-writer 落 pipeline_state（best-effort，
        pipeline_id 在场才写）。blocking=False 不建等待事件、工具立即返回
        ——ticket 照常落、WS 通知照常发、超时照常安排（expired 终态，G5
        绝不超时放行）。
        """
        request_id = str(uuid4())
        mode = (
            InteractionMode.CHOICE
            if presentation == InteractionMode.CHOICE.value
            else InteractionMode.CONVERSATION
        )
        # 单点派生：blocking 一律来自 SDK derive_blocking——本方法签名无
        # blocking 参数，调用方无从注入自判结论（类型面排除漂移站点）。
        blocking = derive_blocking(category)
        timeout: float = timeout_seconds or int(self._default_timeout)
        if self._choice_max_wait_seconds > 0:
            timeout = min(timeout, self._choice_max_wait_seconds)

        reject_scope = memory_key or title

        extra: dict[str, Any] = {
            "options": options,
            "timeout_seconds": timeout,
            "priority": priority.value,
            "timeout_reminded": False,
            "file_paths": file_paths,
            "category": category or "generic",
            # M2a 修复轮（用户裁定）：blocking 按 category 派生（单点）——
            # 决策审批=非阻塞队列（用户可走开稍后批）、权限审批=须当场处理；
            # 「须当场处理」只在权限行出现（修数据源，不换前端判据）
            "blocking": blocking,
            **({"memory_key": memory_key} if memory_key else {}),
            **({"agent_level": agent_level} if agent_level else {}),
            **({"pipeline_id": pipeline_id} if pipeline_id else {}),
            **({"agent_name": agent_name} if agent_name else {}),
            # 判断卡材料（FP-INTERACT E1）：判定条件 + 结构化产物项。需求描述
            # 原文即 description 字段（判断页第一区，不另造双字段）；缺省键
            # 整体省略不落空值（同来源四元组契约）
            **({"artifacts": artifacts} if artifacts else {}),
            **({"judgment_criteria": judgment_criteria} if judgment_criteria else {}),
        }
        if mode is InteractionMode.CONVERSATION:
            extra["initial_message"] = initial_message
            extra["suggestions"] = suggestions

        record = self._make_request_record(
            request_id=request_id,
            session_id=session_id,
            mode=mode,
            title=title,
            description=description,
            thread_id=thread_id,
            tab_id=tab_id,
            user_id=user_id,
            agent_id=agent_id,
            extra=extra,
        )

        # 拒绝记忆命中（choice 呈现面）：直接按拒绝裁决（滑窗刷新），不弹卡不等待
        if mode is InteractionMode.CHOICE and self._reject_memory_hit(session_id, reject_scope):
            record["status"] = InteractionStatus.COMPLETED.value
            self._requests[request_id] = record
            self._responses[request_id] = self._make_response_record(
                request_id=request_id,
                session_id=session_id,
                response_type=ResponseType.DENIED.value,
                selected_option=None,
                answers=None,
                feedback=REJECT_MEMORY_FEEDBACK,
            )
            logger.info(
                "[HumanInteraction] 拒绝记忆命中，重试直接拒绝（不弹卡）| "
                "request_id=%s | session_id=%s | title=%s",
                request_id,
                session_id,
                title,
            )
            return request_id

        self._requests[request_id] = record

        # 审批非阻塞 M1：ticket 落 pipeline_state（best-effort，pipeline_id 在场
        # 才写；写失败主链不受影响，见 _write_ticket_state）。拒绝记忆命中分支
        # 不落 ticket——请求已按拒绝终局，无待批项可展示。
        if pipeline_id:
            await self._persist_ticket(pipeline_id, self._make_ticket(record))

        # 等待事件：choice 呈现面恒建（approval/security_check/triggers 自管
        # wait_for_choice；创建→等待窗口期的用户响应经终态直读收敛，事件缺席
        # 由 wait 惰性补建兜底）；conversation 呈现面按 blocking（非阻塞提交
        # 不建事件、不占等待位——M1）。
        if mode is InteractionMode.CHOICE or blocking:
            async with self._lock:
                self._pending_events[request_id] = asyncio.Event()

        if self._notifier:
            await self._notifier.notify_request(record)
            if mode is InteractionMode.CONVERSATION:
                await self._notifier.notify_conversation_start(
                    thread_id=thread_id,
                    tab_id=tab_id,
                    title=title,
                    request_id=request_id,
                    initial_message=initial_message,
                    suggestions=suggestions,
                )

        self._setup_timeout(request_id, timeout, thread_id)

        logger.info(
            "[HumanInteraction] 创建交互请求 | request_id=%s | title=%s | mode=%s | blocking=%s",
            request_id,
            title,
            mode.value,
            blocking,
        )
        return request_id

    async def wait_for_conversation_arrival(
        self,
        request_id: str,
        timeout: float = 86400.0,
    ) -> dict[str, Any]:
        """等待用户到达对话页面。"""
        event = self._pending_events.get(request_id)
        if not event:
            return {"status": "timeout", "message": "用户未到达对话页面"}

        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except TimeoutError:
            return {"status": "timeout", "message": f"用户在 {timeout} 秒内未到达对话页面"}

        return {"status": "arrived", "message": "用户已到达对话页面"}

    async def wait_for_choice(
        self,
        request_id: str,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """等待用户选择。

        BUG-14：终态请求（已拒绝/已取消/已超时，如拒绝记忆自动拒绝的请求）
        不再补建事件空等——直读已存响应立即收敛：拒绝抛 InteractionDeniedError、
        取消抛 InteractionCancelledError；choice 记录的等待时长收敛到
        choice 等待上限（调用方传更大 timeout 也被收敛）。
        """
        current_loop = asyncio.get_running_loop()
        current_loop_id = id(current_loop)

        record = self._requests.get(request_id)
        if record is None:
            raise ValueError(f"请求不存在: {request_id}")

        # 终态请求直读已存响应（拒绝记忆自动拒绝的请求无事件，必须在此收敛）
        if record.get("status") != InteractionStatus.PENDING.value:
            response = self._responses.get(request_id)
            if response is not None:
                resp_data = response.get("message_data", {})
                resp_type = resp_data.get("response_type", "")
                if resp_type == ResponseType.DENIED.value:
                    raise InteractionDeniedError(request_id, resp_data.get("feedback"))
                if resp_type == ResponseType.CANCELLED.value:
                    raise InteractionCancelledError(request_id, resp_data.get("feedback"))
                return {
                    "request_id": request_id,
                    "response_type": resp_type,
                    "selected_option": resp_data.get("selected_option"),
                    "selected_semantics": resp_data.get("selected_semantics", ""),
                    "answers": resp_data.get("answers"),
                    "feedback": resp_data.get("feedback"),
                }
            if record.get("status") == InteractionStatus.TIMEOUT.value:
                raise InteractionTimeoutError(request_id, self._effective_wait_timeout(record))
            if record.get("status") == InteractionStatus.CANCELLED.value:
                raise InteractionCancelledError(
                    request_id, (record.get("message_data") or {}).get("cancel_reason")
                )

        event = self._pending_events.get(request_id)
        if not event:
            async with self._lock:
                self._pending_events[request_id] = asyncio.Event()
                event = self._pending_events[request_id]

        # 记录等待方所在的事件循环，供 _set_event_threadsafe 使用
        self._pending_event_loops[request_id] = current_loop

        timeout = self._effective_wait_timeout(record, timeout)

        try:
            logger.info(
                "[HumanInteraction] wait_for_choice() 开始等待 | request_id=%s | timeout=%s | loop_id=%s | event_id=%s | event_is_set=%s",
                request_id,
                timeout,
                current_loop_id,
                id(event),
                event.is_set(),
            )
            await asyncio.wait_for(event.wait(), timeout=timeout)
            logger.info(
                "[HumanInteraction] wait_for_choice() 被唤醒 | request_id=%s",
                request_id,
            )
        except TimeoutError:
            await self._handle_timeout(request_id)
            self._cancel_timeout_task(request_id)
            raise InteractionTimeoutError(request_id, timeout) from None
        finally:
            self._pending_event_loops.pop(request_id, None)

        response = self._responses.get(request_id)
        if not response:
            logger.error(
                "[HumanInteraction] wait_for_choice() 被唤醒但无 response | request_id=%s",
                request_id,
            )
            raise InteractionTimeoutError(request_id, timeout)

        resp_data = response.get("message_data", {})
        resp_type = resp_data.get("response_type", "")

        if resp_type == ResponseType.DENIED.value:
            raise InteractionDeniedError(request_id, resp_data.get("feedback"))

        if resp_type == ResponseType.CANCELLED.value:
            raise InteractionCancelledError(request_id, resp_data.get("feedback"))

        return {
            "request_id": request_id,
            "response_type": resp_type,
            "selected_option": resp_data.get("selected_option"),
            "selected_semantics": resp_data.get("selected_semantics", ""),
            "answers": resp_data.get("answers"),
            "feedback": resp_data.get("feedback"),
        }

    def _effective_wait_timeout(self, record: dict[str, Any], timeout: float | None = None) -> float:
        """解析等待时长：显式 timeout 优先，缺省取记录/默认；阻塞交互记录收敛到上限。"""
        msg_data = record.get("message_data", {})
        resolved = timeout or msg_data.get("timeout_seconds") or self._default_timeout
        if (
            msg_data.get("interaction_mode")
            in (InteractionMode.CHOICE.value, InteractionMode.CONVERSATION.value)
            and self._choice_max_wait_seconds > 0
        ):
            resolved = min(resolved, self._choice_max_wait_seconds)
        return resolved

    def _memorize_rejection(self, session_id: str, scope: str) -> None:
        """记录一次显式拒绝判定（ADR 2026-10-01 决策 6：超时≠拒绝，不武装），滑窗起点 = 现在。"""
        if self._reject_memory_ttl_seconds <= 0:
            return
        if len(self._reject_memory) >= _REJECT_MEMORY_MAX_ENTRIES:
            oldest = min(self._reject_memory.items(), key=lambda kv: kv[1])
            self._reject_memory.pop(oldest[0], None)
        self._reject_memory[(session_id, scope)] = time.monotonic()

    def _reject_memory_hit(self, session_id: str, scope: str) -> bool:
        """拒绝记忆是否命中（TTL 内有显式拒绝判定）；命中即滑窗刷新。"""
        ts = self._reject_memory.get((session_id, scope))
        if ts is None:
            return False
        active = (time.monotonic() - ts) < self._reject_memory_ttl_seconds
        if active:
            self._reject_memory[(session_id, scope)] = time.monotonic()
        else:
            self._reject_memory.pop((session_id, scope), None)
        return active

    @staticmethod
    def _normalize_selection(
        record: dict[str, Any],
        raw_selected: str,
    ) -> tuple[str, str, bool]:
        """语义归一（ADR 2026-10-01 决策 2，respond 入口单点）：词形 → (规范选项 id, 语义, 是否命中)。

        三级收敛，任何通道（前端卡/HTTP 路由/自动化器）的应答都经此：
        1. 精确匹配创建方选项 id 或 label → 规范 id；语义取该选项声明值，
           未声明的历史卡回退 label 表，表外（LLM 自选卡）为空串（不造语义）；
        2. 历史别名（approve/approved 等事故词形）→ 语义，规范 id 取卡上首个
           同语义选项（查不到保留原词形备查）；
        3. 其余（匹配不上任何选项/别名的非空词形）→ (原词形, cancel, False)——
           调用方按取消处理并发告警事件（fail-closed，不静默吞）；
           卡上显式声明的 cancel 选项走第 1 级（matched=True），不算未知词形。

        空词形（answers 型应答/非 choice 交互）不归一，返回 ("", "", True)；
        卡面无 options（创建方未声明契约面）时无契约可违约，词形透传
        (原词形, "", True)——fail-closed 只作用于已声明选项面的卡。
        """
        if not raw_selected:
            return "", "", True
        options = (record.get("message_data") or {}).get("options") or []
        if not options:
            return raw_selected, "", True
        for opt in options:
            if not isinstance(opt, dict):
                continue
            oid = str(opt.get("id", ""))
            if raw_selected in (oid, str(opt.get("label", ""))):
                return oid, _option_semantics(opt), True
        alias_sem = _LEGACY_ALIASES.get(raw_selected)
        if alias_sem is not None:
            for opt in options:
                if isinstance(opt, dict) and _option_semantics(opt) == alias_sem:
                    return str(opt.get("id", "")), alias_sem, True
            return raw_selected, alias_sem, True
        return raw_selected, OptionSemantics.CANCEL.value, False

    @staticmethod
    def _make_response_record(
        request_id: str,
        session_id: str,
        response_type: str,
        selected_option: str | None,
        answers: list[str] | None,
        feedback: str | None,
        user_id: str | None = None,
        selected_semantics: str = "",
    ) -> dict[str, Any]:
        """构建响应记录（submit_response 与拒绝记忆自动拒绝共用同一形状）。

        selected_semantics：归一后的选项语义（ADR 2026-10-01 决策 2，只增不改）；
        空串 = 无语义契约（LLM 自选卡透传词形）或非选项型应答。
        """
        return {
            "id": str(uuid4()),
            "session_id": session_id,
            "parent_record_id": request_id,
            "type": "interaction_response",
            "status": "completed",
            "message_data": {
                "request_id": request_id,
                "response_type": response_type,
                "selected_option": selected_option,
                "selected_semantics": selected_semantics,
                "answers": answers,
                "feedback": feedback,
                "user_id": user_id,
            },
        }

    async def respond(self, request_id: str, resp_data: dict[str, Any]) -> bool:
        """处理前端交互响应，解析嵌套数据并路由到 submit_response。"""
        inner = resp_data.get("response", {})
        if not isinstance(inner, dict):
            inner = {}

        response_type = inner.get("response_type", "answered")
        selected_option = inner.get("selected_option")
        feedback = inner.get("feedback")
        answers = inner.get("answers")

        logger.info(
            "[HumanInteraction] respond() | request_id=%s | type=%s | option=%s",
            request_id,
            response_type,
            selected_option,
        )

        result = await self.submit_response(
            request_id=request_id,
            response_type=response_type,
            selected_option=selected_option,
            answers=answers,
            feedback=feedback,
        )

        logger.info(
            "[HumanInteraction] respond() result=%s | request_id=%s",
            result,
            request_id,
        )
        return result

    async def submit_response(
        self,
        request_id: str,
        response_type: str,
        selected_option: str | None = None,
        answers: list[str] | None = None,
        feedback: str | None = None,
        user_id: str | None = None,
    ) -> bool:
        """提交响应（语义归一点，ADR 2026-10-01 决策 2/7）。

        任何通道（前端卡/HTTP 便利路由/自动化器）的应答都收敛于此：
        1. response_type fail-closed：未知词形按取消处理 + 告警事件，废
           "其余=answered"宽口径；
        2. choice 记录的 selected_option 按创建方 semantics 声明归一
           （id/label/历史别名→规范 id + 语义），归一结果落响应记录；
           未知词形按取消处理 + 告警事件（不静默吞）；
        3. 拒绝记忆仅显式拒绝武装（语义=deny 或 response_type=denied）。
        """
        request_record = self._requests.get(request_id)
        if not request_record:
            logger.warning(
                "[HumanInteraction] 请求不存在 | request_id=%s | 已知 requests=%s",
                request_id,
                list(self._requests.keys())[-5:],
            )
            return False

        if request_record.get("status") != InteractionStatus.PENDING.value:
            logger.warning(
                "[HumanInteraction] 请求状态不允许响应 | request_id=%s | status=%s",
                request_id,
                request_record.get("status"),
            )
            return False

        msg_data = request_record.get("message_data") or {}
        is_choice = msg_data.get("interaction_mode") == InteractionMode.CHOICE.value
        thread_id = str(msg_data.get("thread_id") or "")

        # ── response_type fail-closed：未知值按取消 + 告警（不静默吞）──
        raw_response_type = response_type
        if response_type not in _response_types():
            await self._notify_anomaly(
                request_id,
                anomaly="unknown_response_type",
                detail=f"未知 response_type={response_type!r}，按取消处理",
                thread_id=thread_id,
            )
            response_type = ResponseType.CANCELLED.value
            if not feedback:
                feedback = f"未知响应类型 {raw_response_type!r}，已按取消处理"

        # ── 语义归一：词形（id/label/历史别名）→ 规范 id + 封闭语义 ──
        selected_semantics = ""
        raw_selected = selected_option
        if is_choice and selected_option:
            selected_option, selected_semantics, matched = self._normalize_selection(
                request_record, selected_option
            )
            if selected_semantics == OptionSemantics.CANCEL.value:
                # 未知词形（未命中任何选项/别名）：fail-closed 按取消 + 告警；
                # 声明的 cancel 选项（matched）只结算不告警。原词形留 anomaly 备查。
                if not matched:
                    await self._notify_anomaly(
                        request_id,
                        anomaly="unknown_option_word_form",
                        detail=f"未知选项词形={raw_selected!r}，按取消处理",
                        thread_id=thread_id,
                    )
                    if not feedback:
                        feedback = f"未知选项词形 {raw_selected!r}，已按取消处理"
                response_type = ResponseType.CANCELLED.value

        # BUG-14 拒绝记忆（决策 6 降格）：仅显式拒绝武装——语义=deny 的选项
        # 或 response_type=denied；超时/取消不武装。作用域 = memory_key（工具+
        # 指纹）优先，回退 title。
        explicit_deny = (
            is_choice
            and (
                response_type == ResponseType.DENIED.value
                or selected_semantics == OptionSemantics.DENY.value
            )
        )
        if explicit_deny:
            self._memorize_rejection(
                str(request_record.get("session_id") or ""),
                str(msg_data.get("memory_key") or msg_data.get("title") or ""),
            )

        now = datetime.now(UTC).isoformat()

        self._responses[request_id] = self._make_response_record(
            request_id=request_id,
            session_id=str(request_record.get("session_id") or ""),
            response_type=response_type,
            selected_option=selected_option,
            answers=answers,
            feedback=feedback,
            user_id=user_id,
            selected_semantics=selected_semantics,
        )

        request_record["status"] = InteractionStatus.COMPLETED.value
        request_record.setdefault("message_data", {})["responded_at"] = now

        # 审批非阻塞 M1（T1 决定面）：决定回写 ticket——改状态不删键（非阻塞
        # 票的决定送达 agent 后由回传面清票）。answered+选项 = approved
        # （用户点了选项即批准推进）；自由文本回复（answered 且无选项、带
        # answers/feedback）= replied（输入是回复不是批准，权限放行判定不认它）；
        # denied → denied；其余按词形如实落。
        pipeline_id = str(msg_data.get("pipeline_id") or "")
        if pipeline_id:
            free_reply = (
                response_type == ResponseType.ANSWERED.value
                and not selected_option
                and bool(answers or feedback)
            )
            ticket = self._make_ticket(request_record)
            ticket["status"] = (
                "denied"
                if response_type == ResponseType.DENIED.value
                else "replied"
                if free_reply
                else "approved"
                if response_type == ResponseType.APPROVED.value or selected_option
                else "cancelled"
            )
            ticket["decision"] = {
                "response_type": response_type,
                "selected_option": selected_option,
                "selected_semantics": selected_semantics,
                "answers": answers,
                "feedback": feedback,
                "decided_at": now,
            }
            await self._persist_ticket(pipeline_id, ticket)
            # 决定回传（RQ-APV-01 SR-03）：非阻塞票决定已落 state 后以一条消息
            # 发给该管道 agent（run 在飞时消息入队等 run 边界，空闲时直接起
            # 新一轮）；目标任务已收尾则不投递（_deliver_decision_checked）。
            # 阻塞票唤醒归 Event/挂起恢复链；「进入对话」（approved 无选项）由
            # 对话挂起等用户消息推进，均不走本通道（超时/取消不经
            # submit_response，天然不触发）。
            if not bool(msg_data.get("blocking", False)) and not (
                response_type == ResponseType.APPROVED.value and not selected_option
            ):
                await self._deliver_decision_checked(pipeline_id, ticket)

        async with self._lock:
            event_exists = request_id in self._pending_events
            if event_exists:
                logger.info(
                    "[HumanInteraction] submit_response() 准备唤醒 | request_id=%s | event_exists=%s",
                    request_id,
                    event_exists,
                )
                self._set_event_threadsafe(request_id)
            else:
                logger.warning(
                    "[HumanInteraction] Event NOT found | request_id=%s | pending_keys=%s",
                    request_id,
                    list(self._pending_events.keys())[:5],
                )
            if request_id in self._timeout_tasks:
                self._timeout_tasks[request_id].cancel()
                del self._timeout_tasks[request_id]

        # 结算广播（多端对账）：卡已被应答定局，其他前端据此下卡
        await self._notify_settled(
            request_id,
            response_type=response_type,
            selected_option=selected_option,
            selected_semantics=selected_semantics,
            session_id=str(request_record.get("session_id") or ""),
            thread_id=thread_id,
        )

        logger.info(
            "[HumanInteraction] 响应已提交 | request_id=%s | response_type=%s | semantics=%s",
            request_id,
            response_type,
            selected_semantics,
        )
        return True

    async def mark_as_viewed(self, request_id: str) -> bool:
        """标记请求为已查看，conversation 模式下触发到达通知。"""
        record = self._requests.get(request_id)
        if not record or record.get("status") != InteractionStatus.PENDING.value:
            return False

        record["status"] = InteractionStatus.VIEWED.value
        record.setdefault("message_data", {})["viewed_at"] = datetime.now(UTC).isoformat()

        async with self._lock:
            if request_id in self._pending_events:
                self._set_event_threadsafe(request_id)

        return True

    async def cancel_request(
        self,
        request_id: str,
        reason: str | None = None,
    ) -> bool:
        """取消请求。"""
        record = self._requests.get(request_id)
        if not record:
            return False

        status = record.get("status")
        if status in (
            InteractionStatus.COMPLETED.value,
            InteractionStatus.TIMEOUT.value,
            InteractionStatus.CANCELLED.value,
        ):
            return False

        record["status"] = InteractionStatus.CANCELLED.value
        # 记录取消原因：wait 终态直读路径收敛为取消时携带（反馈面可归因）
        record.setdefault("message_data", {})["cancel_reason"] = reason

        async with self._lock:
            if request_id in self._pending_events:
                self._set_event_threadsafe(request_id)
            if request_id in self._timeout_tasks:
                self._timeout_tasks[request_id].cancel()
                del self._timeout_tasks[request_id]

        if self._notifier:
            msg_data = record.get("message_data") or {}
            await self._notifier.notify_cancel(
                request_id,
                reason,
                thread_id=msg_data.get("thread_id", ""),
            )

        # 结算广播（多端对账）：卡已被取消定局
        msg_data = record.get("message_data") or {}
        await self._notify_settled(
            request_id,
            response_type=ResponseType.CANCELLED.value,
            selected_option=None,
            selected_semantics=OptionSemantics.CANCEL.value,
            session_id=str(record.get("session_id") or ""),
            thread_id=str(msg_data.get("thread_id") or ""),
        )

        logger.info(
            "[HumanInteraction] 请求已取消 | request_id=%s | reason=%s",
            request_id,
            reason,
        )
        return True

    async def auto_complete_conversation_for_pipeline(self, pipeline_id: str) -> int:
        """自动完成指定管道的 pending conversation 模式交互请求。

        当用户通过聊天框发消息时，如果引擎正阻塞在 human_interaction
        (conversation 模式) 的 wait_for_choice() 上，_run_loop 无法进入
        下一轮迭代消费 _pending_notifications。通过自动完成交互请求，
        工具返回 conversation_mode=True，管道正确挂起后立即被通知唤醒。

        仅自动完成 conversation 模式（用户发消息 = 已到达对话页面），
        不触碰 choice 模式（需要用户显式选择选项）。

        Args:
            pipeline_id: 管道 ID（对应 request 中的 session_id）

        Returns:
            被自动完成的请求数量
        """
        completed = 0
        for request_id, record in list(self._requests.items()):
            if record.get("status") != InteractionStatus.PENDING.value:
                continue
            if record.get("session_id") != pipeline_id:
                continue
            msg_data = record.get("message_data", {})
            if msg_data.get("interaction_mode") != InteractionMode.CONVERSATION.value:
                continue
            try:
                await self.submit_response(
                    request_id=request_id,
                    response_type=ResponseType.APPROVED.value,
                )
                completed += 1
                logger.info(
                    "[HumanInteraction] 自动完成 conversation 请求 | request_id=%s | pipeline_id=%s",
                    request_id,
                    pipeline_id,
                )
            except Exception as exc:
                logger.warning(
                    "[HumanInteraction] 自动完成失败 | request_id=%s | error=%s",
                    request_id,
                    exc,
                )
        return completed

    async def cancel_pending_for_thread(self, thread_id: str, reason: str = "new_message_arrived") -> int:
        """取消指定 thread 关联的所有 pending 交互请求。

        当用户通过聊天框发送新消息时，如果引擎正在等待 human_interaction 响应，
        需要取消 pending 请求以解除 _run_loop 的阻塞，让新消息能被消费。

        Args:
            thread_id: 线程/管道 ID
            reason: 取消原因

        Returns:
            被取消的请求数量
        """
        cancelled = 0
        for request_id, record in list(self._requests.items()):
            if record.get("status") != InteractionStatus.PENDING.value:
                continue
            record_thread = record.get("thread_id") or record.get("session_id") or ""
            if record_thread != thread_id:
                continue
            try:
                await self.cancel_request(request_id, reason=reason)
                cancelled += 1
                logger.info(
                    "[HumanInteraction] 取消 pending 请求（新消息到达）| request_id=%s | thread_id=%s",
                    request_id,
                    thread_id,
                )
            except Exception as exc:  # noqa: BLE001 — 单请求取消失败不阻断其余清理
                logger.debug("[HumanInteraction] 取消 pending 请求失败（继续其余清理）| request_id=%s | error=%s", request_id, exc)
        return cancelled

    async def get_request(self, request_id: str) -> dict[str, Any] | None:
        """获取请求详情。"""
        return self._requests.get(request_id)

    async def get_pending_requests(
        self,
        session_id: str | None = None,
        user_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """获取待处理请求列表。"""
        results: list[dict[str, Any]] = []
        for record in self._requests.values():
            if record.get("status") != InteractionStatus.PENDING.value:
                continue
            msg_data = record.get("message_data") or {}
            if session_id and record.get("session_id") != session_id:
                continue
            if user_id and msg_data.get("user_id") != user_id:
                continue
            results.append(record)
            if len(results) >= limit:
                break
        return results

    async def get_interaction_history(
        self,
        session_id: str,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """获取交互历史。"""
        results: list[dict[str, Any]] = []
        for record in self._requests.values():
            if record.get("session_id") == session_id:
                results.append(record)
        for resp in self._responses.values():
            if resp.get("session_id") == session_id:
                results.append(resp)
        return results[:limit]

    def set_notifier(self, notifier: IInteractionNotifier) -> None:
        """设置通知器。"""
        self._notifier = notifier

    async def _notify_settled(
        self,
        request_id: str,
        *,
        response_type: str,
        selected_option: str | None,
        selected_semantics: str,
        session_id: str,
        thread_id: str,
    ) -> None:
        """结算广播 ``approval.taken``（ADR 2026-10-01 决策 4，多端对账）。

        卡被应答/取消/超时定局时触发（fire-and-forget），其他前端连接据此
        下卡，杜绝多端重复决策。通知器缺失/失败只留日志，不阻断结算。
        """
        if self._notifier is None:
            return
        try:
            await self._notifier.notify_settled(
                request_id,
                response_type=response_type,
                selected_option=selected_option,
                selected_semantics=selected_semantics,
                session_id=session_id,
                thread_id=thread_id,
            )
        except Exception as exc:  # noqa: BLE001 — 广播是增强能力，失败不阻断结算
            logger.warning(
                "[HumanInteraction] approval.taken 广播失败 | request_id=%s | error=%s",
                request_id,
                exc,
            )

    async def _notify_anomaly(
        self,
        request_id: str,
        *,
        anomaly: str,
        detail: str,
        thread_id: str = "",
    ) -> None:
        """归一/校验异常告警事件 ``interaction_anomaly``（fail-closed 可观测面）。

        未知词形、未知 response_type 等契约违约在此显式发声（warning 日志 +
        前端事件双通道），服务 24h 观测的采集点（归一命中率/未知词形告警）。
        """
        logger.warning(
            "[HumanInteraction] 交互应答异常 | request_id=%s | anomaly=%s | %s",
            request_id,
            anomaly,
            detail,
        )
        if self._notifier is None:
            return
        try:
            await self._notifier.notify_anomaly(
                request_id, anomaly=anomaly, detail=detail, thread_id=thread_id
            )
        except Exception as exc:  # noqa: BLE001 — 告警通道失败不阻断主流程
            logger.warning(
                "[HumanInteraction] interaction_anomaly 推送失败 | request_id=%s | error=%s",
                request_id,
                exc,
            )

    def _make_request_record(
        self,
        request_id: str,
        session_id: str,
        mode: InteractionMode,
        title: str,
        description: str,
        thread_id: str,
        tab_id: str,
        user_id: str | None,
        agent_id: str | None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """构建请求记录字典。"""
        message_data: dict[str, Any] = {
            "interaction_mode": mode.value,
            "title": title,
            "description": description,
            "thread_id": thread_id,
            "tab_id": tab_id,
            "user_id": user_id,
            "agent_id": agent_id,
            "viewed_at": None,
        }
        if extra:
            message_data.update(extra)

        return {
            "id": request_id,
            "session_id": session_id,
            "type": "interaction_request",
            "status": InteractionStatus.PENDING.value,
            # created_at：前端审批卡倒计时起点（BUG-14 有界等待可见化）
            "created_at": datetime.now(UTC).isoformat(),
            "message_data": message_data,
        }

    def _setup_timeout(self, request_id: str, timeout_seconds: float, thread_id: str = ""):
        """设置超时任务（F-HI-1：短超时按时收敛 + 任务结束自清理）。

        两种时间尺度：
        - 长超时（timeout >= remind）：``sleep(timeout - remind)`` → 提醒 →
          ``sleep(remind)`` → 超时处理；
        - 短超时（timeout < remind）：**不提醒**，直接 ``sleep(timeout)`` →
          超时处理（短超时按时收敛，不误发"即将超时"提醒）。
        """
        short_timeout = timeout_seconds < self._remind_before_seconds

        async def timeout_handler():
            try:
                if short_timeout:
                    await asyncio.sleep(timeout_seconds)
                    await self._handle_timeout(request_id)
                    return

                await asyncio.sleep(timeout_seconds - self._remind_before_seconds)

                record = self._requests.get(request_id)
                if record and record.get("status") == InteractionStatus.PENDING.value:
                    if self._notifier:
                        msg_data = record.get("message_data") or {}
                        await self._notifier.notify_timeout_reminder(
                            request_id,
                            self._remind_before_seconds,
                            thread_id,
                            title=msg_data.get("title", ""),
                            mode=msg_data.get("interaction_mode", "choice"),
                            options=msg_data.get("options"),
                        )

                    record.setdefault("message_data", {})["timeout_reminded"] = True

                await asyncio.sleep(self._remind_before_seconds)

                await self._handle_timeout(request_id)

            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.error("[HumanInteraction] 超时处理失败 | error=%s", e)
            finally:
                # 任务结束（正常/取消/异常）都从登记表移除，防悬挂登记
                if self._timeout_tasks.get(request_id) is asyncio.current_task():
                    self._timeout_tasks.pop(request_id, None)

        task = asyncio.create_task(timeout_handler())
        self._timeout_tasks[request_id] = task

    def _cancel_timeout_task(self, request_id: str) -> None:
        """取消并移除请求的后台超时任务（wait_for_choice 超时/完成时调用）。

        审批闭环要求超时"一锤定音"：wait_for_choice 已抛超时后，后台任务若仍
        存活，会悬挂到 +remind 秒才醒来，期间占着事件循环且可能重复触发通知。
        """
        task = self._timeout_tasks.get(request_id)
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        self._timeout_tasks.pop(request_id, None)

    async def _handle_timeout(self, request_id: str):
        """处理超时（幂等：非 PENDING 状态不再处理/通知）。

        幂等守卫：wait_for_choice 超时与后台 timeout_handler 会在同一时刻竞争
        进入本方法（审批闭环最常见的竞态窗口）。状态检查与置位之间无 await 间隙
        （仅同步代码），先到者把 status 置 TIMEOUT 并通知，后到者直接返回——
        notify_timeout 恰好只触发一次。

        拒绝记忆降格（ADR 2026-10-01 决策 6）：超时 ≠ 用户拒绝，不武装拒绝记忆
        ——武装会把"没来得及点批准"放大成"重试不弹卡直接拒"，卡死审批闭环。
        调用方（wait_for_choice 侧）超时按拒绝
        裁决的语义不变——降格只作用于跨请求的记忆面。
        """
        record = self._requests.get(request_id)
        thread_id = ""
        if record:
            msg_data = record.get("message_data") or {}
            thread_id = msg_data.get("thread_id", "")
            if record.get("status") != InteractionStatus.PENDING.value:
                return  # 幂等：已被响应/取消/已超时处理
            record["status"] = InteractionStatus.TIMEOUT.value
            # 审批非阻塞 M1（G5）：超时 → ticket expired（封闭枚举无
            # timeout→approved 分支）；decision 记 timeout 词形供 fold 注入。
            ticket_pipeline = str((record.get("message_data") or {}).get("pipeline_id") or "")
            if ticket_pipeline:
                ticket = self._make_ticket(record)
                ticket["status"] = "expired"
                ticket["decision"] = {
                    "response_type": ResponseType.TIMEOUT.value,
                    "decided_at": datetime.now(UTC).isoformat(),
                }
                await self._persist_ticket(ticket_pipeline, ticket)

        async with self._lock:
            if request_id in self._pending_events:
                self._set_event_threadsafe(request_id)

        if self._notifier:
            await self._notifier.notify_timeout(request_id, thread_id=thread_id)

        # 结算广播（多端对账）：卡已被超时定局
        await self._notify_settled(
            request_id,
            response_type=ResponseType.TIMEOUT.value,
            selected_option=None,
            selected_semantics="",
            session_id=str((record or {}).get("session_id") or ""),
            thread_id=thread_id,
        )

        logger.info("[HumanInteraction] 请求超时 | request_id=%s", request_id)


_service_instance: HumanInteractionService | None = None


def get_human_interaction_service() -> HumanInteractionService:
    """获取服务单例。"""
    global _service_instance  # noqa: PLW0603
    if _service_instance is None:
        _service_instance = HumanInteractionService()
    return _service_instance


def set_human_interaction_service(service: HumanInteractionService) -> None:
    """设置服务单例。"""
    global _service_instance  # noqa: PLW0603
    _service_instance = service


def reset_human_interaction_service() -> None:
    """重置服务单例（用于测试）。"""
    global _service_instance  # noqa: PLW0603
    _service_instance = None
