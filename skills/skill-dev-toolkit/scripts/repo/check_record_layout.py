#!/usr/bin/env python3
# @feature: FP-DOCS 文档体系
"""D3 check_record_layout：记录布局闸（FP-DOCS AC-4 记录三态流转）。

执法面（docs/records/ 下全部文件）：

- 布局分组（warn 棘轮）：记录只按 ``docs/records/YYYY-MM/<file>`` 一层分组；
  直接放 records 根、状态目录（draft/active/final 等子目录）、更深嵌套均违例
  （「状态写在 frontmatter，同一文件在生命周期内不换位置」AC-4）；
- final 不可改（block）：``status: final`` 的记录，取其 blob 历史中**第一次**
  变 final 的提交，其后任何 blob 变化（含未提交的工作区改动）即漂移
  （重出须新文件 + supersedes，FP-DOCS design §9.4.3）。无提交史的
  final 新件无从漂移，不报。

基线形态（--init-baseline 输出即基线文件内容，可直接落盘）：
``layout_violations: <count>`` 计数行 + final 漂移存量逐行路径豁免
（可带 ``# 归因`` 注释）。清理存量与收紧基线同刀、只减不增。

CLI 契约（FP-DOCS AC-9）：无参门禁（绿 0 / 红 1 / 环境错 2）、--json、
--init-baseline。零 AgentOS 依赖（标准库 + git）。
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

BASELINE_FILE = ".github/record-layout-baseline.txt"
KEYS_BY_KIND = {"layout": "layout_violations"}
#: 一层年月分组：``2026-12``。
_YEAR_MONTH_RE = re.compile(r"\d{4}-\d{2}")
RECORDS_PREFIX = "docs/records/"


def _blob_text(root: Path, sha: str) -> str | None:
    """读历史 blob 内容（``git cat-file -p <blob>``）；不可读返回 None。"""
    proc = subprocess.run(
        ["git", "cat-file", "-p", sha],
        cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False, timeout=30,
    )
    return proc.stdout if proc.returncode == 0 else None


def _check_layout(root: Path, result: jg.ScanResult) -> None:
    """一层年月分组检查：records 下任何非 ``YYYY-MM/<file>`` 形态均违例。"""
    base = root / RECORDS_PREFIX
    if not base.is_dir():
        return
    for p in sorted(base.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        result.scanned += 1
        rest = rel[len(RECORDS_PREFIX):].split("/")
        if len(rest) != 2 or not _YEAR_MONTH_RE.fullmatch(rest[0]):
            result.violations.append(
                jg.Violation(
                    path=rel, kind="layout", severity="warn",
                    message="记录须按 docs/records/YYYY-MM/<file> 一层分组（状态写 frontmatter 不另开目录，AC-4）",
                )
            )


def _final_records(root: Path) -> list[str]:
    """records 下 status=final 的记录清单。"""
    out: list[str] = []
    for rel in jg.doc_md_files(root):
        if not rel.startswith(RECORDS_PREFIX):
            continue
        fields = jg.parse_frontmatter(jg.read_doc(root, rel))
        if fields and fields.get("status") == "final":
            out.append(rel)
    return out


def _check_final_immutable(root: Path) -> list[jg.Violation]:
    """final 不可改检查：第一次变 final 之后 blob 不得再变（含工作区）。"""
    finals = _final_records(root)
    if not finals:
        return []
    history = jg.git_commit_blobs(root, [RECORDS_PREFIX])
    violations: list[jg.Violation] = []
    for rel in finals:
        hist = history.get(rel, [])
        if not hist:
            continue  # 新件首次即 final：无更早历史，无从漂移
        final_sha: str | None = None
        final_ts = 0
        for ts, sha in hist:  # 时间升序：首个 final 即锁定锚点
            fields = jg.parse_frontmatter(_blob_text(root, sha) or "")
            if fields is not None and fields.get("status") == "final":
                final_sha, final_ts = sha, ts
                break
        if final_sha is None:
            continue  # 历史中从未 final（现工作区才 final）：锚点在未提交改动里，无历史可比
        later = [sha for ts, sha in hist if ts >= final_ts and sha != final_sha]
        work_sha = jg.blob_sha_of_worktree(root, rel)
        if later or (work_sha is not None and work_sha != final_sha):
            violations.append(
                jg.Violation(
                    path=rel, kind="final_drift", severity="block",
                    message=f"final 后内容漂移（重出须新文件 + supersedes，AC-4；锁点 {final_ts}）",
                )
            )
    return violations


def scan(root: Path) -> jg.ScanResult:
    """扫描记录布局：分组检查 + final 不可变检查。git 不可用抛 RuntimeError。"""
    result = jg.ScanResult(checker="record-layout")
    _check_layout(root, result)
    result.violations.extend(_check_final_immutable(root))
    return result


def print_baseline(root: Path) -> None:
    """打印当前基线值（--init-baseline）：布局计数 + final 漂移存量豁免行。"""
    result = scan(root)
    print(f"layout_violations: {sum(1 for v in result.violations if v.kind == 'layout')}")
    drifts = sorted({v.path for v in result.violations if v.kind == "final_drift"})
    if drifts:
        print("# final 漂移存量（逐行路径豁免，清理同刀只减不增）")
        for rel in drifts:
            print(rel)


def run_gate(root: Path, *, json_flag: bool = False) -> int:
    result = scan(root)
    return jg.gate_exit(result, baseline_file=BASELINE_FILE, keys_by_kind=KEYS_BY_KIND, root=root, json_flag=json_flag)


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="记录布局闸（FP-DOCS AC-4）")
    jg.add_standard_args(parser)
    ns = parser.parse_args(argv)
    root = root if root is not None else jg.ROOT
    try:
        if ns.init_baseline:
            print_baseline(root)
            return 0
        return run_gate(root, json_flag=ns.json)
    except RuntimeError as exc:
        print(f"record-layout: 环境错: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
