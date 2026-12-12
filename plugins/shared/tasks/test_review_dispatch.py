# @feature: FP-JUDGMENT 统一判断与验证体系 | @ci: python-coverage
"""C5 机制分流：审查派发按 AC 判定条件表执行者字段路由（review_dispatch）。

AC 依据：FP-JUDGMENT AC-9「审查流程统一且覆盖三层」（active，block）环②
「派审查：按层派人」+ M-ENGINE AC-5「变更审查派发按 AC 标明的执行者派」
（active，block：代码不派审查代理、模型派 reviewer、人类标 needs_human）。
设计形态真值 docs/req/M-ENGINE/FP-JUDGMENT/design.md §3.3（三种执行者的落点）：
代码 → 闸机械执法（exit code → 门禁红绿，零 LLM）；模型 → 派 reviewer 产
结构化结论；人类 → 变更审查阶段不调用，只标 needs_human 挂起。

路由规则（fail-safe 方向）：人类 > 模型 > 代码（最严优先）；判定条件表缺席/
执行者列缺席/文档不可读/仓库根不可用 → 一律落 model（保守 = 派审查，与现行
固定派行为同向，不因解析失败漏审）。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_DIR = Path(__file__).resolve().parent
_SHARED = _DIR.parent
for _d in (_DIR, _SHARED):
    if str(_d) not in sys.path:
        sys.path.insert(0, str(_d))


def _load(name: str, filename: str) -> object:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _DIR / filename)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_mod = _load("task_review_dispatch_mod", "review_dispatch.py")

classify_refs = _mod.classify_refs  # type: ignore[attr-defined]
format_plan_lines = _mod.format_plan_lines  # type: ignore[attr-defined]
plan_metadata = _mod.plan_metadata  # type: ignore[attr-defined]

_DOC_REL = "docs/req/M-ENGINE/FP-X/FP-X.md"

_TABLE_HEADER = "| 维度 | 契约 | 执行者 | 载体 | 阻断 |\n|---|---|---|---|---|\n"


def _ac_section(ac_num: int, title: str, body: str) -> str:
    return f"### AC-{ac_num} {title}\n\n**需求描述**\n\n{title}的需求描述。\n\n{body}\n\n"


def _table(rows: list[str]) -> str:
    return "**判定条件**\n\n" + _TABLE_HEADER + "".join(f"{r}\n" for r in rows)


def _doc(tmp_path: Path, text: str) -> Path:
    p = tmp_path / _DOC_REL
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _doc_many_acs(tmp_path: Path, sections: list[str]) -> Path:
    front = "---\ntype: feature\n---\n\n# FP-X\n\n"
    return _doc(tmp_path, front + "".join(sections))


def _ref(ac: str = "AC-1", doc: str = _DOC_REL) -> dict[str, str]:
    return {"doc": doc, "ac_id": ac}


def _routes(entries: list[dict]) -> dict[str, str]:
    return {e["ac_id"]: e["route"] for e in entries}


# ── 路由基本三分 ──


def test_all_code_rows_route_code(tmp_path: Path) -> None:
    """执行者列全代码 → code（闸机械执法，不派审查代理——M-ENGINE AC-5）。"""
    _doc_many_acs(tmp_path, [_ac_section(1, "代码 AC", _table(["| 断言 | foo | 代码 | tests/t.py | block |"]))])
    plan = classify_refs([_ref("AC-1")], tmp_path)
    assert plan[0]["route"] == "code"
    assert plan[0]["executors"] == ["代码"]


def test_model_row_routes_model(tmp_path: Path) -> None:
    """任一行执行者模型 → model（派领域 reviewer 逐 AC 结论）。"""
    _doc_many_acs(tmp_path, [_ac_section(2, "模型 AC", _table(["| 同步文档 | foo | 模型 | 判定记录 | warn |"]))])
    assert _routes(classify_refs([_ref("AC-2")], tmp_path)) == {"AC-2": "model"}


def test_human_row_routes_human(tmp_path: Path) -> None:
    """任一行执行者人类 → human（needs_human 挂起待人判）。"""
    _doc_many_acs(tmp_path, [_ac_section(3, "人类 AC", _table(["| 手感 | foo | 人类 | 判断卡 | warn |"]))])
    assert _routes(classify_refs([_ref("AC-3")], tmp_path)) == {"AC-3": "human"}


# ── 组合形态与优先级（性质断言：人类 > 模型 > 代码）──


@pytest.mark.parametrize(
    ("cell", "expected_route", "expected_executors"),
    [
        ("代码 + 模型", "model", ["代码", "模型"]),
        ("代码 / 模型", "model", ["代码", "模型"]),
        ("模型 / 人", "human", ["模型", "人类"]),
        ("模型 / 人类", "human", ["模型", "人类"]),
        ("代码", "code", ["代码"]),
        ("代码（断言）", "code", ["代码"]),
    ],
)
def test_combined_cell_forms(
    tmp_path: Path, cell: str, expected_route: str, expected_executors: list[str]
) -> None:
    """同一执行者格的组合写法逐形态解析；token 并集定路由。"""
    _doc_many_acs(tmp_path, [_ac_section(4, "组合 AC", _table([f"| 维 | foo | {cell} | 载体 | block |"]))])
    plan = classify_refs([_ref("AC-4")], tmp_path)
    assert plan[0]["route"] == expected_route
    assert plan[0]["executors"] == expected_executors


def test_route_precedence_human_dominates(tmp_path: Path) -> None:
    """代码行 + 人类行并存 → human（最严执行者优先，宁严勿松）。"""
    rows = ["| 机械 | foo | 代码 | tests/t.py | block |", "| 手感 | bar | 人类 | 判断卡 | warn |"]
    _doc_many_acs(tmp_path, [_ac_section(5, "混合 AC", _table(rows))])
    assert _routes(classify_refs([_ref("AC-5")], tmp_path)) == {"AC-5": "human"}


def test_route_precedence_model_dominates_code(tmp_path: Path) -> None:
    """代码行 + 模型行并存 → model。"""
    rows = ["| 机械 | foo | 代码 | tests/t.py | block |", "| 同步 | bar | 模型 | 判定记录 | warn |"]
    _doc_many_acs(tmp_path, [_ac_section(6, "混模 AC", _table(rows))])
    assert _routes(classify_refs([_ref("AC-6")], tmp_path)) == {"AC-6": "model"}


# ── 安全默认（fail-safe：解析不了 → model，与现行固定派同向）──


def test_missing_judgment_table_defaults_model(tmp_path: Path) -> None:
    """AC 段无判定条件表 → model（保守 = 派审查，不因文档缺表漏审）。"""
    _doc_many_acs(tmp_path, [_ac_section(7, "无表 AC", "只有需求描述，没有判定条件表。")])
    plan = classify_refs([_ref("AC-7")], tmp_path)
    assert plan[0]["route"] == "model"
    assert plan[0]["executors"] == []


def test_table_without_executor_column_defaults_model(tmp_path: Path) -> None:
    """判定条件表无执行者列 → model（列缺席不等于代码执行者）。"""
    table = "**判定条件**\n\n| 维度 | 契约 |\n|---|---|\n| 断言 | foo |\n"
    _doc_many_acs(tmp_path, [_ac_section(8, "无列 AC", table)])
    plan = classify_refs([_ref("AC-8")], tmp_path)
    assert plan[0]["route"] == "model"


def test_missing_doc_defaults_model(tmp_path: Path) -> None:
    """引用文档不存在 → model（读面降级不静默当代码）。"""
    plan = classify_refs([_ref("AC-1", doc="docs/req/M-ENGINE/FP-GONE/FP-GONE.md")], tmp_path)
    assert plan[0]["route"] == "model"


def test_repo_root_none_defaults_model() -> None:
    """仓库根不可用（文档化降级）→ 全部 model（形态照常产出，不判 code）。"""
    plan = classify_refs([_ref("AC-1"), _ref("AC-2")], None)
    assert all(e["route"] == "model" for e in plan)


def test_unknown_executor_token_defaults_model(tmp_path: Path) -> None:
    """执行者格是未知 token（解析不出任何已知执行者）→ model。"""
    _doc_many_acs(tmp_path, [_ac_section(9, "怪值 AC", _table(["| 断言 | foo | 未知执行者 | 载体 | block |"]))])
    assert _routes(classify_refs([_ref("AC-9")], tmp_path)) == {"AC-9": "model"}


# ── 形态边界 ──


def test_empty_refs_empty_plan() -> None:
    """无引用（旧任务形态）→ 空计划（C5 分流不设，行为兼容面）。"""
    assert classify_refs([], None) == []


def test_plan_preserves_refs_order(tmp_path: Path) -> None:
    """计划按引用声明序排列（与 ac_progress 同序语义）。"""
    sections = [
        _ac_section(2, "乙", _table(["| a | f | 模型 | 载 | warn |"])),
        _ac_section(1, "甲", _table(["| a | f | 代码 | 载 | block |"])),
    ]
    _doc_many_acs(tmp_path, sections)
    plan = classify_refs([_ref("AC-2"), _ref("AC-1")], tmp_path)
    assert [e["ac_id"] for e in plan] == ["AC-2", "AC-1"]


def test_two_docs_parsed_independently(tmp_path: Path) -> None:
    """多文档引用互不串段（AC 编号按各自文档切片解析）。"""
    other = "docs/req/M-ENGINE/FP-Y/FP-Y.md"
    p = tmp_path / other
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "---\ntype: feature\n---\n\n"
        + _ac_section(1, "乙文档", _table(["| a | f | 人类 | 载 | warn |"])),
        encoding="utf-8",
    )
    _doc_many_acs(tmp_path, [_ac_section(1, "甲文档", _table(["| a | f | 代码 | 载 | block |"]))])
    plan = classify_refs([_ref("AC-1", _DOC_REL), _ref("AC-1", other)], tmp_path)
    assert [e["route"] for e in plan] == ["code", "human"]


def test_next_heading_bounds_section(tmp_path: Path) -> None:
    """AC 段以下一个 ### 标题为界（不吞并后续 AC 的表）。"""
    sections = [
        _ac_section(1, "甲", _table(["| a | f | 代码 | 载 | block |"])),
        _ac_section(2, "乙", _table(["| a | f | 模型 | 载 | warn |"])),
    ]
    _doc_many_acs(tmp_path, sections)
    plan = classify_refs([_ref("AC-1"), _ref("AC-2")], tmp_path)
    assert [e["route"] for e in plan] == ["code", "model"]


def test_doc_without_feature_frontmatter_still_parsed(tmp_path: Path) -> None:
    """无 frontmatter 的文档不阻断解析（读面尽力；frontmatter 校验归提交期）。"""
    _doc(tmp_path, _ac_section(1, "裸文档", _table(["| a | f | 代码 | 载 | block |"])))
    assert _routes(classify_refs([_ref("AC-1")], tmp_path)) == {"AC-1": "code"}


# ── 展示面 ──


def test_format_plan_lines_renders_routes(tmp_path: Path) -> None:
    """计划 → 逐行可读文本：每行带 AC 编号与路由去向。"""
    sections = [
        _ac_section(1, "甲", _table(["| a | f | 代码 | 载 | block |"])),
        _ac_section(2, "乙", _table(["| a | f | 模型 | 载 | warn |"])),
        _ac_section(3, "丙", _table(["| a | f | 人类 | 载 | warn |"])),
    ]
    _doc_many_acs(tmp_path, sections)
    lines = format_plan_lines(classify_refs([_ref("AC-1"), _ref("AC-2"), _ref("AC-3")], tmp_path))
    assert len(lines) == 3
    assert "AC-1" in lines[0]
    assert "机械" in lines[0]
    assert "AC-2" in lines[1]
    assert "审查" in lines[1]
    assert "AC-3" in lines[2]
    assert "待人判" in lines[2]


def test_format_plan_lines_empty() -> None:
    """空计划 → 空行集（旧任务零文案变化）。"""
    assert format_plan_lines([]) == []


def test_plan_metadata_groups_routes(tmp_path: Path) -> None:
    """结构化分组：三路由各自的 AC 编号清单（提交结果 metadata 用）。"""
    sections = [
        _ac_section(1, "甲", _table(["| a | f | 代码 | 载 | block |"])),
        _ac_section(2, "乙", _table(["| a | f | 模型 | 载 | warn |"])),
        _ac_section(3, "丙", _table(["| a | f | 人类 | 载 | warn |"])),
    ]
    _doc_many_acs(tmp_path, sections)
    meta = plan_metadata(classify_refs([_ref("AC-1"), _ref("AC-2"), _ref("AC-3")], tmp_path))
    assert meta == {"code": ["AC-1"], "model": ["AC-2"], "human": ["AC-3"]}


# ── 守卫分支（fail-closed 边界全覆盖）──


def test_malformed_ac_id_falls_model(tmp_path: Path) -> None:
    """ac_id 非 AC-n 形态（畸形引用面）→ 段切片拿不到 → model 安全默认。"""
    _doc_many_acs(tmp_path, [_ac_section(1, "甲", _table(["| a | f | 代码 | 载 | block |"]))])
    plan = classify_refs([_ref("bogus-1")], tmp_path)
    assert plan[0]["route"] == "model"


def test_ac_absent_from_doc_falls_model(tmp_path: Path) -> None:
    """AC 编号在文档里不存在 → 段找不到 → model 安全默认（不当代码执行者）。"""
    _doc_many_acs(tmp_path, [_ac_section(1, "甲", _table(["| a | f | 代码 | 载 | block |"]))])
    assert _routes(classify_refs([_ref("AC-99")], tmp_path)) == {"AC-99": "model"}


def test_ref_without_ac_id_skipped(tmp_path: Path) -> None:
    """引用缺 ac_id（畸形）→ 跳过该条不产出空计划项。"""
    _doc_many_acs(tmp_path, [_ac_section(1, "甲", _table(["| a | f | 代码 | 载 | block |"]))])
    plan = classify_refs([{"doc": _DOC_REL}, _ref("AC-1")], tmp_path)
    assert [e["ac_id"] for e in plan] == ["AC-1"]
