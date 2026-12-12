#!/usr/bin/env python3
# @feature: FP-0.2.内核内存治理 同负载基准测量脚手架（出报告） | @ci: scripts-lint
"""同负载基准：从采样与事件产物算出每个场景的结果表（规程的取基准规则）。

设计真值 = docs/working/perf_20261209/基准场景与测量规程.md「逐指标取基准规则」。

取基准规则（写死，修复前后不得换算法）：
- 内存三列（总工作集 / 私有工作集 / 提交量）：取数窗内的稳态均值为主判定值，
  稳态最大与结束值并列报出；比值 = 提交量均值 ÷ 私有工作集均值（主），另报
  ÷ 总工作集（参考）。
- 时延类（管道轮 / 查询轮）：取数窗内成功轮的 ms 序列取 p50 / p95 / max；
  跳过与失败单列计数（跳过跨全跑统计——热身段的跳过同样意味着名义负载没跑满）。
- hindsight 核算口径（用户 2026-12-09 裁定）：只剔除「模型固有体积」，不剔整个
  进程；减项是参数（model_inherent_mb，默认 0 = 未实测按不减项出数），且剔除量
  按口径分别截到 hindsight 进程在该口径下的实测贡献以内——防参数大于实测时把
  其他进程的贡献也剔掉。基线与结果两侧同法同参数。
- 有效性门槛：采样错误 / 发车跳过 / 轮失败 / hindsight 状态与预期不符 / 计划外
  请求，任一出现即该轮作废重跑，不出判定。
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from bench_sampler import Sample, Subsystem, read_jsonl, totals_by_subsystem, tree_totals

MB = 1024 * 1024
_MIN_SAMPLES = 30


def percentile(values: list[float], q: float) -> float | None:
    """线性插值分位数（q ∈ [0,100]）；空序列返回 None。"""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    idx = (q / 100.0) * (len(ordered) - 1)
    lower = int(idx)
    frac = idx - lower
    if lower + 1 >= len(ordered):
        return ordered[-1]
    return ordered[lower] + frac * (ordered[lower + 1] - ordered[lower])


def _mb(value: int | None) -> float | None:
    return None if value is None else value / MB


def _stats(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"mean": None, "max": None, "last": None}
    return {"mean": sum(values) / len(values), "max": max(values), "last": values[-1]}


def memory_metrics(
    samples: Iterable[Sample],
    *,
    warmup_s: float,
    measure_s: float,
    model_inherent_mb: float = 0.0,
) -> dict[str, Any]:
    """内存与 CPU 面的取基准：稳态均值 / 最大 / 结束值 + 双比值 + hindsight 核算口径。"""
    window = [s for s in samples if warmup_s <= s.t_rel < warmup_s + measure_s]
    ok_samples = [s for s in window if s.error is None]
    tree_series: dict[str, list[float]] = {"ws": [], "ws_private": [], "commit": [], "cpu_s": []}
    missing_private = 0
    sub_sums: dict[str, dict[str, float]] = {}
    sub_missing_private = 0
    hind_series: dict[str, list[float]] = {"ws": [], "ws_private": [], "commit": []}
    state_counts: dict[str, int] = {}
    for s in ok_samples:
        totals = totals_by_subsystem(s.rows, s.pid_subs)
        tree = tree_totals(totals)
        for col in ("ws", "ws_private", "commit"):
            tree_series[col].append(float(getattr(tree, col)) / MB)
        tree_series["cpu_s"].append(float(tree.cpu_s))
        missing_private += tree.missing_ws_private
        for sub, totals_sub in totals.items():
            bucket = sub_sums.setdefault(
                sub.value, {"ws": 0.0, "ws_private": 0.0, "commit": 0.0, "n_samples": 0.0, "n_procs": 0.0}
            )
            bucket["ws"] += _mb(totals_sub.ws) or 0.0
            bucket["ws_private"] += _mb(totals_sub.ws_private) or 0.0
            bucket["commit"] += _mb(totals_sub.commit) or 0.0
            bucket["n_samples"] += 1
            bucket["n_procs"] += totals_sub.n
            sub_missing_private += totals_sub.missing_ws_private
        hind_rows = [r for r in s.rows if s.pid_subs.get(r.pid) is Subsystem.HINDSIGHT]
        state_counts[s.hindsight.state.value] = state_counts.get(s.hindsight.state.value, 0) + 1
        if hind_rows:
            hind_ws = sum(r.ws for r in hind_rows if r.ws is not None)
            hind_priv = sum(r.ws_private for r in hind_rows if r.ws_private is not None)
            hind_commit = sum(r.commit for r in hind_rows if r.commit is not None)
            if hind_ws:
                hind_series["ws"].append(hind_ws / MB)
            if hind_priv:
                hind_series["ws_private"].append(hind_priv / MB)
            if hind_commit:
                hind_series["commit"].append(hind_commit / MB)
    ws_stats = _stats(tree_series["ws"])
    priv_stats = _stats(tree_series["ws_private"])
    commit_stats = _stats(tree_series["commit"])
    ratio_private = None
    if priv_stats["mean"] and commit_stats["mean"]:
        ratio_private = commit_stats["mean"] / priv_stats["mean"]
    ratio_total = None
    if ws_stats["mean"] and commit_stats["mean"]:
        ratio_total = commit_stats["mean"] / ws_stats["mean"]
    hind_commit_mean = sum(hind_series["commit"]) / len(hind_series["commit"]) if hind_series["commit"] else None
    hind_priv_mean = (
        sum(hind_series["ws_private"]) / len(hind_series["ws_private"]) if hind_series["ws_private"] else None
    )
    # 核算口径：剔除量按口径截到 hindsight 的实测贡献以内（0 = 未实测按不减项出数）
    cut_commit = (
        min(model_inherent_mb, hind_commit_mean) if hind_commit_mean is not None else min(model_inherent_mb, 0.0)
    )
    cut_priv = min(model_inherent_mb, hind_priv_mean) if hind_priv_mean is not None else min(model_inherent_mb, 0.0)
    cut_commit = max(cut_commit, 0.0)
    cut_priv = max(cut_priv, 0.0)
    subsystems = {
        name: {
            "n_procs_mean": bucket["n_procs"] / bucket["n_samples"],
            "ws_mean": bucket["ws"] / bucket["n_samples"],
            "ws_private_mean": bucket["ws_private"] / bucket["n_samples"],
            "commit_mean": bucket["commit"] / bucket["n_samples"],
        }
        for name, bucket in sorted(sub_sums.items())
    }
    # 分子系统级的私有列缺失计数并入整树 missing_private（口径：整树列为准）
    note = (
        "模型固有体积未实测（WP-K），按不减项出数（= 全量实测）"
        if model_inherent_mb <= 0
        else f"已减模型固有体积 {model_inherent_mb:g} MB（两侧同参数）"
    )
    return {
        "n_samples": len(window),
        "n_sample_errors": len(window) - len(ok_samples),
        "tree": {
            **{"ws_mean": ws_stats["mean"], "ws_max": ws_stats["max"], "ws_last": ws_stats["last"]},
            **{
                "ws_private_mean": priv_stats["mean"],
                "ws_private_max": priv_stats["max"],
                "ws_private_last": priv_stats["last"],
            },
            **{
                "commit_mean": commit_stats["mean"],
                "commit_max": commit_stats["max"],
                "commit_last": commit_stats["last"],
            },
            "ratio_vs_private": ratio_private,
            "ratio_vs_total": ratio_total,
            "missing_ws_private": missing_private,
        },
        "subsystems": subsystems,
        "hindsight": {
            "state_counts": state_counts,
            "ws_mean": sum(hind_series["ws"]) / len(hind_series["ws"]) if hind_series["ws"] else None,
            "ws_private_mean": hind_priv_mean,
            "commit_mean": hind_commit_mean,
        },
        "accounting": {
            "model_inherent_mb": model_inherent_mb,
            "ws_private_mean": max((priv_stats["mean"] or 0.0) - cut_priv, 0.0),
            "commit_mean": max((commit_stats["mean"] or 0.0) - cut_commit, 0.0),
            "note": note,
        },
        "cpu_s_mean": _stats(tree_series["cpu_s"])["mean"],
    }


def read_events(path: Path) -> Iterator[dict[str, Any]]:
    """读负载事件 JSONL（缺 kind 的行上抛）。"""
    for record in read_jsonl(path):
        if "kind" not in record:
            raise ValueError(f"负载事件缺 kind 字段：{record!r}")
        yield record


def latency_metrics(events: Iterable[dict[str, Any]], *, warmup_s: float, measure_s: float) -> dict[str, Any]:
    """时延面的取基准：窗口内成功轮的 p50 / p95 / max；跳过跨全跑计数。"""
    out: dict[str, Any] = {}
    records = list(events)  # 两个口径各扫一遍，先物化
    for kind in ("chat", "query"):
        done_ok: list[float] = []
        errors = 0
        skips = 0
        issues = 0
        for e in records:
            name = str(e.get("kind") or "")
            t_rel = float(e.get("t_rel") or 0.0)
            in_window = warmup_s <= t_rel < warmup_s + measure_s
            if name == f"{kind}_issue":
                issues += 1
            elif name == f"{kind}_skip":
                skips += 1  # 热身段的跳过同样计（名义负载没跑满）
            elif name == f"{kind}_done" and in_window:
                if e.get("ok") is True:
                    done_ok.append(float(e.get("ms") or 0.0))
                else:
                    errors += 1
        out[kind] = {
            "n_ok": len(done_ok),
            "p50": percentile(done_ok, 50),
            "p95": percentile(done_ok, 95),
            "max": max(done_ok) if done_ok else None,
            "errors": errors,
            "skips": skips,
            "issues_expected": issues,
        }
    return out


def validity(
    mem: dict[str, Any],
    lat: dict[str, Any],
    *,
    hindsight_expected: str | None,
    unplanned_requests: int | None,
    min_samples: int = _MIN_SAMPLES,
) -> list[str]:
    """场景有效性门槛；返回全部问题（空 = 有效，可出判定）。"""
    problems: list[str] = []
    n = int(mem.get("n_samples") or 0)
    if n < min_samples:
        problems.append(f"采样拍数不足（{n} < {min_samples}），稳态均值不可信")
    if int(mem.get("n_sample_errors") or 0) > 0:
        problems.append(f"采样错误 {mem['n_sample_errors']} 次（错误拍不留数，窗口不完整）")
    for kind, label in (("chat", "管道轮"), ("query", "查询轮")):
        block = lat.get(kind) or {}
        if int(block.get("skips") or 0) > 0:
            problems.append(f"{label}发车跳过 {block['skips']} 次（名义负载没跑满）")
        if int(block.get("errors") or 0) > 0:
            problems.append(f"{label}失败 {block['errors']} 次")
    counts = (mem.get("hindsight") or {}).get("state_counts") or {}
    if hindsight_expected is not None:
        observed = {k: v for k, v in counts.items() if v and k != hindsight_expected}
        if observed:
            detail = ", ".join(f"{k}={v}" for k, v in sorted(observed.items()))
            problems.append(f"hindsight 状态与预期不符（预期 {hindsight_expected}，实测 {detail}）")
    if unplanned_requests is None:
        problems.append("上游替身的计划外请求计数缺失（stub 日志未并入）")
    elif unplanned_requests > 0:
        problems.append(f"上游替身收到 {unplanned_requests} 次计划外请求（负载不纯）")
    return problems


def judgment(before: float | None, after: float | None) -> dict[str, Any]:
    """前后对比：降幅百分比 + 是否过 50% 线。无可比值不判。"""
    if before is None or after is None or before <= 0:
        return {"before": before, "after": after, "reduction_pct": None, "pass_50": False}
    reduction = (before - after) / before * 100.0
    return {"before": before, "after": after, "reduction_pct": reduction, "pass_50": reduction >= 50.0}


def compare_memory(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    model_inherent_mb: float,
) -> list[dict[str, Any]]:
    """内存双口径的前后判定行（核算口径两侧同参数）。"""
    rows: list[dict[str, Any]] = []
    for kind, label in (("ws_private_mean", "私有工作集合计（主口径）"), ("commit_mean", "提交量合计（辅口径）")):
        v_before = (before.get("accounting") or {}).get(kind)
        v_after = (after.get("accounting") or {}).get(kind)
        rows.append({"kind": kind, "label": label, **judgment(v_before, v_after)})
    _ = model_inherent_mb  # 两侧核算已在 memory_metrics 内按同参数扣除
    return rows


def report_line(
    *,
    build: str,
    scenario: str,
    duration_s: float,
    metric: str,
    value: float | None,
    method: str,
    unit: str,
) -> str:
    """规程规定的报告行：每个场景 × 每个指标一行 JSON（带构建哈希、场景、时长）。"""
    return json.dumps(
        {
            "build": build,
            "scenario": scenario,
            "duration_s": duration_s,
            "metric": metric,
            "value": value,
            "method": method,
            "unit": unit,
        },
        ensure_ascii=False,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI：从采样 / 事件 / stub 日志出报告行与有效性结论；无效轮退出码 1。"""
    import argparse
    import json

    parser = argparse.ArgumentParser(description="同负载基准出报告")
    parser.add_argument("--samples", required=True, type=Path)
    parser.add_argument("--events", required=True, type=Path)
    parser.add_argument("--stub-log", type=Path, default=None, help="上游替身请求日志（计划外请求计数）")
    parser.add_argument("--scenario", required=True)
    parser.add_argument("--build", required=True, help="构建提交哈希")
    parser.add_argument("--warmup", type=float, default=300.0)
    parser.add_argument("--measure", type=float, default=600.0)
    parser.add_argument("--model-mb", type=float, default=0.0, help="hindsight 模型固有体积减项（默认 0 = 不减）")
    parser.add_argument(
        "--hindsight-expected", default="absent", help="hindsight 预期状态（absent/idle；传空串跳过检查）"
    )
    args = parser.parse_args(argv)
    samples = [Sample.from_json_line(json.dumps(record, ensure_ascii=False)) for record in read_jsonl(args.samples)]
    mem = memory_metrics(samples, warmup_s=args.warmup, measure_s=args.measure, model_inherent_mb=args.model_mb)
    lat = latency_metrics(read_events(args.events), warmup_s=args.warmup, measure_s=args.measure)
    unplanned: int | None = None
    if args.stub_log is not None:
        stub_records = list(read_jsonl(args.stub_log))
        unplanned = sum(1 for record in stub_records if record.get("slot") is None)
    problems = validity(
        mem,
        lat,
        hindsight_expected=args.hindsight_expected or None,
        unplanned_requests=unplanned,
    )
    methods = {"ws_private_mean": "稳态均值", "commit_mean": "稳态均值"}
    units = {"ws_private_mean": "MB", "commit_mean": "MB"}
    for kind in ("ws_private_mean", "commit_mean"):
        print(
            report_line(
                build=args.build,
                scenario=args.scenario,
                duration_s=args.measure,
                metric=kind,
                value=mem["accounting"].get(kind),
                method=methods.get(kind, ""),
                unit=units.get(kind, ""),
            )
        )
    print(json.dumps({"valid": not problems, "problems": problems, "memory": mem, "latency": lat}, ensure_ascii=False))
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
