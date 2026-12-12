"""管道核心类型的 re-export 路径——单一真源 = ``agentos_plugin_sdk.pipeline_types``。

``_libs.pipeline_base.types`` 是对外保留的导入路径（包内 active_children 相对
消费 + 全仓 from-import）。``ACTIVE_TASK_STATUSES`` 为本模块独有常量（SDK 未收）。
"""

from agentos_plugin_sdk.pipeline_types import (
    StateKeys,
    TargetType,
    create_initial_state,
)

# 任务"活跃"状态全集（与 tasks.types.TaskStatus 枚举语义对齐：未到终态且
# 未停摆）：pending / running / evaluating。任务域插件（task_reminder 活跃
# 子任务判定、child_task_guard 挂起判定等）统一引用此常量，禁止各自散定义。
ACTIVE_TASK_STATUSES = frozenset({"pending", "running", "evaluating"})

__all__ = [
    "ACTIVE_TASK_STATUSES",
    "StateKeys",
    "TargetType",
    "create_initial_state",
]
