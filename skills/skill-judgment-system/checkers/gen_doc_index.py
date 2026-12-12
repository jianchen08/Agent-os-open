#!/usr/bin/env python3
# @feature: FP-DOCS 文档体系
"""gen_doc_index：文档总索引生成器（FP-DOCS AC-6「文档总索引」）。

扫描 docs/ 全部 .md（排除 working 临时区与本索引自身）的 frontmatter，
聚合生成 ``docs/INDEX.md``——索引由脚本生成而非手写，改文档没重跑生成，
门禁报红（AC-6「可生成」+「索引新鲜」双条件）。

执法面两档（同一 CLI 契约，AC-9）：
- 默认（CI/手动）：全树磁盘枚举，源=工作区文件；
- ``--staged``（pre-commit hook）：git index 面（提交后将被存在的文件集），
  源=暂存内容、比对对象=暂存的 INDEX——未跟踪散件、未暂存改动不进判定，
  不阻断与 docs 无关的提交；hook 场景重生成索引后须重新暂存。

CLI 契约（FP-DOCS AC-9，生成器同守）：
    python3 gen_doc_index.py                # 门禁：INDEX 与源一致=0 / stale=1 / 环境错=2
    python3 gen_doc_index.py --write        # 重新生成 INDEX
    python3 gen_doc_index.py --json         # 机器可读（stale 布尔 + 计数）
    python3 gen_doc_index.py --init-baseline  # 打印当前统计（文档数/类型分布）

输出分节：功能点文档（type=feature）/ 记录（type=record）/ 其他（旧类型、
无 type、无 frontmatter——迁移批处理面，如实列出便于清偿）。同一扫描输入
输出字节级确定（排序稳定）——重复生成幂等。零依赖（标准库 + git）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import _doc_gate as jg

INDEX_REL = "docs/INDEX.md"
WORKING_PREFIX = "docs/working/"
HEADER = """<!-- 自动生成：scripts/gen_doc_index.py · 勿手改（手写会被门禁判 stale） -->
<!-- 重新生成：python3 scripts/gen_doc_index.py --write -->

# 文档索引

"""


def _title_of(text: str) -> str:
    """正文第一个 H1 标题；无则回退「（无标题）」。"""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("# ") and not s.startswith("## "):
            return s[2:].strip()
    return "（无标题）"


def collect(root: Path, staged: bool = False) -> list[dict[str, str]]:
    """扫描并归集全部索引条目（确定序：路径排序）。

    staged=True 时源=git index（提交后状态，内容经 read_index_doc 读暂存
    blob）；否则源=工作区磁盘枚举。"""
    if staged:
        rels = [
            rel
            for rel in jg.index_files(root)
            if rel.endswith(".md") and rel != INDEX_REL and not rel.startswith(WORKING_PREFIX)
        ]
        texts = [(rel, jg.read_index_doc(root, rel)) for rel in rels]
    else:
        texts = [(rel, jg.read_doc(root, rel)) for rel in jg.doc_md_files(root) if rel != INDEX_REL]
    entries: list[dict[str, str]] = []
    for rel, text in texts:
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
        ("feature", "## 功能点文档"),
        ("record", "## 记录"),
        ("other", "## 其他（旧类型 / 无 type / 无 frontmatter——迁移批处理面）"),
    )
    header_row = "| doc_id | type | status | 路径 | 标题 |"
    for _key, heading in sections:
        items = by_type.get(_key, [])
        lines.append(f"{heading}（{len(items)}）\n")
        if not items:
            lines.append("（无）\n\n")
            continue
        lines.append(header_row + "\n")
        lines.append("|" + "---|" * 5 + "\n")
        for e in items:
            lines.append(f"| {e['doc_id']} | {e['type']} | {e['status']} | {e['path']} | {e['title']} |\n")
        lines.append("\n")
    return "".join(lines).rstrip() + "\n"


def expected_index(root: Path, staged: bool = False) -> str:
    return render(collect(root, staged))


def run_gate(root: Path, *, json_flag: bool = False, staged: bool = False) -> int:
    """门禁：现存 INDEX 与期望内容不一致 → 红（提示 --write）。

    hook（--staged）场景：源=暂存面、比对对象=暂存的 INDEX（同为「提交后将成为
    现实的内容」）——工作区 INDEX 的未暂存改动不进判定；INDEX 尚未入库（首次
    生成）按空面处理。重生成后须重新暂存；未跟踪散件不在源面，不阻断与 docs
    无关的提交。"""
    result = jg.ScanResult(checker="doc-index")
    entries = collect(root, staged)
    result.scanned = len(entries)
    expected = render(entries)
    if staged:
        current = jg.read_index_doc(root, INDEX_REL) if jg.index_has(root, INDEX_REL) else ""
    else:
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
                message="INDEX 与源 frontmatter 不一致——跑 python3 scripts/gen_doc_index.py --write 重生成（AC-6）",
            )
        )
    if json_flag:
        result.extra["docs"] = len(entries)
        result.extra["stale"] = stale
        result.extra["staged_face"] = staged
        result.extra["baseline"] = {"exempt": 0}
        result.extra["ratchet_count"] = 0
        jg.emit_json(result)
        return 1 if stale else 0
    if stale:
        print("doc-index: docs/INDEX.md 过期（与源 frontmatter 不一致）→ 跑 --write 重生成" + ("后重新暂存" if staged else ""))
        return 1
    print(f"doc-index: 索引新鲜（{len(entries)} 份文档）")
    return 0


def write_index(root: Path) -> int:
    """--write：重新生成 INDEX（总是写工作区全树形态）。"""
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
    root = root if root is not None else Path.cwd()
    try:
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
        return run_gate(root, json_flag=ns.json, staged=ns.staged)
    except RuntimeError as exc:
        print(f"doc-index: 环境错: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
