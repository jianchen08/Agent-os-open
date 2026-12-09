#!/usr/bin/env python3
# @feature: FP-DOCS 文档体系
"""check_feature_doc_structure：功能点文档结构闸（FP-DOCS AC-2/AC-3/AC-5）。

执法面（docs/req/ 与 docs/PROJECT/ 下的 .md，排除 working；--staged 时取
git index 暂存面=提交后将被存在的文件集）：

- 必备节（block）：功能点文件夹主文件（``<DIR>/<DIR>.md`` 且 type=feature）
  正文必须存在 ``## 说明`` 与 ``## AC`` 两个二级标题（AC-2）；
- 禁设节（warn 棘轮）：主文件不出现 ``## 范围`` / ``## 约束`` / ``## 决策`` /
  ``## 真值指针``（约束即 AC、决策归补充说明，AC-2）；
- 游离功能点文档（warn 棘轮）：feature 根级散件（不在功能点子文件夹内）
  → 应归位 ``req/<FP>/<FP>.md``（AC-5）；
- 文件夹缺主件（warn 棘轮）：功能点子文件夹内没有任何
  ``stem==目录名 且 type=feature`` 的 .md（AC-5）；
- 零补充说明合法、补充说明名字不限（AC-3）：文件夹有主件时，其余 .md
  无论名字一律不报、结构不检查。

围栏内的 ``## 范围`` 等示例文本不算节标题（写法示例豁免）。

CLI 契约（FP-DOCS AC-9）：无参门禁（绿 0 / 红 1 / 环境错 2）、--json、
--init-baseline、--staged（pre-commit hook 场景只判提交后状态）。零依赖。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import _doc_gate as jg

BASELINE_FILE = ".github/feature-doc-structure-baseline.txt"
#: 棘轮键按违例类别各对各：kind → 基线计数键。
KEYS_BY_KIND = {
    "forbidden_section": "forbidden_sections",
    "folder_mismatch": "folder_mismatches",
    "missing_main_doc": "missing_main_docs",
}
#: 功能点文档根目录（目录结构检查范围）。
FEATURE_ROOTS = ("docs/req/", "docs/PROJECT/")


def _dir_of(rel: str) -> str:
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


def scan(root: Path, staged: bool = False) -> jg.ScanResult:
    """扫描功能点文档结构：主文件节检查 + 文件夹布局检查。

    staged=True 时面=git index（提交后将被存在的文件集，未跟踪散件不进面）、
    内容读暂存 blob；否则面=磁盘枚举、内容读工作区。"""
    if staged:
        files = [f for f in jg.index_files(root) if f.endswith(".md") and f.startswith(FEATURE_ROOTS)]

        def _text(rel: str) -> str:
            return jg.read_index_doc(root, rel)
    else:
        files = [f for f in jg.doc_md_files(root) if f.startswith(FEATURE_ROOTS)]

        def _text(rel: str) -> str:
            return jg.read_doc(root, rel)

    result = jg.ScanResult(checker="feature-doc-structure")
    dirs: dict[str, list[str]] = {}
    for rel in files:
        dirs.setdefault(_dir_of(rel), []).append(rel)

    def _fields(rel: str) -> dict[str, str] | None:
        return jg.parse_frontmatter(_text(rel))

    for d, rels in sorted(dirs.items()):
        root_dir = d.rstrip("/")
        if root_dir in ("docs/req", "docs/PROJECT"):
            # 根级散件：type=feature 却不在功能点子文件夹 → 游离（AC-5）
            for rel in rels:
                fields = _fields(rel)
                if fields and fields.get("type") == "feature":
                    result.scanned += 1
                    result.violations.append(
                        jg.Violation(
                            path=rel, kind="folder_mismatch", severity="warn",
                            message="功能点文档应在同名子文件夹内（req/<FP>/<FP>.md，AC-5）",
                        )
                    )
            continue
        dirname_name = root_dir.rsplit("/", 1)[-1]
        mains = []
        for rel in rels:
            fields = _fields(rel)
            if Path(rel).stem == dirname_name and fields and fields.get("type") == "feature":
                mains.append((rel, fields))
        if not mains:
            if any((_fields(rel) or {}).get("type") == "feature" for rel in rels):
                result.violations.append(
                    jg.Violation(
                        path=root_dir, kind="missing_main_doc", severity="warn",
                        message=f"文件夹 {dirname_name}/ 缺主文件 {dirname_name}.md（type=feature，AC-5）",
                    )
                )
            continue
        for rel, _ in mains:
            result.scanned += 1
            _, body = jg.split_frontmatter(_text(rel))
            sections = jg.h2_titles(jg.strip_code_fences(body))
            for need in jg.FEATURE_REQUIRED_SECTIONS:
                if need not in sections:
                    result.violations.append(
                        jg.Violation(
                            path=rel, kind="missing_section", severity="block",
                            message=f"缺必备节 ## {need}（FP-DOCS AC-2：功能点文档只有 说明+AC）",
                        )
                    )
            for bad in jg.FEATURE_FORBIDDEN_SECTIONS:
                if bad in sections:
                    result.violations.append(
                        jg.Violation(
                            path=rel, kind="forbidden_section", severity="warn",
                            message=f"禁设节 ## {bad}（约束即 AC、决策归补充说明，AC-2）",
                        )
                    )
    return result


def print_baseline(root: Path) -> None:
    """打印当前基线值（--init-baseline）：三类 warn 计数。"""
    result = scan(root)
    for kind, key in KEYS_BY_KIND.items():
        n = sum(1 for v in result.violations if v.kind == kind)
        print(f"{key}: {n}")


def run_gate(root: Path, *, json_flag: bool = False, staged: bool = False) -> int:
    result = scan(root, staged)
    return jg.gate_exit(result, baseline_file=BASELINE_FILE, keys_by_kind=KEYS_BY_KIND, root=root, json_flag=json_flag)


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="功能点文档结构闸（FP-DOCS AC-2/AC-3/AC-5）")
    jg.add_standard_args(parser)
    ns = parser.parse_args(argv)
    root = root if root is not None else Path.cwd()
    try:
        if ns.init_baseline:
            print_baseline(root)
            return 0
        return run_gate(root, json_flag=ns.json, staged=ns.staged)
    except RuntimeError as exc:
        print(f"feature-doc-structure: 环境错: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
