# -*- coding: utf-8 -*-
# @feature: FP-DOCS 文档体系
"""D16 check_cli_contract 回归（FP-DOCS AC-9 的元检查器：CLI 契约统一审计）。

防拟合：临时仓构造 ≥2 组区分输入——族齐+守约=绿；塞非标准库 import（yaml/
第三方伪名）=block；剥 --json 接线 / 剥 main / 剥 sys.exit = 各自违例；
族员缺失=block；真仓自审计冒烟（本族 11 件全绿才说明 P0 族自己守约）。
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (str(_REPO_ROOT / "scripts"), str(_REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import check_cli_contract as cc  # noqa: E402
from tests.gates.judgment_testkit import write_base_baseline  # noqa: E402

# 真仓族成员的最小守约样例（与族内实际形态同构：标准库 + --json/--init-baseline + main + sys.exit）
GOOD_CHECKER = '''#!/usr/bin/env python3
# @feature: FP-DOCS 文档体系
"""样例检查器（守约形态）。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

BASELINE_FILE = ".github/x-baseline.txt"


def scan(root: Path) -> jg.ScanResult:
    return jg.ScanResult(checker="x")


def run_gate(root: Path, *, json_flag: bool = False) -> int:
    return jg.gate_exit(scan(root), baseline_file=BASELINE_FILE, count_key="v", root=root, json_flag=json_flag)


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="x")
    jg.add_standard_args(parser)
    ns = parser.parse_args(argv)
    root = root if root is not None else jg.ROOT
    if ns.init_baseline:
        print("v: 0")
        return 0
    return run_gate(root, json_flag=ns.json)


if __name__ == "__main__":
    sys.exit(main())
'''

GOOD_LIB = '''#!/usr/bin/env python3
"""共享底座（库成员：无 CLI 面）。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
'''


def _seed_family(repo: Path, *, good_lib: str = GOOD_LIB) -> None:
    """播种守约的完整族（11 件）。"""
    scripts = repo / "scripts"
    scripts.mkdir(exist_ok=True)
    for member in cc.FAMILY:
        if member == "judgment_gate":
            (scripts / f"{member}.py").write_text(good_lib, encoding="utf-8")
        else:
            (scripts / f"{member}.py").write_text(GOOD_CHECKER, encoding="utf-8")


class TestAC1_ZeroDeps:
    def test_AC1_compliant_family_green(self, repo):
        _seed_family(repo)
        assert cc.scan(repo).violations == []
        assert cc.scan(repo).scanned == len(cc.FAMILY)

    def test_AC1_third_party_import_is_block(self, repo):
        _seed_family(repo)
        # ≥2 组区分输入：第三方包名与 AgentOS 内部模块名各一处
        (repo / "scripts/check_doc_types.py").write_text(
            GOOD_CHECKER.replace("import argparse", "import yaml\nimport argparse"), encoding="utf-8")
        (repo / "scripts/gen_doc_index.py").write_text(
            GOOD_CHECKER.replace("import argparse", "import agentos_kernel\nimport argparse"), encoding="utf-8")
        bad = {v.message.split(": ")[1].split("（")[0]: v.path for v in cc.scan(repo).violations if v.kind == "non_stdlib_import"}
        assert bad == {"yaml": "scripts/check_doc_types.py", "agentos_kernel": "scripts/gen_doc_index.py"}
        assert all(v.severity == "block" for v in cc.scan(repo).violations)

    def test_AC1_judgment_gate_import_allowed(self, repo):
        # 族内共享底座 import 合法（零 AgentOS 依赖边界：judgment_gate 同为标准库实现）
        _seed_family(repo)
        assert [v for v in cc.scan(repo).violations if "judgment_gate" in v.message] == []

    def test_AC1_bad_syntax_reported(self, repo):
        _seed_family(repo)
        (repo / "scripts/check_doc_types.py").write_text("def oops(:\n", encoding="utf-8")
        bad = [v for v in cc.scan(repo).violations if v.kind == "non_stdlib_import"]
        assert len(bad) == 1 and "语法不可解析" in bad[0].message

    def test_AC1_relative_import_outside_family_is_block(self, repo):
        _seed_family(repo)
        (repo / "scripts/check_doc_types.py").write_text(
            GOOD_CHECKER.replace("import judgment_gate as jg", "from ..plugins.shared.foo import bar"),
            encoding="utf-8")
        bad = [v for v in cc.scan(repo).violations if v.kind == "non_stdlib_import"]
        assert len(bad) == 1


class TestAC2_CliSurface:
    def test_AC2_missing_json_flag_is_block(self, repo):
        _seed_family(repo)
        stripped = GOOD_CHECKER.replace('jg.add_standard_args(parser)', 'parser.add_argument("--x", action="store_true")')
        (repo / "scripts/check_doc_types.py").write_text(stripped, encoding="utf-8")
        bad = [v for v in cc.scan(repo).violations if v.kind == "missing_cli_flag"]
        assert len(bad) == 1 and bad[0].severity == "block"

    def test_AC2_missing_main_is_block(self, repo):
        _seed_family(repo)
        (repo / "scripts/check_doc_types.py").write_text(
            GOOD_CHECKER.split("def main(")[0], encoding="utf-8")
        bad = [v for v in cc.scan(repo).violations if v.kind == "missing_main"]
        assert len(bad) == 1

    def test_AC2_missing_exit_guard_is_block(self, repo):
        _seed_family(repo)
        (repo / "scripts/check_doc_types.py").write_text(
            GOOD_CHECKER.replace("sys.exit(main())", "main()"), encoding="utf-8")
        bad = [v for v in cc.scan(repo).violations if v.kind == "missing_main"]
        assert len(bad) == 1 and "退出码守卫" in bad[0].message

    def test_AC2_lib_member_exempt_from_cli_audit(self, repo):
        # judgment_gate 是库成员：无 --json/main 不算违例
        _seed_family(repo, good_lib="# 标准库底座\nimport sys\n")
        assert [v for v in cc.scan(repo).violations if v.path.endswith("judgment_gate.py")] == []


class TestAC1_FamilyPresence:
    def test_AC1_missing_member_is_block(self, repo):
        _seed_family(repo)
        (repo / "scripts/check_record_layout.py").unlink()
        bad = [v for v in cc.scan(repo).violations if v.kind == "family_member_missing"]
        assert len(bad) == 1 and "check_record_layout" in bad[0].path


class TestGate:
    def _baseline(self, repo: Path) -> None:
        write_base_baseline(repo, "cli-contract-baseline.txt",
                            {"non_stdlib_imports": 0, "family_missing": 0, "missing_cli_flags": 0, "missing_mains": 0})

    def test_violation_red_then_exempt_green(self, repo):
        _seed_family(repo)
        self._baseline(repo)
        assert cc.run_gate(repo) == 0  # 守约族绿
        (repo / "scripts/check_doc_types.py").write_text(
            GOOD_CHECKER.replace("import argparse", "import yaml\nimport argparse"), encoding="utf-8")
        assert cc.run_gate(repo) == 1  # 非标准库 import → 红
        write_base_baseline(repo, "cli-contract-baseline.txt",
                            {"non_stdlib_imports": 0, "family_missing": 0, "missing_cli_flags": 0, "missing_mains": 0},
                            exempt={"scripts/check_doc_types.py"})
        assert cc.run_gate(repo) == 0  # 存量豁免 → 绿

    def test_baseline_missing_env_error(self, repo):
        _seed_family(repo)
        assert cc.run_gate(repo) == 2


class TestCli:
    def test_init_baseline_prints_four_keys(self, repo, capsys):
        _seed_family(repo)
        cc.print_baseline(repo)
        out = capsys.readouterr().out
        for key in ("non_stdlib_imports", "family_missing", "missing_cli_flags", "missing_mains"):
            assert f"{key}: 0" in out

    def test_real_repo_self_audit_smoke(self):
        # 真仓自审计：P0 族 11 件在真仓上全守约（零依赖+CLI 面）——这是 P0 的验收锚
        write_result = cc.scan(_REPO_ROOT := Path(__file__).resolve().parents[2])
        assert write_result.violations == []
        assert write_result.scanned == len(cc.FAMILY)
