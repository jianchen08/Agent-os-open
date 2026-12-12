"""MCP 服务端——将 7 个内置工具封装为 MCP 服务。

使用 agentos-plugin-sdk 的 AgentOSPlugin 注册全部工具，
通过 stdin/stdout JSON-RPC 与 Rust 内核 McpClient 对接。
"""

from __future__ import annotations

from typing import Any

from agentos_plugin_sdk import AgentOSPlugin

from agentos_builtin_tools.fs_tools import (
    COPY_FILE_SCHEMA,
    CREATE_DIRECTORY_SCHEMA,
    DELETE_FILE_SCHEMA,
    FILE_READ_OUTPUT_SCHEMA,
    FILE_READ_SCHEMA,
    FILE_WRITE_OUTPUT_SCHEMA,
    FILE_WRITE_SCHEMA,
    MOVE_FILE_SCHEMA,
    copy_file,
    create_directory,
    delete_file,
    file_read,
    file_write,
    move_file,
)
from agentos_builtin_tools.search_tool import ENHANCED_SEARCH_SCHEMA, enhanced_search

# LLM 可见描述（与 plugin.json 同文镜像；改动须两处同刀）
FILE_READ_DESCRIPTION = (
    "读文件；路径是目录时返回条目列表（名称/类型/大小）。"
    "读文件、列目录、看图都用本工具，不要用 Shell 代替。"
    "图片（png/jpeg/gif/webp/bmp）与 docx/pdf 可直接读。"
    "返回原文不带行号；大文件用 offset/limit/tail 只取需要的窗口。"
)


def create_plugin() -> AgentOSPlugin:
    """创建包含全部 7 个工具的 AgentOSPlugin 实例。"""
    plugin = AgentOSPlugin("agentos-builtin-tools")

    plugin.register_tool(
        "file_read", FILE_READ_SCHEMA, file_read, FILE_READ_DESCRIPTION,
        output_schema=FILE_READ_OUTPUT_SCHEMA,
    )
    plugin.register_tool(
        "file_write", FILE_WRITE_SCHEMA, file_write,
        "写入/编辑文件。覆盖已有文件或做局部替换前先 file_read 取原文；"
        "成功即落盘，不要再 file_read 回验。",
        output_schema=FILE_WRITE_OUTPUT_SCHEMA,
    )
    plugin.register_tool(
        "enhanced_search", ENHANCED_SEARCH_SCHEMA, enhanced_search,
        "搜文件内容或文件名。自动跳过 node_modules/.git/target 等依赖与构建产物目录，"
        "要搜它们就把 path 指到该目录。超时只回已遍历到的部分：空结果≠文件不存在，"
        "先缩小 path 或调大 timeout_seconds 重搜。"
        "省 token：只要位置就设 context_lines=0，命中多时用 file_pattern 收窄或调小 max_results。",
    )
    plugin.register_tool(
        "create_directory", CREATE_DIRECTORY_SCHEMA, create_directory, "创建目录（已存在视为成功）"
    )
    plugin.register_tool("copy_file", COPY_FILE_SCHEMA, copy_file, "复制文件或目录")
    plugin.register_tool("move_file", MOVE_FILE_SCHEMA, move_file, "移动/重命名文件或目录")
    plugin.register_tool("delete_file", DELETE_FILE_SCHEMA, delete_file, "删除文件或目录")

    @plugin.on_load
    async def _on_load(_params: dict[str, Any]) -> None:
        """注入授权名单服务调用方（T6a：project.load_zones，project_manager 直连）。"""
        from agentos_builtin_tools import fs_tools

        async def _zones_caller(method: str, args: dict[str, Any]) -> dict[str, Any]:
            handle = plugin.get_capability("project")
            return await handle.call(method, args)

        fs_tools.set_zones_service_caller(_zones_caller)

        # 图像切分服务调用方（R20 定稿：multimodal.split_image，原图+分块一次
        # 注入的像素面单点；服务降级由 fs_tools 侧按原样单图兜底）。
        async def _split_caller(
            base64_data: str, mime_type: str, max_pixels: int
        ) -> dict[str, Any]:
            handle = plugin.get_capability("multimodal")
            return await handle.call(
                "split_image",
                {"base64_data": base64_data, "mime_type": mime_type, "max_pixels": max_pixels},
            )

        fs_tools.set_split_image_caller(_split_caller)

    @plugin.on_unload
    async def _on_unload(_params: dict[str, Any]) -> None:
        """摘除授权名单/图像切分服务调用方（防卸载窗口期残留句柄）。"""
        from agentos_builtin_tools import fs_tools

        fs_tools.set_zones_service_caller(None)
        fs_tools.set_split_image_caller(None)

    return plugin


def run() -> None:
    """启动 MCP 服务端。"""
    create_plugin().run()


# 工具注册表——供测试直接调用
TOOL_REGISTRY = {
    "file_read": (FILE_READ_SCHEMA, file_read),
    "file_write": (FILE_WRITE_SCHEMA, file_write),
    "enhanced_search": (ENHANCED_SEARCH_SCHEMA, enhanced_search),
    "create_directory": (CREATE_DIRECTORY_SCHEMA, create_directory),
    "copy_file": (COPY_FILE_SCHEMA, copy_file),
    "move_file": (MOVE_FILE_SCHEMA, move_file),
    "delete_file": (DELETE_FILE_SCHEMA, delete_file),
}
