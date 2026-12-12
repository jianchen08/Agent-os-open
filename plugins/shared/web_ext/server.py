#!/usr/bin/env python3
"""Web Operate 工具 MCP 服务端——接口适配层。"""
from __future__ import annotations

import os
from typing import Any

from agentos_plugin_sdk import AgentOSPlugin
from agentos_plugin_sdk.bootstrap import bootstrap_plugin

bootstrap_plugin(__file__)  # 插件目录 + plugins/shared 根入 sys.path

from _libs.tool_server_base import load_tool_class, tool_result_envelope  # noqa: E402

plugin = AgentOSPlugin("web_operate_tool")

_web_tool_cls: Any = None


def _load_web_tool() -> Any:
    """显式按文件路径加载本目录 tool.py 的 WebTool（合宿防遮蔽：裸名 ``tool``
    槽位被多成员争用，摘槽/还槽语义单源在 _libs helper）。"""
    global _web_tool_cls
    if _web_tool_cls is not None:
        return _web_tool_cls
    _web_tool_cls = load_tool_class(
        os.path.dirname(__file__), "web_operate_tool_impl", "WebTool"
    )
    return _web_tool_cls


@plugin.tool(
    name="web_operate",
    schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["get", "post", "fetch"],
                "default": "get",
                "description": (
                    "get=HTTP GET；post=HTTP POST（带 data）；fetch=抓网页提取正文"
                ),
            },
            "url": {
                "type": "string",
                "description": "目标 URL（http/https）",
            },
            "headers": {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": "请求头（可选）",
            },
            "data": {
                "type": ["object", "array"],
                "description": "请求体（仅 post），对象或数组，按 JSON 发送",
            },
            "params": {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": "URL 查询参数（可选），自动附加到 URL",
            },
            "timeout": {
                "type": "integer",
                "default": 30,
                "description": "超时秒数（默认 30）",
            },
            "extract_text": {
                "type": "boolean",
                "default": True,
                "description": (
                    "fetch 时去 HTML 标签只回纯文本（默认 true）；"
                    "false 回原始 HTML，可能很长"
                ),
            },
        },
        "required": ["url"],
    },
    description=(
        "HTTP 请求与网页抓取：get/post 发请求（JSON 自动解析、HTML 自动抽正文），"
        "fetch 抓网页。响应上限 10MB；内网/回环地址与黑名单域名会被拒。"
    ),
)
async def web_operate(**kwargs: dict[str, Any]) -> dict[str, Any]:
    t = _load_web_tool()()
    result = await t.execute(kwargs)
    # 失败信封显式 success=False（ADR 2026-09-28 收编契约）：本工具
    # output_schema required 含 status，裸 error 载荷缺 required 必撞校验红。
    return tool_result_envelope(result)

if __name__ == "__main__":
    plugin.run()
