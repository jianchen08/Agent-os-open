#!/usr/bin/env python3
# @feature: FP-DOCS 文档体系
"""D6 gen_doc_index：文档总索引生成器（FP-DOCS AC-6「文档总索引」）。

扫描 docs/ 全部 .md（排除 working 临时区与本索引自身）的 frontmatter，
聚合生成 ``docs/INDEX.md``——索引由脚本生成而非手写，改文档没重跑生成，
门禁报红（AC-6「可生成」+「索引新鲜」双条件）。

CLI 契约（FP-DOCS AC-9，生成器同守）：
    python scripts/gen_doc_index.py                # 门禁：INDEX 与源一致=0 / stale=1 / 环境错=2
    python scripts/gen_doc_index.py --write        # 重新生成 INDEX
    python scripts/gen_doc_index.py --json         # 机器可读（stale 布尔 + 计数）
    python scripts/gen_doc_index.py --init-baseline  # 打印当前统计（文档数/类型分布）

输出分节：功能点文档（type=feature）/ 记录（type=record）/ 其他（旧类型、
无 type、无 frontmatter——迁移批处理面，如实列出便于清偿）。同一扫描输入
输出字节级确定（排序稳定）——重复生成幂等。零 AgentOS 依赖（标准库 + git）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

INDEX_REL = "docs/INDEX.md"
WORKING_PREFIX = "docs/working/"
HEADER = """---
doc_id: 20261030-doc-index
type: record
status: active
---

<!-- 自动生成：scripts/gen_doc_index.py · 勿手改（手写会被门禁判 stale） -->
<!-- 重新生成：python scripts/gen_doc_index.py --write -->

# 文档索引

"""


def _title_of(text: str) -> str:
    """正文第一个 H1 标题；无则回退「（无标题）」。"""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("# ") and not s.startswith("## "):
            return s[2:].strip()
    return "（无标题）"


def collect(root: Path) -> list[dict[str, str]]:
    """扫描并归集全部索引条目（确定序：路径排序）。"""
    entries: list[dict[str, str]] = []
    for rel in jg.doc_md_files(root):
        if rel == INDEX_REL:
            continue
        text = jg.read_doc(root, rel)
        fields = jg.parse_frontmatter(text) or {}
        entries.append(
            {
                "path": rel,
                "doc_id": fields.get("doc_id", "（无 doc_id）"),
                "type": fields.get("type", "（无 type）"),
                "status": fields.get("status", "（无 status）"),
                "title": _title_of(jg.split_frontmatter(text)[1]),
            }
        )
    entries.sort(key=lambda e: e["path"])
    return entries


def render(entries: list[dict[str, str]]) -> str:
    """条目 → INDEX.md 全文（三类分节，排序稳定）。"""
    by_type: dict[str, list[dict[str, str]]] = {"feature": [], "record": [], "other": []}
    for e in entries:
        by_type.setdefault("other" if e["type"] not in ("feature", "record") else e["type"], []).append(e)
    lines = [HEADER]
    sections = (
        ("feature", "## 功能点文档", True),
        ("record", "## 记录", True),
        ("other", "## 其他（旧类型 / 无 type / 无 frontmatter——迁移批处理面）", True),
    )
    for key, heading, with_title in sections:
        items = by_type.get(key, [])
        lines.append(f"{heading}（{len(items)}）\n")
        if not items:
            lines.append("（无）\n\n")
            continue
        header_row = "| doc_id | type | status | 路径 | 标题 |" if with_title else "| doc_id | type | status | 路径 |"
        lines.append(header_row + "\n")
        cols = len(header_row.split("|")) - 2
        lines.append("|" + "---|" * cols + "\n")
        for e in items:
            row = f"| {e['doc_id']} | {e['type']} | {e['status']} | {e['path']} |"
            if with_title:
                row += f" {e['title']} |"
            lines.append(row + "\n")
        lines.append("\n")
    return "".join(lines).rstrip() + "\n"


def expected_index(root: Path) -> str:
    return render(collect(root))


def run_gate(root: Path, *, json_flag: bool = False) -> int:
    """门禁：现存 INDEX 与期望内容不一致 → 红（提示 --write）。"""
    result = jg.ScanResult(checker="doc-index")
    entries = collect(root)
    result.scanned = len(entries)
    expected = render(entries)
    current_path = root / INDEX_REL
    try:
        current = current_path.read_text(encoding="utf-8", errors="replace") if current_path.is_file() else ""
    except OSError as exc:
        print(f"doc-index: 环境错: INDEX 不可读: {exc}", file=sys.stderr)
        return 2
    stale = current != expected
    if stale:
        result.violations.append(
            jg.Violation(
                path=INDEX_REL, kind="stale", severity="block",
                message="INDEX 与源 frontmatter 不一致——跑 python scripts/gen_doc_index.py --write 重生成（AC-6）",
            )
        )
    if json_flag:
        result.extra["docs"] = len(entries)
        result.extra["stale"] = stale
        jg.emit_json(result)
        return 1 if stale else 0
    if stale:
        print("doc-index: docs/INDEX.md 过期（与源 frontmatter 不一致）→ 跑 --write 重生成")
        return 1
    print(f"doc-index: 索引新鲜（{len(entries)} 份文档）")
    return 0


def write_index(root: Path) -> int:
    """--write：重新生成 INDEX。"""
    target = root / INDEX_REL
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(expected_index(root), encoding="utf-8")
    print(f"doc-index: 已生成 {INDEX_REL}（{len(collect(root))} 份文档）")
    return 0


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="文档总索引生成器（FP-DOCS AC-6）")
    jg.add_standard_args(parser)
    parser.add_argument("--write", action="store_true", help="重新生成 docs/INDEX.md")
    ns = parser.parse_args(argv)
    root = root if root is not None else jg.ROOT
    if ns.init_baseline:
        entries = collect(root)
        print(f"docs: {len(entries)}")
        types: dict[str, int] = {}
        for e in entries:
            types[e["type"]] = types.get(e["type"], 0) + 1
        for t in sorted(types):
            print(f"type_{t}: {types[t]}")
        return 0
    if ns.write:
        return write_index(root)
    return run_gate(root, json_flag=ns.json)


if __name__ == "__main__":
    sys.exit(main())
