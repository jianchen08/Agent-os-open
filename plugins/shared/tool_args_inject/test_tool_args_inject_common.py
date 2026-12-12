# @feature: FP-0.2.〇 管道引擎 | @vision: V6 可即用 | @ci: python-coverage
"""tool_args_inject 注入测试共用装配（主契约 ↔ gaps 两文件单源）。

插件模块唯一名装载（单实例共享）、插件类/装配捷径、真实 state dict 构造、
PluginContext 包装、结果取件与 _do_work 执行捷径——两文件共享此装配；
用例面（注入契约 / 分支缺口补测）与 _INJECTED_KEYS、capability caller 夹具
归各自文件。共享件带 ``test_`` 前缀匹配 coverage omit、无 ``Test*`` 类防
误收集；裸名 import 依赖 pytest prepend 把本目录注入 sys.path。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

_PLUGIN_DIR = Path(__file__).resolve().parent
_SHARED_ROOT = _PLUGIN_DIR.parents[0]  # plugins/shared（pipeline 包）
for _p in (str(_SHARED_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_MOD_NAME = "tool_args_inject_plugin_common_test"


def _load_module() -> Any:
    if _MOD_NAME in sys.modules:
        return sys.modules[_MOD_NAME]
    spec = importlib.util.spec_from_file_location(_MOD_NAME, _PLUGIN_DIR / "plugin.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MOD_NAME] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[_MOD_NAME]
        raise
    return module


mod = _load_module()
ToolArgsInjectPlugin = mod.ToolArgsInjectPlugin


def _make_plugin(config: dict | None = None) -> Any:
    return ToolArgsInjectPlugin(config=config)


def _state(**overrides: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "core_type": "tool_execute",
        "raw_tool_calls": [{"name": "memory", "args": {}}],
        "session_id": "s-1",
        "user_id": "u-1",
        "task.id": "t-1",
        "pipeline_id": "t-1",
        "agent_level": "L2",
        "agent_config_id": "cfg-9",
        "workspace": "/ws/root",
        "isolation_level": "isolated",
        "project_root": "/pr/root",
    }
    state.update(overrides)
    return state


def _ctx(state: dict[str, Any]) -> Any:
    from _libs.pipeline_base.plugin import PluginContext

    return PluginContext(state=state)


def _calls(result: dict[str, Any]) -> list[dict[str, Any]]:
    return result["raw_tool_calls"]


async def _run(state: dict[str, Any], config: dict | None = None) -> dict[str, Any]:
    return await _make_plugin(config)._do_work(_ctx(state))
