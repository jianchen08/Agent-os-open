"""出站历史投影（单源）：管道持久层消息列表 → 发往模型的历史段。

两个消费方必须走同一投影，否则 token 前缀分叉：
- llm_core._build_messages：执行请求的历史段；
- context_window_guard fork 压缩：压缩请求的历史前缀——「fork = 执行请求真前缀」
  是供应商前缀缓存对齐的前提（ADR 2026-08-14-compression-fork-queue）。

投影只做消息选择（裁剪已衰减的系统通知、剔除引擎合成的失败终态消息），
不改写保留消息的内容、不修改入参。内容级改写（字段剥离、推理回放采样）归
各自的出站层。
"""

from __future__ import annotations

import re
from typing import Any

SYSTEM_NOTIFY_MARKER = "[系统通知]"
SYSTEM_NOTIFY_ID_RE = re.compile(r"\(ID:\s*([^)\s]+)\s*\)")


def system_notify_task_id(msg: dict[str, Any]) -> str | None:
    """系统通知识别：user 纯文本消息带 ``[系统通知]`` 前缀且可提取 task 锚。

    Returns:
        通知所属 task_id；非系统通知（含 list 形态 content / 无 ID 锚）返回 None。
    """
    if msg.get("role") != "user":
        return None
    content = msg.get("content")
    if not isinstance(content, str) or not content.startswith(SYSTEM_NOTIFY_MARKER):
        return None
    matched = SYSTEM_NOTIFY_ID_RE.search(content)
    return matched.group(1) if matched else None


def decay_system_notifications(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """裁剪已取代/已消费的历史系统通知（保留每 task_id 最后一条未消费通知）。

    通知 i（task T）出站裁剪当且仅当：
    - 被取代：其后存在同 task_id 的更新通知（每 task_id 至多存活末条），或
    - 已消费：其后编排器已产出过工具调用（assistant.tool_calls 非空——通知
      的唤醒目的已达成）。

    只移除 user 角色纯文本通知，assistant/tool 消息一概不动，工具对完整性
    不受影响。入参列表与其中的 dict 均不被修改。
    """
    last_idx: dict[str, int] = {}
    for i, m in enumerate(messages):
        tid = system_notify_task_id(m)
        if tid is not None:
            last_idx[tid] = i
    consumed_after = [False] * (len(messages) + 1)
    for i in range(len(messages) - 1, -1, -1):
        acted = messages[i].get("role") == "assistant" and bool(messages[i].get("tool_calls"))
        consumed_after[i] = consumed_after[i + 1] or acted
    return [
        m
        for i, m in enumerate(messages)
        if (tid := system_notify_task_id(m)) is None
        or (last_idx[tid] == i and not consumed_after[i + 1])
    ]


def project_outbound_history(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """出站历史投影：剔除引擎合成的失败终态消息 + 裁剪系统通知。

    合成失败终态消息（assistant + ``synthetic``）整条不发给模型：失败原因是
    给人看的，回灌历史会污染上下文并诱导模型处置基础设施错误；合成消息恒无
    tool_calls，剔除不产生配对孤儿。

    Returns:
        入参的保序子序列（只删不增不重排）；入参与其中的 dict 不被修改。
    """
    decayed = decay_system_notifications(messages)
    return [m for m in decayed if not (m.get("role") == "assistant" and m.get("synthetic"))]
