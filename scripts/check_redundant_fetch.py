#!/usr/bin/env python3
# @feature: FP-JUDGMENT 统一判断与验证体系
# @ac: AC-3（M-ENGINE 无冗余取用）
"""D20 check_redundant_fetch：冗余取用可辨闸（机制面在位）。

设计真值：docs/req/M-ENGINE/M-ENGINE.md AC-3「运转开销可归因」判定行
「无冗余取用：同一数据不在同一轮被多次全量取用（点查/缓存命中应可辨）」
（active，warn）；已有基础盘点 = [[docs/req/M-ENGINE/design.md]] §三。

执法面（点查/缓存命中可辨的机制面，fail-closed——锚点被改名/移除即红）：

| 锚点 | 承载什么 |
|---|---|
| ``iteration_share_keys`` + ``split_iteration_state``（engine steps） | 切片投喂 vs 全量克隆回退可辨（只读大键 Arc 共享基座，写集克隆用户裁定 2026-11-17） |
| ``assemble_state_slice``（invoker shared） | 按 state.reads 声明键的点键切片（点查形态可辨） |
| ``set_state_point_reader``（tasks task_reminder_impl） | 任务域点查读面（单行点查 vs 聚合可辨） |
| ``tool_cache_writer``（engine） | 工具结果缓存写入面（缓存命中可辨；trace 只留摘要定位符） |

任一锚点缺席 → ``fetch_distinction_missing``（block，零容忍）。

边界（相邻闸分工，docstring 同口径防双闸同罚）：同一数据同轮多次全量
取用的**调用点级行为执法**由 check_pipeline_step_io 承载（步骤提供方包内
存储读取调用点全量执法 + 双向棘轮）；本闸钉「可辨」的机制面。design §三
明载运行时冗余取用检测待建——如实上报 extra.pending_surface，不在此硬造。

CLI 契约（FP-DOCS AC-9）：无参门禁（绿 0 / 红 1 / 环境错 2）、--json、
--init-baseline、--staged。零 AgentOS 依赖（标准库 + git）。基线
`.github/redundant-fetch-baseline.txt`（存量 0，可辨机制退化即红）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

BASELINE_FILE = ".github/redundant-fetch-baseline.txt"
KEYS_BY_KIND = {
    "fetch_distinction_missing": "fetch_distinction_missing",
}

#: 可辨机制锚点（符号 → 载体文件）。锚点缺席与载体缺位同罪（fail-closed）：
#: 机制可辨性钉在具体载体上，载体被搬走即红，由当事人显式改锚点位置。
ANCHORS: dict[str, tuple[str, str]] = {
    "iteration_share_keys": ("kernel/crates/engine/src", "切片投喂 vs 全量克隆回退可辨"),
    "split_iteration_state": ("kernel/crates/engine/src", "切片基座拆分（点查/缓存命中可辨的前提）"),
    "assemble_state_slice": ("kernel/crates/invoker/src", "按声明键的点键切片（点查形态）"),
    "set_state_point_reader": ("plugins/shared/tasks", "任务域点查读面"),
    "tool_cache_writer": ("kernel/crates/engine/src", "工具结果缓存写入面（缓存命中）"),
}

_TEST_PATH_RE = "test"


def _texts_under(root: Path, prefix: str) -> str:
    """前缀目录下源码文本拼接（暂存面档读暂存 blob）。"""
    scan_prefix = prefix + "/"
    if jg.staged_scope():
        files = jg.index_files(root, scan_prefix)
    else:
        base = root / prefix
        if not base.is_dir():
            return ""
        files = [p.relative_to(root).as_posix() for p in base.rglob("*") if p.is_file()]
    parts: list[str] = []
    for rel in files:
        if rel.endswith(".bak") or _TEST_PATH_RE in Path(rel).name:
            continue
        try:
            parts.append(jg.read_doc(root, rel))
        except (OSError, RuntimeError):
            continue
    return "\n".join(parts)


def scan(root: Path) -> jg.ScanResult:
    """逐锚点核在位性（符号须在其归属目录的源码文本中出现）。"""
    result = jg.ScanResult(checker="redundant-fetch")
    corpora = {prefix: _texts_under(root, prefix) for prefix in {p for p, _ in ANCHORS.values()}}
    for symbol, (prefix, what) in ANCHORS.items():
        corpus = corpora.get(prefix, "")
        if corpus:
            result.scanned += 1
        if symbol in corpus:
            continue
        result.violations.append(
            jg.Violation(
                path=prefix,
                kind="fetch_distinction_missing",
                severity="block",
                message=f"可辨机制锚点缺席：{symbol}（{what}）",
            )
        )
    result.extra["pending_surface"] = [
        "同一数据同轮多次全量取用的运行时检测：design §三 待建；调用点级行为执法由 "
        "check_pipeline_step_io（存储读取调用点全量执法 + 双向棘轮）承载，本闸钉「点查/缓存命中可辨」机制面",
    ]
    return result


def print_baseline(root: Path) -> None:
    """打印当前基线值（--init-baseline）：缺席计数 + 待补锚点行。"""
    result = scan(root)
    print(f"fetch_distinction_missing: {sum(1 for v in result.violations if v.kind == 'fetch_distinction_missing')}")
    for v in result.violations:
        if v.kind == "fetch_distinction_missing":
            print(f"{v.message}  # 待补锚点")


def run_gate(root: Path, *, json_flag: bool = False) -> int:
    result = scan(root)
    return jg.gate_exit(result, baseline_file=BASELINE_FILE, keys_by_kind=KEYS_BY_KIND, root=root, json_flag=json_flag)


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="冗余取用可辨闸（M-ENGINE AC-3 机制面）")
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
        return jg.env_error("redundant-fetch", exc)


if __name__ == "__main__":
    sys.exit(main())
