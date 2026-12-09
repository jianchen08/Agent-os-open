#!/usr/bin/env python3
# @feature: FP-DOCS 文档体系
"""check_working_ttl：临时区期限闸（FP-DOCS AC-8「TTL 期限 / 待归位清单」）。

执法面（docs/working/ 下被跟踪文件；--staged 时取 git index 暂存面）：以
**最后一次提交时间**计龄，超过 TTL（默认 7 天，环境变量
``AGENTOS_WORKING_TTL_DAYS`` 可调）未动的文件进待归位清单——到期要么归位
（移出 working，落两大类）要么删。

范围声明（AC-8 判定条件「待归位清单」行）：本检查器实现「超期列入待归位
清单 + 棘轮只减不增」；该行的「超 2 个周期升为阻断」依赖「周期」的量化
定义（多长是一个周期、从何锚点起算），属提出方待补判据，不在本包执法
范围——判据补齐后在本检查器扩展，不改 CLI 契约。

棘轮模型（存量不阻断、只减不增）：
- 基线豁免行 = 存量超期文件（逐行路径 + ``# 归因``）；
- 当前超期集合 − 基线豁免 = **新增超期** → 红（block）；
- 无提交史的文件跳过（刚创建未提交不判龄）。

时间面只用 git 提交时间，不用文件 mtime（clone/检出会重置 mtime，
提交时间才是「这个文件多久没动」的可信证据，且测试可控）。

CLI 契约（FP-DOCS AC-9）：无参门禁（绿 0 / 红 1 / 环境错 2）、--json、
--init-baseline（打印待归位清单，可直接落盘为基线）、--staged。零依赖。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import _doc_gate as jg

BASELINE_FILE = ".github/working-ttl-baseline.txt"
COUNT_KEY = "overdue"
WORKING_PREFIX = "docs/working/"
DEFAULT_TTL_DAYS = 7


def ttl_days() -> int:
    """TTL 天数：环境变量可调（零依赖原则内——os.environ 是标准库）。"""
    raw = os.environ.get("AGENTOS_WORKING_TTL_DAYS", "")
    try:
        return int(raw) if raw.strip() else DEFAULT_TTL_DAYS
    except ValueError:
        return DEFAULT_TTL_DAYS


def scan(root: Path, staged: bool = False) -> jg.ScanResult:
    """扫描 working 临时区：超 TTL 未动的被跟踪文件 → warn（棘轮计数）。"""
    result = jg.ScanResult(checker="working-ttl")
    if staged:
        tracked = [f for f in jg.index_files(root) if f.startswith(WORKING_PREFIX)]
    else:
        tracked = [f for f in jg.tracked_docs(root) if f.startswith(WORKING_PREFIX)]
    if not tracked:
        return result
    times = jg.git_file_times(root, [WORKING_PREFIX])
    now = jg.now_epoch()
    limit = now - ttl_days() * 86400
    for rel in tracked:
        result.scanned += 1
        ts = times.get(rel)
        if ts is None:
            continue  # 无提交史：不判龄
        if ts < limit:  # 严格大于才列（恰在边界不动）
            age_days = (now - ts) // 86400
            result.violations.append(
                jg.Violation(
                    path=rel, kind="overdue", severity="warn",
                    message=f"超 TTL {ttl_days()} 天未归位（{age_days} 天）——归位或删除（AC-8）",
                )
            )
    return result


def run_gate(root: Path, *, json_flag: bool = False, staged: bool = False) -> int:
    """门禁：基线豁免行 = 存量超期；新增超期（不在豁免面）即红。"""
    result = scan(root, staged)
    return jg.gate_exit(
        result, baseline_file=BASELINE_FILE, keys_by_kind={"overdue": COUNT_KEY}, root=root, json_flag=json_flag
    )


def print_baseline(root: Path) -> None:
    """打印当前基线值（--init-baseline）：计数行 + 存量超期逐行豁免清单。"""
    result = scan(root)
    print(f"{COUNT_KEY}: {len(result.violations)}")
    for v in sorted(result.violations, key=lambda x: x.path):
        print(f"{v.path}  # 超 TTL 存量，归位后摘行")


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="临时区 TTL 期限闸（FP-DOCS AC-8）")
    jg.add_standard_args(parser)
    ns = parser.parse_args(argv)
    root = root if root is not None else Path.cwd()
    try:
        if ns.init_baseline:
            print_baseline(root)
            return 0
        return run_gate(root, json_flag=ns.json, staged=ns.staged)
    except RuntimeError as exc:
        print(f"working-ttl: 环境错: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
