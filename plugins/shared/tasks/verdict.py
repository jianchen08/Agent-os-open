"""AC 判定结果落点——复用现有评估记录位（FP-JUDGMENT AC-10）。

落点契约（设计真值 docs/req/M-ENGINE/FP-JUDGMENT/design.md §3.3）：

- **落点复用**：判定结论写入 pipeline-state 写面 ``evaluation.ac_verdicts`` 键位
  ——现有评估记录命名空间（evaluation.*），不新建表、不另起存储面；
- **逐条可查**：按任务 id（== pipeline_id）查出每条 AC 的结论与缺失项；
- **单一写面**：判定结论只经本模块 ``write_ac_verdicts`` 落记录
  （写面 = pipeline-state.update capability 注入），无旁路写入；
- **AC-5 收尾门控**：``gate_completion`` 按逐条结论裁决——全 pass 才允许
  completed；有 needs_human 挂起不合并；fail 阻断完成。签名无 bypass 参数，
  执行者无任何参数/配置可绕过（AC-5「无人可跳」）。

verdict 记录结构（单条）::

    {
        "ac_id": "AC-5",            # AC 编号
        "dimension": "全绿才完成",   # 判定条件维度
        "verdict": "pass",          # pass | fail | needs_human
        "missing": ["…差什么"],      # 未满足时的缺失项（pass 为空）
        "source": "gate",           # 结论来源：gate | review | human
        "at": 1765300000.0,         # 记录时间（epoch 秒）
    }

存储形态：整批列表落 ``evaluation.ac_verdicts`` 一个键位（管道 state 单值键，
不展开为多键、不建索引结构）。
"""

from __future__ import annotations

import inspect
import time
from typing import Any

# 判定结论合法值域（fail-closed：域外值在写面即拒）
VERDICT_VALUES = ("pass", "fail", "needs_human")
# 结论合法来源（写面校验：探测器不产生结论、不标 needs_human——design §3.4/§3.6）
VERDICT_SOURCES = ("gate", "review", "human")

STATE_KEY = "evaluation.ac_verdicts"


def make_verdict(
    ac_id: str,
    dimension: str,
    verdict: str,
    missing: list[str] | None = None,
    source: str = "gate",
    at: float | None = None,
) -> dict[str, Any]:
    """构造单条 verdict 记录（fail-closed：非法值域/来源直接抛 ValueError）。"""
    if verdict not in VERDICT_VALUES:
        raise ValueError(f"非法判定结论: {verdict!r}（合法值域 {VERDICT_VALUES}）")
    if source not in VERDICT_SOURCES:
        raise ValueError(f"非法结论来源: {source!r}（合法值域 {VERDICT_SOURCES}）")
    if not ac_id:
        raise ValueError("ac_id 不得为空")
    return {
        "ac_id": ac_id,
        "dimension": dimension,
        "verdict": verdict,
        "missing": list(missing or []),
        "source": source,
        "at": at if at is not None else time.time(),
    }


async def write_ac_verdicts(
    pipeline_id: str,
    verdicts: list[dict[str, Any]],
    writer: Any,
) -> bool:
    """判定结论落记录——现有评估记录位（evaluation.ac_verdicts），唯一写入口。

    writer 为 pipeline-state 写面（注入形态同 task_evaluate._write_task_state：
    ``await writer(task_id, fields)``）。写失败返回 False（调用方决定是否阻断）
    ——判定结论落账是收尾门控承重面，False 必须被调用方检查。
    """
    if writer is None:
        return False
    fields = {STATE_KEY: list(verdicts)}
    try:
        await writer(pipeline_id, fields)
    except Exception:  # noqa: BLE001 — 写面异常如实回告，不伪装成功
        return False
    return True


def read_ac_verdicts(state: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """按任务 id 读逐条结论（state = 聚合读取器取回的本管道 state 切片）。

    返回 ``{ac_id: verdict_record}``（同 AC 多维度时后写覆盖前写——键即 ac_id，
    覆盖语义 = 同一条 AC 最新结论生效）。state 缺键/为空 → 空表。
    """
    if not state:
        return {}
    raw = state.get(STATE_KEY)
    if not isinstance(raw, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in raw:
        if isinstance(item, dict) and item.get("ac_id"):
            out[str(item["ac_id"])] = item
    return out


def missing_items(verdicts: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    """逐条缺失项视图：``{ac_id: [差什么]}``（pass 条目不出现）。"""
    return {
        ac_id: list(rec.get("missing") or [])
        for ac_id, rec in verdicts.items()
        if rec.get("verdict") != "pass"
    }


class GateDecision:
    """收尾门控裁决（AC-5）：不可变的结论三元组。"""

    __slots__ = ("allow_complete", "hold", "reason")

    def __init__(self, allow_complete: bool, hold: bool, reason: str) -> None:
        self.allow_complete = allow_complete
        self.hold = hold
        self.reason = reason

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, GateDecision):
            return NotImplemented
        return (self.allow_complete, self.hold, self.reason) == (
            other.allow_complete,
            other.hold,
            other.reason,
        )

    def __hash__(self) -> int:
        return hash((self.allow_complete, self.hold, self.reason))

    def __repr__(self) -> str:  # pragma: no cover — 诊断用
        return (
            f"GateDecision(allow_complete={self.allow_complete}, "
            f"hold={self.hold}, reason={self.reason!r})"
        )


def gate_completion(verdicts: dict[str, dict[str, Any]]) -> GateDecision:
    """收尾门控：逐条 AC 结论裁决任务能否 completed（AC-5 全绿才完成）。

    - 空判定集 → 不放行（无证据不是通过）；
    - 任一 fail → 不放行、不挂起（阻断完成，返工）；
    - 非 fail 中有 needs_human → 挂起（不合并主干，人判后再走完成）；
    - 全部 pass → 放行。

    **签名无 bypass 参数**（AC-5「无人可跳」）：函数只吃结论集，不存在任何
    参数或配置能改变裁决——绕过唯一途径是改判定结论本身（那要走审查方写面，
    不是执行者参数面）。
    """
    if not verdicts:
        return GateDecision(False, False, "无判定结论，不得视为完成")
    has_fail = any(r.get("verdict") == "fail" for r in verdicts.values())
    if has_fail:
        bad = sorted(k for k, r in verdicts.items() if r.get("verdict") == "fail")
        return GateDecision(False, False, f"AC 未全满足: {', '.join(bad)}")
    needs_human = sorted(
        k for k, r in verdicts.items() if r.get("verdict") == "needs_human"
    )
    if needs_human:
        return GateDecision(False, True, f"待人判项挂起: {', '.join(needs_human)}")
    return GateDecision(True, False, "AC 全部满足")


def gate_has_bypass_param(func: Any = gate_completion) -> bool:
    """机械面：门控函数签名是否存在任何 bypass/override/skip 形态参数。

    AC-5「无人可跳」的代码执行者载体之一——签名面即契约面，出现可绕参数即违例。
    """
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return True  # 不可内省视为存在绕过面（fail-closed）
    for name in sig.parameters:
        low = name.lower()
        if any(k in low for k in ("bypass", "override", "skip", "force", "allow_")):
            return True
    return False


# ── 完成度探测（C3）：读本任务引用的 AC，逐条查结论 ──
#
# 设计形态真值 docs/req/M-ENGINE/FP-JUDGMENT/design.md §3.4：
# - 探测读本任务引用的功能点 AC（引用面 = task_submit 的 ac_refs，M-ENGINE AC-2）；
# - 逐条查结论，无结论 → 该 AC 计入「未满足」；
# - 检查结果 = AC 进度清单：每条 AC 标 满足/未满足/待人判 + 差什么；
# - 探测器不产生结论、不派 agent——语义类 AC 只查审查方结论是否存在且有效。


def ac_progress(
    refs: list[dict[str, Any]] | None,
    verdicts: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """逐条 AC 进度清单（design §3.4）。

    Args:
        refs: 本任务引用的功能点 AC（``[{"doc","ac_id"}]``，task_submit ac_refs
            归一形态）；空 = 无引用（旧任务形态，清单为空）。
        verdicts: ``read_ac_verdicts`` 的逐条结论（{ac_id: 记录}）。

    Returns:
        按引用声明序排列的清单：``[{"doc","ac_id","status","missing"}]``——
        status ∈ pass（满足）/ fail（未满足）/ needs_human（待人判）；
        引用 AC 无结论 → fail + missing=["无判定结论"]（不静默放行）；
        结论集里引用之外的 AC 不进清单（只读本任务引用的 AC）。
    """
    out: list[dict[str, Any]] = []
    for ref in refs or []:
        ac_id = str(ref.get("ac_id") or "")
        if not ac_id:
            continue
        record = verdicts.get(ac_id)
        if record is None:
            out.append(
                {
                    "doc": str(ref.get("doc") or ""),
                    "ac_id": ac_id,
                    "status": "fail",
                    "missing": ["无判定结论"],
                }
            )
            continue
        status = record.get("verdict")
        if status not in VERDICT_VALUES:
            status = "fail"
        out.append(
            {
                "doc": str(ref.get("doc") or ""),
                "ac_id": ac_id,
                "status": status,
                "missing": list(record.get("missing") or []),
            }
        )
    return out


def gate_referenced(
    refs: list[dict[str, Any]] | None,
    verdicts: dict[str, dict[str, Any]],
) -> tuple[GateDecision, list[dict[str, Any]]]:
    """引用门裁决（C3 收尾探测 / C7 合并门对齐共用的判定面）。

    对**本任务引用的 AC 子集**跑 ``gate_completion``：引用 AC 无结论视作 fail
    （缺结论 = 未满足，缺证据不放行）。引用之外的结论不参与裁决——别的 AC 红
    不拦本任务。

    Returns:
        (裁决, 进度清单)。无引用 → 平凡放行（旧任务零行为变化——兼容面）；
        裁决语义与 AC-5 门控同构：全 pass 放行 / fail 阻断 / needs_human 挂起。

    **签名无 bypass 参数**（AC-5「无人可跳」同判据）。
    """
    progress = ac_progress(refs, verdicts)
    if not progress:
        return GateDecision(True, False, "任务未引用功能点 AC，无引用门"), []
    gated: dict[str, dict[str, Any]] = {}
    for item in progress:
        ac_id = item["ac_id"]
        if item["status"] == "pass":
            gated[ac_id] = make_verdict(ac_id, "引用 AC", "pass", source="gate")
        elif item["status"] == "needs_human":
            gated[ac_id] = make_verdict(
                ac_id, "引用 AC", "needs_human", item["missing"], source="gate",
            )
        else:
            gated[ac_id] = make_verdict(
                ac_id, "引用 AC", "fail", item["missing"], source="gate",
            )
    decision = gate_completion(gated)
    if decision.allow_complete:
        decision = GateDecision(True, False, "引用 AC 全部满足")
    return decision, progress


#: 进度状态 → 可读标签（收尾提醒与合并门错误信封共用一份文案语料）
_STATUS_LABELS = {"pass": "满足", "needs_human": "待人判", "fail": "未满足"}


def format_progress_lines(progress: list[dict[str, Any]]) -> list[str]:
    """进度清单 → 逐行可读文本（C3 提醒与 C7 错误信封共用，防双处漂移）。

    每行形态：``  <序>. AC-n（doc）<状态>：<差什么>``——状态 ∈ 满足/待人判/
    未满足（design §3.4 进度清单语义）；missing 空则省冒号段。
    """
    lines: list[str] = []
    for i, item in enumerate(progress, 1):
        status = _STATUS_LABELS.get(str(item.get("status")), "未满足")
        missing = "；".join(str(m) for m in item.get("missing") or [])
        head = f"  {i}. {item.get('ac_id')}（{item.get('doc') or ''}）{status}"
        lines.append(f"{head}：{missing}" if missing else head)
    return lines
