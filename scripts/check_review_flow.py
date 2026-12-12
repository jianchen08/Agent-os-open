#!/usr/bin/env python3
# @feature: FP-JUDGMENT 统一判断与验证体系
# @ac: AC-9（FP-JUDGMENT 审查流程统一且覆盖三层）
"""D18 check_review_flow：审查流程统一闸（结论面机械子集）。

设计真值：docs/req/M-ENGINE/FP-JUDGMENT/FP-JUDGMENT.md AC-9「审查流程统一
且覆盖三层」——五环（定范围→派审查→出结论→判断覆盖→消费结论）、三层
（一致性/功能点/实现）、覆盖有判断者、agent 审查同形。设计取舍见同目录
design.md §3.11。

执法面（AC-9 判定条件的机械在位面，全 block 零容忍）：

| 契约 | 级别 | 判定 |
|---|---|---|
| 结论结构单源 | block | 结论 schema 符号（make_verdict / gate_completion / missing_items / VERDICT_VALUES 定义形态）只许出现在 plugins/shared/tasks/verdict.py——旁路定义即结论双源 |
| 覆盖有判断者 | block | verdict.py 必须定义 gate_completion 与 missing_items（环④的判断者在位；缺位 = 审完没人校覆盖面） |
| 单一入口/独立性（机械面） | block | 任务域之外的生产码引用 gate_completion / allow_complete 自判完成 = 自审自判旁路 |

五环接线现状（P5 机制打通已落）：环② 派审查分流 =
plugins/shared/tasks/review_dispatch.py（按 AC 判定条件表执行者字段路由，
task_submit 提交期接线）；环③ 出结论 = task_evaluate record_ac_verdicts
（审查方逐 AC 结论经 verdict.write_ac_verdicts 落账）；环④ 判断者 =
verdict.gate_completion / missing_items；环⑤ 消费 = task_reminder_impl /
tool.py 经 verdict.gate_referenced 消费（C3 探测 + C7 引用门）。
接线缺口如实上报不执法（extra.pending_wiring）：任务域消费接线消失时
（gate_referenced / gate_completion 消费者双双缺位）本闸上报，运行时接线
执法化（缺消费者升级 block）随 gate-change 流程另行升级。三层覆盖/
流程可回放两行判据依赖结论记录携带层字段与环记录，仍属 pending_surface。

相邻闸边界：结论落点的单写面/单读面由 check_single_write_surface 执法
（键位旁路扫描）；收尾门控行为由 plugins/shared/tasks/test_ac_gate.py
锁定——本闸不重复。

CLI 契约（FP-DOCS AC-9）：无参门禁（绿 0 / 红 1 / 环境错 2）、--json、
--init-baseline、--staged。零 AgentOS 依赖（标准库 + git）。基线
`.github/review-flow-baseline.txt`（存量 0，新增即红）。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

BASELINE_FILE = ".github/review-flow-baseline.txt"
KEYS_BY_KIND = {
    "verdict_schema_duplicate": "verdict_schema_duplicates",
    "coverage_judge_absent": "coverage_judge_absents",
    "self_judging_bypass": "self_judging_bypasses",
}

SCAN_ROOTS = ("plugins", "kernel", "scripts", "config")
SCAN_SUFFIXES = (".py", ".yaml", ".yml")

# 结论 schema 单源本体
VERDICT_MODULE = "plugins/shared/tasks/verdict.py"
# 任务域（状态机 + 判定面同插件）：任务域内的引用是判定面内部接线，不是旁路
TASK_DOMAIN_DIR = "plugins/shared/tasks/"
# 合法出现点白名单：执法器自引用 + 门禁注册表
WHITELIST = {
    "scripts/check_review_flow.py",
    "scripts/run_gates.py",
}

#: 结论 schema 符号的定义形态（def / 赋值）。
_SCHEMA_DEF_RES = {
    "make_verdict": re.compile(r"^def\s+make_verdict\s*\(", re.M),
    "gate_completion": re.compile(r"^def\s+gate_completion\s*\(", re.M),
    "missing_items": re.compile(r"^def\s+missing_items\s*\(", re.M),
    "VERDICT_VALUES": re.compile(r"^VERDICT_VALUES\s*[:=]", re.M),
}
#: 覆盖判断者必须在本体在位的两符号（环④）。
_JUDGE_SYMBOLS = ("gate_completion", "missing_items")
#: 自判旁路引用形态（读判断者结论自行定完成）。
_BYPASS_REF_RE = re.compile(r"gate_completion|allow_complete")

_TEST_PATH_RE = re.compile(r"(?:^|/)(?:test_[^/]*\.py$|[^/]*_test\.py$|tests/|__tests__/|conftest\.py$)")


def _iter_scan_files(root: Path) -> list[str]:
    """扫描面文件清单：跟踪面 ∩ 扫描根 ∩ 后缀 − 测试/临时/产物路径。"""
    if jg.staged_scope():
        files = jg.index_files(root)
    else:
        files = jg.git_tracked(root)
    out = []
    for f in files:
        if not f.endswith(SCAN_SUFFIXES) or f.endswith(".bak"):
            continue
        if not f.startswith(tuple(p + "/" for p in SCAN_ROOTS)):
            continue
        if _TEST_PATH_RE.search(f) or f.startswith("docs/"):
            continue
        out.append(f)
    return sorted(out)


def _read(root: Path, rel: str) -> str | None:
    try:
        return jg.read_doc(root, rel)
    except (OSError, RuntimeError):
        return None


def scan(root: Path) -> jg.ScanResult:
    """结论面三判据 + 接线缺口上报。"""
    result = jg.ScanResult(checker="review-flow")
    files = _iter_scan_files(root)
    texts: dict[str, str] = {}
    for rel in files:
        text = _read(root, rel)
        if text is not None:
            texts[rel] = text

    # ── 结论结构单源 + 自判旁路 ─────────────────────────────────────
    verdict_text = texts.get(VERDICT_MODULE)
    for rel, text in texts.items():
        if rel == VERDICT_MODULE or rel in WHITELIST:
            continue
        result.scanned += 1
        for sym, pattern in _SCHEMA_DEF_RES.items():
            if pattern.search(text):
                result.violations.append(
                    jg.Violation(
                        path=rel,
                        kind="verdict_schema_duplicate",
                        severity="block",
                        message=f"结论 schema 符号 {sym} 旁路定义（单源 = {VERDICT_MODULE}）",
                    )
                )
        if rel.startswith(TASK_DOMAIN_DIR):
            continue  # 任务域内的引用是判定面内部接线
        m = _BYPASS_REF_RE.search(text)
        if m:
            result.violations.append(
                jg.Violation(
                    path=rel,
                    kind="self_judging_bypass",
                    severity="block",
                    message=f"任务域之外引用 {m.group(0)} 自判完成（审查/收尾不得自审自判，AC-9 单一入口）",
                )
            )

    # ── 覆盖判断者在位 ──────────────────────────────────────────────
    if verdict_text is None:
        result.violations.append(
            jg.Violation(
                path=VERDICT_MODULE,
                kind="coverage_judge_absent",
                severity="block",
                message="结论 schema 本体缺位（环④覆盖判断者无处安放）",
            )
        )
        result.extra["pending_wiring"] = ["verdict.py 缺位：环③结论产出与环④判断者均未在位"]
    else:
        absent = [s for s in _JUDGE_SYMBOLS if f"def {s}(" not in verdict_text]
        if absent:
            for sym in absent:
                result.violations.append(
                    jg.Violation(
                        path=VERDICT_MODULE,
                        kind="coverage_judge_absent",
                        severity="block",
                        message=f"覆盖判断者缺位：verdict.py 未定义 {sym}（环④：审完须有人校覆盖面）",
                    )
                )
        # ── 环⑤接线缺口上报（不执法）：判断者须被任务域门控模块消费 ──
        # 消费形态两支：verdict.gate_referenced（C3 探测 / C7 引用门，B1 落地）
        # 或 verdict.gate_completion（AC-5 直接裁决）。字面检测两支任一在场即算
        # 接线在位；双双缺位 = 五环断链，如实上报。
        consumers = [
            rel
            for rel in texts
            if rel.startswith(TASK_DOMAIN_DIR)
            and rel != VERDICT_MODULE
            and ("gate_completion" in texts[rel] or "gate_referenced" in texts[rel])
        ]
        if not consumers:
            result.extra["pending_wiring"] = [
                "环⑤消费接线缺位：gate_completion/gate_referenced 无任务域门控模块消费"
                "（C3/C7 收尾与合并门链断——接线落地后本闸随 gate-change 升级为接线执法）",
            ]
    return result


def print_baseline(root: Path) -> None:
    """打印当前基线值（--init-baseline）：三类计数 + block 存量豁免行。"""
    result = scan(root)
    for key in KEYS_BY_KIND.values():
        kind = next(k for k, v in KEYS_BY_KIND.items() if v == key)
        print(f"{key}: {sum(1 for v in result.violations if v.kind == kind)}")
    drifts = sorted({v.path for v in result.violations})
    if drifts:
        print("# block 存量（逐行路径豁免，清偿后摘行）")
        for rel in drifts:
            print(rel)


def run_gate(root: Path, *, json_flag: bool = False) -> int:
    result = scan(root)
    return jg.gate_exit(result, baseline_file=BASELINE_FILE, keys_by_kind=KEYS_BY_KIND, root=root, json_flag=json_flag)


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="审查流程统一闸（FP-JUDGMENT AC-9 结论面机械子集）")
    jg.add_standard_args(parser)
    ns = parser.parse_args(argv)
    jg.apply_staged_flag(ns)
    root = root if root is not None else jg.ROOT
    try:
        if ns.init_baseline:
            print_baseline(root)
            return 0
        return run_gate(root, json_flag=ns.json)
    except RuntimeError as exc:
        return jg.env_error("review-flow", exc)


if __name__ == "__main__":
    sys.exit(main())
