# @feature: FP-JUDGMENT 统一判断与验证体系 | @ci: python-coverage
"""C3 收尾探测接线回归：task_reminder 读本任务引用 AC 逐条查结论，门控完成收束。

AC 依据：FP-JUDGMENT AC-5「检测在任务收尾执行」（draft，判据经考证与签发快照
零变化）+ M-ENGINE AC-1「未过不得完成」（active，block）+ M-ENGINE AC-2
「判定记录可查」（active，block）。设计形态真值 FP-JUDGMENT design.md §3.4：
检查结果 = AC 进度清单投喂回 agent；全绿才完成；needs_human 挂起不合并；
无引用（旧任务形态）零行为变化。

接线点 = 三信号②（state/DB 完成证据）与次级证据（messages 评估通过信封）——
两条完成收束路都先过引用门，评估证据单独不再放行完成（M-ENGINE AC-1）。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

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


_mod = _load("task_reminder_ac_gate_test_mod", "task_reminder_impl.py")
TaskReminder = _mod.TaskReminder
_FP_KEY = _mod._RESULT_FP_KEY

from _libs.pipeline_base.plugin import PluginContext  # noqa: E402

_REF = {"doc": "docs/req/M-ENGINE/FP-X/FP-X.md", "ac_id": "AC-5"}


def _ctx(state: dict[str, Any]) -> PluginContext:
    return PluginContext(state=state, config={})


def _base_state(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "core_type": "llm_call",
        "iteration": 3,
        "task.id": "task-abc",
        "task.status": "running",
        "agent_level": "L2",
        "raw_tool_calls": [],
        "raw_result": "阶段性输出",
        "messages": [],
    }
    base.update(over)
    return base


def _state_with_refs(verdicts: list[dict[str, Any]] | None, **over: Any) -> dict[str, Any]:
    """带引用的任务 state：完成证据在飞键 + 引用面 + 可选结论集。"""
    return _base_state(
        **{
            "task_evaluation_completed": True,
            "task.acceptance_criteria": {"ac_refs": [_REF]},
            "evaluation.ac_verdicts": verdicts or [],
            **over,
        }
    )


def _pass(ac_id: str) -> dict[str, Any]:
    return {
        "ac_id": ac_id,
        "dimension": "维度",
        "verdict": "pass",
        "missing": [],
        "source": "review",
        "at": 1765300000.0,
    }


def _last_reminder_message(result: Any) -> str:
    updates = result.state_updates["messages"]
    assert isinstance(updates, dict), (
        f"messages 更新必须是 {{\"_ops\": […]}} 声明形态，实际: {type(updates).__name__}"
    )
    assert "_ops" in updates
    last = updates["_ops"][-1]
    assert last["op"] == "set"
    return last["msg"]["content"]


class TestSignalTwoAcGate:
    def test_all_pass_closes_completed(self) -> None:
        """引用 AC 全部 pass → 完成收束照常（评估证据 + 引用门双绿）。"""
        result = asyncio.run(
            TaskReminder().execute(
                _ctx(_state_with_refs([_pass("AC-5")])),
            )
        )
        assert result.state_updates.get("ended") is True
        assert result.state_updates.get("task.status") == "completed"
        assert result.state_updates.get("suspended") is not True

    def test_missing_verdict_blocks_completion_with_progress_reminder(self) -> None:
        """引用 AC 缺结论 → 不收束完成；AC 进度清单投喂回 agent（§3.4）。"""
        result = asyncio.run(
            TaskReminder().execute(_ctx(_state_with_refs([])))
        )
        updates = result.state_updates
        assert updates.get("ended") is not True
        assert "task.status" not in updates
        assert updates.get("evaluate_reminder_count") == 1
        message = _last_reminder_message(result)
        assert "AC-5" in message
        assert "无判定结论" in message

    def test_fail_verdict_blocks_with_missing_reason(self) -> None:
        """结论 fail → 不收束完成；进度清单带差什么。"""
        verdicts = [
            {"ac_id": "AC-5", "dimension": "维度", "verdict": "fail",
             "missing": ["载体缺位"], "source": "review", "at": 1765300000.0},
        ]
        result = asyncio.run(TaskReminder().execute(_ctx(_state_with_refs(verdicts))))
        assert result.state_updates.get("ended") is not True
        message = _last_reminder_message(result)
        assert "AC-5" in message
        assert "载体缺位" in message

    def test_needs_human_only_holds_without_merge(self) -> None:
        """引用 AC 剩余全部待人判 → 挂起不合并（suspended，不 ended 不完成）。"""
        verdicts = [
            {"ac_id": "AC-5", "dimension": "维度", "verdict": "needs_human",
             "missing": ["待人工判断"], "source": "review", "at": 1765300000.0},
        ]
        result = asyncio.run(TaskReminder().execute(_ctx(_state_with_refs(verdicts))))
        updates = result.state_updates
        assert updates.get("suspended") is True
        assert updates.get("ended") is not True
        assert "task.status" not in updates

    def test_db_completed_path_also_gated(self) -> None:
        """DB 权威终态 completed 的信号②路径同样过引用门（无结论不放行）。"""
        state = _state_with_refs(
            [],
            **{"task.status": "completed"},
        )
        result = asyncio.run(TaskReminder().execute(_ctx(state)))
        # state 投影 task.status=completed 本身构成信号②；引用门缺结论 → 不注入
        # 完成收束之外的旁路：不挂起（非 needs_human）、按阻断注入进度清单
        assert result.state_updates.get("suspended") is not True
        assert result.state_updates.get("ended") is not True
        assert "AC-5" in _last_reminder_message(result)


class TestBackwardCompat:
    def test_no_refs_completed_evidence_closes_unchanged(self) -> None:
        """无引用（旧任务形态）→ 完成收束零行为变化（兼容面）。"""
        result = asyncio.run(
            TaskReminder().execute(_ctx(_base_state(**{"task_evaluation_completed": True})))
        )
        assert result.state_updates.get("ended") is True
        assert result.state_updates.get("task.status") == "completed"

    def test_no_refs_normal_reminder_unchanged(self) -> None:
        """无引用且无完成证据 → 既有提醒级联零行为变化。"""
        result = asyncio.run(
            TaskReminder(config={"max_reminders": 3}).execute(_ctx(_base_state()))
        )
        assert result.state_updates.get("evaluate_reminder_count") == 1
        assert "AC" not in _last_reminder_message(result)[:200]


class TestSecondaryEvidenceGate:
    def test_messages_evidence_blocked_by_missing_verdicts(self) -> None:
        """次级证据收束路（messages 评估通过信封）同样过引用门。"""
        evidence = {
            "role": "tool",
            "tool_call_id": "call-1",
            "content": json.dumps(
                {"success": True, "metadata": {"result": "completed"}},
                ensure_ascii=False,
            ),
        }
        assistant = {
            "role": "assistant",
            "content": json.dumps(
                [{"type": "tool_use", "id": "call-1", "name": "task_evaluate", "input": {}}],
                ensure_ascii=False,
            ),
        }
        state = _state_with_refs(
            [],
            messages=[assistant, evidence],
            raw_result="",
        )
        result = asyncio.run(TaskReminder().execute(_ctx(state)))
        assert result.state_updates.get("ended") is not True
        assert "AC-5" in _last_reminder_message(result)

    def test_messages_evidence_all_pass_closes(self) -> None:
        """次级证据 + 引用全绿 → 收束照常。"""
        evidence = {
            "role": "tool",
            "tool_call_id": "call-1",
            "content": json.dumps(
                {"success": True, "metadata": {"result": "completed"}},
                ensure_ascii=False,
            ),
        }
        assistant = {
            "role": "assistant",
            "content": json.dumps(
                [{"type": "tool_use", "id": "call-1", "name": "task_evaluate", "input": {}}],
                ensure_ascii=False,
            ),
        }
        state = _state_with_refs(
            [_pass("AC-5")],
            messages=[assistant, evidence],
            raw_result="",
        )
        result = asyncio.run(TaskReminder().execute(_ctx(state)))
        assert result.state_updates.get("ended") is True


class TestSliceFeedDeclaration:
    def test_manifest_declares_probe_reads(self) -> None:
        """manifest state.reads 声明探测读面（切片投喂前提：未声明键读不到）。"""
        manifest = json.loads((_DIR / "plugin.json").read_text(encoding="utf-8"))
        reads = set((manifest.get("state") or {}).get("reads") or [])
        assert "task.acceptance_criteria" in reads
        assert "evaluation.ac_verdicts" in reads

    def test_probe_reads_visible_after_slice(self) -> None:
        """按 manifest 切片后探测读面可见（引用与结论都在切片里）。"""
        manifest = json.loads((_DIR / "plugin.json").read_text(encoding="utf-8"))
        reads = (manifest.get("state") or {}).get("reads") or []
        full = _state_with_refs([_pass("AC-5")])
        fed = {k: full[k] for k in reads if k in full}
        assert fed["task.acceptance_criteria"] == {"ac_refs": [_REF]}
        assert fed["evaluation.ac_verdicts"] == [_pass("AC-5")]
class TestAcBlockedRoundAccounting:
    def test_secondary_evidence_gated_without_signal_two(self) -> None:
        """无信号②证据（在飞键与 DB 终态皆缺席）→ 次级证据路的引用门拦下。"""
        evidence = {
            "role": "tool",
            "tool_call_id": "call-1",
            "content": json.dumps(
                {"success": True, "metadata": {"result": "completed"}},
                ensure_ascii=False,
            ),
        }
        assistant = {
            "role": "assistant",
            "tool_calls": [{"id": "call-1", "function": {"name": "task_evaluate"}}],
        }
        state = _base_state(
            **{
                "task.acceptance_criteria": {"ac_refs": [_REF]},
                "evaluation.ac_verdicts": [],
                "messages": [assistant, evidence],
            }
        )
        result = asyncio.run(TaskReminder().execute(_ctx(state)))
        assert result.state_updates.get("ended") is not True
        assert result.state_updates.get("evaluate_reminder_count") == 1
        assert "AC-5" in _last_reminder_message(result)

    def test_blocked_round_new_run_resets_budget_then_injects(self) -> None:
        """阻断轮遇恢复新 run：额度重置（run_renewed 记账）后照常注入。"""
        state = _state_with_refs(
            [],
            **{"run_id": "run-new", "evaluate_reminder_run": "run-old"},
        )
        result = asyncio.run(TaskReminder().execute(_ctx(state)))
        assert result.state_updates.get("evaluate_reminder_count") == 1
        assert result.state_updates.get("evaluate_reminder_run") == "run-new"
        assert "AC-5" in _last_reminder_message(result)

    def test_blocked_round_budget_exhausted_delegates_exhaustion(self) -> None:
        """阻断轮额度耗尽 → 走既有耗尽裁决（完成证据在场，终态不被改写 failed）。"""
        state = _state_with_refs(
            [],
            **{
                "evaluate_reminder_count": 3,
                "evaluate_reminder_run": "run-1",
                "run_id": "run-1",
            },
        )
        result = asyncio.run(TaskReminder(config={"max_reminders": 3}).execute(_ctx(state)))
        updates = result.state_updates
        # 完成证据在场：耗尽裁决不写 failed，收束交评估流程收尾
        assert "task.status" not in updates
        assert updates.get("ended") is True
