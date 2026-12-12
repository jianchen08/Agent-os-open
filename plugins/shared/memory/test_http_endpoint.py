# @feature: FP-0.2.二 memory HTTP 导入端点 | @ci: python-coverage
"""memory 插件 HTTP 导入端点契约测试（POST /ext/memory_tool/import_text）。

契约：
- 身份只认内核注入的 ``x-agentos-user``（大小写不敏感），缺失 → 403 且不触后端；
- 请求体必须是对象且 ``content`` / ``name`` 为非空字符串，否则 400 且不触后端；
- 成功 → 200 + MemoryTool 成功载荷（``degraded`` 部分成功也算 200）；
- 后端失败 → 503 + 真实错误原因（不掩蔽）；
- 未知 path/method → 404。
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

_MOD_NAME = "memory_http_endpoint_test"
_IMPORT_PATH = "/ext/memory_tool/import_text"


def _load_server() -> Any:
    """动态加载 server.py（唯一模块名，隔离其他测试的同名装载）。"""
    if _MOD_NAME in sys.modules:
        del sys.modules[_MOD_NAME]
    spec = importlib.util.spec_from_file_location(_MOD_NAME, _PLUGIN_DIR / "server.py")
    assert spec is not None, "Cannot load server.py"
    assert spec.loader is not None, "Cannot load server.py"
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MOD_NAME] = module
    spec.loader.exec_module(module)
    return module


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _RecordingBackend:
    """记录 import_document 入参的假后端（外部依赖替身；断行为：身份与内容如实传到后端）。"""

    def __init__(
        self,
        result: dict[str, Any] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._result = result if result is not None else {"chunks_imported": 1}
        self._error = error

    async def import_document(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._result


def _raw(payload: Any) -> str:
    """按内核透传形态编码请求体（base64 JSON）。"""
    return base64.b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode("ascii")


def _call(
    server: Any,
    *,
    raw_body: str = "",
    headers: dict[str, str] | None = None,
    path: str = _IMPORT_PATH,
    method: str = "POST",
) -> tuple[int, dict[str, Any]]:
    """打一次 http.handle → (HTTP 状态, 响应体 dict)。"""
    out = _run(
        server.http_handle(
            path=path,
            method=method,
            raw_body=raw_body,
            headers=headers or {},
        )
    )
    assert out["success"] is True
    data = out["data"]
    body = base64.b64decode(data["body"]).decode("utf-8")
    return int(data["status"]), json.loads(body)


class TestImportTextEndpoint:
    def test_kernel_identity_and_content_reach_backend(self, monkeypatch) -> None:
        """成功路径：可信身份=内核注入头（大小写不敏感），content/name 原样传到后端。"""
        server = _load_server()
        backend = _RecordingBackend(result={"chunks_imported": 1, "knowledge_name": "01-x.md"})
        monkeypatch.setattr(server, "_memory_backend", backend)

        status, payload = _call(
            server,
            raw_body=_raw({"name": "01-x.md", "content": "第一章正文"}),
            headers={"X-AgentOS-User": "u-42", "x-agentos-tenant": "default"},
        )

        assert status == 200
        assert payload["success"] is True
        assert payload["chunks_imported"] == 1
        assert backend.calls == [
            {"user_id": "u-42", "text": "第一章正文", "name": "01-x.md"}
        ]

    def test_missing_identity_is_403_and_never_touches_backend(self, monkeypatch) -> None:
        """无身份头：403，且后端零调用（写库身份不接受调用方自报）。"""
        server = _load_server()
        backend = _RecordingBackend()
        monkeypatch.setattr(server, "_memory_backend", backend)

        status, payload = _call(
            server,
            raw_body=_raw({"name": "n", "content": "c"}),
            headers={"x-agentos-tenant": "default"},
        )

        assert status == 403
        assert "identity" in payload["error"]
        assert backend.calls == []

    @pytest.mark.parametrize(
        ("label", "raw_body"),
        [
            ("非 JSON", "这不是 JSON"),
            ("顶层数组", _raw(["n", "c"])),
            ("缺 content", _raw({"name": "n"})),
            ("content 空串", _raw({"name": "n", "content": "   "})),
            ("content 非字符串", _raw({"name": "n", "content": 123})),
            ("缺 name", _raw({"content": "c"})),
            ("name 非字符串", _raw({"name": 7, "content": "c"})),
            ("空请求体", ""),
        ],
    )
    def test_invalid_bodies_are_400_without_backend_call(
        self, monkeypatch, label: str, raw_body: str
    ) -> None:
        server = _load_server()
        backend = _RecordingBackend()
        monkeypatch.setattr(server, "_memory_backend", backend)

        status, payload = _call(server, raw_body=raw_body, headers={"x-agentos-user": "u-1"})

        assert status == 400, label
        assert isinstance(payload["error"], str), label
        assert payload["error"], label
        assert backend.calls == [], label

    def test_backend_exception_is_503_with_real_reason(self, monkeypatch) -> None:
        """后端抛错：503 + 真实原因直达调用方（装机降级形态）。"""
        server = _load_server()
        backend = _RecordingBackend(
            error=RuntimeError("hindsight 后端降级: hindsight not initialized")
        )
        monkeypatch.setattr(server, "_memory_backend", backend)

        status, payload = _call(
            server,
            raw_body=_raw({"name": "n", "content": "c"}),
            headers={"x-agentos-user": "u-1"},
        )

        assert status == 503
        assert payload["success"] is False
        assert "hindsight not initialized" in payload["error"]

    def test_backend_total_failure_is_503(self, monkeypatch) -> None:
        """后端回全失败（chunks_imported=0 + error）：503，不伪成功。"""
        server = _load_server()
        backend = _RecordingBackend(result={"chunks_imported": 0, "error": "bank not found"})
        monkeypatch.setattr(server, "_memory_backend", backend)

        status, payload = _call(
            server,
            raw_body=_raw({"name": "n", "content": "c"}),
            headers={"x-agentos-user": "u-1"},
        )

        assert status == 503
        assert payload["success"] is False
        assert "bank not found" in payload["error"]

    def test_partial_import_is_200_degraded(self, monkeypatch) -> None:
        """部分成功：200 + degraded=true + 失败短句（如实标注，不静默）。"""
        server = _load_server()
        backend = _RecordingBackend(
            result={"chunks_imported": 3, "knowledge_name": "n", "error": "chunk 7 failed"}
        )
        monkeypatch.setattr(server, "_memory_backend", backend)

        status, payload = _call(
            server,
            raw_body=_raw({"name": "n", "content": "c"}),
            headers={"x-agentos-user": "u-1"},
        )

        assert status == 200
        assert payload["success"] is True
        assert payload["degraded"] is True
        assert payload["chunks_imported"] == 3
        assert "chunk 7 failed" in payload["error"]

    @pytest.mark.parametrize(
        ("path", "method"),
        [
            ("/ext/memory_tool/import_file", "POST"),
            ("/ext/memory_tool/import_text", "GET"),
            ("/ext/other/import_text", "POST"),
        ],
    )
    def test_unknown_route_is_404(self, path: str, method: str) -> None:
        server = _load_server()
        status, payload = _call(
            server,
            raw_body=_raw({"name": "n", "content": "c"}),
            headers={"x-agentos-user": "u-1"},
            path=path,
            method=method,
        )
        assert status == 404
        assert payload["error"] == "not found"


class TestManifestDeclaration:
    def test_route_declared_user_auth_and_off_llm_surface(self) -> None:
        """清单声明：路由 auth=user + handler=http.handle；http.handle 不进 LLM 工具面。"""
        manifest = json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        routes = manifest["http_endpoints"]
        route = next(r for r in routes if r["path"] == _IMPORT_PATH)
        assert route["method"] == "POST"
        assert route["auth"] == "user"
        assert route["handler_capability"] == "http.handle"
        assert [t["name"] for t in manifest["capabilities"]["tools"]] == ["memory"]
