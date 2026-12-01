"""任务轨迹读面的三个用例：overview、rounds、round_detail——编排查询与规则，并映射错误。

检查顺序（方案 §3.5，裁定 R-3），一个请求同时踩中几条时只报排在前面的那条：

1. 租户：``x-agentos-tenant`` 缺失或为空 → 403 ``missing_tenant``，不发任何查询；
2. 入参格式（task_id、pipeline_id、limit、before_seq、cursor、round_seq）→ 对应的 400；
3. 库读可用 → 503（两条 503 相对后三步的位置方案未定，这里排在格式之后、查询之前）；
4. 任务在本租户是否存在 → 404 ``task_not_found``；
5. 管道是否在该任务范围内 → 404 ``pipeline_not_in_scope``；
6. ``round`` 端点：``round_seq`` 是否对应一轮 → 404 ``round_not_found``。

错误以 :class:`TrajectoryError` 抛出（status、reason、message），入口层把它变成
``{"error": {"code", "message", "reason"}}``。任何失败都不返回 200 加空数据。
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any, TypeAlias

import trajectory_core as core
import trajectory_queries as queries

DEFAULT_LIMIT = 100
LIMIT_RANGE: tuple[int, int] = (1, 200)
MAX_ID_LEN = 128  # task_id 与 pipeline_id 的长度上限
#: seq 类入参的上限（SQLite 的整数范围）；超出后绑定不进库。
_MAX_SEQ = 2**63 - 1
_DIGITS = re.compile(r"[0-9]+")
_C0 = frozenset(chr(code) for code in range(0x20))

DbRead: TypeAlias = queries.DbRead


class TrajectoryError(Exception):
    """读面的契约错误：status 是 HTTP 状态码，reason 是方案 §3.5 的闭集之一。"""

    def __init__(self, status: int, reason: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.message = message


def _now_ms() -> int:
    return int(time.time() * 1000)


# ── 入参 ────────────────────────────────────────────────────────────────────


def _require_tenant(tenant: Any) -> str:
    if not isinstance(tenant, str) or not tenant:
        raise TrajectoryError(403, "missing_tenant", "缺少租户身份")
    return tenant


def _require_task_id(task_id: Any) -> str:
    if not isinstance(task_id, str) or not task_id or len(task_id) > MAX_ID_LEN or _C0.intersection(task_id):
        raise TrajectoryError(400, "invalid_task_id", f"task_id 须是 1 到 {MAX_ID_LEN} 个字符且不含控制字符")
    return task_id


def _non_negative_int(value: Any, reason: str, label: str, *, minimum: int = 0) -> int | None:
    """不小于 minimum 的整数（整数或数字串）；None 表示缺省，由调用方给缺省值。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not _DIGITS.fullmatch(str(value)):
        raise TrajectoryError(400, reason, f"{label} 须是整数")
    number = int(str(value))
    if not minimum <= number <= _MAX_SEQ:
        raise TrajectoryError(400, reason, f"{label} 须是不小于 {minimum} 的整数")
    return number


def _require_limit(limit: Any) -> int:
    size = _non_negative_int(limit, "invalid_limit", "limit", minimum=LIMIT_RANGE[0])
    if size is None:
        return DEFAULT_LIMIT
    if size > LIMIT_RANGE[1]:
        raise TrajectoryError(400, "invalid_limit", f"limit 须在 {LIMIT_RANGE[0]} 到 {LIMIT_RANGE[1]} 之间")
    return size


def _require_round_seq(round_seq: Any) -> int:
    """轮号是非负整数（裁定 R-4 更正：seq 从 0 起，0 合法）；缺失是格式错误。"""
    seq = _non_negative_int(round_seq, "invalid_round_seq", "round_seq")
    if seq is None:
        raise TrajectoryError(400, "invalid_round_seq", "round_seq 缺失")
    return seq


def _require_pipeline_id(pipeline_id: Any) -> str:
    if (
        not isinstance(pipeline_id, str)
        or not pipeline_id
        or len(pipeline_id) > MAX_ID_LEN
        or _C0.intersection(pipeline_id)
    ):
        raise TrajectoryError(400, "invalid_pipeline_id", f"pipeline_id 须是 1 到 {MAX_ID_LEN} 个字符且不含控制字符")
    return pipeline_id


def _require_cursor(cursor: Any) -> None:
    if cursor is None:
        return
    try:
        core.parse_cursor(cursor)
    except ValueError as exc:
        raise TrajectoryError(400, "invalid_cursor", "cursor 不符合形态") from exc


def _require_db_read(db_read: DbRead | None) -> DbRead:
    if db_read is None:
        raise TrajectoryError(503, "storage_unavailable", "库读能力未注入")
    return db_read


async def _reading(wait: Any) -> Any:
    """跑一段库读；拿不到行时映射成 503，不回空数据。"""
    try:
        return await wait
    except queries.ReadFailure as exc:
        raise TrajectoryError(503, exc.reason, exc.message) from exc


# ── 范围 ────────────────────────────────────────────────────────────────────


@dataclass
class _ScopeBuilder:
    depth: dict[str, int]
    parent: dict[str, str] = field(default_factory=dict)
    fields: dict[str, dict[str, str]] = field(default_factory=dict)
    truncated: bool = False


@dataclass(frozen=True)
class Scope:
    """一个任务的范围：任务管道加经血缘可达的全部后代（去重、深度封顶）。"""

    root: str
    depth: dict[str, int]
    parent: dict[str, str]
    fields: dict[str, dict[str, str]]
    order: list[str]
    truncated: bool

    def scalars(self, pipeline_id: str) -> dict[str, str]:
        return self.fields.get(pipeline_id, {})


async def _expand(db_read: DbRead, tenant: str, builder: _ScopeBuilder, frontier: list[str]) -> list[str]:
    """逐层向下取子管道：重复节点只取第一次，深度超过上限的不取并标截断。"""
    discovered: list[str] = []
    for pipeline_id in frontier:
        for child in await queries.fetch_children(db_read, tenant, pipeline_id):
            if child in builder.depth:
                continue
            if builder.depth[pipeline_id] >= core.MAX_SCOPE_DEPTH:
                builder.truncated = True
                continue
            builder.depth[child] = builder.depth[pipeline_id] + 1
            builder.parent[child] = pipeline_id
            discovered.append(child)
    builder.fields.update(await queries.fetch_pipeline_fields(db_read, tenant, frontier))
    return discovered


async def _resolve_scope(db_read: DbRead, tenant: str, task_id: str) -> Scope:
    """任务范围；本租户没有这个任务时抛 404 task_not_found。"""
    root = await queries.fetch_task_pipeline(db_read, tenant, task_id)
    if root is None:
        raise TrajectoryError(404, "task_not_found", "任务不存在或不属于当前租户")
    builder = _ScopeBuilder(depth={root: 0})
    frontier = [root]
    while frontier:
        frontier = await _expand(db_read, tenant, builder, frontier)
    return Scope(
        root=root,
        depth=builder.depth,
        parent=builder.parent,
        fields=builder.fields,
        order=sorted(builder.depth, key=lambda pipeline_id: (builder.depth[pipeline_id], pipeline_id)),
        truncated=builder.truncated,
    )


def _require_in_scope(scope: Scope, pipeline_id: str) -> None:
    if pipeline_id not in scope.depth:
        raise TrajectoryError(404, "pipeline_not_in_scope", "管道不在该任务范围内")


async def _rounds_of(db_read: DbRead, tenant: str, task_id: str, pipeline_id: str) -> list[core.RoundSpan]:
    """任务范围内一个管道的全部轮（按骨架）；任务或管道不在范围时抛对应的 404。"""
    scope = await _resolve_scope(db_read, tenant, task_id)
    _require_in_scope(scope, pipeline_id)
    last_seq = await queries.fetch_last_seq(db_read, tenant, pipeline_id)
    from_seq = max(0, last_seq - core.SKELETON_CAP + 1) if last_seq is not None else 0
    traces = await queries.fetch_skeleton(db_read, tenant, pipeline_id, from_seq)
    return core.round_spans(traces, core.classify_intervals(traces, scope.scalars(pipeline_id).get("run_status")))


async def _records_of(
    db_read: DbRead,
    tenant: str,
    pipeline_id: str,
    page: list[core.RoundSpan],
    caps: tuple[int, int],
    narration_cap: int | None,
) -> list[dict[str, Any]]:
    """把这些轮的窗口内容取回来，合成轮记录。"""
    if not page:
        return []
    window = await queries.fetch_round_window(db_read, tenant, pipeline_id, page[0].first_seq, page[-1].last_seq, caps)
    return [{"pipeline_id": pipeline_id, **core.build_round_record(span, window, narration_cap)} for span in page]


# ── overview ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Trajectory:
    """一个管道的骨架分类结果与 token 合计；没有轨迹时 result 为 None。"""

    traces: list[core.Trace]
    result: core.IntervalResult | None
    tokens: dict[str, int]
    rounds: int


def _zero_tokens() -> dict[str, int]:
    return {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}


def _coverage(root_scalars: dict[str, str], earliest_ms: int | None) -> tuple[str, int | None]:
    """保留期判定（方案 §4.5）：任务创建时刻早于本租户最早一条轨迹即部分不可用。"""
    created = root_scalars.get("task.created_at")
    if created is None or earliest_ms is None:
        return "unknown", None
    try:
        created_ms = core.parse_created_at(created)
    except ValueError:
        return "unknown", None  # 键在但解析不了：无从判定
    if created_ms >= earliest_ms:
        return "complete", None
    return "partial", earliest_ms


def _from_seq(last_seq: int) -> int:
    """骨架只取 seq 最大的 SKELETON_CAP 条。"""
    return max(0, last_seq - core.SKELETON_CAP + 1)


async def _trajectory_of(
    db_read: DbRead, tenant: str, pipeline_id: str, scalars: dict[str, str], last_seq: int | None
) -> _Trajectory:
    if last_seq is None:
        return _Trajectory([], None, _zero_tokens(), 0)
    from_seq = _from_seq(last_seq)
    traces, tokens = await asyncio.gather(
        queries.fetch_skeleton(db_read, tenant, pipeline_id, from_seq),
        queries.fetch_llm_usage(db_read, tenant, pipeline_id, from_seq),
    )
    if not traces:
        return _Trajectory([], None, _zero_tokens(), 0)
    result = core.classify_intervals(traces, scalars.get("run_status"))
    return _Trajectory(traces, result, tokens, len(core.round_spans(traces, result)))


def _pipeline_view(scope: Scope, pipeline_id: str, last_seq: int | None, trajectory: _Trajectory) -> dict[str, Any]:
    traces = trajectory.traces
    return {
        "pipeline_id": pipeline_id,
        "depth": scope.depth[pipeline_id],
        "parent_pipeline_id": scope.parent.get(pipeline_id),
        "agent_id": scope.scalars(pipeline_id).get("agent.id"),
        "task_status": scope.scalars(pipeline_id).get("task.status"),
        "run_status": scope.scalars(pipeline_id).get("run_status"),
        "has_traces": bool(traces),
        "trace_count": len(traces),
        "first_seq": traces[0].seq if traces else None,
        "last_seq": last_seq if traces else None,
        "truncated": bool(traces) and _from_seq(last_seq or 0) > 0,
        "span_start_ms": traces[0].at_ms if traces else None,
        "span_end_ms": traces[-1].at_ms if traces else None,
    }


async def _overview(db_read: DbRead, tenant: str, task_id: str, cursor: str | None) -> dict[str, Any]:
    scope = await _resolve_scope(db_read, tenant, task_id)
    last_seqs = {pipeline_id: await queries.fetch_last_seq(db_read, tenant, pipeline_id) for pipeline_id in scope.order}
    current = core.build_cursor(
        (pipeline_id, last_seqs[pipeline_id], scope.scalars(pipeline_id).get("run_status"))
        for pipeline_id in scope.order
    )
    if cursor == current:
        return {"task_id": task_id, "unchanged": True, "cursor": current}
    earliest_ms = await queries.fetch_earliest_trace_ms(db_read, tenant)
    coverage, unavailable_before_ms = _coverage(scope.scalars(scope.root), earliest_ms)
    pipelines: list[dict[str, Any]] = []
    intervals: dict[str, list[core.Interval]] = {}
    runs: dict[str, list[core.Run]] = {}
    by_pipeline: dict[str, core.Summary] = {}
    tokens = _zero_tokens()
    rounds = 0
    for pipeline_id in scope.order:
        trajectory = await _trajectory_of(
            db_read, tenant, pipeline_id, scope.scalars(pipeline_id), last_seqs[pipeline_id]
        )
        pipelines.append(_pipeline_view(scope, pipeline_id, last_seqs[pipeline_id], trajectory))
        if trajectory.result is None:
            continue
        intervals[pipeline_id] = trajectory.result.intervals
        runs[pipeline_id] = trajectory.result.runs
        by_pipeline[pipeline_id] = core.summarize(
            trajectory.result.intervals, {**trajectory.tokens, "rounds": trajectory.rounds}
        )
        rounds += trajectory.rounds
        for key, value in trajectory.tokens.items():
            tokens[key] = tokens.get(key, 0) + value
    everything = [interval for owned in intervals.values() for interval in owned]
    return {
        "task_id": task_id,
        "unchanged": False,
        "cursor": current,
        "server_time_ms": _now_ms(),
        "coverage": coverage,
        "unavailable_before_ms": unavailable_before_ms,
        "scope_truncated": scope.truncated,
        "pipelines": pipelines,
        "intervals": intervals,
        "runs": runs,
        "summary": {"scope": core.summarize(everything, {**tokens, "rounds": rounds}), "by_pipeline": by_pipeline},
    }


async def overview(db_read: DbRead | None, tenant: str | None, task_id: Any, cursor: str | None) -> dict[str, Any]:
    """任务范围、骨架、分段与汇总；带的 cursor 等于当前编码时短路。"""
    tenant = _require_tenant(tenant)
    task_id = _require_task_id(task_id)
    _require_cursor(cursor)
    db_read = _require_db_read(db_read)
    return await _reading(_overview(db_read, tenant, task_id, cursor))


# ── rounds ──────────────────────────────────────────────────────────────────


async def rounds(
    db_read: DbRead | None,
    tenant: str | None,
    task_id: Any,
    pipeline_id: Any,
    before_seq: Any,
    limit: Any,
) -> dict[str, Any]:
    """一个管道的轮记录，按 round_seq 倒序分页；页内按 round_seq 升序。"""
    tenant = _require_tenant(tenant)
    task_id = _require_task_id(task_id)
    pipeline_id = _require_pipeline_id(pipeline_id)
    before = _non_negative_int(before_seq, "invalid_before_seq", "before_seq")
    size = _require_limit(limit)
    db_read = _require_db_read(db_read)

    async def read() -> dict[str, Any]:
        spans = await _rounds_of(db_read, tenant, task_id, pipeline_id)
        older = [span for span in spans if before is None or span.key.round_seq < before]
        page = older[-size:]
        records = await _records_of(db_read, tenant, pipeline_id, page, core.LIST_CAPS, core.LIST_NARRATION_CAP)
        more = len(older) > size
        return {
            "task_id": task_id,
            "pipeline_id": pipeline_id,
            "rounds": records,
            "next_before_seq": page[0].key.round_seq if more else None,
        }

    return await _reading(read())


# ── round ───────────────────────────────────────────────────────────────────


async def round_detail(
    db_read: DbRead | None, tenant: str | None, task_id: Any, pipeline_id: Any, round_seq: Any
) -> dict[str, Any]:
    """一条轮记录的详情（arguments 与 formatted 用详情态上限，自述给全文）。"""
    tenant = _require_tenant(tenant)
    task_id = _require_task_id(task_id)
    pipeline_id = _require_pipeline_id(pipeline_id)
    seq = _require_round_seq(round_seq)
    db_read = _require_db_read(db_read)

    async def read() -> dict[str, Any]:
        spans = await _rounds_of(db_read, tenant, task_id, pipeline_id)
        span = next((item for item in spans if item.key.round_seq == seq), None)
        if span is None:
            raise TrajectoryError(404, "round_not_found", "该管道没有这一轮")
        records = await _records_of(db_read, tenant, pipeline_id, [span], core.DETAIL_CAPS, None)
        return records[0]

    return await _reading(read())


__all__ = [
    "DEFAULT_LIMIT",
    "LIMIT_RANGE",
    "MAX_ID_LEN",
    "Scope",
    "TrajectoryError",
    "overview",
    "round_detail",
    "rounds",
]
