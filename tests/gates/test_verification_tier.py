# @feature: FP-0.2.dev_toolkit 统一门禁入口 | @vision: V1 可进化 | @ci: python-coverage
"""验证流程分级档位推导器测试。

设计真值：docs/working/5468ab852d03_验证分级普适化_通用规则.md §3（推导算法
R1~R6 + 四条安全性质）+ §4（可配置映射格式 v1）。引擎零项目路径——全部
路径知识住映射配置（本文件内的路径均为测试夹具的配置面示例）。

覆盖面：
- 规则表 R1~R6（每规则 ≥2 组有区分度输入，防单点拟合）
- 集合聚合就高不就低
- 四条安全性质：未知不落 T0 / 只能升不能降 / 可机械复算 / 映射顺序纪律
- 探索声明守卫（T3 不可越 T2 面）与配置校验 fail-closed
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SHARED_ROOT = _REPO_ROOT / "plugins" / "shared"
_SCRIPTS = str(_REPO_ROOT / "scripts")
for _p in (str(_SHARED_ROOT), _SCRIPTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)


from _libs import verification_tier as vt  # noqa: E402 — sys.path 前置后导入（tests/gates 惯例）


def _cfg(mapping: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    """构造最小合法配置（defaults 保持 behavior 保守值）。"""
    cfg: dict[str, Any] = {
        "version": 1,
        "mapping": mapping,
        "defaults": {"category": "behavior"},
    }
    cfg.update(overrides)
    return cfg


def _fc(path: str, event: str = "modified", ratio: float = 0.0) -> Any:
    return vt.FileChange(path=path, event=event, rewrite_ratio=ratio)


# ── 规则表 R1~R6 ─────────────────────────────────────────────────────


class TestRuleTable:
    """每条规则 ≥2 组有区分度输入；断言档位 + 命中规则编号（推导依据）。"""

    def test_r1_contract_t2(self) -> None:
        cfg = _cfg([{"match": "**/manifest.json", "category": "contract"}])
        r = vt.derive_tier([_fc("pkg/inner/manifest.json")], cfg)
        assert r.tier == "T2"
        assert r.rule == "R1"

    def test_r1_data_safety_t2(self) -> None:
        cfg = _cfg([{"match": "migrations/**", "category": "data_safety"}])
        r = vt.derive_tier([_fc("migrations/002_init.sql")], cfg)
        assert r.tier == "T2"
        assert r.rule == "R1"

    def test_r2_cost_l3_t2(self) -> None:
        # content + 显式 cost L3（已发布不可召回）→ R2
        cfg = _cfg([{"match": "releases/**", "category": "content", "cost": "L3"}])
        r = vt.derive_tier([_fc("releases/v2.md")], cfg)
        assert r.tier == "T2"
        assert r.rule == "R2"

    def test_r2_behavior_l3_t2(self) -> None:
        # behavior 类显式 L3 同样走 R2（R1 不含 behavior）
        cfg = _cfg([{"match": "ops/**", "category": "behavior", "cost": "L3"}])
        r = vt.derive_tier([_fc("ops/redeploy.sh")], cfg)
        assert r.tier == "T2"
        assert r.rule == "R2"

    def test_r3_behavior_structural_rename_t2(self) -> None:
        cfg = _cfg([{"match": "src/**", "category": "behavior"}])
        r = vt.derive_tier([_fc("src/core.py", event="file_renamed")], cfg)
        assert r.tier == "T2"
        assert r.rule == "R3"

    def test_r3_behavior_structural_ratio_t2(self) -> None:
        cfg = _cfg([{"match": "src/**", "category": "behavior"}], magnitude={"ratio_threshold": 0.30})
        r = vt.derive_tier([_fc("src/core.py", ratio=0.5)], cfg)
        assert r.tier == "T2"
        assert r.rule == "R3"

    def test_r4_behavior_local_t1(self) -> None:
        cfg = _cfg([{"match": "src/**", "category": "behavior"}])
        r = vt.derive_tier([_fc("src/util.py")], cfg)
        assert r.tier == "T1"
        assert r.rule == "R4"

    def test_r4_behavior_local_second_shape_t1(self) -> None:
        # 同规则第二组输入：显式 radius point 仍 T1
        cfg = _cfg([{"match": "lib/**", "category": "behavior", "radius": "point"}])
        r = vt.derive_tier([_fc("lib/a.go")], cfg)
        assert r.tier == "T1"
        assert r.rule == "R4"

    @pytest.mark.parametrize(
        ("overrides", "change"),
        [
            ({"radius": "cross"}, _fc("glossary/terms.md")),  # 跨模块消费
            ({}, _fc("chapters/one.md", ratio=0.4)),  # 结构级重写（≥缺省阈值 0.30）
            ({"cost": "L2"}, _fc("chapters/two.md")),  # 代价升档
        ],
    )
    def test_r5_content_escalation_t1(self, overrides: dict[str, Any], change: Any) -> None:
        cfg = _cfg([{"match": "**/*.md", "category": "content", **overrides}])
        r = vt.derive_tier([change], cfg)
        assert r.tier == "T1"
        assert r.rule == "R5"

    def test_r6_content_local_t0(self) -> None:
        cfg = _cfg([{"match": "docs/**", "category": "content"}])
        r = vt.derive_tier([_fc("docs/typo-fix.md")], cfg)
        assert r.tier == "T0"
        assert r.rule == "R6"

    def test_r6_content_local_second_shape_t0(self) -> None:
        cfg = _cfg([{"match": "notes/**", "category": "content"}], magnitude={"ratio_threshold": 0.5})
        r = vt.derive_tier([_fc("notes/diary.md", ratio=0.05)], cfg)
        assert r.tier == "T0"
        assert r.rule == "R6"


# ── 集合聚合（就高不就低）────────────────────────────────────────────


class TestAggregation:
    def test_mixed_content_behavior_t1(self) -> None:
        cfg = _cfg(
            [
                {"match": "docs/**", "category": "content"},
                {"match": "src/**", "category": "behavior"},
            ]
        )
        r = vt.derive_tier([_fc("docs/typo.md"), _fc("src/a.py")], cfg)
        assert r.tier == "T1"
        assert r.rule == "R4"

    def test_mixed_content_contract_t2(self) -> None:
        cfg = _cfg(
            [
                {"match": "docs/**", "category": "content"},
                {"match": "config/**", "category": "contract"},
            ]
        )
        r = vt.derive_tier([_fc("docs/typo.md"), _fc("config/app.yaml")], cfg)
        assert r.tier == "T2"
        assert r.rule == "R1"

    def test_per_file_rationale_records_dimensions(self) -> None:
        cfg = _cfg(
            [
                {"match": "docs/**", "category": "content"},
                {"match": "mystery/**", "category": "behavior"},
            ]
        )
        r = vt.derive_tier([_fc("docs/typo.md"), _fc("mystery/x.bin")], cfg)
        by_path = {e["path"]: e for e in r.per_file}
        assert by_path["docs/typo.md"]["category"] == "content"
        assert by_path["mystery/x.bin"]["category"] == "behavior"
        # 每文件维度与来源齐备（推导依据可审计）
        for entry in r.per_file:
            assert entry["radius"]
            assert entry["magnitude"]
            assert entry["cost"]
            assert entry["source"] in ("mapping", "default-fallback")


# ── 安全性质 1：未知不落 T0 ──────────────────────────────────────────


class TestSafetyUnknownNotT0:
    def test_unmatched_file_falls_back_behavior_t1(self) -> None:
        cfg = _cfg([{"match": "docs/**", "category": "content"}])
        r = vt.derive_tier([_fc("vendor/weird.xyz")], cfg)
        assert r.tier == "T1"
        assert r.per_file[0]["source"] == "default-fallback"

    def test_empty_mapping_still_t1(self) -> None:
        cfg = _cfg([])
        r = vt.derive_tier([_fc("anything.bin")], cfg)
        assert r.tier == "T1"

    def test_defaults_content_rejected(self) -> None:
        cfg = _cfg([], defaults={"category": "content"})
        with pytest.raises(ValueError, match="defaults"):
            vt.validate_config(cfg)


# ── 安全性质 2：只能升不能降 ─────────────────────────────────────────


class TestSafetyMonotonic:
    def test_config_floor_raises_t0_to_t2(self) -> None:
        cfg = _cfg(
            [{"match": "docs/**", "category": "content"}],
            tier_floor=[{"match": "docs/locked/**", "floor": "T2", "note": "钉子"}],
        )
        r = vt.derive_tier([_fc("docs/locked/a.md")], cfg)
        assert r.tier == "T2"

    def test_task_floor_raises_t0_to_t1(self) -> None:
        cfg = _cfg([{"match": "docs/**", "category": "content"}])
        r = vt.derive_tier([_fc("docs/typo.md")], cfg, task_floor="T1", floor_reason="人工审阅")
        assert r.tier == "T1"

    def test_floor_never_downgrades(self) -> None:
        cfg = _cfg([{"match": "config/**", "category": "contract"}])
        r = vt.derive_tier([_fc("config/app.yaml")], cfg, task_floor="T1", floor_reason="试降")
        assert r.tier == "T2"  # floor T1 < 派导 T2，就高

    def test_task_floor_without_reason_rejected(self) -> None:
        cfg = _cfg([{"match": "docs/**", "category": "content"}])
        with pytest.raises(ValueError, match="理由"):
            vt.derive_tier([_fc("docs/typo.md")], cfg, task_floor="T1")

    def test_invalid_floor_value_rejected(self) -> None:
        cfg = _cfg([{"match": "docs/**", "category": "content"}])
        with pytest.raises(ValueError, match="task_floor 非法"):
            vt.derive_tier([_fc("docs/typo.md")], cfg, task_floor="T3", floor_reason="x")

    def test_explore_guard_contract_still_t2(self) -> None:
        # 探索声明不可越契约面（T3 逃逸通道封死）
        cfg = _cfg([{"match": "config/**", "category": "contract"}])
        r = vt.derive_tier([_fc("config/app.yaml")], cfg, explore_declared=True)
        assert r.tier == "T2"

    def test_explore_guard_structural_still_t2(self) -> None:
        # 派导本应 T2 的变更集（behavior+structural），探索声明同样无效
        cfg = _cfg([{"match": "src/**", "category": "behavior"}])
        r = vt.derive_tier([_fc("src/core.py", event="file_renamed")], cfg, explore_declared=True)
        assert r.tier == "T2"

    def test_explore_honored_on_t0_content(self) -> None:
        cfg = _cfg([{"match": "docs/**", "category": "content"}])
        r = vt.derive_tier([_fc("docs/draft.md")], cfg, explore_declared=True)
        assert r.tier == "T3"

    def test_config_floor_beats_explore(self) -> None:
        cfg = _cfg(
            [{"match": "docs/**", "category": "content"}],
            tier_floor=[{"match": "docs/locked/**", "floor": "T2", "note": "钉子"}],
        )
        r = vt.derive_tier([_fc("docs/locked/draft.md")], cfg, explore_declared=True)
        assert r.tier == "T2"

    def test_floor_below_explore_no_downgrade_of_t3(self) -> None:
        # floor T1 与 T3：严格度 T3 < T1，floor 生效抬回 T1
        cfg = _cfg([{"match": "docs/**", "category": "content"}])
        r = vt.derive_tier([_fc("docs/draft.md")], cfg, explore_declared=True, task_floor="T1", floor_reason="复核")
        assert r.tier == "T1"


# ── 安全性质 3：可机械复算 ───────────────────────────────────────────


class TestDeterminism:
    def test_same_input_same_result(self) -> None:
        cfg = _cfg(
            [
                {"match": "docs/**", "category": "content"},
                {"match": "src/**", "category": "behavior"},
            ]
        )
        changes = [_fc("docs/a.md", ratio=0.1), _fc("src/b.py")]
        assert vt.derive_tier(changes, cfg) == vt.derive_tier(changes, cfg)


# ── 安全性质 4：映射顺序纪律（先匹配先得）───────────────────────────


class TestMappingOrder:
    SPECIFIC = {"match": "**/manifest.json", "category": "contract"}
    WIDE = {"match": "plugins/**", "category": "behavior"}

    def test_specific_first_wins(self) -> None:
        cfg = _cfg([self.SPECIFIC, self.WIDE])
        r = vt.derive_tier([_fc("plugins/x/manifest.json")], cfg)
        assert r.tier == "T2"
        assert r.rule == "R1"

    def test_wide_first_wins_instead(self) -> None:
        # 同一文件、宽规则在前 → behavior（纪律可观察：顺序即语义）
        cfg = _cfg([self.WIDE, self.SPECIFIC])
        r = vt.derive_tier([_fc("plugins/x/manifest.json")], cfg)
        assert r.tier == "T1"
        assert r.rule == "R4"


# ── 配置校验 fail-closed ─────────────────────────────────────────────


class TestConfigValidation:
    def test_missing_category_error(self) -> None:
        with pytest.raises(ValueError, match="category"):
            vt.validate_config(_cfg([{"match": "x/**"}]))

    def test_unknown_category_error(self) -> None:
        with pytest.raises(ValueError, match="category"):
            vt.validate_config(_cfg([{"match": "x/**", "category": "widget"}]))

    def test_unknown_radius_error(self) -> None:
        with pytest.raises(ValueError, match="radius"):
            vt.validate_config(_cfg([{"match": "x/**", "category": "content", "radius": "galaxy"}]))

    def test_unknown_cost_error(self) -> None:
        with pytest.raises(ValueError, match="cost"):
            vt.validate_config(_cfg([{"match": "x/**", "category": "content", "cost": "L9"}]))

    def test_tier_floor_invalid_value_error(self) -> None:
        with pytest.raises(ValueError, match="floor"):
            vt.validate_config(_cfg([], tier_floor=[{"match": "x/**", "floor": "T0", "note": "n"}]))

    def test_yaml_instance_loads(self) -> None:
        # 本仓映射实例（配置面）须能被通用引擎加载并通过校验
        cfg = vt.load_config(_REPO_ROOT / "config" / "verification-tier.yaml")
        assert vt.validate_config(cfg) == []


# ── CLI 冒烟（scripts/derive_tier.py）─────────────────────────


class TestCli:
    def _run(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: PLW1510 — 显式不检查退出码
            [sys.executable, str(_REPO_ROOT / "scripts" / "derive_tier.py"), *args],
            capture_output=True,
            text=True,
            cwd=str(cwd or _REPO_ROOT),
            timeout=60,
        )

    def test_doc_only_json_t0(self, tmp_path: Path) -> None:
        cfg = tmp_path / "tier.yaml"
        cfg.write_text(
            "version: 1\nmapping:\n  - match: 'docs/**'\n    category: content\ndefaults:\n  category: behavior\n",
            encoding="utf-8",
        )
        p = self._run("--config", str(cfg), "--changed", "docs/typo.md", "--json")
        assert p.returncode == 0, p.stderr
        out = json.loads(p.stdout)
        assert out["tier"] == "T0"

    def test_floor_without_reason_exit2(self, tmp_path: Path) -> None:
        cfg = tmp_path / "tier.yaml"
        cfg.write_text("version: 1\nmapping: []\ndefaults:\n  category: behavior\n", encoding="utf-8")
        p = self._run("--config", str(cfg), "--changed", "a.md", "--task-floor", "T1")
        assert p.returncode == 2
        assert "理由" in (p.stderr + p.stdout)

    def test_from_git_repo(self, tmp_path: Path) -> None:
        """真实依赖链路：tmp git 仓内制造行为面改动 → T1（非 mock）。

        改 20 行文件中的 2 行：改写比例 ~0.18 < 0.30 阈值 → local（非结构级）。
        """
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        (tmp_path / "src").mkdir()
        base = "\n".join(f"line_{i} = {i}" for i in range(20)) + "\n"
        (tmp_path / "src" / "a.py").write_text(base, encoding="utf-8")
        cfg = tmp_path / "tier.yaml"
        cfg.write_text(
            "version: 1\nmapping:\n  - match: 'src/**'\n    category: behavior\ndefaults:\n  category: behavior\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
        subprocess.run(  # noqa: PLW1510 — 显式不检查退出码
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"],
            cwd=tmp_path,
            check=True,
        )
        new = "\n".join([f"line_{i} = {i}" for i in range(18)] + ["line_18 = 180", "line_19 = 1900"]) + "\n"
        (tmp_path / "src" / "a.py").write_text(new, encoding="utf-8")
        p = self._run("--config", str(cfg), "--from-git", "--json", cwd=tmp_path)
        assert p.returncode == 0, p.stderr
        out = json.loads(p.stdout)
        assert out["tier"] == "T1"


# ── 本仓映射实例反例（验收 2：判别力证据，打在真实配置上）────────────


class TestRepoConfigCounterExamples:
    """任务书反例三则 + 兜底，直接打在本仓配置实例 config/verification-tier.yaml。"""

    @pytest.fixture(scope="class")
    def repo_cfg(self) -> Any:
        return vt.load_config(_REPO_ROOT / "config" / "verification-tier.yaml")

    def test_doc_only_task_t0(self, repo_cfg: Any) -> None:
        """反例 1：只改文档的任务 → 必须推 T0。"""
        r = vt.derive_tier([_fc("docs/working/某说明.md")], repo_cfg)
        assert r.tier == "T0"

    def test_contract_touch_t2(self, repo_cfg: Any) -> None:
        """反例 2：触契约（插件清单）→ 必须推 T2。"""
        r = vt.derive_tier([_fc("plugins/shared/task_submit/plugin.json")], repo_cfg)
        assert r.tier == "T2"
        assert r.rule == "R1"

    def test_kernel_touch_t2(self, repo_cfg: Any) -> None:
        """反例 2 第二形态：触内核 → 契约 + 跨模块 → T2。"""
        r = vt.derive_tier([_fc("kernel/crates/engine/src/lib.rs")], repo_cfg)
        assert r.tier == "T2"

    def test_unmatched_file_at_least_t1(self, repo_cfg: Any) -> None:
        """反例 3：未命中映射的文件 → 至少 T1（未知不落 T0）。"""
        r = vt.derive_tier([_fc("third_party/mystery.bin")], repo_cfg)
        assert r.tier in ("T1", "T2")
        assert r.tier != "T0"

    def test_repo_config_tier_floor_pin(self, repo_cfg: Any) -> None:
        """本仓钉子：门禁执法面改动 ≥T1（内容类也会被抬回常规档）。"""
        r = vt.derive_tier([_fc("scripts/check_gate_protected.py")], repo_cfg)
        assert r.tier in ("T1", "T2")

    def test_cross_module_declared_radius(self, repo_cfg: Any) -> None:
        """declared 模块边界：跨 ≥2 模块的无显式 radius 文件 → cross → R5/R3 升档。"""
        r = vt.derive_tier(
            [_fc("scripts/a.py", ratio=0.05), _fc("frontend/src/b.ts", ratio=0.05)],
            repo_cfg,
        )
        entries = {e["path"]: e for e in r.per_file}
        assert entries["scripts/a.py"]["radius"] == "cross"
        assert entries["frontend/src/b.ts"]["radius"] == "cross"
        # 两文件均命中同一 behavior 宽规则；双模块触碰 → cross；local → R4=T1
        assert r.tier == "T1"
        assert r.rule == "R4"
