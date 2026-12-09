"""ConversationMode 输出插件 — 检测对话模式激活信号。

当 human_interaction 工具以 conversation 模式返回 conversation_mode=True 时，
本插件从 tool_results 检测激活信号，写入 conversation_mode 状态并挂起管道
（state_updates 写 suspended=true——route_signal 全链零消费，挂起经
state.suspended 表达，引擎见 suspended 即停轮）。

对话循环的已激活态由管道配置路由承载（G10 DSL，autonomous.yaml post 链）：
- conversation_mode == True 且 LLM 纯文本回复（raw_tool_calls 为空）→
  then: loop + set: {suspended: true} 挂起等待用户下一条消息
- conversation_mode == True 且 LLM 产生工具调用 → set 清除 conversation_mode，
  按工具调用路由继续原任务

任务管道门控（ADR 2026-12-02-task-pipeline-conversation-suspend-decouple，
用户裁定 2026-12-02：前端用户行为不得改变后端执行状态）：
- task.id 非空（任务管道）→ 忽略激活信号，不写 conversation_mode/suspended，
  任务继续执行不挂起；游标照常推进防重扫
- task.id 空/缺失（主会话聊天管道）→ 原语义不变：激活 + 挂起等下一条消息

对话是否结束完全由 AI 的行为决定：
- AI 回复纯文本 → wait → 等待用户下一条消息
- AI 调用工具 → 对话自然结束 → 继续原任务
"""

from __future__ import annotations

import logging
from typing import Any

from _libs.pipeline_base.plugin import IOutputPlugin, OutputResult, PluginContext
from _libs.pipeline_base.types import StateKeys

logger = logging.getLogger(__name__)


class ConversationModeDetector(IOutputPlugin):
    """对话模式激活检测输出插件。

    检测 human_interaction 工具返回的 conversation_mode 信号并激活对话模式；
    已激活态的对话循环（wait 挂起 / 清除状态）由管道配置路由承载
    （autonomous.yaml post 链 next 分支，见模块 docstring）。

    Attributes:
        _config: 插件配置字典
    """

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        """初始化对话模式检测插件。

        Args:
            config: 插件配置字典（当前未使用，预留扩展）
        """
        self._config = config or {}

    @property
    def name(self) -> str:
        """插件唯一标识名称。"""
        return "conversation_mode"

    @property
    def priority(self) -> int:
        """插件执行优先级。"""
        return 5

    @property
    def route_signals(self) -> list[str]:
        """本插件可能产出的路由信号类型列表。"""
        return ["wait"]

    async def execute(self, ctx: PluginContext) -> OutputResult:
        """检测 tool_results 中**新增**的对话模式激活信号。

        只扫描自上次游标以来新增的 tool_results（游标存 state 跨轮推进）：
        旧标记命中过一次并挂起后，唤醒轮不得因同一历史结果再次挂起——
        否则唤醒轮的待执行工具调用（如 task_evaluate）被 suspended 丢弃，
        任务永远无法收官（B13 断链③）。

        Args:
            ctx: 插件执行上下文

        Returns:
            激活时包含 conversation_mode 状态更新和 wait 信号
        """
        tool_results = ctx.state.get(StateKeys.TOOL_RESULTS, [])
        if not isinstance(tool_results, list):
            return OutputResult()

        seen_key = "conversation_mode.seen_tool_results_len"
        seen_len = int(ctx.state.get(seen_key, 0) or 0)
        # 防御：列表收缩（run 重置/截断）时游标对齐现状
        if seen_len > len(tool_results):
            seen_len = 0
        new_results = tool_results[seen_len:]

        activated = False
        for result in new_results:
            if not isinstance(result, dict):
                continue
            if result.get("success") is not True:
                continue

            data = result.get("data", {})
            if not isinstance(data, dict):
                continue

            if self._extract_conversation_flag(data):
                activated = True
                break

        if activated:
            # 任务管道门控（ADR 2026-12-02-task-pipeline-conversation-suspend-decouple，
            # 用户裁定 2026-12-02：前端用户行为不得改变后端执行状态）：
            # task.id 非空 = 任务管道，对话激活信号按「卡片作废、任务继续」处理
            # ——不写 conversation_mode/suspended（插件侧写入点被门控），游标照常
            # 推进（与未命中分支同款防重扫语义）。task.id 是任务身份权威键（agent_config_load 按血缘投影写入，内核零血缘知识），
            # 读取面经 manifest state.reads 声明（["tool_results", "task.id"]）。
            task_id = ctx.state.get(StateKeys.TASK_ID, "")
            if isinstance(task_id, str) and task_id:
                logger.info(
                    "[%s] task pipeline ignores conversation_mode signal (task_id=%s), "
                    "run continues without suspend",
                    self.name,
                    task_id,
                )
                # activated=True 蕴含本轮有新结果（len(tool_results) > seen_len），
                # 游标恒推进防后续轮重扫同一信号
                return OutputResult(state_updates={seen_key: len(tool_results)})
            logger.info(
                "[%s] Detected conversation_mode=True in new tool_results (%d new), "
                "activating conversation mode",
                self.name,
                len(new_results),
            )
            return OutputResult(
                state_updates={
                    StateKeys.CONVERSATION_MODE: True,
                    # 挂起经 state.suspended 表达（route_signal 全链零消费，
                    # 引擎见 suspended 即停轮）；suspended 属 per-run 键，
                    # 下轮派发自动复位
                    "suspended": True,
                    seen_key: len(tool_results),
                },
                skip_remaining=True,
            )

        # 未命中也推进游标（防同一历史结果在后续轮被反复重扫命中）
        if len(tool_results) != seen_len:
            return OutputResult(state_updates={seen_key: len(tool_results)})
        return OutputResult()

    def _extract_conversation_flag(self, data: dict[str, Any]) -> bool:
        """从 tool_result.output 中提取 conversation_mode 标志。

        tool_core 的 _normalize_tool_result 对 ToolExecutionResult 调用 to_dict()，
        返回完整结构 {"status": ..., "success": ..., "output": {...}, "data": {...}}，
        conversation_mode 在 output 或 data 子字段内，而非顶层。

        Args:
            data: tool_result["data"] 的值

        Returns:
            是否检测到 conversation_mode=True
        """
        if data.get("conversation_mode"):
            return True
        for key in ("output", "data"):
            inner = data.get(key)
            if isinstance(inner, dict) and inner.get("conversation_mode"):
                return True
        return False
