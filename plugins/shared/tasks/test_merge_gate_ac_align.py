# @feature: FP-JUDGMENT 统一判断与验证体系 | @ci: python-coverage
"""C7 机制：合并门控与 C3 完成度探测对齐——引用 AC 未全绿不合并不完成。

AC 依据（签发 active）：M-ENGINE AC-1「状态与判定一致」——判定未通过时任务
状态不得为 completed（block）；FP-TASK AC-17「完成后合并」——worktree 产物在
评估通过后合并回源仓库（block）。不变量链（ADR 2026-09-04-merge-on-eval-pass-
invariant，active）：评估通过 → 合并 → 合并成功 → 才写 completed；C7 对齐 =
引用门（C3 判定面）上游叠加——AC 门不放行时合并门整链不启动（挂起不合并），
任何完成写入路径不得绕引用门。

三条完成写入路径全覆盖：task_evaluate_func 模块级补落链 / _complete_task 常态
完成 / FAILED 恢复完成。合并机制（git 子进程串）为外部依赖以替身注入（真实
git 行为归 tests/plugins/shared/test_worktree_merge.py，与 test_tool_extra 同
分工口径）。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.unit

_DIR = Path(__file__).resolve().parent
_SHARED = _DIR.parent
for _d in (_DIR, _SHARED):
    if str(_d) not in sys.path:
        sys.path.insert(0, str(_d))


def _load(name: str, filename: str) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _DIR / filename)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_mod = _load("task_merge_gate_ac_test_mod", "tool.py")
# 判定面装配注入（生产接线点 = server.py 的 tool_mod.set_verdict_plane）
_mod.set_verdict_plane(_load("task_merge_gate_verdict_plane", "verdict.py"))

sys.modules.pop("service", None)
from service import TaskService  # noqa: E402
from task_types import TaskStatus  # noqa: E402

_REF = {"doc": "docs/req/M-ENGINE/FP-X/FP-X.md", "ac_id": "AC-5"}


def _verdict(value: str, missing: list[str] | None = None) -> dict[str, Any]:
    return {
        "ac_id": "AC-5",
        "dimension": "维度",
        "verdict": value,
        "missing": missing or [],
        "source": "review",
        "at": 1765300000.0,
    }


def _state_row(task_id: str, verdicts: list[dict[str, Any]] | None) -> dict[str, Any]:
    """state 聚合行：AC 引用面 + 结论集 + plain 坐标（合并门 ws_meta 数据源）。"""
    row: dict[str, Any] = {
        "pipeline_id": task_id,
        "task.status": "evaluating",
        "task.ws_meta": {"mode": "plain", "path": "D:/ws/x"},
    }
    if verdicts is not None:
        row["task.acceptance_criteria"] = {"ac_refs": [_REF]}
        row["evaluation.ac_verdicts"] = verdicts
    return row


@pytest.fixture
def service(tmp_path: Path) -> TaskService:
    return TaskService(data_dir=str(tmp_path / "tasks"))


def _patch_merge(mod: Any, monkeypatch: Any, calls: list[tuple[str, dict]]) -> None:
    def _stub(task_id: str, ws_meta: dict[str, Any]) -> str | None:
        calls.append((str(task_id), dict(ws_meta or {})))
        return None

    monkeypatch.setattr(mod.worktree_merge, "merge_worktree_before_complete", _stub)


# ── task_evaluate_func 模块级补落链 ──


class TestEvaluateFuncAcGate:
    def _prepare(
        self,
        monkeypatch: Any,
        service: TaskService,
        task: Any,
        row: dict[str, Any],
    ) -> tuple[Any, AsyncMock, list]:
        import service_access

        task.status = TaskStatus.EVALUATING
        service._storage.save(task)
        holder = {"service": service}
        monkeypatch.setattr(service_access, "get_task_service", lambda: holder["service"])
        monkeypatch.setattr(_mod, "_state_reader", lambda: [row])
        state_writer = AsyncMock()
        monkeypatch.setattr(_mod, "_state_writer", state_writer)
        merge_calls: list = []
        _patch_merge(_mod, monkeypatch, merge_calls)
        return holder, state_writer, merge_calls

    @pytest.mark.asyncio
    async def test_all_pass_merges_and_completes(
        self, monkeypatch: Any, service: TaskService,
    ) -> None:
        """引用 AC 全绿 → 既有链照常：合并 → completed 落账 → 成功信封。"""
        task = await service.create_task(title="T", description="D")
        row = _state_row(task.id, [_verdict("pass")])
        holder, state_writer, merge_calls = self._prepare(monkeypatch, service, task, row)
        out = await _mod.task_evaluate_func({"action": "auto_complete", "task_id": task.id})
        assert out["success"] is True
        assert out["status"] == "completed"
        assert len(merge_calls) == 1
        assert state_writer.await_args is not None
        assert state_writer.await_args.args[1]["task.status"] == "completed"

    @pytest.mark.asyncio
    async def test_missing_verdict_blocks_merge_and_completion(
        self, monkeypatch: Any, service: TaskService,
    ) -> None:
        """引用 AC 缺结论 → 不合并、不写 completed（评估通过单独不再完成）。"""
        task = await service.create_task(title="T", description="D")
        row = _state_row(task.id, [])
        holder, state_writer, merge_calls = self._prepare(monkeypatch, service, task, row)
        out = await _mod.task_evaluate_func({"action": "auto_complete", "task_id": task.id})
        assert out["success"] is False
        assert out["error_code"] == "AC_GATE_BLOCKED"
        assert merge_calls == []
        assert state_writer.await_count == 0
        assert "AC-5" in out["error"]
        assert "无判定结论" in out["error"]

    @pytest.mark.asyncio
    async def test_needs_human_holds_merge_and_completion(
        self, monkeypatch: Any, service: TaskService,
    ) -> None:
        """引用 AC 剩余全待人判 → 挂起不合并（AC_GATE_HOLD，无 task_failed 语义）。"""
        task = await service.create_task(title="T", description="D")
        row = _state_row(task.id, [_verdict("needs_human", ["待人工判断"])])
        holder, state_writer, merge_calls = self._prepare(monkeypatch, service, task, row)
        out = await _mod.task_evaluate_func({"action": "auto_complete", "task_id": task.id})
        assert out["success"] is False
        assert out["error_code"] == "AC_GATE_HOLD"
        assert merge_calls == []
        assert state_writer.await_count == 0

    @pytest.mark.asyncio
    async def test_no_refs_existing_chain_untouched(
        self, monkeypatch: Any, service: TaskService,
    ) -> None:
        """无引用（旧任务形态）→ 合并门链零行为变化（兼容面）。"""
        task = await service.create_task(title="T", description="D")
        row = {
            "pipeline_id": task.id,
            "task.status": "evaluating",
            "task.ws_meta": {"mode": "plain", "path": "D:/ws/x"},
        }
        holder, state_writer, merge_calls = self._prepare(monkeypatch, service, task, row)
        out = await _mod.task_evaluate_func({"action": "auto_complete", "task_id": task.id})
        assert out["success"] is True
        assert len(merge_calls) == 1


# ── TaskEvaluateTool._complete_task（常态完成 / FAILED 恢复共用门）──


class TestCompleteTaskAcGate:
    async def _prepare(
        self,
        monkeypatch: Any,
        service: TaskService,
        task: Any,
        verdicts: list[dict[str, Any]] | None,
    ) -> tuple[AsyncMock, list]:
        monkeypatch.setattr(_mod.TaskEvaluateTool, "_get_task_service", lambda _self: service)
        row = _state_row(str(task.id), verdicts)
        monkeypatch.setattr(_mod, "_state_reader", lambda: [row])
        state_writer = AsyncMock()
        monkeypatch.setattr(_mod, "_state_writer", state_writer)
        merge_calls: list = []
        _patch_merge(_mod, monkeypatch, merge_calls)
        return state_writer, merge_calls

    def _eval_result(self, task_id: str) -> Any:
        from _eval_core import EvaluationResult, MetricResult

        r = EvaluationResult(
            task_id=task_id,
            results=[MetricResult(metric_id="m1", passed=True)],
            summary="",
        )
        r.compute_overall()
        return r

    @pytest.mark.asyncio
    async def test_missing_verdict_blocks_completion(
        self, monkeypatch: Any, service: TaskService,
    ) -> None:
        """常态完成路：引用 AC 缺结论 → AC_GATE_BLOCKED，不合并不落终态。"""
        task = await service.create_task(title="T", description="D")
        task.status = TaskStatus.EVALUATING
        service._storage.save(task)
        state_writer, merge_calls = await self._prepare(monkeypatch, service, task, [])
        out = await _mod.TaskEvaluateTool()._complete_task(
            service, task, self._eval_result(task.id),
        )
        assert out.success is False
        assert out.error_code == "AC_GATE_BLOCKED"
        assert out.metadata.get("task_failed") is not True
        assert merge_calls == []
        assert state_writer.await_count == 0

    @pytest.mark.asyncio
    async def test_needs_human_holds_completion(
        self, monkeypatch: Any, service: TaskService,
    ) -> None:
        """常态完成路：待人判 → AC_GATE_HOLD 挂起不合并。"""
        task = await service.create_task(title="T", description="D")
        task.status = TaskStatus.EVALUATING
        service._storage.save(task)
        state_writer, merge_calls = await self._prepare(
            monkeypatch, service, task, [_verdict("needs_human", ["待人工判断"])],
        )
        out = await _mod.TaskEvaluateTool()._complete_task(
            service, task, self._eval_result(task.id),
        )
        assert out.success is False
        assert out.error_code == "AC_GATE_HOLD"
        assert merge_calls == []

    @pytest.mark.asyncio
    async def test_all_pass_proceeds_merge_and_complete(
        self, monkeypatch: Any, service: TaskService,
    ) -> None:
        """常态完成路：引用全绿 → 既有链照常（合并 → completed → 成功信封）。"""
        task = await service.create_task(title="T", description="D")
        task.status = TaskStatus.EVALUATING
        service._storage.save(task)
        state_writer, merge_calls = await self._prepare(
            monkeypatch, service, task, [_verdict("pass")],
        )
        out = await _mod.TaskEvaluateTool()._complete_task(
            service, task, self._eval_result(task.id),
        )
        assert out.success is True
        assert out.metadata.get("result") == "completed"
        assert len(merge_calls) == 1
        assert state_writer.await_args is not None
        assert state_writer.await_args.args[1]["task.status"] == "completed"

    @pytest.mark.asyncio
    async def test_failed_recovery_also_gated(
        self, monkeypatch: Any, service: TaskService,
    ) -> None:
        """FAILED 恢复完成路同过引用门（缺结论 → 拦下，保持 failed 不恢复）。"""
        task = await service.create_task(title="T", description="D")
        task.status = TaskStatus.FAILED
        service._storage.save(task)
        state_writer, merge_calls = await self._prepare(monkeypatch, service, task, [])
        out = await _mod.TaskEvaluateTool()._complete_task(
            service, task, self._eval_result(task.id),
        )
        assert out.success is False
        assert out.error_code == "AC_GATE_BLOCKED"
        assert merge_calls == []
        # 不写任何终态（任务保持原 failed 落账，恢复链未启动）
        assert state_writer.await_count == 0

    @pytest.mark.asyncio
    async def test_already_completed_short_circuit_not_regated(
        self, monkeypatch: Any, service: TaskService,
    ) -> None:
        """已完成幂等短路不重开引用门（与完赛证据闸同口径——只在授予完成态的路径设门）。"""
        task = await service.create_task(title="T", description="D")
        task.status = TaskStatus.COMPLETED
        service._storage.save(task)
        row = _state_row(str(task.id), [])  # 引用缺结论，但短路路径不触达门
        monkeypatch.setattr(_mod.TaskEvaluateTool, "_get_task_service", lambda _self: service)
        monkeypatch.setattr(_mod, "_state_reader", lambda: [row])
        state_writer = AsyncMock()
        monkeypatch.setattr(_mod, "_state_writer", state_writer)
        merge_calls: list = []
        _patch_merge(_mod, monkeypatch, merge_calls)
        out = await _mod.TaskEvaluateTool()._complete_task(
            service, task, self._eval_result(task.id),
        )
        assert out.success is True
        assert merge_calls == []  # 短路：不合并不回写
        assert state_writer.await_count == 0
class TestAcGateReaderDegradation:
    """引用门数据源降级面：读面异常一律按无引用放行（门只在数据可信时执法）。"""

    @pytest.mark.asyncio
    async def test_async_reader_rows_awaited(
        self, monkeypatch: Any, service: TaskService,
    ) -> None:
        """异步读面（协程返回行集）→ 结论照常读得，引用全绿放行完成。"""
        task = await service.create_task(title="T", description="D")
        task.status = TaskStatus.EVALUATING
        service._storage.save(task)
        row = _state_row(task.id, [_verdict("pass")])

        async def _reader() -> list[dict[str, Any]]:
            return [row]

        await self._gate_complete(monkeypatch, service, task, _reader)

    @pytest.mark.asyncio
    async def test_reader_raise_degrades_to_no_gate(
        self, monkeypatch: Any, service: TaskService,
    ) -> None:
        """读面抛异常 → 按无引用降级（门平凡放行，不误拦完成链）。"""
        task = await service.create_task(title="T", description="D")
        task.status = TaskStatus.EVALUATING
        service._storage.save(task)

        def _boom() -> list[dict[str, Any]]:
            raise RuntimeError("state read down")

        await self._gate_complete(monkeypatch, service, task, _boom)

    @pytest.mark.asyncio
    async def test_non_list_rows_degrade_to_no_gate(
        self, monkeypatch: Any, service: TaskService,
    ) -> None:
        """读面返回非列表（形态漂移）→ 按无引用降级。"""
        task = await service.create_task(title="T", description="D")
        task.status = TaskStatus.EVALUATING
        service._storage.save(task)
        await self._gate_complete(monkeypatch, service, task, lambda: {"pipeline_id": task.id})

    async def _gate_complete(
        self,
        monkeypatch: Any,
        service: TaskService,
        task: Any,
        reader: Any,
    ) -> None:
        """公共装配：注入读面/写面/合并替身后断言完成链走通。"""
        import service_access

        monkeypatch.setattr(service_access, "get_task_service", lambda: service)
        monkeypatch.setattr(_mod, "_state_reader", reader)
        state_writer = AsyncMock()
        monkeypatch.setattr(_mod, "_state_writer", state_writer)
        merge_calls: list = []
        _patch_merge(_mod, monkeypatch, merge_calls)
        out = await _mod.task_evaluate_func({"action": "auto_complete", "task_id": task.id})
        assert out["success"] is True
        assert len(merge_calls) == 1
