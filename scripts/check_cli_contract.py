#!/usr/bin/env python3
# @feature: FP-DOCS 文档体系
"""D16 check_cli_contract：检查器 CLI 契约统一审计（FP-DOCS AC-9 的元检查器）。

审计对象 = 统一判断体系 P0 检查器族（FAMILY，含共享底座 judgment_gate 与
本检查器自身——元检查器自己也要守约）。两类静态审计：

| 契约 | 级别 | 判定 |
|---|---|---|
| 零外部依赖 | block（棘轮+豁免行） | import 面只允许 python3 标准库（``sys.stdlib_module_names`` 判定）+ 族内模块 judgment_gate |
| CLI 契约统一 | block（棘轮+豁免行） | 检查器（非库成员）源码含 ``--json`` 与 ``--init-baseline`` 接线、``def main``、``sys.exit(main())`` 退出码守卫 |
| 族员在位 | block（棘轮+豁免行） | FAMILY 成员文件全部存在 |

库成员（judgment_gate）只审 import 面不审 CLI 面。静态审计保证「改坏了契约
在提交那一刻被拦」；运行时三态行为由族内各自测试真子进程锁定，本闸不重复跑。

CLI 契约（自身也遵守）：无参门禁（绿 0 / 红 1 / 环境错 2）、--json、
--init-baseline。零 AgentOS 依赖（标准库）。
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

BASELINE_FILE = ".github/cli-contract-baseline.txt"
KEYS_BY_KIND = {
    "non_stdlib_import": "non_stdlib_imports",
    "family_member_missing": "family_missing",
    "missing_cli_flag": "missing_cli_flags",
    "missing_main": "missing_mains",
}
#: 审计族：P0 十检查器 + P5 切片A 五检查器 + 共享底座（库成员只审 import）。
FAMILY: tuple[str, ...] = (
    "judgment_gate",
    "check_doc_types",
    "check_feature_doc_structure",
    "check_record_layout",
    "check_file_belonging",
    "check_working_ttl",
    "gen_doc_index",
    "check_ac_completeness",
    "check_carrier_exists",
    "check_ac_dependencies",
    "check_cli_contract",
    "check_ac_judgment_coverage",
    "check_ac_traceability",
    "check_single_completion_authority",
    "check_review_flow",
    "check_step_data_volume",
    "check_redundant_fetch",
)
#: 库成员：无 CLI 面，只审 import。
LIB_MEMBERS = frozenset({"judgment_gate"})
#: 族内允许的本地模块（零 AgentOS 依赖边界：共享底座同为标准库实现）。
LOCAL_ALLOWED = frozenset({"judgment_gate"})


def audit_imports(source: str, rel: str) -> list[jg.Violation]:
    """AST 审计 import 面：非标准库且非族内 → block。"""
    violations: list[jg.Violation] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [jg.Violation(path=rel, line=exc.lineno or 0, kind="non_stdlib_import", severity="block",
                             message=f"语法不可解析: {exc}")]
    for node in ast.walk(tree):
        roots: list[tuple[int, str]] = []
        if isinstance(node, ast.Import):
            roots = [(node.lineno, alias.name.split(".")[0]) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots = [(node.lineno, node.module.split(".")[0])]
        # level>0 的相对导入只允许本族（当前族内无相对导入，出现即违规）
        elif isinstance(node, ast.ImportFrom) and node.level > 0:
            roots = [(node.lineno, node.module.split(".")[0] if node.module else ".")]
        for lineno, root_mod in roots:
            if root_mod in sys.stdlib_module_names or root_mod in LOCAL_ALLOWED:
                continue
            violations.append(
                jg.Violation(
                    path=rel, line=lineno, kind="non_stdlib_import", severity="block",
                    message=f"非标准库 import: {root_mod}（AC-9 零依赖：只许 python3 标准库 + judgment_gate）",
                )
            )
    return violations


def audit_cli_surface(source: str, rel: str) -> list[jg.Violation]:
    """CLI 契约面审计：--json / --init-baseline 经 argparse 接线 + main + 退出码守卫。

    接线判定认参数接线不认文本提及：``add_standard_args(``（契约单源复用）
    或显式 ``parser.add_argument("--json"`` + ``("--init-baseline"`` 双挂——
    docstring 里写到旗标名不算接线（提及不是契约）。
    """
    violations: list[jg.Violation] = []
    wired = "add_standard_args(" in source or (
        'parser.add_argument("--json"' in source and 'parser.add_argument("--init-baseline"' in source
    )
    if not wired:
        violations.append(
            jg.Violation(path=rel, kind="missing_cli_flag", severity="block",
                         message="缺 --json / --init-baseline argparse 接线（AC-9 CLI 契约）")
        )
    if "def main(" not in source:
        violations.append(
            jg.Violation(path=rel, kind="missing_main", severity="block",
                         message="缺 main(argv) 入口（AC-9 CLI 契约）")
        )
    elif "sys.exit(main())" not in source:
        violations.append(
            jg.Violation(path=rel, kind="missing_main", severity="block",
                         message="缺 sys.exit(main()) 退出码守卫（AC-9 红/绿/环境错三态）")
        )
    return violations


def scan(root: Path) -> jg.ScanResult:
    """审计族内全部成员：import 面 + CLI 面 + 在位。"""
    result = jg.ScanResult(checker="cli-contract")
    for member in FAMILY:
        rel = f"scripts/{member}.py"
        path = root / rel
        if not path.is_file():
            result.violations.append(
                jg.Violation(path=rel, kind="family_member_missing", severity="block",
                             message="族成员文件缺失")
            )
            continue
        result.scanned += 1
        source = path.read_text(encoding="utf-8", errors="replace")
        result.violations.extend(audit_imports(source, rel))
        if member not in LIB_MEMBERS:
            result.violations.extend(audit_cli_surface(source, rel))
    return result


def print_baseline(root: Path) -> None:
    """打印当前基线值（--init-baseline）：四类计数 + block 存量豁免行。"""
    result = scan(root)
    for kind, key in KEYS_BY_KIND.items():
        print(f"{key}: {sum(1 for v in result.violations if v.kind == kind)}")
    drifts = sorted({v.path for v in result.violations if v.severity == "block"})
    if drifts:
        print("# block 存量（逐行路径豁免，清偿后摘行）")
        for rel in drifts:
            print(rel)


def run_gate(root: Path, *, json_flag: bool = False) -> int:
    result = scan(root)
    return jg.gate_exit(result, baseline_file=BASELINE_FILE, keys_by_kind=KEYS_BY_KIND, root=root, json_flag=json_flag)


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查器 CLI 契约统一审计（FP-DOCS AC-9）")
    jg.add_standard_args(parser)
    ns = parser.parse_args(argv)
    root = root if root is not None else jg.ROOT
    if ns.init_baseline:
        print_baseline(root)
        return 0
    return run_gate(root, json_flag=ns.json)


if __name__ == "__main__":
    sys.exit(main())
