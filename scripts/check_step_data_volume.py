#!/usr/bin/env python3
# @feature: FP-JUDGMENT 统一判断与验证体系
# @ac: AC-3（M-ENGINE 数据量可观测）
"""D19 check_step_data_volume：步骤数据量可观测闸（观测机制面在位）。

设计真值：docs/req/M-ENGINE/M-ENGINE.md AC-3「运转开销可归因」判定行
「数据量可观测：每步读写的记录数/字节数落 trace，超阈值可告警」（active，
warn）；已有基础盘点 = [[docs/req/M-ENGINE/design.md]] §三。

执法面（观测机制面，fail-closed——锚点被改名/移除即红，同 kernel-port-sync
的「抽取失败同样红，防闸退化成永绿假闸」口径）：

| 锚点 | 承载什么 |
|---|---|
| ``append_window_trace``（engine state_io） | 每步写入落 trace（plugin_id=step.id 可归因） |
| ``trace_mirror_digest`` + ``_trace_digest``（engine journal） | trace 内显式记录数（count）与逐项序列化字节数（chars） |
| ``approx_value_bytes``（engine transient） | 字节记账原语 |
| ``MAX_KEY_BYTES_PER_PROCESS`` / ``MAX_ACCUM_BYTES_PER_PROCESS`` + ``evict_accum_over_budget`` | 字节阈值与超阈执法（预算兜底） |
| ``INVARIANT_SUPPRESS_MIN_BYTES``（engine journal） | trace 同值跳过的字节阈值 |
| ``inc_step_hit``（engine metrics） | 步骤命中原语（AC-3 行 1 已有基础） |

任一锚点缺席 → ``volume_surface_missing``（block，零容忍）。

待建半边如实上报不执法（extra.pending_surface）：每步读写显式的记录数/
字节数字段落库字段、阈值触发告警发射——design §三 明载「两项待建」，运行
时行为由内核测试锁定；字段落库后本闸随 gate-change 收紧为字段执法。

CLI 契约（FP-DOCS AC-9）：无参门禁（绿 0 / 红 1 / 环境错 2）、--json、
--init-baseline、--staged。零 AgentOS 依赖（标准库 + git）。基线
`.github/step-data-volume-baseline.txt`（存量 0，观测面退化即红）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

BASELINE_FILE = ".github/step-data-volume-baseline.txt"
KEYS_BY_KIND = {
    "volume_surface_missing": "volume_surface_missing",
}

ENGINE_SRC = "kernel/crates/engine/src"

#: 观测面锚点（符号 → 在执法面承载什么）；``_trace_digest`` 字面量与
#: trace_mirror_digest 同文件，锚点缺席按符号独立报告。
ANCHORS: dict[str, str] = {
    "fn append_window_trace": "每步写入落 trace（步骤可归因）",
    "fn trace_mirror_digest": "trace 内记录数/字节数显式记账",
    '"_trace_digest"': "trace 摘要标记（count + 逐项 chars）",
    "fn approx_value_bytes": "字节记账原语",
    "MAX_KEY_BYTES_PER_PROCESS": "进程级字节预算阈值（A 区）",
    "MAX_ACCUM_BYTES_PER_PROCESS": "进程级字节预算阈值（累积区）",
    "evict_accum_over_budget": "超阈执法（预算兜底逐出）",
    "INVARIANT_SUPPRESS_MIN_BYTES": "trace 同值跳过字节阈值",
    "fn inc_step_hit": "步骤命中原语（AC-3 行 1 已有基础）",
}


def _engine_texts(root: Path) -> dict[str, str]:
    """engine 源码文件文本（暂存面档读暂存 blob；缺引擎源码树返回空 dict）。"""
    prefix = ENGINE_SRC + "/"
    if jg.staged_scope():
        files = [f for f in jg.index_files(root, prefix) if f.endswith(".rs")]
    else:
        base = root / ENGINE_SRC
        if not base.is_dir():
            return {}
        files = [p.relative_to(root).as_posix() for p in base.rglob("*.rs")]
    texts: dict[str, str] = {}
    for rel in files:
        try:
            texts[rel] = jg.read_doc(root, rel)
        except (OSError, RuntimeError):
            continue
    return texts


def scan(root: Path) -> jg.ScanResult:
    """逐锚点核在位性；全部文本拼接后检索（锚点可分布多文件）。"""
    result = jg.ScanResult(checker="step-data-volume")
    corpus = "\n".join(_engine_texts(root).values())
    if corpus:
        result.scanned = 1
    for needle, what in ANCHORS.items():
        if needle in corpus:
            continue
        result.violations.append(
            jg.Violation(
                path=ENGINE_SRC,
                kind="volume_surface_missing",
                severity="block",
                message=f"观测面锚点缺席：{needle.split()[-1]}（{what}）",
            )
        )
    if not corpus:
        result.violations.append(
            jg.Violation(
                path=ENGINE_SRC,
                kind="volume_surface_missing",
                severity="block",
                message="引擎源码树缺位（观测机制面无处安放，fail-closed）",
            )
        )
    result.extra["pending_surface"] = [
        "每步读写显式记录数/字节数字段落库字段：design §三 待建（本闸钉住既有字节记账与阈值面，"
        "字段落库后随 gate-change 收紧）",
        "阈值触发告警发射：运行时行为，由内核测试锁定；本闸执法阈值常量与超阈执法函数在位",
    ]
    return result


def print_baseline(root: Path) -> None:
    """打印当前基线值（--init-baseline）：缺席计数 + 存量锚点行。"""
    result = scan(root)
    print(f"volume_surface_missing: {sum(1 for v in result.violations if v.kind == 'volume_surface_missing')}")
    for v in result.violations:
        if v.kind == "volume_surface_missing":
            print(f"{v.message}  # 待补锚点")


def run_gate(root: Path, *, json_flag: bool = False) -> int:
    result = scan(root)
    return jg.gate_exit(result, baseline_file=BASELINE_FILE, keys_by_kind=KEYS_BY_KIND, root=root, json_flag=json_flag)


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="步骤数据量可观测闸（M-ENGINE AC-3 观测机制面）")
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
        return jg.env_error("step-data-volume", exc)


if __name__ == "__main__":
    sys.exit(main())
