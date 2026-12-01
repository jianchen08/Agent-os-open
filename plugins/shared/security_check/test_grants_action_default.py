# @feature: FP-0.2.grants_ledger 动作键派生补 schema default 一级 | @ci: python-coverage
"""多动作工具省略 action 参数时动作键派生自声明 schema default（盲区修复）。

根因（装机事故 task 4f3d52dbfc33：task_evaluate 连续 3 次分级 deny 拦截，key=空）：
多动作工具 schema 把 action 声明为 ``required: [] + default``——省略 action 是
合法调用形态，default 由工具 server 执行期才应用；执法侧 `_grants_action_key`
只看原始 args 字面值 → 派生空键 → 策略表动作级键全 miss → 整工具键 miss →
``defaults.uncategorized: deny``（ADR 2026-11-19 D2 fail-closed，旁路档不豁免）。

修复契约（派生顺序）：显式动作参数 > schema default（tool-surface 拉取 +
进程级缓存预热后同步读）> command_in_container=execute > 空串。
策略表、grants 插件、内核零改动——``_grants_issue_on_remember``（授予面）与
执法侧共用 `_grants_action_key`，单点修复两端同键。

分级真源 = 仓内 ``config/plugins/grants/tool_policy.yaml``（真实 PolicyEngine
消费）；schema 返回形态 = 内核 ``capability_router.handle_tool_surface_schemas``
实证（OpenAI function-calling：``schemas[].function.parameters``）。
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_THIS_DIR = str(Path(__file__).resolve().parent)
_SHARED_DIR = str(Path(__file__).resolve().parents[1])  # plugins/shared/
_GRANTS_DIR = str(Path(_SHARED_DIR) / "grants")
_REPO_ROOT = str(Path(_SHARED_DIR).resolve().parents[1])
for _p in (_SHARED_DIR, _THIS_DIR, _GRANTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# 本目录测试惯例：importlib 显式按路径加载本插件 plugin.py（裸名 plugin 会与
# 其它插件目录同名模块互相劫持）；approval_scope 经 sys.modules 共享单例。
_spec = importlib.util.spec_from_file_location(
    "security_check_plugin_action_default", str(Path(_THIS_DIR) / "plugin.py")
)
assert _spec is not None
assert _spec.loader is not None
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

import approval_scope  # noqa: E402 — plugin.py 同源导入的共享模块实例
from policy import PolicyEngine  # noqa: E402 — grants 平铺模块

# 仓内真实分级表（关键路径真实依赖：分级真值不另造测试表）
_TOOL_POLICY_YAML = Path(_REPO_ROOT) / "config" / "plugins" / "grants" / "tool_policy.yaml"

pytestmark = pytest.mark.unit


# ── 桩：工具声明形态（按真实 manifest 形态造）────────────────────────────────

# task_evaluate 真实声明形态（plugins/shared/task_evaluate/plugin.json）：action
# 非必需 + default=auto_complete——省略 action 是合法调用形态（本 bug 根源形态）。
_TASK_EVALUATE_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "task_id": {"type": "string", "description": "待评估任务 id"},
        "action": {
            "type": "string",
            "enum": ["evaluate_single", "auto_complete"],
            "description": "评估模式",
            "default": "auto_complete",
        },
    },
    "required": [],
}

# file_read 形态：无 action/operation/op 属性（单动作工具，热路径）。
_FILE_READ_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"path": {"type": "string", "description": "文件路径"}},
    "required": ["path"],
}


class _StubToolSurfaceRef:
    """plugin ref 替身：tool-surface.schemas 按桩表回 OpenAI function-calling 形态。

    形态实证自内核 capability_router.handle_tool_surface_schemas；
    schemas_calls 记录每次能力调用（缓存命中计数断言用）。
    """

    def __init__(
        self,
        schemas_by_tool: dict[str, dict[str, Any]],
        *,
        raises: Exception | None = None,
    ) -> None:
        self._schemas_by_tool = schemas_by_tool
        self._raises = raises
        self.schemas_calls: list[dict[str, Any]] = []

    def get_capability(self, name: str) -> Any:
        if name != "tool-surface":
            raise KeyError(f"capability not injected: {name}")
        return self

    async def call(self, method: str, params: dict[str, Any], **_kwargs: Any) -> Any:
        assert method == "schemas", f"unexpected tool-surface method: {method}"
        self.schemas_calls.append(dict(params))
        if self._raises is not None:
            raise self._raises
        schemas = []
        for name in (str(t) for t in (params.get("tool_ids") or [])):
            input_schema = self._schemas_by_tool.get(name)
            if input_schema is not None:
                schemas.append({
                    "type": "function",
                    "function": {"name": name, "description": "", "parameters": input_schema},
                })
        return {"schemas": schemas, "contracts": {}}


class _RecordingPolicyCap:
    """grants.policy 替身：真实 PolicyEngine 消费仓内策略表，记录 classify 入参。"""

    def __init__(
        self,
        engine: PolicyEngine | None = None,
        *,
        overrides: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.engine = engine or PolicyEngine.from_yaml_file(str(_TOOL_POLICY_YAML))
        self.overrides = dict(overrides or {})
        self.calls: list[dict[str, Any]] = []

    async def call(self, method: str, params: dict[str, Any], **_kwargs: Any) -> Any:
        assert method == "classify", f"unexpected policy method: {method}"
        self.calls.append(dict(params))
        key = f"{params.get('tool')}.{params.get('action')}"
        if key in self.overrides:
            return dict(self.overrides[key])
        return self.engine.classify(str(params.get("tool")), str(params.get("action")))


# ── 最小非降级规则集（与 grants wiring 车道同款）──────────────────────────────

_MIN_RULES: list[dict[str, Any]] = [
    {
        "name": "dangerous_commands",
        "tools": ["*"],
        "params": ["command", "cmd"],
        "action": "needs_approval",
        "patterns": [{"type": "keyword", "value": "pip install"}],
    }
]


@pytest.fixture(autouse=True)
def _reset_seams(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """复位注入缝与进程级缓存（模块级 dict 跨测试共享，逐测试清）。"""
    approval_scope._TOOL_SURFACE_ACTION_DEFAULTS.clear()
    approval_scope._TOOL_SURFACE_SCHEMA_WARNED.clear()
    monkeypatch.setattr(_mod, "_PERMISSION_MODES", {})
    monkeypatch.setattr(_mod, "_PERMISSION_MODES_FILE", str(tmp_path / "permission_modes.json"))
    approval_scope.PIPELINE_PERMISSION_MODES.clear()
    approval_scope.PIPELINE_PARENTS.clear()
    approval_scope.PERMANENT_WHITELIST.clear()
    _mod.set_human_interaction_cap(None)
    _mod.set_grants_caps(None, None)
    _mod.set_grants_ref_resolver(None)
    _mod.set_frontend_emit(None)
    yield tmp_path
    approval_scope._TOOL_SURFACE_ACTION_DEFAULTS.clear()
    approval_scope._TOOL_SURFACE_SCHEMA_WARNED.clear()
    _mod.set_human_interaction_cap(None)
    _mod.set_grants_caps(None, None)
    _mod.set_grants_ref_resolver(None)
    _mod.set_frontend_emit(None)


def _isolated_ctx(calls: list[dict[str, Any]], *, session_id: str = "s-default") -> Any:
    """隔离任务 ctx（隔离默认生效档 = 旁路，即事故路径）。"""
    return _mod.PluginContext(
        state={
            "core_type": "tool_execute",
            "raw_tool_calls": calls,
            "execution_contexts": [
                {"tool_name": c.get("name", ""), "provider": "host", "task_isolated": True}
                for c in calls
            ],
            "pipeline_id": "p-action-default",
            "session_id": session_id,
            "user_id": "u1",
        },
        _services={},
    )


# ═══════════════════════════════════════════════════════════════
# 断言一：显式 action 参数优先于 schema default
# ═══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_explicit_action_param_beats_schema_default() -> None:
    """传了 action 就用传的：显式参数优先级保持最高（缓存里是另一值对照）。"""
    ref = _StubToolSurfaceRef({"task_evaluate": _TASK_EVALUATE_INPUT_SCHEMA})
    _mod.set_grants_ref_resolver(lambda: ref)
    plugin = _mod.SecurityCheckPlugin(config={"enabled": True, "rules": _MIN_RULES})

    assert await approval_scope.get_grants_schema_action_default("task_evaluate") == "auto_complete"
    assert plugin._grants_action_key("task_evaluate", {"action": "evaluate_single"}) == "evaluate_single"
    assert plugin._grants_action_key("task_evaluate", {"operation": "evaluate_single"}) == "evaluate_single"
    assert plugin._grants_action_key("task_evaluate", {"op": "evaluate_single"}) == "evaluate_single"


# ═══════════════════════════════════════════════════════════════
# 断言二：无显式 action + schema default → 派生 default
# ═══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_schema_default_fills_omitted_action() -> None:
    """task_evaluate({}) 省略 action → 派生 auto_complete（事故键形态修复）。"""
    ref = _StubToolSurfaceRef({"task_evaluate": _TASK_EVALUATE_INPUT_SCHEMA})
    _mod.set_grants_ref_resolver(lambda: ref)
    plugin = _mod.SecurityCheckPlugin(config={"enabled": True, "rules": _MIN_RULES})

    # 缓存未热：同步派生面拿不到 schema 事实，回落空键（inert，与 grants 面缺席同构）
    assert plugin._grants_action_key("task_evaluate", {}) == ""

    assert await approval_scope.get_grants_schema_action_default("task_evaluate") == "auto_complete"
    assert plugin._grants_action_key("task_evaluate", {}) == "auto_complete"
    assert plugin._grants_action_key("task_evaluate", {"task_id": "t-1"}) == "auto_complete"


@pytest.mark.asyncio
async def test_incident_scenario_bypass_isolated_task_evaluate_classifies_task_grant() -> None:
    """事故还原（task 4f3d52dbfc33）：隔离任务默认旁路档，task_evaluate 省略 action。

    修复前：派生空键 → classify("task_evaluate", "") → 动作级/整工具键全 miss →
    unclassified deny（旁路档不豁免）→ 软拦截。修复后：派生 auto_complete →
    命中策略表既有键 task_evaluate.auto_complete（task_grant）→ 放行。
    """
    policy_cap = _RecordingPolicyCap()
    _mod.set_grants_caps(policy_cap, None)
    ref = _StubToolSurfaceRef({"task_evaluate": _TASK_EVALUATE_INPUT_SCHEMA})
    _mod.set_grants_ref_resolver(lambda: ref)
    plugin = _mod.SecurityCheckPlugin(config={"enabled": True})

    result = await plugin.execute(
        _isolated_ctx([{"name": "task_evaluate", "args": {"task_id": "t-1"}}])
    )

    assert not result.state_updates.get("pre_decided_results"), "task_grant 分级放行（修复前此处 deny 拦截）"
    assert policy_cap.calls == [{"tool": "task_evaluate", "action": "auto_complete"}], (
        "分级查表键 = task_evaluate.auto_complete（策略表既有键）"
    )
    assert len(ref.schemas_calls) == 1, "schema 拉取恰一次（进程级缓存，派生前预热接线）"


@pytest.mark.asyncio
async def test_auto_mode_isolated_classify_receives_schema_default_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非旁路档路径（_authorize_tool_calls）：显式 auto 档隔离任务同样收到 default 动作位。"""
    monkeypatch.setattr(_mod, "_PERMISSION_MODES", {"s-auto": "auto"})
    policy_cap = _RecordingPolicyCap(overrides={
        "task_evaluate.auto_complete": {
            "verdict": "auto", "effect": "write", "scope": None,
            "policy_key": "task_evaluate.auto_complete", "reason": None,
        }
    })
    _mod.set_grants_caps(policy_cap, None)
    ref = _StubToolSurfaceRef({"task_evaluate": _TASK_EVALUATE_INPUT_SCHEMA})
    _mod.set_grants_ref_resolver(lambda: ref)
    plugin = _mod.SecurityCheckPlugin(config={"enabled": True, "rules": _MIN_RULES, "mode": "auto"})

    result = await plugin.execute(
        _isolated_ctx([{"name": "task_evaluate", "args": {"task_id": "t-2"}}], session_id="s-auto")
    )

    assert policy_cap.calls, "隔离豁免环境类门槛后进分级查表"
    assert policy_cap.calls[0]["action"] == "auto_complete", "派生自 schema default"
    assert not result.state_updates.get("pre_decided_results"), "auto 分级放行"


# ═══════════════════════════════════════════════════════════════
# 断言三：无动作参数工具空键路径不变 + 缓存命中零重复能力调用
# ═══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_no_action_param_tool_caches_and_single_capability_call() -> None:
    """file_read 形态（无 action/operation/op）：确认无 default 也缓存，重复派生只触发一次能力调用。"""
    ref = _StubToolSurfaceRef({"file_read": _FILE_READ_INPUT_SCHEMA})
    _mod.set_grants_ref_resolver(lambda: ref)
    plugin = _mod.SecurityCheckPlugin(config={"enabled": True, "rules": _MIN_RULES})

    # 未预热：peek 只读缓存，不得发起能力调用
    assert plugin._grants_action_key("file_read", {"path": "a.txt"}) == ""
    assert ref.schemas_calls == [], "同步派生面不得自行发起能力调用（只读预热缓存）"

    assert await approval_scope.get_grants_schema_action_default("file_read") == ""
    assert await approval_scope.get_grants_schema_action_default("file_read") == ""
    assert await approval_scope.get_grants_schema_action_default("file_read") == ""
    assert len(ref.schemas_calls) == 1, "「确认 schema 无 default」同样缓存，热路径不得重复拉取"
    assert plugin._grants_action_key("file_read", {"path": "a.txt"}) == "", "空键路径不变"


def test_command_tool_still_derives_execute_without_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """bash（command_in_container）：schema 无 default 时 execute 分支保持（层级次序锁定）。"""

    class _StubPolicyLoader:
        @staticmethod
        def resolve(_name: str) -> Any:
            return SimpleNamespace(execution="command_in_container")

    monkeypatch.setattr(_mod, "_policy_loader", _StubPolicyLoader())
    plugin = _mod.SecurityCheckPlugin(config={"enabled": True, "rules": _MIN_RULES})
    assert plugin._grants_action_key("bash", {"command": "ls"}) == "execute"


# ═══════════════════════════════════════════════════════════════
# 断言四：能力调用异常 → 回落空键不崩（inert），不缓存、可自愈
# ═══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_capability_error_falls_back_inert_no_cache_and_self_heals(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """tool-surface 拉取异常：空键回落、不缓存（恢复后自愈）、告警一次级别。"""
    ref = _StubToolSurfaceRef({}, raises=RuntimeError("tool-surface channel boom"))
    _mod.set_grants_ref_resolver(lambda: ref)
    plugin = _mod.SecurityCheckPlugin(config={"enabled": True, "rules": _MIN_RULES})

    with caplog.at_level(logging.WARNING, logger="approval_scope"):
        assert await approval_scope.get_grants_schema_action_default("task_evaluate") == ""
        assert await approval_scope.get_grants_schema_action_default("task_evaluate") == ""

    assert plugin._grants_action_key("task_evaluate", {}) == "", "传输异常回落空键（inert，不崩）"
    assert approval_scope._TOOL_SURFACE_ACTION_DEFAULTS.get("task_evaluate") is None, "传输类异常不缓存"
    assert len(ref.schemas_calls) == 2, "异常未缓存：重复派生仍真实尝试（自愈前提）"
    warnings = [r for r in caplog.records if "schema" in r.getMessage()]
    assert len(warnings) == 1, f"告警一次级别（防热路径刷屏），实际 {len(warnings)} 条"

    healthy = _StubToolSurfaceRef({"task_evaluate": _TASK_EVALUATE_INPUT_SCHEMA})
    _mod.set_grants_ref_resolver(lambda: healthy)
    assert await approval_scope.get_grants_schema_action_default("task_evaluate") == "auto_complete"
    assert plugin._grants_action_key("task_evaluate", {}) == "auto_complete", "恢复后自愈"


@pytest.mark.asyncio
async def test_ref_seam_absent_degrades_without_cache() -> None:
    """解析缝缺席（ref 为 None）：空键回落，不缓存（后注入的解析缝可生效）。"""
    plugin = _mod.SecurityCheckPlugin(config={"enabled": True, "rules": _MIN_RULES})
    assert await approval_scope.get_grants_schema_action_default("task_evaluate") == ""
    assert approval_scope._TOOL_SURFACE_ACTION_DEFAULTS.get("task_evaluate") is None
    assert plugin._grants_action_key("task_evaluate", {}) == ""


# ═══════════════════════════════════════════════════════════════
# schema 返回形态解析矩阵（内核 handle_tool_surface_schemas 实证形态 + 畸形防御）
# ═══════════════════════════════════════════════════════════════


class TestSchemaActionDefaultParsing:
    """``approval_scope._schema_action_default`` 形态分派。"""

    def _func_entry(self, name: str, parameters: Any) -> Any:
        return {"type": "function", "function": {"name": name, "parameters": parameters}}

    def test_real_task_evaluate_shape_yields_default(self) -> None:
        result = {"schemas": [self._func_entry("task_evaluate", _TASK_EVALUATE_INPUT_SCHEMA)]}
        assert approval_scope._schema_action_default(result, "task_evaluate") == "auto_complete"

    @pytest.mark.parametrize(
        "result",
        [
            None,
            "garbage",
            {},
            {"schemas": "not-a-list"},
            {"schemas": []},
            {"schemas": ["garbage-entry"]},
        ],
    )
    def test_malformed_result_yields_empty(self, result: Any) -> None:
        assert approval_scope._schema_action_default(result, "task_evaluate") == ""

    def test_name_mismatch_yields_empty(self) -> None:
        result = {"schemas": [self._func_entry("other_tool", _TASK_EVALUATE_INPUT_SCHEMA)]}
        assert approval_scope._schema_action_default(result, "task_evaluate") == ""

    @pytest.mark.parametrize(
        "parameters",
        [
            None,
            "not-a-dict",
            {"type": "object"},
            {"type": "object", "properties": "not-a-dict"},
        ],
    )
    def test_malformed_parameters_yield_empty(self, parameters: Any) -> None:
        result = {"schemas": [self._func_entry("task_evaluate", parameters)]}
        assert approval_scope._schema_action_default(result, "task_evaluate") == ""

    def test_non_string_default_ignored(self) -> None:
        parameters = {
            "type": "object",
            "properties": {"action": {"type": "string", "default": 123}},
        }
        result = {"schemas": [self._func_entry("task_evaluate", parameters)]}
        assert approval_scope._schema_action_default(result, "task_evaluate") == ""

    def test_operation_and_op_param_names_recognized(self) -> None:
        for param_name in ("operation", "op"):
            parameters = {
                "type": "object",
                "properties": {param_name: {"type": "string", "default": "write"}},
            }
            result = {"schemas": [self._func_entry("file_write", parameters)]}
            assert approval_scope._schema_action_default(result, "file_write") == "write"

    def test_action_takes_priority_over_other_param_defaults(self) -> None:
        parameters = {
            "type": "object",
            "properties": {
                "op": {"type": "string", "default": "from_op"},
                "action": {"type": "string", "default": "  from_action  "},
            },
        }
        result = {"schemas": [self._func_entry("multi", parameters)]}
        assert approval_scope._schema_action_default(result, "multi") == "from_action", (
            "首个非空字符串即用（action/operation/op 口径顺序），default strip"
        )
