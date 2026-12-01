# @feature: FP-0.2.〇 管道引擎与插件执行模型 | @ci: python-coverage
"""stop_check `state.reads` 切片投喂回归（轮次预算锚 + 任务终态键）。

三处静默降级：
1. **轮次预算锚失效**（2026-11-12 修复）：`track.llm_usage` 未声明 → 切片后
   恒读不到 → 轮次锚退回引擎 `iteration`（拆分管道形态下该锚把预算隐式
   减半/失效），「按 LLM 调用计」的用户裁定（2026-10-17）在切片投喂下不存在。
2. **任务终态缓存读失效**（2026-11-12 修复）：`task_status`（恢复链 overlay
   写入的缓存键）未声明 → 切片后恒空 → 该键的终态判据失效。
3. **本管道任务终态读失效**（2026-11-25）：外部终态写入（task_evaluate 经
   pipeline-state.update 写 task.status）由内核在步边界并入运行中工作态，
   本插件只读引擎投喂的 state、不调任何聚合读面——`task.status` 未声明则
   切片后恒读不到，「任务终态当轮停止」在切片投喂下不存在。

本用例按 manifest 声明切片投喂（与生产 invoker 同形）断言行为成立。
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_DIR = Path(__file__).resolve().parent
_SHARED = _DIR.parents[0]  # plugins/shared/

for _d in (str(_DIR), str(_SHARED)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

from _libs.pipeline_base.plugin import PluginContext  # noqa: E402
from _libs.testing.state_slice import (  # noqa: E402
    manifest_reads,
    slice_feed,
    visible_keys,
)


def _load_plugin_module() -> Any:
    mod_name = "stop_check_state_reads_slice_test"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, _DIR / "plugin.py")
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_MOD = _load_plugin_module()
StopCheckPlugin = _MOD.StopCheckPlugin


MANIFEST_READS = manifest_reads(_DIR)


def _fed(state: dict[str, Any]) -> dict[str, Any]:
    return slice_feed(state, MANIFEST_READS)


def _run(state: dict[str, Any], **config: Any) -> dict[str, Any]:
    plugin = StopCheckPlugin(config)
    ctx = PluginContext(state=_fed(state), config=config)
    result = asyncio.run(plugin.execute(ctx))
    return dict(result.state_updates)


def _task_state(**overrides: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "pipeline_id": "p-1",
        "run_id": "run-1",
        "task.id": "p-1",
        "task.status": "running",
        "iteration": 0,
        "raw_tool_calls": [],
        "messages": [{"role": "user", "content": "做任务"}],
        "tool_results": [],
    }
    state.update(overrides)
    return state


class TestDeclaration:
    def test_slice_carried_keys_declared(self) -> None:
        declared = visible_keys(MANIFEST_READS)
        for key in ("track.llm_usage", "task_status"):
            assert key in declared, f"{key} 未在 state.reads 声明 → 切片后恒缺省"


class TestRoundBudgetAnchorUnderSliceFeed:
    """轮次预算锚：LLM 调用次数在场时按它判上限（用户裁定 2026-10-17）。"""

    def test_llm_usage_anchor_trips_budget_under_slice_feed(self) -> None:
        state = _task_state(**{"track.llm_usage": {"total_calls": 5}})

        updates = _run(state, max_iterations=4)

        assert updates.get("router.stop_reason") == "max_iterations"
        content = updates["messages"]["_ops"][0]["msg"]["content"]
        assert "按LLM 调用计" in content, f"轮次锚未取 LLM 调用次数：{content}"
        assert updates["task.status"] == "failed"

    def test_iteration_anchor_still_used_without_usage(self) -> None:
        """无用量管道回退迭代锚（切片修复不得改变旧形态语义）。"""
        updates = _run(_task_state(iteration=9), max_iterations=4)

        assert updates.get("router.stop_reason") == "max_iterations"
        content = updates["messages"]["_ops"][0]["msg"]["content"]
        assert "按迭代计" in content, content


class TestCachedTerminalStatusUnderSliceFeed:
    """任务终态缓存键：恢复链 overlay 写入的 `task_status` 必须可见。"""

    def test_cached_terminal_status_stops_pipeline_under_slice_feed(self) -> None:
        updates = _run(_task_state(task_status="completed"))

        assert updates.get("ended") is True
        assert updates.get("router.stop_reason") == "task_completed"

    def test_running_status_does_not_stop(self) -> None:
        updates = _run(_task_state(task_status="running"))

        assert "ended" not in updates


class TestOwnTaskStatusUnderSliceFeed:
    """本管道任务终态：外部写入并入工作态后，只经投喂切片里的 task.status 读。"""

    def test_task_status_declared_in_reads(self) -> None:
        # 插件不再读聚合面，终态的唯一读点就是投喂切片里的 task.status
        assert "task.status" in visible_keys(MANIFEST_READS)

    @pytest.mark.parametrize(
        ("status", "reason"),
        [("completed", "task_completed"), ("failed", "task_failed")],
    )
    def test_external_terminal_status_ends_same_round(self, status: str, reason: str) -> None:
        updates = _run(_task_state(**{"task.status": status}))

        assert updates.get("ended") is True, f"task.status={status} 应当轮收束"
        assert updates.get("router.stop_reason") == reason
        assert "task.status" not in updates, "终态分支不反写任务状态（裁决权归任务域）"

    @pytest.mark.parametrize("status", ["running", "pending", "stopped"])
    def test_non_terminal_status_does_not_end(self, status: str) -> None:
        updates = _run(_task_state(**{"task.status": status}))

        assert "ended" not in updates, f"task.status={status} 非终态，不得收束"
        assert updates.get("router.stop_reason", "") == ""

    def test_absent_task_status_does_not_end(self) -> None:
        state = _task_state()
        del state["task.status"]

        updates = _run(state)

        assert "ended" not in updates, "键缺席不得伪造终态"
