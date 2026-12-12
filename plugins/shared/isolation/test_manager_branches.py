# @feature: FP-0.2.〇 管道引擎 | @ci: none-local
"""manager.py 分支补测：针对覆盖率缺行的行为测试。

覆盖（对齐 plugins/shared/isolation/manager.py 未覆盖分支）：
1. 模块级 _prune_task_done 完成回调（取消静默返回/异常留痕不上抛）
2. __init__ 兜底分支：硬件检测失败保守 profile、config_path 归一化加载与加载失败
3. prune 限频标记读写异常吞噬、_prune_docker_images 各返回码/异常分支
4. _resume_containers / _stop_containers 的 Docker 异常吞噬与跳过分支
5. 运行态 stop() 真实停止路径
6. _find_existing_container_sync 活性探针失败重建、bind 挂载工作区目录补建
7. destroy_if_workspace_idle：加载失败 fail-closed、兄弟活跃保留、按名销毁
8. destroy_environment provider 异常保留映射、execute_in_isolation 熔断透传/无 provider
9. setns 自愈各级失败：destroy 异常/重建失败/新环境无 provider/重试异常
10. _ensure_env_healthy_or_rebuild 销毁异常、重建失败回退原环境
11. list_environments 按 task_id 过滤、_load_active_workspace_keys 任务损坏 fail-closed

隔离策略与 test_isolation_manager.py 一致（共享装配见 test_manager_support.py）：
decider/providers.*/hardware_profile/tasks.types 全集用 sys.modules 伪模块注入
（测试后恢复）；manager.py 经 importlib 按同一模块名动态加载（每测新建，无跨
文件串扰）；docker SDK 用 fake client（monkeypatch docker.from_env），文件系统
走 tmp_path 真实读写，subprocess 用替身。
"""


from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from agentos_plugin_sdk.isolation_types import (
    EnvironmentStatus,
    ExecutionResult,
    IsolationEnvironment,
    IsolationLevel,
    TaskType,
)

# 同目录共享装配与同构替身（裸名 import：pytest prepend 把本目录注入 sys.path）
import test_manager_support as _ms  # noqa: E402

pytestmark = pytest.mark.unit

_run = _ms.run
_load_manager = _ms.load_manager
_async_return = _ms.async_return
FakeProvider = _ms.FakeProvider
ScriptedProvider = _ms.ScriptedProvider
FakeContainer = _ms.FakeContainer
_FakeContainerCollection = _ms.FakeContainerCollection
FakeDockerClient = _ms.FakeDockerClient
FakeTaskRepo = _ms.FakeTaskRepo
_SplitRepo = _ms.SplitRepo
_make_manager = _ms.make_manager
_ready_env = _ms.ready_env
_active_repo = _ms.active_repo
_task_row = _ms.task_row
_state_rows = _ms.state_rows

_SETNS_ERROR = "error executing setns: runc desync"


@pytest.fixture(autouse=True)
def _stub_env() -> Any:
    """每测安装伪依赖模块，测后恢复，避免污染同进程其它测试。"""
    saved = _ms.save_modules(_ms.STUB_KEYS)
    _ms.install_stubs()
    yield
    _ms.restore_modules(saved)


# ═══════════════════════════════════════════════════════════
# _prune_task_done 完成回调
# ═══════════════════════════════════════════════════════════


class TestPruneTaskDoneCallback:
    def test_cancelled_task_returns_silently(self) -> None:
        mod = _load_manager()

        async def main() -> None:
            task = asyncio.ensure_future(asyncio.sleep(0))
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            mod._prune_task_done(task)  # 取消属正常收尾，不上抛

        _run(main())

    def test_failed_task_returns_without_raising(self) -> None:
        """prune 后台任务异常：回调自身不上抛（异常已经由 task.exception() 留痕）。"""
        mod = _load_manager()

        async def main() -> None:
            async def boom() -> None:
                raise RuntimeError("prune died")

            task = asyncio.ensure_future(boom())
            with contextlib.suppress(RuntimeError):
                await task
            mod._prune_task_done(task)

        _run(main())


# ═══════════════════════════════════════════════════════════
# __init__ 兜底分支
# ═══════════════════════════════════════════════════════════


class TestInitFallbacks:
    @pytest.mark.parametrize("mode", ["raise", "halted"])
    def test_hardware_detection_failure_uses_conservative_profile(
        self, mode: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """硬件检测失败（调用抛错/模块不可导入）→ 保守默认 profile 传导到容器配额。"""
        if mode == "raise":
            hp = types.ModuleType("hardware_profile")

            def _boom() -> dict[str, Any]:
                raise RuntimeError("sensor gone")

            hp.get_resource_profile = _boom
            monkeypatch.setitem(sys.modules, "hardware_profile", hp)
        else:
            monkeypatch.setitem(sys.modules, "hardware_profile", None)  # import 即失败
        mod = _load_manager()
        # 钉 CONTAINER 后端为 docker：2026-11-13 裁定 Docker 仅显式 opt-in、
        # wsl_native 在 nt 缺省启用——显式 override 三后端各就各位，真身配置
        # 不渗入、断言对象不漂移（旧 _load_provider_config 打桩面已删除）。
        mgr = mod.IsolationManager(
            providers_config_override={
                "providers": {
                    "docker": {"enabled": True},
                    "linux_native": {"enabled": False},
                    "wsl_native": {"enabled": False},
                }
            }
        )
        assert mgr._resource_profile["tier"] == "low(fallback)"
        assert mgr._resource_profile["max_environments"] == 3
        # 保守配额传导：内存 256m 而非默认 512m
        docker = mgr._providers[IsolationLevel.CONTAINER]
        assert docker._config["memory_limit"] == "256m"

    def _install_fake_center(self, monkeypatch: pytest.MonkeyPatch, seen: list[str], payload: Any) -> None:
        fake_pkg = types.ModuleType("config")
        fake_center = types.ModuleType("config.config_center")

        class _Center:
            def get(self, key: str) -> Any:
                seen.append(key)
                return payload

        fake_center.get_config_center = lambda: _Center()
        fake_pkg.config_center = fake_center
        monkeypatch.setitem(sys.modules, "config", fake_pkg)
        monkeypatch.setitem(sys.modules, "config.config_center", fake_center)

    def test_config_path_strips_prefix_and_applies_providers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """config_path 含 config/ 前缀 → 剥前缀后经 ConfigCenter 加载；host 被禁用则不建。"""
        seen: list[str] = []
        mod = _load_manager()
        self._install_fake_center(
            monkeypatch, seen, {"providers": {"host": {"enabled": False}}}
        )
        mgr = mod.IsolationManager(config_path=r"config\plugins\isolation\isolation_config.yaml")
        # Windows 反斜杠归一化 + 前缀剥离后才是 ConfigCenter 键
        assert seen == ["plugins/isolation/isolation_config.yaml"]
        assert set(mgr._providers) == {IsolationLevel.CONTAINER}

    def test_config_path_without_prefix_uses_key_as_is(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """config_path 不含 config/ 前缀 → 原样作为键；providers 为空 → 默认双提供者。"""
        seen: list[str] = []
        mod = _load_manager()
        self._install_fake_center(monkeypatch, seen, {})
        mgr = mod.IsolationManager(config_path="plugins/isolation/isolation_config.yaml")
        assert seen == ["plugins/isolation/isolation_config.yaml"]
        assert set(mgr._providers) == {IsolationLevel.HOST, IsolationLevel.CONTAINER}

    def test_config_path_load_failure_boots_with_defaults(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """config_path 加载失败 → 告警后走默认配置，管理器仍带双提供者启动。"""
        monkeypatch.setitem(sys.modules, "config.config_center", None)  # import 即失败
        mod = _load_manager()
        mgr = mod.IsolationManager(config_path="config/plugins/isolation/isolation_config.yaml")
        assert set(mgr._providers) == {IsolationLevel.HOST, IsolationLevel.CONTAINER}


# ═══════════════════════════════════════════════════════════
# prune 限频标记读写异常
# ═══════════════════════════════════════════════════════════


class TestPruneMarkFileIOErrors:
    def test_should_prune_unreadable_mark_treats_as_due(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """标记不可读（非 FileNotFoundError/ValueError）→ 视为应清理且不上抛。"""
        mod = _load_manager()
        mgr = _make_manager(mod)
        monkeypatch.setattr(mod.IsolationManager, "_PRUNE_MARK_FILE", str(tmp_path))  # 目录不可读
        assert mgr._should_prune() is True

    def test_mark_prune_done_unwritable_swallows_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """标记不可写 → 告警吞掉，不上抛。"""
        mod = _load_manager()
        mgr = _make_manager(mod)
        mark_dir = tmp_path / "mark-dir"
        mark_dir.mkdir()
        monkeypatch.setattr(mod.IsolationManager, "_PRUNE_MARK_FILE", str(mark_dir))
        mgr._mark_prune_done()  # 不上抛
        assert not (mark_dir / "x").exists()


# ═══════════════════════════════════════════════════════════
# _prune_docker_images
# ═══════════════════════════════════════════════════════════


@pytest.fixture
def _fast_prune(monkeypatch: pytest.MonkeyPatch) -> None:
    """摘掉 5s 启动延迟（时钟边界替身），避免拖慢整条测试车道。"""

    async def _no_delay(_delay: float = 0) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_delay)


class TestPruneDockerImages:
    def _point_mark_to(self, mod: Any, monkeypatch: pytest.MonkeyPatch, mark: Path) -> None:
        monkeypatch.setattr(mod.IsolationManager, "_PRUNE_MARK_FILE", str(mark))

    def test_both_prunes_succeed_writes_timestamp_mark(
        self, _fast_prune: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """image/builder prune 均 returncode=0 → 落时间戳标记（限频依据）。"""
        mod = _load_manager()
        mgr = _make_manager(mod)
        mark = tmp_path / ".docker_prune_last"
        self._point_mark_to(mod, monkeypatch, mark)
        commands: list[list[str]] = []

        def fake_run(args: list[str], **kwargs: Any) -> Any:
            commands.append(list(args))
            if args[1] == "image":
                return subprocess.CompletedProcess(args, 0, b"", b"")
            return (0, b"", b"")  # builder prune 走元组解包路径

        monkeypatch.setattr(subprocess, "run", fake_run)
        _run(mgr._prune_docker_images())
        assert commands[0][:3] == ["docker", "image", "prune"]
        assert commands[1][1:3] == ["builder", "prune"]
        assert "until=72h" in commands[1]
        assert mark.exists()
        float(mark.read_text(encoding="utf-8"))  # 内容是可解析时间戳

    @pytest.mark.parametrize("image_rc,builder_rc", [(1, 2), (127, 0)])
    def test_nonzero_returncode_still_marks_attempt(
        self,
        _fast_prune: None,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        image_rc: int,
        builder_rc: int,
    ) -> None:
        """prune 非零退出（docker 不可用/无需清理）→ 跳过但仍记尝试时间。"""
        mod = _load_manager()
        mgr = _make_manager(mod)
        mark = tmp_path / ".docker_prune_last"
        self._point_mark_to(mod, monkeypatch, mark)

        def fake_run(args: list[str], **kwargs: Any) -> Any:
            if args[1] == "image":
                return subprocess.CompletedProcess(args, image_rc, b"", b"Boom")
            return (builder_rc, b"", b"bad")

        monkeypatch.setattr(subprocess, "run", fake_run)
        _run(mgr._prune_docker_images())  # 不上抛
        assert mark.exists()

    @pytest.mark.parametrize("cli_error", [FileNotFoundError("no docker"), TimeoutError("hang")])
    def test_prune_cli_failure_skips_mark(
        self,
        _fast_prune: None,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        cli_error: Exception,
    ) -> None:
        """Docker CLI 缺失/超时 → 静默跳过，不写标记（下次启动重试）。"""
        mod = _load_manager()
        mgr = _make_manager(mod)
        mark = tmp_path / ".docker_prune_last"
        self._point_mark_to(mod, monkeypatch, mark)

        def fake_run(args: list[str], **kwargs: Any) -> Any:
            raise cli_error

        monkeypatch.setattr(subprocess, "run", fake_run)
        _run(mgr._prune_docker_images())  # 不上抛
        assert not mark.exists()

    def test_unexpected_result_shape_swallows_and_skips_mark(
        self, _fast_prune: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """builder prune 返回非元组（CompletedProcess）→ 解包 TypeError 落通用异常分支，
        静默跳过且不写标记（现状契约：cast 仅向类型检查器声明形状）。"""
        mod = _load_manager()
        mgr = _make_manager(mod)
        mark = tmp_path / ".docker_prune_last"
        self._point_mark_to(mod, monkeypatch, mark)

        def fake_run(args: list[str], **kwargs: Any) -> Any:
            return subprocess.CompletedProcess(args, 0, b"", b"")

        monkeypatch.setattr(subprocess, "run", fake_run)
        _run(mgr._prune_docker_images())  # 不上抛
        assert not mark.exists()


# ═══════════════════════════════════════════════════════════
# _resume_containers 异常分支
# ═══════════════════════════════════════════════════════════


class TestResumeContainersFailureBranches:
    @pytest.mark.parametrize("fail_on", ["stop", "remove"])
    def test_destroy_failure_swallowed(
        self, monkeypatch: pytest.MonkeyPatch, fail_on: str
    ) -> None:
        """销毁无效容器中途失败 → 告警吞掉，容器保留，其余容器不受影响。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)
        mgr.set_task_repository(_active_repo("ws-a"))
        stale = FakeContainer(
            "cua-stale",
            status="running",
            stop_error=docker.errors.DockerException("busy") if fail_on == "stop" else None,
            remove_error=docker.errors.DockerException("rm fail") if fail_on == "remove" else None,
        )
        active = FakeContainer("cua-ws-a", status="running")
        monkeypatch.setattr(docker, "from_env", lambda timeout=10: FakeDockerClient([stale, active]))
        _run(mgr._resume_containers())  # 不上抛
        assert stale.removed is False
        assert active.started is False  # 活跃且 running → 不动

    def test_resume_start_failure_swallowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """活跃 workspace 的 exited 容器 start 失败 → 告警吞掉，容器保留。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)
        mgr.set_task_repository(_active_repo("ws-a"))
        dead = FakeContainer(
            "cua-ws-a", status="exited", start_error=docker.errors.DockerException("setns")
        )
        monkeypatch.setattr(docker, "from_env", lambda timeout=10: FakeDockerClient([dead]))
        _run(mgr._resume_containers())  # 不上抛
        assert dead.started is False

    def test_client_creation_failure_swallowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """docker 客户端创建失败（daemon 不可达）→ 整个恢复流程静默跳过。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)

        def _boom(timeout: int = 10) -> None:
            raise RuntimeError("no daemon")

        monkeypatch.setattr(docker, "from_env", _boom)
        _run(mgr._resume_containers())  # 不上抛


# ═══════════════════════════════════════════════════════════
# 运行态 stop() 与 _stop_containers 分支
# ═══════════════════════════════════════════════════════════


class TestStopLifecycleAndContainers:
    def test_stop_running_manager_stops_active_container(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """运行态 stop → 置位停止 + 仅停活跃 workspace 的 running 容器；重复 stop 幂等。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)
        mgr._running = True
        mgr.set_task_repository(_active_repo("ws-a"))
        running = FakeContainer("cua-ws-a", status="running")
        monkeypatch.setattr(docker, "from_env", lambda timeout=10: FakeDockerClient([running]))
        _run(mgr.stop())
        assert mgr._running is False
        assert running.stopped is True
        _run(mgr.stop())  # 幂等：已停直接返回
        assert mgr._running is False

    def test_stop_containers_without_repo_stops_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """task_repository 未注入 → 活跃集合为空，任何容器都不停。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)
        running = FakeContainer("cua-ws-a", status="running")
        monkeypatch.setattr(docker, "from_env", lambda timeout=10: FakeDockerClient([running]))
        _run(mgr._stop_containers())
        assert running.stopped is False

    def test_stop_containers_skips_non_prefixed_containers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """无 cua- 前缀的容器不属于管理器 → 跳过；同前缀活跃容器正常停。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)
        mgr.set_task_repository(_active_repo("ws-a"))
        ours = FakeContainer("cua-ws-a", status="running")
        foreign = FakeContainer("ws-a", status="running")  # 同名但无前缀
        monkeypatch.setattr(
            docker, "from_env", lambda timeout=10: FakeDockerClient([ours, foreign])
        )
        _run(mgr._stop_containers())
        assert ours.stopped is True
        assert foreign.stopped is False

    def test_stop_containers_docker_error_swallowed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """停容器抛 DockerException → 告警吞掉，client 仍释放。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)
        mgr.set_task_repository(_active_repo("ws-a"))
        stuck = FakeContainer(
            "cua-ws-a", status="running", stop_error=docker.errors.DockerException("boom")
        )
        client = FakeDockerClient([stuck])
        monkeypatch.setattr(docker, "from_env", lambda timeout=10: client)
        _run(mgr._stop_containers())  # 不上抛
        assert stuck.stopped is False
        assert client.closed is True

    def test_stop_containers_client_failure_swallowed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """docker 客户端创建失败 → 整个停止流程静默跳过。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)

        def _boom(timeout: int = 10) -> None:
            raise RuntimeError("no daemon")

        monkeypatch.setattr(docker, "from_env", _boom)
        _run(mgr._stop_containers())  # 不上抛


# ═══════════════════════════════════════════════════════════
# _find_existing_container_sync：活性探针与挂载目录
# ═══════════════════════════════════════════════════════════


class TestFindExistingSyncEdges:
    def test_probe_nonzero_exit_treated_as_dead(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """探针 exec 非零退出 → 视为坏容器强制删除并返回 None（交上层重建）。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)
        zombie = FakeContainer("cua-ws-a", status="running", exec_results=[(1, b"")])
        monkeypatch.setattr(docker, "from_env", lambda timeout=10: FakeDockerClient([zombie]))
        assert mgr._find_existing_container_sync("cua-ws-a") is None
        assert zombie.removed is True

    def test_probe_exception_treated_as_dead(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """探针 exec 抛 DockerException（setns 脱节）→ 同样删除重建。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)
        zombie = FakeContainer(
            "cua-ws-a", status="running", exec_error=docker.errors.DockerException("setns failure")
        )
        monkeypatch.setattr(docker, "from_env", lambda timeout=10: FakeDockerClient([zombie]))
        assert mgr._find_existing_container_sync("cua-ws-a") is None
        assert zombie.removed is True

    def test_workspace_bind_mount_recreates_missing_dir(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """/workspace bind 挂载的宿主目录缺失 → 补建（真实文件系统）并记入 env。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)
        ws_dir = tmp_path / "recreated-ws"
        mounts = [
            {"Destination": "/data", "Type": "volume", "Source": "vol-data"},  # Destination 不符
            {"Destination": "/workspace", "Type": "volume", "Source": "vol-ws"},  # Type 不符
            {"Destination": "/workspace", "Type": "bind", "Source": str(ws_dir)},  # 命中
        ]
        healthy = FakeContainer(
            "cua-ws-a", status="running", mounts=mounts, exec_results=[(0, b"")]
        )
        monkeypatch.setattr(docker, "from_env", lambda timeout=10: FakeDockerClient([healthy]))
        env = mgr._find_existing_container_sync("cua-ws-a")
        assert ws_dir.exists()  # 缺失工作区目录被真实补建
        assert env is not None
        assert env.env_id == "cua-ws-a"
        assert env.provider_info["workspace_root"] == str(ws_dir)


# ═══════════════════════════════════════════════════════════
# destroy_if_workspace_idle 分支
# ═══════════════════════════════════════════════════════════


class TestDestroyIfWorkspaceIdleBranches:
    def test_active_keys_load_failure_fail_closed(self) -> None:
        """活跃 workspace 加载失败 → fail-closed 不销毁，容器记录原样保留。"""
        mod = _load_manager()
        provider = FakeProvider(IsolationLevel.CONTAINER)
        mgr = _make_manager(mod, providers={IsolationLevel.CONTAINER: provider})
        mgr._environments["cua-ws-a"] = _ready_env(env_id="cua-ws-a")
        mgr._workspace_env_map["ws-a"] = "cua-ws-a"
        mgr.set_task_repository(
            _SplitRepo(
                {
                    "t1": types.SimpleNamespace(
                        metadata={"ws_meta": {"path": "/proj/ws-a"}}, parent_task_id=None
                    )
                }
            )
        )
        mgr.set_state_rows_provider(_state_rows([_task_row("t1", "/proj/ws-a")]))
        _run(mgr.destroy_if_workspace_idle("t1"))
        assert provider.destroyed == []
        assert mgr._workspace_env_map == {"ws-a": "cua-ws-a"}

    def test_sibling_active_keeps_container(self) -> None:
        """同 workspace 仍有活跃兄弟任务 → 保留容器。"""
        mod = _load_manager()
        provider = FakeProvider(IsolationLevel.CONTAINER)
        mgr = _make_manager(mod, providers={IsolationLevel.CONTAINER: provider})
        status = sys.modules["tasks.types"].TaskStatus
        mgr.set_task_repository(
            FakeTaskRepo(
                {
                    "t-done": types.SimpleNamespace(
                        status=status.COMPLETED,
                        metadata={"ws_meta": {"path": "/proj/ws-a"}},
                        parent_task_id=None,
                    ),
                    "t-sibling": types.SimpleNamespace(
                        status=status.RUNNING,
                        metadata={"ws_meta": {"path": "/proj/ws-a"}},
                        parent_task_id=None,
                    ),
                }
            )
        )
        mgr.set_state_rows_provider(_state_rows([_task_row("t-done", "/proj/ws-a")]))
        _run(mgr.destroy_if_workspace_idle("t-done"))
        assert provider.destroyed == []

    def test_idle_without_env_destroys_by_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """workspace 无内存映射 → 按名经 Docker API 停止并删除容器。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)
        status = sys.modules["tasks.types"].TaskStatus
        mgr.set_task_repository(
            FakeTaskRepo(
                {
                    "t-done": types.SimpleNamespace(
                        status=status.COMPLETED,
                        metadata={"ws_meta": {"path": "/proj/ws-b"}},
                        parent_task_id=None,
                    )
                }
            )
        )
        mgr.set_state_rows_provider(_state_rows([_task_row("t-done", "/proj/ws-b")]))
        container = FakeContainer("cua-ws-b", status="running")
        monkeypatch.setattr(docker, "from_env", lambda timeout=10: FakeDockerClient([container]))
        _run(mgr.destroy_if_workspace_idle("t-done"))
        assert container.stopped is True
        assert container.removed is True

    def test_idle_by_name_container_absent_is_silent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """按名销毁时容器已不存在（NotFound）→ 静默返回。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)
        status = sys.modules["tasks.types"].TaskStatus
        mgr.set_task_repository(
            FakeTaskRepo(
                {
                    "t-done": types.SimpleNamespace(
                        status=status.COMPLETED,
                        metadata={"ws_meta": {"path": "/proj/ws-b"}},
                        parent_task_id=None,
                    )
                }
            )
        )
        mgr.set_state_rows_provider(_state_rows([_task_row("t-done", "/proj/ws-b")]))
        monkeypatch.setattr(docker, "from_env", lambda timeout=10: FakeDockerClient([]))
        _run(mgr.destroy_if_workspace_idle("t-done"))  # 不上抛


# ═══════════════════════════════════════════════════════════
# destroy_environment / execute_in_isolation 边界
# ═══════════════════════════════════════════════════════════


class TestDestroyEnvironmentProviderRaises:
    def test_provider_destroy_exception_keeps_mapping(self) -> None:
        """provider 销毁抛异常 → 返回 False 且内存映射不清理（docker 里容器仍在）。"""
        mod = _load_manager()
        provider = FakeProvider(IsolationLevel.CONTAINER)

        async def _boom(env_id: str, success: bool = True) -> bool:
            raise RuntimeError("rm exploded")

        provider.destroy_environment = _boom  # type: ignore[method-assign]
        mgr = _make_manager(mod, providers={IsolationLevel.CONTAINER: provider})
        mgr._environments["cua-a"] = _ready_env(env_id="cua-a")
        mgr._workspace_env_map["ws-a"] = "cua-a"
        assert _run(mgr.destroy_environment("cua-a")) is False
        assert "cua-a" in mgr._environments
        assert mgr._workspace_env_map == {"ws-a": "cua-a"}


class TestExecuteInIsolationEdges:
    def test_unrecoverable_create_error_reraises_without_counting(self) -> None:
        """建环境抛 IsolationUnrecoverableError → 原样上抛且不计 ws 失败计数。"""
        mod = _load_manager()
        provider = FakeProvider(IsolationLevel.CONTAINER)
        provider._create_error = sys.modules["_libs.isolation_decider"].IsolationUnrecoverableError("engine down")
        mgr = _make_manager(mod, providers={IsolationLevel.CONTAINER: provider})
        mgr._find_existing_container = _async_return(None)  # type: ignore[method-assign]
        with pytest.raises(sys.modules["_libs.isolation_decider"].IsolationUnrecoverableError):
            _run(
                mgr.execute_in_isolation(
                    task_id="t1",
                    task_type=TaskType.ATOMIC,
                    operation={"type": "command"},
                    workspace="/proj/ws-a",
                )
            )
        assert mgr._ws_env_fail_counts == {}

    def test_transient_create_error_counted_as_failure(self) -> None:
        """普通异常建环境失败 → 不上抛，返回失败结果并计一次 ws 失败。"""
        mod = _load_manager()
        provider = FakeProvider(IsolationLevel.CONTAINER)
        provider._create_error = RuntimeError("docker busy")
        mgr = _make_manager(mod, providers={IsolationLevel.CONTAINER: provider})
        mgr._find_existing_container = _async_return(None)  # type: ignore[method-assign]
        result = _run(
            mgr.execute_in_isolation(
                task_id="t1",
                task_type=TaskType.ATOMIC,
                operation={"type": "command"},
                workspace="/proj/ws-a",
            )
        )
        assert result.success is False
        assert result.metadata["isolation_unavailable"] is True
        assert result.metadata["fail_count"] == 1
        assert mgr._ws_env_fail_counts["ws-a"] == 1

    def test_env_without_provider_returns_failure_result(self) -> None:
        """复用的环境在 providers 中无对应提供者 → 返回失败结果而非上抛。"""
        mod = _load_manager()
        mgr = _make_manager(mod)
        env = _ready_env(level=IsolationLevel.HOST, env_id="host-1")
        mgr._environments["host-1"] = env
        mgr._workspace_env_map["ws-a"] = "host-1"
        mgr._providers = {}
        result = _run(
            mgr.execute_in_isolation(
                task_id="t9",
                task_type=TaskType.ATOMIC,
                operation={"type": "command"},
                workspace="/proj/ws-a",
            )
        )
        assert result.success is False
        assert "找不到" in (result.error or "")
        assert "non_isolated" in (result.error or "")


# ═══════════════════════════════════════════════════════════
# setns 自愈（_rebuild_and_retry_exec）各级失败
# ═══════════════════════════════════════════════════════════


class TestSetnsSelfHealEdges:
    def test_destroy_crash_returns_unremovable(self) -> None:
        """自愈销毁阶段自身抛异常 → 视为不可删除，返回需重启 docker 的明确错误。"""
        mod = _load_manager()
        mgr = _make_manager(mod, providers={IsolationLevel.CONTAINER: FakeProvider(IsolationLevel.CONTAINER)})

        async def _explode(*args: Any, **kwargs: Any) -> bool:
            raise RuntimeError("destroy crashed")

        mgr.destroy_environment = _explode  # type: ignore[method-assign]
        env = _ready_env(env_id="cua-ws-a")
        result = _run(
            mgr._rebuild_and_retry_exec(
                env, rebuild_kwargs={}, operation={"type": "command"}, original_error=_SETNS_ERROR
            )
        )
        assert result.success is False
        assert result.metadata["namespace_desync_unremovable"] is True
        assert "restart" in (result.error or "")
        assert _SETNS_ERROR in (result.error or "")

    def test_rebuild_create_failure_returns_original_error(self) -> None:
        """重建阶段 create 失败 → 返回原失败结果并标记 rebuild_failed。"""
        mod = _load_manager()
        provider = ScriptedProvider(
            IsolationLevel.CONTAINER,
            create_script=(None, RuntimeError("daemon gone")),  # 首建成功，重建失败
            exec_script=(ExecutionResult(success=False, output=None, error=_SETNS_ERROR),),
        )
        mgr = _make_manager(mod, providers={IsolationLevel.CONTAINER: provider})
        mgr._find_existing_container = _async_return(None)  # type: ignore[method-assign]
        result = _run(
            mgr.execute_in_isolation(
                task_id="t1",
                task_type=TaskType.ATOMIC,
                operation={"type": "command"},
                workspace="/proj/ws-a",
            )
        )
        assert result.success is False
        assert result.error == _SETNS_ERROR
        assert result.metadata["namespace_desync_rebuild_failed"] is True

    def test_new_env_without_provider_returns_original_error(self) -> None:
        """重建出的环境级别无对应 provider → 返回原错误，无自愈标记。"""
        mod = _load_manager()
        provider = FakeProvider(IsolationLevel.CONTAINER)
        mgr = _make_manager(mod, providers={IsolationLevel.CONTAINER: provider})
        env = _ready_env(env_id="cua-ws-a")
        mgr._environments["cua-ws-a"] = env
        mgr._workspace_env_map["ws-a"] = "cua-ws-a"
        mgr.get_or_create_environment = _async_return(
            _ready_env(level=IsolationLevel.HOST, env_id="host-x")
        )  # type: ignore[method-assign]
        result = _run(
            mgr._rebuild_and_retry_exec(
                env, rebuild_kwargs={}, operation={"type": "command"}, original_error=_SETNS_ERROR
            )
        )
        assert result.success is False
        assert result.error == _SETNS_ERROR
        assert result.metadata == {}
        # 旧环境销毁仍发生（自愈第一步），success=False 语义保留
        assert provider.destroyed == [("cua-ws-a", False)]

    def test_retry_exec_crash_returns_original_error(self) -> None:
        """重试执行抛异常 → 返回原失败结果并标记 retry_failed。"""
        mod = _load_manager()
        provider = ScriptedProvider(
            IsolationLevel.CONTAINER,
            exec_script=(
                ExecutionResult(success=False, output=None, error=_SETNS_ERROR),
                RuntimeError("exec boom on retry"),
            ),
        )
        mgr = _make_manager(mod, providers={IsolationLevel.CONTAINER: provider})
        mgr._find_existing_container = _async_return(None)  # type: ignore[method-assign]
        result = _run(
            mgr.execute_in_isolation(
                task_id="t1",
                task_type=TaskType.ATOMIC,
                operation={"type": "command"},
                workspace="/proj/ws-a",
            )
        )
        assert result.success is False
        assert result.error == _SETNS_ERROR
        assert result.metadata["namespace_desync_retry_failed"] is True


# ═══════════════════════════════════════════════════════════
# _ensure_env_healthy_or_rebuild 边界
# ═══════════════════════════════════════════════════════════


class TestEnsureEnvHealthyEdges:
    def test_destroy_crash_still_rebuilds(self) -> None:
        """非就绪环境自愈前销毁失败 → 告警吞掉，重建照常完成。"""
        mod = _load_manager()
        provider = FakeProvider(IsolationLevel.CONTAINER)
        provider._status_override = EnvironmentStatus.ERROR
        mgr = _make_manager(mod, providers={IsolationLevel.CONTAINER: provider})

        async def _explode(*args: Any, **kwargs: Any) -> bool:
            raise RuntimeError("destroy crashed")

        mgr.destroy_environment = _explode  # type: ignore[method-assign]
        new_env = _ready_env(env_id="cua-a-2")
        mgr.get_or_create_environment = _async_return(new_env)  # type: ignore[method-assign]
        env = _ready_env(env_id="cua-a")
        result = _run(
            mgr._ensure_env_healthy_or_rebuild(
                env, rebuild_kwargs={"task_id": "t1", "task_type": TaskType.ATOMIC}
            )
        )
        assert result is new_env

    def test_rebuild_failure_returns_original_env(self) -> None:
        """非就绪环境重建失败 → 返回原环境（执行将以错误告终，不形成循环）。"""
        mod = _load_manager()
        provider = FakeProvider(IsolationLevel.CONTAINER)
        provider._status_override = EnvironmentStatus.ERROR
        mgr = _make_manager(mod, providers={IsolationLevel.CONTAINER: provider})

        async def _fail(**kwargs: Any) -> IsolationEnvironment:
            raise RuntimeError("rebuild down")

        mgr.get_or_create_environment = _fail  # type: ignore[method-assign]
        env = _ready_env(env_id="cua-a")
        mgr._environments["cua-a"] = env
        result = _run(
            mgr._ensure_env_healthy_or_rebuild(
                env, rebuild_kwargs={"task_id": "t1", "task_type": TaskType.ATOMIC}
            )
        )
        assert result is env


# ═══════════════════════════════════════════════════════════
# start() 启动期 prune 调度 / 查找与按名销毁的外层异常吞噬 / EIO 自愈 WSL 分支
# ═══════════════════════════════════════════════════════════


class TestStartPruneScheduling:
    def test_start_launches_background_prune_when_due(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """到期应清理 → start() 调度后台 prune 任务并保存引用；任务正常收尾。"""
        mod = _load_manager()
        mgr = _make_manager(mod)
        assert mgr._prune_task is None
        monkeypatch.setattr(mgr, "_should_prune", lambda: True)
        monkeypatch.setattr(mgr, "_resume_containers", _async_return(None))
        monkeypatch.setattr(mgr, "_prune_docker_images", _async_return(None))

        async def main() -> None:
            await mgr.start()
            assert mgr._prune_task is not None
            await mgr._prune_task  # 后台任务正常收尾，无异常留痕

        _run(main())
        assert mgr._running is True


class TestFindExistingOuterEdges:
    def test_sync_lookup_crash_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """查找阶段同步实现抛异常（daemon 不可达）→ 记录后返回 None，不上抛。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)

        def _boom(timeout: int = 10) -> None:
            raise RuntimeError("daemon gone")

        monkeypatch.setattr(docker, "from_env", _boom)
        assert _run(mgr._find_existing_container("cua-ws-a")) is None

    def test_stopped_container_is_started_and_adopted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """created/exited 容器可正常启动 → 探针通过后采用为 READY 环境。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)
        stopped = FakeContainer("cua-ws-a", status="exited", exec_results=[(0, b"")])
        monkeypatch.setattr(docker, "from_env", lambda timeout=10: FakeDockerClient([stopped]))
        env = mgr._find_existing_container_sync("cua-ws-a")
        assert env is not None
        assert env.status == EnvironmentStatus.READY.value
        assert stopped.started is True

    def test_start_failure_removes_container_for_rebuild(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """停止态容器启动失败（如挂载脏路径）→ 删除容器并返回 None（交上层新建）。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)
        stuck = FakeContainer(
            "cua-ws-a", status="created", start_error=docker.errors.DockerException("dirty mount")
        )
        monkeypatch.setattr(docker, "from_env", lambda timeout=10: FakeDockerClient([stuck]))
        assert mgr._find_existing_container_sync("cua-ws-a") is None
        assert stuck.removed is True

    def test_destroy_by_name_sync_crash_swallowed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """按名销毁的同步实现抛异常 → 告警吞掉，不上抛。"""
        import docker

        mod = _load_manager()
        mgr = _make_manager(mod)

        def _boom(timeout: int = 10) -> None:
            raise RuntimeError("daemon gone")

        monkeypatch.setattr(docker, "from_env", _boom)
        _run(mgr._destroy_container_by_name("ws-a"))  # 不上抛


class TestIoErrorHealWslBranch:
    def test_wsl_provider_attempts_host_repair_then_rebuilds(
        self, monkeypatch: Any
    ) -> None:
        """WSL docker 模式命中 EIO → 先修宿主挂载（WSL 形态路径经 POSIX
        解析可达修复体，wsl.exe 派发必须打桩防真实子进程副作用）再重建
        容器；修复与重建重试双成功双标记。"""
        mod = _load_manager()

        class _OkCompleted:
            returncode = 0
            stderr = b""

        monkeypatch.setattr(
            subprocess, "run", lambda args, **kw: _OkCompleted(), raising=True
        )
        docker_stub = sys.modules["providers.docker_provider"]

        # 真实 DockerProvider 类经 sys.modules 动态取（平铺防串扰），基类只能
        # 用 type() 运行时构造（mypy 不接受动态 base class 语句）
        _WSLProvider: Any = type(
            "_WSLProvider",
            (ScriptedProvider, docker_stub.DockerProvider),
            {
                "_is_wsl_docker": lambda self: True,
                "_resolve_mount_path": lambda self, workspace: "/mnt/d/proj/ws-a",
            },
        )

        eio = ExecutionResult(success=False, output=None, error="Input/output error")
        provider = _WSLProvider(
            IsolationLevel.CONTAINER, exec_script=(eio, ExecutionResult(success=True, output={"stdout": "ok"}, metadata={}))
        )
        mgr = _make_manager(mod, providers={IsolationLevel.CONTAINER: provider})
        mgr._find_existing_container = _async_return(None)  # type: ignore[method-assign]
        result = _run(
            mgr.execute_in_isolation(
                task_id="t1",
                task_type=TaskType.ATOMIC,
                operation={"type": "command"},
                workspace="/proj/ws-a",
            )
        )
        assert result.success is True
        assert result.metadata["io_error_recovered"] is True
        assert result.metadata.get("host_mount_repaired") is True


# ═══════════════════════════════════════════════════════════
# 查询辅助
# ═══════════════════════════════════════════════════════════


class TestQueryHelpers:
    def test_list_environments_filters_by_task_id(self) -> None:
        """list_environments(task_id=...) 只保留该任务的环境；无过滤返回全部。"""
        mod = _load_manager()
        mgr = _make_manager(mod)
        for env_id, task_id in [("a", "t1"), ("b", "t2"), ("c", "t1")]:
            env = _ready_env(env_id=env_id)
            env.context.task_id = task_id
            mgr._environments[env_id] = env
        filtered = _run(mgr.list_environments(task_id="t1"))
        assert {e.env_id for e in filtered} == {"a", "c"}
        assert len(_run(mgr.list_environments())) == 3

    def test_load_active_workspace_keys_corrupt_task_fail_closed(self) -> None:
        """任务 status 读取抛异常 → 整体 fail-closed 返回 None。"""
        mod = _load_manager()
        mgr = _make_manager(mod)

        class _CorruptTask:
            @property
            def status(self) -> Any:
                raise RuntimeError("corrupt task record")

        mgr.set_task_repository(FakeTaskRepo({"t-bad": _CorruptTask()}))
        assert _run(mgr._load_active_workspace_keys()) is None


# ═══════════════════════════════════════════════════════════
# wsl_native 注册平台门（三态）
# ═══════════════════════════════════════════════════════════


class TestWslNativePlatformGate:
    """wsl_native 注册平台门：enabled 语义收敛为「Windows 上启用」（ADR
    2026-10-09-isolation-backend-platform-adaptive-selection）。

    参数化断言 CONTAINER 槽位上的 provider 类型（可观察行为）：
    - enabled + os.name="nt" → WslNativeProvider；
    - enabled + os.name="posix" → 平台门让位（Linux 默认落 LinuxNative，
      macOS 落 Docker（2026-11-13 裁定 Docker 仅显式 opt-in，cfg 带显式
      cua.enabled），ADR 2026-10-12 修订）。
    平台判定走全局 os 模块属性（manager 内 ``os.name`` 调用时读取），
    monkeypatch os.name 即可覆盖双平台；linux 门钉模块级
    ``_is_linux_platform``（stub 环境无 pathlib 投毒面）。
    """

    @pytest.mark.parametrize(
        ("platform", "is_linux", "expected_backend"),
        [
            ("nt", False, "wsl"),
            ("posix", True, "linux_native"),
            ("posix", False, "docker"),
        ],
        ids=[
            "enabled-on-windows-takes-slot",
            "enabled-on-linux-yields-to-linux-native",
            "enabled-on-macos-yields-to-docker",
        ],
    )
    def test_enabled_platform_gate_picks_container_backend(
        self,
        platform: str,
        is_linux: bool,
        expected_backend: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(os, "name", platform)
        mod = _load_manager()
        monkeypatch.setattr(mod, "_is_linux_platform", lambda: is_linux)
        providers = mod._create_providers_from_config(
            {"wsl_native": {"enabled": True}, "cua": {"enabled": True}}
        )
        slot = providers[IsolationLevel.CONTAINER]
        wsl_cls = sys.modules["providers.wsl_native_provider"].WslNativeProvider
        docker_cls = sys.modules["providers.docker_provider"].DockerProvider
        linux_cls = sys.modules["providers.linux_native_provider"].LinuxNativeProvider
        expected_cls = {
            "wsl": wsl_cls,
            "docker": docker_cls,
            "linux_native": linux_cls,
        }[expected_backend]
        assert isinstance(slot, expected_cls)


class TestLinuxNativePlatformGate:
    """linux_native 注册平台门：Linux 默认 CONTAINER 后端（ADR 2026-10-12）。

    - enabled 缺席 + Linux → LinuxNativeProvider（默认接管，零配置生效）；
    - enabled=false + Linux → DockerProvider（显式 opt-out）；
    - enabled=true + 非 Linux（Windows/macOS）→ 不参与竞争（nt 上 wsl 优先、
      其余落 Docker）。
    linux 门钉模块级 ``_is_linux_platform``；os.name 钉全局属性（与
    TestWslNativePlatformGate 同手法，stub 环境无 pathlib 投毒面）。
    """

    def _slot(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        os_name: str,
        is_linux: bool,
        cfg: dict[str, Any],
    ) -> Any:
        monkeypatch.setattr(os, "name", os_name)
        mod = _load_manager()
        monkeypatch.setattr(mod, "_is_linux_platform", lambda: is_linux)
        return mod._create_providers_from_config(cfg)[IsolationLevel.CONTAINER]

    def test_enabled_absent_on_linux_defaults_native(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slot = self._slot(monkeypatch, os_name="posix", is_linux=True, cfg={})
        linux_cls = sys.modules["providers.linux_native_provider"].LinuxNativeProvider
        assert isinstance(slot, linux_cls)

    def test_explicit_opt_out_on_linux_falls_docker(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slot = self._slot(
            monkeypatch,
            os_name="posix",
            is_linux=True,
            cfg={"linux_native": {"enabled": False}, "cua": {"enabled": True}},
        )
        docker_cls = sys.modules["providers.docker_provider"].DockerProvider
        assert isinstance(slot, docker_cls)

    def test_enabled_true_on_linux_takes_slot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slot = self._slot(
            monkeypatch,
            os_name="posix",
            is_linux=True,
            cfg={"linux_native": {"enabled": True}},
        )
        linux_cls = sys.modules["providers.linux_native_provider"].LinuxNativeProvider
        assert isinstance(slot, linux_cls)

    def test_enabled_on_windows_yields_to_wsl(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slot = self._slot(
            monkeypatch,
            os_name="nt",
            is_linux=False,
            cfg={"wsl_native": {"enabled": True}, "linux_native": {"enabled": True}},
        )
        wsl_cls = sys.modules["providers.wsl_native_provider"].WslNativeProvider
        assert isinstance(slot, wsl_cls)

    def test_enabled_on_macos_yields_to_docker(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slot = self._slot(
            monkeypatch,
            os_name="posix",
            is_linux=False,
            # macOS 无原生后端：Docker 仅显式 opt-in（2026-11-13 裁定）
            cfg={"linux_native": {"enabled": True}, "cua": {"enabled": True}},
        )
        docker_cls = sys.modules["providers.docker_provider"].DockerProvider
        assert isinstance(slot, docker_cls)

    def test_non_linux_gate_logs_info(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """启用但平台非 Linux → 选择结果 info 留痕（F11 装载期留痕纪律）。"""
        import logging

        with caplog.at_level(logging.INFO, logger="isolation_manager_test"):
            self._slot(
                monkeypatch,
                os_name="posix",
                is_linux=False,
                cfg={"linux_native": {"enabled": True}, "cua": {"enabled": True}},
            )
        assert any("linux_native" in r.message and "非 Linux" in r.message for r in caplog.records)
