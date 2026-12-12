#!/usr/bin/env python3
# @feature: FP-DOCS 文档体系
"""D7 check_ac_completeness：AC 判定条件完整性闸（FP-JUDGMENT AC-2「每条 AC 可验」）。

执法面（docs/req/ 与 docs/PROJECT/ 下 type=feature 文档的每条 ``### AC-*``）：

| 契约 | 级别 | 判定 |
|---|---|---|
| 判定条件完整 | block | 每条 AC 至少一行判定条件，含执行者 ∈ {代码,模型,人类}、非空载体、阻断 ∈ {block,warn,ratchet}；缺表/缺列/无数据行/单元格非法均违例 |

结构解析单源 judgment_gate.parse_ac_entries（缺表/缺列/无数据行记在
``ACEntry.missing``）。⏳待建/待建 载体不算空载体——功能性文档允许声明
待建载体（实施计划已排期），完整性闸只抓「没写」不抓「还没实现」。

CLI 契约（FP-DOCS AC-9）：无参门禁（绿 0 / 红 1 / 环境错 2）、--json、
--init-baseline、--staged。零 AgentOS 依赖（标准库 + git）。

两档执法面：提交通道判暂存面（git index = 本次提交后将被存在的文件集，
内容读暂存 blob）——别人的未跟踪草稿、未暂存改动不进判定；全树档
（CI / 手动）判磁盘。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

BASELINE_FILE = ".github/ac-completeness-baseline.txt"
#: 全部为 block 的完整性违例——无存量可豁免，基线只留 fail-closed 哨兵。
COUNT_KEY = "incomplete"
FEATURE_ROOTS = ("docs/req/", "docs/PROJECT/")


def _feature_docs(root: Path) -> list[str]:
    out = []
    for rel in jg.doc_md_files(root):
        if not rel.startswith(FEATURE_ROOTS):
            continue
        fields = jg.parse_frontmatter(jg.read_doc(root, rel))
        if fields and fields.get("type") == "feature":
            out.append(rel)
    return sorted(out)


def scan(root: Path) -> jg.ScanResult:
    """扫描功能点文档：逐条 AC 校验判定条件四要素。"""
    result = jg.ScanResult(checker="ac-completeness")
    for rel in _feature_docs(root):
        entries = jg.parse_ac_entries(jg.read_doc(root, rel))
        result.scanned += len(entries)
        for entry in entries:
            for miss in entry.missing:
                result.violations.append(
                    jg.Violation(
                        path=rel, line=entry.line_no, kind="incomplete", severity="block",
                        message=f"{entry.ac_id} {miss}（FP-JUDGMENT AC-2：每条 AC 说清怎么验）",
                    )
                )
            for row in entry.rows:
                problems: list[str] = []
                if row.executor not in jg.AC_EXECUTORS:
                    problems.append(f"执行者「{row.executor}」∉ {{代码,模型,人类}}")
                if not row.carrier.strip():
                    problems.append("载体为空")
                # 载体路径真实性归 D8 check_carrier_exists 管，这里只抓「没写」
                if row.severity not in jg.AC_SEVERITIES:
                    problems.append(f"阻断「{row.severity}」∉ {{block,warn,ratchet}}")
                for problem in problems:
                    result.violations.append(
                        jg.Violation(
                            path=rel, line=entry.line_no, kind="incomplete", severity="block",
                            message=f"{entry.ac_id} 判定条件行不完整：{problem}",
                        )
                    )
    return result


def run_gate(root: Path, *, json_flag: bool = False) -> int:
    result = scan(root)
    return jg.gate_exit(result, baseline_file=BASELINE_FILE, count_key=COUNT_KEY, root=root, json_flag=json_flag)


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="AC 判定条件完整性闸（FP-JUDGMENT AC-2）")
    jg.add_standard_args(parser)
    ns = parser.parse_args(argv)
    jg.apply_staged_flag(ns)
    root = root if root is not None else jg.ROOT
    try:
        if ns.init_baseline:
            print(f"{COUNT_KEY}: {len(scan(root).violations)}")
            return 0
        return run_gate(root, json_flag=ns.json)
    except RuntimeError as exc:
        return jg.env_error("ac-completeness", exc)


if __name__ == "__main__":
    sys.exit(main())
