"""C5 审查派发机制分流——按 AC 判定条件表执行者字段路由（M-ENGINE AC-5）。

设计真值：docs/req/M-ENGINE/FP-JUDGMENT/design.md §3.3（三种执行者的落点）
+ FP-JUDGMENT AC-9 环②（派审查：按层派人，派谁审什么不因 agent/人而异形）。
落点判断（P5 切片 C）：分流读面在 **task_submit 提交期**——C1 已归一 ac_refs
的同一切面（repo_root 在手），对每个引用 AC 解析其判定条件表的「执行者」列，
产出分流计划随 kickoff 消息进执行链；写面在 task_evaluate
``record_ac_verdicts``（审查方/执行方逐 AC 结论落账，经 verdict.write_ac_verdicts
单一写面落任务评估记录位 ``verdict.STATE_KEY``）。

路由规则（fail-safe 方向，宁严勿松）：

- 任一行执行者含「人类」→ ``human``（变更审查阶段不找人，标 needs_human 挂起）；
- 否则任一行含「模型」→ ``model``（派领域 reviewer，reviewer 逐 AC 产出结论）；
- 否则解析到执行者且全为「代码」→ ``code``（闸机械执法，不派审查代理）；
- 判定条件表缺席 / 执行者列缺席 / token 未知 / 文档不可读 / 仓库根不可用 →
  一律 ``model``（保守 = 派审查，与现行固定派行为同向，不因解析失败漏审）。
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# AC 段标题行（### AC-n 标题文本）——与 acceptance._AC_HEADING_RE 同口径
_AC_HEADING_RE = re.compile(r"^###\s+AC[-_ ]?(\d+)(?:\s|$)", re.MULTILINE)

# 路由常量（外部消费面用字面量比对，故集中声明防漂移）
ROUTE_CODE = "code"
ROUTE_MODEL = "model"
ROUTE_HUMAN = "human"

# 执行者 token → 权重（值越大越严；路由取该 AC 全部行执行者的最严值）
_EXECUTOR_WEIGHT = {ROUTE_CODE: 0, ROUTE_MODEL: 1, ROUTE_HUMAN: 2}

# 判定条件表执行者列表头
_EXECUTOR_HEADER = "执行者"

# 路由键 → 规范执行者名（计划输出面用；装饰形态 token 归一到这三名）
_ROUTE_CANONICAL = {ROUTE_CODE: "代码", ROUTE_MODEL: "模型", ROUTE_HUMAN: "人类"}


def _split_executor_tokens(cell: str) -> list[str]:
    """执行者格 → token 列表（按分隔符切：空白、斜杠、顿号、逗号、分号、加号）。"""
    return [t for t in re.split(r"[\s/、,，;；+＋]+", cell.strip()) if t]


def _token_route(token: str) -> str | None:
    """单 token → 路由权重键；未知 token 返回 None（不猜测）。"""
    if "代码" in token:
        return ROUTE_CODE
    if "模型" in token:
        return ROUTE_MODEL
    if "人类" in token or token == "人":
        return ROUTE_HUMAN
    return None


def _cell_routes(cell: str) -> list[str]:
    """执行者格 → 去重路由键列表（保持 token 出现序）。"""
    out: list[str] = []
    for token in _split_executor_tokens(cell):
        route = _token_route(token)
        if route is not None and route not in out:
            out.append(route)
    return out


def _ac_section(text: str, ac_id: str) -> str | None:
    """功能点主文 → 该 AC 的段切片（下一个 ### 标题为界）；找不到返回 None。"""
    m = re.match(r"^AC-(\d+)$", ac_id)
    if m is None:
        return None
    want = int(m.group(1))
    matches = list(_AC_HEADING_RE.finditer(text))
    for i, hit in enumerate(matches):
        if int(hit.group(1)) != want:
            continue
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        return text[hit.start():end]
    return None


def _executor_column(section: str) -> Iterator[str]:
    """AC 段 → 判定条件表执行者列的格子值列表（按行序）；表/列缺席返回空。"""
    lines = section.splitlines()
    i = 0
    while i < len(lines):
        if lines[i].lstrip().startswith("|"):
            # 连续表格行成组；首行为表头
            block: list[str] = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                block.append(lines[i])
                i += 1
            header = [c.strip() for c in block[0].strip().strip("|").split("|")]
            if _EXECUTOR_HEADER in header:
                col = header.index(_EXECUTOR_HEADER)
                for row in block[1:]:
                    cells = [c.strip() for c in row.strip().strip("|").split("|")]
                    # 分隔行（---）与短行跳过
                    if len(cells) > col and not set(cells[col]) <= {"-", ":", ""}:
                        yield cells[col]
        else:
            i += 1


def _route_for_section(section: str) -> tuple[list[str], str]:
    """AC 段 → (规范执行者名并集, 路由)。无执行者证据 → model（安全默认）。

    执行者名 = 路由键回映射的规范名（代码/模型/人类），不透传原始 token——
    装饰形态（如「代码（断言）」）归一后进计划，展示与断言面才稳定。
    """
    found: list[str] = []
    best: int | None = None
    for cell in _executor_column(section):
        routes = _cell_routes(cell)
        if not routes:
            continue
        for route in routes:
            if route not in found:
                found.append(route)
        weight = max(_EXECUTOR_WEIGHT[r] for r in routes)
        best = weight if best is None else max(best, weight)
    if best is None:
        return [], ROUTE_MODEL
    for route, weight in _EXECUTOR_WEIGHT.items():
        if weight == best:
            return found, route
    return [], ROUTE_MODEL  # pragma: no cover — 权重表完备，不可达


def classify_refs(
    refs: list[dict[str, Any]] | None,
    repo_root: Path | None,
) -> list[dict[str, Any]]:
    """引用清单 → 逐 AC 分流计划（``[{"doc","ac_id","executors","route"}]``）。

    Args:
        refs: 本任务引用的功能点 AC（task_submit ac_refs 归一形态）；
            空 = 无引用（旧任务形态，空计划——分流不设，行为兼容面）。
        repo_root: 仓库根（判定条件表读取基准）；None = 仓库根不可用的文档化
            降级（计划照常产出，路由一律 model——读面降级不静默当代码执行者）。

    Returns:
        按引用声明序排列的计划。文档不可读/段缺失/表缺席 → executors=[]、
        route=model（fail-safe：解析不了不等于不需要审）。
    """
    out: list[dict[str, Any]] = []
    for ref in refs or []:
        ac_id = str(ref.get("ac_id") or "")
        if not ac_id:
            continue
        doc = str(ref.get("doc") or "")
        executors: list[str] = []
        route = ROUTE_MODEL
        if repo_root is not None and doc:
            text = _read_doc(repo_root, doc)
            if text is not None:
                section = _ac_section(text, ac_id)
                if section is not None:
                    found, route = _route_for_section(section)
                    executors = [_ROUTE_CANONICAL[r] for r in found]
        out.append({"doc": doc, "ac_id": ac_id, "executors": executors, "route": route})
    return out


def _read_doc(repo_root: Path, rel: str) -> str | None:
    """读功能点主文；缺文件/读失败返回 None（调用方按 model 路由降级）。"""
    try:
        return (repo_root / rel).read_text(encoding="utf-8")
    except OSError:
        return None


# 路由 → 可读去向（kickoff/记录回执共用一份文案语料，防双处漂移）
_ROUTE_LABELS = {
    ROUTE_CODE: "闸机械执法（不派审查代理）",
    ROUTE_MODEL: "派审查方逐 AC 结论落账",
    ROUTE_HUMAN: "待人判（needs_human 挂起）",
}


def format_plan_lines(entries: list[dict[str, Any]]) -> list[str]:
    """分流计划 → 逐行可读文本（task_submit kickoff 消息段）。

    每行形态：``  - AC-n（doc）：<路由去向>``；空计划 → 空行集（旧任务零文案）。
    """
    lines: list[str] = []
    for entry in entries or []:
        route = str(entry.get("route") or ROUTE_MODEL)
        label = _ROUTE_LABELS.get(route, route)
        lines.append(f"  - {entry.get('ac_id')}（{entry.get('doc') or ''}）：{label}")
    return lines


def plan_metadata(entries: list[dict[str, Any]]) -> dict[str, list[str]]:
    """分流计划 → 三路由分组（提交结果 metadata 的结构化证据面）。"""
    groups: dict[str, list[str]] = {ROUTE_CODE: [], ROUTE_MODEL: [], ROUTE_HUMAN: []}
    for entry in entries or []:
        route = str(entry.get("route") or ROUTE_MODEL)
        groups.setdefault(route, []).append(str(entry.get("ac_id") or ""))
    return groups
