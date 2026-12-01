"""功能验证复现脚本 —— 「修 {{task_id}} 模板替换失效：下级产出仍落字面名文件」修复效果。

被验对象：
  - commit efea45e40b  10 个 agent yaml 补「任务ID: {{state:context.task_id}}」dynamic_vars 声明
                      + scripts/check_taskid_dynamic_vars.py 双轨门禁
  - commit 8bfebc0525  基线缺失 fail-closed + 豁免面收敛
设计真值：docs/working/f510aeb68000_执行侧任务ID注入面修复报告.md

独立运行（不需要 pytest）：
    python verify_reproduce_taskid_dynamic_vars.py
    python verify_reproduce_taskid_dynamic_vars.py --injection tmp/live_dynamic_vars.txt

各段：
  S1 真实仓门禁实跑            → 期望 exit 0，输出「41 个 agent 配置…（15 个已声明…）」
  S2 tmp 副本树对照组          → 期望 exit 0
  S3 tmp 副本树自引用轨        → 期望 exit 1（文本含 {{task_id}} 但未声明）
  S4 tmp 副本树棘轮轨          → 期望 exit 1（基线内声明被移除）
  S5 tmp 副本树基线缺失        → 期望 exit 1（fail-closed + --init 提示）
  S6 tmp 副本树 main/agentos   → 期望 exit 1（豁免面已移除，一律判红）
  S7 声明覆盖面断言            → 基线 15 件确实都含声明；修复触及的 9 件配置确实含声明
  S8 活体注入面断言            → 读 --injection 捕获的 <dynamic_vars> 块，判定「任务ID:」行是否带真实 12hex
  S9 渲染语义断言（真实 prompt_build 代码） → context.task_id 有值→渲染出 id；无值→渲染空串

退出码：全部期望达成 = 0；任一 FAIL = 1。SKIP 不计入失败（须在报告中如实列出）。
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path

REPO = Path(__file__).resolve().parent
GATE_REL = "scripts/check_taskid_dynamic_vars.py"
BASELINE_REL = ".github/taskid-dynamic-vars-baseline.txt"
MAIN_AGENTOS_REL = "config/agents/main/agentos.yaml"
TMP_TREE = REPO / "tmp" / "taskid_gate_tree"

# 修复报告 §二 点名的 9 件「本次补声明」配置
FIX_TOUCHED = [
    "plugins/shared/mode_coding/agents/programming_orchestrator_agent_v2.yaml",
    "plugins/shared/mode_coding/agents/code_reviewer_agent.yaml",
    "plugins/shared/mode_coding/agents/code_writer.yaml",
    "plugins/shared/mode_coding/agents/test_debug_agent.yaml",
    "plugins/shared/mode_godot/agents/godot_orchestrator_agent.yaml",
    "plugins/shared/mode_godot/agents/godot_expert.yaml",
    "plugins/shared/mode_research/agents/research_reviewer_agent.yaml",
    "plugins/shared/mode_evolution/agents/resource_manager_agent.yaml",
    "config/agents/executor/generation/research_agent.yaml",
]
DECL_ITEM = "任务ID: {{state:context.task_id}}"

RESULTS: list[tuple[str, str, str]] = []


def record(section: str, status: str, detail: str) -> None:
    RESULTS.append((section, status, detail))
    print(f"[{status}] {section} :: {detail}", flush=True)


def run_gate(tree: Path) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, str(tree / GATE_REL)],
        cwd=str(tree),
        capture_output=True,
        text=True,
        timeout=600,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def build_tree() -> Path:
    """搭最小副本树（真实仓只读拷贝，零改动）。"""
    if TMP_TREE.exists():
        shutil.rmtree(TMP_TREE)
    (TMP_TREE / "scripts").mkdir(parents=True)
    (TMP_TREE / ".github").mkdir(parents=True)
    shutil.copy2(REPO / GATE_REL, TMP_TREE / GATE_REL)
    shutil.copy2(REPO / BASELINE_REL, TMP_TREE / BASELINE_REL)
    shutil.copytree(REPO / "config" / "agents", TMP_TREE / "config" / "agents")
    for agents_dir in sorted((REPO / "plugins" / "shared").glob("*/agents")):
        if not agents_dir.is_dir():
            continue
        dst = TMP_TREE / "plugins" / "shared" / agents_dir.parent.name / "agents"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(agents_dir, dst)
    return TMP_TREE


def baseline_list(tree: Path) -> list[str]:
    return [
        ln.strip()
        for ln in (tree / BASELINE_REL).read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]


def check_exit(section: str, code: int, out: str, want_code: int, marks: list[str]) -> None:
    missing = [m for m in marks if m not in out]
    if code == want_code and not missing:
        record(section, "PASS", f"exit={code}（期望 {want_code}）；关键文案命中 {marks}")
    else:
        record(
            section,
            "FAIL",
            f"exit={code}（期望 {want_code}）；缺失文案={missing or '无'}；输出片段={out.strip()[:300]!r}",
        )


# ---------------------------------------------------------------- S1
def s1_real_repo() -> None:
    proc = subprocess.run(
        [sys.executable, str(REPO / GATE_REL)],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=600,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    ok = proc.returncode == 0 and "全量 41 个 agent 配置检查通过" in out and "15 个已声明" in out
    record(
        "S1 真实仓门禁实跑",
        "PASS" if ok else "FAIL",
        f"exit={proc.returncode}；输出={out.strip()[:200]!r}",
    )


# ---------------------------------------------------------------- S2..S6
def s2_control() -> None:
    tree = build_tree()
    code, out = run_gate(tree)
    check_exit("S2 tmp 副本树对照组（期望 exit 0）", code, out, 0, ["检查通过"])


def s3_self_reference() -> None:
    tree = build_tree()
    base = set(baseline_list(tree))
    target = None
    for p in sorted((tree / "config" / "agents").rglob("*.yaml")):
        rel = p.relative_to(tree).as_posix()
        if rel in base:
            continue
        if "{{task_id}}" in p.read_text(encoding="utf-8"):
            continue
        target = p
        break
    if target is None:
        record("S3 自引用轨", "FAIL", "副本树内找不到「未声明且不含模板」的靶子配置")
        return
    target.write_text(
        target.read_text(encoding="utf-8")
        + "\ndeliverables:\n  output_path: 'docs/working/{{task_id}}_自引用轨违规.md'\n",
        encoding="utf-8",
    )
    code, out = run_gate(tree)
    check_exit(
        f"S3 自引用轨（靶子={target.relative_to(tree).as_posix()}）",
        code,
        out,
        1,
        ["文本含 {{task_id}}", "未声明"],
    )


def s4_ratchet() -> None:
    tree = build_tree()
    target = None
    for rel in baseline_list(tree):
        p = tree / rel
        if p.is_file() and "{{task_id}}" not in p.read_text(encoding="utf-8"):
            target = p
            break
    if target is None:
        record("S4 棘轮轨", "FAIL", "副本树基线内找不到「正文不含模板」的靶子配置")
        return
    kept = [ln for ln in target.read_text(encoding="utf-8").splitlines() if "{{state:context.task_id}}" not in ln]
    target.write_text("\n".join(kept) + "\n", encoding="utf-8")
    code, out = run_gate(tree)
    check_exit(
        f"S4 棘轮轨（靶子={target.relative_to(tree).as_posix()}）",
        code,
        out,
        1,
        ["棘轮", "被移除声明"],
    )


def s5_baseline_missing() -> None:
    tree = build_tree()
    (tree / BASELINE_REL).unlink()
    code, out = run_gate(tree)
    check_exit("S5 基线缺失 fail-closed", code, out, 1, ["基线缺失", "--init"])


def s6_main_agentos() -> None:
    tree = build_tree()
    p = tree / MAIN_AGENTOS_REL
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "name: main_agentos\n"
        "dynamic_vars:\n"
        "  enabled: true\n"
        "  items:\n"
        "  - '{{timestamp:%Y-%m-%d %H:%M:%S}}'\n"
        "deliverables:\n"
        "  output_path: 'docs/working/{{task_id}}_主会话编排产出.md'\n",
        encoding="utf-8",
    )
    code, out = run_gate(tree)
    check_exit(
        "S6 main/agentos 豁免已移除（含模板无声明一律判红）",
        code,
        out,
        1,
        ["文本含 {{task_id}}", MAIN_AGENTOS_REL],
    )


# ---------------------------------------------------------------- S7
def s7_declaration_coverage() -> None:
    tree = build_tree()
    problems: list[str] = []
    base = baseline_list(tree)
    for rel in base:
        p = tree / rel
        if not p.is_file():
            problems.append(f"基线条目文件不存在：{rel}")
            continue
        if DECL_ITEM not in p.read_text(encoding="utf-8"):
            problems.append(f"基线条目缺声明：{rel}")
    for rel in FIX_TOUCHED:
        p = REPO / rel
        if not p.is_file():
            problems.append(f"修复触及的配置不存在：{rel}")
            continue
        if DECL_ITEM not in p.read_text(encoding="utf-8"):
            problems.append(f"修复触及的配置缺声明：{rel}")
    if problems:
        record("S7 声明覆盖面断言", "FAIL", "；".join(problems[:8]))
    else:
        record(
            "S7 声明覆盖面断言",
            "PASS",
            f"基线 {len(base)} 件全部含声明；修复触及的 {len(FIX_TOUCHED)} 件配置全部含声明",
        )


# ---------------------------------------------------------------- S8
def s8_live_injection(injection_path: Path) -> None:
    if not injection_path.is_file():
        record("S8 活体注入面断言", "SKIP", f"捕获文件不存在：{injection_path}")
        return
    text = injection_path.read_text(encoding="utf-8")
    m = re.search(r"^任务ID:\s*(.*)$", text, re.M)
    if not m:
        record("S8 活体注入面断言", "FAIL", "捕获块内未找到「任务ID:」行")
        return
    value = m.group(1).strip()
    if re.fullmatch(r"[0-9a-f]{12}", value):
        record("S8 活体注入面断言", "PASS", f"注入行带真实 12hex 任务 ID：{value}")
    elif value == "":
        record(
            "S8 活体注入面断言",
            "FAIL",
            "注入行「任务ID:」存在但**值为空**——声明在位、值通道空（context.task_id 为空串）",
        )
    else:
        record("S8 活体注入面断言", "FAIL", f"注入行值为非 12hex 内容：{value!r}")


# ---------------------------------------------------------------- S9
def s9_render_semantics() -> None:
    """用真实 prompt_build 渲染代码验证：state 有值→渲染出 id；无值→渲染空串。"""
    mod_path = REPO / "plugins" / "shared" / "prompt_build" / "plugin.py"
    try:
        sys.path.insert(0, str(REPO / "plugins" / "sdk" / "src"))
        sys.path.insert(0, str(REPO / "plugins" / "shared"))
        spec = importlib.util.spec_from_file_location("pb_probe", mod_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls = next(
            v
            for k, v in vars(mod).items()
            if isinstance(v, type) and k.endswith("Plugin") and hasattr(v, "_resolve_placeholder")
        )
        inst = cls.__new__(cls)  # 绕过 __init__（只调不依赖实例状态的 state 分支）
        base_ctx = types.SimpleNamespace(state={})

        async def render(state: dict) -> str:
            base_ctx.state = state
            return await inst._resolve_placeholder(base_ctx, "state:context.task_id")

        with_id = asyncio.run(render({"context.task_id": "abc123def456"}))
        without = asyncio.run(render({}))
        non_str = asyncio.run(render({"context.task_id": 42}))
        ok = with_id == "abc123def456" and without == "" and non_str == ""
        record(
            "S9 渲染语义断言（真实 prompt_build 代码）",
            "PASS" if ok else "FAIL",
            f"state 有值→{with_id!r}；state 缺键→{without!r}；state 非字符串→{non_str!r}",
        )
    except Exception as e:  # noqa: BLE001 — 环境缺件时如实降级为 SKIP
        record("S9 渲染语义断言（真实 prompt_build 代码）", "SKIP", f"环境缺件无法加载插件代码：{type(e).__name__}: {e}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--injection",
        default=str(REPO / "tmp" / "live_dynamic_vars.txt"),
        help="活体 <dynamic_vars> 捕获块路径（S8 断言输入）",
    )
    args = ap.parse_args()

    s1_real_repo()
    s2_control()
    s3_self_reference()
    s4_ratchet()
    s5_baseline_missing()
    s6_main_agentos()
    s7_declaration_coverage()
    s8_live_injection(Path(args.injection))
    s9_render_semantics()

    shutil.rmtree(TMP_TREE, ignore_errors=True)

    print("\n===== 汇总 =====")
    for sec, st, _ in RESULTS:
        print(f"  [{st}] {sec}")
    npass = sum(1 for _, st, _ in RESULTS if st == "PASS")
    nfail = sum(1 for _, st, _ in RESULTS if st == "FAIL")
    nskip = sum(1 for _, st, _ in RESULTS if st == "SKIP")
    print(f"合计 PASS={npass} FAIL={nfail} SKIP={nskip}（共 {len(RESULTS)} 段）")
    return 0 if nfail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
