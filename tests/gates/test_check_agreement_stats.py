# @feature: FP-JUDGMENT 统一判断与验证体系 | @vision: V2 全能闭环 | @ci: python-coverage
"""check_agreement_stats 回归（FP-JUDGMENT AC-11「人机一致率可统计」，P4 建）。

锁定 AC-11 四条判定条件：

- **口径写死**：一致率 = 同判据下一致样本数 / 总样本，逐判据独立统计；
- **样本量门槛**：样本 <30 不出校准结论，只累计样本；
- **阈值分流**：0.9/0.6 只影响复核分流，不直接改判据档位；
- **只读统计**：统计面无写入路径（源码级断言 + 行为面）。

防拟合：≥2 组区分输入（一致/分歧/跨判据隔离/域外对剔除/边界 29|30 样本/
边界 0.9|0.6 阈值），性质断言（逐判据独立=跨判据样本不串、rate=agree/total）。
"""

from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import check_agreement_stats as st  # noqa: E402


def _rec(ac_id: str, dim: str, human: str, shadow: str) -> dict:
    return {"ac_id": ac_id, "dimension": dim, "human": human, "shadow": shadow}


class TestRateDefinition:
    """AC-11「口径写死」：一致率 = 一致样本 / 总样本，逐判据独立。"""

    def test_rate_is_agree_over_total(self) -> None:
        """两组区分输入下 rate 恒等于 agree/total（口径性质）。"""
        s1 = st.compute_agreement([_rec("AC-1", "d", "pass", "pass")])
        assert s1["AC-1|d"]["rate"] == 1.0
        s2 = st.compute_agreement(
            [
                _rec("AC-1", "d", "pass", "pass"),
                _rec("AC-1", "d", "pass", "fail"),
                _rec("AC-1", "d", "fail", "fail"),
            ]
        )
        assert s2["AC-1|d"]["agree"] == 2
        assert s2["AC-1|d"]["total"] == 3
        assert s2["AC-1|d"]["rate"] == pytest.approx(2 / 3)

    def test_criteria_are_independent(self) -> None:
        """逐判据独立统计：不同 ac_id、不同 dimension 的样本互不串。"""
        per = st.compute_agreement(
            [
                _rec("AC-1", "d1", "pass", "pass"),
                _rec("AC-1", "d2", "pass", "fail"),
                _rec("AC-2", "d1", "fail", "pass"),
            ]
        )
        assert set(per) == {"AC-1|d1", "AC-1|d2", "AC-2|d1"}
        assert per["AC-1|d1"]["agree"] == 1
        assert per["AC-1|d1"]["total"] == 1
        assert per["AC-1|d2"]["agree"] == 0
        assert per["AC-1|d2"]["total"] == 1

    @pytest.mark.parametrize(("bad_human", "bad_shadow"), [
        ("pass", "ok"),        # 影子域外值
        ("yes", "pass"),       # 人类域外值
        ("", "pass"),          # 空
        ("pass", None),        # None
    ])
    def test_invalid_pairs_excluded(self, bad_human: object, bad_shadow: object) -> None:
        """非法结论对不计入样本（fail-closed，不毒化统计）。"""
        per = st.compute_agreement([{"ac_id": "AC-1", "dimension": "d", "human": bad_human, "shadow": bad_shadow}])
        assert per == {}
        per_junk = st.compute_agreement(["junk", {"no_ac": 1}, _rec("AC-1", "d", "pass", "pass")])
        assert per_junk["AC-1|d"]["agree"] == 1
        assert per_junk["AC-1|d"]["total"] == 1


class TestSampleThreshold:
    """AC-11「样本量门槛」：<30 只累计，≥30 才出校准结论。"""

    @pytest.mark.parametrize(("n", "ready"), [(29, False), (30, True), (50, True)])
    def test_calibration_threshold(self, n: int, ready: bool) -> None:
        """边界 29/30 分界 + 50 正常量：calibration_ready 随样本量翻转。"""
        records = [_rec("AC-1", "d", "pass", "pass") for _ in range(n)]
        per = st.compute_agreement(records)
        assert per["AC-1|d"]["calibration_ready"] is ready

    def test_below_threshold_no_route(self) -> None:
        """样本不足的判据不出分流建议（只累计样本）。"""
        records = [_rec("AC-1", "d", "pass", "fail") for _ in range(29)]
        out = st.aggregate(records)
        assert out["calibration_ready_criteria"] == {}
        assert out["per_criterion"]["AC-1|d"]["total"] == 29


class TestThresholdRouting:
    """AC-11「阈值分流」：0.9/0.6 只做复核分流，不改档位。"""

    @pytest.mark.parametrize(("rate", "expected"), [
        (0.91, st.ROUTE_PASS),
        (0.9, st.ROUTE_REVIEW),      # 恰 0.9 不过（>0.9 才直过）
        (0.6, st.ROUTE_REVIEW),
        (0.59, st.ROUTE_HUMAN),
        (1.0, st.ROUTE_PASS),
        (0.0, st.ROUTE_HUMAN),
    ])
    def test_route_boundaries(self, rate: float, expected: str) -> None:
        """阈值边界（0.9/0.6 恰值）与两端：分流三档映射正确。"""
        assert st.route_by_rate(rate) == expected

    def test_routing_does_not_change_tier(self) -> None:
        """性质断言：分流输出只有 route 建议与 rate，无档位改写字段。"""
        records = [_rec("AC-1", "d", "pass", "pass") for _ in range(30)]
        out = st.aggregate(records)
        entry = out["calibration_ready_criteria"]["AC-1|d"]
        assert set(entry) == {"rate", "route"}


class TestReadOnly:
    """AC-11「只读统计」：统计面无写入路径。"""

    def test_no_write_capability(self) -> None:
        """源码级：模块不含写入/派发调用面（写判定记录/派发均无）。"""
        src = inspect.getsource(st)
        for forbidden in ("write_ac_verdicts", "task_submit", "dispatch", "pipeline-state", "human_interaction("):
            assert forbidden not in src


class TestMain:
    """CLI 契约：三态退出码 + JSON + --init-baseline。"""

    def _write_records(self, tmp_path: Path, records: list) -> str:
        f = tmp_path / "records.json"
        f.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
        return str(f)

    def test_exit_codes(self, tmp_path: Path) -> None:
        f = self._write_records(tmp_path, [_rec("AC-1", "d", "pass", "pass")])
        assert st.main(["--records", f], root=tmp_path) == 0
        assert st.main(["--records", str(tmp_path / "nope.json")], root=tmp_path) == 2
        assert st.main([], root=tmp_path) == 2

    def test_json_output(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        f = self._write_records(tmp_path, [_rec("AC-1", "d", "pass", "pass")])
        assert st.main(["--records", f, "--json"], root=tmp_path) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["checker"] == "agreement-stats"
        assert payload["per_criterion"]["AC-1|d"]["rate"] == 1.0

    def test_init_baseline(self, capsys: pytest.CaptureFixture) -> None:
        assert st.main(["--init-baseline"]) == 0
        assert "readonly_violations: 0" in capsys.readouterr().out

    def test_bad_payload_is_env_error(self, tmp_path: Path) -> None:
        f = tmp_path / "bad.json"
        f.write_text("{not json", encoding="utf-8")
        assert st.main(["--records", str(f)], root=tmp_path) == 2


def test_rate_definition_is_frozen() -> None:
    """AC-11「口径写死」载体锚：见 TestRateDefinition。"""
    # 直接断言：口径常量写死（样本门槛 30 / 阈值 0.9-0.6），逐判据键 = ac_id|dimension
    assert st.MIN_SAMPLES == 30
    assert (st.THRESHOLD_HIGH, st.THRESHOLD_LOW) == (0.9, 0.6)
    per = st.compute_agreement([{"ac_id": "AC-1", "dimension": "d", "human": "pass", "shadow": "pass"}])
    assert "AC-1|d" in per and per["AC-1|d"]["rate"] == 1.0
    TestRateDefinition().test_rate_is_agree_over_total()
    TestRateDefinition().test_criteria_are_independent()
