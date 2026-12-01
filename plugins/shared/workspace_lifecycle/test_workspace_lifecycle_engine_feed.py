# @feature: FP-0.2.〇 任务执行驱动 | @vision: V3 可嵌入 | @ci: python-coverage
"""workspace_lifecycle 只经引擎投喂 state + 父行点查读本管道数据（零全量聚合）。

用户裁定（2026-11-25）：当前管道的数据只有一个合法读取路径就是内存；确需本管道
以外数据的插件直接拿管道 id 查 state 的相应端。本插件的本管道键（task.ws_meta /
ws_meta / lineage.parent_pipeline_id）全在 manifest state.reads 声明里、由引擎
切片投喂；唯一跨管道读取 = 父链工作空间解析补继承缺失时按
lineage.parent_pipeline_id 点查父行（pipeline-state.get，单 id 简写形）。

断言面：
- 本管道 id 的 get_task 只读投喂 state，零 capability 交互；
- 父 id 的 get_task 只认按坐标预取的父行缓存；execute / prepare_task_workspace
  入口恰好点查一次、键=父管道 id；无父 / 读面缺席 / 读取失败 → 零调用、按缺失降级；
- 全量聚合读取器（set_state_reader / refresh_state_rows / _state_rows_cache）已
  删除，server.py 与 plugin.py 源面无 "list" 聚合调用。
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
_SHARED_ROOT = _PLUGIN_DIR.parents[0]  # plugins/shared
if str(_SHARED_ROOT) not in sys.path:
    sys.path.insert(0, str(_SHARED_ROOT))

_MOD_NAME = "workspace_lifecycle_engine_feed_test"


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


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class RecordingStateCap:
    """pipeline-state capability 替身：只认 get 点查，被问 list 即判违规。"""

    def __init__(self, rows_by_id: dict[str, dict[str, Any]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.rows = rows_by_id or {}

    async def call(self, method: str, params: dict[str, Any], timeout: float | None = None) -> Any:
        self.calls.append((method, params))
        assert method == "get", f"只许点查 get，实际调用了 {method}（全量聚合=违规）"
        pid = params["pipeline_id"]
        row = self.rows.get(pid)
        return [row] if row is not None else []

    async def read_parent_row(self, parent_pipeline_id: str) -> Any:
        """与 server.py 注入形同签名：单 id 点查父行的三个键，取首行。"""
        rows = await self.call(
            "get",
            {
                "pipeline_id": parent_pipeline_id,
                "keys": ["task.ws_meta", "ws_meta", "lineage.parent_pipeline_id"],
            },
        )
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return rows[0]
        return None

    def get_calls(self) -> list[dict[str, Any]]:
        return [params for method, params in self.calls if method == "get"]


def _bind_reader(mod: ModuleType, cap: RecordingStateCap | None) -> None:
    if cap is None:
        mod.set_parent_row_reader(None)
    else:
        mod.set_parent_row_reader(cap.read_parent_row)


def _own_state(**over: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "pipeline_id": "sub0000000001",
        "task.id": "sub0000000001",
        "current_phase": "init",
    }
    state.update(over)
    return state


@pytest.fixture(autouse=True)
def _reset_contextvars() -> Any:
    yield
    mod = _load_module()
    mod._current_pipeline_state.set(None)
    mod._parent_row.set(None)
    mod.set_parent_row_reader(None)


class TestOwnPipelineReadsFedStateOnly:
    def test_own_id_lookup_makes_zero_capability_calls(self) -> None:
        mod = _load_module()
        cap = RecordingStateCap()
        _bind_reader(mod, cap)
        token = mod._current_pipeline_state.set(_own_state(**{"lineage.parent_pipeline_id": "root-9"}))
        try:
            task = mod._ExecutionContextTaskTree(mod.WorkspaceLifecyclePlugin({})).get_task("sub0000000001")
        finally:
            mod._current_pipeline_state.reset(token)

        assert task is not None
        assert task.parent_task_id == "root-9"
        assert cap.calls == [], "本管道 id 的 get_task 只读投喂 state，零 capability 交互"

    def test_own_ws_meta_prefers_task_domain(self, tmp_path: Path) -> None:
        mod = _load_module()
        _bind_reader(mod, RecordingStateCap())
        token = mod._current_pipeline_state.set(
            _own_state(
                **{
                    "task.ws_meta": {"mode": "worktree", "path": str(tmp_path / "wt")},
                    "ws_meta": {"mode": "plain", "path": str(tmp_path / "session")},
                }
            )
        )
        try:
            task = mod._ExecutionContextTaskTree(mod.WorkspaceLifecyclePlugin({})).get_task("sub0000000001")
        finally:
            mod._current_pipeline_state.reset(token)

        assert task is not None
        assert task.metadata["ws_meta"]["path"] == str(tmp_path / "wt"), "任务域优先，不越域"


class TestParentRowViaPointQuery:
    def test_execute_prefetches_parent_row_once_with_parent_id(self) -> None:
        mod = _load_module()
        parent_ws = {"mode": "plain", "path": "/ws/parent"}
        cap = RecordingStateCap({"root-9": {"pipeline_id": "root-9", "ws_meta": parent_ws}})
        _bind_reader(mod, cap)
        plugin = mod.WorkspaceLifecyclePlugin(config={})

        async def _fake_bootstrap(ctx: Any) -> Any:
            return mod.PluginResult()

        plugin._bootstrap = _fake_bootstrap  # type: ignore[method-assign]

        _run(plugin.execute(mod.PluginContext(state=_own_state(**{"lineage.parent_pipeline_id": "root-9"}), config={})))

        gets = cap.get_calls()
        assert len(gets) == 1, f"入口恰好点查一次：{gets}"
        assert gets[0]["pipeline_id"] == "root-9", "点查键 = lineage.parent_pipeline_id"
        assert set(gets[0]["keys"]) == {"task.ws_meta", "ws_meta", "lineage.parent_pipeline_id"}

    def test_parent_lookup_serves_the_prefetched_row(self) -> None:
        mod = _load_module()
        cap = RecordingStateCap(
            {"root-9": {"pipeline_id": "root-9", "task.ws_meta": {"mode": "shared", "path": "/ws/p"}}}
        )
        _bind_reader(mod, cap)
        token = mod._current_pipeline_state.set(_own_state(**{"lineage.parent_pipeline_id": "root-9"}))
        try:

            async def scenario() -> tuple[Any, Any]:
                # 预取与 get_task 须在同一 asyncio 上下文（ContextVar 随任务副本传播）
                await mod.prefetch_parent_row(_own_state(**{"lineage.parent_pipeline_id": "root-9"}))
                tree = mod._ExecutionContextTaskTree(mod.WorkspaceLifecyclePlugin({}))
                return tree.get_task("root-9"), tree.get_task("not-the-prefetched-id")

            parent, other = _run(scenario())
        finally:
            mod._current_pipeline_state.reset(token)

        assert parent is not None
        assert parent.metadata["ws_meta"] == {"mode": "shared", "path": "/ws/p"}
        assert parent.parent_task_id is None, "父行无 lineage 键 → 上溯为 None"
        assert other is None, "坐标不一致的 id 不认缓存（防串管道）"

    def test_no_parent_means_zero_calls_and_lookup_is_none(self) -> None:
        mod = _load_module()
        cap = RecordingStateCap()
        _bind_reader(mod, cap)
        plugin = mod.WorkspaceLifecyclePlugin(config={})

        async def _fake_bootstrap(ctx: Any) -> Any:
            return mod.PluginResult()

        plugin._bootstrap = _fake_bootstrap  # type: ignore[method-assign]

        _run(plugin.execute(mod.PluginContext(state=_own_state(), config={})))

        assert cap.calls == [], "无父管道零点查"
        token = mod._current_pipeline_state.set(_own_state())
        try:
            assert mod._ExecutionContextTaskTree(plugin).get_task("anything") is None
        finally:
            mod._current_pipeline_state.reset(token)

    def test_reader_absent_or_failing_degrades_to_none(self) -> None:
        mod = _load_module()
        _bind_reader(mod, None)
        state = _own_state(**{"lineage.parent_pipeline_id": "root-9"})

        _run(mod.prefetch_parent_row(state))
        assert mod._parent_row.get() is None, "读面缺席 → 缓存 None（缺失降级）"

        class _Broken:
            async def call(self, *_a: Any, **_k: Any) -> Any:
                raise RuntimeError("db busy")

        broken = _Broken()
        mod.set_parent_row_reader(broken.call)
        _run(mod.prefetch_parent_row(state))
        assert mod._parent_row.get() is None, "读取失败留痕后同样缺失降级，不崩插件步"

    def test_prepare_task_workspace_prefetches_like_execute(self) -> None:
        mod = _load_module()
        cap = RecordingStateCap({"root-prep": {"pipeline_id": "root-prep"}})
        _bind_reader(mod, cap)
        plugin = mod.WorkspaceLifecyclePlugin(config={})

        async def _fake_bootstrap(ctx: Any) -> Any:
            return mod.PluginResult()

        plugin._bootstrap = _fake_bootstrap  # type: ignore[method-assign]

        _run(
            plugin.prepare_task_workspace(
                pipeline_id="task-prep",
                state={"task.id": "task-prep", "lineage.parent_pipeline_id": "root-prep"},
                execution_context={},
            )
        )

        assert [g["pipeline_id"] for g in cap.get_calls()] == ["root-prep"]


class TestAggregationReaderIsGone:
    def test_module_has_no_aggregation_reader_left(self) -> None:
        mod = _load_module()
        assert not hasattr(mod, "set_state_reader"), "聚合读取器注入点必须已删除"
        assert not hasattr(mod, "refresh_state_rows"), "全量刷新入口必须已删除"
        assert not hasattr(mod, "_state_rows_cache"), "全量行快照必须已删除"

    def test_sources_contain_no_list_call(self) -> None:
        for name in ("plugin.py", "server.py"):
            source = (_PLUGIN_DIR / name).read_text(encoding="utf-8")
            assert '.call("list"' not in source, f"{name} 不得再调 pipeline-state.list"
            assert '"list"' not in source, f"{name} 不得出现聚合读方法名"

    def test_manifest_declares_the_fed_keys(self) -> None:
        import json

        manifest = json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        reads = set((manifest.get("state") or {}).get("reads") or [])
        for key in ("task.ws_meta", "ws_meta", "lineage.parent_pipeline_id"):
            assert key in reads, f"{key} 须在 state.reads 声明（切片投喂唯一来源）"
