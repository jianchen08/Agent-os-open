#!/usr/bin/env python3
# @feature: FP-DOCS 文档体系
"""D15 check_ac_dependencies：功能点间依赖引用闸（FP-JUDGMENT AC-11）。

A 功能点依赖 B 功能点时，必须在 A 的 AC 里显式引用 B 的具体 AC 条目；
引用必须可解析、禁止循环、不得反向依赖、被依赖方可反向索引。

| 契约 | 级别 | 判定 |
|---|---|---|
| 引用可解析 | block（棘轮+豁免行） | ``[[路径]] AC-n`` 的目标文件存在（缩写 ``[[...tail]]`` 经唯一尾段解析）且目标 AC 编号真实存在于该文件 |
| 无循环 | block（棘轮+豁免行） | 功能点依赖图无环（DFS 三色；文件自引用不算边） |
| 依赖有向 | warn（计数棘轮） | 下层（功能点主文件/其补充说明）引用上层聚合文件 = 反向依赖 |
| 双向可见 | （--json） | 反向索引 ``extra.reverse_index``：被依赖方 → 依赖方清单 |

扫描面：docs/req/ 与 docs/PROJECT/ 全部 .md 正文（围栏与行内代码内引用是
写法示例，不算边——复用 judgment_gate.iter_dep_refs）。

角色判定（依赖有向）：功能点子文件夹内文件（``req/<X>/<Y>/…``）= 下层；
其余（``req/<X>/<X>.md``、req 根 README 等）= 上层聚合。下层→上层 = 反向。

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

BASELINE_FILE = ".github/ac-dependencies-baseline.txt"
KEYS_BY_KIND = {
    "unresolved_ref": "unresolved_refs",
    "cycle": "cycles",
    "reverse_dep": "reverse_deps",
}
SCAN_ROOTS = ("docs/req/", "docs/PROJECT/")


def _scan_files(root: Path) -> list[str]:
    return [f for f in jg.doc_md_files(root) if f.startswith(SCAN_ROOTS)]


def resolve_target(all_docs: set[str], dst: str) -> str | None:
    """缩写形态（``...`` 开头）经唯一尾段解析；完整路径须在文档面内。"""
    if not dst.startswith("..."):
        return dst if dst in all_docs else None
    tail = dst.lstrip(".").lstrip("/")
    hits = [f for f in all_docs if f.endswith(tail)]
    return hits[0] if len(hits) == 1 else None


def _is_lower_layer(rel: str) -> bool:
    """下层角色：功能点子文件夹内文件（路径 ≥ ``req/<X>/<Y>/file`` 4 段）。

    上层聚合 = ``req/<X>/<X>.md``（模块文件）与 req 根散件（README 等）。
    """
    parts = rel.split("/")
    return len(parts) >= 4  # docs/req/<X>/<Y>/file.md 或 docs/PROJECT/<X>/<Y>/file.md


def _find_cycles(edges: dict[str, set[str]]) -> list[list[str]]:
    """DFS 三色找环，返回环路径清单（每环一条：A -> B -> A）。"""
    white, gray, black = 0, 1, 2
    color = dict.fromkeys(edges, white)
    cycles: list[list[str]] = []
    stack_path: list[str] = []

    def dfs(node: str) -> None:
        color[node] = gray
        stack_path.append(node)
        for nxt in sorted(edges.get(node, ())):
            if color.get(nxt, white) == gray:
                idx = stack_path.index(nxt) if nxt in stack_path else 0
                cycles.append([*stack_path[idx:], nxt])
            elif color.get(nxt, white) == white:
                dfs(nxt)
        stack_path.pop()
        color[node] = black

    for n in sorted(edges):
        if color[n] == white:
            dfs(n)
    return cycles


def scan(root: Path) -> jg.ScanResult:
    """扫描依赖引用：可解析 / 无环 / 有向 / 反向索引。"""
    result = jg.ScanResult(checker="ac-dependencies")
    files = _scan_files(root)
    all_docs = set(files)
    ac_index: dict[str, set[str]] = {}
    for rel in files:
        entries = jg.parse_ac_entries(jg.read_doc(root, rel))
        ac_index[rel] = {e.ac_id for e in entries}

    resolved: dict[str, set[str]] = {}
    reverse: dict[str, list[str]] = {}
    for rel in files:
        text = jg.read_doc(root, rel)
        for ref in jg.iter_dep_refs(text, rel):
            dst = resolve_target(all_docs, ref.dst)
            if dst is None:
                result.violations.append(
                    jg.Violation(
                        path=rel, line=ref.line_no, kind="unresolved_ref", severity="block",
                        message=f"依赖引用不可解析: [[{ref.dst}]] AC-{ref.ac_id}（目标文件不存在或缩写歧义）",
                    )
                )
                continue
            if f"AC-{ref.ac_id}" not in ac_index.get(dst, set()):
                result.violations.append(
                    jg.Violation(
                        path=rel, line=ref.line_no, kind="unresolved_ref", severity="block",
                        message=f"依赖引用的 AC 编号不存在: [[{ref.dst}]] AC-{ref.ac_id}",
                    )
                )
                continue
            if dst == rel:
                continue  # 文件自引用不是依赖边（功能点内部写法走裸 AC-n）
            resolved.setdefault(rel, set()).add(dst)
            reverse.setdefault(dst, []).append(rel)
            # 依赖有向：下层引用上层聚合 = 反向依赖（warn）
            if _is_lower_layer(rel) and not _is_lower_layer(dst):
                result.violations.append(
                    jg.Violation(
                        path=rel, line=ref.line_no, kind="reverse_dep", severity="warn",
                        message=f"反向依赖：下层 [[{rel}]] 引用上层聚合 [[{dst}]] AC-{ref.ac_id}",
                    )
                )

    edges = {src: set(dsts) for src, dsts in resolved.items()}
    for cycle in _find_cycles(edges):
        result.violations.append(
            jg.Violation(
                path=cycle[0], kind="cycle", severity="block",
                message="依赖环: " + " -> ".join(cycle),
            )
        )

    result.extra["reverse_index"] = {dst: sorted(set(srcs)) for dst, srcs in sorted(reverse.items())}
    result.extra["ref_count"] = sum(len(v) for v in resolved.values())
    return result


def print_baseline(root: Path) -> None:
    """打印当前基线值（--init-baseline）：三类计数 + block 存量豁免行。"""
    result = scan(root)
    for kind, key in KEYS_BY_KIND.items():
        print(f"{key}: {sum(1 for v in result.violations if v.kind == kind)}")
    drifts = sorted({v.path for v in result.violations if v.severity == "block"})
    if drifts:
        print("# block 存量（逐行路径豁免，清偿后摘行）")
        for rel in drifts:
            print(rel)


def run_gate(root: Path, *, json_flag: bool = False) -> int:
    result = scan(root)
    return jg.gate_exit(result, baseline_file=BASELINE_FILE, keys_by_kind=KEYS_BY_KIND, root=root, json_flag=json_flag)


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="功能点间依赖引用闸（FP-JUDGMENT AC-11）")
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
        return jg.env_error("ac-dependencies", exc)


if __name__ == "__main__":
    sys.exit(main())
