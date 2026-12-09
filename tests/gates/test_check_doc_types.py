# -*- coding: utf-8 -*-
# @feature: FP-DOCS 文档体系
"""D1 check_doc_types 回归（FP-DOCS AC-1 类型合法 / AC-4 状态枚举）。

防拟合：临时仓内构造 ≥2 组有区分度的文档形态（新类型/各旧类型/非法状态/
无 fm），棘轮边界（相等绿、超线红）与 fail-closed（基线缺位→2）都断言。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (str(_REPO_ROOT / "scripts"), str(_REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import check_doc_types as dt  # noqa: E402
from tests.gates.judgment_testkit import (  # noqa: E402
    make_feature_doc,
    make_old_type_doc,
    make_record_doc,
    write_base_baseline,
)


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class TestAC3_TypeEnum:
    def test_AC3_new_types_pass(self, repo):
        _write(repo, "docs/records/2099-01/a.md", make_record_doc(status="active"))
        result = dt.scan(repo)
        assert result.violations == []
        assert result.scanned >= 2

    def test_AC3_old_type_is_warn(self, repo):
        _write(repo, "docs/notes/report-a.md", make_old_type_doc("report"))
        result = dt.scan(repo)
        olds = [v for v in result.violations if v.kind == "old_type"]
        assert len(olds) == 1
        assert olds[0].severity == "warn"
        assert "report" in olds[0].message

    def test_AC3_each_legacy_type_detected(self, repo):
        # ≥2 组区分输入：两种旧类型各报一条（证明不是只认 report）
        _write(repo, "docs/a.md", make_old_type_doc("adr"))
        _write(repo, "docs/b.md", make_old_type_doc("ledger"))
        result = dt.scan(repo)
        olds = {v.path for v in result.violations if v.kind == "old_type"}
        assert olds == {"docs/a.md", "docs/b.md"}

    def test_AC3_missing_type_is_old(self, repo):
        text = make_old_type_doc("report").replace("type: report\n", "")
        _write(repo, "docs/c.md", text)
        result = dt.scan(repo)
        assert any(v.kind == "old_type" and v.path == "docs/c.md" for v in result.violations)


class TestAC4_StatusEnum:
    def test_AC4_all_six_statuses_legal(self, repo):
        for i, status in enumerate(["draft", "active", "final", "superseded", "archived", "deprecated"]):
            _write(repo, f"docs/records/2099-01/s{i}.md", make_record_doc(status=status))
        result = dt.scan(repo)
        assert [v for v in result.violations if v.kind == "bad_status"] == []

    def test_AC4_illegal_status_is_block(self, repo):
        _write(repo, "docs/records/2099-01/bad.md", make_record_doc(status="in-review"))
        result = dt.scan(repo)
        bads = [v for v in result.violations if v.kind == "bad_status"]
        assert len(bads) == 1
        assert bads[0].severity == "block"

    def test_AC4_missing_status_is_block(self, repo):
        text = make_record_doc("active").replace("status: active\n", "")
        _write(repo, "docs/records/2099-01/nost.md", text)
        assert any(v.kind == "bad_status" for v in dt.scan(repo).violations)


class TestRatchet:
    def test_old_types_over_baseline_red(self, repo):
        for i in range(3):
            _write(repo, f"docs/old{i}.md", make_old_type_doc("report"))
        rel = write_base_baseline(repo, "doc-types-baseline.txt", {"old_types": 2})
        assert dt.run_gate(repo) == 1

    def test_old_types_equal_baseline_green(self, repo):
        for i in range(2):
            _write(repo, f"docs/old{i}.md", make_old_type_doc("report"))
        write_base_baseline(repo, "doc-types-baseline.txt", {"old_types": 2})
        assert dt.run_gate(repo) == 0

    def test_baseline_missing_env_error(self, repo):
        _write(repo, "docs/old0.md", make_old_type_doc("report"))
        assert dt.run_gate(repo) == 2

    def test_illegal_status_blocks_even_within_ratchet(self, repo):
        # status block 不受棘轮庇护：违例数为 0 也要红
        write_base_baseline(repo, "doc-types-baseline.txt", {"old_types": 0})
        _write(repo, "docs/records/2099-01/bad.md", make_record_doc(status="nope"))
        assert dt.run_gate(repo) == 1


class TestBaselinePrint:
    def test_init_baseline_prints_count(self, repo, capsys):
        _write(repo, "docs/x.md", make_old_type_doc("plan"))
        _write(repo, "docs/y.md", make_old_type_doc("report"))
        dt.print_baseline(repo)
        assert capsys.readouterr().out.strip() == "old_types: 2"


class TestCli:
    def test_cli_contract_three_modes(self, repo, capsys):
        # 进程内走真实 argparse 接线：门禁绿 / --init-baseline 打印 / 红 三态
        for i in range(2):
            _write(repo, f"docs/old{i}.md", make_old_type_doc("report"))
        write_base_baseline(repo, "doc-types-baseline.txt", {"old_types": 2})
        assert dt.main(["--init-baseline"], root=repo) == 0
        assert capsys.readouterr().out.strip() == "old_types: 2"
        assert dt.main([], root=repo) == 0  # 违例==基线，绿
        _write(repo, "docs/old2.md", make_old_type_doc("report"))
        assert dt.main([], root=repo) == 1  # 超基线，红

    def test_real_repo_subprocess_smoke(self):
        # 可移植性证据：真实子进程在真仓上跑 --init-baseline，零 AgentOS 依赖可独立执行
        proc = subprocess.run(
            [sys.executable, str(_REPO_ROOT / "scripts" / "check_doc_types.py"), "--init-baseline"],
            capture_output=True, text=True, timeout=120,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.startswith("old_types: ")
