# @feature: FP-0.2.二 内部模块 manifest（task_manage 0.2 服务接线，PL-3 读面点查） | @ci: python-coverage
"""PL-3 等价性——task_manage 读面（pipeline-state.list 聚合 vs pipeline-state.get 点查）。

同一份 state 行集合、同一组入参，分别经两种接线执行同一私有读面：

- 修前形态：只注入聚合读取器（``_state_reader``），点查读取器缺席；
- 修后形态：聚合 + 点查（``_state_point_reader``）双注入。

断言两边逐字段等价；点查给出权威结果的用例额外断言零聚合读（不触发全租户
list，也就不被聚合的单飞合并排队）。边界覆盖：目标行存在 / 不存在 / 存在
额外行 / 字段缺失 / 点查故障回落聚合 / 聚合与点查同时故障。
"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path
from typing import Any

import pytest

_HERE = Path(__file__).resolve().parent
_SHARED_ROOT = _HERE.parent
_TASKS_DIR = _SHARED_ROOT / "tasks"
for _d in (_SHARED_ROOT, _TASKS_DIR, _HERE):
    if str(_d) not in sys.path:
        sys.path.insert(0, str(_d))
# 裸名 `tool` 多插件同名：本目录必须优先于 tasks/ 的同名模块。
if sys.path[0] != str(_HERE):
    sys.path.remove(str(_HERE))
    sys.path.insert(0, str(_HERE))
# 收集期裸名槽位保护：其它测试可能已把别的插件 tool.py 驻留进 sys.modules。
sys.modules.pop("tool", None)

import tool as task_tool_mod  # noqa: E402
from tool import StateRowsReadError, TaskTool  # noqa: E402

pytestmark = pytest.mark.unit

_TARGET = "abc123def456"
_OTHER = "999999999999"


class _FakeKernel:
    """同库双读面：list 返回全部行（修前形态），get 按 id/keys 裁剪（点查形态）。"""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = [dict(r) for r in rows]
        self.list_calls = 0
        self.get_calls = 0
        self.fail_list = False
        self.fail_point = False

    async def list_rows(self) -> list[dict[str, Any]]:
        self.list_calls += 1
        if self.fail_list:
            raise RuntimeError("聚合读面故障")
        return [dict(r) for r in self.rows]

    async def point_rows(self, pipeline_ids: list[str], keys: list[str]) -> list[dict[str, Any]]:
        self.get_calls += 1
        if self.fail_point:
            raise RuntimeError("点查读面故障")
        out: list[dict[str, Any]] = []
        for pid in pipeline_ids:
            row = next(
                (r for r in self.rows if str(r.get("pipeline_id") or "") == pid),
                None,
            )
            if row is None:
                continue
            picked: dict[str, Any] = {"pipeline_id": pid}
            for key in keys:
                if key in row:
                    picked[key] = row[key]
            out.append(picked)
        return out


def _wire(monkeypatch: pytest.MonkeyPatch, kernel: _FakeKernel, *, point: bool) -> None:
    """接线：聚合读取器恒在；``point=False`` = 修前形态（无点查读取器）。"""
    monkeypatch.setattr(task_tool_mod, "_state_reader", kernel.list_rows)
    monkeypatch.setattr(task_tool_mod, "_state_point_reader", kernel.point_rows if point else None)
    monkeypatch.setattr(task_tool_mod, "_state_writer", None)


def _task_row(
    pid: str = _TARGET,
    *,
    drop: tuple[str, ...] = (),
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "pipeline_id": pid,
        "task.id": pid,
        "task.goal": f"目标-{pid}",
        "task.status": "running",
        "task.ended_at": None,
        "task.submitted_by": "user-1",
        "task.parent_project_id": "proj-1",
        "task.ws_meta": {"path": f"/ws/{pid}", "mode": "plain"},
        "workspace": f"/ws/{pid}",
        "raw_error": "",
        "thread_id": "thread-1",
        "lineage.origin_session_id": "sess-1",
        "lineage.parent_pipeline_id": "parent-1",
        "run_status": "running",
        "run_stop_reason": "",
        "run_ended_at": "",
    }
    row.update(overrides or {})
    for key in drop:
        row.pop(key, None)
    return row


def _model_snapshot(model: Any) -> dict[str, Any] | None:
    """TaskModel → 对比快照：排除构造期 now() 默认值（非 state 派生字段）。"""
    if model is None:
        return None
    data = dataclasses.asdict(model)
    data.pop("created_at", None)
    data.pop("updated_at", None)
    return data


class TestGetTaskFromState:
    """``_get_task_from_state``：单任务读面逐字段等价。"""

    async def _call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rows: list[dict[str, Any]],
        *,
        point: bool,
        task_id: str = _TARGET,
    ) -> tuple[Any, _FakeKernel]:
        kernel = _FakeKernel(rows)
        _wire(monkeypatch, kernel, point=point)
        return await TaskTool()._get_task_from_state(task_id), kernel

    async def test_existing_row_with_extra_rows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_task_row(_OTHER), _task_row(), _task_row("777777777777")]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert aggregate is not None
        assert _model_snapshot(point) == _model_snapshot(aggregate)
        assert kernel.list_calls == 0
        assert kernel.get_calls >= 1

    async def test_missing_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_task_row(_OTHER)]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert aggregate is None
        assert point is None
        assert kernel.list_calls == 0

    async def test_missing_fields(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [
            _task_row(
                drop=(
                    "task.goal",
                    "task.ended_at",
                    "workspace",
                    "task.ws_meta",
                    "raw_error",
                    "lineage.origin_session_id",
                    "thread_id",
                )
            )
        ]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert aggregate is not None
        assert _model_snapshot(point) == _model_snapshot(aggregate)
        assert kernel.list_calls == 0

    async def test_identity_anchor_in_lineage_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """无 task.id 但 lineage.* 非空：任务行判据与字段装载都须等价。"""
        rows = [_task_row(drop=("task.id",), overrides={"lineage.root": "true"})]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert aggregate is not None
        assert _model_snapshot(point) == _model_snapshot(aggregate)
        assert kernel.list_calls == 0

    async def test_point_failure_falls_back_to_aggregate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_task_row(), _task_row(_OTHER)]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        kernel = _FakeKernel(rows)
        _wire(monkeypatch, kernel, point=True)
        kernel.fail_point = True
        point = await TaskTool()._get_task_from_state(_TARGET)

        assert _model_snapshot(point) == _model_snapshot(aggregate)
        assert kernel.list_calls == 1

    async def test_both_faces_fail_raises_same_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_task_row()]
        kernel = _FakeKernel(rows)
        _wire(monkeypatch, kernel, point=False)
        kernel.fail_list = True
        with pytest.raises(StateRowsReadError):
            await TaskTool()._get_task_from_state(_TARGET)

        kernel = _FakeKernel(rows)
        _wire(monkeypatch, kernel, point=True)
        kernel.fail_list = True
        kernel.fail_point = True
        with pytest.raises(StateRowsReadError):
            await TaskTool()._get_task_from_state(_TARGET)


class TestTerminalSnapshot:
    """``_terminal_snapshot``：翻转前快照逐字段等价。"""

    async def _call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rows: list[dict[str, Any]],
        *,
        point: bool,
    ) -> tuple[tuple[dict[str, Any], str], _FakeKernel]:
        kernel = _FakeKernel(rows)
        _wire(monkeypatch, kernel, point=point)
        result = await TaskTool()._terminal_snapshot(_TARGET, "completed", extra_keys=("task.eval_summary",))
        return result, kernel

    async def test_existing_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [
            _task_row(
                overrides={
                    "task.ended_at": "2026-12-10T00:00:00Z",
                    "task.failure_class": "evaluation_failed",
                    "task.failure_reason": "验收未过",
                    "task.eval_summary": "summary",
                },
            )
        ]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate
        assert point[0]["task.ended_at"] == "2026-12-10T00:00:00Z"
        assert point[0]["task.failure_class"] == "evaluation_failed"
        assert point[0]["task.failure_reason"] == "验收未过"
        assert point[0]["task.eval_summary"] == "summary"
        assert point[1] == "parent-1"
        assert kernel.list_calls == 0

    async def test_missing_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_task_row(_OTHER)]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate
        assert point == ({"task.status": "completed"}, "")
        assert kernel.list_calls == 0

    async def test_missing_fields(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [
            _task_row(
                drop=(
                    "task.ended_at",
                    "task.failure_class",
                    "task.failure_reason",
                    "lineage.parent_pipeline_id",
                )
            )
        ]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate
        assert point[0]["task.ended_at"] is None
        assert point[1] == ""
        assert kernel.list_calls == 0

    async def test_point_failure_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_task_row()]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        kernel = _FakeKernel(rows)
        _wire(monkeypatch, kernel, point=True)
        kernel.fail_point = True
        point = await TaskTool()._terminal_snapshot(_TARGET, "completed", extra_keys=("task.eval_summary",))

        assert point == aggregate
        assert kernel.list_calls == 1


class TestAuthoritativeTaskStatus:
    """``_read_authoritative_task_status``：恢复守卫读面等价。"""

    async def _call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rows: list[dict[str, Any]],
        *,
        point: bool,
    ) -> tuple[str | None, _FakeKernel]:
        kernel = _FakeKernel(rows)
        _wire(monkeypatch, kernel, point=point)
        return await TaskTool()._read_authoritative_task_status(_TARGET), kernel

    async def test_existing_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_task_row(_OTHER), _task_row(overrides={"task.status": "completed"})]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate == "completed"
        assert kernel.list_calls == 0

    async def test_missing_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_task_row(_OTHER)]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate is None
        assert kernel.list_calls == 0

    async def test_missing_field(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_task_row(drop=("task.status",))]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate is None
        assert kernel.list_calls == 0

    async def test_point_failure_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_task_row()]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        kernel = _FakeKernel(rows)
        _wire(monkeypatch, kernel, point=True)
        kernel.fail_point = True
        point = await TaskTool()._read_authoritative_task_status(_TARGET)

        assert point == aggregate
        assert kernel.list_calls == 1


class TestResolveInputIds:
    """``_resolve_input_ids``：入参短 id 前缀解析等价（精确命中走点查免聚合）。"""

    async def _call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rows: list[dict[str, Any]],
        inputs: dict[str, Any],
        *,
        point: bool,
    ) -> tuple[str | None, dict[str, Any], _FakeKernel]:
        kernel = _FakeKernel(rows)
        _wire(monkeypatch, kernel, point=point)
        error = await TaskTool()._resolve_input_ids(inputs)
        return error, inputs, kernel

    async def test_exact_id_no_aggregate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_task_row(), _task_row(_OTHER)]
        inputs: dict[str, Any] = {"task_id": _TARGET}
        aggregate, _, _ = await self._call(monkeypatch, rows, dict(inputs), point=False)
        point, got, kernel = await self._call(monkeypatch, rows, dict(inputs), point=True)

        assert point is None
        assert got == inputs
        assert point == aggregate
        assert kernel.list_calls == 0
        assert kernel.get_calls >= 1

    async def test_short_prefix_falls_back_to_aggregate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        full = "abcdef123456"
        rows = [_task_row(full), _task_row(_OTHER)]
        inputs: dict[str, Any] = {"task_id": "abcdef"}
        aggregate, got_a, _ = await self._call(monkeypatch, rows, dict(inputs), point=False)
        point, got_p, kernel = await self._call(monkeypatch, rows, dict(inputs), point=True)

        assert point == aggregate is None
        assert got_p == got_a == {"task_id": full}
        assert kernel.list_calls == 1

    async def test_ambiguous_prefix_same_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_task_row("abcdef111111"), _task_row("abcdef222222")]
        inputs: dict[str, Any] = {"task_id": "abcdef"}
        aggregate, got_a, _ = await self._call(monkeypatch, rows, dict(inputs), point=False)
        point, got_p, kernel = await self._call(monkeypatch, rows, dict(inputs), point=True)

        assert point == aggregate is not None
        assert point is not None
        assert "匹配到多个任务" in point
        assert got_p == got_a == inputs
        assert kernel.list_calls == 1

    async def test_owned_container_id_prefix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [
            _task_row(_OTHER),
            {"pipeline_id": "chatrow", "task.owned.containerabc.title": "容器"},
        ]
        inputs: dict[str, Any] = {"task_id": "container"}
        aggregate, got_a, _ = await self._call(monkeypatch, rows, dict(inputs), point=False)
        point, got_p, kernel = await self._call(monkeypatch, rows, dict(inputs), point=True)

        assert point == aggregate is None
        assert got_p == got_a == {"task_id": "containerabc"}
        assert kernel.list_calls == 1

    async def test_task_ids_and_parent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        parent = "parent123456"
        rows = [_task_row(), _task_row(parent)]
        inputs: dict[str, Any] = {
            "task_ids": [_TARGET, "notexist"],
            "parent_task_id": parent,
        }
        aggregate, got_a, _ = await self._call(monkeypatch, rows, dict(inputs), point=False)
        point, got_p, kernel = await self._call(monkeypatch, rows, dict(inputs), point=True)

        assert point == aggregate is None
        assert got_p == got_a
        # "notexist" 不能精确命中 → 必须回落聚合做前缀判定
        assert kernel.list_calls == 1

    async def test_no_ids_skips_reads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_task_row()]
        aggregate, got_a, _ = await self._call(monkeypatch, rows, {}, point=False)
        point, got_p, kernel = await self._call(monkeypatch, rows, {}, point=True)

        assert point == aggregate is None
        assert got_p == got_a == {}
        assert kernel.list_calls == 0
        assert kernel.get_calls == 0

    async def test_point_failure_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_task_row(), _task_row(_OTHER)]
        inputs: dict[str, Any] = {"task_id": _TARGET}
        aggregate, got_a, _ = await self._call(monkeypatch, rows, dict(inputs), point=False)
        kernel = _FakeKernel(rows)
        _wire(monkeypatch, kernel, point=True)
        kernel.fail_point = True
        point = await TaskTool()._resolve_input_ids(dict(inputs))

        assert point == aggregate is None
        assert kernel.list_calls == 1
