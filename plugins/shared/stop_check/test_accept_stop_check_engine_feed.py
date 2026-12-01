# @feature: FP-0.2.〇 管道引擎与插件执行模型 | @ci: python-coverage
"""独立验收（任务书 C）：stop_check 只读引擎投喂切片里的任务终态。

用户裁定（2026-11-25）：当前管道的数据唯一合法读取路径是内存——插件按
manifest `state.reads` 声明要什么字段，运行时引擎切片投喂；插件不自己读库。

断言面：
- 投喂切片里 task.status ∈ {completed, failed} → 当轮收束并署名，不反写
  task.status；
- 记录型替身下 capability 请求数与调用数恒为 0——替身被问 list 时会给出一行
  「已完成」的聚合行，插件若回退去读就会停：由「不停」的用例反证它没读；
- 投喂切片里没有 task.status → 不收束（键缺席 = 未终态的既有降级口径）；
- manifest 声明在位，引擎切片契约携带该键。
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
from _libs.testing.state_slice import manifest_reads, slice_feed, visible_keys  # noqa: E402

_PID = "task-accept-1"
_READS = manifest_reads(_DIR)

TerminalCase = tuple[str, str]


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None, f"Cannot load {path}"
    assert spec.loader is not None, f"Cannot load {path}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _stub_package(name: str) -> ModuleType:
    mod = ModuleType(name)
    mod.__path__ = []  # type: ignore[attr-defined]  # 标记为包：允许子模块 import
    return mod


class _LedgerHandle:
    """capability 句柄替身：每次调用记账；被问 list 时给出一行已完成的聚合行。"""

    def __init__(self, calls: list[str], namespace: str, row: dict[str, Any]) -> None:
        self._calls = calls
        self._namespace = namespace
        self._row = row

    async def call(
        self, method: str, params: dict[str, Any], timeout: float | None = None
    ) -> Any:
        self._calls.append(f"{self._namespace}.{method}")
        return [self._row] if method == "list" else None

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        self._calls.append(f"{self._namespace}.{method} (notify)")


class _LedgerPlugin:
    """server.py 顶层 AgentOSPlugin 的记录型替身。"""

    def __init__(self, aggregated_row: dict[str, Any]) -> None:
        self.load_hooks: list[Callable[[dict[str, Any]], Any]] = []
        self.tools: dict[str, Callable[..., Any]] = {}
        self.capability_requests: list[str] = []
        self.calls: list[str] = []
        self._row = aggregated_row

    def on_load(self, fn: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], Any]:
        self.load_hooks.append(fn)
        return fn

    def on_unload(self, fn: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], Any]:
        return fn

    def tool(
        self,
        name: str | None = None,
        schema: dict[str, Any] | None = None,
        description: str = "",
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
            assert name is not None, "tool 装饰器必须带 name"
            self.tools[name] = fn
            return fn

        return deco

    def get_config(self) -> dict[str, Any]:
        return {}

    def get_capability(self, name: str) -> _LedgerHandle:
        self.capability_requests.append(name)
        return _LedgerHandle(self.calls, name, self._row)

    def run(self) -> None:
        raise AssertionError("验收不启动 sidecar 主循环")


class _Loaded:
    """装载结果：替身、server 模块、插件实现模块。"""

    def __init__(self, sdk_plugin: _LedgerPlugin, server: Any, impl: Any) -> None:
        self.sdk = sdk_plugin
        self.server = server
        self.impl = impl


@pytest.fixture
def stop_check(monkeypatch: pytest.MonkeyPatch) -> _Loaded:
    """以桩 SDK 装载 server.py（聚合行替身：本管道 task.status=completed）。"""
    sdk = _stub_package("agentos_plugin_sdk")
    bootstrap = _stub_package("agentos_plugin_sdk.bootstrap")
    bootstrap.bootstrap_plugin = lambda _file: None  # type: ignore[attr-defined]
    ledger = _LedgerPlugin({"pipeline_id": _PID, "task.id": _PID, "task.status": "completed"})
    sdk.AgentOSPlugin = lambda _name: ledger  # type: ignore[attr-defined]
    pipeline_types = _stub_package("agentos_plugin_sdk.pipeline_types")
    pipeline_types.PluginContext = PluginContext  # type: ignore[attr-defined]
    pipeline_types.create_initial_state = lambda **state: dict(state)  # type: ignore[attr-defined]
    sdk.pipeline_types = pipeline_types  # type: ignore[attr-defined]
    sdk.bootstrap = bootstrap  # type: ignore[attr-defined]
    for mod in (sdk, bootstrap, pipeline_types):
        monkeypatch.setitem(sys.modules, mod.__name__, mod)
    # server.py 以裸名引用同目录实现：把裸名槽位指到本插件的 plugin.py
    impl = _load("plugin", _DIR / "plugin.py")
    monkeypatch.setitem(sys.modules, "plugin", impl)
    server = _load("stop_check_server_under_acceptance", _DIR / "server.py")
    return _Loaded(ledger, server, impl)


def _fed(**full_state: Any) -> dict[str, Any]:
    """一轮任务管道的完整工作态 → 按 manifest 声明切片（与引擎投喂同形）。

    不带计时锚、迭代数远低于上限：收束判定只由任务终态键决定，与时间无关。
    """
    full: dict[str, Any] = {
        "pipeline_id": _PID,
        "run_id": "run-accept-1",
        "task.id": _PID,
        "iteration": 2,
        "raw_tool_calls": [],
        "messages": [{"role": "user", "content": "把活干完"}],
        "tool_results": [],
    }
    full.update(full_state)
    return slice_feed(full, _READS)


def _round(loaded: _Loaded, fed: dict[str, Any]) -> dict[str, Any]:
    """装载后跑一轮 stop_check.execute，返回 state_updates。"""
    for hook in loaded.sdk.load_hooks:
        asyncio.run(hook({}))
    execute = loaded.sdk.tools["stop_check.execute"]
    result = asyncio.run(execute(state=fed))
    assert isinstance(result, dict), f"execute 返回形态异常: {result!r}"
    updates = result["state_updates"]
    assert isinstance(updates, dict), f"state_updates 形态异常: {updates!r}"
    return updates


def _assert_zero_capability_traffic(loaded: _Loaded) -> None:
    assert loaded.sdk.capability_requests == [], "不得请求任何 capability（含 pipeline-state）"
    assert loaded.sdk.calls == [], "不得发起任何 capability 调用"


def test_manifest_declares_task_status_and_engine_slice_carries_it() -> None:
    assert "task.status" in _READS, "state.reads 必须声明 task.status，引擎才会投喂该键"
    assert "task.status" in visible_keys(_READS)

    carried = slice_feed({"task.id": _PID, "task.status": "completed"}, _READS)
    assert carried["task.status"] == "completed"
    # 工作态里没有的键，切片里也没有（引擎切片缺键省略，不补默认值）
    assert "task.status" not in slice_feed({"task.id": _PID}, _READS)


@pytest.mark.parametrize(
    ("status", "reason"),
    [("completed", "task_completed"), ("failed", "task_failed")],
)
def test_fed_terminal_status_stops_the_round(
    stop_check: _Loaded, status: str, reason: str
) -> None:
    updates = _round(stop_check, _fed(**{"task.status": status}))

    assert updates.get("ended") is True, f"task.status={status} 必须当轮收束: {updates}"
    assert updates.get("router.stop_reason") == reason, updates
    assert "task.status" not in updates, "任务终态裁决权归任务域，本插件不反写"
    _assert_zero_capability_traffic(stop_check)


@pytest.mark.parametrize(
    ("status", "reason"),
    [("completed", "task_completed"), ("failed", "task_failed")],
)
def test_fed_terminal_via_task_status_key_stops_the_round(
    stop_check: _Loaded, status: str, reason: str
) -> None:
    fed = _fed(task_status=status)
    assert "task.status" not in fed, "本例只带 task_status 键"

    updates = _round(stop_check, fed)

    assert updates.get("ended") is True, updates
    assert updates.get("router.stop_reason") == reason, updates
    _assert_zero_capability_traffic(stop_check)


def test_missing_task_status_does_not_stop_and_never_reads_a_fallback(
    stop_check: _Loaded,
) -> None:
    fed = _fed()
    assert "task.status" not in fed
    assert "task_status" not in fed

    updates = _round(stop_check, fed)

    assert updates.get("ended") is not True, f"键缺席不得收束: {updates}"
    assert updates == {"router.stop_reason": ""}, "无触发轮只复位陈旧署名"
    # 替身若被问 list 会给出 completed 行；插件没停，说明它压根没读
    _assert_zero_capability_traffic(stop_check)


@pytest.mark.parametrize("status", ["running", "stopped", "pending", "evaluating", "paused", ""])
def test_non_terminal_status_does_not_stop(stop_check: _Loaded, status: str) -> None:
    updates = _round(stop_check, _fed(**{"task.status": status}))

    assert updates.get("ended") is not True, f"非终态 {status!r} 不得收束: {updates}"
    assert updates == {"router.stop_reason": ""}
    _assert_zero_capability_traffic(stop_check)


@pytest.mark.parametrize("non_string", [None, 1, True])
def test_non_string_status_does_not_stop(stop_check: _Loaded, non_string: Any) -> None:
    updates = _round(stop_check, _fed(**{"task.status": non_string}))

    assert updates.get("ended") is not True, updates
    _assert_zero_capability_traffic(stop_check)


def test_load_requests_no_capability_and_no_reader_remains(stop_check: _Loaded) -> None:
    for hook in stop_check.sdk.load_hooks:
        asyncio.run(hook({}))

    assert stop_check.sdk.capability_requests == [], "装载期不得请求任何 capability"
    assert stop_check.sdk.calls == []
    # 聚合读取器及其注入点已不存在
    assert not hasattr(stop_check.server, "_read_state_rows"), "聚合读取器必须已删除"
    assert not hasattr(stop_check.impl, "_state_reader")
    assert not hasattr(stop_check.impl, "set_state_reader")
    assert not hasattr(stop_check.impl, "get_state_reader")
