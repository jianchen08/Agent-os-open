# @feature: FP-0.2.〇 管道引擎与插件执行模型 | @vision: V1 可进化 | @ci: python-coverage
"""agent_config_load RP 装载测试共用装配（rp_packs ↔ rp_wizard 单源）。

插件模块唯一名装载（mod 名参数化，按文件路径解析、不依赖 sys.path 状态——
user_packs_dir 路径剥离用例依赖此语义）、PluginContext 包装、卡/包写盘捷径与
卡 id 常量——两文件共享此装配；用例面（双根 pack 契约 / 向导增量并入）与
factory_root 夹具、_run 变体归各自文件（pytest 夹具按模块声明，同
_libs/mode_tests 约定）。共享件带 ``test_`` 前缀匹配 coverage omit、无
``Test*`` 类防误收集；裸名 import 依赖 pytest prepend 把本目录注入 sys.path。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

_DIR = Path(__file__).resolve().parent
_SHARED = _DIR.parents[0]  # plugins/shared/

for _d in [_DIR, _SHARED]:
    if str(_d) not in sys.path:
        sys.path.insert(0, str(_d))

from _libs.pipeline_base.plugin import PluginContext  # noqa: E402

_AGENT_ID = "mode_roleplay/card_rp"


def load_plugin_module(mod_name: str) -> Any:
    module_path = _DIR / "plugin.py"
    if mod_name in sys.modules:
        del sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, str(module_path))
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _ctx(state: dict[str, Any]) -> PluginContext:
    return PluginContext(state=dict(state), config={})


def _write_agent(base: Path, agent_yaml: str) -> None:
    """卡落 factory 配置根（模式命名空间路径形态，与出厂卡同构）。"""
    agents = base / "factory" / "agents" / "mode_roleplay"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / "card_rp.yaml").write_text(agent_yaml, encoding="utf-8")


def _write_builtin_pack(base: Path, pack_id: str, text: str) -> None:
    """包内 pack：经用户插件副本根 staged（find_mode_package_dir 命中位的包内 packs/）。"""
    pkg = base / "user-root" / "plugins" / "modes" / "mode_roleplay"
    (pkg / "packs").mkdir(parents=True, exist_ok=True)
    (pkg / "plugin.json").write_text("{}", encoding="utf-8")
    (pkg / "packs" / f"{pack_id}.yaml").write_text(text, encoding="utf-8")
