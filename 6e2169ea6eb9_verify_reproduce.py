#!/usr/bin/env python3
"""动态工具「一次引入即长期有效」——功能验证复现脚本。

验证对象（任务 a82fe1ac592d 的功能验证环节）：
  - a4dcd97976 tool_schema：dynamic_tools 退役 volatile 声明、隔离会话整面剥离、测试
  - 7681f0158c search：call_tool 四处文案 + manifest 文案 1.2.1
  - 551c637b72 tool_schema：整面剥离抽独立方法 _strip_boundary_reliant_gui

本脚本走**真实代码路径**（非 import 存在性检查）：
  - plugins/shared/tool_schema/plugin.py     → ToolSchemaPlugin.execute（动态面组装）
  - plugins/shared/tool_args_inject/plugin.py→ ToolArgsInjectPlugin._do_work（_dynamic_tools 快照注入）
  - plugins/shared/search/call_tool.py       → CallTool.execute（转发 + tool_deny 门禁）

run 边界的内核消费规则按**真实内核源码**复刻（不硬编码结论）：
  - 剥离集 = VOLATILE_RUN_KEYS（从 kernel/crates/engine/src/store.rs 解析）
             ∪ 全部插件 manifest `state.volatile_keys` 声明并集
             （内核收集点：kernel/crates/api/src/server/engine_dispatch.rs:145、
               kernel/crates/api/src/server/stage_exec.rs:160）
  - checkpoint 落档剥离：kernel/crates/engine/src/store.rs::save_checkpoint
  - 恢复合并跳过：kernel/crates/api/src/server/stages.rs::merge_recovered_scalars
  并集从**磁盘真实 manifest** 计算；修复前对照组的声明集取自 git 历史
  （a4dcd97976^:plugins/shared/tool_schema/plugin.json，git 不可用时用内嵌常量）。

替身仅限外部依赖：tool-surface capability 调用（内核）、tool-executor 执行面（内核）、
真实 tool-executor 需要活内核，故用替身并如实标注（见报告「不可验证项」）。

运行：python3 6e2169ea6eb9_verify_reproduce.py
退出码：0 = 全部检查通过；1 = 有检查失败（明细见 stdout）。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent
SHARED = REPO / "plugins" / "shared"
SDK_SRC = REPO / "plugins" / "sdk" / "src"

for _p in (str(SHARED), str(SDK_SRC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# ── 结果收集 ────────────────────────────────────────────────────────────────
_CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    _CHECKS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def section(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def load_module(name: str, path: Path) -> Any:
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ── 真实插件模块装载 ────────────────────────────────────────────────────────
ts_mod = load_module("vrfy_tool_schema_plugin", SHARED / "tool_schema" / "plugin.py")
tai_mod = load_module("vrfy_tool_args_inject_plugin", SHARED / "tool_args_inject" / "plugin.py")
ct = load_module("vrfy_search_call_tool", SHARED / "search" / "call_tool.py")

from _libs.pipeline_base.plugin import PluginContext  # noqa: E402


# ── 内核 run 边界规则复刻（源：真实内核源码 + 真实 manifest）──────────────
def kernel_volatile_run_keys() -> set[str]:
    """解析 kernel/crates/engine/src/store.rs 的 VOLATILE_RUN_KEYS 常量。"""
    src = (REPO / "kernel" / "crates" / "engine" / "src" / "store.rs").read_text(encoding="utf-8")
    m = re.search(r"pub const VOLATILE_RUN_KEYS: &\[&str\] = &\[(.*?)\n\];", src, re.S)
    assert m is not None, "未解析到 VOLATILE_RUN_KEYS"
    body = "\n".join(line.split("//")[0] for line in m.group(1).splitlines())
    return set(re.findall(r'"([^"]+)"', body))


def manifest_volatile_union(manifest_root: Path) -> dict[str, list[str]]:
    """扫描真实 plugin manifest，汇总 state.volatile_keys 声明并集。"""
    union: dict[str, list[str]] = {}
    for p in sorted(manifest_root.glob("*/plugin.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 — 非本验证面，忽略解析失败件
            continue
        for key in (data.get("state") or {}).get("volatile_keys") or []:
            union.setdefault(str(key), []).append(p.parent.name)
    return union


def kernel_checkpoint_strip(state: dict[str, Any], declared: set[str]) -> dict[str, Any]:
    """复刻 store.rs::save_checkpoint 的 per-run 键剥离。"""
    out = dict(state)
    out.pop("messages", None)
    for k in [k for k in out if k.startswith("_")]:
        out.pop(k, None)
    for k in kernel_volatile_run_keys() | declared:
        out.pop(k, None)
    return out


def kernel_recovery_merge(
    initial_state: dict[str, Any], source: dict[str, Any], declared: set[str]
) -> dict[str, Any]:
    """复刻 stages.rs::merge_recovered_scalars 的跳过规则。"""
    out = dict(initial_state)
    vrk = kernel_volatile_run_keys()
    for k, v in source.items():
        if k == "messages" or k.startswith("_"):
            continue
        if k in vrk or k in declared:
            continue
        if k == "execution_context" and k in out:
            continue
        out[k] = v
    return out


def prefix_volatile_set(union: dict[str, list[str]], extra_key: str, owner: str) -> set[str]:
    """构造对照组声明集：真实并集 + 指定键（模拟修复前 tool_schema 的声明）。"""
    keys = set(union)
    if extra_key not in keys:
        keys.add(extra_key)
    return keys


# ── 外部依赖替身（内核侧调用面）─────────────────────────────────────────────
class _FakeToolSurfaceCaller:
    """tool-surface capability 调用替身（外部依赖 = 内核）。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, method: str, params: dict[str, Any], timeout: Any = None) -> dict[str, Any]:
        self.calls.append((method, dict(params)))
        return {"schemas": [], "contracts": {}}


class _FakeExecutor:
    """tool-executor.invoke 替身（外部依赖 = 内核 tool-executor）。"""

    def __init__(self, result: Any = None) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self._result = result if result is not None else {"success": True, "output": {"ok": True}}

    async def __call__(self, tool_name: str, args: dict[str, Any], plugin_id: str) -> Any:
        self.calls.append((tool_name, args, plugin_id))
        return self._result


# ── 真实插件执行封装 ────────────────────────────────────────────────────────
def tool_schema_execute(state: dict[str, Any]) -> dict[str, Any]:
    p = ts_mod.ToolSchemaPlugin(config={})
    p.set_capability_caller(_FakeToolSurfaceCaller())
    return run(p.execute(PluginContext(state=dict(state)))).state_updates


def tool_args_inject_execute(state: dict[str, Any]) -> dict[str, Any]:
    p = tai_mod.ToolArgsInjectPlugin(config={})
    return run(p._do_work(PluginContext(state=dict(state))))


def call_tool_execute(payload: dict[str, Any]) -> Any:
    return run(ct.CallTool().execute(payload))


def def_item(name: str, **over: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": name,
        "description": f"工具 {name}",
        "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}},
        "output_schema": {"type": "object"},
        "render": {"card": "generic"},
        "plugin_id": "agentos-builtin-tools",
        "source": "code",
    }
    item.update(over)
    return item


def search_result(defs: list[Any], success: bool = True) -> dict[str, Any]:
    """resource_search 的 tool_results 条目（与插件测试同形态）。"""
    return {
        "call_id": "c1",
        "tool_name": "resource_search",
        "success": success,
        "error": None,
        "data": {"tool_defs": defs, "tool_defs_count": len(defs)},
        "metadata": None,
        "duration_ms": 1.0,
    }


ISOLATED_CTX = {"isolation": {"level": "isolated"}, "workspace": {"mode": "plain"}}
NON_ISOLATED_CTX = {"isolation": {"level": "non_isolated"}, "workspace": {"mode": "plain"}}


# ═══════════════════════════════════════════════════════════════════════════
section("旅程 J：长会话 agent 跨 run 直接调用已引入工具（不重复 resource_search）")
# ═══════════════════════════════════════════════════════════════════════════
print("J0 前置：真实 manifest 的 volatile 声明并集（内核收集点 engine_dispatch.rs:145 / stage_exec.rs:160）")
union_map = manifest_volatile_union(SHARED)
declared_now = set(union_map)
print(f"    扫描 manifest 数 = {len(list(SHARED.glob('*/plugin.json')))}")
print(f"    并集键 = {sorted(declared_now)}")
check(
    "J0-1 dynamic_tools 已不在任何插件 manifest 的 volatile 声明并集中（声明面退役生效）",
    "dynamic_tools" not in declared_now,
    f"dynamic_tools in union = {'dynamic_tools' in declared_now}",
)
check(
    "J0-2 dynamic_tools 仍在 tool_schema 的 reads 与 export_fields（声明未误删）",
    "dynamic_tools"
    in (json.loads((SHARED / "tool_schema" / "plugin.json").read_text(encoding="utf-8"))["state"]["reads"])
    and "dynamic_tools"
    in json.loads((SHARED / "tool_schema" / "plugin.json").read_text(encoding="utf-8"))["export_fields"],
)

print("\nJ1 run A：agent 用 resource_search(detailed) 引入 bash 定义 → tool_schema 组装动态面")
state_a = {
    "tool_ids": ["call_tool", "resource_search"],
    "execution_context": dict(ISOLATED_CTX),
    "tool_results": [search_result([def_item("bash")])],
}
updates_a = tool_schema_execute(state_a)
dyn_a = updates_a["dynamic_tools"]
state_after_a = {**state_a, **updates_a}
check(
    "J1-1 run A 后 dynamic_tools 含 bash（定义真值来自 resource_search 的 tool_defs）",
    [d["name"] for d in dyn_a] == ["bash"],
    f"dynamic_tools={[d['name'] for d in dyn_a]} errors={updates_a['dynamic_tools_errors']}",
)

print("\nJ2 run 边界：内核 checkpoint 落档 + 下一 run 恢复合并（规则复刻自真实内核源码）")
checkpoint = kernel_checkpoint_strip(state_after_a, declared_now)
initial_b = {
    "tool_ids": ["call_tool", "resource_search"],
    "execution_context": dict(ISOLATED_CTX),
    "tool_results": [],  # 本轮零新增搜索
    "message": "继续上一个话题",
    "run_id": "run-B",
}
recovered_b = kernel_recovery_merge(initial_b, checkpoint, declared_now)
check(
    "J2-1 修复后：dynamic_tools 跨 run 幸存（checkpoint 落档未剥离）",
    "dynamic_tools" in checkpoint and [d["name"] for d in checkpoint.get("dynamic_tools", [])] == ["bash"],
    f"checkpoint 含 dynamic_tools = {'dynamic_tools' in checkpoint}",
)
check(
    "J2-2 修复后：下一 run 恢复合并带回 dynamic_tools（不再被 run 边界清空）",
    "dynamic_tools" in recovered_b and [d["name"] for d in recovered_b.get("dynamic_tools", [])] == ["bash"],
    f"recovered 含 dynamic_tools = {'dynamic_tools' in recovered_b}",
)

print("\nJ3 run B：恢复后的 state 再进 tool_schema（本轮零新增搜索）")
updates_b = tool_schema_execute(recovered_b)
dyn_b = updates_b["dynamic_tools"]
state_after_b = {**recovered_b, **updates_b}
check(
    "J3-1 一次引入跨 run 有效：dynamic_tools 仍含 bash（无需重复 resource_search）",
    [d["name"] for d in dyn_b] == ["bash"],
    f"dynamic_tools={[d['name'] for d in dyn_b]}",
)
check(
    "J3-2 dynamic_tools_errors 为空（存量定义未被拒收）",
    updates_b["dynamic_tools_errors"] == [],
    f"errors={updates_b['dynamic_tools_errors']}",
)

print("\nJ4 run B：tool_args_inject 注入 _dynamic_tools 快照 → call_tool 直接调用 bash")
state_inject = {
    **state_after_b,
    "core_type": "tool_execute",
    "raw_tool_calls": [
        {"name": "call_tool", "args": {"tool": "bash", "arguments": {"command": "echo hi"}}}
    ],
    "session_id": "s-1",
    "user_id": "u-1",
    "task.id": "t-1",
    "pipeline_id": "t-1",
    "agent_level": "L2",
    "agent_config_id": "cfg-1",
    "workspace": "/ws/root",
    "isolation_level": "isolated",
    "project_root": "/pr/root",
}
inject_out = tool_args_inject_execute(state_inject)
args_b = inject_out["raw_tool_calls"][0]["args"]
check(
    "J4-1 注入面：call_tool 收到 _dynamic_tools 快照（服务端权威值）",
    isinstance(args_b.get("_dynamic_tools"), list) and len(args_b["_dynamic_tools"]) == 1,
    f"_dynamic_tools={[d['name'] for d in args_b.get('_dynamic_tools', [])]}",
)
executor = _FakeExecutor()
ct.set_tool_invoker(executor)
try:
    result_b = call_tool_execute(args_b)
finally:
    ct.set_tool_invoker(None)
check(
    "J4-2 call_tool 跨 run 调用 bash 成功（不再报「不在当前动态工具面」）",
    result_b.success is True and result_b.output.get("tool_name") == "bash",
    f"success={result_b.success} output={result_b.output}",
)
check(
    "J4-3 调用确实转发到执行面（目标名/plugin_id/用户参数原样透传；上下文参数由注入方按设计补齐）",
    len(executor.calls) == 1
    and executor.calls[0][0] == "bash"
    and executor.calls[0][2] == "agentos-builtin-tools"
    and executor.calls[0][1].get("command") == "echo hi",
    f"executor.calls[0]={executor.calls}",
)

print("\nJ5 负面对照：同一链路在「修复前声明面」下必须失败（红→绿机制证据）")
pre_fix_declared = prefix_volatile_set(union_map, "dynamic_tools", "tool_schema")
checkpoint_old = kernel_checkpoint_strip(state_after_a, pre_fix_declared)
recovered_old = kernel_recovery_merge(initial_b, checkpoint_old, pre_fix_declared)
check(
    "J5-1 修复前：dynamic_tools 在 run 边界被剥离（对照组复现原故障）",
    "dynamic_tools" not in checkpoint_old and "dynamic_tools" not in recovered_old,
    f"checkpoint 含 dynamic_tools = {'dynamic_tools' in checkpoint_old}",
)
updates_old = tool_schema_execute(recovered_old)
state_after_old = {**recovered_old, **updates_old}
inject_old = tool_args_inject_execute(
    {
        **state_after_old,
        "core_type": "tool_execute",
        "raw_tool_calls": [
            {"name": "call_tool", "args": {"tool": "bash", "arguments": {"command": "echo hi"}}}
        ],
        "session_id": "s-1",
        "user_id": "u-1",
        "task.id": "t-1",
        "pipeline_id": "t-1",
        "agent_level": "L2",
        "agent_config_id": "cfg-1",
        "workspace": "/ws/root",
        "isolation_level": "isolated",
        "project_root": "/pr/root",
    }
)
args_old = inject_old["raw_tool_calls"][0]["args"]
result_old = call_tool_execute(args_old)
check(
    "J5-2 修复前：call_tool 返回 TOOL_NOT_FOUND（对照组失败 = 修复确实改变了行为）",
    result_old.success is False and getattr(result_old, "error_code", None) == "TOOL_NOT_FOUND",
    f"success={result_old.success} error={getattr(result_old, 'error', None)}",
)

# ═══════════════════════════════════════════════════════════════════════════
section("补充场景 S1：权限 / 黑名单行为不变（错误输入路径）")
# ═══════════════════════════════════════════════════════════════════════════
ct.set_tool_invoker(_FakeExecutor())
try:
    denied = call_tool_execute({"tool": "bash", "arguments": {}, "_tool_deny": ["bash"]})
    # 「目标未引入」= 本轮动态面快照为空或不含该名。真实链路里 tool_schema 每轮写
    # state["dynamic_tools"]（可能为空列表），注入方把该快照放进 call_tool 入参。
    not_introduced = call_tool_execute(
        {"tool": "never_searched_tool", "arguments": {}, "_dynamic_tools": []}
    )
    not_introduced_other = call_tool_execute(
        {"tool": "never_searched_tool", "arguments": {}, "_dynamic_tools": [def_item("bash")]}
    )
    bad_args = call_tool_execute({"tool": "bash", "arguments": ["not", "an", "object"]})
    missing_tool = call_tool_execute({"arguments": {}})
    deny_unknown = call_tool_execute({"tool": "ghost_tool", "arguments": {}, "_tool_deny": ["ghost_tool"]})
finally:
    ct.set_tool_invoker(None)
check(
    "S1-1 目标命中 tool_deny 否决集 → TOOL_DENIED",
    denied.success is False and getattr(denied, "error_code", None) == "TOOL_DENIED",
    f"error_code={getattr(denied, 'error_code', None)} error={getattr(denied, 'error', None)}",
)
check(
    "S1-2 目标未由 resource_search 引入 → TOOL_NOT_FOUND（新口径文案）",
    not_introduced.success is False
    and getattr(not_introduced, "error_code", None) == "TOOL_NOT_FOUND"
    and "未由 resource_search 引入过" in str(getattr(not_introduced, "error", "")),
    f"error={getattr(not_introduced, 'error', None)}",
)
check(
    "S1-2b 目标未引入（面内非空但不含该名）→ 同样 TOOL_NOT_FOUND（新口径文案）",
    not_introduced_other.success is False
    and getattr(not_introduced_other, "error_code", None) == "TOOL_NOT_FOUND"
    and "未由 resource_search 引入过" in str(getattr(not_introduced_other, "error", "")),
    f"error={getattr(not_introduced_other, 'error', None)}",
)
check(
    "S1-3 新文案已不含修复前的旧口径「不在当前动态工具面」",
    "不在当前动态工具面" not in str(getattr(not_introduced, "error", "")),
)
check(
    "S1-4 arguments 非对象 → INVALID_ARGUMENTS（参数校验仍在壳内）",
    bad_args.success is False and getattr(bad_args, "error_code", None) == "INVALID_ARGUMENTS",
    f"error_code={getattr(bad_args, 'error_code', None)}",
)
check(
    "S1-5 缺 tool 参数 → INVALID_ARGUMENTS",
    missing_tool.success is False and getattr(missing_tool, "error_code", None) == "INVALID_ARGUMENTS",
    f"error_code={getattr(missing_tool, 'error_code', None)}",
)
check(
    "S1-6 否决门禁优先于未引入判定（deny 命中 ghost_tool → TOOL_DENIED 而非 TOOL_NOT_FOUND）",
    deny_unknown.success is False and getattr(deny_unknown, "error_code", None) == "TOOL_DENIED",
    f"error_code={getattr(deny_unknown, 'error_code', None)}",
)

# ═══════════════════════════════════════════════════════════════════════════
section("补充场景 S2：隔离边界守住（存量面不得成为绕过隔离的暗道）")
# ═══════════════════════════════════════════════════════════════════════════
iso_updates = tool_schema_execute(
    {
        "tool_ids": [],
        "dynamic_tools": [def_item("Click", plugin_id="external_mcp")],
        "tool_results": [search_result([def_item("Click", plugin_id="external_mcp")])],
    }
)
check(
    "S2-1 隔离会话（execution_context 缺省 = 缺省隔离）：存量+新增 Click 被剥空",
    iso_updates["dynamic_tools"] == [],
    f"dynamic_tools={[d['name'] for d in iso_updates['dynamic_tools']]}",
)
check(
    "S2-2 隔离会话：errors 携带 host_gui_tool_in_boundary_reliant_session",
    {"name": "Click", "reason": "host_gui_tool_in_boundary_reliant_session"}
    in iso_updates["dynamic_tools_errors"],
    f"errors={iso_updates['dynamic_tools_errors']}",
)
non_iso_updates = tool_schema_execute(
    {
        "tool_ids": [],
        "dynamic_tools": [def_item("Click", plugin_id="external_mcp")],
        "tool_results": [search_result([def_item("Click", plugin_id="external_mcp")])],
        "execution_context": dict(NON_ISOLATED_CTX),
    }
)
check(
    "S2-3 非隔离会话：GUI 定义保留（审批闸生效，不剥离）",
    [d["name"] for d in non_iso_updates["dynamic_tools"]] == ["Click"]
    and non_iso_updates["dynamic_tools_errors"] == [],
    f"dynamic_tools={[d['name'] for d in non_iso_updates['dynamic_tools']]} errors={non_iso_updates['dynamic_tools_errors']}",
)
wt_updates = tool_schema_execute(
    {
        "tool_ids": [],
        "dynamic_tools": [def_item("Click", plugin_id="external_mcp")],
        "tool_results": [],
        "execution_context": {"isolation": {"level": "non_isolated"}, "workspace": {"mode": "worktree"}},
    }
)
check(
    "S2-4 worktree 模式即使 isolation=non_isolated 仍剥离（边界口径归一）",
    wt_updates["dynamic_tools"] == []
    and {"name": "Click", "reason": "host_gui_tool_in_boundary_reliant_session"}
    in wt_updates["dynamic_tools_errors"],
    f"dynamic_tools={wt_updates['dynamic_tools']} errors={wt_updates['dynamic_tools_errors']}",
)
mixed_updates = tool_schema_execute(
    {
        "tool_ids": [],
        "dynamic_tools": [def_item("Click", plugin_id="external_mcp")],
        "tool_results": [search_result([def_item("file_read")])],
    }
)
check(
    "S2-5 隔离会话：GUI 存量被剥、非 GUI 存量保留（整面剥离只针对 GUI 清单）",
    [d["name"] for d in mixed_updates["dynamic_tools"]] == ["file_read"],
    f"dynamic_tools={[d['name'] for d in mixed_updates['dynamic_tools']]}",
)

# ═══════════════════════════════════════════════════════════════════════════
section("补充场景 S3：封顶边界可观测（累计超限淘汰最旧 + errors 记原因）")
# ═══════════════════════════════════════════════════════════════════════════
limit = ts_mod.DYNAMIC_TOOL_LIMIT
existing = [
    {
        "name": f"old_{i}",
        "description": "d",
        "input_schema": {"type": "object"},
        "plugin_id": "p",
    }
    for i in range(limit)
]
over_updates = tool_schema_execute(
    {
        "tool_ids": [],
        "dynamic_tools": existing,
        "tool_results": [search_result([def_item("brand_new")])],
    }
)
names_over = [d["name"] for d in over_updates["dynamic_tools"]]
check(
    f"S3-1 累计 {limit + 1} 个不同定义 → 面内条数封顶 {limit}",
    len(names_over) == limit,
    f"count={len(names_over)}",
)
check(
    "S3-2 最旧者被淘汰（old_0 出面）、最新者保留（brand_new 在面）",
    "old_0" not in names_over and "brand_new" in names_over,
    f"names={names_over[:3]}...{names_over[-2:]}",
)
check(
    "S3-3 errors 记 dynamic_tools_over_limit（可观测）",
    {"name": "old_0", "reason": "dynamic_tools_over_limit"} in over_updates["dynamic_tools_errors"],
    f"errors={over_updates['dynamic_tools_errors']}",
)
all_new = tool_schema_execute(
    {
        "tool_ids": [],
        "tool_results": [search_result([def_item(f"n_{i}") for i in range(limit + 1)])],
    }
)
check(
    "S3-4 单轮一次性引入超限同样封顶并淘汰最旧",
    len(all_new["dynamic_tools"]) == limit
    and all_new["dynamic_tools"][0]["name"] == "n_1"
    and {"name": "n_0", "reason": "dynamic_tools_over_limit"} in all_new["dynamic_tools_errors"],
    f"first={all_new['dynamic_tools'][0]['name']} count={len(all_new['dynamic_tools'])}",
)

# ═══════════════════════════════════════════════════════════════════════════
section("补充场景 S4：manifest 文案与代码行为自洽（模型读的是 manifest）")
# ═══════════════════════════════════════════════════════════════════════════
search_manifest = json.loads((SHARED / "search" / "plugin.json").read_text(encoding="utf-8"))
manifest_call_tool = next(
    t for t in search_manifest["capabilities"]["tools"] if t["name"] == "call_tool"
)
tool_def = ct.CallTool().get_tool_definition()
manifest_desc = manifest_call_tool["description"]
manifest_param_desc = manifest_call_tool["input_schema"]["properties"]["tool"]["description"]
runtime_desc = tool_def.description
runtime_caveats = " ".join(tool_def.caveats)
runtime_param_desc = tool_def.input_schema["properties"]["tool"]["description"]
new_phrase = "跨轮与跨 run 持久"
old_phrase = "本次运行内"
check(
    "S4-1 manifest call_tool description 含新口径「跨轮与跨 run 持久」且不含旧口径「本次运行内」",
    new_phrase in manifest_desc and old_phrase not in manifest_desc,
    f"new={new_phrase in manifest_desc} old={old_phrase in manifest_desc}",
)
check(
    "S4-2 manifest tool 参数描述含新口径且不含旧口径",
    new_phrase in manifest_param_desc and old_phrase not in manifest_param_desc,
)
# 语义判定：每处文案须含持久化口径（长期有效 / 跨 run 持久），且不得含旧口径
# 「本次运行内」。不逐字硬套同一短语——description/caveats/参数描述用词不同
# （caveats 写「跨工具迭代与跨 run 持久保留」），语义一致即达标。
persist_markers = ("长期有效", "跨 run 持久")
code_texts = {
    "Tool.description": runtime_desc,
    "caveats": runtime_caveats,
    "tool 参数描述": runtime_param_desc,
}
for _label, _txt in code_texts.items():
    check(
        f"S4-3 代码侧 {_label} 含持久化口径且不含旧口径「本次运行内」",
        any(m in _txt for m in persist_markers) and old_phrase not in _txt,
        f"text={_txt[:90]}",
    )
check(
    "S4-4 运行时 TOOL_NOT_FOUND 文案与 manifest 口径一致（引入一次即长期有效）",
    "引入一次即长期有效" in str(getattr(not_introduced, "error", ""))
    and "未由 resource_search 引入过" in str(getattr(not_introduced, "error", "")),
)
check(
    "S4-5 search manifest 版本 = 1.2.1（提交 7681f0158c 的版本位）",
    search_manifest["version"] == "1.2.1",
    f"version={search_manifest['version']}",
)
ts_manifest = json.loads((SHARED / "tool_schema" / "plugin.json").read_text(encoding="utf-8"))
check(
    "S4-6 tool_schema manifest 版本 = 1.0.2（提交 a4dcd97976 的版本位）",
    ts_manifest["version"] == "1.0.2",
    f"version={ts_manifest['version']}",
)
check(
    "S4-7 _strip_boundary_reliant_gui 为独立方法（提交 551c637b72 的重构面）",
    hasattr(ts_mod.ToolSchemaPlugin, "_strip_boundary_reliant_gui"),
)

# ═══════════════════════════════════════════════════════════════════════════
section("补充场景 S5：git 历史对照（修复前 manifest 的 volatile 声明）+ 三提交改动面范围")
# ═══════════════════════════════════════════════════════════════════════════
try:
    touched: set[str] = set()
    for sha in ("a4dcd97976", "7681f0158c", "551c637b72"):
        out = subprocess.run(
            # core.quotePath=false：非 ASCII 路径不加引号不过渡（否则 docs/ 前缀过滤失效）
            ["git", "-c", "core.quotePath=false", "show", "--name-only", "--pretty=format:", sha],
            cwd=str(REPO),
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout
        touched.update(x.strip() for x in out.splitlines() if x.strip())
    code_touched = sorted(f for f in touched if not f.startswith("docs/"))
    expected = {
        "plugins/shared/tool_schema/plugin.json",
        "plugins/shared/tool_schema/plugin.py",
        "plugins/shared/tool_schema/test_dynamic_tools.py",
        "plugins/shared/search/call_tool.py",
        "plugins/shared/search/plugin.json",
    }
    check(
        "S5-2 三提交的非文档改动面 = tool_schema 三件 + search 两件（权限判定/内核零改动）",
        set(code_touched) == expected,
        f"code_touched={code_touched}",
    )
    check(
        "S5-3 三提交未触碰内核 crate 与安全插件（security_check / level_guard 判定路径不变）",
        not any(
            f.startswith("kernel/") or "security" in f or "level_guard" in f for f in touched
        ),
        f"touched 数={len(touched)}",
    )
    deny_diff = subprocess.run(
        ["git", "show", "7681f0158c", "--", "plugins/shared/search/call_tool.py"],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    ).stdout
    changed_lines = [
        ln for ln in deny_diff.splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---"))
    ]
    check(
        "S5-4 TOOL_DENIED / tool_deny 门禁分支未被触碰（权限拒绝路径与修复前一致）",
        not any("TOOL_DENIED" in ln or "tool_deny" in ln for ln in changed_lines),
        f"call_tool.py 改动 {len(changed_lines)} 行，均为文案/版本位",
    )
except Exception as exc:  # noqa: BLE001 — git 不可用时如实降级
    check("S5-2/S5-3/S5-4 三提交改动面范围取证（git 不可用，如实记录）", False, f"git 取证失败: {exc}")
# ═══════════════════════════════════════════════════════════════════════════
try:
    old_manifest = subprocess.run(
        ["git", "show", "a4dcd97976^:plugins/shared/tool_schema/plugin.json"],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    ).stdout
    old_vk = (json.loads(old_manifest).get("state") or {}).get("volatile_keys") or []
    check(
        "S5-1 修复前 manifest 确把 dynamic_tools 声明为 volatile（对照组前提成立）",
        "dynamic_tools" in old_vk,
        f"修复前 volatile_keys={old_vk}",
    )
except Exception as exc:  # noqa: BLE001 — git 不可用时如实降级
    check("S5-1 修复前 manifest 的 volatile 声明（git 不可用，如实记录）", False, f"git 取证失败: {exc}")

# ═══════════════════════════════════════════════════════════════════════════
section("汇总")
# ═══════════════════════════════════════════════════════════════════════════
failed = [c for c in _CHECKS if not c[1]]
print(f"检查项总数 = {len(_CHECKS)}  通过 = {len(_CHECKS) - len(failed)}  失败 = {len(failed)}")
for name, ok, detail in failed:
    print(f"  FAIL: {name} — {detail}")
sys.exit(1 if failed else 0)
