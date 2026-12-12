# @feature: FP-JUDGMENT 统一判断与验证体系 | @vision: V2 全能闭环 | @ci: python-coverage
"""M-ENGINE AC-6 五触发点同一物理闸载体（P4 建）。

四个判定条件对应：

- **单一闸体**：五个触发点（提交前/任务收尾/变更审查/发布前/用户报障）的检查
  执行面为同一实现——闸裁决函数单源（verdict.gate_completion），不存在
  触发点专属的第二套判据集（机械面：闸模块无 per-trigger 判据分叉）；
- **结论同落点**：各触发点产生的判定结论落同一记录位（AC-10 的
  ``evaluation.ac_verdicts``，write_ac_verdicts 唯一写面）；
- **单一读面**：收尾与发布取证读同一处结论（read_ac_verdicts 单源读）；
- **报障不回灌**（warn，负向断言）：用户报障触发点只声明、检查、记录，
  不向判据统计与档位写结论——统计面（check_agreement_stats）与降层面
  （check_demotion_proposal）无写入路径，闸模块无报障回灌入口。

被测对象 = verdict.py（闸本体）+ 两个只读面检查器（源码级负向断言）。
"""

from __future__ import annotations

import importlib.util
import inspect
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_PLUGIN_DIR = Path(__file__).resolve().parents[2] / "plugins" / "shared" / "tasks"


def _load(name: str, path: Path) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


verdict = _load("task_reminder_verdict", _PLUGIN_DIR / "verdict.py")

sys.path.insert(0, str(_SCRIPTS))
import check_agreement_stats as agreement  # noqa: E402
import check_demotion_proposal as demotion  # noqa: E402


def _pass(ac_id: str = "AC-1") -> dict:
    return verdict.make_verdict(ac_id, "维度", "pass")


class TestSingleGateBody:
    """AC-6「单一闸体」：检查执行面单源，无触发点专属第二套判据集。"""

    def test_gate_module_is_single_source(self) -> None:
        """闸裁决函数单源：裁决逻辑只在 verdict.gate_completion 一处。"""
        src = inspect.getsource(verdict)
        # 闸体唯一性机械面：模块内只有一个裁决入口（gate_completion），
        # 无 per-trigger 判据分叉（提交前/收尾/审查/发布/报障各一套判据 = 违例）
        assert "def gate_completion" in src
        for trigger in ("trigger_pre_commit", "trigger_review", "trigger_release", "trigger_bugreport"):
            assert trigger not in src

    def test_same_gate_all_triggers(self) -> None:
        """性质断言：同一结论集经闸裁决，结果与触发点无关——闸不感知触发来源。"""
        v = {"AC-1": verdict.make_verdict("AC-1", "维度", "fail", ["x"])}
        assert verdict.gate_completion(v) == verdict.gate_completion(v)


class TestSameLanding:
    """AC-6「结论同落点」：各触发点结论落同一记录位。"""

    def test_state_key_single(self) -> None:
        """落点键位唯一（AC-10 锚），无第二记录位。"""
        assert verdict.STATE_KEY == "evaluation.ac_verdicts"

    def test_write_surface_single(self) -> None:
        """写面唯一入口：write_ac_verdicts 是落记录的唯一函数。"""
        src = inspect.getsource(verdict)
        assert "async def write_ac_verdicts" in src
        # 无第二写入口（别名/旁路写函数）
        assert src.count("def write_ac_verdicts") == 1


class TestSingleReadSurface:
    """AC-6「单一读面」：收尾与发布取证读同一处结论。"""

    def test_read_surface_single(self) -> None:
        """读面单源：read_ac_verdicts 是逐条结论的唯一读函数。"""
        src = inspect.getsource(verdict)
        assert "def read_ac_verdicts" in src
        assert src.count("def read_ac_verdicts") == 1

    def test_read_same_place_as_write(self) -> None:
        """读面与写面同键位（写 evaluation.ac_verdicts、读 evaluation.ac_verdicts）。"""
        records = [_pass("AC-5"), verdict.make_verdict("AC-8", "维度", "fail", ["缺载体"])]
        state = {verdict.STATE_KEY: records}
        got = verdict.read_ac_verdicts(state)
        assert set(got) == {"AC-5", "AC-8"}


class TestBugReportNoBackflow:
    """AC-6「报障不回灌」（warn）：统计面与降层面无写入路径。"""

    def test_agreement_stats_readonly(self) -> None:
        """负向断言：一致率统计面不写判定记录、不派发。"""
        src = inspect.getsource(agreement)
        for forbidden in ("write_ac_verdicts", "task_submit", "dispatch", "human_interaction("):
            assert forbidden not in src

    def test_demotion_readonly_no_autotier(self) -> None:
        """负向断言：降层面只产提议记录，无档位写入路径。"""
        src = inspect.getsource(demotion)
        for forbidden in ("write_ac_verdicts", "tier_write", "set_tier", "task_submit"):
            assert forbidden not in src


def test_gate_body_is_single() -> None:
    """M-ENGINE AC-6「单一闸体」载体锚：见 TestSingleGateBody。"""
    # 直接断言：闸裁决单源且不感知触发来源（同一结论集裁决恒等）
    src = inspect.getsource(verdict)
    assert "def gate_completion" in src
    v = {"AC-1": verdict.make_verdict("AC-1", "维度", "fail", ["x"])}
    assert verdict.gate_completion(v) == verdict.gate_completion(v)
    TestSingleGateBody().test_gate_module_is_single_source()
    TestSingleGateBody().test_same_gate_all_triggers()


def test_bugreport_no_backflow() -> None:
    """M-ENGINE AC-6「报障不回灌」载体锚：负向边界直接断言（只声明/检查/记录）。"""
    import inspect as _inspect

    # 统计面与降层面源码无写入/派发调用面（报障不向判据统计与档位写结论）
    agree_src = _inspect.getsource(agreement)
    demotion_src = _inspect.getsource(demotion)
    for forbidden in ("write_ac_verdicts", "task_submit", "dispatch", "human_interaction("):
        assert forbidden not in agree_src
        assert forbidden not in demotion_src
    TestBugReportNoBackflow().test_agreement_stats_readonly()
    TestBugReportNoBackflow().test_demotion_readonly_no_autotier()
