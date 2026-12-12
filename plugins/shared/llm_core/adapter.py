"""LLM 调用面类型与协议归属地。

llm_core 的 LLM 调用唯一事实源 = llm_service（llm.complete_stream，经内核
tool-executor 能力跨进程调用）；直连 litellm 的适配器实现已随调用面统一
退役（2026-09-06 T7，见 ADR 2026-09-06-llm-normalize-single-point）。
本模块保留一份契约：

- ``LLMResponse``：聚合响应结构，归共享件线材机器 ``_llm_wire_stack`` 单源
  定义（流式消费机产出的就是它）；本模块只留别名，llm_core 既有符号面
  （``plugin.py`` 与测试面）照旧从 ``adapter`` 取。
"""

from __future__ import annotations

import _root_api

# 共享件出口是 PEP 562 动态面，mypy 对别名右侧的点分属性链静态不可见即报
# name-defined——运行时同一对象，inline ignore 带码标注此缝（与 llm/adapter.py 同口径）。
_wire_stack = _root_api._llm_wire_stack
LLMResponse = _wire_stack.LLMResponse  # type: ignore[name-defined]
