#!/usr/bin/env python3
# @feature: FP-JUDGMENT 统一判断与验证体系
# @ac: AC-4（M-ENGINE 完成写面单源）；@ac: AC-6（FP-TASK 完成写面单权威·行为测试面）
"""D11 check_single_completion_authority：任务完成写面单权威闸。

设计真值：docs/req/M-ENGINE/M-ENGINE.md AC-4「完成写面单源」（active，block）
——写 completed 的路径只有判定侧（task_reminder，P4 合并后落
plugins/shared/tasks/）；任务域方法仅供其调用。行为契约由
plugins/shared/tasks/test_ac_gate.py 与 test_state_cleanup.py 锁定（AC-6），
本闸是仓内静态面的旁路扫描（grep 类 + 白名单登记豁免）。

执法形态：扫描 plugins/ kernel/ scripts/ 跟踪面（非测试文件）中的两类
写形态：

| 写形态 | 判定 |
|---|---|
| 任务域 completion 方法调用（``complete_task`` / ``complete_evaluation`` / ``force_transition`` 的点调用形态） | 白名单外出现即 foreign_completed_write（block） |
| ``task.status`` 键位 + completed 字面量同行的写形态（赋值 / 字典字面量 / rs insert/json!） | 白名单外出现即 foreign_completed_write（block） |

白名单 = 任务域插件目录（plugins/shared/tasks/，状态机与判定面同插件）
+ 执法器自引用 + run_gates 注册表 + 本文件头注释登记的逐路径豁免
（登记须带归因）。自有域同名词（bash 执行状态 / 交互票据状态 / 批次
状态）不携带 ``task.status`` 键位、非任务域方法名，不进判据。

跳过面：测试文件（test_* / *_test.* / tests/ / __tests__）、docs/working
临时区、Rust ``#[cfg(test)]`` 模块体（列 0 收口约定，rustfmt 保证）、
benches、.bak。

CLI 契约（FP-DOCS AC-9）：无参门禁（绿 0 / 红 1 / 环境错 2）、--json、
--init-baseline、--staged。零 AgentOS 依赖（标准库 + git）。基线
`.github/single-completion-authority-baseline.txt`（存量 0，新增即红）。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

BASELINE_FILE = ".github/single-completion-authority-baseline.txt"
KEYS_BY_KIND = {
    "foreign_completed_write": "foreign_completed_writes",
}

SCAN_ROOTS = ("plugins", "kernel", "scripts")
SCAN_SUFFIXES = (".py", ".rs")

# 唯一写面归属：任务域插件目录（状态机 + 判定面同插件，M-ENGINE design §二）
TASK_DOMAIN_DIR = "plugins/shared/tasks/"
# 合法出现点白名单：执法器自引用（判据字面量定义处）+ 门禁注册表（label 引用）
WHITELIST = {
    "scripts/check_single_completion_authority.py",
    "scripts/run_gates.py",
}

# 写形态判据（行级，grep 类口径）：
# - 任务域 completion 方法点调用；
_CALL_RE = re.compile(r"\.\s*(?:complete_task|complete_evaluation|force_transition)\s*\(")
# - task.status 键位 + completed 字面量同行（赋值/字典/insert/json! 形态）。
_TASK_KEY_RE = re.compile(r"[\"']task\.status[\"']")
_COMPLETED_LIT_RE = re.compile(r"[\"']completed[\"']")
_WRITE_SHAPE_RE = re.compile(r"[=:]|\.insert\(")

_TEST_PATH_RE = re.compile(
    r"(?:^|/)(?:test_[^/]*\.py$|[^/]*_test\.py$|[^/]*tests?\.rs$|tests/|__tests__/|benches/|conftest\.py$)"
)


def _strip_rust_test_modules(text: str) -> str:
    """剥 Rust 测试模块体：``#[cfg(test)]`` 起至列 0 ``}`` 止（rustfmt 顶层
    mod 收尾约定）。行级判据是 grep 类口径的组成部分。"""
    out: list[str] = []
    in_test = False
    for line in text.splitlines():
        stripped = line.strip()
        if not in_test:
            if stripped.startswith("#[cfg(test)]"):
                in_test = True
            else:
                out.append(line)
            continue
        if line.startswith("}"):
            in_test = False
    return "\n".join(out)


def _iter_scan_files(root: Path) -> list[str]:
    """扫描面文件清单：跟踪面 ∩ 扫描根 ∩ 后缀 − 测试/临时/产物路径。"""
    if jg.staged_scope():
        files = jg.index_files(root)
    else:
        files = jg.git_tracked(root)
    out = []
    for f in files:
        if not f.endswith(SCAN_SUFFIXES) or f.endswith(".bak"):
            continue
        if not f.startswith(tuple(p + "/" for p in SCAN_ROOTS)):
            continue
        if _TEST_PATH_RE.search(f) or f.startswith("docs/"):
            continue
        out.append(f)
    return sorted(out)


def scan(root: Path) -> jg.ScanResult:
    """扫描白名单外的任务完成写形态。"""
    result = jg.ScanResult(checker="single-completion-authority")
    for rel in _iter_scan_files(root):
        if rel in WHITELIST or rel.startswith(TASK_DOMAIN_DIR):
            continue
        try:
            text = jg.read_doc(root, rel)
        except (OSError, RuntimeError):
            continue
        if rel.endswith(".rs"):
            text = _strip_rust_test_modules(text)
        for lineno, line in enumerate(text.splitlines(), 1):
            if _CALL_RE.search(line) or (
                _TASK_KEY_RE.search(line) and _COMPLETED_LIT_RE.search(line) and _WRITE_SHAPE_RE.search(line)
            ):
                result.scanned += 1
                result.violations.append(
                    jg.Violation(
                        path=rel,
                        line=lineno,
                        kind="foreign_completed_write",
                        severity="block",
                        message=(
                            "白名单外的任务完成写形态（写 completed 只许判定侧经任务域方法，"
                            f"M-ENGINE AC-4）：{line.strip()[:80]}"
                        ),
                    )
                )
    return result


def print_baseline(root: Path) -> None:
    """打印当前基线值（--init-baseline）：违例计数 + block 存量豁免行。"""
    result = scan(root)
    print(f"foreign_completed_writes: {sum(1 for v in result.violations if v.kind == 'foreign_completed_write')}")
    drifts = sorted({v.path for v in result.violations if v.severity == "block"})
    if drifts:
        print("# block 存量（逐行路径豁免，清偿后摘行）")
        for rel in drifts:
            print(rel)


def run_gate(root: Path, *, json_flag: bool = False) -> int:
    result = scan(root)
    return jg.gate_exit(result, baseline_file=BASELINE_FILE, keys_by_kind=KEYS_BY_KIND, root=root, json_flag=json_flag)


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="任务完成写面单权威闸（M-ENGINE AC-4）")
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
        return jg.env_error("single-completion-authority", exc)


if __name__ == "__main__":
    sys.exit(main())
