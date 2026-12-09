"""异常终止通知（``task_run_aborted``）事件词与措辞单点。

tasks 插件在 ``run.failed`` 打到已持 completed 投影的任务上时派生该事件
（终态不推翻，docs/req/M-ENGINE/FP-TASK/FP-TASK.md AC-20）；
本模块供 TriggerManager._auto_notify_parent 拼装上级通知。

措辞约束：
- ``[系统通知]`` 前缀与 ``(ID: <task_id>)`` 锚必须在消息最前（llm_core 出站
  衰减按前缀 + ID 锚识别，ADR 2026-09-30）；
- 言明任务终态保持 completed——上级不得把本通知读作任务失败去重派。
"""

from __future__ import annotations

TASK_RUN_ABORTED_EVENT = "task_run_aborted"


def aborted_run_notice(title: str, task_id: str, failure_reason: str) -> str:
    """异常终止通知正文：标题 / 任务 ID / run 署名死因（缺席不拼冒号段）。"""
    reason = f": {failure_reason}" if failure_reason else ""
    return (
        f"[系统通知] 子任务 '{title}' (ID: {task_id}) 的运行异常终止 ⚠️{reason}。"
        "任务终态保持 completed（评估结论未被推翻），请核查该任务的追加运行。"
    )
