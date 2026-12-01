# @feature: FP-0.2.可观测性 任务轨迹时间线·批1 M1 轨迹读面 | @vision: V1 可进化
"""任务轨迹读面的入口层测试：HTTP 分发（server.py）与 manifest 声明契约。

manifest 契约（方案 §3.1）不 import server，只读 plugin.json 与打包件：
系统类只读端点插件镜像 monitoring 的形态——requires_services 带 db-read、三个
GET 端点（auth: user、handler_capability: http.handle、超时 overview 60000 /
其余 30000）、不声明 contributes 与 ui_schema、pyproject 与 uv.lock 在位
（装机首启 frozen 自愈的交付闸要求）。

分发契约：http.handle 把内核转发的 query（字符串字典）与身份头交给用例函数，
把 TrajectoryError 映射成带 reason 的结构化错误体，所有响应带
Cache-Control: no-store；未知路径 404；库读能力未注入 503 storage_unavailable；
成功响应能原样 base64 解码回 JSON。库读用共享替身 FakeDbRead（真 SQL 落临时库）。
"""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.integration]

_PLUGIN_DIR = Path(__file__).resolve().parent.parent
for _path in (str(_PLUGIN_DIR), str(_PLUGIN_DIR.parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

pytest.importorskip("agentos_plugin_sdk")

from _libs.testing.db_read_fake import FakeDbRead  # noqa: E402 — 共享测试基建

TENANT = "default"
_TOKEN = "Bearer tok-default"
_OVERVIEW_KEYS = {
    "task_id",
    "unchanged",
    "cursor",
    "server_time_ms",
    "coverage",
    "unavailable_before_ms",
    "scope_truncated",
    "pipelines",
    "intervals",
    "runs",
    "summary",
}
_STEP = tuple[str, dict[str, Any], int]

_MOD_NAME = "task_trajectory_server"


def _load_server() -> Any:
    """动态加载 server.py（唯一模块名，隔离模块级单例；monitoring 同款）。"""
    if _MOD_NAME in sys.modules:
        del sys.modules[_MOD_NAME]
    spec = importlib.util.spec_from_file_location(_MOD_NAME, _PLUGIN_DIR / "server.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MOD_NAME] = module
    spec.loader.exec_module(module)
    return module


def _wire(module: Any, harness: Any) -> Any:
    """把共享替身接进 server 的 db-read 句柄缝，返回分发函数。"""

    async def handle(face: str, sql: str, params: dict[str, Any], _authorization: str = "") -> dict[str, Any]:
        # capability 入参字典整体进来：_authorization 是其中的身份键（server 侧拼装）。
        fake = FakeDbRead(harness.path, {_TOKEN: TENANT})
        return await fake.provider(face, sql, params, authorization=_authorization or _TOKEN)

    module._db_read_handle = type("Handle", (), {"call": staticmethod(lambda _method, params: handle(**params))})()
    return module.http_handle


async def _call(
    handle: Any, path: str, query: dict[str, str] | None = None, headers: dict[str, str] | None = None
) -> tuple[int, Any, dict[str, str]]:
    """一次分发：返回 (HTTP 状态码, 解码后的 JSON 体, 响应头)。"""
    result = await handle(path=path, method="GET", headers=headers or {}, query=query or {})
    assert result["success"] is True
    assert result["data"]["body_encoding"] == "base64"
    body = json.loads(base64.b64decode(result["data"]["body"]).decode("utf-8"))
    return int(result["data"]["status"]), body, result["data"]["headers"]


def _one_run() -> list[_STEP]:
    return [
        ("run_init", {"run_started_at": "x"}, 0),
        ("prepare", {}, 2),
        ("llm", {"llm_usage": {"input_tokens": 10, "output_tokens": 2, "cached_tokens": 4, "model": "m"}}, 9),
        ("post", {"core_type": "tool_execute", "router.last_response_text": "先看"}, 3),
        ("tool_input", {"schema_validated": [{"id": "c", "name": "bash", "args": {}, "arguments": "{}"}]}, 1),
        ("tool_exec", {"_executed_tool_calls": [{"id": "c", "name": "bash", "args": {}, "arguments": "{}"}]}, 30),
        ("post", {"core_type": "llm_call"}, 5),
        ("run_finalize", {"run_status": "completed"}, 1),
    ]


class TestManifestContract:
    """plugin.json 与打包件按方案 §3.1 声明（不 import server）。"""

    @staticmethod
    def _manifest() -> dict[str, Any]:
        return json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))

    def test_system_plugin_mirrors_the_monitoring_shape(self) -> None:
        manifest = self._manifest()
        assert manifest["id"] == "task_trajectory"
        assert (manifest["plugin_type"], manifest["language"], manifest["host_type"]) == ("system", "python", "sidecar")
        assert manifest["requires_services"] == ["db-read"]
        assert manifest["capabilities"]["tools"] == []  # http.handle 只在运行面注册，不进声明面
        assert "on_load" in manifest["capabilities"]["lifecycle_hooks"]
        assert "contributes" not in manifest
        assert "ui_schema" not in manifest
        assert manifest["entry"] == "python server.py"

    def test_three_read_only_endpoints_with_contract_timeouts(self) -> None:
        endpoints = {endpoint["path"]: endpoint for endpoint in self._manifest()["http_endpoints"]}
        assert set(endpoints) == {
            "/ext/task_trajectory/overview",
            "/ext/task_trajectory/rounds",
            "/ext/task_trajectory/round",
        }
        for path, endpoint in endpoints.items():
            assert endpoint["method"] == "GET"
            assert endpoint["auth"] == "user", path
            assert endpoint["handler_capability"] == "http.handle", path
        assert endpoints["/ext/task_trajectory/overview"]["timeout_ms"] == 60000
        assert {endpoints[p]["timeout_ms"] for p in endpoints if "overview" not in p} == {30000}

    def test_packaging_files_are_delivered(self) -> None:
        assert (_PLUGIN_DIR / "pyproject.toml").is_file()
        assert (_PLUGIN_DIR / "uv.lock").is_file()


class TestDispatch:
    """http.handle：路径分发、身份头、错误映射、no-store。"""

    async def test_overview_rounds_and_round_are_served_with_no_store(self, harness: Any) -> None:
        harness.db.pipeline("root", task_id="t-1", run_status="completed")
        harness.db.traces("root", _one_run())
        server = _load_server()
        handle = _wire(server, harness)
        headers = {"x-agentos-tenant": TENANT, "authorization": _TOKEN}

        status, overview, response_headers = await _call(
            handle, "/ext/task_trajectory/overview", {"task_id": "t-1"}, headers
        )
        assert (status, overview["task_id"], overview["unchanged"]) == (200, "t-1", False)
        assert set(overview) >= _OVERVIEW_KEYS
        assert response_headers["Cache-Control"] == "no-store"
        assert response_headers["Content-Type"].startswith("application/json")

        status, rounds, _ = await _call(
            handle, "/ext/task_trajectory/rounds", {"task_id": "t-1", "pipeline_id": "root", "limit": "100"}, headers
        )
        assert (status, rounds["pipeline_id"], [record["round_seq"] for record in rounds["rounds"]]) == (
            200,
            "root",
            [1],
        )

        status, detail, _ = await _call(
            handle, "/ext/task_trajectory/round", {"task_id": "t-1", "pipeline_id": "root", "round_seq": "1"}, headers
        )
        assert (status, detail["round_seq"], detail["narration"], detail["timing"]["tool_exec_ms"]) == (
            200,
            1,
            "先看",
            30,
        )

    async def test_trajectory_errors_carry_code_message_and_reason(self, harness: Any) -> None:
        harness.db.pipeline("root", task_id="t-1")
        server = _load_server()
        handle = _wire(server, harness)
        headers = {"x-agentos-tenant": TENANT, "authorization": _TOKEN}

        status, missing, headers400 = await _call(handle, "/ext/task_trajectory/overview", {}, headers)
        assert (status, missing["error"]["code"], missing["error"]["reason"]) == (400, "400", "invalid_task_id")
        assert "message" in missing["error"]
        assert "Cache-Control" in headers400
        assert {"intervals", "rounds", "summary"}.isdisjoint(missing)

        status, unknown_task, _ = await _call(handle, "/ext/task_trajectory/overview", {"task_id": "nope"}, headers)
        assert (status, unknown_task["error"]["reason"]) == (404, "task_not_found")

        status, invalid, _ = await _call(
            handle, "/ext/task_trajectory/round", {"task_id": "t-1", "pipeline_id": "root", "round_seq": "abc"}, headers
        )
        assert (status, invalid["error"]["reason"]) == (400, "invalid_round_seq")

    async def test_missing_tenant_is_403_without_any_query(self, harness: Any) -> None:
        harness.db.pipeline("root", task_id="t-1")
        server = _load_server()
        handle = _wire(server, harness)
        asked: list[str] = []

        async def spy(face: str, sql: str, params: dict[str, Any], **extra: Any) -> dict[str, Any]:
            asked.append(sql)
            raise AssertionError("缺租户时不发任何查询")

        server._db_read_handle = type("Handle", (), {"call": staticmethod(lambda _method, params: spy(**params))})()
        status, body, _ = await _call(handle, "/ext/task_trajectory/overview", {"task_id": "t-1"}, {})
        assert (status, body["error"]["reason"]) == (403, "missing_tenant")
        assert asked == []

    async def test_db_read_not_injected_is_storage_unavailable(self, harness: Any) -> None:
        server = _load_server()
        server._db_read_handle = None
        handle = server.http_handle
        status, body, _ = await _call(
            handle, "/ext/task_trajectory/overview", {"task_id": "t-1"}, {"x-agentos-tenant": TENANT}
        )
        assert (status, body["error"]["reason"], body["error"]["code"]) == (503, "storage_unavailable", "503")
        assert {"intervals", "rounds", "summary"}.isdisjoint(body)

    async def test_on_load_degrades_when_capability_is_missing(self, harness: Any) -> None:
        """装载期拿不到 db-read（存储驱动不是 SQLite 等）：降级到句柄 None，端点回 503。"""
        server = _load_server()

        def raise_missing(name: str) -> None:
            raise KeyError(f"capability {name} not found")

        monkey = pytest.MonkeyPatch()
        monkey.setattr(server.plugin, "get_capability", raise_missing)
        try:
            await server._on_load({})
        finally:
            monkey.undo()
        assert server._db_read_handle is None
        handle = server.http_handle
        status, body, _ = await _call(
            handle, "/ext/task_trajectory/overview", {"task_id": "t-1"}, {"x-agentos-tenant": TENANT}
        )
        assert (status, body["error"]["reason"]) == (503, "storage_unavailable")

    async def test_on_load_keeps_the_capability_handle_when_present(self, harness: Any) -> None:
        """能力在位（真实内核装载路径）：on_load 把句柄存下来，端点可用。"""
        server = _load_server()
        sentinel = object()
        monkey = pytest.MonkeyPatch()
        monkey.setattr(server.plugin, "get_capability", lambda name: {"db-read": sentinel}[name])
        try:
            await server._on_load({})
        finally:
            monkey.undo()
        assert server._db_read_handle is sentinel

    async def test_authorization_forwarded_only_when_present(self, harness: Any) -> None:
        """入站 authorization 原样进 capability 入参；缺失时不带这个键。"""
        harness.db.pipeline("root", task_id="t-1")
        harness.db.traces("root", _one_run())
        server = _load_server()
        seen: list[dict[str, Any]] = []

        async def handle(face: str, sql: str, params: dict[str, Any], **extra: Any) -> dict[str, Any]:
            seen.append(dict(extra))
            fake = FakeDbRead(harness.path, {_TOKEN: TENANT})
            return await fake.provider(face, sql, params, authorization=extra.get("_authorization") or _TOKEN)

        server._db_read_handle = type("Handle", (), {"call": staticmethod(lambda _method, params: handle(**params))})()
        anonymous_headers = {"x-agentos-tenant": TENANT}
        await _call(server.http_handle, "/ext/task_trajectory/overview", {"task_id": "t-1"}, anonymous_headers)
        await _call(
            server.http_handle,
            "/ext/task_trajectory/overview",
            {"task_id": "t-1"},
            {**anonymous_headers, "authorization": _TOKEN},
        )
        # 一次 overview 发多条查询：按「每次调用的查询是否带身份键」断言。
        with_key = [entry for entry in seen if "_authorization" in entry]
        without_key = [entry for entry in seen if not entry]
        assert len(with_key) + len(without_key) == len(seen)
        assert seen[0] == {}  # 无凭证的调用：capability 入参不带身份键
        assert with_key  # 带凭证的调用存在
        assert with_key[0] == {"_authorization": _TOKEN}  # 且凭证原样进 capability 入参

    async def test_unknown_path_and_method_are_404(self, harness: Any) -> None:
        server = _load_server()
        handle = server.http_handle
        status, body, _ = await _call(handle, "/ext/task_trajectory/nope", None, {"x-agentos-tenant": TENANT})
        assert (status, body["error"]["reason"]) == (404, "not_found")
        result = await handle(path="/ext/task_trajectory/overview", method="POST", headers={}, query={})
        assert result["data"]["status"] == 404

    async def test_db_read_breakage_is_storage_error(self, harness: Any) -> None:
        """库读调用抛错 → 503 storage_error（AC-TR-14）；不伪装成空数据。"""
        harness.db.pipeline("root", task_id="t-1")
        server = _load_server()
        handle = server.http_handle

        async def broken(face: str, sql: str, params: dict[str, Any], **extra: Any) -> dict[str, Any]:
            raise RuntimeError("通道异常")

        server._db_read_handle = type("Handle", (), {"call": staticmethod(lambda _method, params: broken(**params))})()
        status, body, _ = await _call(
            handle,
            "/ext/task_trajectory/overview",
            {"task_id": "t-1"},
            {"x-agentos-tenant": TENANT, "authorization": _TOKEN},
        )
        assert (status, body["error"]["reason"], body["error"]["code"]) == (503, "storage_error", "503")
        assert {"intervals", "rounds", "summary"}.isdisjoint(body)

    async def test_unexpected_exception_maps_to_internal_error(
        self, harness: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """服务层之外的意外异常 → 500 internal_error，不回栈、不回空数据。"""
        server = _load_server()
        handle = server.http_handle

        async def raiser(*args: Any) -> dict[str, Any]:
            raise RuntimeError("服务层意外")

        monkeypatch.setattr(server.service, "overview", raiser)
        status, body, _ = await _call(
            handle, "/ext/task_trajectory/overview", {"task_id": "t-1"}, {"x-agentos-tenant": TENANT}
        )
        assert (status, body["error"]["reason"], body["error"]["code"]) == (500, "internal_error", "500")
