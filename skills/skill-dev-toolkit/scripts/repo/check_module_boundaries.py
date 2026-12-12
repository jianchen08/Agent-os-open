"""D21 任务域模块分层检查（M-ENGINE design.md §二 边界形态，P4 建）。

边界契约（设计真值 docs/req/M-ENGINE/design.md §二）：
- 任务提交、任务管理、判定三者落同一插件（task_service），边界在**服务之间**；
- **判定面不得 import 状态机内部实现**，只能调 ``can_transition`` 公开面；
- 管理面（状态机/存储）不得 import 判定面（task_reminder_impl / verdict）。

执法形态：在任务域插件目录（plugins/shared/tasks/）内按文件职责分层——
- 判定面 = task_reminder_impl.py / verdict.py 及其测试；
- 状态机内部 = state_machine.py 的非公开成员（``_`` 前缀）与存储内部
  （storage.py / _task_state.py 的私有成员）；
- 判定面文件 import 状态机内部实现（私有成员引用 / 非 can_transition 公开面
  的直接实现引用）= 违例（block）；管理面 import 判定面 = 违例（block）。

CLI 契约（judgment_gate 统一契约）：门禁 / --json / --init-baseline 三态。
棘轮基线 fail-closed（只减不增）。
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

ROOT = jg.ROOT
BASELINE_FILE = ".github/module-boundaries-baseline.txt"
KEYS_BY_KIND = {
    "judgment_imports_state_internals": "judgment_state_internals",
    "state_imports_judgment": "state_judgment_imports",
}

TASK_PLUGIN_DIR = "plugins/shared/tasks"
# 判定面文件（合并后形态）
JUDGMENT_FILES = {"task_reminder_impl.py", "verdict.py"}
# 状态机内部实现模块（判定面只许经 can_transition 公开面，不得 import 其内部）
STATE_MACHINE_MODULE = "state_machine"
# 组装层豁免：server.py 是接口适配/装配层（MCP 工具注册 + on_load 注入各面），
# 装配三面属合法接线，不在 ②「管理面 import 判定面」执法对象内——
# ② 的对象是状态机/存储等内部实现模块（design §二「边界在服务之间」）。
ASSEMBLY_FILES = {"server.py"}


def _is_judgment_file(rel: str) -> bool:
    name = Path(rel).name
    return name in JUDGMENT_FILES


def _import_targets(tree: ast.Module) -> list[tuple[int, str, list[str]]]:
    """提取 import 目标：[(lineno, module, names)]（含 from-import 与函数体内导入）。"""
    out: list[tuple[int, str, list[str]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            out.append((node.lineno, node.module, [a.name for a in node.names]))
        elif isinstance(node, ast.Import):
            for a in node.names:
                out.append((node.lineno, a.name, []))
    return out


def scan(root: Path) -> jg.ScanResult:
    """扫描任务域插件的模块分层边界。"""
    result = jg.ScanResult(checker="module-boundaries")
    base = root / TASK_PLUGIN_DIR
    if not base.is_dir():
        return result

    for full in sorted(base.glob("*.py")):
        rel = f"{TASK_PLUGIN_DIR}/{full.name}"
        if full.name.startswith("test_"):
            continue  # 测试白盒消费同参照（不判边界）
        try:
            tree = ast.parse(full.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            result.violations.append(
                jg.Violation(path=rel, line=0, kind="judgment_imports_state_internals",
                             message="语法解析失败（fail-closed）")
            )
            continue

        for lineno, module, names in _import_targets(tree):
            top = module.split(".")[0]
            if full.name in ASSEMBLY_FILES:
                continue  # 组装层豁免（合法接线）
            # ① 判定面 import 状态机内部实现：from state_machine import X
            #    其中 X 非 can_transition / InvalidTransitionError 公开面
            if top == STATE_MACHINE_MODULE and _is_judgment_file(rel):
                public = {"can_transition", "InvalidTransitionError", "TaskStatus"}
                for n in names:
                    if n.startswith("_") or (n not in public and names):
                        result.violations.append(
                            jg.Violation(
                                path=rel, line=lineno,
                                kind="judgment_imports_state_internals",
                                message=f"判定面 import 状态机内部实现: {module}.{n}（公开面 = can_transition）",
                            )
                        )
            # ② 管理面（状态机/存储）import 判定面
            if _is_judgment_file(rel):
                continue  # 判定面自身不查 ②
            if top in {"task_reminder_impl", "verdict"} or module.startswith("task_reminder_impl.") or module.startswith("verdict."):
                result.violations.append(
                    jg.Violation(
                        path=rel, line=lineno,
                        kind="state_imports_judgment",
                        message=f"管理面 import 判定面实现: {module}（服务间边界：判定面单向调用管理面公开面）",
                    )
                )
    return result


def print_baseline(root: Path) -> None:
    result = scan(root)
    counts: dict[str, int] = {}
    for v in result.violations:
        key = KEYS_BY_KIND.get(v.kind, v.kind + "s")
        counts[key] = counts.get(key, 0) + 1
    for key in ("judgment_state_internals", "state_judgment_imports"):
        print(f"{key}: {counts.get(key, 0)}")


def run_gate(root: Path, *, json_flag: bool = False) -> int:
    result = scan(root)
    return jg.gate_exit(
        result, baseline_file=BASELINE_FILE, keys_by_kind=KEYS_BY_KIND, root=root, json_flag=json_flag
    )


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    root = root if root is not None else jg.ROOT
    parser = argparse.ArgumentParser(description="D21 任务域模块分层检查（design.md §二 边界形态）")
    jg.add_standard_args(parser)
    ns = parser.parse_args(argv)
    if ns.init_baseline:
        print_baseline(root)
        return 0
    return run_gate(root, json_flag=ns.json)


if __name__ == "__main__":
    sys.exit(main())
