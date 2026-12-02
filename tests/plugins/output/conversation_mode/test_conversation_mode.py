# @feature: FP-0.2.〇 管道引擎 | @vision: V3 可嵌入 | @ci: python-coverage
"""ConversationModeDetector 单元测试——对话模式激活检测。

覆盖：未激活时从 tool_results 检测激活信号、_extract_conversation_flag
多层字段提取。已激活态的对话循环判断（纯文本→wait / 工具调用→清状态）
由管道配置路由承载（autonomous.yaml post 链 next 分支），插件不再持有。
"""

from __future__ import annotations

from typing import Any

import pytest
from _libs.pipeline_base.plugin import PluginContext
from _libs.pipeline_base.types import StateKeys

pytestmark = pytest.mark.unit


# ============================================================
# 辅助
# ============================================================


def _ctx(state: dict[str, Any]) -> PluginContext:
    return PluginContext(state=state, config={})


def _tool_result_with_conv(where: str = "data") -> dict[str, Any]:
    """构造 success=True 且带 conversation_mode=True 的 tool_result。"""
    if where == "data":
        return {
            "success": True,
            "data": {"conversation_mode": True},
        }
    if where == "data.output":
        return {
            "success": True,
            "data": {"output": {"conversation_mode": True}},
        }
    if where == "data.data":
        return {
            "success": True,
            "data": {"data": {"conversation_mode": True}},
        }
    return {"success": True, "data": {}}


# ============================================================
# 配置与基本属性
# ============================================================


class TestConfig:
    def test_属性(self) -> None:
        from plugin import ConversationModeDetector

        d = ConversationModeDetector()
        assert d.name == "conversation_mode"
        assert d.priority == 5
        assert d.route_signals == ["wait"]

# ============================================================
# _extract_conversation_flag
# ============================================================


class TestExtractFlag:
    def test_顶层conversation_mode为True(self) -> None:
        from plugin import ConversationModeDetector

        d = ConversationModeDetector()
        assert d._extract_conversation_flag({"conversation_mode": True}) is True

    def test_output子字段conversation_mode(self) -> None:
        from plugin import ConversationModeDetector

        d = ConversationModeDetector()
        assert (
            d._extract_conversation_flag({"output": {"conversation_mode": True}})
            is True
        )

    def test_data子字段conversation_mode(self) -> None:
        from plugin import ConversationModeDetector

        d = ConversationModeDetector()
        assert (
            d._extract_conversation_flag({"data": {"conversation_mode": True}})
            is True
        )

    def test_无标志返回False(self) -> None:
        from plugin import ConversationModeDetector

        d = ConversationModeDetector()
        assert d._extract_conversation_flag({"other": 1}) is False
        assert d._extract_conversation_flag({}) is False

    def test_标志为False不激活(self) -> None:
        from plugin import ConversationModeDetector

        d = ConversationModeDetector()
        assert d._extract_conversation_flag({"conversation_mode": False}) is False


# ============================================================
# 激活检测（未激活态）
# ============================================================


class TestActivation:
    @pytest.mark.asyncio
    async def test_tool_results带激活信号则激活并挂起(self) -> None:
        from plugin import ConversationModeDetector

        d = ConversationModeDetector()
        result = await d.execute(
            _ctx(
                {
                    StateKeys.CONVERSATION_MODE: False,
                    StateKeys.TOOL_RESULTS: [_tool_result_with_conv("data")],
                }
            )
        )
        assert result.state_updates[StateKeys.CONVERSATION_MODE] is True
        # 挂起经 state.suspended 表达（route_signal 全链零消费，引擎见
        # suspended 即停轮；per-run 键下轮派发自动复位）
        assert result.state_updates["suspended"] is True
        assert result.skip_remaining is True

    @pytest.mark.asyncio
    async def test_多层嵌套的激活信号也能检测(self) -> None:
        from plugin import ConversationModeDetector

        d = ConversationModeDetector()
        for where in ("data", "data.output", "data.data"):
            result = await d.execute(
                _ctx(
                    {
                        StateKeys.CONVERSATION_MODE: False,
                        StateKeys.TOOL_RESULTS: [_tool_result_with_conv(where)],
                    }
                )
            )
            assert result.state_updates.get(StateKeys.CONVERSATION_MODE) is True, where

    @pytest.mark.asyncio
    async def test_tool_result_success非True不激活(self) -> None:
        from plugin import ConversationModeDetector

        d = ConversationModeDetector()
        result = await d.execute(
            _ctx(
                {
                    StateKeys.CONVERSATION_MODE: False,
                    StateKeys.TOOL_RESULTS: [
                        {"success": False, "data": {"conversation_mode": True}}
                    ],
                }
            )
        )
        # 22b3fcd22 增量游标契约：未激活的新增结果也要推进游标
        # （防同一历史结果跨轮被反复重扫），state_updates 只含游标键。
        assert result.state_updates == {"conversation_mode.seen_tool_results_len": 1}

    @pytest.mark.asyncio
    async def test_无tool_results返回空结果(self) -> None:
        from plugin import ConversationModeDetector

        d = ConversationModeDetector()
        result = await d.execute(_ctx({StateKeys.CONVERSATION_MODE: False}))
        assert result.state_updates == {}

    @pytest.mark.asyncio
    async def test_tool_results无激活信号返回空结果(self) -> None:
        from plugin import ConversationModeDetector

        d = ConversationModeDetector()
        result = await d.execute(
            _ctx(
                {
                    StateKeys.CONVERSATION_MODE: False,
                    StateKeys.TOOL_RESULTS: [
                        {"success": True, "data": {"other": 1}}
                    ],
                }
            )
        )
        # 22b3fcd22 增量游标契约：未命中也推进游标
        assert result.state_updates == {"conversation_mode.seen_tool_results_len": 1}


# ============================================================
# 已激活态：判断已搬管道配置路由，插件不再持有
# ============================================================

# autonomous.yaml post 链 next 分支承载已激活态两分支（DSL 表达式）：
# - when: "task.id == none and conversation_mode == True and raw_tool_calls == []" →
#   then: loop + set: {suspended: true}（主会话挂起等待下一条消息；任务管道
#   由插件门控不产激活态，task.id==none 守卫防插件门控回归，ADR 2026-12-02）
# - when: "conversation_mode == True and raw_tool_calls != []" →
#   then: loop + set: {conversation_mode: false}
# 表达式在引擎 condition.rs 求值（缺失键 → None → False），语义与原插件
# 布尔判断一致；DSL 求值属引擎车道（Rust 测试），此处不重复。


class TestTaskPipelineGate:
    """任务管道门控（ADR 2026-12-02-task-pipeline-conversation-suspend-decouple）。

    用户裁定 2026-12-02：前端用户行为（点「进入对话」/回到对话页）不得改变
    后端执行状态——任务管道（task.id 非空）收到对话激活信号不挂起，run 继续
    推进；主会话（task.id 空/缺失）行为不变（激活 + 挂起）。
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("where", ["data", "data.output", "data.data"])
    async def test_任务管道激活信号不挂起(self, where: str) -> None:
        from plugin import ConversationModeDetector

        d = ConversationModeDetector()
        result = await d.execute(
            _ctx(
                {
                    StateKeys.TASK_ID: "t-1",
                    StateKeys.CONVERSATION_MODE: False,
                    StateKeys.TOOL_RESULTS: [_tool_result_with_conv(where)],
                }
            )
        )
        # 门控性质断言：任务管道不得出现任何挂起键（前端行为不停摆后台任务）
        assert "suspended" not in result.state_updates, where
        assert StateKeys.CONVERSATION_MODE not in result.state_updates, where
        assert result.skip_remaining is False, where
        # 游标照常推进（防同一历史信号在后续轮重扫命中——与未命中分支同语义）
        assert result.state_updates["conversation_mode.seen_tool_results_len"] == 1, where

    @pytest.mark.asyncio
    @pytest.mark.parametrize("task_id", [None, ""])
    async def test_主会话行为不变照常挂起(self, task_id: str | None) -> None:
        from plugin import ConversationModeDetector

        d = ConversationModeDetector()
        state: dict[str, Any] = {
            StateKeys.CONVERSATION_MODE: False,
            StateKeys.TOOL_RESULTS: [_tool_result_with_conv("data")],
        }
        if task_id is not None:
            state[StateKeys.TASK_ID] = task_id
        result = await d.execute(_ctx(state))
        # 回归锁：主会话（聊天管道）激活语义不变——挂起 + 激活态照旧
        assert result.state_updates["suspended"] is True
        assert result.state_updates[StateKeys.CONVERSATION_MODE] is True
        assert result.skip_remaining is True

    @pytest.mark.asyncio
    async def test_非字符串task_id保守回落旧语义(self) -> None:
        """task.id 形态异常（引擎注入恒为字符串）时不误吞主会话挂起语义。

        防御取向：门控只在「确证任务管道」（非空字符串 task.id）时收紧，
        形态异常保守回落原行为——宁多挂一次主会话（既有语义），不误停任务。
        """
        from plugin import ConversationModeDetector

        d = ConversationModeDetector()
        result = await d.execute(
            _ctx(
                {
                    StateKeys.TASK_ID: 123,
                    StateKeys.CONVERSATION_MODE: False,
                    StateKeys.TOOL_RESULTS: [_tool_result_with_conv("data")],
                }
            )
        )
        assert result.state_updates.get("suspended") is True

    @pytest.mark.asyncio
    async def test_任务管道无激活信号时零额外副作用(self) -> None:
        from plugin import ConversationModeDetector

        d = ConversationModeDetector()
        result = await d.execute(
            _ctx(
                {
                    StateKeys.TASK_ID: "t-1",
                    StateKeys.CONVERSATION_MODE: False,
                    StateKeys.TOOL_RESULTS: [{"success": True, "data": {"other": 1}}],
                }
            )
        )
        # 增量游标契约：未命中也推进游标
        assert result.state_updates == {"conversation_mode.seen_tool_results_len": 1}
