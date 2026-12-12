# @feature: FP-JUDGMENT 统一判断与验证体系 | @vision: V2 全能闭环 | @ci: python-coverage
"""AC-5 收尾门控载体（FP-JUDGMENT AC-5「检测在任务收尾执行」）。

三个具名测试**必须是模块级函数**——功能点文档载体路径写死
``test_ac_gate.py::blocks_incomplete`` / ``::holds_when_needs_human`` /
``::no_bypass_param``，judgment_gate 的 func_exists 只解析模块级 ``def <name>(``
（ac-judgment-coverage 棘轮执法，类内方法解析不到即 carrier_not_test 违例）。

- ``blocks_incomplete``（全绿才完成）：AC 未全满足时任务状态不得为 completed；
- ``holds_when_needs_human``（挂起不合并）：有 needs_human 项时任务挂起、不合并主干；
- ``no_bypass_param``（无人可跳）：执行者无法通过任何参数或配置绕过该检查。

被测对象 = verdict.gate_completion（判定面收尾门控裁决函数，AC-10 落点基建同体）。
既有完成判定（评估证据层）之上的 AC 粒度叠层，design.md §3.4.1。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_MODULE_PATH = Path(__file__).resolve().parent / "verdict.py"
_spec = importlib.util.spec_from_file_location("task_reminder_verdict", _MODULE_PATH)
assert _spec is not None
assert _spec.loader is not None
verdict = importlib.util.module_from_spec(_spec)
sys.modules["task_reminder_verdict"] = verdict
_spec.loader.exec_module(verdict)


def _pass(ac_id: str = "AC-1") -> dict:
    return verdict.make_verdict(ac_id, "维度", "pass")


def blocks_incomplete() -> None:
    """AC-5「全绿才完成」：任一 AC 判 fail → 门控不放行（completed 不可达）。"""
    d = verdict.gate_completion(
        {
            "AC-1": _pass("AC-1"),
            "AC-2": verdict.make_verdict("AC-2", "维度", "fail", ["差产物 x"]),
        }
    )
    assert d.allow_complete is False
    assert "AC-2" in d.reason


def blocks_incomplete_empty_verdicts() -> None:
    """空判定集 → 不放行（无证据不是通过，防静默放行）。"""
    assert verdict.gate_completion({}).allow_complete is False


@pytest.mark.parametrize("bad_verdict", ["fail", "needs_human", "unknown"])
def blocks_incomplete_non_pass_param(bad_verdict: str) -> None:
    """性质断言：任何非全 pass 判定集都不放行（全绿才完成的排他面）。"""
    if bad_verdict == "unknown":
        with pytest.raises(ValueError, match="非法判定结论"):
            verdict.make_verdict("AC-9", "维度", bad_verdict)
        return  # 域外值在写面即拒，不产生结论记录
    d = verdict.gate_completion({"AC-9": verdict.make_verdict("AC-9", "维度", bad_verdict)})
    assert d.allow_complete is False


def blocks_incomplete_all_pass_allows() -> None:
    """全部 pass → 放行（正向对照，闸不是恒红）。"""
    d = verdict.gate_completion({"AC-1": _pass("AC-1"), "AC-2": _pass("AC-2")})
    assert d.allow_complete is True
    assert d.hold is False


def holds_when_needs_human() -> None:
    """AC-5「挂起不合并」：待人判项 → hold=True 且不放行（人判后再走完成）。"""
    d = verdict.gate_completion(
        {
            "AC-1": _pass("AC-1"),
            "AC-6": verdict.make_verdict("AC-6", "维度", "needs_human", ["待人工审美判断"]),
        }
    )
    assert d.hold is True
    assert d.allow_complete is False
    assert "AC-6" in d.reason


def holds_when_needs_human_exclusive() -> None:
    """性质断言：挂起与放行互斥——hold=True 时 allow_complete 必为 False。"""
    d = verdict.gate_completion({"AC-6": verdict.make_verdict("AC-6", "维度", "needs_human")})
    assert not (d.hold and d.allow_complete)


def no_bypass_param() -> None:
    """AC-5「无人可跳」：门控函数签名不存在 bypass/override/skip/force 形态参数。"""
    assert verdict.gate_has_bypass_param(verdict.gate_completion) is False


def no_bypass_param_pure_function() -> None:
    """性质断言：裁决只由结论集决定——同一结论集重复裁决结果一致（无可变配置面）。"""
    v = {"AC-1": verdict.make_verdict("AC-1", "维度", "fail", ["x"])}
    d1 = verdict.gate_completion(v)
    d2 = verdict.gate_completion(v)
    assert d1 == d2


# pytest 收集入口：载体具名函数本体不含 test_ 前缀（文档载体路径逐字对齐），
# 包装函数转介调用——断言在载体函数内，包装零逻辑。
def test_blocks_incomplete() -> None:
    blocks_incomplete()


def test_blocks_incomplete_empty_verdicts() -> None:
    blocks_incomplete_empty_verdicts()


@pytest.mark.parametrize("bad_verdict", ["fail", "needs_human", "unknown"])
def test_blocks_incomplete_non_pass_param(bad_verdict: str) -> None:
    blocks_incomplete_non_pass_param(bad_verdict)


def test_blocks_incomplete_all_pass_allows() -> None:
    blocks_incomplete_all_pass_allows()


def test_holds_when_needs_human() -> None:
    holds_when_needs_human()


def test_holds_when_needs_human_exclusive() -> None:
    holds_when_needs_human_exclusive()


def test_no_bypass_param() -> None:
    no_bypass_param()


def test_no_bypass_param_pure_function() -> None:
    no_bypass_param_pure_function()


def completed_requires_verdict() -> None:
    """M-ENGINE AC-1「完成必有依据」：completed 判定必须有对应判定结论记录。

    门控放行（allow_complete=True）时其结论集必非空且全 pass——放行即证据在。
    """
    # 有证据全 pass → 放行
    d = verdict.gate_completion({"AC-1": _pass("AC-1")})
    assert d.allow_complete is True
    # 无结论集 → 不放行（completed 无依据）
    d_empty = verdict.gate_completion({})
    assert d_empty.allow_complete is False


def records_per_ac_verdict() -> None:
    """M-ENGINE AC-2「判定记录可查」：按任务 id 查出逐条 AC 的判定结论。"""
    recs = [
        _pass("AC-5"),
        verdict.make_verdict("AC-8", "维度", "fail", ["载体缺位"]),
    ]
    state = {verdict.STATE_KEY: recs}
    got = verdict.read_ac_verdicts(state)
    assert set(got) == {"AC-5", "AC-8"}
    assert got["AC-8"]["missing"] == ["载体缺位"]


def test_completed_requires_verdict() -> None:
    completed_requires_verdict()


def test_records_per_ac_verdict() -> None:
    records_per_ac_verdict()
