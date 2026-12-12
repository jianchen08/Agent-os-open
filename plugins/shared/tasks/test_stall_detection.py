"""task_reminder stall detection (progress-based stuck detection) tests.

Incident anchor (task 91c0e6883e46): sample 2ce2ccc5494d ran 11h25m looping
"restart kernel -> env wipe -> restart again" — always active, never progressing.
Verdict design (user ruling: judge by progress, not wall-clock):
- Window = one sampled iteration at the output stage (signal-1 branch: rounds
  that emitted tool calls). Iteration-anchored, NOT wall-clock: a 600s tool
  execution produces no window, so long silent work cannot be killed.
- Progress = action-signature change OR todo change. Action signature =
  raw_tool_calls normalized (tool names kept, args stripped of ISO datetimes /
  UUIDs / >=10-digit epochs). Narration text variation alone does NOT rescue a
  stall window — the 11h loop narrated differently every round while repeating
  the same action ("activity" is not "progress").
- N (default 6) consecutive no-progress windows -> stalled: task.status=failed
  + failure_class=task_stalled + explainable reason + task.stall_evidence
  (last action names, window count, iteration).
- Counter persists across run renewal (kernel restart -> resume loops stay
  catchable) and across nothing else resets it except real progress.
- Exemptions (never sampled): suspended rounds (waiting subtasks), system
  failure rounds, evaluation mode, session pipelines (no task.id), L1,
  completion rounds, no-completion-evidence-overwrite.
"""
# @feature: FP-0.2.〇 管道引擎 | @vision: V2 全能闭环 | @ci: python-coverage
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
_SHARED = _DIR.parents[0]
_TASKS_DIR = _SHARED / "tasks"

for _d in (_DIR, _SHARED, _TASKS_DIR):
    if str(_d) not in sys.path:
        sys.path.insert(0, str(_d))

from _libs.pipeline_base.plugin import PluginContext  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "task_reminder_plugin_stall_test", str(_DIR / "task_reminder_impl.py")
)
assert _spec is not None
assert _spec.loader is not None
_mod = importlib.util.module_from_spec(_spec)
sys.modules["task_reminder_plugin_stall_test"] = _mod
_spec.loader.exec_module(_mod)
TaskReminder = _mod.TaskReminder
normalize_action_fingerprint = _mod.normalize_action_fingerprint

STALL_COUNT_KEY = "stall_window_count"
STALL_SIG_KEY = "stall_last_signatures"
STALL_EVIDENCE_KEY = "task.stall_evidence"
STALL_LIMIT = 6


def _ctx(state: dict[str, Any]) -> PluginContext:
    return PluginContext(state=state, config={}, _services={})


def _base_state(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "core_type": "llm_call",
        "iteration": 3,
        "task.id": "task-abc",
        "task.status": "running",
        "agent_level": "L2",
        "raw_tool_calls": [],
        "raw_result": "",
        "messages": [],
    }
    base.update(over)
    return base


def _step(state: dict[str, Any], **over: Any):
    """One window: merge inputs engine-side, run reminder, merge updates back."""
    state.update(over)
    result = asyncio.run(TaskReminder().execute(_ctx(state)))
    state.update(result.state_updates)
    return result


def _tool(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """OpenAI tool-call envelope shape used by the real pipeline state."""
    return {"function": {"name": name, "arguments": args or {}}}


class TestSignatureNormalization:
    def test_timestamp_noise_collapses(self) -> None:
        # 11h incident shape: same action, args differ only by timestamps.
        a = normalize_action_fingerprint(
            [_tool("restart_kernel", {"at": "2026-11-20T03:14:15", "port": 9101})]
        )
        b = normalize_action_fingerprint(
            [_tool("restart_kernel", {"at": "2026-11-20T09:41:59", "port": 9101})]
        )
        assert a == b

    def test_uuid_and_epoch_noise_collapses(self) -> None:
        a = normalize_action_fingerprint(
            "run 3f2b9c8a-1d4e-4f6a-9b0c-1e2d3f4a5b6c epoch 1795034755123"
        )
        b = normalize_action_fingerprint(
            "run a1b2c3d4-e5f6-4a5b-8c9d-0e1f2a3b4c5d epoch 1795099999999"
        )
        assert a == b

    def test_different_actions_differ(self) -> None:
        a = normalize_action_fingerprint([_tool("restart_kernel")])
        b = normalize_action_fingerprint([_tool("read_file", {"path": "a.py"})])
        assert a != b

    def test_same_args_different_tool_differ(self) -> None:
        a = normalize_action_fingerprint([_tool("read_file", {"path": "x"})])
        b = normalize_action_fingerprint([_tool("write_file", {"path": "x"})])
        assert a != b

    def test_different_args_differ(self) -> None:
        a = normalize_action_fingerprint([_tool("read_file", {"path": "a.py"})])
        b = normalize_action_fingerprint([_tool("read_file", {"path": "b.py"})])
        assert a != b

    def test_short_numbers_kept_semantic(self) -> None:
        # Short numbers are semantic (pagination limit=10 vs 20): must NOT strip.
        a = normalize_action_fingerprint([_tool("read", {"limit": 10})])
        b = normalize_action_fingerprint([_tool("read", {"limit": 20})])
        assert a != b

    def test_absent_vs_present_differ(self) -> None:
        assert normalize_action_fingerprint(None) == normalize_action_fingerprint([])
        assert normalize_action_fingerprint(None) != normalize_action_fingerprint(
            [_tool("read_file")]
        )

    def test_todo_fingerprint_line_noise(self) -> None:
        # todo text: trailing whitespace/markup differences are not progress.
        todo = _mod._todo_fingerprint
        assert todo("- [x] a  \n- [ ] b") == todo("- [x] a\n- [ ] b")
        assert todo("- [x] a") != todo("- [x] a\n- [ ] b")


class TestStallVerdict:
    def test_incident_loop_hits_verdict_at_n(self) -> None:
        # The 11h form: same restart action every window (timestamp-only arg
        # noise), narration text varies each round — must NOT rescue it.
        state = _base_state(
            raw_tool_calls=[_tool("restart_kernel", {"at": "2026-11-20T00:00:00"})],
            raw_result="attempt 0: restarting kernel",
        )
        for i in range(STALL_LIMIT):
            result = _step(
                state,
                iteration=10 + i,
                raw_tool_calls=[
                    _tool("restart_kernel", {"at": f"2026-11-20T0{i}:00:00"})
                ],
                raw_result=f"attempt {i}: restarting kernel",
            )
            if i < STALL_LIMIT - 1:
                assert result.state_updates.get("ended") is not True, (
                    f"window {i} must not end (count={state.get(STALL_COUNT_KEY)})"
                )
        assert state.get("task.status") == "failed"
        assert state.get("task.failure_class") == "task_stalled"
        reason = str(state.get("task.failure_reason") or "")
        assert str(STALL_LIMIT) in reason, "reason must state the window count"
        assert "restart_kernel" in reason, "reason must name the repeated action"
        evidence = state.get(STALL_EVIDENCE_KEY)
        assert isinstance(evidence, dict)
        assert evidence
        assert evidence.get("consecutive_no_progress_windows") == STALL_LIMIT
        assert "restart_kernel" in json.dumps(evidence, ensure_ascii=False)
        assert result.state_updates.get("ended") is True
        assert result.state_updates.get("_has_new_llm_input") is False

    def test_no_verdict_below_limit(self) -> None:
        state = _base_state(
            raw_tool_calls=[_tool("restart_kernel", {"at": "2026-11-20T01:00:00"})],
            raw_result="restarting",
        )
        for i in range(STALL_LIMIT - 1):
            result = _step(state, iteration=50 + i)
        assert state.get("task.status") == "running"
        assert int(state.get(STALL_COUNT_KEY) or 0) == STALL_LIMIT - 1
        assert result.state_updates.get("ended") is not True

    def test_action_change_resets(self) -> None:
        state = _base_state(
            raw_tool_calls=[_tool("read_file", {"path": "a.py"})],
            raw_result="same narration",
        )
        for i in range(STALL_LIMIT - 1):
            _step(state, iteration=40 + i)
        state["raw_tool_calls"] = [_tool("read_file", {"path": "b.py"})]
        result = _step(state, iteration=40 + STALL_LIMIT)
        assert int(state.get(STALL_COUNT_KEY) or 0) == 0
        assert result.state_updates.get("ended") is not True

    def test_todo_change_resets(self) -> None:
        state = _base_state(
            raw_tool_calls=[_tool("check_status")],
            raw_result="same narration",
            **{"context.todo_text": "- [ ] watching build"},
        )
        for i in range(STALL_LIMIT - 1):
            _step(state, iteration=41 + i)
        state["context.todo_text"] = "- [x] watching build\n- [ ] next step"
        result = _step(state, iteration=41 + STALL_LIMIT)
        assert int(state.get(STALL_COUNT_KEY) or 0) == 0
        assert result.state_updates.get("ended") is not True

    def test_text_variation_alone_does_not_rescue(self) -> None:
        # Anti-noise core: narration grows every window, action+todo frozen ->
        # still stalls at N ("activity" is not "progress").
        state = _base_state(
            raw_tool_calls=[_tool("restart_kernel", {"at": "2026-11-20T00:00:00"})],
            raw_result="narration v0",
        )
        for i in range(STALL_LIMIT):
            _step(
                state,
                iteration=42 + i,
                raw_result=f"narration v{i} with different wording {i * 7}",
            )
        assert state.get("task.status") == "failed"
        assert state.get("task.failure_class") == "task_stalled"

    def test_progressing_task_never_flagged(self) -> None:
        # Legit long task: every window touches a different file.
        state = _base_state()
        for i in range(STALL_LIMIT * 3):
            result = _step(
                state,
                iteration=60 + i,
                raw_tool_calls=[_tool("edit_file", {"path": f"src/m{i}.py"})],
                raw_result=f"done module {i}",
            )
            assert result.state_updates.get("ended") is not True, (
                f"round {i} wrongly killed"
            )
        assert state.get("task.status") == "running"

    def test_windows_are_iteration_anchored(self) -> None:
        # Iteration 70 -> 700 (one 600s tool execution between): two sampled
        # windows counted as two, wall-clock sparsity has no acceleration effect.
        state = _base_state(
            raw_tool_calls=[_tool("run_tests", {"suite": "full"})],
            raw_result="running full tests",
        )
        _step(state, iteration=70)
        _step(state, iteration=700)
        assert int(state.get(STALL_COUNT_KEY) or 0) == 2
        assert state.get("task.status") == "running"

    def test_counter_persists_across_run_renewal(self) -> None:
        # Kernel restart -> resume: run_id change must NOT reset the counter
        # (otherwise restart loops can never reach the verdict).
        state = _base_state(
            run_id="run-1",
            raw_tool_calls=[_tool("restart_kernel", {"at": "2026-11-20T01:00:00"})],
            raw_result="restarting",
        )
        for i in range(STALL_LIMIT - 2):
            _step(state, iteration=80 + i)
        state["run_id"] = "run-2"
        _step(state, iteration=81)
        count = int(state.get(STALL_COUNT_KEY) or 0)
        assert count == STALL_LIMIT - 1, "run renewal must not reset stall counter"
        _step(state, iteration=82)
        assert state.get("task.status") == "failed"
        assert state.get("task.failure_class") == "task_stalled"

    def test_completed_evidence_not_overwritten(self) -> None:
        state = _base_state(task_evaluation_completed=True)
        for i in range(STALL_LIMIT):
            result = _step(
                state,
                iteration=90 + i,
                raw_tool_calls=[_tool("restart_kernel", {"at": f"2026-11-20T0{i}:00:00"})],
                raw_result="restarting",
            )
        assert state.get("task.status") != "failed"
        assert result.state_updates.get("ended") is True  # signal-2 closure, not stall


class TestExemptions:
    def test_suspended_round_not_sampled(self) -> None:
        # 需带文本：空文本轮在空回复分支早退，到不了挂起判定面（既有语义）。
        state = _base_state(
            raw_result="等待子任务回执",
            **{"task.subtasks_pending.child-1": 1795034755},
        )
        result = asyncio.run(TaskReminder().execute(_ctx(state)))
        assert result.state_updates.get("suspended") is True
        assert STALL_COUNT_KEY not in result.state_updates
        assert STALL_SIG_KEY not in result.state_updates

    def test_system_failure_round_not_sampled(self) -> None:
        state = _base_state(raw_result="same text")
        state["reminder_seen_result_fp"] = TaskReminder._result_fingerprint("same text")
        state["_plugin_error_stats"] = [
            {"plugin_id": "pipeline_llm_core", "message": "timeout"}
        ]
        result = asyncio.run(TaskReminder().execute(_ctx(state)))
        assert STALL_COUNT_KEY not in result.state_updates

    def test_evaluation_mode_not_sampled(self) -> None:
        state = _base_state(
            **{"evaluation.mode": "evaluator", "evaluation.metric_id": "m1"},
            raw_result="",
        )
        for i in range(STALL_LIMIT + 2):
            _step(
                state,
                iteration=100 + i,
                raw_tool_calls=[_tool("task_evaluate", {"metric_id": "m1"})],
            )
        assert STALL_COUNT_KEY not in state

    def test_session_pipeline_not_sampled(self) -> None:
        state = _base_state()
        state.pop("task.id")
        state.pop("task.status")
        for i in range(STALL_LIMIT + 2):
            _step(
                state,
                iteration=110 + i,
                raw_tool_calls=[_tool("bash", {"cmd": "ls"})],
                raw_result="looking around",
            )
        assert STALL_COUNT_KEY not in state
        assert state.get("task.status") is None

    def test_l1_scheduler_not_sampled(self) -> None:
        state = _base_state(agent_level="L1")
        for i in range(STALL_LIMIT + 2):
            _step(
                state,
                iteration=120 + i,
                raw_tool_calls=[_tool("task_submit", {"goal": f"g{i}"})],
                raw_result="dispatching",
            )
        assert STALL_COUNT_KEY not in state

    def test_completed_round_not_sampled(self) -> None:
        state = _base_state(**{"task.status": "completed"})
        result = asyncio.run(TaskReminder().execute(_ctx(state)))
        assert result.state_updates.get("ended") is True
        assert STALL_COUNT_KEY not in result.state_updates


class TestManifestDeclaration:
    def test_new_keys_declared(self) -> None:
        manifest = json.loads((_DIR / "plugin.json").read_text(encoding="utf-8"))
        reads = set(manifest["state"]["reads"])
        persistent = set(manifest["persistent_fields"])
        assert "context.todo_text" in reads
        assert STALL_COUNT_KEY in reads
        assert STALL_SIG_KEY in reads
        assert STALL_COUNT_KEY in persistent
        assert STALL_SIG_KEY in persistent
        assert STALL_EVIDENCE_KEY in persistent
