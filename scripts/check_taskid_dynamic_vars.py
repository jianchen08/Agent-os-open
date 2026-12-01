"""任务书 {{task_id}} 落位链路：执行侧 dynamic_vars 注入面覆盖门禁。

设计契约（AGENTS.md 载明）：任务书验收路径写 ``{{task_id}}_<后缀>`` 模板（提交期
双花括号白名单放行），执行面 agent 靠 dynamic_vars 注入的
``{{state:context.task_id}}`` 自解析真实任务 ID 落盘。数据源
``plugins/shared/agent_config_load/plugin.py:684`` 无条件写入
``context.task_id``，但 prompt_build 零兜底（``plugin.py:1715`` 只注入配置
声明项）——缺声明的 agent 拿到的 dynamic_vars 里没有任务 ID 行，落盘只能按
任务书字面量抄（本轮实测多起，如 a82fe1ac592d 任务产出
``{{task_id}}_动态工具卸载策略退役_审查报告.md``）。

执法面（fail-closed）：
- 源面：所有 agent 配置（``config/agents/**/*.yaml`` +
  ``plugins/shared/*/agents/*.yaml``）。
- 红条件：agent 文件任一非注释文本含 ``{{task_id}}``（任务书模板消费方 /
  输出路径方），却未在 ``dynamic_vars.items`` 声明
  ``{{state:context.task_id}}``。
- 棘轮轨：基线内已声明配置被移除声明 = 回退，红；基线文件缺失同样判红
  （fail-closed，防棘轮防线无声消失——审查 4e66f01bd845 Should Fix）。
- 已知局限（有意不做）：{{task_id}} 经运行期拼接进提示词文本时检查不到
  （漏报方向，永不误红）；yaml 解析失败 fail-closed 判红。

用法：
    python scripts/check_taskid_dynamic_vars.py            # 门禁（exit 0/1）
    python scripts/check_taskid_dynamic_vars.py --dump     # 打印覆盖面盘点
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SEARCH_DIRS = [
    ROOT / "config" / "agents",
    ROOT / "plugins" / "shared",  # 只扫其下 */agents/*.yaml
]
TASK_ID_TEMPLATE = "{{task_id}}"
TASK_ID_STATE_VAR = "{{state:context.task_id}}"
# 基线棘轮（只增不减）：已声明 {{state:context.task_id}} 的 agent 配置相对路径清单。
# 防回归删除声明；新增 agent 无声明不红（漏报方向，永不误红）。基线放 .github/（gate-wiring
# V6：基线账本统一住 .github/，被动数据文件不适用 gate-protected 例外）。
# 基线缺失 = 棘轮轨失效 → check() fail-closed 判红（不许静默退化为仅自引用轨）。
BASELINE_PATH = ROOT / ".github" / "taskid-dynamic-vars-baseline.txt"
SKIP_DIR_NAMES = {".venv", "venv", "node_modules", "__pycache__", ".git", "target", "build", "dist", ".ai_workspaces"}


def _iter_agent_yamls() -> list[Path]:
    """收集两个搜索面的 agent 配置 yaml。

    config/agents 全递归（小树）；plugins/shared 深度受限——只扫
    ``<插件>/agents/*.yaml``（含 agents 子目录内一层递归），不做全树
    rglob：挂载盘上全树遍历必超时（2026-11-22 实测 EXIT=124）。
    """
    found: list[Path] = []
    cfg = SEARCH_DIRS[0]
    if cfg.is_dir():
        stack = [cfg]
        while stack:
            d = stack.pop()
            for p in d.iterdir():
                if p.is_dir() and p.name not in SKIP_DIR_NAMES:
                    stack.append(p)
                elif p.suffix == ".yaml":
                    found.append(p)
    shared = SEARCH_DIRS[1]
    if shared.is_dir():
        for plugin_dir in sorted(shared.iterdir()):
            if not plugin_dir.is_dir() or plugin_dir.name.startswith(".") or plugin_dir.name.startswith("_"):
                continue
            agents_dir = plugin_dir / "agents"
            if not agents_dir.is_dir():
                continue
            stack = [agents_dir]
            while stack:
                d = stack.pop()
                for p in d.iterdir():
                    if p.is_dir():
                        stack.append(p)
                    elif p.suffix == ".yaml":
                        found.append(p)
    return sorted(found)


def _load_baseline() -> set[str]:
    if not BASELINE_PATH.is_file():
        return set()
    return {
        line.strip()
        for line in BASELINE_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


def _strip_comments(text: str) -> str:
    """剥除以 # 开头的注释行（模板占位符只可能出现在值面，行注释即足够）。"""
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


def _has_task_id_state_item(data: object) -> bool:
    """判定 dynamic_vars.items 是否声明 {{state:context.task_id}}。"""
    if not isinstance(data, dict):
        return False
    dv = data.get("dynamic_vars")
    if not isinstance(dv, dict) or not dv.get("enabled", True):
        return False
    items = dv.get("items")
    if not isinstance(items, list):
        return False
    return any(isinstance(it, str) and TASK_ID_STATE_VAR in it for it in items)


def check(dump: bool) -> tuple[int, list[str], int, int]:
    """扫描全量 agent 配置，返回 (exit_code, 违规行, 有注入数, 总数)。

    双轨执法：
    - 自引用轨：yaml 非注释文本含 {{task_id}}（模板消费方/输出路径方）却无声明；
    - 基线棘轮轨：基线内已声明的配置被移除声明 = 回退，红（防复发删除）。
    """
    violations: list[str] = []
    if not BASELINE_PATH.is_file():
        violations.append(
            f"{BASELINE_PATH.relative_to(ROOT)}: 基线缺失——棘轮轨失效（fail-closed）；"
            "先 --init 再生基线再执法"
        )
    baseline = _load_baseline()
    current_injected: set[str] = set()
    ok_count = 0
    total = 0
    for path in _iter_agent_yamls():
        rel = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        code_text = _strip_comments(text)
        uses_template = TASK_ID_TEMPLATE in code_text
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as e:
            violations.append(f"{rel}: yaml 解析失败（fail-closed）: {e}")
            continue
        has_inject = _has_task_id_state_item(data)
        if dump:
            flag = "INJECT" if has_inject else "  --  "
            bl = "BASE" if rel in baseline else "    "
            print(f"{flag} | {bl} | {rel}")
        total += 1
        if has_inject:
            ok_count += 1
            current_injected.add(rel)
        if uses_template and not has_inject:
            violations.append(
                f"{rel}: 文本含 {TASK_ID_TEMPLATE} 但 dynamic_vars 未声明 {TASK_ID_STATE_VAR}"
            )
    for gone in sorted(baseline - current_injected):
        if not (ROOT / gone).is_file():
            # 配置整体已删除（agent 退役）不是声明回退，跳过；基线由 --init 收敛
            continue
        violations.append(
            f"{gone}: 基线内已声明 {TASK_ID_STATE_VAR} 的配置被移除声明（棘轮只减不增，禁回退）"
        )
    return (1 if violations else 0), violations, ok_count, total


def write_baseline() -> None:
    """按当前已声明清单再生基线（--init，治理收敛后收紧用）。"""
    lines = ["# 已声明 {{state:context.task_id}} 的 agent 配置棘轮基线（只减不增）"]
    for path in _iter_agent_yamls():
        rel = path.relative_to(ROOT).as_posix()
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            continue
        if _has_task_id_state_item(data):
            lines.append(rel)
    BASELINE_PATH.parent.mkdir(parents=True, exist_ok=True)
    BASELINE_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dump", action="store_true", help="打印全量覆盖面盘点后照常执法")
    ap.add_argument("--init", action="store_true", help="按当前已声明清单再生基线后退出")
    args = ap.parse_args()

    if args.init:
        write_baseline()
        print(f"[taskid-dynamic-vars] 基线已再生: {BASELINE_PATH.relative_to(ROOT)}")
        return 0

    code, violations, ok_count, total = check(dump=args.dump)
    if args.dump:
        print(f"\n覆盖面: {ok_count}/{total} 个 agent 配置已声明 {{state:context.task_id}}")
    if violations:
        print(f"\n[taskid-dynamic-vars] {len(violations)} 项违规：")
        for v in violations:
            print(f"  - {v}")
        print(
            "\n修复：在 agent yaml 的 dynamic_vars.items 增加一行 "
            "\"- '任务ID: {{state:context.task_id}}'\"（参照 config/agents/executor/general_agent.yaml）；"
            "新增声明后用 --init 收紧基线。"
        )
        return code
    print(f"[taskid-dynamic-vars] 全量 {total} 个 agent 配置检查通过（{ok_count} 个已声明任务 ID 注入）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
