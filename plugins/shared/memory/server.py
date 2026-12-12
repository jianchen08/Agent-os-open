#!/usr/bin/env python3
"""Memory 工具 MCP 服务端——接口适配层（0.2 重写版）。

- 后端：本插件自持客户端 ``backend.py`` 经 tool-executor.invoke 调用
  hindsight_memory_service（invoke 信封 {success,data} 解包；media 插件
  同款模式——不 import 其它插件源码模块），capability_caller 取自内核
  注入的 tool-executor 能力句柄。
- 能力未注入 / 后端构建失败时降级：MemoryTool 未注入后端返回
  {"error": "memory backend 未注入"}，sidecar 永不崩溃。
- 工具 schema 与 tool.py 的 get_tool_definition() 保持一致（8 个 action）。

[来源: docs/tasks Step 5d MemoryTool 重写为 IMemoryBackend]
"""
from __future__ import annotations

import logging
import os
import sys
from typing import Any

from agentos_plugin_sdk.bootstrap import bootstrap_plugin

bootstrap_plugin(__file__)  # 插件目录 + plugins/shared 根（_root_api / http_json）入 sys.path

# 加载本目录 tool.py 的 MemoryTool：显式路径 + 唯一模块名（不用裸
# `from tool import ...`——同一进程里其它插件目录的 tool.py 会抢先占用
# 平铺模块名 `tool`（如 task/tool.py），导致 ImportError/拿到错误实现）。
import importlib.util as _ilu  # noqa: E402

_TOOL_MOD_NAME = "memory_tool_impl"
if _TOOL_MOD_NAME in sys.modules:
    _tool_mod = sys.modules[_TOOL_MOD_NAME]
else:
    _tool_spec = _ilu.spec_from_file_location(
        _TOOL_MOD_NAME, os.path.join(os.path.dirname(__file__), 'tool.py')
    )
    assert _tool_spec is not None
    assert _tool_spec.loader is not None
    _tool_mod = _ilu.module_from_spec(_tool_spec)
    sys.modules[_TOOL_MOD_NAME] = _tool_mod
    _tool_spec.loader.exec_module(_tool_mod)
MemoryTool = _tool_mod.MemoryTool

from agentos_plugin_sdk import AgentOSPlugin  # noqa: E402
from agentos_plugin_sdk.capability import bind_capability_caller  # noqa: E402

logger = logging.getLogger(__name__)
plugin = AgentOSPlugin("memory_tool")

# 工具 schema：与 MemoryTool.get_tool_definition() 的 input_schema 保持一致
_MEMORY_SCHEMA = MemoryTool.get_tool_definition().input_schema
_MEMORY_DESCRIPTION = MemoryTool.get_tool_definition().description

# ── 记忆后端（懒构建 + 缓存）──────────────────────────────
_memory_backend: Any | None = None


def _make_capability_caller() -> Any | None:
    """从内核注入的 tool-executor 句柄构造 capability_caller（async fn `(method, params)`）。

    唯一后端 = hindsight（retain/recall 经 tool-executor.invoke）。句柄未注入
    返回 None。
    """
    try:
        handle = plugin.get_capability("tool-executor")
    except KeyError:
        return None
    return bind_capability_caller(handle, "tool-executor")


def _build_memory_backend() -> Any | None:
    """构建 HindsightBackend；能力缺失/构建失败时返回 None（工具降级，不崩溃）。"""
    caller = _make_capability_caller()
    if caller is None:
        logger.warning(
            "[memory] 未注入 tool-executor/service-registry 能力，记忆后端不可用"
        )
        return None
    try:
        from backend import get_memory_backend  # noqa: PLC0415

        return get_memory_backend(
            config=plugin.get_config() or {},
            capability_caller=caller,
        )
    except Exception as e:
        logger.warning("[memory] 记忆后端构建失败 | error=%s", e)
        return None


def _get_memory_backend() -> Any | None:
    """懒构建并缓存记忆后端（成功后幂等；失败不锁死，下次调用重试）。

    capability 句柄在 initialize 握手注入，早于首条工具调用；但空能力
    sidecar（boot 期无 router spawn）等异常形态下首次构建会失败——失败
    不缓存 None，下一次调用重试，避免一次竞态把后端永久判死。
    """
    global _memory_backend
    if _memory_backend is None:
        _memory_backend = _build_memory_backend()
    return _memory_backend


def _owner_from_inputs(inputs: dict[str, Any]) -> str | None:
    """从内核注入参数提取可信会话身份（bash/tool.py::_owner_from_inputs 同款）。

    优先级：_owner > session_id > thread_id > workspace > project_root，
    全部缺失返回 None。刻意**不含** user_id——那是客户端可伪造的参数，
    作为身份即开门给 IDOR。
    """
    for key in ("_owner", "session_id", "thread_id", "workspace", "project_root"):
        value = inputs.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


@plugin.tool(
    name="memory",
    schema=_MEMORY_SCHEMA,
    description=_MEMORY_DESCRIPTION,
)
async def memory(**kwargs: dict[str, Any]) -> dict[str, Any]:
    # IDOR 防护接线（B6）：从内核注入参数解析可信身份后注入工具；
    # 无注入时 MemoryTool 对敏感 action（store/import/update/delete）明确拒绝。
    t = MemoryTool(memory_backend=_get_memory_backend())
    t.set_trusted_user_id(_owner_from_inputs(kwargs))
    result = await t.execute(kwargs)
    # 失败信封必须显式带 success=False（ADR 2026-09-28 收编契约）：裸
    # {"error": ...} 会被归一层包成 success 伪信封，再撞 output_schema
    # （required: success）fail-closed，真错误被 schema 错掩蔽。
    return result.output if result.success else {"success": False, "error": result.error}


# ── HTTP 面：脚本/运维导入入口（auth=user；可信身份=内核注入头）──────────────
from _root_api import (  # noqa: E402
    decode_body as _decode_body,
    json_response as _json_response,
    ok as _ok,
)

_HTTP_PREFIX = "/ext/memory_tool"
_USER_HEADER = "x-agentos-user"


def _header_value(headers: dict[str, str], name: str) -> str:
    """大小写不敏感取请求头（内核注入小写键，透传键大小写不定）。"""
    for key, value in headers.items():
        if key.lower() == name:
            return str(value).strip()
    return ""


async def _handle_import_text(raw_body: str, headers: dict[str, str]) -> dict[str, Any]:
    """POST /ext/memory_tool/import_text：经 MemoryTool 把文本作为知识入库。

    身份只认内核注入的 ``x-agentos-user``，缺失即 403——写库身份不接受调用方
    自报。返回 200（成功，含 degraded 部分成功）/ 400（请求体不合契约）/
    503（后端失败，error 带真实原因）。
    """
    user_id = _header_value(headers, _USER_HEADER)
    if not user_id:
        return _ok(_json_response({"error": "missing trusted identity"}, 403))
    try:
        body = _decode_body(raw_body, strict_object=True)
    except ValueError as exc:
        return _ok(_json_response({"error": str(exc)}, 400))
    content = body.get("content")
    name = body.get("name")
    if not isinstance(content, str) or not content.strip():
        return _ok(_json_response({"error": "content must be a non-empty string"}, 400))
    if not isinstance(name, str) or not name.strip():
        return _ok(_json_response({"error": "name must be a non-empty string"}, 400))
    t = MemoryTool(memory_backend=_get_memory_backend())
    t.set_trusted_user_id(user_id)
    result = await t.execute({"action": "import_text", "content": content, "name": name})
    if not result.success:
        return _ok(_json_response({"success": False, "error": result.error}, 503))
    return _ok(_json_response(result.output, 200))


@plugin.tool(
    name="http.handle",
    schema={
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "method": {"type": "string"},
            "plugin_id": {"type": "string"},
            "raw_body": {"type": "string"},
            "headers": {"type": "object"},
            "query": {"type": "object"},
        },
    },
    description="HTTP endpoint handler for /ext/memory_tool/** (memory import)",
)
async def http_handle(
    path: str = "",
    method: str = "GET",
    plugin_id: str = "",
    raw_body: str = "",
    headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
) -> dict[str, Any]:
    """按 path 分发到记忆导入端点；未命中 404。"""
    if path == f"{_HTTP_PREFIX}/import_text" and method == "POST":
        return await _handle_import_text(raw_body, headers or {})
    return _ok(_json_response({"error": "not found", "path": path}, 404))


if __name__ == "__main__":
    plugin.run()
