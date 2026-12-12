#!/usr/bin/env python3
"""审批系统 MCP 服务端（v0.2 审批闭环版）。

职责收窄为"管道挂起/恢复 + 审批语义"——交互请求的创建、前端通知、
用户响应等待统一委托给 human-interaction capability（交互工具插件）。
approval 不自建 request 结构；仅在创建审批后发一条 ``approval.created``
事件（fire-and-forget），驱动前端全屏审批浮层（SchemaFullscreenHost）。

能力依赖（由内核 initialize 注入）：
- human-interaction: create（统一交互入口）/wait_for_choice——交互请求全权委托
- pipeline-executor: suspend/resume——挂起/恢复管道（approval 独有职责）
- event-bus: emit approval.created——通知前端全屏审批浮层
- logger: 结构化日志

HTTP 面（interaction 域 7 端点）：
- 源 routes_missing.py interaction_router 的端点在本插件 http.handle 的
  /ext/approval_service/interaction/**，经 human-interaction capability 桥
  （manifest provides 声明的命名空间路由）直达 human sidecar 真实单例的
  interaction.get_pending / interaction.respond / interaction.cancel。
- 鉴权：http_endpoints 声明 auth=user（声明性；内核 dispatcher 鉴权面与
  其余插件一致）。

闭环：
    创建审批 → human-interaction.create（统一交互入口）+ pipeline-executor.suspend（挂起）
    → 用户选择 → human-interaction.wait_for_choice 返回
    → pipeline-executor.resume（恢复管道）

超时语义（F-APPROVAL-1 + X3-F1 管道回收环）：审批等待超时/异常 = **拒绝**——
记录拒绝状态并回收挂起簿记（resume 携带拒绝裁决，绝不"超时即恢复放行"），
任务侧得到终态/可继续信号。默认超时调大（24h=86400s）且可配置。

[来源: docs/tasks/task_10_system_plugins.md AC-09-2; v0.2 审批闭环]
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import UTC, datetime
from typing import Any

from agentos_plugin_sdk import (
    AgentOSPlugin,
    DbReadQueryError as _DbReadQueryError,
    db_read_query as _db_read_query,
)
from agentos_plugin_sdk.approval_contract import OptionSemantics, derive_blocking, is_valid_semantics
from agentos_plugin_sdk.bootstrap import bootstrap_plugin

bootstrap_plugin(__file__)  # plugins/shared 根（http_json）入 sys.path

# http.handle 响应封装走公共实现（plugins/shared/http_json.py），调用点零改名。
from _root_api import (  # noqa: E402
    decode_body as _decode_body,
    json_response as _json_response,
    ok as _ok,
)

logger = logging.getLogger(__name__)
plugin = AgentOSPlugin("approval_service")

# 审批挂起句柄：approval_id → {suspend_handle, run_id, created_at}
# 仅存恢复管道所需的最小信息（交互状态由 human-interaction 插件管）。
_suspended: dict[str, dict[str, Any]] = {}

# 审批归属：request_id → {"tenant": 归属租户, "user": 创建者用户}
# 创建时记录（tenant = 创建者 user_id——一用户一租户下 user_id 即归属租户，
# 经租户谓词内 run_id state 锚验证 [来源: ADR 2026-09-18-runs-retire-state-
# truth-model]；user 取 param_inject 注入的创建者用户），approve/deny 时与
# 内核注入的请求身份头比对——他租户或同租户非创建者非 admin 一律 403。
# 等待窗口结束（wait 收敛）即清除。
_ownership: dict[str, dict[str, str]] = {}

# 内核在 /ext 已认证分发时注入的身份头（agentos-api http_dispatcher），
# 插件侧归属校验只信这组头，不自行解析 token（HMAC 密钥不出内核）。
_TENANT_HEADER = "x-agentos-tenant"
_USER_HEADER = "x-agentos-user"
_ROLE_HEADER = "x-agentos-role"


def _header_value(headers: dict[str, str] | None, name: str) -> str:
    """取入站请求头值（内核 header key 已小写，大小写防御）。"""
    for k, v in (headers or {}).items():
        if isinstance(k, str) and k.lower() == name and v:
            return v
    return ""


async def _lookup_run_tenant(run_id: str, tenant_id: str, authorization: str = "") -> str:
    """按 (run_id, 租户) 反查 state 运行簿记键，验证归属并返回归属租户。

    租户谓词必带（一用户一租户：归属租户 = 创建者 user_id，param_inject
    服务端权威注入，LLM 不可伪造）；库不可用 / 租户缺失 / run 不在该租户
    → 空串（不可归因，approve/deny 侧按 admin-only 收口）。
    """
    row = await _query_run_anchor(run_id, tenant_id, authorization)
    return str(row[1]) if row else ""


# 审批卡来源展示所需的状态标量键（run 归属管道行内直取）。
_ORIGIN_STATE_KEYS = ("session_id", "agent.id", "agent_level", "context.agent_name")


async def _query_state_rows(
    sql: str,
    params: dict[str, Any],
    tenant_id: str,
    log_ctx: str,
    authorization: str = "",
) -> list[tuple[Any, ...]] | None:
    """内核库契约只读查询单点：pipeline_state 租户档数据面（db-read 契约服务，
    C2 刀2）+ 自由只读 SELECT——租户收窄由契约层内建（内核复权后按身份租户
    包装，本插件传不了也无需传租户值——F8 租户谓词已由契约承载，SELECT 投影
    真实租户列即可）；契约失败（含无凭证 401/档位拒绝 403/库缺失 503）返回
    None（调用方按缺省降级，不阻塞审批主链路）。"""
    try:
        rows = await _db_read_query(plugin, "pipeline_state", sql, params, authorization)
    except _DbReadQueryError as exc:
        logger.warning("[approval] state 查询失败 | %s | err=%s", log_ctx, exc)
        return None
    return [tuple(r) for r in rows]


async def _query_run_anchor(run_id: str, tenant_id: str, authorization: str = "") -> tuple[Any, ...] | None:
    """按 (run_id, tenant_id) 反查归属管道行（pipeline_id, tenant_id）。

    租户收窄由 db-read 契约在 pipeline_state 数据面内建（身份经 authorization
    原头由内核复权，调用方不可指派收窄值——F8：一用户一租户，归属租户 =
    创建者 user_id，param_inject 服务端权威注入，LLM 不可伪造）；tenant_id
    形参保留为 fail-closed 闸（缺失即不查询）。库不可用 / 租户缺失 / run 不
    在身份租户返回 None。
    """
    if not run_id or not tenant_id:
        return None
    # runs 表退役（ADR 2026-09-18）：run_id 是 state 标量键，反查归属管道
    rows = await _query_state_rows(
        "SELECT pipeline_id, tenant_id FROM pipeline_state WHERE field_key = 'run_id' AND value = :run_id",
        {"run_id": run_id},
        tenant_id,
        f"run_id={run_id} tenant={tenant_id}",
        authorization,
    )
    if not rows:
        return None
    return rows[0]


async def _lookup_run_origin(run_id: str, tenant_id: str, authorization: str = "") -> dict[str, str]:
    """按 (run_id, tenant_id) 反查管道来源上下文（审批卡来源展示数据面）。

    锚查询与来源键查询同走 pipeline_state 数据面（租户收窄契约内建、租户值
    经身份链注入）。返回 {pipeline_id, thread_id, agent_id, agent_level,
    agent_name}，缺项为空串（前端按缺省不显示该段）。库不可用/反查失败全空
    ——不阻塞审批主链路。
    """
    origin: dict[str, str] = dict.fromkeys(("pipeline_id", "thread_id", "agent_id", "agent_level", "agent_name"), "")
    row = await _query_run_anchor(run_id, tenant_id, authorization)
    if row is None:
        return origin
    pipeline_id, _tenant = str(row[0]), str(row[1])
    origin["pipeline_id"] = pipeline_id
    if not pipeline_id:
        return origin
    # 键集为常量白名单，占位 k0..k3 与 IN 子句一一对应
    params: dict[str, Any] = {"pipeline_id": pipeline_id}
    params.update({f"k{i}": key for i, key in enumerate(_ORIGIN_STATE_KEYS)})
    rows = await _query_state_rows(
        "SELECT field_key, tenant_id, value FROM pipeline_state"
        " WHERE pipeline_id = :pipeline_id"
        " AND field_key IN (:k0, :k1, :k2, :k3)",
        params,
        tenant_id,
        f"pipeline_id={pipeline_id} tenant={tenant_id}",
        authorization,
    )
    if rows is None:
        return origin
    for field_key, _row_tenant, value in rows:
        if field_key == "session_id":
            origin["thread_id"] = str(value or "")
        elif field_key == "agent.id":
            origin["agent_id"] = str(value or "")
        elif field_key == "agent_level":
            origin["agent_level"] = str(value or "")
        elif field_key == "context.agent_name":
            origin["agent_name"] = str(value or "")
    return origin


async def _record_ownership(request_id: str, run_id: str, user_id: str | None, authorization: str = "") -> None:
    """创建审批时记录归属：tenant = 创建者 user_id（一用户一租户），经租户内
    run_id 锚验证；user 取注入的创建者。"""
    _ownership[request_id] = {
        "tenant": await _lookup_run_tenant(run_id or "", user_id or "", authorization),
        "user": user_id or "",
    }


def _record_owner(request: dict[str, Any]) -> dict[str, str]:
    """从 human 侧请求记录归因归属：优先 _ownership（审批创建时记录），
    回退记录内创建者 user_id（一用户一租户：user_id 即归属租户）。"""
    rid = str(request.get("id") or request.get("request_id") or "")
    owner = _ownership.get(rid)
    if owner and owner.get("tenant"):
        return dict(owner)
    msg_data = request.get("message_data") or {}
    uid = str(msg_data.get("user_id") or "")
    if uid:
        return {"tenant": uid, "user": uid}
    return {"tenant": "", "user": ""}


async def _resolve_owner(service: Any, request_id: str) -> dict[str, str]:
    """归属解析：_ownership 优先，缺失时取 human 侧请求记录归因。

    human 统一交互入口（interaction.create）直建的交互（security_check/triggers_ext/LLM 工具）
    不经审批创建链路，_ownership 无记录——创建者 user_id 由创建方服务端
    注入记录（param_inject/state，LLM 不可伪造），归属校验据此放行本人。
    记录也取不到（请求已收敛/服务降级）→ 不可归因，决策面按 admin-only 收口。
    """
    owner = _ownership.get(request_id)
    if owner and owner.get("tenant"):
        return dict(owner)
    if service is not None:
        try:
            record = await service.get_request(request_id)
        except Exception:  # noqa: BLE001 —— 归因失败按不可归因处理
            record = None
        if isinstance(record, dict):
            return _record_owner(record)
    return {"tenant": "", "user": ""}


async def _ownership_denied(
    service: Any,
    request_id: str,
    headers: dict[str, str] | None,
) -> dict[str, Any] | None:
    """交互面守卫一步化：非 admin 先做记录归因回退再校验，admin 免归因直判。

    归因探测（get_request）是一次 human 侧能力往返，admin 无论归属与否都
    放行，省一次往返；记录归因仅供创建者本人的请求过闸。
    """
    fallback = None
    if _header_value(headers, _ROLE_HEADER) != "admin":
        fallback = await _resolve_owner(service, request_id)
    return _decision_denied(headers, request_id, fallback_owner=fallback)


def _decision_denied(
    headers: dict[str, str] | None,
    request_id: str,
    fallback_owner: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """交互面归属校验：放行返回 None，拒绝返回 403 响应（fail-closed）。

    适用于全部决策/响应类端点（approve/deny/response/cancel/viewed/detail）——
    它们与 approve/deny 走同一决策面，等权路径不得绕过守卫。

    规则：
    - 请求缺 X-AgentOS-Tenant 身份头（非内核已认证分发）→ 拒绝；
    - 归属租户已知：同租户且（创建者本人或 admin 角色方可决策；
    - 归属不可归因（无 run 锚/无记录/查询失败）：仅 admin 可决策（运维可恢复，
      避免审批永久卡死）。
    """
    requester_tenant = _header_value(headers, _TENANT_HEADER)
    if not requester_tenant:
        logger.warning("[approval] 决策请求缺租户身份头，拒绝 | request_id=%s", request_id)
        return _ok(_json_response({"detail": "缺少租户身份，拒绝决策"}, 403))
    owner = _ownership.get(request_id)
    if not (owner and owner.get("tenant")) and fallback_owner:
        owner = fallback_owner
    owner_tenant = owner.get("tenant", "") if owner else ""
    owner_user = owner.get("user", "") if owner else ""
    attributed = bool(owner_tenant)
    requester_user = _header_value(headers, _USER_HEADER)
    requester_role = _header_value(headers, _ROLE_HEADER)
    # admin：同租户放行；归属不可归因（无 run 锚/查询失败）时放行——
    # 运维可恢复，避免审批永久卡死。
    if requester_role == "admin" and (not attributed or requester_tenant == owner_tenant):
        return None
    if not attributed:
        return _ok(_json_response({"detail": "审批归属不可归因，仅 admin 可决策"}, 403))
    # 同租户且（创建者本人或 admin）：创建者未知（创建链路无 user_id）时
    # 同租户放行——一用户一租户模型下同租户即归属人。
    if requester_tenant == owner_tenant and (
        not owner_user or requester_user == owner_user or requester_role == "admin"
    ):
        return None
    logger.warning(
        "[approval] 决策越权拒绝 | request_id=%s | requester_tenant=%s | owner_tenant=%s",
        request_id,
        requester_tenant,
        owner_tenant,
    )
    return _ok(_json_response({"detail": "无权决策该审批"}, 403))


# 审批终态决断：request_id → {approved: bool, reason: str, ts: float}
# create_choice 的 wait 路径（超时/异常/正常）收敛后在此记录终态，
# 供后续 submit/查询返回明确结果（杜绝"超时后 submit 又尝试恢复"的歧义）。
_decisions: dict[str, dict[str, Any]] = {}

# 硬上限：异常灌写下兜底逐出最旧（TTL 之外的第二道界）。
_DECISIONS_MAX_ENTRIES = 4096


def _record_decision(request_id: str, decision: dict[str, Any]) -> None:
    """记录终态决策并顺带淘汰过期条目（S14：长驻 sidecar 内无界增长治理）。

    决策条目只服务"wait 收敛后 submit 重读终态"的短窗口，永不淘汰即
    随历史请求线性泄漏。每次写入做一次 TTL 清扫（条目量小，代价可忽略），
    清扫后仍超硬上限则按 ts 逐出最旧。
    """
    now = time.time()
    expired = [k for k, v in _decisions.items() if now - v.get("ts", 0) > _DECISIONS_TTL_SECONDS]
    for k in expired:
        _decisions.pop(k, None)
    while len(_decisions) >= _DECISIONS_MAX_ENTRIES:
        # 上限为正常量（4096），循环条件保证字典非空，min 必有值
        oldest = min(_decisions.items(), key=lambda kv: kv[1].get("ts", 0))
        _decisions.pop(oldest[0], None)
    entry = dict(decision)
    entry["ts"] = now
    _decisions[request_id] = entry


def _read_default_timeout() -> float:
    """读取默认审批超时（秒），可经 ``APPROVAL_DEFAULT_TIMEOUT_SECONDS`` 覆盖。

    产品决策（F-APPROVAL-1）：默认超时从 300s 调大为 24h=86400s，
    避免长审批被误判超时；非法/非正值的配置回退到 86400s。
    """
    raw = os.environ.get("APPROVAL_DEFAULT_TIMEOUT_SECONDS", "")
    try:
        val = float(raw) if raw else 86400.0
    except (TypeError, ValueError):
        return 86400.0
    return val if val > 0 else 86400.0


DEFAULT_TIMEOUT_SECONDS: float = _read_default_timeout()

# 终态决策重读窗口（秒）：等待窗口内 submit 必可重读终态；窗口外提交返回
# "无挂起审批"本就是正确语义。TTL = 2×默认审批超时（含配置放大量）。
_DECISIONS_TTL_SECONDS = max(86400.0, DEFAULT_TIMEOUT_SECONDS) * 2


def _get_cap(name: str) -> Any | None:
    """获取 capability handle，未注入返回 None。"""
    try:
        return plugin.get_capability(name)
    except KeyError:
        return None


async def _emit_approval_created(
    request_id: str,
    title: str,
    options: list[str],
    run_id: str | None = None,
    origin: dict[str, str] | None = None,
    choice_options: list[dict[str, str]] | None = None,
) -> None:
    """通知前端审批已创建（fire-and-forget，失败不影响审批主链路）。

    前端 SchemaFullscreenHost 订阅 ``approval.created`` 事件（ui_schema 声明
    ``trigger: "on_event:approval.created"`` + ``space: "fullscreen"``），
    据此打开全屏审批浮层。payload 与前端 ApprovalCreatedPayload 对齐；
    ``origin``（_lookup_run_origin 反查）携带来源五元组——审批卡必须可见
    发起 agent/会话/管道/时间，缺项省略键。
    ``options``（label 串）维持旧形状只增不改；``choice_options`` 为结构化
    选项（id/label/semantics，ADR 2026-10-01 决策 4）——前端提交选项 id 的
    契约数据源，缺省回退旧 options（id=索引为旧 _build_options 的既定形状）。
    """
    bus = _get_cap("event-bus")
    if bus is None:
        logger.warning("[approval] event-bus not injected; skip approval.created")
        return
    payload: dict[str, Any] = {
        "request_id": request_id,
        "title": title,
        "options": options,
        "mode": "choice",
        "run_id": run_id or "",
        "created_at": datetime.now(UTC).isoformat(),
        # M2a 审查 MF-1：分类/阻塞随事件下发（前端徽标/计数/排序数据面）。
        # 本 emit 仅决策审批挂起路径（approval.create_choice 工具），category 恒 decision；
        # blocking 单点派生（统一交互入口 2026-12-01，SDK derive_blocking）：
        # 决策=非阻塞队列，「须当场处理」只在权限行出现；权限审批不经此事件
        # （走 inbox 对账 + approval_inbox_changed）。
        "category": "decision",
        "blocking": derive_blocking("decision"),
    }
    if choice_options:
        payload["choice_options"] = choice_options
    for key in ("pipeline_id", "thread_id", "agent_id", "agent_level", "agent_name"):
        val = (origin or {}).get(key, "")
        if val:
            payload[key] = val
    try:
        await bus.notify(
            "emit",
            {
                "event": "approval.created",
                "payload": payload,
                "thread_id": payload.get("thread_id") or run_id or "",
            },
        )
    except Exception:
        logger.exception("[approval] emit approval.created failed")


async def _emit_settlement_event(
    event: str,
    request_id: str,
    run_id: str | None = None,
    summary: dict[str, Any] | None = None,
) -> None:
    """广播审批结算类事件（fire-and-forget，失败不影响主链路）。

    payload 携带 request_id + 结算摘要；路由键与 approval.created 同构：
    thread_id 空时回落 run 会话坐标，供内核 thread scope 扇出该 user 全部
    前端连接。事件名经内核兜底透传直达前端，前端不识别亦无害（只增安全）。
    """
    bus = _get_cap("event-bus")
    if bus is None:
        logger.warning("[approval] event-bus not injected; skip %s", event)
        return
    payload: dict[str, Any] = {"request_id": request_id}
    for key, val in (summary or {}).items():
        if val is not None:
            payload[key] = val
    try:
        await bus.notify(
            "emit",
            {
                "event": event,
                "payload": payload,
                "thread_id": (summary or {}).get("thread_id") or run_id or "",
            },
        )
    except Exception:
        logger.exception("[approval] emit %s failed", event)


async def _emit_approval_taken(
    request_id: str,
    run_id: str | None = None,
    summary: dict[str, Any] | None = None,
) -> None:
    """通知前端审批已结算（多前端并发应答对账）。

    前端 useInteractionHandler 订阅 ``approval.taken``：收到后按 request_id
    清除本地 pending 交互并提示"已在别处处理"（ADR 2026-10-01 多前端连接
    决策 5）。
    """
    await _emit_settlement_event("approval.taken", request_id, run_id, summary)


async def _emit_approval_failed(
    request_id: str,
    run_id: str | None = None,
    summary: dict[str, Any] | None = None,
) -> None:
    """通知前端审批失败（管道挂起失败即决断，不再等待用户选择）。"""
    await _emit_settlement_event("approval.failed", request_id, run_id, summary)


async def _suspend_pipeline(run_id: str, approval_id: str) -> dict[str, Any]:
    """通过 pipeline-executor 挂起管道，结果显式二值。

    成功 ``{"ok": True, "handle": {run_id, branch_id, seq}}``；三种失败
    （capability 未注入 / 调用异常 / 非 dict 返回）统一 ``{"ok": False,
    "error": str}``——管道未真正挂起时调用方不得静默进入等待窗口。
    """
    pipeline = _get_cap("pipeline-executor")
    if pipeline is None:
        logger.warning("[approval] pipeline-executor not injected; suspend failed | id=%s", approval_id)
        return {"ok": False, "error": "pipeline-executor capability not injected"}
    try:
        result = await pipeline.call("suspend", {"run_id": run_id, "approval_id": approval_id})
    except Exception as exc:
        logger.warning("[approval] suspend failed | id=%s | err=%s", approval_id, exc)
        return {"ok": False, "error": str(exc)}
    if not isinstance(result, dict):
        logger.warning("[approval] suspend non-dict result | id=%s | result=%r", approval_id, result)
        return {"ok": False, "error": f"suspend returned non-dict result: {result!r}"}
    return {
        "ok": True,
        "handle": {
            "run_id": result.get("run_id", run_id),
            "branch_id": result.get("branch_id"),
            "seq": result.get("seq"),
        },
    }


async def _resume_pipeline(handle: dict[str, Any], approval_id: str, result: Any) -> bool:
    """通过 pipeline-executor 恢复管道。"""
    pipeline = _get_cap("pipeline-executor")
    if pipeline is None:
        logger.warning("[approval] pipeline-executor not injected; cannot resume | id=%s", approval_id)
        return False
    params: dict[str, Any] = {"approval_id": approval_id, "result": result}
    for key in ("run_id", "branch_id", "seq"):
        val = handle.get(key)
        if val is not None:
            params[key] = val
    try:
        await pipeline.call("resume", params)
        return True
    except Exception as exc:
        logger.warning("[approval] resume failed | id=%s | err=%s", approval_id, exc)
        return False


def _build_options(
    label_list: list[str],
    semantics_list: list[str] | None = None,
) -> list[dict[str, str]]:
    """把字符串选项列表转成 human-interaction 的 [{id, label}] 格式。

    semantics_list（ADR 2026-10-01 决策 2/3，按索引对齐，只增）：创建方声明的
    选项语义（封闭枚举成员）——approve/deny 便利路由据此查 id 提交，路由不再
    自造词形。未声明/非法值的选项退化为无语义（路由对其 fail-closed）。
    """
    out: list[dict[str, str]] = []
    for i, label in enumerate(label_list):
        entry: dict[str, str] = {"id": str(i), "label": label}
        if semantics_list and i < len(semantics_list) and is_valid_semantics(semantics_list[i]):
            entry["semantics"] = semantics_list[i]
        out.append(entry)
    return out


def _classify_reject(wait_res: dict[str, Any]) -> str:
    """从 human-interaction 的 error 返回推断拒绝原因。

    capability 层把 service 抛出的 InteractionTimeoutError/CancelledError/
    DeniedError 统一收敛为 ``{"error": ..., "error_code": ...}``：
    - INTERACTION_TIMEOUT → "timeout"
    - INTERACTION_CANCELLED → "cancelled"
    - 其余（含 denied / 异常）→ "rejected"
    """
    code = wait_res.get("error_code")
    if code == "INTERACTION_TIMEOUT":
        return "timeout"
    if code == "INTERACTION_CANCELLED":
        return "cancelled"
    return "rejected"


# ── 工具：create_choice（转调 human-interaction） ──────────────────


@plugin.tool(
    name="approval.create_choice",
    schema={
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "options": {"type": "array", "items": {"type": "string"}},
            "option_semantics": {
                "type": "array",
                "items": {"type": "string"},
                "description": "各选项的语义声明（封闭枚举，按索引对齐 options；"
                "声明后 /approve 便利路由才能按 approve_once 语义代批）",
            },
            "run_id": {"type": "string", "description": "管道运行 ID（用于挂起管道）"},
            "user_id": {
                "type": "string",
                "description": "创建者用户（param_inject 服务端权威注入，LLM 无需填写）",
            },
            "timeout": {
                "type": "number",
                "default": DEFAULT_TIMEOUT_SECONDS,
                "description": "审批等待超时（秒）；超时 = 拒绝（管道按拒绝结算，不视为批准）。"
                "默认 24h，可经 APPROVAL_DEFAULT_TIMEOUT_SECONDS 覆盖",
            },
        },
        "required": ["title", "options"],
    },
    description="Create a choice-mode approval（委托 human-interaction 弹窗 + 挂起管道）",
)
async def create_choice(
    title: str,
    options: list[str],
    option_semantics: list[str] | None = None,
    run_id: str | None = None,
    user_id: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """创建选择审批——交互委托 human-interaction，approval 只管管道挂起/恢复。

    超时语义（F-APPROVAL-1 + X3-F1 管道回收环）：审批等待超时/异常 = **拒绝**——
    记录拒绝状态（``_decisions``）并回收挂起簿记（resume 携带拒绝裁决，
    绝不"超时即恢复放行"）；回收失败仅留痕，不重武装 submit 重试面。
    无论正常/超时/异常，挂起句柄都在 finally 清理，杜绝句柄泄漏导致管道挂死。

    归属：创建时记录 (tenant, creator)——tenant = 创建者 user_id（一用户一租户
    下 user_id 即归属租户，param_inject 服务端权威注入），经租户谓词内 run_id
    state 锚验证（ADR 2026-09-18）；creator 取 param_inject 注入的 user_id；
    approve/deny HTTP 端点据此做同租户 +（创建者本人或 admin）校验。等待窗口
    收敛即清除记录。

    恢复失败语义：resume 调用失败时管道仍挂起，返回 ``resume_failed``
    并保持挂起记录（不落 approved 决策），可经 approval.submit 重试。

    挂起失败语义：suspend 失败（capability 未注入/调用异常/非 dict 返回）
    同样显式失败——管道未真正挂起，进等待窗口 = 假审批面。落
    suspend_failed 拒绝终态、广播 ``approval.failed``、返回 ``{"error":
    "suspend_failed: ...", ...}``（工具失败面，管道感知）。run_id 缺省
    （纯交互）不触碰挂起面，行为不变。
    """
    hi = _get_cap("human-interaction")
    if hi is None:
        return {"error": "human-interaction capability not injected"}

    # 来源上下文先行反查：审批卡必须可见发起 agent/会话/管道（归属租户 =
    # 创建者 user_id，租户内 run 反查管道 state 权威值；反查失败全空，卡片
    # 按缺省省略来源段，不阻塞审批主链路）。本服务在管道步上下文执行（无
    # 入站 HTTP 头），db-read 身份链无凭证即 401 → 反查降级全空（既有
    # "不可归因 → admin-only 收口" 降级，authorization 形参留给未来带凭证
    # 的调用上下文）。
    origin = await _lookup_run_origin(run_id or "", user_id or "")
    built_options = _build_options(options, option_semantics)

    # 第一步：经 human-interaction 创建交互请求（thread_id 维持 run 会话坐标
    # 不变——交互响应路由与挂起唤醒依赖它；真实会话线程仅供来源展示，走
    # _emit_approval_created 的 payload.thread_id）。user_id 随单透传：本服务
    # 在管道步上下文执行（无入站 HTTP 头，db-read 身份链无凭证），创建者归属
    # 由 human 侧记录承载（_resolve_owner 的记录归因回退按 msg_data.user_id
    # 归因——param_inject 服务端注入，LLM 不可伪造），run 锚反查降级不丢归属。
    session_id = run_id or "approval"
    create_res = await hi.call(
        "create",
        {
            "session_id": session_id,
            "thread_id": session_id,
            "tab_id": session_id,
            "title": title,
            "description": "",
            "options": built_options,
            "timeout_seconds": int(timeout),
            # 审批非阻塞 M1：category 由发起方显式传（设计 §四），决策审批恒 decision
            "category": "decision",
            "agent_id": origin.get("agent_id", ""),
            "agent_level": origin.get("agent_level", ""),
            "pipeline_id": origin.get("pipeline_id", ""),
            "agent_name": origin.get("agent_name", ""),
            "user_id": user_id or "",
        },
    )
    if not isinstance(create_res, dict) or create_res.get("error"):
        return {"error": f"interaction.create failed: {create_res}"}
    request_id = create_res.get("request_id", "")

    # 归属记录先行于等待窗口：approve/deny 在 wait 期间到达，需据此校验
    # （窗口收敛后随 _suspended 一并清除）。
    await _record_ownership(request_id, run_id or "", user_id)

    # 通知前端全屏审批浮层（SchemaFullscreenHost）；fire-and-forget，失败不阻塞。
    await _emit_approval_created(
        request_id=request_id,
        title=title,
        options=options,
        run_id=run_id,
        origin=origin,
        choice_options=built_options,
    )

    # 第二步：挂起管道（approval 独有职责）。挂起失败显式失败：管道未真正
    # 挂起就进等待窗口 = 用户批了也无法恢复的假审批面——不写 _suspended、
    # 不进 wait_for_choice，落 suspend_failed 拒绝终态、广播 approval.failed，
    # 返回工具失败面让管道感知。
    suspend_handle: dict[str, Any] | None = None
    if run_id:
        suspend_res = await _suspend_pipeline(run_id, request_id)
        if not suspend_res["ok"]:
            reason = f"suspend_failed: {suspend_res['error']}"
            _record_decision(request_id, {"approved": False, "reason": "suspend_failed", "resumed": False})
            _ownership.pop(request_id, None)
            await _emit_approval_failed(request_id, run_id, {"status": "suspend_failed", "reason": reason})
            logger.warning(
                "[approval] suspend failed; approval failed | id=%s | err=%s", request_id, suspend_res["error"]
            )
            return {
                "error": reason,
                "request_id": request_id,
                "status": "suspend_failed",
                "resumed": False,
            }
        suspend_handle = suspend_res["handle"]
        _suspended[request_id] = {
            "suspend_handle": suspend_handle,
            "run_id": run_id,
            "created_at": time.time(),
        }

    # 第三步：等待用户选择（阻塞，由 human-interaction 管 Event + 前端回路）
    # 超时/异常 = 拒绝：capability 层把 InteractionTimeoutError 等收敛为
    # {"error": ...}（也可能直接 raise）——两种形态都视为拒绝，绝不按批准放行。
    rejected_reason: str | None = None
    selected = ""
    try:
        wait_res = await hi.call("wait_for_choice", {"request_id": request_id, "timeout": timeout})
        if isinstance(wait_res, dict) and wait_res.get("error"):
            rejected_reason = _classify_reject(wait_res)
        elif isinstance(wait_res, dict):
            selected = wait_res.get("selected_option", "") or ""
            # 自由文本回复（answered 且无选项）是「回复」不是「批准」：阻塞审批
            # 绝不据此放行，按拒绝裁决并把回复原文作为原因回传（AC-14，
            # fail-closed）。文本在 answers 列表或 feedback 里，取先到者。
            if not selected and wait_res.get("response_type") == "answered":
                reply = str(wait_res.get("feedback") or "").strip()
                answers = wait_res.get("answers")
                if not reply and isinstance(answers, list):
                    reply = "\n".join(str(a).strip() for a in answers if str(a).strip())
                rejected_reason = reply or "replied_without_option"
            else:
                selected = str(selected)
        else:
            rejected_reason = "rejected"
    except Exception as exc:  # noqa: BLE001 —— wait 路径任何异常都收敛为拒绝，不让管道挂死
        logger.warning("[approval] wait_for_choice exception | id=%s | err=%s", request_id, exc)
        rejected_reason = "rejected"
    finally:
        # 杜绝句柄泄漏：无论成功/超时/异常，挂起句柄必须清理
        _suspended.pop(request_id, None)
        # 等待窗口收敛：approve/deny 决策面关闭，归属记录一并清除
        _ownership.pop(request_id, None)

    # 超时/异常 = 拒绝（裁决语义不变）。管道回收环（X3-F1）：显式应答链的簿记
    # 回收在内核 interaction_response（dispatch 侧翻 run_status=running + 清挂起
    # 凭据），拒绝收敛（无人应答/传输故障）没有该环——挂起分支必须本侧回收：
    # 复用同款 resume 通道翻簿记，result 携带拒绝裁决（approved=False，绝非
    # "超时即恢复放行"），任务侧得到终态/可继续信号。回收失败仅留痕：拒绝终态
    # 已落，不重武装 submit 重试面（超时经 submit 变相放行 = 语义弱化，禁止）。
    if rejected_reason is not None:
        resumed = False
        if suspend_handle is not None:
            resumed = await _resume_pipeline(
                suspend_handle,
                request_id,
                {"approved": False, "reason": rejected_reason},
            )
            if not resumed:
                logger.warning(
                    "[approval] rejected recycle failed; kernel bookkeeping may stay suspended | id=%s | reason=%s",
                    request_id,
                    rejected_reason,
                )
        _record_decision(request_id, {"approved": False, "reason": rejected_reason, "resumed": resumed})
        logger.info(
            "[approval] rejected | id=%s | reason=%s | resumed=%s",
            request_id,
            rejected_reason,
            resumed,
        )
        return {
            "request_id": request_id,
            "status": "rejected",
            "reason": rejected_reason,
            "resumed": resumed,
        }

    # 第四步：正常路径——恢复管道。恢复失败不得记 approved+resolved（管道仍
    # 挂起）：重新武装挂起记录供 submit 重试，返回显式 resume_failed。
    if suspend_handle is None:
        # 未传 run_id：纯交互决断，无管道语义
        _record_decision(request_id, {"approved": True, "reason": "resolved", "resumed": False})
        return {
            "request_id": request_id,
            "status": "resolved",
            "selected_option": selected,
            "resumed": False,
        }

    resumed = await _resume_pipeline(suspend_handle, request_id, selected)
    if resumed:
        _record_decision(request_id, {"approved": True, "reason": "resolved", "resumed": True})
        return {
            "request_id": request_id,
            "status": "resolved",
            "selected_option": selected,
            "resumed": True,
        }

    _suspended[request_id] = {
        "suspend_handle": suspend_handle,
        "run_id": run_id,
        "created_at": time.time(),
    }
    logger.warning("[approval] resume failed after choice; kept suspended | id=%s", request_id)
    return {
        "request_id": request_id,
        "status": "resume_failed",
        "selected_option": selected,
        "resumed": False,
        "reason": "管道恢复失败，审批保持挂起（可经 submit 重试）",
    }


# ── 工具：submit（恢复挂起的管道） ──────────────────────────────


@plugin.tool(
    name="approval.submit",
    schema={
        "type": "object",
        "properties": {
            "request_id": {"type": "string"},
            "result": {"type": "string"},
        },
        "required": ["request_id", "result"],
    },
    description="Submit approval result and resume the suspended pipeline",
)
async def submit(request_id: str, result: str) -> dict[str, Any]:
    """提交审批结果，恢复挂起的管道。

    注：create_choice 已内置 wait_for_choice + resume，多数场景不需要单独调 submit。
    本工具保留给"前端直接提交恢复"的路径（如 review 模式异步审批）。

    若该 request_id 已被 create_choice 的 wait 路径决断（超时拒绝/已恢复），
    直接返回已记录的终态，不再尝试重复恢复。
    """
    prior = _decisions.get(request_id)
    if prior is not None:
        return {
            "request_id": request_id,
            "status": "resolved" if prior["approved"] else "rejected",
            "approved": prior["approved"],
            "reason": prior.get("reason"),
            "resumed": prior["resumed"],
        }

    record = _suspended.get(request_id)
    if record is None:
        return {"error": "no suspended approval for this request_id", "request_id": request_id}

    run_id = record.get("run_id") or ""
    handle = record.get("suspend_handle")
    if handle is None:
        # 无句柄：无管道可恢复，直接落已决断终态
        _suspended.pop(request_id, None)
        _record_decision(request_id, {"approved": True, "reason": "submitted", "resumed": False})
        await _emit_approval_taken(request_id, run_id, {"status": "resolved", "resumed": False, "result": result})
        logger.info("[approval] submitted (no handle) | id=%s", request_id)
        return {"request_id": request_id, "status": "resolved", "result": result, "resumed": False}

    # 恢复失败保持挂起态（不落 approved 决策），可再次 submit 重试
    resumed = await _resume_pipeline(handle, request_id, result)
    if not resumed:
        logger.warning("[approval] submit resume failed; kept suspended | id=%s", request_id)
        return {
            "request_id": request_id,
            "status": "resume_failed",
            "resumed": False,
            "reason": "管道恢复失败，审批保持挂起（可重新 submit 重试）",
        }

    _suspended.pop(request_id, None)
    _record_decision(request_id, {"approved": True, "reason": "submitted", "resumed": True})
    await _emit_approval_taken(request_id, run_id, {"status": "resolved", "resumed": True, "result": result})
    logger.info("[approval] submitted | id=%s | resumed=True", request_id)
    return {"request_id": request_id, "status": "resolved", "result": result, "resumed": True}


@plugin.on_load
async def _on_load(params: dict[str, Any]) -> None:
    logger.info("approval_service loaded（委托 human-interaction 处理交互）")


@plugin.on_unload
async def _on_unload(params: dict[str, Any]) -> None:
    logger.info("approval_service unloaded | suspended=%d", len(_suspended))


# ── HTTP 端点（http.handle）：interaction 域 ─────────────────────────────
# 前端 /ext/approval_service/interaction/**（原 /ext/channel_api/interaction/**，
# 源 routes_missing.py interaction_router 7 路由）。经 human-interaction 桥
# 转发 human sidecar 真实单例。


class _HumanInteractionCapabilityProxy:
    """经 human-interaction capability 桥调 human sidecar 的真实服务实例。

    sidecar 进程隔离下 import human.service 拿到的是本进程全新空实例
    （_requests 恒空、Event 表为空）——真实交互数据在 human_interaction_tool
    进程。经 human-interaction capability（manifest provides 声明的命名空间桥，
    内核按声明路由到目标插件）转发到 interaction.get_pending/respond/cancel，
    作用于真实单例。
    """

    def __init__(self, hi: Any) -> None:
        self._hi = hi

    async def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        # 方法名直通桥（tool_prefix=interaction 由 human manifest provides 声明，
        # 桥拼 interaction.<method> 调 sidecar）。统一显式传大传输超时：审批
        # 交互面请求不因 SDK 默认 30s 误断，实际时长由 human 服务 enforce
        # （与源 routes_missing 原语义一致）。
        res = await self._hi.call(method, params, timeout=86500.0)
        if isinstance(res, dict) and res.get("error"):
            raise RuntimeError(f"interaction.{method} 失败: {res['error']}")
        return res

    async def get_pending_requests(
        self,
        session_id: str | None = None,
        user_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        res = await self._call("get_pending", {"session_id": session_id, "limit": limit})
        return res.get("requests", [])

    async def get_request(self, request_id: str) -> dict[str, Any] | None:
        items = await self.get_pending_requests(limit=500)
        for it in items:
            if isinstance(it, dict) and (it.get("id") == request_id or it.get("request_id") == request_id):
                return it
        return None

    async def respond(self, request_id: str, resp_data: dict[str, Any]) -> bool:
        # 兼容嵌套（body.response.*）与扁平（body 平铺）两种前端形状
        inner = resp_data.get("response", {}) if isinstance(resp_data, dict) else {}
        if not isinstance(inner, dict) or not inner:
            inner = resp_data if isinstance(resp_data, dict) else {}
        return await self.submit_response(
            request_id=request_id,
            response_type=inner.get("response_type", "answered"),
            selected_option=inner.get("selected_option"),
            answers=inner.get("answers"),
            feedback=inner.get("feedback"),
        )

    async def submit_response(
        self,
        request_id: str,
        response_type: str,
        selected_option: str | None = None,
        answers: list[str] | None = None,
        feedback: str | None = None,
        user_id: str | None = None,
    ) -> bool:
        try:
            # response 载荷对齐 human 侧 interaction.respond 的 (request_id,
            # response) 透传形态：应答键由本侧组装，契约由 human 服务自持。
            res = await self._call(
                "respond",
                {
                    "request_id": request_id,
                    "response": {
                        "response_type": response_type,
                        "selected_option": selected_option,
                        "answers": answers,
                        "feedback": feedback,
                    },
                },
            )
        except RuntimeError as exc:
            logger.warning("[approval] 交互响应转发失败 | request_id=%s | err=%s", request_id, exc)
            return False
        return bool(res.get("ok"))

    async def cancel_request(self, request_id: str, reason: str | None = None) -> bool:
        """取消交互请求（human sidecar 的 interaction.cancel 工具）。"""
        try:
            res = await self._call("cancel", {"request_id": request_id, "reason": reason})
        except RuntimeError as exc:
            logger.warning("[approval] 交互取消转发失败 | request_id=%s | err=%s", request_id, exc)
            return False
        return bool(res.get("ok"))

    async def mark_as_viewed(self, request_id: str) -> bool:
        """标记请求已查看——human sidecar 目前无 interaction.mark_viewed 工具
        （工具面仅 send_notification/create/wait_for_choice/respond/cancel/
        get_pending），本端点保留为前端确认标记：成功应答、不落库——与提交类
        端点语义区分。
        """
        logger.warning(
            "[approval] viewed 端点确认应答（human sidecar 无 viewed 工具）| request_id=%s",
            request_id,
        )
        return True


def _get_human_interaction_service() -> Any | None:
    """经 human-interaction capability 桥转发到 human sidecar 真实实例；桥不可用降级 None。

    降级语义（对齐原空实例回退的可观察面）：pending 恒空、审批响应返回 False、
    详情 404——不崩 handler，前端轮询契约不破坏。
    """
    try:
        return _HumanInteractionCapabilityProxy(plugin.get_capability("human-interaction"))
    except (KeyError, AttributeError):
        logger.warning(
            "[approval] human-interaction capability 不可用，interaction HTTP 面降级（pending 恒空，审批响应不可用）"
        )
        return None


_INTERACTION_PREFIX = "/ext/approval_service/interaction"
_APPROVAL_INBOX_PATH = "/ext/approval_service/approval/inbox"
# 审批票面键前缀：human 插件经 pipeline-state.update 落库的 approval.tickets.<ticket_id>。
_TICKET_KEY_PREFIX = "approval.tickets."
# 已消费兄弟标记键后缀：与票面键并列落库的 <票面键>.consumed_at。
_TICKET_CONSUMED_SUFFIX = ".consumed_at"
# 内核 state 大值的 blob 引用形态：value 列存 blob 编号，本体在 blobs 表。
_VALUE_KIND_BLOB_REF = "blob_ref"
# 内核 i64 解析口径（Rust i64::from_str）：可选符号 + ASCII 数字，无空白/下划线。
_INT_TEXT = re.compile(r"[+-]?[0-9]+\Z")


def _interaction_not_found(path: str) -> dict[str, Any]:
    """404 响应信封（对齐源 routes_missing.interaction_router 的 {"detail":...} 口径外错误形态）。"""
    return _ok(_json_response({"error": "not found", "path": path}, 404))


def _prefix_upper_bound(prefix: str) -> str:
    """按键前缀闭开区间的上界：大于「以 prefix 开头的全部字符串」的最小合法前缀。

    按码点序把最后一个可递增的码点加一，其后不可递增的尾部舍去（UTF-8 字节序
    与码点序一致，故也是内核 BINARY 排序规则下的上界）；代理区不是合法字符，
    越过。prefix 全为最大码点时不存在上界，显式拒绝。
    """
    for i in range(len(prefix) - 1, -1, -1):
        code = ord(prefix[i])
        if code < 0x10FFFF:
            return prefix[:i] + chr(code + 1 if code + 1 < 0xD800 else 0xE000)
    raise ValueError(f"前缀 {prefix!r} 全为最大码点，没有下一个前缀，无法构造闭开区间")


# inbox 取数 SQL（db-read 契约 pipeline_state_resolved 数据面，tenant 档；
# FP-PSLIST：该面声明 blob 重建列，blob_ref 行 value 由内核按 blobs 表重建为
# 内容原文——超 4096 字节票据因此可读）：按票面键前缀的闭开区间取行，落在
# idx_state_key_value (tenant_id, field_key, value) 的 (tenant_id, field_key)
# 双列索引范围。尾列投影真实租户列供契约收窄谓词引用——收窄值只来自请求方
# 身份，这里不写租户谓词。
_INBOX_TICKET_ROWS_SQL = (
    "SELECT pipeline_id, field_key, value, value_kind, tenant_id FROM pipeline_state"
    " WHERE field_key >= :prefix AND field_key < :prefix_upper"
)
_TICKET_KEY_PREFIX_UPPER = _prefix_upper_bound(_TICKET_KEY_PREFIX)


def _decode_state_value(kind: str, raw: Any) -> Any:
    """state 行 (value_kind, value) → Python 值，镜像内核 decode_state_value
    （engine/store.rs）：按类型标记还原，损坏值降级为原始字符串——不让单行
    损坏炸整个读面。
    """
    text = "" if raw is None else str(raw)
    if kind == "null":
        return None
    if kind == "bool":
        return text == "true"
    if kind == "str":
        return text
    if kind == "int":
        if _INT_TEXT.match(text):
            value = int(text)
            if -(2**63) <= value < 2**63:
                return value
        return text
    if kind == "real":
        try:
            return float(text)
        except ValueError:
            return text
    try:
        return json.loads(text)
    except ValueError:
        return text


def _group_inbox_tickets(rows: list[Any], want: str) -> dict[str, Any]:
    """票面行（pipeline_id, field_key, value, value_kind, …）→ inbox 载荷。

    按管道分组；``want`` 非空时只留该管道。已消费（ticket.consumed_at 或兄弟
    标记键 <票面键>.consumed_at 任一取值为真）不进 inbox。组内先按票面键升序
    （即内核 state 摘要行的键序），再稳定排「待决优先」；组按 pipeline_id 升序。
    blob 引用形态的票经 pipeline_state_resolved 面重建后内容可读（value 列 =
    内核按 blobs 表取回的原文）；悬空（blob 已清理）或面未声明重建时仍拿 blob
    编号、解析不出对象：逐行告警留证（带 pipeline_id 与 ticket_id），不当作票、
    也不影响同批其余票。
    """
    fields_by_pipeline: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 4:
            continue
        pipeline_id = str(row[0] or "")
        if not pipeline_id or (want and pipeline_id != want):
            continue
        field_key, value_kind = str(row[1]), row[3]
        if value_kind == _VALUE_KIND_BLOB_REF:
            # pipeline_state_resolved 面（FP-PSLIST）：blob_ref 行 value 已由内核
            # 按 blobs 表重建为内容原文（写盘编码文本，票 = 序列化 JSON）；悬空
            # （blob 已被清理）或面未声明重建时仍是 blob 编号，解析不出对象 →
            # 逐行告警留证、不当作票、不影响同批其余票。
            try:
                decoded = json.loads(str(row[2] or ""))
            except ValueError:
                decoded = None
            if not isinstance(decoded, dict):
                logger.warning(
                    "[approval_inbox] 票据 blob 内容不可重建（悬空或面未声明重建），跳过 | pipeline_id=%s ticket_id=%s",
                    pipeline_id,
                    field_key[len(_TICKET_KEY_PREFIX) :],
                )
                continue
            fields_by_pipeline.setdefault(pipeline_id, {})[field_key] = decoded
            continue
        decoded = _decode_state_value(value_kind, row[2])
        fields_by_pipeline.setdefault(pipeline_id, {})[field_key] = decoded
    groups: dict[str, list[dict[str, Any]]] = {}
    for pipeline_id, fields in fields_by_pipeline.items():
        for field_key in sorted(fields):
            ticket = fields[field_key]
            if not isinstance(ticket, dict):
                continue
            if ticket.get("consumed_at") or fields.get(field_key + _TICKET_CONSUMED_SUFFIX):
                continue
            groups.setdefault(pipeline_id, []).append(ticket)
    pipelines = [
        {
            "pipeline_id": pid,
            "tickets": sorted(tickets, key=lambda t: 0 if t.get("status") == "pending" else 1),
        }
        for pid, tickets in sorted(groups.items())
    ]
    return {"pipelines": pipelines}


async def _approval_inbox_payload(query: dict[str, str], authorization: str = "") -> dict[str, Any]:
    """审批 inbox 聚合读面（审批非阻塞 M1，设计 §5.7 数据来源）。

    取数只按票面键前缀查 pipeline_state 表行（db-read 契约
    pipeline_state_resolved 数据面，tenant 档；该面声明 blob 重建列，大值票据
    内容可读）：租户收窄由契约按请求方身份内建，身份经 Authorization 原头
    由内核复权。``?pipeline_id=`` 过滤单管道；缺省返回全部管道。已消费
    （consumed_at 非空）不进 inbox；已决未消费仍在（fold 注入窗口，前端按
    status 呈现）。组内待决（pending）优先排序。db-read 能力缺席 / 查询失败
    降级空 inbox（读面不崩）。
    """
    empty: dict[str, Any] = {"pipelines": []}
    try:
        rows = await _db_read_query(
            plugin,
            "pipeline_state_resolved",
            _INBOX_TICKET_ROWS_SQL,
            {"prefix": _TICKET_KEY_PREFIX, "prefix_upper": _TICKET_KEY_PREFIX_UPPER},
            authorization,
        )
    except _DbReadQueryError as exc:
        logger.warning("[approval_inbox] 票面行查询失败，降级空 inbox | err=%s", exc)
        return empty
    return _group_inbox_tickets(rows, str(query.get("pipeline_id") or ""))


async def _route_submit_response(
    service: Any,
    raw_body: str,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """POST /response：提交交互响应。

    body.response.* 嵌套或扁平两种形态均落 request_id 判定；服务未注入降级
    ``{"success": False}``。归属校验先行于响应副作用：/response 与 approve/deny
    走同一决策面（service.respond → submit_response），等权路径不得绕过守卫。
    """
    body = _decode_body(raw_body)
    if not body or "request_id" not in body:
        return _ok(_json_response({"detail": "缺少 request_id"}, 400))
    rid = str(body["request_id"])
    if service is None:
        return _ok(_json_response({"success": False}))
    denied = await _ownership_denied(service, rid, headers)
    if denied is not None:
        return denied
    result = await service.respond(rid, body)
    return _ok(_json_response({"success": result}))


async def _route_list_pending(
    service: Any,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """GET /pending：待处理请求列表（按请求者租户过滤）。

    过滤规则与决策面同源：admin 角色可见全部（运维面）；其余已认证用户只见
    归属本租户的请求；缺租户身份头一律空集（fail-closed——绝不全量兜底，
    否则列表退化为跨租户交互枚举）。
    """
    if service is None:
        return _ok(_json_response({"items": [], "total": 0}))
    requests = await service.get_pending_requests()
    requester_tenant = _header_value(headers, _TENANT_HEADER)
    requester_role = _header_value(headers, _ROLE_HEADER)
    if requester_role == "admin":
        visible = requests
    else:
        if not requester_tenant:
            return _ok(_json_response({"items": [], "total": 0}))
        visible = [r for r in requests if _header_tenant_matches(_record_owner(r), requester_tenant)]
    return _ok(_json_response({"items": visible, "total": len(visible)}))


def _header_tenant_matches(owner: dict[str, str], requester_tenant: str) -> bool:
    """归属租户与请求者租户比对：不可归因一律 False（fail-closed）。"""
    return bool(owner.get("tenant")) and owner.get("tenant") == requester_tenant


def _match_request_route(sub: str) -> tuple[str, str] | None:
    """/{request_id} 系列路由解析：返回 (rid, action)；非该系列返回 None。

    action 取值："detail"（GET /{rid}）或 approve/deny/cancel/viewed
    （POST /{rid}/{action}）；method 归属校验由执行器负责。
    """
    if not (sub.startswith("/") and len(sub) > 1):
        return None
    rest = sub[1:]
    if "/" not in rest:
        return rest, "detail"
    rid, action = rest.split("/", 1)
    return rid, action


def _find_option_id_by_semantics(record: dict[str, Any], semantics: str) -> str | None:
    """从创建方选项声明中查目标语义的选项 id（ADR 2026-10-01 决策 3）。

    卡面无该语义声明（旧卡/创建方未声明）返回 None——路由 fail-closed，
    绝不自造词形代批。
    """
    options = (record.get("message_data") or {}).get("options") or []
    for opt in options:
        if isinstance(opt, dict) and opt.get("semantics") == semantics:
            oid = str(opt.get("id", ""))
            if oid:
                return oid
    return None


async def _dispatch_request_action(
    service: Any,
    rid: str,
    action: str,
    method: str,
    raw_body: str,
    headers: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """执行 /{request_id} 系列端点；路由命中但方法不符或动作未知返回 None（调用方统一 404）。"""
    if action == "detail":
        # GET /{rid}：交互请求详情；不存在与服务未注入同形 404。
        # 归属校验先行于记录读取（_ownership 命中即可判，记录仅作归因回退）。
        if method != "GET":
            return None
        if service is None:
            return _ok(_json_response({"detail": "交互请求不存在"}, 404))
        denied = await _ownership_denied(service, rid, headers)
        if denied is not None:
            return denied
        record = await service.get_request(rid)
        if not record:
            return _ok(_json_response({"detail": "交互请求不存在"}, 404))
        return _ok(_json_response(record))

    if action in ("approve", "deny") and method == "POST":
        # 归属校验先行于任何决策副作用：同租户且（创建者本人或 admin），
        # 他租户/他人非 admin 一律 403（规则见 _decision_denied）。
        denied = _decision_denied(headers, rid)
        if denied is not None:
            return denied
        if service is None:
            return _ok(
                _json_response(
                    {
                        "success": False,
                        "request_id": rid,
                        "status": "approved" if action == "approve" else "denied",
                    }
                )
            )
        body = _decode_body(raw_body)
        feedback = body.get("feedback") if body else None
        if action == "deny":
            # 拒绝不需要卡面词汇：response_type=denied 本身即显式拒绝语义
            # （human 侧按直接拒绝结算并武装拒绝记忆），路由零词形生产。
            result = await service.submit_response(
                request_id=rid,
                response_type="denied",
                selected_option=None,
                feedback=feedback,
            )
            return _ok(
                _json_response(
                    {
                        "success": result,
                        "request_id": rid,
                        "status": "denied",
                    }
                )
            )
        # 批准 = 查创建方 options 中 approve_once 语义的 id 提交（最小授权）；
        # 卡面未声明该语义 → 422 显式失败，绝不自造 approved/approve 词形。
        record = await service.get_request(rid)
        if not record:
            return _ok(_json_response({"detail": "审批不存在或已结算"}, 404))
        option_id = _find_option_id_by_semantics(record, OptionSemantics.APPROVE_ONCE.value)
        if option_id is None:
            return _ok(
                _json_response(
                    {
                        "success": False,
                        "request_id": rid,
                        "detail": "该审批卡未声明 approve_once 语义选项，API 无法代批",
                    },
                    422,
                )
            )
        result = await service.submit_response(
            request_id=rid,
            response_type="answered",
            selected_option=option_id,
            feedback=feedback,
        )
        return _ok(
            _json_response(
                {
                    "success": result,
                    "request_id": rid,
                    "status": "approved",
                }
            )
        )

    if action == "cancel" and method == "POST":
        # 归属校验：取消同样作用于他人可见的交互状态，与决策面同守卫
        if service is not None:
            denied = await _ownership_denied(service, rid, headers)
            if denied is not None:
                return denied
        if service is None:
            return _ok(
                _json_response(
                    {
                        "success": False,
                        "request_id": rid,
                        "status": "cancelled",
                    }
                )
            )
        body = _decode_body(raw_body)
        result = await service.cancel_request(
            request_id=rid,
            reason=body.get("reason") if body else None,
        )
        return _ok(
            _json_response(
                {
                    "success": result,
                    "request_id": rid,
                    "status": "cancelled",
                }
            )
        )

    if action == "viewed" and method == "POST":
        # viewed 不消费 body（标记已读无参数）；归属校验同决策面
        if service is not None:
            denied = await _ownership_denied(service, rid, headers)
            if denied is not None:
                return denied
        if service is None:
            return _ok(
                _json_response(
                    {
                        "success": False,
                        "request_id": rid,
                        "viewed": True,
                    }
                )
            )
        result = await service.mark_as_viewed(rid)
        return _ok(
            _json_response(
                {
                    "success": result,
                    "request_id": rid,
                    "viewed": True,
                }
            )
        )

    return None


async def _route_interaction_subroute(
    service: Any,
    sub: str,
    method: str,
    raw_body: str,
    headers: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """按 sub 路径依次匹配 interaction 域 7 条路由；无一命中返回 None（调用方统一 404）。"""
    if sub == "/response" and method == "POST":
        return await _route_submit_response(service, raw_body, headers)
    if sub == "/pending" and method == "GET":
        return await _route_list_pending(service, headers)
    request_match = _match_request_route(sub)
    if request_match is not None:
        rid, action = request_match
        return await _dispatch_request_action(service, rid, action, method, raw_body, headers)
    return None


@plugin.tool(
    name="http.handle",
    schema={
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "method": {"type": "string"},
            "plugin_id": {"type": "string"},
            "raw_body": {"type": "string"},
            "headers": {"type": "object"},
            "query": {"type": "object"},
        },
    },
    description="HTTP endpoint handler for /ext/approval_service/interaction/**",
)
async def http_handle(
    path: str = "",
    method: str = "GET",
    plugin_id: str = "",
    raw_body: str = "",
    headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
) -> dict[str, Any]:
    """interaction 域分发：/ext/approval_service/interaction/**（7 路由）。

    响应形态对齐源 routes_missing.interaction_router（success/request_id/status
    字段 + 404 {"detail": ...}）。human-interaction 桥不可用时降级空 pending/False 响应。
    headers 携带内核注入的身份头（X-AgentOS-Tenant/User/Role），approve/deny
    归属校验据此判定。
    """
    del plugin_id

    # 审批非阻塞 M1：inbox 聚合读面（在 interaction 前缀域之外，独立路由）
    if path == _APPROVAL_INBOX_PATH and method == "GET":
        payload = await _approval_inbox_payload(query or {}, _header_value(headers, "authorization"))
        return _ok(_json_response(payload, 200))

    if not path.startswith(_INTERACTION_PREFIX):
        return _interaction_not_found(path)
    sub = path[len(_INTERACTION_PREFIX) :]
    service = _get_human_interaction_service()

    try:
        routed = await _route_interaction_subroute(service, sub, method, raw_body, headers)
        if routed is not None:
            return routed
        logger.warning("http.handle: no route for sub=%s method=%s", sub, method)
        return _interaction_not_found(path)
    except ValueError as exc:
        return _ok(_json_response({"error": str(exc)}, 400))
    except Exception as exc:  # noqa: BLE001 —— 工具代理/服务异常统一 500
        logger.error("interaction http.handle 未预期错误: %s", exc, exc_info=True)
        return _ok(_json_response({"error": "internal server error", "detail": str(exc)}, 500))


if __name__ == "__main__":
    plugin.run()
