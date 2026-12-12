# @feature: FP-JUDGMENT 统一判断与验证体系 | @vision: V2 全能闭环 | @ci: python-coverage
"""check_demotion_proposal 回归（FP-JUDGMENT AC-12「判据降层走决策」，P4 建）。

锁定 AC-12 四条判定条件：

- **阈值触发提议**：人类 100% & ≥10 次 / 模型 ≥95% & ≥50 次 → 出降层提议记录；
- **不自动生效**：档位已变更而无决策记录 → 阻断违例（不得自动生效）；
- **决策留痕**（模型执行者）：提议悬置 → 非阻断提醒（决策面承载，check 本身只核一致性）；
- **只降不升**：升层/回灌尝试一律拒绝（负向断言）。

防拟合：≥2 组区分输入（阈值恰值 9|10 / 49|50 边界、rate 边界 0.9499|0.95 /
0.9999|1.0、档位链人类→模型→代码→None），性质断言（提议只降不升、
无决策记录的档位变更恒阻断）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import check_demotion_proposal as dp  # noqa: E402


class TestThresholdProposals:
    """AC-12「阈值触发提议」。"""

    @pytest.mark.parametrize(("samples", "rate", "expect"), [
        (9, 1.0, False),      # 样本不足
        (10, 1.0, True),      # 恰达阈值
        (10, 0.99, False),    # 一致率不足（人类须 100%）
        (50, 1.0, True),      # 超量
        (20, 0.95, False),    # 模型阈值用于人类档不适用（rate<100%）
    ])
    def test_human_tier_threshold(self, samples: int, rate: float, expect: bool) -> None:
        """人类档阈值：100% & ≥10 恰值边界。"""
        p = dp.propose_demotion("AC-1", "人类", rate, samples)
        assert (p is not None) is expect

    @pytest.mark.parametrize(("samples", "rate", "expect"), [
        (49, 0.96, False),    # 样本不足
        (50, 0.95, True),     # 恰达阈值
        (50, 0.9499, False),  # 一致率不足
        (100, 0.95, True),    # 超量
    ])
    def test_model_tier_threshold(self, samples: int, rate: float, expect: bool) -> None:
        """模型档阈值：≥95% & ≥50 恰值边界。"""
        p = dp.propose_demotion("AC-1", "模型", rate, samples)
        assert (p is not None) is expect

    def test_code_tier_no_demotion(self) -> None:
        """代码档无下降空间（提议恒 None）。"""
        assert dp.propose_demotion("AC-1", "代码", 1.0, 10000) is None

    def test_proposal_shape(self) -> None:
        """提议记录含来源档位/目标档位/统计快照（决策留痕的输入面）。"""
        p = dp.propose_demotion("AC-7", "人类", 1.0, 12)
        assert p is not None
        assert p["from_tier"] == "人类"
        assert p["to_tier"] == "模型"
        assert p["rate"] == 1.0
        assert p["samples"] == 12
        assert p["kind"] == "demotion_proposal"

    def test_tier_chain_only_downward(self) -> None:
        """性质断言：降层链只降不升（人类→模型→代码→无）。"""
        assert dp.TIER_NEXT == {"人类": "模型", "模型": "代码", "代码": None}


class TestNoAutoEffect:
    """AC-12「不自动生效」。"""

    def test_tier_change_without_decision_blocks(self) -> None:
        """档位已变更而无决策记录 → block 级违例（不得自动生效）。"""
        p = {"ac_id": "AC-7", "from_tier": "人类", "to_tier": "模型", "kind": "tier_change"}
        v = dp.check_proposals_against_decisions([p], [])
        assert len(v) == 1
        assert v[0].startswith("demotion_without_decision_record")

    def test_tier_change_with_decision_passes(self) -> None:
        """档位变更 + 决策记录在 → 无违例（决策留痕后合法生效）。"""
        p = {"ac_id": "AC-7", "from_tier": "人类", "to_tier": "模型", "kind": "tier_change"}
        d = [{"ac_id": "AC-7", "decided_by": "user", "at": 1765300000, "snapshot": {"rate": 1.0, "n": 12}}]
        assert dp.check_proposals_against_decisions([p], d) == []

    def test_pending_proposal_is_non_blocking(self) -> None:
        """提议悬置（未决策）→ 非阻断提醒（warn 级，不阻断门禁）。"""
        p = {"ac_id": "AC-7", "from_tier": "人类", "to_tier": "模型", "rate": 1.0, "samples": 12, "kind": "demotion_proposal"}
        v = dp.check_proposals_against_decisions([p], [])
        assert len(v) == 1
        assert v[0].startswith("proposal_without_decision")

    def test_statistics_never_change_tier(self) -> None:
        """性质断言：提议记录不含档位写面——统计与提议不直接改判据执行者。"""
        p = dp.propose_demotion("AC-7", "人类", 1.0, 100)
        assert p is not None
        assert "tier_changed" not in p
        assert p["kind"] == "demotion_proposal"  # 只是提议，不是变更


class TestOnlyDownward:
    """AC-12「只降不升」。"""

    def test_promotion_rejected(self) -> None:
        """升层/回灌尝试 → block 级拒绝（负向断言）。"""
        p = {"ac_id": "AC-7", "kind": "promotion"}
        v = dp.check_proposals_against_decisions([p], [{"ac_id": "AC-7"}])
        assert len(v) == 1
        assert v[0].startswith("promotion_attempt")

    def test_promotion_rejected_even_with_decision(self) -> None:
        """有决策记录也不放行升层（只降不升无例外）。"""
        p = {"ac_id": "AC-7", "kind": "promotion"}
        v = dp.check_proposals_against_decisions([p], [{"ac_id": "AC-7"}])
        assert any(x.startswith("promotion_attempt") for x in v)


class TestBuildFromStats:
    """从 AC-11 统计输出构建提议（面间衔接）。"""

    def test_builds_proposals_for_ready_criteria(self) -> None:
        stats = {
            "per_criterion": {
                "AC-7|d": {"rate": 1.0, "total": 12, "calibration_ready": True},
                "AC-1|d": {"rate": 0.5, "total": 30, "calibration_ready": True},
            }
        }
        tiers = {"AC-7": "人类", "AC-1": "模型"}
        proposals = dp.build_proposals_from_stats(stats, tiers)
        assert len(proposals) == 1
        assert proposals[0]["ac_id"] == "AC-7"

    def test_unknown_tier_skipped(self) -> None:
        """未登记档位的判据跳过（不猜档位）。"""
        stats = {"per_criterion": {"AC-9|d": {"rate": 1.0, "total": 100, "calibration_ready": True}}}
        assert dp.build_proposals_from_stats(stats, {}) == []


class TestMain:
    """CLI 契约：三态退出码 + JSON。"""

    def _write(self, tmp_path: Path, name: str, obj: object) -> str:
        f = tmp_path / name
        f.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        return str(f)

    def test_exit_codes(self, tmp_path: Path) -> None:
        stats = self._write(tmp_path, "s.json", {"per_criterion": {}})
        tiers = self._write(tmp_path, "t.json", {})
        assert dp.main(["--stats", stats, "--tiers", tiers], root=tmp_path) == 0
        assert dp.main(["--stats", stats], root=tmp_path) == 2
        assert dp.main([], root=tmp_path) == 2

    def test_json_output(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        stats = self._write(
            tmp_path,
            "s.json",
            {"per_criterion": {"AC-7|d": {"rate": 1.0, "total": 12, "calibration_ready": True}}},
        )
        tiers = self._write(tmp_path, "t.json", {"AC-7": "人类"})
        assert dp.main(["--stats", stats, "--tiers", tiers, "--json"], root=tmp_path) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert payload["proposals"][0]["ac_id"] == "AC-7"

    def test_init_baseline(self, capsys: pytest.CaptureFixture) -> None:
        assert dp.main(["--init-baseline"]) == 0
        assert "promotion_attempts: 0" in capsys.readouterr().out


def test_threshold_triggers_proposal() -> None:
    """AC-12「阈值触发提议」载体锚：见 TestThresholdProposals。"""
    # 直接断言：阈值常量写死 + 达阈值出提议记录（人类 100%&≥10）
    assert (dp.HUMAN_MIN_SAMPLES, dp.HUMAN_MIN_RATE) == (10, 1.0)
    assert (dp.MODEL_MIN_SAMPLES, dp.MODEL_MIN_RATE) == (50, 0.95)
    p = dp.propose_demotion("AC-7", "人类", 1.0, 12)
    assert p is not None and p["kind"] == "demotion_proposal"
    TestThresholdProposals().test_proposal_shape()
    TestThresholdProposals().test_code_tier_no_demotion()


def test_no_promotion_path() -> None:
    """AC-12「只降不升」载体锚：负向边界直接断言（无回灌/升层路径）。"""
    # 降层链单向性：人类→模型→代码→None，无任何升向映射
    assert dp.TIER_NEXT == {"人类": "模型", "模型": "代码", "代码": None}
    assert all(v in (None, "模型", "代码") for v in dp.TIER_NEXT.values())
    # 升层尝试被拒（负向断言，有决策记录也不放行）
    p_promo = {"ac_id": "AC-7", "kind": "promotion"}
    violations = dp.check_proposals_against_decisions([p_promo], [{"ac_id": "AC-7"}])
    assert any(v.startswith("promotion_attempt") for v in violations)
    TestOnlyDownward().test_promotion_rejected()
