"""file_viewer_docs 服务端（声明式文档/表格查看器）

用途：承载 ``contributes.file_viewers`` 声明的两类查看器渲染页——

1. ``plugin.json`` 的 ``contributes.file_viewers`` 声明 ``.pdf/.docx/.pptx`` →
   文档页（pdf.js / docx-preview / pptx-preview 内联渲染 + 页内批注），
   ``.xlsx/.xlsm/.xls`` → 表格页（@e965/xlsx 内联解析 + 只读表格）；
   前端 ``fileViewerRegistry.loadFileViewers`` 装载后即路由到本插件（优先级
   插件声明 > 内置表），host 零硬编码（ADR 2026-10-24-file-viewer-declarative）。

2. 渲染件以 vendor 自包含 bundle 内嵌进页面（无外链、无出网）——webview 沙箱
   CSP ``connect-src 'none'``，插件页拿不到宿主 token，**文件字节不走本插件后端
   取流**：宿主（openFile 链路）经既有 workspace 插件 ``binary=1`` 真字节端点取流
   后，随 ``file.open`` 下行事件注入页面（structured clone 传 ArrayBuffer）。
   本后端只做两件事：按 dispatcher 契约伺服两个静态页（body base64 回写）。

供页契约与 `file_viewer_table` 同款（合宿宿主 `http.handle` 注册）。
"""

from __future__ import annotations

import base64
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from agentos_plugin_sdk import AgentOSPlugin

plugin = AgentOSPlugin("file_viewer_docs")

_PAGES_DIR = os.path.dirname(os.path.abspath(__file__))

_HTTP_HANDLE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "method": {"type": "string"},
        "plugin_id": {"type": "string"},
        "raw_body": {"type": "string"},
        "headers": {"type": "object", "additionalProperties": {"type": "string"}},
        "query": {"type": "object", "additionalProperties": {"type": "string"}},
    },
}

# path 尾段 → 页面文件（只允许白名单内的两个静态页，无路径拼接面）
_PAGE_BY_SUFFIX: dict[str, str] = {
    "/page/document": "page_document.html",
    "/page/table": "page_table.html",
}


def handle(path: str = "", method: str = "GET") -> dict:
    """serve 包内静态页（dispatcher 契约：body base64 原样回写）。"""
    page_name = None
    for suffix, name in _PAGE_BY_SUFFIX.items():
        if method == "GET" and path.endswith(suffix):
            page_name = name
            break
    if page_name is None:
        return {"status": 404, "headers": {}, "body": "", "body_encoding": "utf-8"}
    with open(os.path.join(_PAGES_DIR, page_name), "rb") as fh:  # noqa: PTH123
        body = fh.read()
    return {
        "status": 200,
        "headers": {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"},
        "body": base64.b64encode(body).decode("ascii"),
        "body_encoding": "base64",
    }


def create_plugin() -> AgentOSPlugin:
    """注册 http.handle（供页运行面），幂等。"""
    plugin.register_tool(
        "http.handle",
        _HTTP_HANDLE_SCHEMA,
        handle,
        "HTTP endpoint handler for /ext/file_viewer_docs/page/document|table",
    )
    return plugin


create_plugin()


def run() -> None:
    """启动 MCP 服务端。"""
    plugin.run()


if __name__ == "__main__":
    run()
