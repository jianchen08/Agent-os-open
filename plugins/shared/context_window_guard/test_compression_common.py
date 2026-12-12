# @feature: FP-0.2.〇 管道引擎（压缩） | @vision: V3 可嵌入 | @ci: python-coverage
"""压缩面测试共用装配（block_messages ↔ optimization 两文件单源）。

同步跑协程捷径与合法五段标签压缩响应字面量——两文件共享此装配；
模块装载器（各自不同的裸名 pin 策略，属有意机制差）与用例面归各自文件。
共享件带 ``test_`` 前缀匹配 coverage omit、无 ``Test*`` 类防误收集；
裸名 import 依赖 pytest prepend 把本目录注入 sys.path。
"""

from __future__ import annotations

import asyncio
from typing import Any


def _run(coro: Any) -> Any:
    """同步执行协程（新建事件循环，避免 pytest-asyncio 冲突）。"""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _valid_compress_json() -> str:
    """合法的标签分块压缩响应（五段各在一个同名标签里，段内 JSON）。"""
    return """<l1>
{
  "session_title": "测试会话",
  "workflow": "完成了 X 任务",
  "errors_and_corrections": null,
  "decisions": null,
  "key_results": null
}
</l1>
<l2>
{
  "intent": "做 X",
  "process": "步骤 A 然后 B",
  "results": "产出 X | 待办 Y"
}
</l2>
<keywords>
["关键词1", "关键词2"]
</keywords>
<state_snapshot>
{
  "current_state": "进行中",
  "task_specification": "测试任务",
  "pending": "收尾",
  "key_entities": "entity_a",
  "domain_knowledge": "约束 Z",
  "user_feedback": "",
  "attention_hints": "注意 Q"
}
</state_snapshot>
<memory_items>
{
  "user_profile_updates": "偏好 P",
  "project_knowledge_updates": "决策 D",
  "experience_updates": null
}
</memory_items>"""
