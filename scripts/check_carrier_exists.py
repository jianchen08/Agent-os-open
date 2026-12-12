#!/usr/bin/env python3
# @feature: FP-DOCS 文档体系
"""D8 check_carrier_exists：载体真实存在闸（FP-JUDGMENT AC-3「载体真实存在」）。

执法面（docs/req/ 与 docs/PROJECT/ 下 type=feature 文档的每行判定条件）：
AC 声明的载体不能是空头支票——写了测试路径，那个测试就得真在。

| 契约 | 级别 | 判定 |
|---|---|---|
| 文件存在 | block（棘轮+豁免） | 载体声明的文件路径存在（repo 根相对） |
| 函数可解析 | block（棘轮+豁免） | ``path::func`` 的 func 在文件内可解析到 |
| 判定记录目录 | warn（棘轮） | 模型/人类执行者的路径形态载体若为目录须存在 |

跳过面（不判）：含 ``⏳待建`` / ``待建`` 的载体（实施计划已排期，非假绿）；
非路径形态载体（「截图 + 判断卡」「判定记录 + 引用原文」等描述性载体）；
``::func`` 无路径形态继承**上一行**的路径（FP-DOCS AC-1 表即此写法）。

路径形态判定：含 ``::``、``/`` 或已知源码/文档扩展名。函数可解析按扩展名
分支：py 认 ``def <name>(``（含 async）；rs 认 ``fn <name>(``；ts/tsx/js 及
其他以 ``<name>(`` 出现即认（保守宽判——本闸抓「文件都没有」级别假绿，
不抓断言空洞，那是测试纪律的事）。目录载体（无扩展名且真实存在为目录）
只查存在性。载体解析原语单源 judgment_gate（check_ac_judgment_coverage
共用同一套，防双口径漂移）。

CLI 契约（FP-DOCS AC-9）：无参门禁（绿 0 / 红 1 / 环境错 2）、--json、
--init-baseline、--staged。零 AgentOS 依赖（标准库 + git）。

两档执法面：提交通道判暂存面（git index = 本次提交后将被存在的文件集）——
别人的未跟踪草稿、未暂存改动不进判定；全树档（CI / 手动）判磁盘。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

BASELINE_FILE = ".github/carrier-exists-baseline.txt"
KEYS_BY_KIND = {
    "missing_file": "missing_files",
    "missing_func": "missing_funcs",
    "missing_record_dir": "missing_record_dirs",
}
FEATURE_ROOTS = ("docs/req/", "docs/PROJECT/")


def _check_entry(
    root: Path,
    rel: str,
    entry: jg.ACEntry,
    prev_path: str,
    violations: list[jg.Violation],
) -> str:
    """检查单条 AC 的判定条件行载体存在性，返回更新后的 prev_path。"""
    for row in entry.rows:
        for seg in jg.carrier_segments(row.carrier):
            parsed = jg.resolve_segment(seg, prev_path)
            if parsed is None:
                continue
            seg_path, func = parsed
            prev_path = seg_path
            if not seg_path or jg.is_pending(seg_path):
                continue
            if not jg.path_exists(root, seg_path):
                # 目录形态载体（尾 /）：模型/人类判定记录目录缺位 → warn；
                # 其余（测试/检查器文件路径缺位）→ block（AC-3 文件存在）
                is_record_dir = seg_path.endswith("/") and row.executor in ("模型", "人类")
                violations.append(
                    jg.Violation(
                        path=rel,
                        line=entry.line_no,
                        kind="missing_record_dir" if is_record_dir else "missing_file",
                        severity="warn" if is_record_dir else "block",
                        message=(
                            f"{entry.ac_id} 记录目录不存在: {seg_path}"
                            if is_record_dir
                            else f"{entry.ac_id} 载体文件不存在: {seg_path}"
                        ),
                    )
                )
                continue
            if jg.path_is_file(root, seg_path) and func and not jg.func_exists(root, seg_path, func):
                violations.append(
                    jg.Violation(
                        path=rel,
                        line=entry.line_no,
                        kind="missing_func",
                        severity="block",
                        message=f"{entry.ac_id} 载体函数不可解析: {func}（{seg_path}）",
                    )
                )
    return prev_path


def scan(root: Path) -> jg.ScanResult:
    """扫描功能点**主文件**（``<DIR>/<DIR>.md``，AC-5：主文件承载 AC）判定条件
    表：逐行载体核存在性。补充说明与根级散件不进扫描面（前者无 AC 表、
    后者归 D2 游离检查管）。"""
    result = jg.ScanResult(checker="carrier-exists")
    for rel in sorted(
        f
        for f in jg.doc_md_files(root)
        if f.startswith(FEATURE_ROOTS)
        and (jg.parse_frontmatter(jg.read_doc(root, f)) or {}).get("type") == "feature"
        and Path(f).stem == Path(f).parent.name  # 主文件判定（AC-5 命名一致）
    ):
        entries = jg.parse_ac_entries(jg.read_doc(root, rel))
        result.scanned += len(entries)
        prev_path = ""  # ::func 无路径形态继承上一行路径
        for entry in entries:
            prev_path = _check_entry(root, rel, entry, prev_path, result.violations)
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
    parser = argparse.ArgumentParser(description="载体真实存在闸（FP-JUDGMENT AC-3）")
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
        return jg.env_error("carrier-exists", exc)


if __name__ == "__main__":
    sys.exit(main())
