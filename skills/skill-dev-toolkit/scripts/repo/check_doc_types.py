#!/usr/bin/env python3
# @feature: FP-DOCS 文档体系
"""D1 check_doc_types：文档类型与状态枚举闸（FP-DOCS AC-1 / AC-4）。

执法面（docs/ 下被跟踪 .md，排除 working；无 frontmatter 的归
check_doc_frontmatter 管，本检查器跳过）：
- type ∈ {feature, record}——旧类型（requirement/adr/plan/design/report/
  ledger/standard/draft）为 warn 级违例，走计数棘轮（存量入基线只减不增，
  新增旧类型超基线即红）；设计真值 FP-DOCS design.md §1.3「最终类型体系两类」。
- status ∈ 六枚举 {draft, active, final, superseded, archived, deprecated}
  ——非法为 block（FP-DOCS AC-4「状态枚举」行）。

CLI 契约（FP-DOCS AC-9）：
    python scripts/check_doc_types.py                # 门禁：绿=0 红=1 环境错=2
    python scripts/check_doc_types.py --json         # 机器可读结果
    python scripts/check_doc_types.py --init-baseline  # 打印 old_types 当前值

零 AgentOS 依赖：只 import 标准库 + scripts/judgment_gate（同为标准库）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

BASELINE_FILE = ".github/doc-types-baseline.txt"
COUNT_KEY = "old_types"


def scan(root: Path) -> jg.ScanResult:
    """扫描全部 docs .md：type 旧值 warn（棘轮计数）、status 非法 block。"""
    result = jg.ScanResult(checker="doc-types")
    for rel in jg.doc_md_files(root):
        fields = jg.parse_frontmatter(jg.read_doc(root, rel))
        if not fields:
            continue  # 无 fm：frontmatter 闸管辖，这里不重复报
        result.scanned += 1
        doc_type = fields.get("type", "")
        if doc_type not in jg.DOC_TYPES_NEW:
            result.violations.append(
                jg.Violation(
                    path=rel,
                    kind="old_type",
                    severity="warn",
                    message=f"type 「{doc_type or '（缺）'}」不在新体系枚举（允许 feature/record；存量入基线只减不增）",
                )
            )
        status = fields.get("status", "")
        if status not in jg.DOC_STATUSES:
            result.violations.append(
                jg.Violation(
                    path=rel,
                    kind="bad_status",
                    severity="block",
                    message=f"status 「{status or '（缺）'}」非法（允许 {sorted(jg.DOC_STATUSES)}）",
                )
            )
    return result


def print_baseline(root: Path) -> None:
    """打印当前基线值（--init-baseline）：旧类型计数。"""
    result = scan(root)
    n = sum(1 for v in result.violations if v.kind == "old_type")
    print(f"{COUNT_KEY}: {n}")


def run_gate(root: Path, *, json_flag: bool = False) -> int:
    """门禁执行：旧类型棘轮 + 非法 status block。"""
    result = scan(root)
    return jg.gate_exit(result, baseline_file=BASELINE_FILE, count_key=COUNT_KEY, root=root, json_flag=json_flag)


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="文档类型与状态枚举闸（FP-DOCS AC-1/AC-4）")
    jg.add_standard_args(parser)
    ns = parser.parse_args(argv)
    root = root if root is not None else jg.ROOT
    if ns.init_baseline:
        print_baseline(root)
        return 0
    return run_gate(root, json_flag=ns.json)


if __name__ == "__main__":
    sys.exit(main())
