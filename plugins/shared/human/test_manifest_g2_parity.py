# @feature: FP-0.2.五 | @ci: python-coverage
"""manifest 声明 ↔ 实际注册 一致性守卫（G2 硬契约同款判定）。

背景实证（装机 r297，2026-11-24）：清单声明落后于实现——
interaction.create_choice 缺 category/memory_key、interaction.respond 仍是
旧契约（response_type/selected_option/answers/feedback）。内核 G2 复验一旦
执行即判定硬漂移，把这些条目降级为失败桩（调用被工具执行器拦截）：审批卡
创建与用户响应回传双双不可用；开机期 G2 因预热失败被跳过，漂移得以潜伏。
静态契约闸（check_tool_schema_contracts）对内联字典形态的 schema 不解析，
本漂移此前无任何门禁拦截。

契约：capabilities.tools ∪ capabilities.services 中每个显式声明了
input_schema 的条目，实现侧必须注册，且硬契约视图（递归剥掉
description/title）相等——与 kernel/crates/invoker/src/verify.rs 的
hard_contract_view / compare_tools 同款判定。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
_DESCRIPTIVE_KEYS = frozenset({"description", "title"})


def _hard_view(value: Any) -> Any:
    """递归剥离描述性键——硬契约视图（描述文本漂移不计）。"""
    if isinstance(value, dict):
        return {k: _hard_view(v) for k, v in value.items() if k not in _DESCRIPTIVE_KEYS}
    if isinstance(value, list):
        return [_hard_view(v) for v in value]
    return value


def _declared_schemas() -> dict[str, Any]:
    """清单声明面：tools ∪ services 的 name → input_schema（未声明为 None）。"""
    caps = json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))["capabilities"]
    return {c["name"]: c.get("input_schema") for c in [*caps.get("tools", []), *caps.get("services", [])]}


def _registered_schemas() -> dict[str, Any]:
    """实现面：server.py 装配期注册的 name → schema。"""
    name = "human_server_g2_parity"
    sys.modules.pop(name, None)
    if str(_PLUGIN_DIR.parent) not in sys.path:
        sys.path.insert(0, str(_PLUGIN_DIR.parent))
    spec = importlib.util.spec_from_file_location(name, _PLUGIN_DIR / "server.py")
    assert spec is not None, "cannot load human/server.py"
    assert spec.loader is not None, "cannot load human/server.py"
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return {n: getattr(td, "schema", None) for n, td in module.plugin._tools.items()}  # type: ignore[attr-defined]


def _hard_drift(declared: dict[str, Any], registered: dict[str, Any]) -> list[str]:
    """硬漂移清单（空 = 一致）：声明未注册 / 硬契约视图不等。"""
    out: list[str] = []
    for name, schema in declared.items():
        if name not in registered:
            out.append(f"{name}: 声明了但实现未注册")
        elif schema is not None and _hard_view(schema) != _hard_view(registered[name]):
            out.append(f"{name}: 清单声明与实际注册的参数结构不一致")
    return out


def test_declared_matches_registered() -> None:
    """契约：清单声明面与实现面硬契约一致（G2 复验通过，不降级失败桩）。"""
    drift = _hard_drift(_declared_schemas(), _registered_schemas())
    assert not drift, "G2 硬漂移（运行期复验会把相关工具降级为失败桩）：\n" + "\n".join(drift)


def test_description_only_difference_is_not_drift() -> None:
    """仅描述文本不同 = 软漂移，不判硬漂移。"""
    declared = {"t": {"type": "object", "properties": {"a": {"type": "string", "description": "清单文案"}}}}
    registered = {"t": {"type": "object", "properties": {"a": {"type": "string", "description": "实现文案"}}}}
    assert _hard_drift(declared, registered) == []


@pytest.mark.parametrize(
    ("case", "declared", "registered"),
    [
        (
            "实现多出参数",
            {"t": {"type": "object", "properties": {"a": {"type": "string"}}}},
            {"t": {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}}},
        ),
        (
            "required 不同",
            {"t": {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}},
            {"t": {"type": "object", "properties": {"a": {"type": "string"}}}},
        ),
        ("声明了但实现未注册", {"t": {"type": "object"}}, {}),
    ],
)
def test_structural_difference_is_drift(case: str, declared: dict[str, Any], registered: dict[str, Any]) -> None:
    """结构面差异（多参数 / required 不同 / 未注册）均判硬漂移。"""
    assert _hard_drift(declared, registered), case
