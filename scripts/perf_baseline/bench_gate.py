#!/usr/bin/env python3
# @feature: FP-0.2.内核内存治理 同负载基准测量脚手架（判定门） | @ci: scripts-lint
"""同负载基准：判定门——bench_report 产出对照 baseline.json 阈值出判定（fail-closed）。

输入 = ``bench_report.py`` 的完整 stdout（JSONL：逐指标报告行 + 末行有效性摘要）。
逐指标行带 scenario/metric/value（提供场景定位与判定值），末行带 valid/problems
（承载规程的有效性门槛）；两者齐备才可判定，缺一即红（fail-closed）。

判定公式（direction 按基线条目）：
- ``max``（上限指标，越大越坏）：``value <= baseline.value * (1 + tolerance_pct/100)``
- ``min``（下限指标，越小越坏）：``value >= baseline.value * (1 - tolerance_pct/100)``

指标缺失 / 行值为 null / 场景无基线组 / 报告无效轮 / 报告内容缺陷 → 判定失败。
设计真值 = docs/working/perf_20261209/基准场景与测量规程.md（§5 取基准、§9 判定）+
docs/decisions/2026-12-12-perf-harness-ci-gate.md。

退出码：0 = 全部通过；1 = 判定失败（含报告内容缺陷——fail-closed，不出判定）；
2 = 环境错（基线/报告文件不可读、基线畸形——不是被测对象的错）。
stdout：先表格后末行 JSON（``--json`` 只出 JSON）；末行 JSON 恒存在且机器可读。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

#: 退出码契约（FP-DOCS AC-9：绿=0 红=1 环境错=2）。
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_ENV = 2

#: 基线条目必含字段（缺任一 = 基线畸形，环境错）。
_BASELINE_FIELDS = ("scenario", "metric", "value", "unit", "direction", "tolerance_pct", "source")

DIRECTIONS = ("max", "min")


class BaselineError(ValueError):
    """基线文件畸形（结构/字段/取值非法）。"""


class ReportError(ValueError):
    """报告内容缺陷（JSON 不可解析 / 行形态非法）——判定面 fail-closed 红。"""


def _is_number(value: Any) -> bool:
    """JSON 数值判定（排除 bool——Python 里 bool 是 int 子类）。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def load_baseline(path: Path) -> dict[str, dict[str, Any]]:
    """读基线阈值文件，返回 metrics 表（键 = "<scenario>.<metric>"）。

    结构/字段/取值非法抛 :class:`BaselineError`；文件不可读由调用方按 OSError 处理。
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    metrics = raw.get("metrics")
    if not isinstance(metrics, dict) or not metrics:
        raise BaselineError("基线缺 metrics 表或为空")
    out: dict[str, dict[str, Any]] = {}
    for key, entry in metrics.items():
        if not isinstance(entry, dict):
            raise BaselineError(f"基线条目 {key} 不是对象")
        for field in _BASELINE_FIELDS:
            if field not in entry:
                raise BaselineError(f"基线条目 {key} 缺字段 {field}")
        if entry["direction"] not in DIRECTIONS:
            raise BaselineError(f"基线条目 {key} direction 非法：{entry['direction']!r}（合法值 {DIRECTIONS}）")
        if not _is_number(entry["value"]):
            raise BaselineError(f"基线条目 {key} value 非法：{entry['value']!r}")
        if not _is_number(entry["tolerance_pct"]) or entry["tolerance_pct"] < 0:
            raise BaselineError(f"基线条目 {key} tolerance_pct 非法：{entry['tolerance_pct']!r}（须为非负数）")
        out[str(key)] = dict(entry)
    return out


def limit_of(entry: dict[str, Any]) -> float:
    """按 direction 换算判定线：max 取上界、min 取下界（容差百分比对基线值收缩）。"""
    tol = float(entry["tolerance_pct"]) / 100.0
    base = float(entry["value"])
    return base * (1.0 + tol) if entry["direction"] == "max" else base * (1.0 - tol)


def parse_report(text: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """解析 bench_report stdout：返回 (逐指标报告行, 末行有效性摘要或 None)。

    行含 metric+value+scenario = 报告行；行含 valid 键 = 摘要；其余键面（未来兼容
    增行）忽略。JSON 不可解析 / 非对象 / 报告行缺 scenario / 摘要多行 →
    :class:`ReportError`（fail-closed 红）。
    """
    rows: list[dict[str, Any]] = []
    summary: dict[str, Any] | None = None
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ReportError(f"报告第 {lineno} 行不是合法 JSON：{exc}") from exc
        if not isinstance(record, dict):
            raise ReportError(f"报告第 {lineno} 行不是 JSON 对象")
        if "valid" in record:
            if summary is not None:
                raise ReportError("报告含多行有效性摘要（bench_report 末行唯一）")
            summary = record
        elif "metric" in record and "value" in record:
            if "scenario" not in record:
                raise ReportError(f"报告第 {lineno} 行缺 scenario（无法定位基线组）")
            rows.append(record)
    return rows, summary


def judge(
    rows: list[dict[str, Any]],
    summary: dict[str, Any] | None,
    metrics: dict[str, dict[str, Any]],
) -> tuple[str | None, list[dict[str, Any]], list[str]]:
    """对报告行套基线阈值；返回 (场景号或 None, 逐项判定, 失败原因清单)。

    fail-closed 面：报告须恰含一个场景的逐指标行；基线须有该场景的条目组；基线组
    每条指标都必须在报告里找到非 null 值；末行有效性摘要必须存在且 valid=true。
    """
    failures: list[str] = []
    checks: list[dict[str, Any]] = []
    scenarios = sorted({str(row.get("scenario")) for row in rows})
    if len(scenarios) != 1:
        failures.append(f"报告须恰含一个场景的逐指标行，现 {scenarios or ['（无报告行）']}")
        return None, checks, failures
    scenario = scenarios[0]
    group = {key: entry for key, entry in metrics.items() if entry.get("scenario") == scenario}
    if not group:
        failures.append(f"基线无场景 {scenario} 的条目组（baseline.json 未收该场景）")
        return scenario, checks, failures
    by_metric: dict[str, dict[str, Any]] = {}
    for row in rows:
        metric = str(row.get("metric"))
        if metric in by_metric:
            raise ReportError(f"场景 {scenario} 指标 {metric} 出现多行报告")
        by_metric[metric] = row
    for key in sorted(group):
        entry = group[key]
        metric = str(entry["metric"])
        limit = limit_of(entry)
        raw = by_metric.get(metric, {}).get("value")
        # isinstance 内联收窄（自定义 _is_number 谓词 mypy 不认），bool 排除同口径
        value: float | None = float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None
        if value is None:
            verdict = "MISSING"
            failures.append(f"{key}: 指标缺失（报告无 {metric} 行或值为 null）——fail-closed 不放行")
        else:
            ok = value <= limit if entry["direction"] == "max" else value >= limit
            verdict = "PASS" if ok else "FAIL"
            if not ok:
                bound = "上限" if entry["direction"] == "max" else "下限"
                failures.append(
                    f"{key}: 实测 {value:.1f} {entry['unit']} 越过{bound}判定线 {limit:.1f} {entry['unit']}"
                    f"（基线 {float(entry['value']):.1f}，容差 {entry['tolerance_pct']}%）"
                )
        checks.append(
            {
                "key": key,
                "metric": metric,
                "direction": entry["direction"],
                "baseline": float(entry["value"]),
                "tolerance_pct": entry["tolerance_pct"],
                "limit": limit,
                "value": value,
                "unit": entry["unit"],
                "verdict": verdict,
            }
        )
    if summary is None:
        failures.append("报告缺末行有效性摘要（bench_report stdout 不完整，有效性门槛无法核对）")
    elif summary.get("valid") is not True:
        problems = "；".join(str(p) for p in (summary.get("problems") or [])) or "（未给出问题清单）"
        failures.append(f"该轮有效性门槛未过（bench_report 判无效）：{problems}")
    return scenario, checks, failures


def render_table(scenario: str | None, checks: list[dict[str, Any]], failures: list[str]) -> str:
    """人读表格：逐项判定行 + 失败清单；纯 ASCII 列名（对齐不受 CJK 宽度影响）。"""
    lines: list[str] = [f"bench_gate 场景 {scenario if scenario is not None else '（未知）'}"]
    header = f"{'metric':<18} {'dir':<5} {'baseline':>10} {'limit':>10} {'value':>10} {'unit':<6} verdict"
    lines.append(header)
    lines.append("-" * len(header))
    for check in checks:
        value_text = f"{check['value']:.1f}" if check["value"] is not None else "—"
        lines.append(
            f"{check['metric']:<18} {check['direction']:<5} {check['baseline']:>10.1f} "
            f"{check['limit']:>10.1f} {value_text:>10} "
            f"{check['unit']:<6} {check['verdict']}"
        )
    if not checks:
        lines.append("（无逐项判定——报告场景无法定位或基线无该场景组）")
    lines.append(f"判定：{'PASS' if not failures else 'FAIL'}（失败 {len(failures)} 项）")
    for failure in failures:
        lines.append(f"  - {failure}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI：读报告与基线 → 判定 → 表格 + 末行 JSON；退出码 0/1/2。"""
    import argparse

    parser = argparse.ArgumentParser(description="同负载基准判定门（bench_report 产出 × baseline 阈值）")
    parser.add_argument("--report", required=True, help="bench_report.py 的 stdout（JSONL 文件路径或 - = stdin）")
    parser.add_argument(
        "--baseline", required=True, type=Path, help="基线阈值 JSON（scripts/perf_baseline/baseline.json）"
    )
    parser.add_argument("--json", action="store_true", help="只输出末行 JSON（无人读表格）")
    args = parser.parse_args(argv)

    try:
        metrics = load_baseline(args.baseline)
    except (OSError, json.JSONDecodeError, BaselineError) as exc:
        print(f"bench_gate: 基线不可用（{args.baseline}）：{exc}", file=sys.stderr)
        return EXIT_ENV
    try:
        text = sys.stdin.read() if args.report == "-" else Path(args.report).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"bench_gate: 报告不可读（{args.report}）：{exc}", file=sys.stderr)
        return EXIT_ENV

    scenario: str | None = None
    checks: list[dict[str, Any]] = []
    failures: list[str] = []
    try:
        rows, summary = parse_report(text)
        scenario, checks, failures = judge(rows, summary, metrics)
    except ReportError as exc:
        # 报告内容缺陷属判定失败（fail-closed），不是环境错——被测面给的输入不可判定即红
        failures.append(f"报告内容缺陷：{exc}")

    passed = not failures
    payload = {"pass": passed, "scenario": scenario, "checks": checks, "failures": failures}
    if not args.json:
        print(render_table(scenario, checks, failures))
    print(json.dumps(payload, ensure_ascii=False))
    return EXIT_PASS if passed else EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
