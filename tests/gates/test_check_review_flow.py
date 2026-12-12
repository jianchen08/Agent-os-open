# @feature: FP-JUDGMENT 统一判断与验证体系
"""check_review_flow 回归（D18 审查流程统一闸：结论面机械子集）。

设计真值：docs/req/M-ENGINE/FP-JUDGMENT/FP-JUDGMENT.md AC-9「审查流程统一
且覆盖三层」（两次签发 active 快照均在位；现 draft 系 AC-13~15 后补待重签）。

锁定判定（AC-9 判定条件的机械在位面）：

- verdict_schema_duplicate：结论 schema 符号（make_verdict / gate_completion /
  missing_items / VERDICT_VALUES）在 plugins/shared/tasks/verdict.py 之外
  出现定义 → block（结论结构单源）；
- coverage_judge_absent：verdict.py 缺 gate_completion / missing_items
  （环④覆盖判断者在位）→ block；
- self_judging_bypass：任务域之外的生产码引用 gate_completion / allow_complete
  自判完成 → block（环①单一入口 / 独立性的机械面）。

接线缺口（环②③⑤ 派审查/出结论/消费接线）如实上报 extra.pending_wiring，
不在本闸执法（P5 C 项在飞建设；接线落地后随 gate-change 升级为接线执法）。

防拟合：临时仓 ≥2 组区分度输入（verdict.py 本体绿 / 旁路定义红 / 测试
消费豁免绿 / 任务域外引用红），性质断言（schema 符号定义只允许出现在
verdict.py，与其余文件名无关）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import check_review_flow as rf  # noqa: E402
import judgment_gate as jg  # noqa: E402

from tests.gates.judgment_testkit import write_base_baseline  # noqa: E402

VERDICT_BODY = (
    "VERDICT_VALUES = ('pass', 'fail', 'needs_human')\n\n\n"
    "def make_verdict(ac_id, dim, verdict, missing=None):\n"
    "    return {'ac_id': ac_id}\n\n\n"
    "def missing_items(verdicts):\n"
    "    return {}\n\n\n"
    "def gate_completion(verdicts):\n"
    "    return None\n"
)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = jg.init_temp_repo(tmp_path)
    p = root / "plugins" / "shared" / "tasks" / "verdict.py"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(VERDICT_BODY, encoding="utf-8")
    jg.commit_all(root, "verdict module")
    return root


def _put(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    jg.commit_all(root, f"add {rel}")


def test_verdict_module_alone_green(repo: Path) -> None:
    """只有 verdict.py 定义结论面 → 绿。"""
    result = rf.scan(repo)
    assert result.violations == []


def test_schema_duplicate_outside_tasks_red(repo: Path) -> None:
    """任务域之外重新定义 gate_completion → schema 旁路（block）。"""
    _put(repo, "plugins/shared/rogue/judge.py", "def gate_completion(v):\n    return None\n")
    result = rf.scan(repo)
    dup = [v for v in result.violations if v.kind == "verdict_schema_duplicate"]
    assert len(dup) == 1
    assert dup[0].severity == "block"


def test_schema_duplicate_inside_tasks_non_verdict_red(repo: Path) -> None:
    """任务域内、verdict.py 之外的旁路定义同样红（单源 = verdict.py）。"""
    _put(repo, "plugins/shared/tasks/tool.py", "def missing_items(v):\n    return {}\n")
    result = rf.scan(repo)
    dup = [v for v in result.violations if v.kind == "verdict_schema_duplicate"]
    assert len(dup) == 1


def test_coverage_judge_absent_red(repo: Path) -> None:
    """verdict.py 缺覆盖判断者（删 missing_items）→ block。"""
    (repo / "plugins" / "shared" / "tasks" / "verdict.py").write_text(
        VERDICT_BODY.split("def missing_items", maxsplit=1)[0], encoding="utf-8"
    )
    jg.commit_all(repo, "strip judge")
    result = rf.scan(repo)
    assert any(v.kind == "coverage_judge_absent" for v in result.violations)


def test_test_file_reference_exempt(repo: Path) -> None:
    """测试文件引用 gate_completion → 豁免（测试是合法消费面）。"""
    _put(repo, "plugins/shared/tasks/test_gate.py", "from verdict import gate_completion\n")
    result = rf.scan(repo)
    assert not any(v.kind == "self_judging_bypass" for v in result.violations)


def test_self_judging_reference_outside_tasks_red(repo: Path) -> None:
    """任务域之外生产码引用 gate_completion 自判 → block。"""
    _put(repo, "plugins/shared/rogue/finisher.py", "decision = gate_completion(verdicts)\n")
    result = rf.scan(repo)
    bypass = [v for v in result.violations if v.kind == "self_judging_bypass"]
    assert len(bypass) == 1
    assert bypass[0].severity == "block"


def test_pending_wiring_reported(repo: Path) -> None:
    """环⑤接线缺口（gate_completion/gate_referenced 无任务域门控模块消费）→ extra 上报不执法。"""
    result = rf.scan(repo)
    assert result.violations == []
    assert "pending_wiring" in result.extra
    assert result.extra["pending_wiring"]


def test_pending_wiring_cleared_with_gate_referenced_consumer(repo: Path) -> None:
    """任务域模块经 gate_referenced 消费判断者（C3/C7 接线形态）→ pending_wiring 清除。"""
    _put(repo, "plugins/shared/tasks/tool.py", "decision = _verdict_mod.gate_referenced(refs, verdicts)\n")
    result = rf.scan(repo)
    assert result.violations == []
    assert "pending_wiring" not in result.extra or not result.extra["pending_wiring"]


def test_pending_wiring_cleared_with_gate_completion_consumer(repo: Path) -> None:
    """任务域模块直接消费 gate_completion（AC-5 裁决形态）→ pending_wiring 清除。"""
    _put(repo, "plugins/shared/tasks/gate_step.py", "decision = _verdict_mod.gate_completion(verdicts)\n")
    result = rf.scan(repo)
    assert result.violations == []
    assert "pending_wiring" not in result.extra or not result.extra["pending_wiring"]


def test_gate_missing_baseline_fail_closed(repo: Path) -> None:
    """基线缺位 = fail-closed 退出 2。"""
    assert rf.main([], root=repo) == 2


def test_gate_red_with_zero_baseline(repo: Path) -> None:
    """零基线（存量 0）下旁路定义即红。"""
    _put(repo, "plugins/shared/rogue/judge.py", "VERDICT_VALUES = ('pass',)\n")
    write_base_baseline(repo, "review-flow-baseline.txt",
                        {"verdict_schema_duplicates": 0, "coverage_judge_absents": 0, "self_judging_bypasses": 0})
    assert rf.main([], root=repo) == 1


def test_init_baseline_prints_counts(repo: Path) -> None:
    """CLI 契约：--init-baseline 打印三类计数行。"""
    import contextlib
    import io

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert rf.main(["--init-baseline"], root=repo) == 0
    out = buf.getvalue()
    assert "verdict_schema_duplicates: 0" in out
    assert "coverage_judge_absents: 0" in out
    assert "self_judging_bypasses: 0" in out
