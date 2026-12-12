# @feature: FP-JUDGMENT 统一判断与验证体系 | @ci: python-coverage
"""C3 完成度探测的判定面载体：逐条 AC 进度清单 + 引用门裁决。

AC 依据：FP-JUDGMENT AC-5「检测在任务收尾执行」（draft，判据经考证与签发快照
10a7fb3ff 零变化——仅载体路径随 P4 三插件合并 task_reminder→tasks 改名）
+ M-ENGINE AC-1「状态与判定一致」（active，block）+ M-ENGINE AC-2「判定记录
可查」（active，block）。设计形态真值 docs/req/M-ENGINE/FP-JUDGMENT/design.md
§3.4：探测读本任务引用的功能点 AC，逐条查结论；无结论 → 该 AC 计入「未满足」；
检查结果 = AC 进度清单（每条 AC 标 满足/未满足/待人判 + 差什么）；探测器不产生
结论，语义类 AC 只查审查方结论是否存在且有效。

被测对象 = verdict.ac_progress / verdict.gate_referenced（探测纯函数面，
verdict.gate_completion 之上的引用子集叠层）。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_MODULE_PATH = Path(__file__).resolve().parent / "verdict.py"
_spec = importlib.util.spec_from_file_location("task_verdict_probe", _MODULE_PATH)
assert _spec is not None
assert _spec.loader is not None
verdict = importlib.util.module_from_spec(_spec)
sys.modules["task_verdict_probe"] = verdict
_spec.loader.exec_module(verdict)


def _ref(doc: str = "docs/req/M-ENGINE/FP-X/FP-X.md", ac: str = "AC-1") -> dict[str, str]:
    return {"doc": doc, "ac_id": ac}


def _v(ac_id: str, verdict_value: str, missing: list[str] | None = None) -> dict:
    return verdict.make_verdict(ac_id, "维度", verdict_value, missing)


# ── ac_progress：逐条进度清单 ──


def test_progress_pass_item_satisfied() -> None:
    """结论 pass 的引用 AC → 满足。"""
    refs = [_ref(ac="AC-5")]
    progress = verdict.ac_progress(refs, {"AC-5": _v("AC-5", "pass")})
    assert progress == [{"doc": refs[0]["doc"], "ac_id": "AC-5", "status": "pass", "missing": []}]


def test_progress_fail_item_carries_missing() -> None:
    """结论 fail 的引用 AC → 未满足 + 差什么（判定记录的 missing 透传）。"""
    progress = verdict.ac_progress(
        [_ref(ac="AC-8")], {"AC-8": _v("AC-8", "fail", ["载体缺位"])},
    )
    assert progress[0]["status"] == "fail"
    assert progress[0]["missing"] == ["载体缺位"]


def test_progress_needs_human_item_pending() -> None:
    """结论 needs_human 的引用 AC → 待人判（探测器不产生结论、不标人判——只读）。"""
    progress = verdict.ac_progress(
        [_ref(ac="AC-6")], {"AC-6": _v("AC-6", "needs_human", ["待人工审美判断"])},
    )
    assert progress[0]["status"] == "needs_human"
    assert progress[0]["missing"] == ["待人工审美判断"]


def test_progress_missing_verdict_counts_unsatisfied() -> None:
    """引用 AC 无结论 → 未满足（design §3.4：无结论计入未满足，不静默放行）。"""
    progress = verdict.ac_progress([_ref(ac="AC-5")], {})
    assert progress[0]["status"] == "fail"
    assert progress[0]["missing"] == ["无判定结论"]


def test_progress_only_referenced_acs_listed() -> None:
    """结论集里引用之外的 AC 不进清单（只读本任务引用的 AC）。"""
    progress = verdict.ac_progress(
        [_ref(ac="AC-1")],
        {"AC-1": _v("AC-1", "pass"), "AC-9": _v("AC-9", "fail", ["别的任务的 AC"])},
    )
    assert [p["ac_id"] for p in progress] == ["AC-1"]


def test_progress_empty_refs_empty_list() -> None:
    """无引用（旧任务形态）→ 空清单（门不设，行为兼容面）。"""
    assert verdict.ac_progress([], {"AC-1": _v("AC-1", "pass")}) == []


def test_progress_multiple_refs_ordered_by_refs() -> None:
    """清单按引用声明序排列（进度可见性的稳定序）。"""
    refs = [_ref(ac="AC-2"), _ref(ac="AC-1")]
    progress = verdict.ac_progress(
        refs, {"AC-1": _v("AC-1", "pass"), "AC-2": _v("AC-2", "pass")},
    )
    assert [p["ac_id"] for p in progress] == ["AC-2", "AC-1"]


# ── gate_referenced：引用门裁决 ──


def test_gate_all_pass_allows() -> None:
    """引用 AC 全部 pass → 放行（走既有完成收束链）。"""
    decision, progress = verdict.gate_referenced(
        [_ref(ac="AC-1"), _ref(ac="AC-2")],
        {"AC-1": _v("AC-1", "pass"), "AC-2": _v("AC-2", "pass")},
    )
    assert decision.allow_complete is True
    assert decision.hold is False
    assert all(p["status"] == "pass" for p in progress)


def test_gate_missing_verdict_blocks() -> None:
    """引用 AC 缺结论 → 不放行（无证据不是通过）。"""
    decision, _progress = verdict.gate_referenced(
        [_ref(ac="AC-5")], {"AC-5": _v("AC-5", "fail", ["无判定结论"])},
    )
    assert decision.allow_complete is False
    assert "AC-5" in decision.reason


@pytest.mark.parametrize("verdict_value", ["fail", "needs_human"])
def test_gate_non_pass_blocks_or_holds(verdict_value: str) -> None:
    """性质断言：fail → 阻断不挂起；needs_human → 挂起不合并（与 AC-5 同构）。"""
    decision, _progress = verdict.gate_referenced(
        [_ref(ac="AC-9")], {"AC-9": _v("AC-9", verdict_value)},
    )
    assert decision.allow_complete is False
    assert decision.hold is (verdict_value == "needs_human")


def test_gate_mixed_fail_dominates_hold() -> None:
    """fail 与 needs_human 并存 → 阻断优先（gate_completion 同语义）。"""
    decision, _progress = verdict.gate_referenced(
        [_ref(ac="AC-1"), _ref(ac="AC-6")],
        {"AC-1": _v("AC-1", "fail", ["差产物"]), "AC-6": _v("AC-6", "needs_human")},
    )
    assert decision.allow_complete is False
    assert decision.hold is False


def test_gate_unreferenced_verdicts_do_not_influence() -> None:
    """引用之外的结论不参与裁决（别的 AC 红不拦本任务）。"""
    decision, _progress = verdict.gate_referenced(
        [_ref(ac="AC-1")],
        {"AC-1": _v("AC-1", "pass"), "AC-9": _v("AC-9", "fail", ["他任务"])},
    )
    assert decision.allow_complete is True


def test_gate_no_refs_allows_trivially() -> None:
    """无引用 → 平凡放行（旧任务零行为变化——C3/C7 兼容面）。"""
    decision, progress = verdict.gate_referenced([], {"AC-1": _v("AC-1", "fail")})
    assert decision.allow_complete is True
    assert progress == []


def test_gate_no_bypass_param() -> None:
    """引用门签名无 bypass 形态参数（AC-5「无人可跳」同判据）。"""
    assert verdict.gate_has_bypass_param(verdict.gate_referenced) is False


# ── 容错边界（畸形输入不炸，按语义降级）──


def test_progress_ref_without_ac_id_skipped() -> None:
    """引用缺 ac_id（畸形引用面）→ 跳过该条，不产出空条目。"""
    progress = verdict.ac_progress(
        [{"doc": "docs/req/M-ENGINE/FP-X/FP-X.md"}, _ref(ac="AC-1")],
        {"AC-1": _v("AC-1", "pass")},
    )
    assert [p["ac_id"] for p in progress] == ["AC-1"]


def test_progress_invalid_verdict_value_treated_fail() -> None:
    """结论记录带域外 verdict 值（写面不可能产出的畸形）→ 按未满足处理。"""
    progress = verdict.ac_progress(
        [_ref(ac="AC-5")],
        {"AC-5": {"ac_id": "AC-5", "dimension": "维度", "verdict": "bogus",
                  "missing": [], "source": "review", "at": 0.0}},
    )
    assert progress[0]["status"] == "fail"
    assert progress[0]["missing"] == []
