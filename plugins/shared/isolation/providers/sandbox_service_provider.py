"""Codex 执行器沙箱提供者（`sandbox_service` 插件，FP-EXEC B2）。

隔离服务的一种：环境不建容器，命令执行统一交给 `sandbox_service` 暴露的
Codex 执行器（本地回环 WebSocket）。本 provider 负责：

- 可用性：经 `sandbox.capabilities` 服务查执行器与沙箱后端；
- 环境：创建虚拟隔离环境，`provider_info["exec_backend"]` 下发
  `{"backend": "sandbox_service", "endpoint": <ws url>}`，命令插件凭此经
  执行器协议执行（不再走 docker/wsl 本地包装）；
- 生命周期：环境销毁只做登记清理（执行器进程随沙箱插件卸载退出）。

`call_service` 由 isolation 插件在 on_load 注入（`plugin.get_capability("sandbox")`）。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from providers.base import IsolationProvider

from agentos_plugin_sdk.isolation_types import (
    EnvironmentStatus,
    ExecutionResult,
    IsolationContext,
    IsolationEnvironment,
    IsolationLevel,
)

logger = logging.getLogger(__name__)


class SandboxServiceProvider(IsolationProvider):
    """Codex 执行器承载的 CONTAINER 槽位后端。"""

    def __init__(self, call_service: Any | None = None):
        self._call_service = call_service
        self._environments: dict[str, IsolationEnvironment] = {}
        self._endpoint: str | None = None

    def get_level(self) -> IsolationLevel:
        return IsolationLevel.CONTAINER

    async def _call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if self._call_service is None:
            raise RuntimeError("sandbox_service caller 未注入（插件未装载或能力未声明）")
        return await self._call_service(method, params or {})

    async def is_available(self) -> tuple[bool, str | None]:
        try:
            capabilities = await self._call("capabilities")
        except Exception as exc:  # noqa: BLE001 —— 不可达即不可用（fail-closed）
            return False, f"sandbox.capabilities 不可达: {exc}"
        if not isinstance(capabilities, dict):
            return False, "sandbox.capabilities 返回非映射"
        if not capabilities.get("available"):
            return False, "Codex 执行器未就绪"
        backends = capabilities.get("backends")
        if not isinstance(backends, list) or not any(
            isinstance(item, dict) and item.get("available") for item in backends
        ):
            return False, "无可用沙箱后端"
        return True, None

    async def create_environment(
        self,
        context: IsolationContext,
        container_name: str | None = None,
    ) -> IsolationEnvironment:
        available, reason = await self.is_available()
        if not available:
            raise RuntimeError(f"sandbox_service 不可用: {reason}")
        endpoint_payload = await self._call("endpoint")
        url = endpoint_payload.get("url") if isinstance(endpoint_payload, dict) else None
        if not isinstance(url, str) or not url.startswith("ws://"):
            raise RuntimeError(f"sandbox.endpoint 未返回执行器地址: {endpoint_payload!r}")
        self._endpoint = url
        now = datetime.now(UTC).isoformat()
        env_id = f"sandbox-{container_name or context.task_id}"
        env = IsolationEnvironment(
            env_id=env_id,
            level=IsolationLevel.CONTAINER,
            provider_type="sandbox_service",
            status=EnvironmentStatus.READY.value,
            context=context,
            provider_info={
                "exec_backend": self.exec_backend_info(url),
                "endpoint": url,
            },
            created_at=now,
            last_used_at=now,
        )
        self._environments[env_id] = env
        logger.info(
            "[SandboxServiceProvider] 环境就绪 | env=%s | endpoint=%s", env_id, url
        )
        return env

    def exec_backend_info(self, endpoint: str | None = None) -> dict[str, Any]:
        """命令插件消费的执行后端描述（与 wsl_native/linux_native 同形）。"""
        return {
            "backend": "sandbox_service",
            "endpoint": endpoint or self._endpoint or "",
        }

    async def destroy_environment(self, env_id: str, success: bool = True) -> bool:
        self._environments.pop(env_id, None)
        return True

    async def execute_in_environment(
        self, env_id: str, operation: dict[str, Any]
    ) -> ExecutionResult:
        return ExecutionResult(
            success=False,
            output=None,
            error="sandbox_service 不承接 execute_in_environment：命令由 shell 工具经执行器协议执行",
        )

    async def get_environment_status(self, env_id: str) -> EnvironmentStatus:
        env = self._environments.get(env_id)
        if env is None:
            return EnvironmentStatus.STOPPED
        return EnvironmentStatus(env.status)
