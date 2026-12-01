"""req 反向索引生成器：扫描 docs/req/** 引用的测试路径，生成「测试文件 → [rq_id...]」反向索引。

设计真值：docs/req/README.md（方法论主文档）断言三元组「载体」字段；历史方案
docs/working/c966daacaf83_需求实现gap防护方法论方案.md §四（反向索引由扫描需求文档
生成，不在测试文件里标注）+ §十 缺陷2（追溯只有单向 → 扫描 req 生成反向索引）+ §十三 P3。

用途：某测试文件失效/变动时，反查它承载断言的需求条目（rq_id），评估影响面。
rq_id = docs/req/ 下需求文档的文件名 stem（RQ-APV-01 / M-KERNEL / PROJECT-ROOT）。

抽取口径（对齐 docs/req 现存载体书写形态，M-KERNEL / RQ-APV-01 实测）：
- 反引号包裹的仓库相对路径，剥 `::test_case` 用例后缀；
- 测试载体判定：Python basename 以 ``test_`` 开头或含 ``/tests/``；
  Rust 含 ``/tests/``；前端含 ``.test.`` 或 ``__tests__/``；
- 只收真实存在的路径（载体缺位是 req 结构门禁的事，不在这里伪造索引条目；
  跳过的路径进 skipped 供核查）；
- 跳过模板件（stem 含 TEMPLATE——载体是占位示例）与 README.md（方法论文档非需求实体）。

用法：
    python scripts/gen_req_reverse_index.py             # Markdown 表到 stdout
    python scripts/gen_req_reverse_index.py --json      # 机器可读（含 skipped）
    python scripts/gen_req_reverse_index.py --out FILE  # 落盘（自动生成，禁手编）
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REQ_DIR = "docs/req"

#: 载体路径候选：字母/数字/下划线/连字符/点/斜杠组成的路径，剥尾部 ``::用例``。
_CANDIDATE_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_\-./]*\.(?:py|rs|tsx?)(?:::[A-Za-z0-9_]+)*")

_SKIP_STEM_ENDSWITH = "TEMPLATE"
_SKIP_STEM_EQ = {"README", "REVERSE_INDEX"}


def is_test_carrier(path: str) -> bool:
    """路径是否为测试载体形态（Python test_*.py / Rust */tests/*.rs / 前端 *.test.ts(x)）。"""
    posix = path.replace("\\", "/")
    base = posix.rsplit("/", 1)[-1]
    if posix.endswith(".py"):
        return base.startswith("test_") or "/tests/" in posix
    if posix.endswith(".rs"):
        return "/tests/" in posix
    return ".test." in base or "__tests__/" in posix


def strip_case_suffix(path: str) -> str:
    """剥 ``::test_case`` 用例后缀（载体粒度是文件，用例后缀是定位信息）。"""
    return path.split("::", 1)[0]


def extract_carriers(text: str, root: Path) -> tuple[list[str], list[str]]:
    """从需求文档文本抽取真实存在的测试载体路径。返回 (存在的, 跳过的)。"""
    found: list[str] = []
    skipped: list[str] = []
    for cand in _CANDIDATE_RE.findall(text):
        rel = strip_case_suffix(cand)
        if not is_test_carrier(rel):
            continue
        if (root / rel).is_file():
            if rel not in found:
                found.append(rel)
        elif rel not in skipped:
            skipped.append(rel)
    return found, skipped


def build_index(root: Path, req_dir: str = DEFAULT_REQ_DIR) -> dict[str, list[str]]:
    """扫描 req 目录全集 → {测试路径: [rq_id...]}（双方排序，输出确定性）。"""
    base = root / req_dir
    index: dict[str, set[str]] = {}
    for md in sorted(base.rglob("*.md")):
        stem = md.stem
        if stem.endswith(_SKIP_STEM_ENDSWITH) or stem in _SKIP_STEM_EQ:
            continue
        rq_id = stem
        carriers, _misses = extract_carriers(md.read_text(encoding="utf-8", errors="replace"), root)
        for carrier in carriers:
            index.setdefault(carrier, set()).add(rq_id)
    return {carrier: sorted(rqs) for carrier, rqs in sorted(index.items())}


def build_skipped(root: Path, req_dir: str = DEFAULT_REQ_DIR) -> dict[str, list[str]]:
    """跳过面（载体写了但文件不存在）：{载体路径: [rq_id...]}，供载体缺位核查。"""
    base = root / req_dir
    skipped: dict[str, set[str]] = {}
    for md in sorted(base.rglob("*.md")):
        stem = md.stem
        if stem.endswith(_SKIP_STEM_ENDSWITH) or stem in _SKIP_STEM_EQ:
            continue
        _found, misses = extract_carriers(md.read_text(encoding="utf-8", errors="replace"), root)
        for rel in misses:
            skipped.setdefault(rel, set()).add(stem)
    return {rel: sorted(rqs) for rel, rqs in sorted(skipped.items())}


def render_markdown(index: dict[str, list[str]]) -> str:
    """确定性 Markdown 渲染（自动生成物，diff 可比）。"""
    lines = [
        "---",
        "doc_id: 20261130-req-reverse-index",
        "type: report",
        "status: active",
        "---",
        "",
        "# docs/req 反向索引（自动生成，禁手编）",
        "",
        "<!-- 生成器：scripts/gen_req_reverse_index.py；测试失效时反查承载断言的需求条目。 -->",
        "",
        "| 测试载体 | 引用它的需求（rq_id） |",
        "|---|---|",
    ]
    for carrier, rqs in index.items():
        lines.append(f"| `{carrier}` | {', '.join(rqs)} |")
    if not index:
        lines.append("| （空——req 尚无代码载体） | — |")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="docs/req 反向索引生成器（测试文件 → [rq_id...]）")
    parser.add_argument("--root", default=str(ROOT), help="仓库根（缺省脚本上级目录；测试注入用）")
    parser.add_argument("--req-dir", default=DEFAULT_REQ_DIR, help="需求目录（相对 root，默认 docs/req）")
    parser.add_argument("--json", action="store_true", help="机器可读输出（index + skipped）")
    parser.add_argument("--out", help="Markdown 落盘路径（自动生成，禁手编）")
    ns = parser.parse_args(argv)

    root = Path(ns.root).resolve()
    index = build_index(root, ns.req_dir)
    skipped = build_skipped(root, ns.req_dir)

    if ns.json:
        print(json.dumps({"index": index, "skipped": skipped}, ensure_ascii=False, indent=2))
        return 0
    md = render_markdown(index)
    if ns.out:
        out = Path(ns.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md, encoding="utf-8")
        print(f"gen_req_reverse_index: {len(index)} 条测试载体已写入 {out}")
        if skipped:
            print(f"gen_req_reverse_index: 载体缺位跳过 {len(skipped)} 条（--json 查看）")
        return 0
    print(md, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
