# @feature: FP-0.2.〇 管道引擎（压缩优化） | @ci: python-coverage
"""出站历史投影单源（``_libs.outbound_history``）。

背景（装机 2026-11-24，管道 7fb38fe89e82）：执行请求（llm_core._build_messages）
发往模型前会裁掉「已被取代/已被消费」的系统通知、剔除引擎合成的失败终态
消息；上下文压缩的 fork 请求却直接用 state 持久层的原始消息列表。被压缩的
589 条消息里第 17 条即是一条已被消费的系统通知——fork 从那里起与执行请求的
token 前缀分叉，其后约 97% 的内容命不中供应商前缀缓存（fork 压缩的设计前提
「fork = 执行请求真前缀」被破坏）。

锁定契约：
1. 投影只做消息选择（裁剪已衰减通知、剔除合成失败消息），不改写保留消息
   的内容，也不修改入参；
2. 通知衰减判定：被取代（其后存在同 task 的更新通知）或已消费（其后编排器
   产出过工具调用）二者其一即裁；每 task 至多存活末条未消费通知；
3. 两个消费方（llm_core 执行请求、context_window_guard fork）引用同一函数
   对象——防再复制漂移（同 ``_libs.paths`` 单源同一性先例）。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[3]
if str(_REPO / "plugins" / "shared") not in sys.path:
    sys.path.insert(0, str(_REPO / "plugins" / "shared"))

from _libs.outbound_history import (  # noqa: E402
    decay_system_notifications,
    project_outbound_history,
    system_notify_task_id,
)

_TOOL_CALL = {
    "role": "assistant",
    "content": "",
    "tool_calls": [{"id": "c1", "function": {"name": "task_submit", "arguments": "{}"}}],
}
_TOOL_RESULT = {"role": "tool", "tool_call_id": "c1", "content": "ok"}


def _notify(task_id: str, text: str, seq: int) -> dict[str, Any]:
    return {"role": "user", "content": f"[系统通知] 子任务 'x' (ID: {task_id}) {text}", "seq": seq}


class TestSystemNotifyTaskId:
    def test_extracts_task_anchor_from_notification(self) -> None:
        assert system_notify_task_id(_notify("t1", "失败", 1)) == "t1"

    @pytest.mark.parametrize(
        "msg",
        [
            {"role": "assistant", "content": "[系统通知] (ID: t1)"},
            {"role": "user", "content": "普通消息 (ID: t1)"},
            {"role": "user", "content": ["[系统通知] (ID: t1)"]},
            {"role": "user", "content": "[系统通知] 无任务锚"},
        ],
        ids=["assistant-role", "no-marker", "list-content", "no-id-anchor"],
    )
    def test_non_notification_shapes_return_none(self, msg: dict[str, Any]) -> None:
        assert system_notify_task_id(msg) is None


class TestDecaySystemNotifications:
    def test_consumed_notification_is_decayed(self) -> None:
        """通知之后编排器产出过工具调用（唤醒目的已达成）→ 裁。"""
        history = [
            {"role": "user", "content": "做 X", "seq": 1},
            _notify("t1", "失败", 2),
            dict(_TOOL_CALL, seq=3),
            dict(_TOOL_RESULT, seq=4),
        ]

        out = decay_system_notifications(history)

        assert [m["seq"] for m in out] == [1, 3, 4]

    def test_superseded_notification_is_decayed_last_unconsumed_survives(self) -> None:
        """同 task 多条通知只留末条；末条之后无动作则存活。"""
        history = [
            _notify("t1", "失败 #1", 1),
            _notify("t1", "失败 #2", 2),
            {"role": "user", "content": "继续", "seq": 3},
        ]

        out = decay_system_notifications(history)

        assert [m["seq"] for m in out] == [2, 3]

    def test_notifications_of_different_tasks_decay_independently(self) -> None:
        history = [
            _notify("tA", "完成", 1),
            _notify("tB", "完成", 2),
            {"role": "user", "content": "继续", "seq": 3},
        ]

        out = decay_system_notifications(history)

        assert [m["seq"] for m in out] == [1, 2, 3], "不同 task 互不取代"

    def test_history_without_notifications_is_unchanged(self) -> None:
        history = [
            {"role": "user", "content": "q", "seq": 1},
            {"role": "assistant", "content": "a", "seq": 2},
        ]

        assert decay_system_notifications(history) == history

    def test_input_is_not_mutated(self) -> None:
        history = [_notify("t1", "失败", 1), dict(_TOOL_CALL, seq=2)]
        snapshot = [dict(m) for m in history]

        decay_system_notifications(history)

        assert history == snapshot, "投影只裁出站视图，持久层消息原样"


class TestProjectOutboundHistory:
    def test_drops_synthetic_assistant_and_decays_notifications(self) -> None:
        """合成失败终态消息剔除 + 已消费通知裁剪 + 未消费末条通知与普通消息保留。"""
        history = [
            {"role": "user", "content": "做 X", "seq": 1},
            _notify("t1", "失败", 2),
            dict(_TOOL_CALL, seq=3),
            {"role": "assistant", "content": "供应商限流", "synthetic": True, "seq": 4},
            dict(_TOOL_RESULT, seq=5),
            {"role": "user", "content": "真用户消息", "seq": 6},
            _notify("t2", "完成", 7),
        ]

        out = project_outbound_history(history)

        assert [m["seq"] for m in out] == [1, 3, 5, 6, 7]

    def test_synthetic_flag_on_non_assistant_role_keeps_message(self) -> None:
        """合成标记只在 assistant 角色上意味着引擎合成的失败终态。"""
        history = [{"role": "user", "content": "u", "synthetic": True, "seq": 1}]

        assert [m["seq"] for m in project_outbound_history(history)] == [1]

    def test_kept_messages_are_the_same_objects_with_same_content(self) -> None:
        """投影不改写保留消息的内容（前缀逐字节不变是缓存对齐的前提）。"""
        kept = {"role": "user", "content": "保持原样 " * 20, "seq": 3}
        history = [_notify("t1", "失败", 1), dict(_TOOL_CALL, seq=2), kept]

        out = project_outbound_history(history)

        assert out == [history[1], kept]
        assert out[1]["content"] == kept["content"]

    def test_property_output_is_a_subsequence_of_input(self) -> None:
        """性质断言：输出恒为输入的保序子序列（只删不增不重排）。"""
        history: list[dict[str, Any]] = []
        for n in range(6):
            history.append({"role": "user", "content": f"轮次 {n}", "seq": len(history) + 1})
            history.append(_notify(f"t{n % 2}", f"失败 #{n}", len(history) + 1))
            if n % 3:
                history.append({**_TOOL_CALL, "tool_calls": [{"id": f"c{n}"}], "seq": len(history) + 1})
                history.append({"role": "tool", "tool_call_id": f"c{n}", "content": "ok", "seq": len(history) + 1})

        out = project_outbound_history(history)

        assert len(out) <= len(history)
        positions = [history.index(m) for m in out]
        assert positions == sorted(positions)
        assert all(m.get("synthetic") is not True for m in out if m.get("role") == "assistant")


class TestSingleSourceConsumers:
    def test_guard_binds_shared_projection(self) -> None:
        """压缩守卫引用共享投影函数对象——改回私有副本即红（llm_core 侧的
        同一性断言在其自身测试目录，加载需专用的平铺导入顺序）。"""
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "outbound_history_guard_consumer_probe",
            _REPO / "plugins" / "shared" / "context_window_guard" / "plugin.py",
        )
        assert spec is not None
        assert spec.loader is not None
        guard = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = guard  # dataclass 解析字符串注解需模块在册
        spec.loader.exec_module(guard)

        assert guard.project_outbound_history is project_outbound_history
