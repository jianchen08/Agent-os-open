"""任务轨迹时间线读面的 HTTP 入口：三个只读端点 `/ext/task_trajectory/**`。

分发形态与 monitoring 同款：内核把声明的端点经 ``http.handle`` 工具转发进来
（query 是字符串字典），插件取内核注入的身份头（``x-agentos-tenant``）作租户、
把入站 ``authorization`` 原样转给库读契约复权。库读能力未注入（握手未完成/
存储驱动不是 SQLite）时不发任何查询，直接走 503 ``storage_unavailable``。

响应与错误形状按方案 §3.1/§3.5：成功 ``_root_api.ok(json_response(payload))``
带 ``Cache-Control: no-store``；错误是同族形态多一个 ``reason`` 字段；任何失败
都不返回 200 加空数据。
"""

from __future__ import annotations

import logging
from typing import Any

from agentos_plugin_sdk.bootstrap import bootstrap_plugin

_paths = bootstrap_plugin(__file__)  # 插件目录 + plugins/shared 根入 sys.path

import trajectory_service as service  # noqa: E402 — 平铺同目录模块（bootstrap 已插插件目录）
from _root_api import json_response as _json_response, ok as _ok  # noqa: E402

from agentos_plugin_sdk import AgentOSPlugin, CapabilityHandle  # noqa: E402

logger = logging.getLogger(__name__)
plugin = AgentOSPlugin("task_trajectory")

#: db-read 能力句柄（on_load 注入；None = 能力不可用，走 storage_unavailable）。
_db_read_handle: CapabilityHandle | None = None

_ROUTES = {
    "/ext/task_trajectory/overview",
    "/ext/task_trajectory/rounds",
    "/ext/task_trajectory/round",
}


@plugin.on_load
async def _on_load(params: dict[str, Any]) -> None:
    """取 db-read 能力句柄；未注入（单测环境/存储驱动不是 SQLite）时 handler 走 503。"""
    global _db_read_handle
    try:
        _db_read_handle = plugin.get_capability("db-read")
    except Exception as exc:  # noqa: BLE001 —— 显式降级到「能力未注入」契约面（503），不静默吞
        _db_read_handle = None
        logger.warning("[task_trajectory] db-read 能力未注入（库读不可用，端点回 storage_unavailable）: %s", exc)


def _db_read(authorization: str) -> service.DbRead | None:
    """按本次请求的凭证构造库读可调用对象；能力未注入时为 None。"""
    if _db_read_handle is None:
        return None

    async def call(face: str, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        call_params: dict[str, Any] = {"face": face, "sql": sql, "params": params}
        if authorization:
            call_params["_authorization"] = authorization
        return await _db_read_handle.call("query", call_params)

    return call


def _header_value(headers: dict[str, str] | None, name: str) -> str:
    """取内核注入的身份头值（内核 header key 已小写，大小写防御）。"""
    for key, value in (headers or {}).items():
        if isinstance(key, str) and key.lower() == name and value:
            return value
    return ""


def _no_store(payload: Any, status: int = 200) -> dict[str, Any]:
    """HttpHandleResponse，响应带 Cache-Control: no-store（方案 §3.1）。"""
    response = _json_response(payload, status)
    response["headers"]["Cache-Control"] = "no-store"
    return response


def _error(exc: service.TrajectoryError) -> dict[str, Any]:
    return _ok(
        _no_store({"error": {"code": str(exc.status), "message": exc.message, "reason": exc.reason}}, exc.status)
    )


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
    description="HTTP endpoint handler for /ext/task_trajectory/** (trajectory read side)",
)
async def http_handle(
    path: str = "",
    method: str = "GET",
    plugin_id: str = "",
    raw_body: str = "",
    headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
) -> dict[str, Any]:
    """按 path 分发到轨迹读面的三个只读端点。"""
    if path not in _ROUTES or method != "GET":
        return _ok(_no_store({"error": {"code": "404", "message": f"no route for {path}", "reason": "not_found"}}, 404))
    q = query or {}
    db_read = _db_read(_header_value(headers, "authorization"))
    tenant = _header_value(headers, "x-agentos-tenant")
    try:
        if path == "/ext/task_trajectory/overview":
            payload = await service.overview(db_read, tenant, q.get("task_id"), q.get("cursor"))
        elif path == "/ext/task_trajectory/rounds":
            payload = await service.rounds(
                db_read, tenant, q.get("task_id"), q.get("pipeline_id"), q.get("before_seq"), q.get("limit")
            )
        else:
            payload = await service.round_detail(
                db_read, tenant, q.get("task_id"), q.get("pipeline_id"), q.get("round_seq")
            )
    except service.TrajectoryError as exc:
        return _error(exc)
    except Exception as exc:  # noqa: BLE001 —— 未预期异常映射成契约错误（500 internal_error），不回栈
        logger.exception("task_trajectory %s failed: %s", path, exc)
        return _ok(_no_store({"error": {"code": "500", "message": "internal error", "reason": "internal_error"}}, 500))
    return _ok(_no_store(payload))


if __name__ == "__main__":
    plugin.run()
