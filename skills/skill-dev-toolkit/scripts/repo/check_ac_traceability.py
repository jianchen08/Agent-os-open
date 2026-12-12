#!/usr/bin/env python3
# @feature: FP-JUDGMENT 统一判断与验证体系
# @ac: AC-2（M-ENGINE 引用可解析）；@ac: AC-3（FP-JUDGMENT 双向可解析）
"""D9 check_ac_traceability：AC 追溯闸——代码 @ac 标记双向可解析。

设计真值：docs/req/M-ENGINE/M-ENGINE.md AC-2「引用可解析」（active，block）
+ FP-JUDGMENT AC-3「AC 标记 / 双向可解析」（block）。设计取舍：
[[docs/req/M-ENGINE/FP-JUDGMENT/design.md]]（追溯链一节）。

执法面（两类判定）：

| 契约 | 级别 | 判定 |
|---|---|---|
| 引用可解析（前向） | block（零容忍） | 跟踪代码文件内每个 ``@ac: AC-n`` 标记，n 必须存在于某功能点文档（docs/req/ 与 docs/PROJECT/ 的 type=feature 主文件 AC 全集）——标记引用了不存在的 AC 即假标记 |
| 双向可解析（后向） | block（棘轮+豁免） | 功能点判定条件行声明的代码载体**带了标记却无一指向本行 AC** = 错绑征兆（misbound）；载体不带任何标记不在此判（绑定缺口归 ac-judgment-coverage 四形态棘轮，防双闸同罚） |

编号口径：AC 编号按文档各自编号，裸 ``@ac: AC-n`` 不携带功能点归属——
前向存在性判「编号在功能点全集里真实存在」；标题文本是提示不是契约
（存量标记有与 AC 标题措辞不一致的先例，不按标题严格匹配）。

跳过面（不判）：docs/ 与 skills/ 镜像目录（文档与副本不是实现声明面）、
非代码后缀、``::func`` 形态载体（函数绑定形态无需标记）、待建载体。

CLI 契约（FP-DOCS AC-9）：无参门禁（绿 0 / 红 1 / 环境错 2）、--json、
--init-baseline、--staged。零 AgentOS 依赖（标准库 + git）。

两档执法面：提交通道判暂存面（git index）；全树档（CI / 手动）判磁盘。
基线 `.github/ac-traceability-baseline.txt`（misbound 棘轮只减不增；
dangling 为零容忍硬阻断不进棘轮——存量 0）。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

BASELINE_FILE = ".github/ac-traceability-baseline.txt"
KEYS_BY_KIND = {
    "misbound_ac_marker": "misbound_ac_markers",
}
FEATURE_ROOTS = ("docs/req/", "docs/PROJECT/")
#: 代码扫描后缀（实现声明面；docs/ 与镜像目录排除）。
CODE_SUFFIXES = (".py", ".rs", ".ts", ".tsx", ".js", ".mjs", ".jsx")
CODE_EXCLUDE_PREFIXES = ("docs/", "skills/", "node_modules/", ".venv/", "target/", "dist/")
_AC_MARKER_RE = re.compile(r"@ac:\s*AC-(\d+)")


def _code_files(root: Path) -> list[str]:
    """跟踪代码文件清单（暂存面档取 git index）。"""
    if jg.staged_scope():
        files = jg.index_files(root)
    else:
        files = jg.git_tracked(root)
    return [
        f
        for f in files
        if f.endswith(CODE_SUFFIXES) and not f.startswith(CODE_EXCLUDE_PREFIXES) and not f.endswith(".bak")
    ]


def _feature_ac_universe(root: Path) -> set[str]:
    """功能点主文件 AC 编号全集（前向存在性判据）。"""
    acs: set[str] = set()
    for rel in jg.doc_md_files(root):
        if not rel.startswith(FEATURE_ROOTS):
            continue
        fm = jg.parse_frontmatter(jg.read_doc(root, rel)) or {}
        if fm.get("type") != "feature":
            continue
        if Path(rel).stem != Path(rel).parent.name:
            continue
        for entry in jg.parse_ac_entries(jg.read_doc(root, rel)):
            acs.add(entry.ac_id)
    return acs


def scan(root: Path) -> jg.ScanResult:
    """前向扫全部跟踪代码文件的标记存在性；后向扫功能点代码载体标记错绑。"""
    result = jg.ScanResult(checker="ac-traceability")
    universe = _feature_ac_universe(root)

    # ── 前向：标记引用的 AC 真实存在 ─────────────────────────────────
    markers_by_file: dict[str, set[str]] = {}
    for rel in _code_files(root):
        try:
            text = jg.read_doc(root, rel)
        except (OSError, RuntimeError):
            continue
        nums = {m.group(1) for m in _AC_MARKER_RE.finditer(text)}
        if not nums:
            continue
        markers_by_file[rel] = nums
        result.scanned += 1
        for n in sorted(nums):
            if f"AC-{n}" not in universe:
                result.violations.append(
                    jg.Violation(
                        path=rel,
                        kind="dangling_ac_ref",
                        severity="block",
                        message=f"@ac: AC-{n} 指向的 AC 不存在于任何功能点文档（假标记）",
                    )
                )

    # ── 后向：代码载体带标记却无一指向本行 AC ────────────────────────
    for rel in jg.doc_md_files(root):
        if not rel.startswith(FEATURE_ROOTS):
            continue
        fm = jg.parse_frontmatter(jg.read_doc(root, rel)) or {}
        if fm.get("type") != "feature" or Path(rel).stem != Path(rel).parent.name:
            continue
        text = jg.read_doc(root, rel)
        for entry in jg.parse_ac_entries(text):
            ac_no = entry.ac_id.removeprefix("AC-")
            for row in entry.rows:
                if row.executor != "代码":
                    continue
                for seg in jg.carrier_segments(row.carrier):
                    parsed = jg.resolve_segment(seg, "")
                    if parsed is None:
                        continue
                    seg_path, func = parsed
                    if not seg_path or jg.is_pending(seg_path) or func:
                        continue  # ::func 函数绑定形态无需标记
                    nums = markers_by_file.get(seg_path)
                    if nums is None:
                        continue  # 载体不带标记：绑定缺口归 ac-judgment-coverage
                    if ac_no in nums:
                        continue
                    result.scanned += 1
                    result.violations.append(
                        jg.Violation(
                            path=rel,
                            line=entry.line_no,
                            kind="misbound_ac_marker",
                            severity="block",
                            message=(
                                f"{entry.ac_id} 载体 {seg_path} 带标记 "
                                f"AC-{',AC-'.join(sorted(nums))} 却无一指向本行 AC（错绑征兆）"
                            ),
                        )
                    )
    return result


def print_baseline(root: Path) -> None:
    """打印当前基线值（--init-baseline）：两类计数 + misbound 存量豁免行。"""
    result = scan(root)
    print(f"dangling_ac_refs: {sum(1 for v in result.violations if v.kind == 'dangling_ac_ref')}")
    print(f"misbound_ac_markers: {sum(1 for v in result.violations if v.kind == 'misbound_ac_marker')}")
    drifts = sorted({v.path for v in result.violations if v.kind == "misbound_ac_marker"})
    if drifts:
        print("# misbound 存量（逐行路径豁免，清偿后摘行）")
        for rel in drifts:
            print(rel)


def run_gate(root: Path, *, json_flag: bool = False) -> int:
    result = scan(root)
    return jg.gate_exit(result, baseline_file=BASELINE_FILE, keys_by_kind=KEYS_BY_KIND, root=root, json_flag=json_flag)


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="AC 追溯闸（代码 @ac 标记双向可解析，M-ENGINE AC-2）")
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
        return jg.env_error("ac-traceability", exc)


if __name__ == "__main__":
    sys.exit(main())
