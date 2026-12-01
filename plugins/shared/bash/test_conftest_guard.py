# @feature: FP-0.2.spill_guard bash 工具面 | @ci: plugins-coverage
"""conftest 裸名守卫自检：插桩车道与本目录测试同进程共跑的防串扰前提。

守卫契约（与 tests/tools/builtin/bash/conftest.py 同款惯例）：
- 指向 bash 目录之外的同名缓存（其它插件的 tool/process_manager 等）被逐出；
- bash 自己的模块保留（无条件逐出会让模块级绑定与再次 import 分裂成两个
  实例，isinstance 恒假——既有教训）。
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

_PLUGIN_DIR = Path(__file__).resolve().parent

pytestmark = pytest.mark.unit


def _load_conftest():
    """按路径装载本目录 conftest（pytest 对 conftest 不做常规 import）。"""
    spec = importlib.util.spec_from_file_location("_bash_dir_conftest_selftest", _PLUGIN_DIR / "conftest.py")
    assert spec is not None, "conftest.py 应可定位"
    assert spec.loader is not None, "conftest.py 应有可执行 loader"
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_guard_evicts_foreign_bare_module_and_keeps_bash_own() -> None:
    conftest = _load_conftest()

    import tool  # noqa: PLC0415 —— bash 自己的平铺模块（守卫须保留）

    assert conftest._is_bash_module(tool) is True, "bash 自己的模块被误判为外源"
    assert conftest._is_bash_module(object()) is False, "无 __file__ 的命名空间桩应判非 bash"

    foreign = types.ModuleType("tool")
    foreign.__file__ = str(_PLUGIN_DIR.parent / "task" / "tool.py")  # 别的插件的同名模块
    assert conftest._is_bash_module(foreign) is False

    original = sys.modules.get("tool")
    sys.modules["tool"] = foreign
    try:
        conftest._ensure_bash_on_path()
        assert sys.modules.get("tool") is not foreign, "指向其它插件目录的同名缓存未被逐出"
    finally:
        if original is not None:
            sys.modules["tool"] = original

    # 插入分支：sys.path[0] 被其它收集目录改写后，守卫必须把 bash 目录推回首位
    saved_head = sys.path[0]
    sys.path[0] = str(_PLUGIN_DIR.parent)
    try:
        conftest._ensure_bash_on_path()
        assert sys.path[0] == str(_PLUGIN_DIR), "bash 目录未回到 sys.path 首位"
    finally:
        sys.path[0] = saved_head
