# @feature: FP-0.2.二 任务提交（task_submit / task_reminder 读面点查，PL-3） | @ci: python-coverage
"""PL-3 等价性——task_submit / task_reminder 读面（聚合 list vs 点查 get）。

同一份 state 行集合、同一组入参，分别经两种接线执行同一读面：

- 修前形态：只注入聚合读取器（``_state_reader``），点查读取器缺席；
- 修后形态：聚合 + 点查（``_state_point_reader``）双注入。

断言两边逐字段等价；点查给出权威结果的用例额外断言零聚合读（不触发全租户
list）。边界覆盖：目标行存在 / 不存在 / 存在额外行 / 字段缺失 / 点查故障
回落聚合 / 双读面故障。
"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import pytest

_HERE = Path(__file__).resolve().parent  # plugins/shared/tasks
_SHARED_ROOT = _HERE.parent
for _d in (_HERE, _SHARED_ROOT):
    if str(_d) not in sys.path:
        sys.path.insert(0, str(_d))

import acceptance as acceptance_mod  # noqa: E402
import submit_tool as submit_mod  # noqa: E402
import task_reminder_impl as reminder_mod  # noqa: E402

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


def _wire_submit(monkeypatch: pytest.MonkeyPatch, kernel: _FakeKernel, *, point: bool) -> None:
    monkeypatch.setattr(acceptance_mod, "_state_reader", kernel.list_rows)
    monkeypatch.setattr(acceptance_mod, "_state_point_reader", kernel.point_rows if point else None)


def _wire_reminder(monkeypatch: pytest.MonkeyPatch, kernel: _FakeKernel, *, point: bool) -> None:
    monkeypatch.setattr(reminder_mod, "_state_reader", kernel.list_rows)
    monkeypatch.setattr(reminder_mod, "_state_point_reader", kernel.point_rows if point else None)


def _row(
    pid: str = _TARGET,
    *,
    drop: tuple[str, ...] = (),
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "pipeline_id": pid,
        "task.id": pid,
        "task.status": "completed",
        "run_status": "completed",
        "task.ws_meta": {"path": "/ws/base", "mode": "plain"},
        "task.parent_project_id": "proj-1",
        "task.submitted_by_level": 1,
        "task.created_at": "2026-12-10T00:00:00Z",
        "task.execution_profile": "linux-bash",
    }
    row.update(overrides or {})
    for key in drop:
        row.pop(key, None)
    return row


class TestInheritCoordinate:
    """``_resolve_inherit_coordinate``：源任务单行读面等价。"""

    async def _call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rows: list[dict[str, Any]],
        *,
        point: bool,
        source_id: str = _TARGET,
    ) -> tuple[tuple[dict[str, Any] | None, Any], _FakeKernel]:
        kernel = _FakeKernel(rows)
        _wire_submit(monkeypatch, kernel, point=point)
        result = await submit_mod.TaskSubmitTool()._resolve_inherit_coordinate(source_id, None)
        return result, kernel

    async def test_existing_row_with_ws(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        rows = [
            _row(_OTHER),
            _row(overrides={"task.ws_meta": {"path": str(ws), "mode": "plain"}}),
        ]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate
        assert point[0] == {"path": str(ws), "mode": "plain"}
        assert point[1] is None
        assert kernel.list_calls == 0

    async def test_missing_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(_OTHER)]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert aggregate[0] is None
        assert point[0] is None
        assert point[1].error_code == aggregate[1].error_code == "INHERIT_SOURCE_NOT_FOUND"
        assert point[1].error == aggregate[1].error
        assert kernel.list_calls == 1  # 查无回落聚合（task.id 防御匹配面）

    async def test_live_source_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(overrides={"run_status": "running", "task.status": "running"})]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point[1].error_code == aggregate[1].error_code == "INHERIT_SOURCE_NOT_TERMINAL"
        assert point[1].error == aggregate[1].error
        assert kernel.list_calls == 0

    async def test_status_unknown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(drop=("run_status", "task.status"))]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point[1].error_code == aggregate[1].error_code == "INHERIT_SOURCE_STATUS_UNKNOWN"
        assert kernel.list_calls == 0

    async def test_missing_ws_meta(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(drop=("task.ws_meta",))]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point[1].error_code == aggregate[1].error_code == "INHERIT_SOURCE_NO_WS"
        assert kernel.list_calls == 0

    async def test_missing_field_inside_ws_meta(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(overrides={"task.ws_meta": {"mode": "plain"}})]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point[1].error_code == aggregate[1].error_code == "INHERIT_SOURCE_NO_WS"
        assert kernel.list_calls == 0

    async def test_point_failure_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row()]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        kernel = _FakeKernel(rows)
        _wire_submit(monkeypatch, kernel, point=True)
        kernel.fail_point = True
        point = await submit_mod.TaskSubmitTool()._resolve_inherit_coordinate(_TARGET, None)

        assert point[1].error_code == aggregate[1].error_code
        assert kernel.list_calls == 1

    async def test_both_faces_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        kernel = _FakeKernel([_row()])
        _wire_submit(monkeypatch, kernel, point=True)
        kernel.fail_list = True
        kernel.fail_point = True
        result = await submit_mod.TaskSubmitTool()._resolve_inherit_coordinate(_TARGET, None)

        assert result[1].error_code == "INHERIT_STATE_UNAVAILABLE"


class TestGateVerificationTier:
    """``_gate_verification_tier``：父任务 ``task.created_at`` 单键读面等价。"""

    async def _call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rows: list[dict[str, Any]],
        *,
        point: bool,
        workspace: Path,
    ) -> tuple[Any, list[Any], _FakeKernel]:
        seen: list[Any] = []
        monkeypatch.setattr(submit_mod, "is_review_verify_target", lambda _t: True)
        def _fake_tier(_ws: Any, *, created_at: Any = None) -> Any:
            seen.append(created_at)
            return types.SimpleNamespace(tier="T2", rule="", rationale="")

        monkeypatch.setattr(submit_mod, "resolve_task_tier", _fake_tier)
        monkeypatch.setattr(submit_mod, "gate_dispatch", lambda _t, _tier: None)
        kernel = _FakeKernel(rows)
        _wire_submit(monkeypatch, kernel, point=point)
        result = await submit_mod.TaskSubmitTool()._gate_verification_tier("parent-1", str(workspace), "code_reviewer")
        return result, seen, kernel

    async def test_existing_row(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        rows = [_row(_OTHER), _row("parent-1")]
        aggregate, seen_a, _ = await self._call(monkeypatch, rows, point=False, workspace=tmp_path)
        point, seen_p, kernel = await self._call(monkeypatch, rows, point=True, workspace=tmp_path)

        assert point is aggregate is None
        assert seen_p == seen_a == ["2026-12-10T00:00:00Z"]
        assert kernel.list_calls == 0

    async def test_missing_row(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        rows = [_row(_OTHER)]
        aggregate, seen_a, _ = await self._call(monkeypatch, rows, point=False, workspace=tmp_path)
        point, seen_p, kernel = await self._call(monkeypatch, rows, point=True, workspace=tmp_path)

        assert point is aggregate is None
        assert seen_p == seen_a == []
        assert kernel.list_calls == 0

    async def test_missing_field(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        rows = [_row("parent-1", drop=("task.created_at",))]
        aggregate, seen_a, _ = await self._call(monkeypatch, rows, point=False, workspace=tmp_path)
        point, seen_p, kernel = await self._call(monkeypatch, rows, point=True, workspace=tmp_path)

        assert point is aggregate is None
        assert seen_p == seen_a == []
        assert kernel.list_calls == 0

    async def test_point_failure_falls_back(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        rows = [_row("parent-1")]
        aggregate, seen_a, _ = await self._call(monkeypatch, rows, point=False, workspace=tmp_path)
        kernel = _FakeKernel(rows)
        _wire_submit(monkeypatch, kernel, point=True)
        kernel.fail_point = True
        seen: list[Any] = []
        monkeypatch.setattr(submit_mod, "is_review_verify_target", lambda _t: True)
        def _fake_tier(_ws: Any, *, created_at: Any = None) -> Any:
            seen.append(created_at)
            return types.SimpleNamespace(tier="T2", rule="", rationale="")

        monkeypatch.setattr(submit_mod, "resolve_task_tier", _fake_tier)
        monkeypatch.setattr(submit_mod, "gate_dispatch", lambda _t, _tier: None)
        point = await submit_mod.TaskSubmitTool()._gate_verification_tier("parent-1", str(tmp_path), "code_reviewer")

        assert point is aggregate is None
        assert seen == seen_a == ["2026-12-10T00:00:00Z"]
        assert kernel.list_calls == 1


class TestInheritedExecutionProfile:
    """``_inherited_execution_profile``：父任务 ``task.execution_profile`` 单键读面。"""

    async def _call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rows: list[dict[str, Any]],
        *,
        point: bool,
    ) -> tuple[str | None, _FakeKernel]:
        kernel = _FakeKernel(rows)
        _wire_submit(monkeypatch, kernel, point=point)
        result = await submit_mod.TaskSubmitTool()._inherited_execution_profile("parent-1", None)
        return result, kernel

    async def test_existing_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(_OTHER), _row("parent-1")]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate == "linux-bash"
        assert kernel.list_calls == 0

    async def test_missing_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(_OTHER)]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate is None
        assert kernel.list_calls == 1  # 查无回落聚合（task.id 防御匹配面）

    async def test_missing_field(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row("parent-1", drop=("task.execution_profile",))]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate is None
        assert kernel.list_calls == 0

    async def test_point_failure_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row("parent-1")]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        kernel = _FakeKernel(rows)
        _wire_submit(monkeypatch, kernel, point=True)
        kernel.fail_point = True
        point = await submit_mod.TaskSubmitTool()._inherited_execution_profile("parent-1", None)

        assert point == aggregate
        assert kernel.list_calls == 1


class TestCheckParentOwnership:
    """``_check_parent_ownership``：父任务 ``task.submitted_by_level`` 单键读面。"""

    async def _call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rows: list[dict[str, Any]],
        *,
        point: bool,
        level: int = 2,
    ) -> tuple[tuple[bool, str | None], _FakeKernel]:
        kernel = _FakeKernel(rows)
        _wire_submit(monkeypatch, kernel, point=point)
        result = await submit_mod.TaskSubmitTool()._check_parent_ownership(level, "parent-1")
        return result, kernel

    async def test_existing_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(_OTHER), _row("parent-1")]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate == (True, None)
        assert kernel.list_calls == 0

    async def test_missing_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(_OTHER)]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate == (False, "父任务不存在: parent-1")
        assert kernel.list_calls == 0

    async def test_missing_field(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row("parent-1", drop=("task.submitted_by_level",))]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate
        assert point[0] is False
        assert point[1] is not None
        assert "submitted_by_level=None" in point[1]
        assert kernel.list_calls == 0

    async def test_same_level_denied(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row("parent-1", overrides={"task.submitted_by_level": 2})]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate
        assert point[0] is False
        assert kernel.list_calls == 0

    async def test_unavailable_fail_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        kernel = _FakeKernel([_row("parent-1")])
        _wire_submit(monkeypatch, kernel, point=True)
        kernel.fail_list = True
        kernel.fail_point = True
        result = await submit_mod.TaskSubmitTool()._check_parent_ownership(2, "parent-1")

        assert result[0] is False
        assert "state 聚合不可读" in result[1]


class TestInheritProjectId:
    """``_inherit_project_id``：父任务 ``task.parent_project_id`` 单键读面。"""

    async def _call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rows: list[dict[str, Any]],
        *,
        point: bool,
    ) -> tuple[str, _FakeKernel]:
        kernel = _FakeKernel(rows)
        _wire_submit(monkeypatch, kernel, point=point)
        result = await submit_mod.TaskSubmitTool()._inherit_project_id("parent-1")
        return result, kernel

    async def test_existing_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(_OTHER), _row("parent-1")]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate == "proj-1"
        assert kernel.list_calls == 0

    async def test_missing_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(_OTHER)]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate == ""
        assert kernel.list_calls == 0

    async def test_missing_field(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row("parent-1", drop=("task.parent_project_id",))]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate == ""
        assert kernel.list_calls == 0

    async def test_point_failure_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row("parent-1")]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        kernel = _FakeKernel(rows)
        _wire_submit(monkeypatch, kernel, point=True)
        kernel.fail_point = True
        point = await submit_mod.TaskSubmitTool()._inherit_project_id("parent-1")

        assert point == aggregate
        assert kernel.list_calls == 1


class TestParentExistsInState:
    """``_parent_exists_in_state``：管道行点查 + 容器记账键聚合兜底。"""

    async def _call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rows: list[dict[str, Any]],
        *,
        point: bool,
    ) -> tuple[bool, _FakeKernel]:
        kernel = _FakeKernel(rows)
        _wire_submit(monkeypatch, kernel, point=point)
        result = await submit_mod.TaskSubmitTool()._parent_exists_in_state("parent-1")
        return result, kernel

    async def test_pipeline_row_found_by_point(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row("parent-1"), _row(_OTHER)]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate is True
        assert kernel.list_calls == 0
        assert kernel.get_calls >= 1

    async def test_container_owned_key_needs_aggregate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [{"pipeline_id": "chatrow", "task.owned.parent-1.title": "容器"}]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate is True
        assert kernel.list_calls == 1

    async def test_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(_OTHER)]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate is False
        assert kernel.list_calls == 1

    async def test_unavailable_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        kernel = _FakeKernel([_row("parent-1")])
        _wire_submit(monkeypatch, kernel, point=True)
        kernel.fail_list = True
        kernel.fail_point = True
        assert await submit_mod.TaskSubmitTool()._parent_exists_in_state("parent-1") is False


class TestCheckDependenciesExist:
    """``_check_dependencies_exist``：依赖集合点查 + 容器记账键聚合兜底。"""

    async def _call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rows: list[dict[str, Any]],
        deps: list[str],
        *,
        point: bool,
    ) -> tuple[list[str], _FakeKernel]:
        kernel = _FakeKernel(rows)
        _wire_submit(monkeypatch, kernel, point=point)
        result = await submit_mod.TaskSubmitTool()._check_dependencies_exist(list(deps))
        return result, kernel

    async def test_all_pipeline_rows_found_by_point(self, monkeypatch: pytest.MonkeyPatch) -> None:
        deps = [_TARGET, _OTHER]
        rows = [_row(_TARGET), _row(_OTHER), _row("333333333333")]
        aggregate, _ = await self._call(monkeypatch, rows, deps, point=False)
        point, kernel = await self._call(monkeypatch, rows, deps, point=True)

        assert point == aggregate == []
        assert kernel.list_calls == 0

    async def test_missing_dependency(self, monkeypatch: pytest.MonkeyPatch) -> None:
        deps = [_TARGET, "missing00000"]
        rows = [_row(_TARGET)]
        aggregate, _ = await self._call(monkeypatch, rows, deps, point=False)
        point, kernel = await self._call(monkeypatch, rows, deps, point=True)

        assert point == aggregate == ["missing00000"]
        assert kernel.list_calls == 1

    async def test_container_owned_dependency(self, monkeypatch: pytest.MonkeyPatch) -> None:
        deps = ["containerabc"]
        rows = [{"pipeline_id": "chatrow", "task.owned.containerabc.title": "容器"}]
        aggregate, _ = await self._call(monkeypatch, rows, deps, point=False)
        point, kernel = await self._call(monkeypatch, rows, deps, point=True)

        assert point == aggregate == ["containerabc"]
        assert kernel.list_calls == 1

    async def test_unavailable_fail_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        deps = [_TARGET]
        kernel = _FakeKernel([_row(_TARGET)])
        _wire_submit(monkeypatch, kernel, point=True)
        kernel.fail_list = True
        kernel.fail_point = True
        result = await submit_mod.TaskSubmitTool()._check_dependencies_exist(list(deps))

        assert result == deps


class TestResolveShortInputIds:
    """``_resolve_short_input_ids``：精确 id 免聚合，前缀/容器 id 回落聚合。"""

    async def _call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rows: list[dict[str, Any]],
        inputs: dict[str, Any],
        *,
        point: bool,
    ) -> tuple[dict[str, Any], _FakeKernel]:
        kernel = _FakeKernel(rows)
        _wire_submit(monkeypatch, kernel, point=point)
        await submit_mod.TaskSubmitTool()._resolve_short_input_ids(inputs)
        return inputs, kernel

    async def test_exact_ids_no_aggregate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(_TARGET), _row(_OTHER)]
        inputs: dict[str, Any] = {"parent_task_id": _TARGET, "dependencies": [_OTHER]}
        aggregate, _ = await self._call(monkeypatch, rows, dict(inputs), point=False)
        point, kernel = await self._call(monkeypatch, rows, dict(inputs), point=True)

        assert point == aggregate == inputs
        assert kernel.list_calls == 0

    async def test_short_prefix_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        full = "abcdef123456"
        rows = [_row(full)]
        inputs: dict[str, Any] = {"parent_task_id": "abcdef"}
        aggregate, _ = await self._call(monkeypatch, rows, dict(inputs), point=False)
        point, kernel = await self._call(monkeypatch, rows, dict(inputs), point=True)

        assert point == aggregate == {"parent_task_id": full}
        assert kernel.list_calls == 1

    async def test_ambiguous_prefix_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row("abcdef111111"), _row("abcdef222222")]
        inputs: dict[str, Any] = {"task_id": "abcdef"}
        aggregate, _ = await self._call(monkeypatch, rows, dict(inputs), point=False)
        point, kernel = await self._call(monkeypatch, rows, dict(inputs), point=True)

        assert point == aggregate == {"task_id": "abcdef"}
        assert kernel.list_calls == 1

    async def test_owned_container_prefix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [{"pipeline_id": "chatrow", "task.owned.containerabc.title": "容器"}]
        inputs: dict[str, Any] = {"task_id": "container"}
        aggregate, _ = await self._call(monkeypatch, rows, dict(inputs), point=False)
        point, kernel = await self._call(monkeypatch, rows, dict(inputs), point=True)

        assert point == aggregate == {"task_id": "containerabc"}
        assert kernel.list_calls == 1

    async def test_no_ids_skips_reads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(_TARGET)]
        aggregate, _ = await self._call(monkeypatch, rows, {}, point=False)
        point, kernel = await self._call(monkeypatch, rows, {}, point=True)

        assert point == aggregate == {}
        assert kernel.list_calls == 0
        assert kernel.get_calls == 0


class TestReminderDbTaskStatus:
    """``TaskReminder._db_task_status``：本管道 ``task.status`` 单键读面。"""

    async def _call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rows: list[dict[str, Any]],
        *,
        point: bool,
        task_id: str = _TARGET,
    ) -> tuple[str | None, _FakeKernel]:
        kernel = _FakeKernel(rows)
        _wire_reminder(monkeypatch, kernel, point=point)
        result = await reminder_mod.TaskReminder()._db_task_status(task_id)
        return result, kernel

    async def test_existing_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(_OTHER), _row(overrides={"task.status": "completed"})]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate == "completed"
        assert kernel.list_calls == 0
        assert kernel.get_calls >= 1

    async def test_missing_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(_OTHER)]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate is None
        assert kernel.list_calls == 0

    async def test_missing_field(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row(drop=("task.status",))]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        point, kernel = await self._call(monkeypatch, rows, point=True)

        assert point == aggregate is None
        assert kernel.list_calls == 0

    async def test_point_failure_falls_back_to_aggregate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [_row()]
        aggregate, _ = await self._call(monkeypatch, rows, point=False)
        kernel = _FakeKernel(rows)
        _wire_reminder(monkeypatch, kernel, point=True)
        kernel.fail_point = True
        point = await reminder_mod.TaskReminder()._db_task_status(_TARGET)

        assert point == aggregate == "completed"
        assert kernel.list_calls == 1

    async def test_both_faces_fail_degrades_to_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        kernel = _FakeKernel([_row()])
        _wire_reminder(monkeypatch, kernel, point=True)
        kernel.fail_list = True
        kernel.fail_point = True
        assert await reminder_mod.TaskReminder()._db_task_status(_TARGET) is None
