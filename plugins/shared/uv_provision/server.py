#!/usr/bin/env python3
"""uv_provision 服务端——纯接口适配层（MCP wire = tools/call）。

核心逻辑全部在 uv_provision_core.py（stdlib-only，可脱离内核单测）；本文件只做
SDK 服务注册与参数面适配。服务名与 plugin.json capabilities.services 声明逐字
对应（内核按声明比对，漂移即剔除）。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from agentos_plugin_sdk.bootstrap import bootstrap_plugin

bootstrap_plugin(__file__)  # 插件目录 + plugins/shared 根入 sys.path

from uv_provision_core import ProvisionService  # noqa: E402

from agentos_plugin_sdk import AgentOSPlugin  # noqa: E402

logger = logging.getLogger(__name__)
plugin = AgentOSPlugin("uv_provision")

_service: ProvisionService | None = None


def get_service() -> ProvisionService:
    """懒构建并缓存服务单例（线程安全缺省初始化；env 缺省继承进程环境）。"""
    global _service
    if _service is None:
        _service = ProvisionService()
    return _service


def reset_service_for_test(service: ProvisionService | None = None) -> None:
    """测试注入缝：替换/清空单例（生产路径不调用）。"""
    global _service
    _service = service


async def provision_handler(plugin_id: str, plugin_dir: str) -> dict[str, Any]:
    """供给一个插件的 venv（provision 字段驱动的单一供给主体）。"""
    return get_service().provision(plugin_id, Path(plugin_dir))


async def status_handler(plugin_id: str | None = None) -> dict[str, Any]:
    """查询供给四态账本（building/copying/hit/failed）。"""
    return get_service().status(plugin_id)


plugin.tool(
    name="uv_provision.provision",
    schema={
        "type": "object",
        "properties": {
            "plugin_id": {"type": "string", "description": "目标插件 id"},
            "plugin_dir": {
                "type": "string",
                "description": "目标插件目录绝对路径（含 plugin.json 与 uv.lock）",
            },
        },
        "required": ["plugin_id", "plugin_dir"],
    },
    description=(
        "供给一个插件的 venv：读目标 manifest 的 provision 字段驱动"
        "（uv=缓存键化构建；shared-host=校验 _host 免建；缺省=noop）"
    ),
    output_schema={
        "type": "object",
        "properties": {
            "outcome": {"type": "string"},
            "plugin_id": {"type": "string"},
            "error": {"type": "string"},
        },
        "required": ["outcome", "plugin_id"],
    },
)(provision_handler)

plugin.tool(
    name="uv_provision.status",
    schema={
        "type": "object",
        "properties": {"plugin_id": {"type": "string"}},
    },
    description="查询供给四态账本（building/copying/hit/failed，可重放事件）",
    output_schema={
        "type": "object",
        "properties": {
            "plugin_id": {"type": "string"},
            "states": {"type": "array", "items": {"type": "string"}},
            "events": {"type": "array", "items": {"type": "object"}},
        },
    },
)(status_handler)

if __name__ == "__main__":
    plugin.run()
