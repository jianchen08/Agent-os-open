# @feature: FP-0.2.〇 管道引擎 | @ci: python-coverage
"""Bridge CDP 探活 loopback 直连（缺陷B 防复发）。

修复前断点（2026-11-27 实测）：``browser_runtime._http_get_json`` 用裸
``urllib.request.urlopen`` 探测本机调试端口；用户环境常驻全局 http_proxy
时 urllib 默认 ProxyHandler 接管该请求，``no_proxy`` 的 ``127.*`` 通配语法
不被识别（后缀匹配语义）→ loopback 探活被代理劫持 → 浏览器被误判死亡
反复拉起（撞 profile 锁 exit 21）→ 直播页「浏览器运行时不可用」。
修复：CDP HTTP 探活显式空 ProxyHandler 直连。

防拟合：真实本地 HTTP 服务（http.server 起活端点）+ 代理环境/无代理环境
两组输入 + 非 JSON 内容对照组（None 路径不受改动影响）。
"""

from __future__ import annotations

import http.server
import json
import threading
from typing import Any

import pytest

pytestmark = pytest.mark.unit


class _CdpStubHandler(http.server.BaseHTTPRequestHandler):
    """模拟 CDP /json/version：返回一段 JSON（Chrome 探活形态）。"""

    def do_GET(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler 契约
        if self.path == "/json/version":
            body = json.dumps({"Browser": "Chrome/149.0.7827.55"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/json/notjson":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "3")
            self.end_headers()
            self.wfile.write(b"abc")
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args: Any) -> None:  # 静默测试输出
        return


@pytest.fixture
def cdp_stub_server() -> str:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CdpStubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    thread.join(timeout=5)


def _load_runtime() -> Any:
    """以裸名加载 browser_runtime（与 Bridge server 平铺 import 同构）。"""
    import importlib.util
    import sys
    from pathlib import Path

    plugin_dir = Path(__file__).resolve().parent
    cached = sys.modules.get("browser_runtime")
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(
        "browser_runtime", plugin_dir / "browser_runtime.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["browser_runtime"] = module
    spec.loader.exec_module(module)
    return module


class TestCdpProbeNoProxy:
    def test_probe_reaches_loopback_under_http_proxy(self, cdp_stub_server, monkeypatch) -> None:
        """全局 http_proxy 指向死端口时 CDP 探活仍直连 loopback 拿到 JSON。

        修复前：urlopen 按 env 代理劫持 loopback → 死代理连接失败 → 返回
        None（浏览器被误判未就绪）。修复后：空 ProxyHandler 直连成功。
        """
        runtime = _load_runtime()
        # 代理指向必然拒连的死端口（loopback 上无人监听的高位端口）
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
        monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)

        result = runtime._http_get_json(f"{cdp_stub_server}/json/version", timeout=3)
        assert result is not None, "代理环境下 CDP 探活必须仍可达（浏览器不再被误判死亡）"
        assert result["Browser"].startswith("Chrome/")

    def test_probe_without_proxy_env_unchanged(self, cdp_stub_server, monkeypatch) -> None:
        """无代理环境行为不变（直连本就可达——修复不得破坏既有路径）。"""
        runtime = _load_runtime()
        for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
            monkeypatch.delenv(key, raising=False)
        result = runtime._http_get_json(f"{cdp_stub_server}/json/version", timeout=3)
        assert result is not None
        assert result["Browser"].startswith("Chrome/")

    def test_non_json_body_still_returns_none(self, cdp_stub_server, monkeypatch) -> None:
        """对照组：非 JSON 响应仍走 None（ValueError 路径不受改动影响）。"""
        runtime = _load_runtime()
        monkeypatch.delenv("http_proxy", raising=False)
        result = runtime._http_get_json(f"{cdp_stub_server}/json/notjson", timeout=3)
        assert result is None
