"""bash 插件目录测试的裸名模块守卫（与 tests/tools/builtin/bash/conftest.py 同款惯例）。

本目录测试用平铺 import（``from tool import BashTool``）。插桩车道
（plugins-coverage）与其它插件目录同进程共跑时，其它插件的同名裸模块
（tool/process_manager 等）可能已缓存进 sys.modules——不清会命中错误插件的
模块。本 conftest 在收集期把 bash 目录推到 sys.path[0]，并在每个测试前
逐出「指向 bash 目录之外」的同名缓存（bash 自己的模块保留，防模块双实例
让 isinstance 恒假——tests/tools/builtin/bash 的既有教训）。
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_BASH_DIR = _REPO_ROOT / "plugins" / "shared" / "bash"

# 收集期提升声明：bash 目录推到 sys.path[0]（平铺 `from tool import BashTool`
# 的解析不再受先行收集目录的 sys.path 残留影响）。
_PLUGIN_SOURCE_DIRS = [str(_BASH_DIR)]

# bash 插件目录下的平铺模块名（与其它插件可能同名，需在切换时清理缓存）
_AMBIGUOUS_MODULES = {
    "tool",
    "process_manager",
    "bash_types",
    "encoding",
    "input_handler",
    "log_compressor",
    "result_types",
    "progress_reporter",
    "run_abort_watch",
}


def _is_bash_module(mod: object) -> bool:
    """缓存的裸名模块是否解析到 bash 插件目录（无 ``__file__`` = 命名空间桩，非 bash）。"""
    f = getattr(mod, "__file__", None)
    return f is not None and Path(str(f)).resolve().is_relative_to(_BASH_DIR.resolve())


def _ensure_bash_on_path() -> None:
    d = str(_BASH_DIR)
    if not sys.path or sys.path[0] != d:
        sys.path.insert(0, d)
    for m in _AMBIGUOUS_MODULES:
        mod = sys.modules.get(m)
        # 仅逐出指向 bash 目录之外的缓存（其他插件的同名模块）——bash 自己的
        # 模块必须保留：无条件逐出会让测试文件的模块级绑定与函数内/被测代码
        # 的再次 import 分裂成两个模块实例，isinstance 恒 False。
        if mod is not None and not _is_bash_module(mod):
            sys.modules.pop(m, None)


_ensure_bash_on_path()


import pytest  # noqa: E402 —— 本文件是 sys.path 引导式 conftest：导入必须排在路径处置之后


@pytest.fixture(autouse=True)
def _bash_path_guard():
    """每个测试前确保 bash 插件目录在 sys.path[0] 并逐出裸名缓存。"""
    _ensure_bash_on_path()

# 验收基座夹具经 conftest 转介（pytest 夹具发现面）：本目录测试文件以形参
# 消费 rig，不在各自模块重复导入——重复导入会被 ruff F811 判成形参遮蔽
# 未用导入（测试文件的形参名必须与夹具名一致，无法改名绕开）。
from test_accept_log_identity_vf import rig  # noqa: F401,E402 —— 夹具转介（须在路径处置后导入）
