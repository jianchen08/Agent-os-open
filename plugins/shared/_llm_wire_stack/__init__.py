# @feature: FP-T07 llm api | @ci: python-coverage
"""LLM 线材机器共享件（Tier1）——llm（网关）与 llm_core（适配面）单一真源。

㉛ 批 2 落位：两插件复制件（``llm/wire_client.py`` + ``llm/adapter.py`` 消费机段
↔ ``llm_core/llm_wire.py`` + ``llm_core/llm_stream.py`` 等）的并集对齐版收敛为
本包；批 2 阶段两插件 import 面未切（共享件与复制件并存，行为零影响），批 3
（llm_core 五件复制件退役改 import）/批 4（llm 侧退役改 import）切换。

构成：
- ``stream``：流式消费机（WireStreamAdapter + LLMResponse + _StreamState +
  超时/取消/半死连接防护助手族）
- ``wire``：OpenAI 兼容薄客户端（连接池/build_body/SSE 解析/_WireStream/
  stream_chat/post_chat + payload 诊断捕获）
- ``minimax``：``<think/>`` 标签与 MiniMax 原生工具调用正文解析（纯函数）
- ``provider_adapters``：provider 适配器工厂 + rc 回放档位解析
- ``diagnostics``：诊断面注入开关（缺省关；网关进程显式开启——「单写者」
  语义的开关面，payload 落盘/chunk 流动日志/速度统计仅网关进程产出）

依赖边界：仅 httpx + 标准库 + agentos_plugin_sdk（两插件 venv 交集；
simurg 等网关专属依赖不得进本包）。

生产消费纪律：经 ``_root_api`` 显式出口消费（E2 闸执法）。
"""

from __future__ import annotations

from . import diagnostics, minimax, provider_adapters, stream, wire
from .diagnostics import disable, enable_gateway_diagnostics, enabled
from .provider_adapters import get_provider_adapter, resolve_replay_reasoning
from .stream import LLMResponse, StreamCancelledError, WireStreamAdapter
from .wire import (
    WireHTTPError,
    WireTimeoutError,
    aclose_shared_client,
    build_body,
    capture_payload_diag,
    post_chat,
    stream_chat,
)

__all__ = [
    "LLMResponse",
    "StreamCancelledError",
    "WireHTTPError",
    "WireStreamAdapter",
    "WireTimeoutError",
    "aclose_shared_client",
    "build_body",
    "capture_payload_diag",
    "diagnostics",
    "disable",
    "enable_gateway_diagnostics",
    "enabled",
    "get_provider_adapter",
    "minimax",
    "post_chat",
    "provider_adapters",
    "resolve_replay_reasoning",
    "stream",
    "stream_chat",
    "wire",
]
