# @feature: FP-0.2.多设备目录树 fs-tree 端点单层列举契约 | @ci: python-coverage
"""workspace 插件端点超时预算契约（问题 C 根因修复回归测试）。

用户实测「文件树加载失败 endpoint timeout」：内核 http_dispatcher 按端点
timeout_ms 预算杀慢请求回 504。file-tree / fs-tree / file-content 三个端点
曾声明 timeout_ms=5000——低于内核启动装配/繁忙期实测停顿（constants/api.ts
AUTH_LOGIN_TIMEOUT 注释：单次 25s、≥60s 零字节），正常负载下的单层列举也
可能在停顿窗口内被 5s 预算误杀。

契约：文件面端点（树列举 + 内容读取）的超时预算必须 ≥ 前端全局
API_TIMEOUT（30000ms，frontend/src/constants/api.ts）——后端预算短于前端
等待时，前端拿到的永远是后端 504 而非自己的超时语义，重试与文案都失真。
"""

from __future__ import annotations

import json
from pathlib import Path

PLUGIN_JSON = Path(__file__).resolve().parent / "plugin.json"

# 与前端 API_TIMEOUT 同源（frontend/src/constants/api.ts API_TIMEOUT = 30000）
FRONTEND_API_TIMEOUT_MS = 30000

# 文件面端点：树列举（workspace:// 懒加载 / fsbrowse:// 多端）与内容读取
FILE_SURFACE_ROUTES = (
    "workspaces_file_tree",
    "workspaces_fs_tree",
    "workspaces_file_content_get",
)


def _routes_by_id() -> dict[str, dict]:
    data = json.loads(PLUGIN_JSON.read_text(encoding="utf-8"))
    return {r["route_id"]: r for r in data["http_endpoints"]}


def test_file_surface_endpoints_timeout_budget_covers_frontend_wait() -> None:
    routes = _routes_by_id()
    for route_id in FILE_SURFACE_ROUTES:
        route = routes[route_id]
        assert route["timeout_ms"] >= FRONTEND_API_TIMEOUT_MS, (
            f"{route_id} timeout_ms={route['timeout_ms']} 低于前端 API_TIMEOUT="
            f"{FRONTEND_API_TIMEOUT_MS}——后端先超时回 504（endpoint timeout），"
            "用户侧只见英文原文（问题 C 实报）。预算须 ≥ 前端全局等待。"
        )
