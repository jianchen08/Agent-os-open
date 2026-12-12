# @feature: FP-JUDGMENT 统一判断与验证体系 | @vision: V2 全能闭环 | @ci: python-coverage
"""AC-10 判定结果落点统一载体（FP-JUDGMENT AC-10，P4 建）。

锁定三条判定条件：

- **落点复用**：判定结论写入现有评估记录位（``evaluation.ac_verdicts`` 键位，
  evaluation.* 命名空间 = 现有评估记录存储面），不新建表、不另起存储面；
- **逐条可查**：按任务 id（state 聚合切片）查出每条 AC 的结论与缺失项；
- **单一写面**：判定结论只经 ``write_ac_verdicts`` 唯一入口落记录，写面异常
  如实回告（不伪装成功），域外值在写面即拒（fail-closed）。

被测对象 = verdict.py（落点基建）。M-ENGINE AC-6 的「结论同落点」同以本件
STATE_KEY 为锚（五触发点结论落同一记录位）。
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

_DIR = Path(__file__).resolve().parent
if str(_DIR) not in sys.path:
    sys.path.insert(0, str(_DIR))

_spec = importlib.util.spec_from_file_location("task_reminder_verdict", _DIR / "verdict.py")
assert _spec is not None
assert _spec.loader is not None
verdict: Any = importlib.util.module_from_spec(_spec)
sys.modules["task_reminder_verdict"] = verdict
_spec.loader.exec_module(verdict)


def _verdict(ac_id: str, v: str, missing: list[str] | None = None, source: str = "gate") -> dict:
    return verdict.make_verdict(ac_id, "维度", v, missing, source)


class TestLandingReuse:
    """AC-10「落点复用」：落现有评估记录位，非新建表形态。"""

    def test_state_key_is_evaluation_namespace(self) -> None:
        """落点键位在 evaluation.* 命名空间（现有评估记录位），非新表/新面。"""
        assert verdict.STATE_KEY == "evaluation.ac_verdicts"
        assert verdict.STATE_KEY.startswith("evaluation.")

    def test_write_lands_via_state_writer(self) -> None:
        """写入经注入的 pipeline-state 写面落账，键位 = STATE_KEY。"""
        captured: dict = {}

        async def writer(task_id: str, fields: dict) -> None:
            captured["task_id"] = task_id
            captured["fields"] = fields

        recs = [_verdict("AC-5", "pass"), _verdict("AC-8", "fail", ["载体缺位"])]
        ok = asyncio.run(verdict.write_ac_verdicts("task-123", recs, writer))
        assert ok is True
        assert captured["task_id"] == "task-123"
        assert captured["fields"] == {verdict.STATE_KEY: recs}

    def test_write_without_writer_reports_false(self) -> None:
        """写面未注入 → False（未落账），不伪装成功。"""
        ok = asyncio.run(verdict.write_ac_verdicts("t", [_verdict("AC-1", "pass")], None))
        assert ok is False

    def test_write_failure_reports_false(self) -> None:
        """写面异常 → False（未落账），异常不外溢不吞。"""
        async def broken_writer(task_id: str, fields: dict) -> None:
            raise RuntimeError("写面故障")

        ok = asyncio.run(verdict.write_ac_verdicts("t", [_verdict("AC-1", "pass")], broken_writer))
        assert ok is False


class TestPerAcQueryable:
    """AC-10「逐条可查」：按任务 id 查每条 AC 的结论与缺失项。"""

    def test_read_back_all_acs(self) -> None:
        """读面按 ac_id 索引，结论与缺失项逐条可达。"""
        recs = [
            _verdict("AC-5", "pass"),
            _verdict("AC-8", "fail", ["载体缺位"]),
            _verdict("AC-11", "needs_human", ["样本不足"]),
        ]
        state = {verdict.STATE_KEY: recs}
        got = verdict.read_ac_verdicts(state)
        assert set(got) == {"AC-5", "AC-8", "AC-11"}
        assert got["AC-8"]["verdict"] == "fail"
        assert got["AC-8"]["missing"] == ["载体缺位"]
        assert got["AC-11"]["verdict"] == "needs_human"

    def test_read_missing_or_malformed_state(self) -> None:
        """state 缺键/空/非 list/坏条目 → 空表或跳过（不抛不毒化）。"""
        assert verdict.read_ac_verdicts(None) == {}
        assert verdict.read_ac_verdicts({}) == {}
        assert verdict.read_ac_verdicts({verdict.STATE_KEY: "not-a-list"}) == {}
        got = verdict.read_ac_verdicts({verdict.STATE_KEY: ["junk", {"no_id": 1}, _verdict("AC-1", "pass")]})
        assert set(got) == {"AC-1"}

    def test_same_ac_latest_wins(self) -> None:
        """同 AC 多条记录：后写覆盖前写（最新结论生效）。"""
        recs = [_verdict("AC-1", "fail", ["x"]), _verdict("AC-1", "pass")]
        got = verdict.read_ac_verdicts({verdict.STATE_KEY: recs})
        assert got["AC-1"]["verdict"] == "pass"

    def test_missing_items_view(self) -> None:
        """缺失项视图：pass 条目不出现；非 pass 带各自缺失项。"""
        recs = [
            _verdict("AC-5", "pass"),
            _verdict("AC-8", "fail", ["载体缺位"]),
            _verdict("AC-11", "needs_human"),
        ]
        mi = verdict.missing_items(verdict.read_ac_verdicts({verdict.STATE_KEY: recs}))
        assert "AC-5" not in mi
        assert mi["AC-8"] == ["载体缺位"]
        assert mi["AC-11"] == []


class TestSingleWriteSurface:
    """AC-10「单一写面」：域外值写面即拒，无旁路结论形态。"""

    @pytest.mark.parametrize("bad_verdict", ["ok", "PASS", "", "partial", None, 1])
    def test_invalid_verdict_rejected(self, bad_verdict: object) -> None:
        """结论域外值（含大小写变体/空/数值）→ ValueError（fail-closed，不静默收编）。"""
        with pytest.raises(ValueError, match="非法判定结论"):
            verdict.make_verdict("AC-1", "维度", bad_verdict)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_source", ["detector", "agent", "", None])
    def test_invalid_source_rejected(self, bad_source: object) -> None:
        """来源域外值 → ValueError：探测器不是合法结论来源（design §3.4 不产生结论）。"""
        with pytest.raises(ValueError, match="非法结论来源"):
            verdict.make_verdict("AC-1", "维度", "pass", None, bad_source)  # type: ignore[arg-type]

    def test_empty_ac_id_rejected(self) -> None:
        """空 ac_id → ValueError（逐条可查的前提是每条有归属）。"""
        with pytest.raises(ValueError, match="ac_id"):
            verdict.make_verdict("", "维度", "pass")

    def test_record_shape_complete(self) -> None:
        """记录含结论/缺失项/来源/时间六元组——逐条可查的最小完备集。"""
        rec = _verdict("AC-2", "fail", ["a", "b"], source="review")
        assert set(rec) == {"ac_id", "dimension", "verdict", "missing", "source", "at"}
        assert rec["source"] == "review"


def test_landing_reuses_evaluation_record_space() -> None:
    """AC-10「落点复用」载体锚（FP-JUDGMENT 文档载体列绑定）：见 TestLandingReuse。"""
    # 直接断言：落点 = 现有评估记录命名空间（evaluation.*），非新建表
    assert verdict.STATE_KEY == "evaluation.ac_verdicts"
    assert verdict.STATE_KEY.startswith("evaluation.")
    TestLandingReuse().test_state_key_is_evaluation_namespace()
    TestLandingReuse().test_write_lands_via_state_writer()


def test_per_ac_verdicts_queryable() -> None:
    """AC-10「逐条可查」载体锚：见 TestPerAcQueryable。"""
    # 直接断言：按 ac_id 索引逐条可达（含结论与缺失项）
    recs = [verdict.make_verdict("AC-5", "维度", "pass"),
            verdict.make_verdict("AC-8", "维度", "fail", ["缺载体"])]
    got = verdict.read_ac_verdicts({verdict.STATE_KEY: recs})
    assert set(got) == {"AC-5", "AC-8"}
    assert got["AC-8"]["missing"] == ["缺载体"]
    TestPerAcQueryable().test_read_back_all_acs()
    TestPerAcQueryable().test_missing_items_view()


def test_single_write_surface_enforced() -> None:
    """AC-10「单一写面」载体锚：见 TestSingleWriteSurface。"""
    # 直接断言：域外值写面即拒（唯一写入口 fail-closed，无旁路收编）
    import pytest as _pytest
    with _pytest.raises(ValueError, match="非法判定结论"):
        verdict.make_verdict("AC-1", "维度", "PARTIAL")
    TestSingleWriteSurface().test_record_shape_complete()
    TestSingleWriteSurface().test_empty_ac_id_rejected()
