#!/usr/bin/env python3
# @feature: FP-DOCS 文档体系
"""check_doc_types：frontmatter 完整性 + 文档类型与状态枚举闸（FP-DOCS AC-1 / AC-4）。

执法面（docs/ 下 .md，排除 working 临时区与生成物 docs/INDEX.md）：
- 默认（CI/手动）：全树磁盘枚举，内容=工作区文件；
- ``--staged``（pre-commit hook）：git index 面（提交后将被存在的文件集），
  内容=暂存 blob——未跟踪散件不进面、未暂存改动不进判定；

执法条目：
- frontmatter 完整（block）：每份文档带 doc_id/type/status 三字段（AC-1
  判定条件「frontmatter 齐全」行；无 fm 或缺字段均为 block，存量可用
  ``init.py --adopt`` 补齐）；
- type ∈ {feature, record}——旧类型为 warn 级违例，走计数棘轮（存量入基线
  只减不增，新增旧类型超基线即红）；
- status ∈ 六枚举 {draft, active, final, superseded, archived, deprecated}
  ——非法为 block。

CLI 契约（FP-DOCS AC-9）：
    python3 check_doc_types.py                # 门禁：绿=0 红=1 环境错=2
    python3 check_doc_types.py --json         # 机器可读结果
    python3 check_doc_types.py --init-baseline  # 打印 old_types 当前值
    python3 check_doc_types.py --staged       # 只扫暂存面（hook 场景）

零依赖：只 import python3 标准库（+ 包内 _doc_gate，同为标准库实现）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import _doc_gate as jg

BASELINE_FILE = ".github/doc-types-baseline.txt"
COUNT_KEY = "old_types"
#: 生成物豁免（gen_doc_index 生成，无 frontmatter 是预期形态）。
GENERATED_FILES = frozenset({"docs/INDEX.md"})
#: frontmatter 必备三字段（AC-1「frontmatter 齐全」行）。
REQUIRED_FIELDS = ("doc_id", "type", "status")


def scan(root: Path, staged: bool = False) -> jg.ScanResult:
    """扫描 docs .md：fm 完整性 block、type 旧值 warn（棘轮计数）、status 非法 block。

    staged=True 时面=git index（提交后将被存在的文件集）、内容=暂存 blob；
    否则面=磁盘枚举、内容=工作区文件。"""
    if staged:
        rels = jg.index_files(root, "docs/")
    else:
        rels = jg.doc_md_files(root)

    def _text(rel: str) -> str:
        return jg.read_index_doc(root, rel) if staged else jg.read_doc(root, rel)

    result = jg.ScanResult(checker="doc-types")
    for rel in rels:
        if not rel.endswith(".md") or rel.startswith("docs/working/") or rel in GENERATED_FILES:
            continue
        fields = jg.parse_frontmatter(_text(rel))
        result.scanned += 1
        if fields is None:
            result.violations.append(
                jg.Violation(
                    path=rel,
                    kind="missing_frontmatter",
                    severity="block",
                    message="缺 frontmatter（须 doc_id/type/status 三字段，AC-1；存量可用 init.py --adopt 补齐）",
                )
            )
            continue
        for need in REQUIRED_FIELDS:
            if not fields.get(need):
                result.violations.append(
                    jg.Violation(
                        path=rel,
                        kind="missing_field",
                        severity="block",
                        message=f"frontmatter 缺 {need}（AC-1；存量可用 init.py --adopt 补齐）",
                    )
                )
        doc_type = fields.get("type", "")
        if doc_type and doc_type not in jg.DOC_TYPES_NEW:
            result.violations.append(
                jg.Violation(
                    path=rel,
                    kind="old_type",
                    severity="warn",
                    message=f"type 「{doc_type}」不在新体系枚举（允许 feature/record；存量入基线只减不增）",
                )
            )
        status = fields.get("status", "")
        if status and status not in jg.DOC_STATUSES:
            result.violations.append(
                jg.Violation(
                    path=rel,
                    kind="bad_status",
                    severity="block",
                    message=f"status 「{status}」非法（允许 {sorted(jg.DOC_STATUSES)}）",
                )
            )
    return result


def print_baseline(root: Path) -> None:
    """打印当前基线值（--init-baseline）：旧类型计数。"""
    result = scan(root)
    n = sum(1 for v in result.violations if v.kind == "old_type")
    print(f"{COUNT_KEY}: {n}")


def run_gate(root: Path, *, json_flag: bool = False, staged: bool = False) -> int:
    """门禁执行：fm 完整性 + 非法 status block；旧类型棘轮。"""
    result = scan(root, staged)
    return jg.gate_exit(result, baseline_file=BASELINE_FILE, count_key=COUNT_KEY, root=root, json_flag=json_flag)


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="frontmatter 完整性与类型状态枚举闸（FP-DOCS AC-1/AC-4）")
    jg.add_standard_args(parser)
    ns = parser.parse_args(argv)
    root = root if root is not None else Path.cwd()
    try:
        if ns.init_baseline:
            print_baseline(root)
            return 0
        return run_gate(root, json_flag=ns.json, staged=ns.staged)
    except RuntimeError as exc:
        print(f"doc-types: 环境错: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
