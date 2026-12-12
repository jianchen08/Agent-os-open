# @feature: FP-0.2.〇 管道引擎与插件执行模型 | @vision: V3 可嵌入 | @ci: python-coverage
"""task_reminder 行为面测试——execute 主流程编排与静态解析器。

与 test_task_reminder_state.py（state 键契约）互补，本文件覆盖：

1. 任务状态推进（pending → running，幂等）；
2. 各跳过分支（core_type 非 llm_call / 有工具调用 / 无文本 / 会话模式）；
3. 评估模式 tool-only 计数与强制提醒（阈值 6、提醒上限、计数归零）；
4. 评估结论 JSON 检测 → end 信号；
5. task_evaluate 通过证据（result=completed）当轮收束补落终态；
6. 提醒耗尽 → failed 裁决（评估提醒耗尽 = 任务失败，事件通知上级；有评估证据则纯 end）；
7. 活跃子任务 task_service 回退（state 无标记时经服务查询，含枚举状态）；
8. executor/evaluator 两套提醒文案构建（验收标准两形态、打回原因）；
9. 静态解析器：_detect_evaluation_result_json / _has_successful_task_evaluate /
   _last_assistant_has_text。
"""
from __future__ import annotations

import enum
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_DIR = Path(__file__).resolve().parent
_SHARED = _DIR.parents[0]  # plugins/shared/
_TASKS_DIR = _SHARED / "tasks"  # 裸名 task_types（helper 回退枚举）解析前提（0.2 平铺位）

for _d in [_DIR, _SHARED, _TASKS_DIR]:
    if str(_d) not in sys.path:
        sys.path.insert(0, str(_d))

from _libs.pipeline_base.plugin import PluginContext  # noqa: E402

# 全车道共跑裸名 `plugin` 会被同目录/先收集目录的同名模块劫持——按显式
# 路径加载（与 test_task_reminder_state.py 同范式）。
_spec = importlib.util.spec_from_file_location(
    "task_reminder_plugin_behavior_test", str(_DIR / "task_reminder_impl.py")
)
assert _spec is not None and _spec.loader is not None
_mod = importlib.util.module_from_spec(_spec)
sys.modules["task_reminder_plugin_behavior_test"] = _mod
_spec.loader.exec_module(_mod)
TaskReminder = _mod.TaskReminder  # noqa: E402

_FP_KEY = _mod._RESULT_FP_KEY


def _appended_reminder(result: Any) -> dict[str, Any]:
    """提取提醒注入的消息本体（引擎契约：messages 更新只认 ops 声明形态）。

    finalize.rs 对全量数组零兼容（收到即 warn 丢弃）——提醒若以数组回传，
    计数与续跑标志照常生效而消息本体丢失，模型收到的是无新输入的空转重调
    （2026-11-13 装机 1af174 reminder_exhausted 实证）。缺 seq 的 set = append。
    """
    updates = result.state_updates["messages"]
    assert isinstance(updates, dict), (
        f"messages 更新必须是 {{\"_ops\": […]}} 声明形态，实际: {type(updates).__name__}"
    )
    assert "_ops" in updates, f"messages 更新缺 _ops 键，实际键: {sorted(updates)}"
    ops = updates["_ops"]
    assert ops, "提醒 _ops 不应为空"
    last = ops[-1]
    assert last["op"] == "set", "提醒 op 应为 set（缺 seq = append）"
    assert "seq" not in last, "append 形态不应携带 seq（seq 由引擎分配）"
    return last["msg"]


def _ctx(state: dict[str, Any], services: dict[str, Any] | None = None) -> PluginContext:
    return PluginContext(state=state, config={}, _services=services or {})


def _base_task_state(**over: Any) -> dict[str, Any]:
    """0.2 任务管道 state 基线（llm_call 轮 + 已注入 task.id）。"""
    base = {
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


class _SubTaskStatus(enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"


class TestStatusAdvance:
    def test_pending_advances_to_running(self) -> None:
        import asyncio

        state = _base_task_state(**{"task.status": "pending"})
        result = asyncio.run(TaskReminder().execute(_ctx(state)))
        assert result.state_updates == {
            "task.status": "running",
            _FP_KEY: TaskReminder._result_fingerprint(state.get("raw_result")),
        }

    def test_non_pending_status_not_overwritten(self) -> None:
        import asyncio

        # running 状态不再推进——落入后续流程（有文本+无评估证据 → 注入提醒）
        result = asyncio.run(TaskReminder(config={"max_reminders": 3}).execute(
                _ctx(_base_task_state(**{"task.status": "running"}))
            )
        )
        assert "task.status" not in result.state_updates
        assert result.state_updates["evaluate_reminder_count"] == 1


class TestSkipBranches:
    def test_core_type_leftover_does_not_skip(self) -> None:
        """core_type 已随管道静态化退役：遗留取值不再跳过评判（合并轮 LLM
        恒产出，评判轮判据 = 轮次内容本身）。"""
        import asyncio

        leftover = asyncio.run(
            TaskReminder().execute(_ctx(_base_task_state(core_type="tool_call")))
        )
        baseline = asyncio.run(TaskReminder().execute(_ctx(_base_task_state())))
        assert set(leftover.state_updates) - {_FP_KEY} == set(baseline.state_updates) - {_FP_KEY}

    def test_tool_calls_present_skipped(self) -> None:
        import asyncio

        result = asyncio.run(TaskReminder().execute(
                _ctx(_base_task_state(raw_tool_calls=[{"function": {"name": "bash"}}]))
            )
        )
        assert set(result.state_updates) - {_FP_KEY} == {
            _mod._STALL_COUNT_KEY,
            _mod._STALL_SIG_KEY,
        }  # 卡死窗口记账（任务活性判据 91c0e6883e46）；产出基线记账除外

    def test_no_text_no_tools_skipped(self) -> None:
        import asyncio

        result = asyncio.run(TaskReminder().execute(_ctx(_base_task_state(raw_result="")))
        )
        assert set(result.state_updates) - {_FP_KEY} == set()

    def test_conversation_mode_skipped(self) -> None:
        import asyncio

        result = asyncio.run(TaskReminder().execute(
                _ctx(_base_task_state(conversation_mode=True))
            )
        )
        assert set(result.state_updates) - {_FP_KEY} == set()

    def test_last_assistant_message_text_counts_as_text(self) -> None:
        """评估模式下 raw_result 为空但最后 assistant 有文本 → 不进仅工具计数。"""
        import asyncio

        plugin = TaskReminder(config={"max_reminders": 10})
        state = _base_task_state(
            **{"evaluation.metric_id": "semantic_check"},
            raw_result="",
            raw_tool_calls=[{"function": {"name": "file_read"}}],
            messages=[
                {"role": "assistant", "content": "带结论文本", "tool_calls": []},
            ],
        )
        result = asyncio.run(plugin.execute(_ctx(state)))
        # 有文本 → 不计 eval_tool_only_count；随后 has_tool_calls 跳过
        assert set(result.state_updates) - {_FP_KEY} == set()


class TestActiveChildrenServiceFallback:
    def _state(self) -> dict[str, Any]:
        return _base_task_state(messages=[])

    def test_active_subtask_via_service_suspends_to_wait(self) -> None:
        """活跃子任务在场 + 纯文本轮 = 等待行为：挂起等子任务终态唤醒。

        不挂起的后果：D2 路由（任务管道纯文本轮回 llm_call）把等待文本
        轮回 LLM 空转（2026-10-30 装机任务实证，每轮全量上下文复读烧 token）。
        """
        import asyncio

        svc = SimpleNamespace(
            list_subtasks=lambda tid: [SimpleNamespace(id="st-1", status=_SubTaskStatus.RUNNING)]
        )
        result = asyncio.run(TaskReminder().execute(_ctx(self._state(), services={"task_service": svc}))
        )
        assert result.state_updates.get("suspended") is True
        assert result.state_updates.get("_has_new_llm_input") is False
        # 不注入提醒、不耗配额、不收束
        assert "messages" not in result.state_updates
        assert "evaluate_reminder_count" not in result.state_updates
        assert "ended" not in result.state_updates

    def test_completed_subtasks_do_not_block(self) -> None:
        import asyncio

        svc = SimpleNamespace(
            list_subtasks=lambda tid: [SimpleNamespace(id="st-2", status=_SubTaskStatus.COMPLETED)]
        )
        result = asyncio.run(TaskReminder(config={"max_reminders": 3}).execute(
                _ctx(self._state(), services={"task_service": svc})
            )
        )
        assert result.state_updates.get("evaluate_reminder_count") == 1

    def test_string_status_also_recognized(self) -> None:
        import asyncio

        svc = SimpleNamespace(
            list_subtasks=lambda tid: [SimpleNamespace(id="st-3", status="pending")]
        )
        result = asyncio.run(TaskReminder().execute(_ctx(self._state(), services={"task_service": svc}))
        )
        assert result.state_updates.get("suspended") is True

    def test_no_service_no_import_path_returns_false(self) -> None:
        """服务未注册且进程内导入不可达 → 视为无活跃子任务，不抛。"""
        import asyncio

        result = asyncio.run(TaskReminder(config={"max_reminders": 3}).execute(_ctx(self._state()))
        )
        assert result.state_updates.get("evaluate_reminder_count") == 1


class TestEvaluationModeToolOnly:
    def _eval_state(self, **over: Any) -> dict[str, Any]:
        base = _base_task_state(
            **{"evaluation.metric_id": "semantic_check"},
            raw_result="",
            raw_tool_calls=[{"function": {"name": "bash"}}],
            messages=[],
        )
        base.update(over)
        return base

    def test_below_threshold_counts_only(self) -> None:
        import asyncio

        plugin = TaskReminder(config={"max_reminders": 10})
        result = asyncio.run(plugin.execute(_ctx(self._eval_state(eval_tool_only_count=2)))
        )
        assert result.state_updates == {"eval_tool_only_count": 3, "evaluate_reminder_run": "", _FP_KEY: _mod.TaskReminder._result_fingerprint("")}
        assert "ended" not in result.state_updates and "suspended" not in result.state_updates

    def test_at_threshold_forces_reminder(self) -> None:
        import asyncio

        plugin = TaskReminder(config={"max_reminders": 10})
        result = asyncio.run(plugin.execute(_ctx(self._eval_state(eval_tool_only_count=5)))
        )
        assert result.state_updates.get("_has_new_llm_input") is True
        assert result.state_updates["evaluate_reminder_count"] == 1
        assert result.state_updates["eval_tool_only_count"] == 0
        # 强制提醒注入：置位续跑标志（autonomous.yaml post 路由据此回 LLM）
        assert result.state_updates["_has_new_llm_input"] is True
        appended = _appended_reminder(result)
        assert appended["role"] == "system"
        assert "evaluation_result" in appended["content"]

    def test_threshold_with_reminders_exhausted_only_counts(self) -> None:
        """提醒数已达上限时不再强制提醒，仅维持计数。"""
        import asyncio

        plugin = TaskReminder(config={"max_reminders": 2})
        result = asyncio.run(plugin.execute(
                _ctx(
                    self._eval_state(
                        eval_tool_only_count=5, evaluate_reminder_count=2
                    )
                )
            )
        )
        assert result.state_updates == {"eval_tool_only_count": 6, "evaluate_reminder_run": "", _FP_KEY: _mod.TaskReminder._result_fingerprint("")}
        assert "ended" not in result.state_updates and "suspended" not in result.state_updates


class TestEvaluationJsonDetection:
    def test_detected_json_sends_end(self) -> None:
        import asyncio

        plugin = TaskReminder()
        raw = (
            "评估完成。\n```json\n"
            + json.dumps(
                {"evaluation_result": {"passed": True, "score": 88, "feedback": "达标"}}
            )
            + "\n```"
        )
        result = asyncio.run(plugin.execute(
            _ctx(_base_task_state(**{"evaluation.metric_id": "semantic_check"}, raw_result=raw))
        )
        )
        assert result.state_updates.get("ended") is True
        detected = result.state_updates["evaluation.detected_result"]
        assert detected["passed"] is True
        assert detected["score"] == 88.0
        assert isinstance(detected["passed"], bool)
        assert isinstance(detected["score"], float)

    def test_plain_text_without_json_proceeds_to_reminder(self) -> None:
        import asyncio

        plugin = TaskReminder(config={"max_reminders": 3})
        result = asyncio.run(plugin.execute(
            _ctx(_base_task_state(**{"evaluation.metric_id": "semantic_check"}, raw_result="还没评估完"))
        )
        )
        assert result.state_updates.get("evaluate_reminder_count") == 1
        # 提醒注入：置位续跑标志（autonomous.yaml post 路由据此回 LLM 而非 end）
        assert result.state_updates["_has_new_llm_input"] is True


class TestTaskEvaluateEvidence:
    def _messages_with_eval(self, success: str) -> list[dict[str, Any]]:
        return [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "call-1", "function": {"name": "task_evaluate"}}
                ],
            },
            {"role": "tool", "tool_call_id": "call-1", "content": success},
        ]

    def test_successful_evaluate_closes_round(self) -> None:
        import asyncio

        msgs = self._messages_with_eval(
            '{"success": true, "data": {}, "metadata": {"result": "completed"}}'
        )
        state = _base_task_state(messages=msgs)
        result = asyncio.run(TaskReminder().execute(_ctx(state)))
        # 通过证据当轮收束：补落终态 + end（D2 路由下"放行不收束"= 空转循环，已废弃）
        updates = result.state_updates
        assert updates.get("ended") is True
        assert updates.get("task.status") == "completed"
        assert updates.get("_has_new_llm_input") is False
        assert "evaluate_reminder_count" not in updates
        assert updates[_FP_KEY] == TaskReminder._result_fingerprint(state.get("raw_result"))

    def test_success_without_completed_metadata_still_reminds(self) -> None:
        """对照：工具成功但无 completed 裁决（无法证实通过）→ 提醒照常注入。"""
        import asyncio

        msgs = self._messages_with_eval('{"success": true, "data": {}}')
        result = asyncio.run(TaskReminder(config={"max_reminders": 3}).execute(
                _ctx(_base_task_state(messages=msgs))
            )
        )
        assert result.state_updates.get("evaluate_reminder_count") == 1

    def test_failed_evaluate_still_reminds(self) -> None:
        import asyncio

        msgs = self._messages_with_eval('{"success": false}')
        result = asyncio.run(TaskReminder(config={"max_reminders": 3}).execute(
                _ctx(_base_task_state(messages=msgs))
            )
        )
        assert result.state_updates.get("evaluate_reminder_count") == 1

    def test_compact_success_literal_recognized(self) -> None:
        """紧凑 JSON + completed 裁决 = 通过证据；无裁决/空输入不算。"""
        assert (
            TaskReminder._has_successful_task_evaluate(
                [
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {"id": "x", "function": {"name": "task_evaluate"}}
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "x",
                        "content": '{"success":true,"metadata":{"result":"completed"}}',
                    },
                ]
            )
            is True
        )
        assert TaskReminder._has_successful_task_evaluate([]) is False
        assert (
            TaskReminder._has_successful_task_evaluate(
                [{"role": "assistant", "tool_calls": None}]
            )
            is False
        )


class TestEvaluateEvidencePrecision:
    """评估证据判定必须是结构化精确判定（json 解析后核对字段值）。

    子串匹配会把「正文引用了 'success': true 字样」误判为已成功评估，
    让提醒闸门放行跳过评估。
    """

    def _messages_with_eval(self, content: Any) -> list[dict[str, Any]]:
        return [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "call-p", "function": {"name": "task_evaluate"}}
                ],
            },
            {"role": "tool", "tool_call_id": "call-p", "content": content},
        ]

    def test_feedback_mentioning_success_literal_is_not_evidence(self) -> None:
        """失败 payload 附带的说明文字含 '"success": true' 字样不构成证据。

        （载荷整体非法 JSON——真实场景是模型在 error/feedback 里复述字段名）
        """
        msgs = self._messages_with_eval(
            'task_evaluate 失败：{"success": false}; 正确格式示例: "success": true'
        )
        assert TaskReminder._has_successful_task_evaluate(msgs) is False

    def test_non_json_tool_content_is_not_evidence(self) -> None:
        """工具结果是普通散文（不可解析 JSON）→ 不是证据，也不崩溃。"""
        msgs = self._messages_with_eval("评估完成，一切正常, output says '\"success\": true'")
        assert TaskReminder._has_successful_task_evaluate(msgs) is False

    def test_non_string_content_type_error_is_not_evidence(self) -> None:
        """content 为非字符串（如多模态块列表）→ TypeError 显式失败路径，不算证据。"""
        msgs = self._messages_with_eval([{"type": "text", "text": '{"success": true}'}])
        assert TaskReminder._has_successful_task_evaluate(msgs) is False

    def test_string_true_is_not_boolean_success(self) -> None:
        """success 字段为字符串 "true" 而非布尔 true → 精确判定不算证据。"""
        msgs = self._messages_with_eval('{"success": "true"}')
        assert TaskReminder._has_successful_task_evaluate(msgs) is False

    def test_exhausted_reminders_with_fake_literal_marks_failed(
        self,
    ) -> None:
        """端到端：唯一 task_evaluate 结果是带子串的失败 payload → 提醒耗尽后
        裁决 failed（漏评任务不放行为 completed；failed 事件通知上级）。"""
        import asyncio

        plugin = TaskReminder(config={"max_reminders": 2})
        state = _base_task_state(
            evaluate_reminder_count=2,
            messages=self._messages_with_eval(
                '{"success": false, "error": "missing \'success\': true marker"}'
            ),
        )
        result = asyncio.run(plugin.execute(_ctx(state)))
        assert result.state_updates.get("ended") is True
        assert result.state_updates.get("task.status") == "failed"


class TestMaxRemindersExhausted:
    def test_exhausted_without_evidence_marks_failed(self) -> None:
        import asyncio

        plugin = TaskReminder(config={"max_reminders": 2})
        result = asyncio.run(plugin.execute(
                _ctx(_base_task_state(evaluate_reminder_count=2))
            )
        )
        assert result.state_updates.get("ended") is True
        assert result.state_updates["task.status"] == "failed"
        assert result.state_updates.get("task.ended_at")
        # 提醒耗尽：清除续跑标志（防残留标志把纯文本轮误路由回 LLM）
        assert result.state_updates["_has_new_llm_input"] is False

    def test_exhausted_with_detected_result_ends_cleanly(self) -> None:
        import asyncio

        plugin = TaskReminder(config={"max_reminders": 2})
        result = asyncio.run(plugin.execute(
                _ctx(
                    _base_task_state(
                        evaluate_reminder_count=2,
                        **{"evaluation.detected_result": {"passed": True}},
                    )
                )
            )
        )
        assert result.state_updates.get("ended") is True
        assert "task.status" not in result.state_updates
        # 提醒耗尽：清除续跑标志（防残留标志把纯文本轮误路由回 LLM）
        assert result.state_updates["_has_new_llm_input"] is False


class TestRepetitionDetected:
    def test_repetition_fails_task_without_reminder(self) -> None:
        """流式守卫判停 → 任务直接 failed + 随写 task.error 与 router.stop_reason（驱动 run.failed 与上级通知）。"""
        import asyncio

        result = asyncio.run(
            TaskReminder().execute(_ctx(_base_task_state(llm_repetition_detected=True)))
        )
        assert result.state_updates.get("ended") is True
        assert result.state_updates["task.status"] == "failed"
        assert result.state_updates["task.failure_class"] == "llm_degeneration"
        assert "退化循环" in result.state_updates["task.failure_reason"]
        assert "退化循环" in result.state_updates["task.error"]
        assert result.state_updates["router.stop_reason"] == "llm_degeneration"
        assert result.state_updates["_has_new_llm_input"] is False
        assert "messages" not in result.state_updates  # 不注入提醒

    def test_repetition_does_not_override_completed(self) -> None:
        """完成证据在场不覆盖：已完成任务保持 completed，清除退化停机署名防误判 run.failed。"""
        import asyncio

        result = asyncio.run(
            TaskReminder().execute(
                _ctx(
                    _base_task_state(
                        **{"task.status": "completed", "llm_repetition_detected": True}
                    )
                )
            )
        )
        assert result.state_updates.get("ended") is True
        assert "task.status" not in result.state_updates
        assert "task.failure_class" not in result.state_updates
        assert result.state_updates["router.stop_reason"] == ""
        assert result.state_updates["should_stop"] is False

    def test_repetition_with_eval_evidence_clears_stop_reason(self) -> None:
        """评估已完成证据在场 + 退化标记经公共入口执行 → 不覆盖 completed 并清停机署名。"""
        import asyncio

        state = _base_task_state(
            llm_repetition_detected=True,
            **{"evaluation.detected_result": {"passed": True}},
        )
        result = asyncio.run(TaskReminder().execute(_ctx(state)))
        assert result.state_updates.get("ended") is True
        assert "task.status" not in result.state_updates
        assert result.state_updates["router.stop_reason"] == ""
        assert result.state_updates["should_stop"] is False

    def test_repetition_session_pipeline_closes_without_task_status(self) -> None:
        """会话管道（无 task.id）只结束本轮，不落任务终态。"""
        import asyncio

        state = _base_task_state(llm_repetition_detected=True)
        state.pop("task.id")
        result = asyncio.run(TaskReminder().execute(_ctx(state)))
        assert result.state_updates.get("ended") is True
        assert "task.status" not in result.state_updates
        assert "router.stop_reason" not in result.state_updates
        assert result.state_updates["_has_new_llm_input"] is False


class TestReminderBuilding:
    def test_executor_reminder_lists_acceptance_criteria(self) -> None:
        import asyncio

        state = _base_task_state(
            acceptance_criteria=[
                {"description": "测试全绿", "metric_id": "m1"},
                "文档已更新",
            ],
            reject_count=1,
            reject_reason="覆盖不足",
        )
        result = asyncio.run(TaskReminder(config={"max_reminders": 5}).execute(_ctx(state))
        )
        content = _appended_reminder(result)["content"]
        assert "task_evaluate" in content
        assert "测试全绿" in content
        assert "文档已更新" in content
        assert "打回" in content
        assert "覆盖不足" in content

    def test_executor_reminder_without_criteria_still_actionable(self) -> None:
        import asyncio

        result = asyncio.run(TaskReminder(config={"max_reminders": 5}).execute(
                _ctx(_base_task_state())
            )
        )
        content = _appended_reminder(result)["content"]
        assert "auto_complete" in content
        assert "打回" not in content

    def test_executor_reminder_returns_ops_not_retired_array(self) -> None:
        """回归锁（2026-11-13 装机 1af174）：提醒注入必须是 ops 声明形态。

        引擎 finalize 对 messages 全量数组零兼容（warn 丢弃）——数组回传时
        计数器与续跑标志照常生效、消息本体丢失，模型在无新输入的空转重调中
        复读至耗尽（reminder_exhausted/llm_degeneration 双失败实证）。
        """
        import asyncio

        result = asyncio.run(TaskReminder(config={"max_reminders": 5}).execute(
                _ctx(_base_task_state())
            )
        )
        updates = result.state_updates["messages"]
        assert not isinstance(updates, list), "全量数组已被引擎退役，收到即丢弃"
        assert updates == {
            "_ops": [{
                "op": "set",
                "msg": {"role": "system", "content": _appended_reminder(result)["content"]},
            }]
        }

    def test_evaluator_reminder_includes_metric_thresholds(self) -> None:
        import asyncio

        plugin = TaskReminder(config={"max_reminders": 5})
        state = _base_task_state(
            **{"evaluation.metric_id": "semantic_check"},
            acceptance_criteria=[{"metric_id": "coverage", "pass_threshold": 0.9}],
        )
        result = asyncio.run(plugin.execute(_ctx(state))
        )
        content = _appended_reminder(result)["content"]
        assert "【评估提醒" in content
        assert "coverage" in content
        assert "0.9" in content


class TestDetectEvaluationResultJson:
    def test_nested_wrapper_and_top_level_both_recognized(self) -> None:
        wrapped = TaskReminder._detect_evaluation_result_json(
            'prefix {"evaluation_result": {"passed": false, "score": 40}} suffix'
        )
        assert wrapped is not None
        assert wrapped["passed"] is False
        assert wrapped["score"] == 40.0
        assert wrapped["feedback"] == ""

        direct = TaskReminder._detect_evaluation_result_json(
            '{"passed": true, "score": 100, "feedback": "满分"}'
        )
        assert direct is not None
        assert direct["passed"] is True
        assert direct["feedback"] == "满分"

    def test_invalid_json_and_missing_passed_rejected(self) -> None:
        assert TaskReminder._detect_evaluation_result_json("no braces at all") is None
        assert TaskReminder._detect_evaluation_result_json('{"other": 1}') is None
        # 非法 JSON 候选被跳过，其后仍可命中合法候选
        mixed = TaskReminder._detect_evaluation_result_json(
            '{"broken": ,} {"passed": true}'
        )
        assert mixed is not None
        assert mixed["passed"] is True

    def test_last_valid_candidate_wins(self) -> None:
        text = '{"passed": false} tail {"evaluation_result": {"passed": true}}'
        got = TaskReminder._detect_evaluation_result_json(text)
        assert got is not None
        assert got["passed"] is True

    def test_suggestions_passthrough_and_score_default(self) -> None:
        got = TaskReminder._detect_evaluation_result_json(
            '{"evaluation_result": {"passed": true, "suggestions": ["a", "b"]}}'
        )
        assert got is not None
        assert got["suggestions"] == ["a", "b"]
        # score 缺省 = None（output_schema: number|null），不再伪造 0 分
        assert got["score"] is None


class TestRuntimeConfigOverride:
    def test_state_max_reminders_overrides_constructor(self) -> None:
        import asyncio

        plugin = TaskReminder(config={"max_reminders": 10})
        result = asyncio.run(plugin.execute(
                _ctx(_base_task_state(max_reminders=1, evaluate_reminder_count=1))
            )
        )
        # 运行时上限 1 已达 → failed 裁决而非注入第 2 次提醒
        assert result.state_updates.get("task.status") == "failed"

    def test_evaluation_route_reads_pipeline_field(self) -> None:
        """评估者路由只看管道字段 evaluation.metric_id，不看插件配置。"""
        import asyncio

        plugin = TaskReminder()
        state = _base_task_state(
            **{"evaluation.metric_id": "semantic_check"},
            raw_result="",
            raw_tool_calls=[{"function": {"name": "bash"}}],
        )
        result = asyncio.run(plugin.execute(_ctx(state)))
        assert result.state_updates == {"eval_tool_only_count": 1, "evaluate_reminder_run": "", _FP_KEY: _mod.TaskReminder._result_fingerprint("")}

    def test_plugin_configs_alone_does_not_route(self) -> None:
        """plugin_configs.evaluation_mode 是退役键：单独出现不得再切评估者模式。"""
        import asyncio

        plugin = TaskReminder()
        state = _base_task_state(
            plugin_configs={"task_reminder": {"evaluation_mode": True}},
            raw_result="阶段性输出",
        )
        result = asyncio.run(plugin.execute(_ctx(state)))
        content = _appended_reminder(result)["content"]
        assert "【系统提醒" in content
        assert "evaluation_result" not in content

    def test_identity_properties(self) -> None:
        plugin = TaskReminder(config={"priority": 50})
        assert plugin.name == "task_reminder"
        assert plugin.priority == 50
        assert TaskReminder().priority == 35


class TestLastAssistantHasText:
    def test_variants(self) -> None:
        assert (
            TaskReminder._last_assistant_has_text(
                {"messages": [{"role": "assistant", "content": "有话"}]}
            )
            is True
        )
        assert (
            TaskReminder._last_assistant_has_text(
                {"messages": [{"role": "assistant", "content": "   "}]}
            )
            is False
        )
        assert TaskReminder._last_assistant_has_text({"messages": []}) is False
        assert (
            TaskReminder._last_assistant_has_text(
                {"messages": ["非 dict 消息", {"role": "user", "content": "x"}]}
            )
            is False
        )
