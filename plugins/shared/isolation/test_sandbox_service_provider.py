# @feature: FP-EXEC 沙箱服务插件 | @ci: python-coverage
"""SandboxServiceProvider 回归：能力探测、环境下发 endpoint、失败面。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_THIS_DIR = Path(__file__).resolve().parent
_ISOLATION_DIR = _THIS_DIR.parent
for _d in (str(_ISOLATION_DIR), str(_ISOLATION_DIR / "providers")):
    if _d not in sys.path:
        sys.path.insert(0, _d)

from providers.sandbox_service_provider import SandboxServiceProvider  # noqa: E402

from agentos_plugin_sdk.isolation_types import (  # noqa: E402
    EnvironmentStatus,
    IsolationContext,
    IsolationLevel,
    TaskType,
)


def _context(task_id: str = "t-1") -> IsolationContext:
    return IsolationContext(
        task_id=task_id,
        task_type=TaskType.ATOMIC,
        is_root_task=True,
        isolation_level=IsolationLevel.CONTAINER,
    )


def _caller(capabilities: dict[str, Any], endpoint: dict[str, Any]) -> Any:
    async def _call(method: str, params: dict[str, Any]) -> Any:
        assert params == {}
        if method == "capabilities":
            return capabilities
        if method == "endpoint":
            return endpoint
        raise AssertionError(f"unexpected method {method}")

    return _call


def test_unavailable_without_caller() -> None:
    provider = SandboxServiceProvider()
    ok, reason = asyncio.run(provider.is_available())
    assert ok is False
    assert "未注入" in (reason or "")


def test_capabilities_gate_availability() -> None:
    ok, _ = asyncio.run(
        SandboxServiceProvider(
            _caller({"available": False, "backends": []}, {"url": "ws://127.0.0.1:1"})
        ).is_available()
    )
    assert ok is False
    ok, reason = asyncio.run(
        SandboxServiceProvider(
            _caller(
                {"available": True, "backends": [{"name": "bwrap", "available": False}]},
                {"url": "ws://127.0.0.1:1"},
            )
        ).is_available()
    )
    assert ok is False
    assert "无可用沙箱后端" in (reason or "")
    ok, reason = asyncio.run(
        SandboxServiceProvider(
            _caller(
                {"available": True, "backends": [{"name": "bwrap", "available": True}]},
                {"url": "ws://127.0.0.1:1"},
            )
        ).is_available()
    )
    assert ok is True
    assert reason is None


def test_create_environment_exposes_exec_backend() -> None:
    provider = SandboxServiceProvider(
        _caller(
            {"available": True, "backends": [{"name": "bwrap", "available": True}]},
            {"url": "ws://127.0.0.1:7777", "transport": "websocket"},
        )
    )
    env = asyncio.run(provider.create_environment(_context()))
    assert env.provider_type == "sandbox_service"
    assert env.level == IsolationLevel.CONTAINER
    assert env.provider_info["exec_backend"] == {
        "backend": "sandbox_service",
        "endpoint": "ws://127.0.0.1:7777",
    }
    assert env.provider_info["endpoint"] == "ws://127.0.0.1:7777"
    assert asyncio.run(provider.get_environment_status(env.env_id)) == EnvironmentStatus.READY
    assert asyncio.run(provider.destroy_environment(env.env_id)) is True
    assert asyncio.run(provider.get_environment_status(env.env_id)) == EnvironmentStatus.STOPPED


def test_create_environment_rejects_missing_endpoint() -> None:
    provider = SandboxServiceProvider(
        _caller(
            {"available": True, "backends": [{"name": "bwrap", "available": True}]},
            {"success": False, "error": "执行器未启动"},
        )
    )
    with pytest.raises(RuntimeError, match="endpoint"):
        asyncio.run(provider.create_environment(_context()))


def test_execute_in_environment_is_explicitly_unsupported() -> None:
    provider = SandboxServiceProvider()
    result = asyncio.run(provider.execute_in_environment("env-1", {"type": "command"}))
    assert result.success is False
    assert "执行器协议" in (result.error or "")


def test_manager_factory_uses_provider_when_enabled() -> None:
    from manager import _create_providers_from_config

    caller = _caller(
        {"available": True, "backends": [{"name": "bwrap", "available": True}]},
        {"url": "ws://127.0.0.1:8888"},
    )
    providers = _create_providers_from_config(
        {"host": {"enabled": True}, "sandbox_service": {"enabled": True}},
        sandbox_service_caller=caller,
    )
    assert isinstance(providers[IsolationLevel.CONTAINER], SandboxServiceProvider)
