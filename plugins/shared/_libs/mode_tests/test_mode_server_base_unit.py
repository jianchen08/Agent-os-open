# @feature: FP-0.2.二 模式体系测试补标 | @ci: python-coverage
"""mode_server_base 骨架基面直调单测（基面扩展批的纯新增面）。

消费侧契约（五 mode 包 server.py / rp_common 薄壳委托）由本目录既有套件
执法（panel live / capability paths / servers gaps / panel pages）；本文件补
基面函数直调可达、消费套件触不到的分支，并锁存 parse_body / json_response
与 http_json 的两处现状语义差（非法 JSON 回 {} 不抛、dumps 不带 default=str）。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sys
from collections.abc import Callable
from typing import Any

import pytest

_SHARED_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _SHARED_ROOT not in sys.path:
    sys.path.insert(0, _SHARED_ROOT)

from _libs.mode_server_base import (  # noqa: E402
    call_provider,
    dispatch_task,
    install_kernel_read_providers,
    json_response,
    norm_messages,
    parse_body,
    reset_providers,
    set_provider,
)

pytestmark = pytest.mark.unit

_UNIT_LOGGER = "mode_server_base_unit"


def _make_registrar(registered: dict[str, Any]) -> Callable[[str, Any], None]:
    """注册收集器：把基面注册回调收进 dict 供断言。"""

    def _register(name: str, fn: Any) -> None:
        registered[name] = fn

    return _register


# ── provider 读数桥（状态由调用方持有）──────────────────────────────────────────


def test_set_provider_overwrites_and_rearms_warn() -> None:
    """重复注入以后者为准；重新注册清除 warn-once 挂起标记。"""
    providers: dict[str, Any] = {}
    warned: set[str] = set()
    set_provider(providers, warned, "a", "first")
    set_provider(providers, warned, "a", "second")
    assert providers["a"] == "second"
    warned.add("a")
    set_provider(providers, warned, "a", "third")
    assert "a" not in warned


def test_reset_providers_clears_both() -> None:
    providers: dict[str, Any] = {"a": "x"}
    warned: set[str] = {"a"}
    reset_providers(providers, warned)
    assert providers == {}
    assert warned == set()


def test_call_provider_success_passes_kwargs_through() -> None:
    """已注入 provider 按名调用，kwargs 全量透传，返回值原样。"""
    seen: dict[str, Any] = {}

    async def _messages(pipeline_id: str, limit: int | None = None) -> Any:
        seen["pipeline_id"] = pipeline_id
        seen["limit"] = limit
        return [{"role": "user"}]

    providers: dict[str, Any] = {"messages": _messages}
    out = asyncio.run(
        call_provider(providers, set(), logging.getLogger(_UNIT_LOGGER), "messages", pipeline_id="p-1", limit=3)
    )
    assert out == [{"role": "user"}]
    assert seen == {"pipeline_id": "p-1", "limit": 3}


def test_call_provider_missing_degrades_empty_and_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    """未注入 → 返回 [] 并 warn 一次；同名单二连调不再追加告警。"""
    providers: dict[str, Any] = {}
    warned: set[str] = set()
    with caplog.at_level(logging.WARNING, logger=_UNIT_LOGGER):
        first = asyncio.run(call_provider(providers, warned, logging.getLogger(_UNIT_LOGGER), "pipeline-state"))
        second = asyncio.run(call_provider(providers, warned, logging.getLogger(_UNIT_LOGGER), "pipeline-state"))
    assert first == []
    assert second == []
    missing = [r for r in caplog.records if "未注入" in r.getMessage()]
    assert len(missing) == 1
    assert "pipeline-state" in missing[0].getMessage()


def test_call_provider_exception_degrades_empty_and_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    """provider 抛异常 → 降级 [] + warn 一次；重新注册 re-arm（再失败再告警一次）。"""

    async def _boom(**kwargs: Any) -> Any:
        raise RuntimeError("内核读数炸了")

    providers: dict[str, Any] = {"pipeline-state": _boom}
    warned: set[str] = set()
    with caplog.at_level(logging.WARNING, logger=_UNIT_LOGGER):
        assert asyncio.run(call_provider(providers, warned, logging.getLogger(_UNIT_LOGGER), "pipeline-state")) == []
        assert asyncio.run(call_provider(providers, warned, logging.getLogger(_UNIT_LOGGER), "pipeline-state")) == []
    fails_before = len([r for r in caplog.records if "调用失败" in r.getMessage()])
    assert fails_before == 1
    # 重新注册 re-arm：warn-once 只针对同一注册周期
    set_provider(providers, warned, "pipeline-state", _boom)
    with caplog.at_level(logging.WARNING, logger=_UNIT_LOGGER):
        asyncio.run(call_provider(providers, warned, logging.getLogger(_UNIT_LOGGER), "pipeline-state"))
    assert len([r for r in caplog.records if "调用失败" in r.getMessage()]) == fails_before + 1


# ── on_load 函数体（闭包族经假能力句柄真实执行）────────────────────────────────


class _FakeHandle:
    """能力句柄替身：按方法名回放预置结果并记录调用。"""

    def __init__(self, results: dict[str, Any]):
        self._results = results
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        self.calls.append((method, params or {}))
        value = self._results.get(method, [])
        if isinstance(value, Exception):
            raise value
        return value


class _FakePlugin:
    """get_capability 替身（记录能力名，回放假句柄）。"""

    def __init__(self, handles: dict[str, _FakeHandle]):
        self._handles = handles
        self.cap_names: list[str] = []

    def get_capability(self, name: str) -> Any:
        self.cap_names.append(name)
        return self._handles[name]


def test_install_kernel_read_providers_registers_three_closures() -> None:
    """注册 pipeline-state / messages / tool-executor 三闭包；get_capability 惰性解析。"""
    plugin = _FakePlugin(
        {
            "pipeline-state": _FakeHandle({}),
            "service-registry": _FakeHandle({}),
            "tool-executor": _FakeHandle({}),
        }
    )
    registered: dict[str, Any] = {}
    install_kernel_read_providers(plugin, _make_registrar(registered))
    assert sorted(registered) == ["messages", "pipeline-state", "tool-executor"]
    assert plugin.cap_names == [], "注册期不取能力（调用时惰性解析）"

    rows = asyncio.run(registered["pipeline-state"]())
    assert rows == []
    assert plugin.cap_names == ["pipeline-state"]


def test_install_state_rows_non_list_degrades_empty() -> None:
    """state 取数闭包：非 list 返回值 → []。"""
    plugin = _FakePlugin({"pipeline-state": _FakeHandle({"list": "garbage"})})
    registered: dict[str, Any] = {}
    install_kernel_read_providers(plugin, _make_registrar(registered))
    assert asyncio.run(registered["pipeline-state"]()) == []


def test_install_messages_closure_limit_passthrough() -> None:
    """messages 闭包：limit 非空透传 int；缺省不携带 limit 键。"""
    plugin = _FakePlugin({"service-registry": _FakeHandle({"messages.list": [{"role": "user"}]})})
    registered: dict[str, Any] = {}
    install_kernel_read_providers(plugin, _make_registrar(registered))

    rows = asyncio.run(registered["messages"]("p-1", limit=3))
    assert rows == [{"role": "user"}]
    assert plugin._handles["service-registry"].calls[-1] == (
        "messages.list",
        {"pipeline_id": "p-1", "limit": 3},
    )

    asyncio.run(registered["messages"]("p-2"))
    assert plugin._handles["service-registry"].calls[-1] == ("messages.list", {"pipeline_id": "p-2"})


def test_install_invoke_closure_strips_capability_prefix() -> None:
    """invoke 闭包经 bind_capability_caller 剥能力前缀转交 handle.call。"""
    payload = {"tool_name": "task_submit", "args": {"goal_title": "x"}}
    plugin = _FakePlugin({"tool-executor": _FakeHandle({"invoke": {"data": {"task_id": "t1"}}})})
    registered: dict[str, Any] = {}
    install_kernel_read_providers(plugin, _make_registrar(registered))

    out = asyncio.run(registered["tool-executor"](payload))
    assert out == {"data": {"task_id": "t1"}}
    assert plugin._handles["tool-executor"].calls[-1] == ("invoke", payload)


# ── task_submit 派发体 ─────────────────────────────────────────────────────────


def test_dispatch_task_channel_missing_returns_error() -> None:
    out = asyncio.run(dispatch_task({}.get, {"goal_title": "x"}))
    assert out == {"error": "任务派发通道不可用（tool-executor 能力未注入）"}


def test_dispatch_task_raise_passthrough_and_missing_id() -> None:
    """通道抛错 → error 透传；返回缺任务 id / 非 dict 结果 → error 如实回报。"""

    async def _boom(payload: dict[str, Any]) -> Any:
        raise RuntimeError("executor 炸了")

    out = asyncio.run(dispatch_task(lambda _name: _boom, {"a": 1}))
    assert "task_submit 调用失败" in out["error"]
    assert "executor 炸了" in out["error"]

    async def _no_id(payload: dict[str, Any]) -> Any:
        return {"data": {"ok": True}}

    out = asyncio.run(dispatch_task(lambda _name: _no_id, {}))
    assert "未返回任务 id" in out["error"]

    async def _nonsense(payload: dict[str, Any]) -> Any:
        return "not-a-dict"

    out = asyncio.run(dispatch_task(lambda _name: _nonsense, {}))
    assert "未返回任务 id" in out["error"]


def test_dispatch_task_success_and_id_fallback() -> None:
    """成功路径回 {"task_id": ...}；载荷键 task_id 缺席时回退 id 键。"""
    sent: dict[str, Any] = {}

    async def _ok(payload: dict[str, Any]) -> Any:
        sent.update(payload)
        return {"data": {"task_id": "t1"}}

    out = asyncio.run(dispatch_task(lambda _name: _ok, {"goal_title": "x"}))
    assert out == {"task_id": "t1"}
    assert sent == {"tool_name": "task_submit", "args": {"goal_title": "x"}}

    async def _alt_id(payload: dict[str, Any]) -> Any:
        return {"data": {"id": "t2"}}

    out = asyncio.run(dispatch_task(lambda _name: _alt_id, {}))
    assert out == {"task_id": "t2"}


# ── HTTP 响应封装 ──────────────────────────────────────────────────────────────


def test_json_response_shape_roundtrip_and_cjk() -> None:
    payload = {"error": "面板", "n": 1}
    resp = json_response(payload, status=404)
    assert resp["status"] == 404
    assert resp["headers"] == {"Content-Type": "application/json; charset=utf-8"}
    assert resp["body_encoding"] == "base64"
    body = base64.b64decode(resp["body"]).decode("utf-8")
    assert json.loads(body) == payload
    assert "面板" in body  # ensure_ascii=False：CJK 原文直出


def test_json_response_default_status_200() -> None:
    assert json_response({})["status"] == 200


@pytest.mark.parametrize(
    ("raw_body", "expected"),
    [
        pytest.param("", {}, id="empty_body"),
        pytest.param('{"issue_text": "fix", "deep": true}', {"issue_text": "fix", "deep": True}, id="raw_json"),
        pytest.param(
            base64.b64encode(json.dumps({"card_id": "c1"}).encode()).decode(),
            {"card_id": "c1"},
            id="base64_json",
        ),
        pytest.param(base64.b64encode(b"<html>not json</html>").decode(), {}, id="base64_non_json"),
        pytest.param("{not-json", {}, id="invalid_json"),
        pytest.param("[1, 2]", {}, id="raw_top_level_list"),
        pytest.param(base64.b64encode(b"[1, 2]").decode(), {}, id="base64_top_level_list"),
        pytest.param("null", {}, id="raw_null"),
        pytest.param("   ", {}, id="whitespace_only"),
        pytest.param("not-json-at-all", {}, id="plain_garbage"),
    ],
)
def test_parse_body_matrix(raw_body: str, expected: dict[str, Any]) -> None:
    assert parse_body(raw_body) == expected


def test_parse_body_invalid_json_differs_from_http_json_decode_body() -> None:
    """锁存现状语义差：非法 JSON 回 {}；共享根 http_json.decode_body 同输入抛 ValueError。"""
    from http_json import decode_body  # noqa: E402 —— 共享根裸名（本目录在共享根树内）

    with pytest.raises(ValueError, match="invalid JSON body"):
        decode_body("{not-json")
    assert parse_body("{not-json") == {}


# ── messages 归一 ──────────────────────────────────────────────────────────────


def test_norm_messages_projects_fields_and_skips_garbage() -> None:
    rows: list[Any] = [
        "garbage",
        42,
        {"role": "assistant", "content_preview": "正文", "status": "done", "created_at": "t1", "extra": "x"},
    ]
    out = norm_messages(rows)
    assert out == [{"role": "assistant", "content": "正文", "status": "done", "created_at": "t1"}]


def test_norm_messages_non_list_and_missing_fields() -> None:
    assert norm_messages(None) == []
    assert norm_messages("not-a-list") == []
    assert norm_messages([{"role": 3}]) == [
        {"role": "3", "content": "", "status": "", "created_at": ""}
    ]
