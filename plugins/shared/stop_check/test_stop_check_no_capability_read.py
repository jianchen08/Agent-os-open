# @feature: FP-0.2.〇 管道引擎与插件执行模型 | @ci: python-coverage
"""stop_check 不读任何 capability 读面（本管道 state 只经引擎切片投喂）。

用户裁定（2026-11-25）：当前管道的数据只有一个合法读取路径——内存，运行时
引擎按 manifest `state.reads` 把字段传给插件，插件不自己读库。此前本插件每轮
经 `pipeline-state.list` 做一次全库聚合来读自己那一行的 task.status，在单连接
存储上与其它管道排队（任务管道后处理中位上百秒的主因）。

本用例以桩 SDK 装载 server.py，记录整个生命周期里请求过的 capability 与每一次
capability 调用：装载与一轮任务管道执行都必须为零。
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_DIR = Path(__file__).resolve().parent
_SHARED = _DIR.parents[0]  # plugins/shared/

for _d in (str(_DIR), str(_SHARED)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

from _libs.pipeline_base.plugin import PluginContext  # noqa: E402
from _libs.testing.state_slice import manifest_reads, slice_feed  # noqa: E402


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None, f"Cannot load {path}"
    assert spec.loader is not None, f"Cannot load {path}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _stub_module(name: str) -> ModuleType:
    mod = ModuleType(name)
    mod.__path__ = []  # type: ignore[attr-defined]  # 标记为包：允许子模块 import
    return mod


class _RecordingHandle:
    """capability 句柄桩：任何调用都记账（读到即违规，由用例断言暴露）。"""

    def __init__(self, namespace: str, calls: list[str]) -> None:
        self._namespace = namespace
        self._calls = calls

    async def call(self, method: str, params: dict[str, Any], timeout: float | None = None) -> Any:
        self._calls.append(f"{self._namespace}.{method}")
        return None

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        self._calls.append(f"{self._namespace}.{method} (notify)")


class _StubPlugin:
    """server.py 顶层的 AgentOSPlugin 替身：记录 on_load 钩子、工具实现与
    capability 请求。"""

    def __init__(self, _name: str) -> None:
        self.load_hooks: list[Callable[[dict[str, Any]], Any]] = []
        self.tools: dict[str, Callable[..., Any]] = {}
        self.capability_requests: list[str] = []
        self.calls: list[str] = []

    def on_load(self, fn: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], Any]:
        self.load_hooks.append(fn)
        return fn

    def on_unload(self, fn: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], Any]:
        return fn

    def tool(
        self, name: str | None = None, schema: dict[str, Any] | None = None, description: str = ""
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
            assert name is not None, "tool 装饰器必须带 name"
            self.tools[name] = fn
            return fn

        return deco

    def get_config(self) -> dict[str, Any]:
        return {}

    def get_capability(self, name: str) -> _RecordingHandle:
        self.capability_requests.append(name)
        return _RecordingHandle(name, self.calls)

    def run(self) -> None:
        raise AssertionError("测试不启动 sidecar 主循环")


@pytest.fixture
def stop_check_server(monkeypatch: pytest.MonkeyPatch) -> Any:
    """以桩 SDK 装载 server.py，返回其顶层 AgentOSPlugin 替身。"""
    sdk = _stub_module("agentos_plugin_sdk")
    bootstrap = _stub_module("agentos_plugin_sdk.bootstrap")
    bootstrap.bootstrap_plugin = lambda _file: None  # type: ignore[attr-defined]
    sdk.AgentOSPlugin = _StubPlugin  # type: ignore[attr-defined]
    pipeline_types = _stub_module("agentos_plugin_sdk.pipeline_types")
    pipeline_types.PluginContext = PluginContext  # type: ignore[attr-defined]
    pipeline_types.create_initial_state = lambda **state: dict(state)  # type: ignore[attr-defined]
    sdk.pipeline_types = pipeline_types  # type: ignore[attr-defined]
    sdk.bootstrap = bootstrap  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "agentos_plugin_sdk", sdk)
    monkeypatch.setitem(sys.modules, "agentos_plugin_sdk.bootstrap", bootstrap)
    monkeypatch.setitem(sys.modules, "agentos_plugin_sdk.pipeline_types", pipeline_types)
    # server.py 以裸名 `from plugin import StopCheckPlugin` 引用同目录实现：
    # 显式把裸名槽位指到本插件的 plugin.py（同进程其它插件的同名模块不相关）。
    monkeypatch.setitem(sys.modules, "plugin", _load("plugin", _DIR / "plugin.py"))
    server = _load("stop_check_server_under_test", _DIR / "server.py")
    return server.plugin


def _task_round(**overrides: str) -> dict[str, Any]:
    """一轮任务管道的完整 state，按 manifest 声明切片投喂（与生产同形）。"""
    state: dict[str, Any] = {
        "pipeline_id": "p-1",
        "run_id": "run-1",
        "task.id": "p-1",
        "task.status": "running",
        "iteration": 3,
        "raw_tool_calls": [],
        "messages": [{"role": "user", "content": "做任务"}],
        "tool_results": [],
    }
    state.update(overrides)
    return slice_feed(state, manifest_reads(_DIR))


def test_load_requests_no_capability(stop_check_server: Any) -> None:
    for hook in stop_check_server.load_hooks:
        asyncio.run(hook({}))

    assert stop_check_server.capability_requests == [], (
        "装载期不得请求任何 capability（此前在此注入 pipeline-state 聚合读取器）"
    )


@pytest.mark.parametrize(
    ("status", "expect_ended"),
    [("running", False), ("completed", True), ("failed", True)],
)
def test_task_round_makes_no_capability_call(
    stop_check_server: Any, status: str, expect_ended: bool
) -> None:
    for hook in stop_check_server.load_hooks:
        asyncio.run(hook({}))
    execute = stop_check_server.tools["stop_check.execute"]

    result = asyncio.run(execute(state=_task_round(**{"task.status": status})))

    updates = result["state_updates"]
    assert (updates.get("ended") is True) is expect_ended, (
        f"task.status={status} 的收束判定走投喂切片: {updates}"
    )
    assert stop_check_server.capability_requests == [], "一轮执行不得请求任何 capability"
    assert stop_check_server.calls == [], "一轮执行不得发起任何 capability 调用（含 list）"
