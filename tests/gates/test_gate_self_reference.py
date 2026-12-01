# @feature: FP-GATE-META 门禁自指断言 | @ci: python-coverage
"""门禁自指断言：预置违规样本必红、合规样本必绿（方法论 P4.1，CI 固定用例）。

验证链自身也是需求链（方案 c966daacaf83 §2.3，真值 docs/req/README.md）：
门禁被注入违规必须变红、喂合规样本必须绿；做不到这点的门禁是摆设
（M1 事故 89 例测试全绿、核心需求从未被任何断言看过的代价）。

覆盖面（本方法论 P3 接线触达的门禁）：
- check_rule_enforcement_tier（P3.2 触碰即清的执法面）：无档位规则文件入库 /
  档位矛盾 / gates 引用悬空 / 基线棘轮违规，四类注入必红；合规 fixture 必绿。
- check_doc_frontmatter（P0 req 体系 frontmatter 执法面）：缺三字段 / doc_id
  形态非法 / type 非法，注入必红；真实活文档必绿。
- check_gate_protected（门禁护门禁，P3.2 gate-change 口径的执法面）：受保护
  路径变更 strict 模式必红；无关路径必绿。

外部依赖（子进程 CLI、真实清单文件）走真实链路，不 mock 内部判定。
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]


def _load_script(name: str):
    path = _REPO / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name.removesuffix(".py"), mod)
    spec.loader.exec_module(mod)
    return mod


def _run_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *[str(a) for a in args]],
        capture_output=True,
        text=True,
        cwd=str(_REPO),
        timeout=120,
    )


def _write_registry(path: Path, entries: list[str]) -> None:
    body = "version: 2\nrules:\n" + "\n".join(entries) + "\n"
    path.write_text(body, encoding="utf-8")


# ── enforcement-tier：合规 fixture 必绿 ──────────────────────────────


def _compliant_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    (rules_dir / "sample_rule.md").write_text("# 合规规则样例\n", encoding="utf-8")
    registry = tmp_path / "tiers.yaml"
    # mechanical 档引用真实存在的 gate id（doc-paths）；review 档不带执法面
    _write_registry(
        registry,
        [
            "  - path: sample_rule.md",
            "    tier: mechanical",
            "    gates: [doc-paths]",
            "    note: 机械档合规样例",
        ],
    )
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("# 空基线\n", encoding="utf-8")
    return rules_dir, registry, baseline


def test_enforcement_tier_compliant_fixture_green(tmp_path: Path) -> None:
    """合规 fixture（登记档位 + 真实 gate id + 空基线）→ exit 0。"""
    rules_dir, registry, baseline = _compliant_fixture(tmp_path)
    proc = _run_cli(
        [
            _REPO / "scripts" / "check_rule_enforcement_tier.py",
            "--rules-dir",
            rules_dir,
            "--registry",
            registry,
            "--baseline",
            baseline,
        ]
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


# ── enforcement-tier：四类违规注入必红 ───────────────────────────────


def _tier_cli(tmp_path: Path, entries: list[str], baseline_lines: list[str]) -> subprocess.CompletedProcess[str]:
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir(exist_ok=True)
    (rules_dir / "sample_rule.md").write_text("# 规则\n", encoding="utf-8")
    registry = tmp_path / "tiers.yaml"
    _write_registry(registry, entries)
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("\n".join(baseline_lines) + "\n", encoding="utf-8")
    return _run_cli(
        [
            _REPO / "scripts" / "check_rule_enforcement_tier.py",
            "--rules-dir",
            rules_dir,
            "--registry",
            registry,
            "--baseline",
            baseline,
        ]
    )


def test_violation_unregistered_rule_red(tmp_path: Path) -> None:
    """注入：规则文件存在但无档位登记、无基线豁免 → 必红（无档位不入库）。"""
    proc = _tier_cli(tmp_path, entries=[], baseline_lines=[])
    (tmp_path / "rules" / "rogue_rule.md").write_text("# 未登记规则\n", encoding="utf-8")
    proc = _run_cli(
        [
            _REPO / "scripts" / "check_rule_enforcement_tier.py",
            "--rules-dir",
            tmp_path / "rules",
            "--registry",
            tmp_path / "tiers.yaml",
            "--baseline",
            tmp_path / "baseline.txt",
        ]
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 1, combined
    assert "未登记执法档位" in combined


def test_violation_review_tier_with_gates_red(tmp_path: Path) -> None:
    """注入：review 档声明 gates（档位矛盾）→ 必红。"""
    proc = _tier_cli(
        tmp_path,
        entries=["  - path: sample_rule.md", "    tier: review", "    gates: [doc-paths]"],
        baseline_lines=[],
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 1, combined
    assert "档位矛盾" in combined


def test_violation_dangling_gate_ref_red(tmp_path: Path) -> None:
    """注入：mechanical 档 gates 引用 run_gates 不存在的 id → 必红（防悬空）。"""
    proc = _tier_cli(
        tmp_path,
        entries=["  - path: sample_rule.md", "    tier: mechanical", "    gates: [no-such-gate-id]"],
        baseline_lines=[],
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 1, combined
    assert "引用悬空" in combined


def test_violation_baseline_ratchet_red(tmp_path: Path) -> None:
    """注入：已登记档位的路径残留基线（棘轮违规）→ 必红（只减不增）。"""
    proc = _tier_cli(
        tmp_path,
        entries=["  - path: sample_rule.md", "    tier: review", "    note: 已登记"],
        baseline_lines=["sample_rule.md"],
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 1, combined
    assert "棘轮违规" in combined


# ── doc-frontmatter：违规注入必红 / 活体必绿 ─────────────────────────


def test_frontmatter_live_compliant_doc_green() -> None:
    """合规活体：真实 req 反向索引（P3.3 产物，frontmatter 合法）→ check 返回 None。"""
    mod = _load_script("check_doc_frontmatter.py")
    assert mod.check("docs/req/REVERSE_INDEX.md", new=True) is None


def test_violation_missing_frontmatter_red(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """注入：新增 docs 文档缺三字段 → 必红。"""
    mod = _load_script("check_doc_frontmatter.py")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "rogue.md").write_text("# 无 frontmatter\n", encoding="utf-8")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    result = mod.check("docs/rogue.md", new=True)
    assert result is not None and "缺 frontmatter" in result


def test_violation_malformed_doc_id_red(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """注入：doc_id 形态非法（非 YYYYMMDD-小写连字）→ 必红。"""
    mod = _load_script("check_doc_frontmatter.py")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "bad_id.md").write_text(
        "---\ndoc_id: NotAValidID\ntype: report\nstatus: active\n---\n# x\n", encoding="utf-8"
    )
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    result = mod.check("docs/bad_id.md", new=True)
    assert result is not None and "doc_id 形态非法" in result


def test_violation_illegal_type_red(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """注入：type 不在合法枚举 → 必红。"""
    mod = _load_script("check_doc_frontmatter.py")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "bad_type.md").write_text(
        "---\ndoc_id: 20261130-self-ref\ntype: not_a_type\nstatus: active\n---\n# x\n", encoding="utf-8"
    )
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    result = mod.check("docs/bad_type.md", new=True)
    assert result is not None and "type 非法或缺失" in result


# ── gate-protected：门禁护门禁 strict 面 ─────────────────────────────


def test_gate_protected_hit_strict_red() -> None:
    """注入：受保护路径（run_gates 本体）变更 + --strict → 必红（执法面不可被普通任务改动）。"""
    proc = _run_cli(
        [
            _REPO / "scripts" / "check_gate_protected.py",
            "--changed-files",
            "scripts/run_gates.py",
            "--strict",
        ]
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 1, combined
    assert "命中机械闸受保护清单" in combined


def test_gate_protected_unrelated_change_green() -> None:
    """合规：无关路径变更 → exit 0（真实清单文件，非 fixture）。"""
    proc = _run_cli(
        [
            _REPO / "scripts" / "check_gate_protected.py",
            "--changed-files",
            "docs/req/REVERSE_INDEX.md",
            "--strict",
        ]
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
