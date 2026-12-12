# @feature: FP-T07 llm api | @ci: python-coverage
"""LLM 线材机器共享件——依赖边界测试。

共享件只许依赖 httpx、标准库与 agentos_plugin_sdk（两插件 venv 交集）：simurg /
pyyaml 等网关专属依赖一旦进共享件，llm_core 进程 import 即炸。判据扫源码件的全部
import（顶层与函数内），相对导入与标准库不计；检出面自带对照组（函数内 import、
网关专属依赖、跨插件 import 都须被报出）。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PACKAGE_DIR = Path(__file__).resolve().parent
#: 两插件 venv 交集内的第三方依赖。
_ALLOWED_THIRD_PARTY = frozenset({"httpx", "agentos_plugin_sdk"})


def external_imports(source: str) -> set[str]:
    """源码全部 import 的顶级模块名（相对导入与标准库除外）。"""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
    return names - set(sys.stdlib_module_names)


def _source_files() -> list[Path]:
    """源码件清单（test_*.py 不计：pytest 不在两插件 venv 交集内）。"""
    return sorted(p for p in _PACKAGE_DIR.rglob("*.py") if not p.name.startswith("test_"))


@pytest.mark.parametrize("path", _source_files(), ids=lambda p: p.relative_to(_PACKAGE_DIR).as_posix())
def test_shared_source_imports_stay_within_dependency_boundary(path: Path) -> None:
    """每个源码件的第三方 import 都落在交集内；依赖边界越界即红。本包自身名按包内引用放行。"""
    assert external_imports(path.read_text(encoding="utf-8")) <= _ALLOWED_THIRD_PARTY | {_PACKAGE_DIR.name}


def test_boundary_detector_reports_gateway_only_and_cross_plugin_imports() -> None:
    """检出面对照：放行面（交集内依赖 / 相对导入）不报；越界的网关专属依赖与跨插件 import 逐类都报。"""
    source = (
        "import httpx\n"
        "from agentos_plugin_sdk.stream_watchdog import StreamHardTimeout\n"
        "from .wire import WireTimeoutError\n"
        "def _load():\n"
        "    import simurg\n"
        "    from plugins.shared.llm.adapter import KeyPoolAdapter\n"
    )
    assert external_imports(source) == {"httpx", "agentos_plugin_sdk", "simurg", "plugins"}
