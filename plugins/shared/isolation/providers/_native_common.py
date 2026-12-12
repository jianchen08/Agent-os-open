"""双原生 provider 共享基座（linux_native ↔ wsl_native 逐字等价面单源）。

承载两 provider 逐函数对照确认真等价的部分（WP-E 榜单 #7 人工确认面，CD-P
收敛）：容器级 level/status、操作分派、文件操作三态（read/write/exists，
argv 尾段经 ``_sandbox_argv_tail`` 钩子下沉各后端）、bridge env 注入、输出
解码。断言面由两 provider 各自测试车道钉死（argv 形状/错误消息逐字断言）。

以下面两后端机制不同（有意为之，不进本基座，CD-P 对照留档）：可用性探测
（bwrap 自检 vs wsl 发行版/用户/沙箱校验）、create 收养与容错路径（wsl 有
D6② 存在性未知 + mkdir 假失败复核补建 + 工具链种子；linux 全本地确定性）、
执行 argv 构建（bwrap 沙箱模板 vs wsl -d/-u/--cd/env 传输前缀）、working_dir
映射（宿主真实路径 vs workspace_wsl + 挂载形态归一 + 相对路径处理）、运行时
env（--setenv 字典 vs env K=V 对 + BASH_ENV/RUSTUP/CARGO）、Popen 超时杀树
（纪律相同，但杀树函数按模块绑定，超时测试按各 provider 模块打桩）。
"""

from __future__ import annotations

import json
import os
from typing import Any

from providers.base import IsolationProvider

from agentos_plugin_sdk.isolation_types import (
    EnvironmentStatus,
    ExecutionResult,
    IsolationLevel,
)


class NativeProviderBase(IsolationProvider):
    """linux_native/wsl_native 共享基座：等价面方法单源，argv 尾段钩子下沉。"""

    def get_level(self) -> IsolationLevel:
        return IsolationLevel.CONTAINER

    async def get_environment_status(self, env_id: str) -> EnvironmentStatus:
        """环境状态：原生环境无运行态（随用随起），登记即 READY。"""
        if env_id in self._environments:
            return EnvironmentStatus.READY
        return EnvironmentStatus.STOPPED

    async def execute_in_environment(
        self,
        env_id: str,
        operation: dict[str, Any],
    ) -> ExecutionResult:
        """在环境中执行操作（一次性进程，无常驻环境可寻址）。"""
        env = self._environments.get(env_id)
        if not env:
            return ExecutionResult(success=False, output=None, error=f"环境不存在: {env_id}")
        if env.status == EnvironmentStatus.ERROR.value:
            return ExecutionResult(
                success=False,
                output=None,
                error=str(env.provider_info.get("error", "环境处于错误状态")),
            )

        op_type = operation.get("type")
        if op_type == "command":
            return await self._exec(operation)
        if op_type == "file_operation":
            return await self._file_op(operation)
        return ExecutionResult(success=False, output=None, error=f"不支持的操作类型: {op_type}")

    async def _file_op(self, operation: dict[str, Any]) -> ExecutionResult:
        """文件操作：read/write/exists 语义与 DockerProvider 对齐。

        走沙箱 exec（而非宿主直读直写）：写域由各后端隔离模板强制，宿主侧
        不重抄边界逻辑（防两套边界漂移）；argv 尾段经 ``_sandbox_argv_tail``
        包上各后端传输前缀。
        """
        op = operation.get("operation")
        # /workspace 约定路径由各后端映射层翻译到环境真实路径
        path = self._map_working_dir(str(operation.get("path", "")))
        try:
            if op == "read":
                rc, stdout, stderr = await self._popen_run(
                    self._sandbox_argv_tail(["cat", path]), timeout=10
                )
                if rc != 0:
                    return ExecutionResult(
                        success=False, output=None, error=f"读取失败: {self._decode(stderr)}"
                    )
                return ExecutionResult(success=True, output=self._decode(stdout))

            if op == "write":
                content = str(operation.get("content", ""))
                dir_path = path.rsplit("/", 1)[0] if "/" in path else "."
                encoded = json.dumps(content)
                rc, _, stderr = await self._popen_run(
                    self._sandbox_argv_tail(
                        [
                            "sh",
                            "-c",
                            "mkdir -p \"$1\" && python3 -c "
                            "'import json,sys; open(sys.argv[1],\"w\").write(json.loads(sys.argv[2]))' "
                            "\"$2\" \"$3\"",
                            "--",
                            dir_path,
                            path,
                            encoded,
                        ]
                    ),
                    timeout=10,
                )
                if rc != 0:
                    return ExecutionResult(
                        success=False, output=None, error=f"写入失败: {self._decode(stderr)}"
                    )
                return ExecutionResult(success=True, output=None)

            if op == "exists":
                result = await self._exec(
                    {"command": f"test -e {path} && echo yes || echo no"}
                )
                stdout = (result.output or {}).get("stdout", "")
                return ExecutionResult(success=True, output={"exists": "yes" in stdout})

            return ExecutionResult(success=False, output=None, error=f"不支持的文件操作: {op}")
        except Exception as e:
            return ExecutionResult(success=False, output=None, error=f"文件操作失败: {e}")

    def _bridge_env(self) -> dict[str, str]:
        """bridge 通路环境变量（与 DockerProvider._bridge_url_for_container 同源）。"""
        env: dict[str, str] = {}
        url = self._bridge_url or os.environ.get("AGENTOS_BRIDGE_URL") or ""
        if url:
            env["AGENTOS_BRIDGE_URL"] = url
        token = os.environ.get("AGENTOS_BRIDGE_TOKEN", "")
        if token:
            env["AGENTOS_BRIDGE_TOKEN"] = token
        return env

    @staticmethod
    def _decode(data: bytes | None) -> str:
        return (data or b"").decode("utf-8", errors="replace").strip()

    # ── 子类必须提供的面（机制各后端自持）────────────────────────

    def _sandbox_argv_tail(self, tail: list[str]) -> list[str]:
        """把文件操作 argv 尾段包上各后端传输前缀（linux: 沙箱模板 + --；
        wsl: wsl -d/-u --exec）。"""
        raise NotImplementedError

    async def _exec(self, operation: dict[str, Any]) -> ExecutionResult:
        raise NotImplementedError

    async def _popen_run(self, args: list[str], timeout: float) -> tuple[int, bytes, bytes]:
        raise NotImplementedError

    def _map_working_dir(self, working_dir: str | None) -> str:
        raise NotImplementedError
