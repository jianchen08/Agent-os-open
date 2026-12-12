"""判定结论单写面检查（FP-JUDGMENT AC-10「单一写面」+ M-ENGINE AC-6「单一读面」载体，P4 建）。

口径（AC-10 第三行 / M-ENGINE AC-6 第三行）：
- **单一写面**：判定结论（``evaluation.ac_verdicts`` 键位）只经
  ``plugins/shared/task_reminder/verdict.py`` 的 ``write_ac_verdicts`` 唯一入口
  落记录，无旁路写入——任何其他源码位置出现对该键位的写入 = 违例（block）；
- **单一读面**：收尾与发布取证读同一处结论（verdict.read_ac_verdicts），
  读面单源同此检查（键位读取的旁路形态一并检出，warn）。

执法形态：文本扫描 plugins/ 与 kernel/ 源码（非测试文件）中
``ac_verdicts`` 字符串出现点——合法白名单 = verdict.py 本体 + 两份载体测试；
白名单外出现即旁路嫌疑，逐点报告。

CLI 契约（judgment_gate 统一契约）：
    python scripts/check_single_write_surface.py
    python scripts/check_single_write_surface.py --json
    python scripts/check_single_write_surface.py --init-baseline

三态退出码：绿=0 红=1 环境错=2；棘轮基线 fail-closed（只减不增）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

ROOT = jg.ROOT
BASELINE_FILE = ".github/single-write-surface-baseline.txt"
KEYS_BY_KIND = {
    "bypass_write": "bypass_writes",
    "bypass_read": "bypass_reads",
}

# 唯一写面/读面本体（键位归属模块；三插件合并后落 tasks 插件判定面）
SURFACE_MODULE = "plugins/shared/tasks/verdict.py"
# 键位字面量（写入即此串）
STATE_KEY_LITERAL = "evaluation.ac_verdicts"
# 合法出现点白名单：写面/读面本体 + 载体测试（断言键位形状是测试职责）
# + 只读统计面（注释口径引用键位，无写入路径）
WHITELIST = {
    SURFACE_MODULE,
    "plugins/shared/tasks/test_ac_gate.py",
    "plugins/shared/tasks/test_verdict_landing.py",
    # 调用方载体测试：断言落账/读取键位形状（字面量钉键——生产键位改名即测试
    # 失败，改引 STATE_KEY 会变成自证），无生产写入路径
    "plugins/shared/tasks/test_verdict_record_action.py",
    "plugins/shared/tasks/test_merge_gate_ac_align.py",
    "plugins/shared/tasks/test_task_reminder_ac_gate.py",
    "scripts/check_agreement_stats.py",
    "scripts/check_single_write_surface.py",  # 执法器自引用（键位字面量定义处）
    "scripts/run_gates.py",  # 门禁注册表 label 引用键位字面量（无读写路径）
}

SCAN_ROOTS = ("plugins", "kernel", "scripts")
# git 跟踪面枚举（rglob 会撞 .venv/构建产物挂起——判定 2026-12-10 实测）；
# git_tracked 返回全仓跟踪文件，按前缀过滤扫描根 + 后缀过滤 .py
SCAN_SUFFIX = ".py"


def _iter_py_files(root: Path) -> list[str]:
    """git 跟踪面内的 .py 文件（限扫描根），相对路径 posix 形态。"""
    files = jg.git_tracked(root)
    return [
        rel
        for rel in files
        if rel.endswith(SCAN_SUFFIX) and rel.startswith(SCAN_ROOTS)
    ]


def scan(root: Path) -> jg.ScanResult:
    """扫描键位字面量出现点：白名单外 = 旁路（写/读形态同一字符串，按 block 计）。"""
    result = jg.ScanResult(checker="single-write-surface")
    literal = STATE_KEY_LITERAL
    for rel in _iter_py_files(root):
        if rel in WHITELIST:
            continue
        full = root / rel
        try:
            text = full.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if literal in text:
            # 非白名单文件出现键位字面量 = 旁路写入/读取嫌疑（block）
            for i, line in enumerate(text.splitlines(), 1):
                if literal in line:
                    result.violations.append(
                        jg.Violation(
                            path=rel,
                            line=i,
                            kind="bypass_write",
                            message=f"判定结论键位旁路出现: {literal}（唯一写面 = {SURFACE_MODULE}）",
                        )
                    )
                    break  # 文件级一报即可，不做行级刷屏
    return result


def print_baseline(root: Path) -> None:
    result = scan(root)
    counts: dict[str, int] = {}
    for v in result.violations:
        counts[KEYS_BY_KIND.get(v.kind, v.kind + "s")] = counts.get(KEYS_BY_KIND.get(v.kind, v.kind + "s"), 0) + 1
    for key in ("bypass_writes", "bypass_reads"):
        print(f"{key}: {counts.get(key, 0)}")


def run_gate(root: Path, *, json_flag: bool = False) -> int:
    result = scan(root)
    return jg.gate_exit(
        result, baseline_file=BASELINE_FILE, keys_by_kind=KEYS_BY_KIND, root=root, json_flag=json_flag
    )


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    root = root if root is not None else jg.ROOT
    parser = argparse.ArgumentParser(description="判定结论单写面检查（AC-10 单一写面）")
    jg.add_standard_args(parser)
    ns = parser.parse_args(argv)
    if ns.init_baseline:
        print_baseline(root)
        return 0
    return run_gate(root, json_flag=ns.json)


if __name__ == "__main__":
    sys.exit(main())
