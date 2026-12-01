# @feature: FP-0.2.dev_toolkit 统一门禁入口 | @vision: V1 可进化 | @ci: python-coverage
"""run_gates --tier 档位过滤回归（验证分级普适化·AC4）。

断行为口径（全部走真实 CLI dry-run，非 mock）：
- T0 剔除 FULL_ONLY_GATES 五件重型门禁（不占 T0 通道；差集 == 精确剔除，不多不少）；
- T0 结果集 ⊆ 无 tier 全量（性质：只缩不扩，防漏检方向）；
- T1/T2 恒全量——不提供任何低档少跑门禁的降强度选项（档位只能升不能降）；
- T3/T4 不是合法选项（T3 是降档形态，不进门禁过滤词表）；
- --tier 与 --mode/--filter 可叠加（修饰符语义）。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "run_gates.py"
FULL_ONLY = {"doc-baseline-sync", "working-index-fresh", "graph-check", "kernel-clippy", "frontend-lint-type"}


def _dry_run(*args: str) -> list[str]:
    r = subprocess.run(
        [sys.executable, str(_SCRIPT), *args, "--dry-run"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [ln.strip() for ln in r.stdout.splitlines() if ln.strip() and not ln.startswith("run_gates:")]


class TestTierT0Filters:
    @pytest.mark.parametrize("mode", ["fast", "all", "ci"])
    def test_t0_drops_full_only_and_only_shrinks(self, mode: str) -> None:
        base = _dry_run("--mode", mode)
        tiered = _dry_run("--mode", mode, "--tier", "T0")
        # 性质 1：只缩不扩
        assert set(tiered) <= set(base)
        # 性质 2：FULL_ONLY 成员全被剔（凡在 base 里的都不留）
        assert not (set(tiered) & FULL_ONLY)
        # 精确性：差集 == FULL_ONLY ∩ base（不多剔不少剔）
        assert set(base) - set(tiered) == FULL_ONLY & set(base)

    def test_tier_combinable_with_filter(self) -> None:
        # 修饰符语义：--filter 选两个，--tier T0 再剔其中的重型件
        got = _dry_run("--filter", "doc-paths,graph-check", "--tier", "T0")
        assert got == ["doc-paths"]


class TestTierLowGuard:
    @pytest.mark.parametrize("tier", ["T1", "T2"])
    def test_t1_t2_keep_everything(self, tier: str) -> None:
        base = _dry_run("--mode", "all")
        assert _dry_run("--mode", "all", "--tier", tier) == base

    @pytest.mark.parametrize("bad", ["T3", "T4", "t0"])
    def test_invalid_tier_rejected(self, bad: str) -> None:
        r = subprocess.run(
            [sys.executable, str(_SCRIPT), "--mode", "fast", "--tier", bad, "--dry-run"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert r.returncode == 2
