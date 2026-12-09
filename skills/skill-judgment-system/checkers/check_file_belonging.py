#!/usr/bin/env python3
# @feature: FP-DOCS 文档体系
"""check_file_belonging：文件归属闸（FP-DOCS AC-7「归属可判」）。

执法面（docs/ 下被跟踪 .md，排除 working 临时区；--staged 时取 git index
暂存面=提交后将被存在的文件集）——每个文件须可归入五类之一（FP-DOCS §1.5
两类 + 三样不进体系）：

| 类 | 路径形态 |
|---|---|
| 功能点文档（含补充说明） | ``docs/req/<DIR>/**``、``docs/PROJECT/<DIR>/**`` |
| 记录 | ``docs/records/YYYY-MM/<file>`` |
| 产物文档 | ``docs/guides/**`` |
| 规则与流程（代码面） | 不在 docs/ 下（config/rules、config/processes、skills），不进本扫描面 |
| 临时工作区 | ``docs/working/**``（期限归 TTL 检查管，不进本扫描面） |

未归类的散件（docs 根级、docs/decisions、docs/schemas、req 根级散件与
遗留子目录等）→ warn 计数棘轮：存量入基线只减不增。生成物
（docs/INDEX.md，由 gen_doc_index 生成）豁免。

CLI 契约（FP-DOCS AC-9）：无参门禁（绿 0 / 红 1 / 环境错 2）、--json、
--init-baseline、--staged。零依赖（标准库 + git）。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import _doc_gate as jg

BASELINE_FILE = ".github/file-belonging-baseline.txt"
COUNT_KEY = "unclassified"
#: 生成物豁免（脚本生成，不归人工组织）。
GENERATED_FILES = frozenset({"docs/INDEX.md"})
#: 一层真实年月分组（记录类判据，与 check_record_layout 同口径）。
_YEAR_MONTH_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")


def classify(rel: str) -> str | None:
    """按路径形态归类：返回类别名；未归类返回 None。"""
    parts = rel.split("/")
    if rel.startswith("docs/req/"):
        # req/<DIR>/<file> = 功能点文档；req 根级散件/遗留子目录不算
        rest = parts[2:]
        return "feature" if len(rest) >= 2 else None
    if rel.startswith("docs/PROJECT/"):
        rest = parts[2:]
        return "feature" if len(rest) >= 2 else None
    if rel.startswith("docs/records/"):
        rest = parts[2:]
        return "record" if len(rest) == 2 and _YEAR_MONTH_RE.fullmatch(rest[0]) else None
    if rel.startswith("docs/guides/"):
        return "product"
    return None


def scan(root: Path, staged: bool = False) -> jg.ScanResult:
    """扫描 docs 跟踪面：未归类 → warn。git 不可用抛 RuntimeError。"""
    result = jg.ScanResult(checker="file-belonging")
    if staged:
        tracked = jg.index_files(root)
    else:
        tracked = jg.tracked_docs(root)
    for rel in tracked:
        if not rel.endswith(".md") or rel.startswith("docs/working/"):
            continue
        result.scanned += 1
        if rel in GENERATED_FILES:
            continue
        if classify(rel) is None:
            result.violations.append(
                jg.Violation(
                    path=rel, kind="unclassified", severity="warn",
                    message="未归五类（功能点/记录/产物/规则/临时区）——归位或删除（AC-7）",
                )
            )
    return result


def run_gate(root: Path, *, json_flag: bool = False, staged: bool = False) -> int:
    result = scan(root, staged)
    return jg.gate_exit(result, baseline_file=BASELINE_FILE, count_key=COUNT_KEY, root=root, json_flag=json_flag)


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="文件归属闸（FP-DOCS AC-7）")
    jg.add_standard_args(parser)
    ns = parser.parse_args(argv)
    root = root if root is not None else Path.cwd()
    try:
        if ns.init_baseline:
            print(f"{COUNT_KEY}: {len(scan(root).violations)}")
            return 0
        return run_gate(root, json_flag=ns.json, staged=ns.staged)
    except RuntimeError as exc:
        print(f"file-belonging: 环境错: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
