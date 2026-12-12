# @feature: FP-0.2.〇 管道引擎与插件执行模型(内核地基) | @ci: python-coverage
"""task_submit / task_evaluate 工具异步 handler 的阻塞下放回归锁。

机制（test_executor_nonblocking 同款行为级判据）：async handler 内的同步文件
I/O（isdir / is_file / exists / 加载器候选探测 / 文件面核对）必须经
asyncio.to_thread 下放线程池——用慢替身（sleep 0.3s+）模拟盘上慢 I/O，期间
事件循环心跳计数持续推进；同步直跑实现会把事件循环冻在 sleep 上，心跳只能
拿到 0~1 次。行为判据是「循环不被冻住」，不钉 to_thread 调用形态本身。
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import os
import pathlib
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_TE_DIR = Path(__file__).resolve().parent
_SHARED_DIR = _TE_DIR.parent
_SDK_DIR = _TE_DIR.parents[1] / "sdk" / "src"

for _d in (_SDK_DIR, _TE_DIR, _SHARED_DIR):
    if str(_d) not in sys.path:
        sys.path.insert(0, str(_d))


def _load(name: str, filename: str) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _TE_DIR / filename)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def submit_mod() -> Any:
    return _load("task_submit_nonblocking_test_mod", "submit_tool.py")


@pytest.fixture(scope="module")
def evaluate_mod() -> Any:
    return _load("task_evaluate_nonblocking_test_mod", "tool.py")


def _async_return(value: Any) -> Any:
    async def _inner(*args: Any, **kwargs: Any) -> Any:
        return value

    return _inner


async def _ticks_while(run: Any) -> tuple[Any, int]:
    """跑 run() 期间数事件循环心跳（20ms 一拍；慢 I/O 0.3s+ ⇒ ≥8 拍）。"""
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.02)
            ticks += 1

    task = asyncio.create_task(ticker())
    try:
        result = await run()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    return result, ticks


def _slow_replacement(result: Any) -> Any:
    """0.3s 后返回 result 的慢替身工厂（语义不变，只放大耗时）。"""

    def slow(*_args: Any, **_kwargs: Any) -> Any:
        time.sleep(0.3)
        return result

    return slow


# ── task_submit._resolve_project_binding（os.path.isdir 下放）─────────────


@pytest.mark.asyncio
async def test_project_binding_isdir_off_event_loop(
    submit_mod: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = "a1b2c3d4e5f6"
    project_dir = tmp_path / "proj"
    project_dir.mkdir()

    async def fake_project_service(method: str, args: dict[str, Any]) -> dict[str, Any]:
        assert method == "list_paths"
        return {"paths": {project_id: str(project_dir)}}

    # _project_service 归属 submit_project（submit_tool 拆分后的服务消费面模块）
    import submit_project  # noqa: PLC0415

    monkeypatch.setattr(submit_project, "_project_service", fake_project_service)
    monkeypatch.setattr(os.path, "isdir", _slow_replacement(True))

    tool = submit_mod.TaskSubmitTool()
    inputs: dict[str, Any] = {"project_id": project_id}
    (bound, fail), ticks = await _ticks_while(lambda: tool._resolve_project_binding(inputs, None, 1, ""))

    assert fail is None
    assert bound == project_id
    assert inputs["workspace"] == str(project_dir), "项目挂靠后 workspace 恒为项目文件夹"
    assert ticks >= 8, f"事件循环被项目路径核对阻塞（期间仅 {ticks} 次心跳）"


# ── task_submit._resolve_inherit_coordinate（Path.is_dir / .git exists 下放）──


@pytest.mark.asyncio
async def test_inherit_coordinate_checks_off_event_loop(
    submit_mod: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_id = "b1b2c3d4e5f6"
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".git").mkdir()
    ws_meta = {"path": str(ws), "mode": "worktree", "project_root": str(tmp_path)}

    async def point_rows(ids: list[str], keys: list[str]) -> list[dict[str, Any]]:
        return [{"task.id": source_id, "run_status": "completed", "task.ws_meta": dict(ws_meta)}]

    tool = submit_mod.TaskSubmitTool()
    monkeypatch.setattr(tool, "_read_state_rows_point", point_rows)
    monkeypatch.setattr(pathlib.Path, "is_dir", _slow_replacement(True))
    monkeypatch.setattr(pathlib.Path, "exists", _slow_replacement(True))

    (meta, fail), ticks = await _ticks_while(lambda: tool._resolve_inherit_coordinate(source_id, {}))

    assert fail is None
    assert meta == ws_meta, "坐标整份复制（worktree 源含 mode/project_root）"
    assert ticks >= 8, f"事件循环被继承坐标核对阻塞（期间仅 {ticks} 次心跳）"


# ── task_submit._gate_orchestration（加载器候选探测下放）─────────────────


@pytest.mark.asyncio
async def test_gate_orchestration_loader_off_event_loop(submit_mod: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    class _OrchestrationError(Exception):
        error_code = "ORCH_ERR"
        message = "boom"
        fields: dict[str, Any] = {}

    definition = SimpleNamespace(key="autonomous")
    stub = SimpleNamespace(
        discover_orchestrations=lambda: [],
        resolve_orchestration=lambda **_kw: definition,
        OrchestrationError=_OrchestrationError,
        load_step_required_inputs_async=_async_return({}),
        check_completeness=lambda *_args: [],
        derived_input_set=lambda *_args: set(),
    )

    monkeypatch.setattr(submit_mod, "_load_orchestration_module", _slow_replacement(stub))
    monkeypatch.setattr(submit_mod.TaskSubmitTool, "_get_agent_base_config", _async_return(({}, None)))

    tool = submit_mod.TaskSubmitTool()
    (key, fail), ticks = await _ticks_while(lambda: tool._gate_orchestration({}, "agent-1"))

    assert fail is None
    assert key == "autonomous"
    assert ticks >= 8, f"事件循环被编排模块加载阻塞（期间仅 {ticks} 次心跳）"


# ── task_evaluate._check_completion_evidence（isdir + 文件面核对下放）──────


@pytest.mark.asyncio
async def test_completion_evidence_checks_off_event_loop(
    evaluate_mod: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = SimpleNamespace(
        id="c1b2c3d4e5f6",
        metadata={"required_files": ["out.md"]},
        created_at="2026-12-11T00:00:00",
    )

    async def ws_meta(_task: Any) -> dict[str, Any]:
        return {"path": str(tmp_path), "mode": "plain"}

    tool = evaluate_mod.TaskEvaluateTool()
    monkeypatch.setattr(tool, "_read_task_ws_meta", ws_meta)
    monkeypatch.setattr(os.path, "isdir", _slow_replacement(True))
    monkeypatch.setattr(evaluate_mod, "_collect_required_files_violations", _slow_replacement([]))

    result, ticks = await _ticks_while(lambda: tool._check_completion_evidence(task))

    assert result is None, "非 git 仓降级放行（commit 面跳过）且文件面无违规"
    assert ticks >= 8, f"事件循环被完赛证据校验阻塞（期间仅 {ticks} 次心跳）"
