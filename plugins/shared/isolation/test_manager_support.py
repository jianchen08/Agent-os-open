# @feature: FP-0.2.〇 管道引擎 | @vision: V3 可嵌入 | @ci: none-local
"""isolation manager 双测试文件共享装配（test_isolation_manager ↔ test_manager_branches）。

仅测试面共享：由同目录两个测试文件裸名 import（pytest prepend 把本目录注入
sys.path）；文件名带 test_ 前缀以匹配 coverage omit `*/test_*.py`（测试装配不进
产品覆盖率测量），模块本体无可收集用例，不含产品运行时面。

承载两文件逐条同构的部分（断言/装配语义与拆分前一致）：
- sys.modules 伪依赖注入（_libs.isolation_decider/providers.*/hardware_profile/tasks.types 全集，
  含 manager.py 顶层导入的 external_docker/sandbox_service/mxc_native——branches
  侧原缺前三者，两文件组合单独跑时 manager.py:24 顶层导入 ModuleNotFoundError，
  全车道靠他文件泄漏进 sys.modules 的真模块侥幸通过；本模块统一为全集）；
- manager.py 唯一模块名装载（isolation_manager_test，每测新建隔离单例/锁状态）；
- 伪 Provider / 伪 docker 容器与 client / 伪任务仓储 / ScriptedProvider /
  _SplitRepo / manager 构造捷径 / 任务行与聚合行读面替身。

FakeContainer 取两侧超集（branches 的 exec_run/remove_error/cid 形态）：manager
侧用例不触碰这些面，属性惰性，行为兼容。
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from enum import Enum
from pathlib import Path
from typing import Any

from agentos_plugin_sdk.isolation_types import (
    EnvironmentStatus,
    ExecutionResult,
    IsolationContext,
    IsolationEnvironment,
    IsolationLevel,
    TaskType,
)

_PLUGIN_DIR = Path(__file__).resolve().parent  # plugins/shared/isolation/

STUB_KEYS = (
    "_libs.isolation_decider",
    "providers",
    "providers.base",
    "providers.docker_provider",
    "providers.external_docker_provider",
    "providers.host_provider",
    "providers.sandbox_service_provider",
    "providers.wsl_native_provider",
    "providers.linux_native_provider",
    "providers.mxc_native_provider",
    "hardware_profile",
    "tasks",
    "tasks.types",
)


def save_modules(keys: tuple[str, ...]) -> dict[str, Any]:
    """快照 sys.modules 指定键（配合 restore_modules 做测试后恢复）。"""
    return {k: sys.modules.get(k) for k in keys}


def restore_modules(saved: dict[str, Any]) -> None:
    """把 save_modules 的快照写回 sys.modules（原缺席的键弹出）。"""
    for key, value in saved.items():
        if value is None:
            sys.modules.pop(key, None)
        else:
            sys.modules[key] = value


def install_stubs() -> None:
    """注入 manager.py 顶层导入面的全部伪依赖模块（测试期间安装）。"""
    # decider（真源 = _libs/isolation_decider.py，桩按真源模块名安装）
    decider = types.ModuleType("_libs.isolation_decider")

    class IsolationUnrecoverableError(Exception):
        pass

    class IsolationDecider:
        def __init__(self, policy: Any | None = None) -> None:
            self._policy = policy or types.SimpleNamespace(
                isolation=IsolationLevel.HOST, approval=True
            )

        async def decide(self, tool_name=None, tool_category=None, available_providers=None) -> Any:
            return self._policy

    decider.IsolationDecider = IsolationDecider
    decider.IsolationUnrecoverableError = IsolationUnrecoverableError
    sys.modules["_libs.isolation_decider"] = decider

    # providers 包
    providers_pkg = types.ModuleType("providers")
    providers_pkg.__path__ = []
    sys.modules["providers"] = providers_pkg

    base_mod = types.ModuleType("providers.base")

    class IsolationProvider:
        pass

    base_mod.IsolationProvider = IsolationProvider
    sys.modules["providers.base"] = base_mod

    docker_mod = types.ModuleType("providers.docker_provider")

    class DockerProvider:
        _NAMESPACE_DESYNC_MARKERS = (
            "error executing setns",
            "oci runtime exec failed",
            "unable to start container process",
        )
        _IO_ERROR_MARKERS = ("input/output error",)

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            # 记录构造参数,供顶层 _create_providers_from_config 测试断言
            self._config = kwargs.get("config", {})

        @classmethod
        def _is_namespace_desync_error(cls, err: str | bytes | None) -> bool:
            if not err:
                return False
            if isinstance(err, bytes):
                err = err.decode("utf-8", errors="replace")
            low = err.lower()
            return any(m in low for m in cls._NAMESPACE_DESYNC_MARKERS)

        @classmethod
        def _is_io_error(cls, err: str | bytes | None) -> bool:
            if not err:
                return False
            if isinstance(err, bytes):
                err = err.decode("utf-8", errors="replace")
            low = err.lower()
            return any(m in low for m in cls._IO_ERROR_MARKERS)

        def _is_wsl_docker(self) -> bool:
            return False

        def _resolve_mount_path(self, workspace: str | None) -> str | None:
            return workspace

    docker_mod.DockerProvider = DockerProvider
    sys.modules["providers.docker_provider"] = docker_mod

    host_mod = types.ModuleType("providers.host_provider")

    class HostProvider:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

    host_mod.HostProvider = HostProvider
    sys.modules["providers.host_provider"] = host_mod

    # external_docker（TB 外部容器通道）：manager 顶层 import PROVIDER_TYPE 与类
    external_mod = types.ModuleType("providers.external_docker_provider")

    class ExternalDockerProvider:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

    external_mod.ExternalDockerProvider = ExternalDockerProvider
    external_mod.PROVIDER_TYPE = "external_docker"
    sys.modules["providers.external_docker_provider"] = external_mod

    # sandbox_service（Codex 执行器沙箱通道）：manager 顶层 import 类符号。
    sandbox_mod = types.ModuleType("providers.sandbox_service_provider")

    class SandboxServiceProvider:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._config = kwargs.get("config", {})

    sandbox_mod.SandboxServiceProvider = SandboxServiceProvider
    sys.modules["providers.sandbox_service_provider"] = sandbox_mod

    wsl_mod = types.ModuleType("providers.wsl_native_provider")

    class WslNativeProvider:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._config = kwargs.get("config", {})

    wsl_mod.WslNativeProvider = WslNativeProvider
    sys.modules["providers.wsl_native_provider"] = wsl_mod

    linux_mod = types.ModuleType("providers.linux_native_provider")

    class LinuxNativeProvider:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._config = kwargs.get("config", {})

    linux_mod.LinuxNativeProvider = LinuxNativeProvider
    sys.modules["providers.linux_native_provider"] = linux_mod

    mxc_mod = types.ModuleType("providers.mxc_native_provider")

    class MxcNativeProvider:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._config = args[0] if args else kwargs.get("config", {})

        def registered_profiles(self) -> dict[str, str]:
            return {"linux-bash": "wslc", "native-win": "processcontainer"}

        def env_name_suffix(self, metadata: dict[str, Any]) -> str:
            profile = str((metadata or {}).get("execution_profile") or "linux-bash")
            return "" if profile == "linux-bash" else f"--{profile}"

    mxc_mod.MxcNativeProvider = MxcNativeProvider
    sys.modules["providers.mxc_native_provider"] = mxc_mod

    # hardware_profile
    hp = types.ModuleType("hardware_profile")
    hp.get_resource_profile = lambda: {
        "max_environments": 3,
        "container_memory": "256m",
        "container_cpus": "0.25",
        "memory_swap": "256m",
        "pids_limit": 64,
        "max_concurrent_tasks": 3,
        "tier": "test",
    }
    sys.modules["hardware_profile"] = hp

    # tasks.types（manager._load_active_workspace_keys 依赖 TaskStatus）
    tasks_pkg = types.ModuleType("tasks")
    tasks_pkg.__path__ = []
    sys.modules["tasks"] = tasks_pkg

    class TaskStatus(str, Enum):
        PENDING = "pending"
        RUNNING = "running"
        COMPLETED = "completed"
        FAILED = "failed"
        STOPPED = "stopped"
        TIMEOUT = "timeout"
        CANCELLED = "cancelled"

    tasks_types = types.ModuleType("tasks.types")
    tasks_types.TaskStatus = TaskStatus
    sys.modules["tasks.types"] = tasks_types


def load_manager() -> Any:
    """动态加载 manager.py（每次新建，隔离模块级单例/锁状态）。"""
    mod_name = "isolation_manager_test"
    if mod_name in sys.modules:
        del sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, _PLUGIN_DIR / "manager.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def async_return(value: Any) -> Any:
    async def _fake(*args: Any, **kwargs: Any) -> Any:
        return value

    return _fake


class FakeProvider:
    """duck-typed 隔离提供者：行为可配置。"""

    def __init__(
        self,
        level: IsolationLevel,
        available: bool = True,
        status: EnvironmentStatus = EnvironmentStatus.READY,
    ) -> None:
        self.level = level
        self._available = available
        self._status = status
        self._environments: dict[str, IsolationEnvironment] = {}
        self.created: list[IsolationEnvironment] = []
        self.destroyed: list[tuple[str, bool]] = []
        self.executed: list[tuple[str, dict]] = []
        # 依次弹出的执行结果队列；空 → 默认成功
        self._exec_results: list[ExecutionResult] = []
        self._destroy_result = True
        self._create_error: Exception | None = None
        self._status_override: EnvironmentStatus | None = None

    async def is_available(self) -> tuple[bool, str]:
        return self._available, ("" if self._available else "unavailable")

    async def create_environment(self, context: IsolationContext, container_name: str | None = None) -> IsolationEnvironment:
        if self._create_error:
            raise self._create_error
        env = IsolationEnvironment(
            env_id=container_name or f"env-{len(self.created)}",
            level=self.level,
            provider_type="fake",
            status=EnvironmentStatus.READY.value,
            context=context,
        )
        self._environments[env.env_id] = env
        self.created.append(env)
        return env

    async def execute_in_environment(self, env_id: str, operation: dict) -> ExecutionResult:
        self.executed.append((env_id, operation))
        if self._exec_results:
            return self._exec_results.pop(0)
        return ExecutionResult(success=True, output={"stdout": "ok"}, metadata={})

    async def destroy_environment(self, env_id: str, success: bool = True) -> bool:
        self.destroyed.append((env_id, success))
        self._environments.pop(env_id, None)
        return self._destroy_result

    async def get_environment_status(self, env_id: str) -> EnvironmentStatus:
        return self._status_override or self._status


class ScriptedProvider(FakeProvider):
    """按脚本执行的 provider：create/exec 依序抛错或返回（None = 正常成功）。"""

    def __init__(
        self,
        level: IsolationLevel,
        create_script: tuple[Any, ...] = (),
        exec_script: tuple[Any, ...] = (),
    ) -> None:
        super().__init__(level)
        self._create_script = list(create_script)
        self._exec_script = list(exec_script)

    async def create_environment(
        self, context: IsolationContext, container_name: str | None = None
    ) -> IsolationEnvironment:
        if self._create_script:
            item = self._create_script.pop(0)
            if isinstance(item, Exception):
                raise item
        return await super().create_environment(context, container_name=container_name)

    async def execute_in_environment(self, env_id: str, operation: dict) -> ExecutionResult:
        if self._exec_script:
            item = self._exec_script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return await super().execute_in_environment(env_id, operation)


class FakeContainer:
    """伪 docker 容器：状态/挂载/探针/异常均可配置（两侧超集形态）。"""

    def __init__(
        self,
        name: str,
        status: str = "exited",
        mounts: list[dict] | None = None,
        start_error: Exception | None = None,
        stop_error: Exception | None = None,
        remove_error: Exception | None = None,
        exec_results: list[tuple[int, bytes]] | None = None,
        exec_error: Exception | None = None,
        cid: str = "cid-1",
    ) -> None:
        self.name = name
        self.status = status
        self.attrs = {"Mounts": mounts or []}
        self.id = cid
        self.started = False
        self.stopped = False
        self.removed = False
        self._start_error = start_error
        self._stop_error = stop_error
        self._remove_error = remove_error
        self._exec_results = exec_results or []
        self._exec_error = exec_error

    def start(self, **kwargs: Any) -> None:
        if self._start_error:
            raise self._start_error
        self.started = True
        self.status = "running"

    def stop(self, timeout: int = 5) -> None:
        if self._stop_error:
            raise self._stop_error
        self.stopped = True
        self.status = "stopped"

    def remove(self, **kwargs: Any) -> None:
        if self._remove_error:
            raise self._remove_error
        self.removed = True

    def reload(self) -> None:
        pass

    def exec_run(self, cmd: list[str], **kwargs: Any) -> tuple[int, bytes]:
        if self._exec_error is not None:
            raise self._exec_error
        if self._exec_results:
            return self._exec_results.pop(0)
        return (0, b"")


class FakeContainerCollection:
    """模拟 docker 的 containers 集合（.list / .get）。"""

    def __init__(self, containers: list[FakeContainer]) -> None:
        self._containers = containers

    def list(self, all: bool = True) -> list[FakeContainer]:
        return list(self._containers)

    def get(self, name: str) -> FakeContainer:
        import docker.errors as de

        for c in self._containers:
            if c.name == name:
                return c
        raise de.NotFound("no such container")


class FakeDockerClient:
    def __init__(self, containers: list[FakeContainer] | None = None) -> None:
        self._containers = containers or []
        self.containers = FakeContainerCollection(self._containers)
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeTaskRepo:
    """同时支持 _load_active_workspace_keys（list_all 只读快照）与
    _resolve_workspace_key（.get(task_id)）的伪任务仓储（公共面形态）。"""

    def __init__(self, tasks: dict[str, Any]) -> None:
        self._tasks = tasks

    def list_all(self) -> list[Any]:
        return list(self._tasks.values())

    def get(self, task_id: str) -> Any:
        return self._tasks.get(task_id)


class SplitRepo:
    """get() 可用但无公共任务快照接口的伪仓储（模拟任务存储加载失败）。"""

    def __init__(self, getmap: dict[str, Any]) -> None:
        self._getmap = getmap

    def get(self, task_id: str) -> Any:
        return self._getmap.get(task_id)


def make_manager(
    mod: Any,
    providers: dict[IsolationLevel, Any] | None = None,
    policy: Any | None = None,
) -> Any:
    """构造带伪 provider/decider 的 IsolationManager。

    默认决策策略与真实 decider 一致：CONTAINER 隔离、无需审批。
    """
    if providers is None:
        providers = {
            IsolationLevel.HOST: FakeProvider(IsolationLevel.HOST),
            IsolationLevel.CONTAINER: FakeProvider(IsolationLevel.CONTAINER),
        }
    if policy is None:
        policy = types.SimpleNamespace(isolation=IsolationLevel.CONTAINER, approval=False)
    decider_cls = sys.modules["_libs.isolation_decider"].IsolationDecider
    return mod.IsolationManager(providers=providers, decider=decider_cls(policy))


def ready_env(
    level: IsolationLevel = IsolationLevel.CONTAINER, env_id: str = "cua-ws-a"
) -> IsolationEnvironment:
    return IsolationEnvironment(
        env_id=env_id,
        level=level,
        provider_type="fake",
        status=EnvironmentStatus.READY.value,
        context=IsolationContext(task_id="t1", task_type=TaskType.ATOMIC, isolation_level=level),
    )


def active_repo(*active_ws: str) -> FakeTaskRepo:
    """构造含活跃任务与一个终态任务的伪 task_repository。"""
    tasks: dict[str, Any] = {}
    for i, ws in enumerate(active_ws):
        tasks[f"task-{i}"] = types.SimpleNamespace(
            status=sys.modules["tasks.types"].TaskStatus.RUNNING,
            metadata={"ws_meta": {"path": f"/proj/{ws}"}},
        )
    # 一个终态任务（不应计入活跃）
    tasks["task-terminal"] = types.SimpleNamespace(
        status=sys.modules["tasks.types"].TaskStatus.COMPLETED,
        metadata={"ws_meta": {"path": "/proj/done-ws"}},
    )
    return FakeTaskRepo(tasks)


def task_row(pipeline_id: str, ws_path: str | None = None) -> dict[str, Any]:
    """构造 pipeline_state 聚合行（``task.ws_meta`` 坐标可选）。"""
    row: dict[str, Any] = {"pipeline_id": pipeline_id}
    if ws_path is not None:
        row["task.ws_meta"] = {"path": ws_path}
    return row


def state_rows(rows: list[dict[str, Any]]) -> Any:
    """伪 pipeline_state 聚合行读面（async () -> list[dict] 契约形态）。"""

    async def _provide() -> list[dict[str, Any]]:
        return list(rows)

    return _provide
