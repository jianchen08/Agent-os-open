# @feature: FP-0.2.〇 管道引擎 | @ci: python-coverage
"""isolation 双原生 provider 测试共享装配与同构用例（linux_native ↔ wsl_native）。

仅测试面共享：由同目录 test_providers_linux_native.py / test_providers_wsl_native.py
裸名 import（pytest prepend 模式把本目录注入 sys.path）；文件名带 test_ 前缀以匹配
coverage omit `*/test_*.py`（测试装配不进产品覆盖率测量）。模块本体无可收集用例，
不含产品运行时面。

承载两 provider 逐条同构的部分（断言语义与拆分前一致）：
- 装配：独立 loop（run）、IsolationContext 构造（make_ctx）、_popen_run 记录型
  替身（Recorder）、Popen 替身（FakeProc）、create/metadata 捷径；
- 用例：find_environment_by_name 四态、destroy_environment 三态 + 删档失败如实
  （D6③）、execute_in_environment 公共六态、_popen_run 超时杀树纪律。

子类绑定面（类属性，由各 provider 测试文件提供）：
- make_provider —— 本文件的 provider 工厂（构造受测 provider，默认装记录替身）；
- provider_mod —— 本文件的动态加载 provider 模块（monkeypatch 替身落点）；
- PopenRunTimeoutCases 另绑 proc_cmd 与三组 popen argv 字面量（bwrap 沙箱模板
  vs wsl 前缀）。
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agentos_plugin_sdk.isolation_types import (
    EnvironmentStatus,
    IsolationContext,
    IsolationLevel,
    OperationType,
    TaskType,
)


def run(coro: Any) -> Any:
    """共享测试进程中其他测试可能关闭主 loop，须自建独立 loop。"""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def make_ctx(
    task_id: str = "t-1",
    workspace: str | None = None,
) -> IsolationContext:
    return IsolationContext(
        task_id=task_id,
        task_type=TaskType.ATOMIC,
        operation_type=OperationType.CODE_EXECUTION,
        workspace=workspace,
        isolation_level=IsolationLevel.CONTAINER,
    )


class Recorder:
    """_popen_run 记录型替身：记住调用参数，按脚本回放 (rc, out, err)。"""

    def __init__(self, script: Any = None, exc: Exception | None = None) -> None:
        self.calls: list[list[str]] = []
        self._script = script or (lambda args: (0, b"", b""))
        self._exc = exc

    async def __call__(self, args: list[str], timeout: float = 30) -> tuple[int, bytes, bytes]:
        self.calls.append(list(args))
        if self._exc is not None:
            raise self._exc
        return self._script(args)


class FakeProc:
    """subprocess.Popen 替身：timeout 形态抛 TimeoutExpired，其余回放 (out, err)。"""

    def __init__(self, pid: int, behavior: str, cmd: str = "bwrap") -> None:
        self.pid = pid
        self._behavior = behavior
        self._cmd = cmd
        self.returncode = 0
        self.waited = False
        self.killed = False

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        if self._behavior == "timeout":
            raise subprocess.TimeoutExpired(cmd=self._cmd, timeout=timeout if timeout is not None else 0.0)
        return (b"out", b"err")

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        return 0


def create_env(provider: Any, tmp_path: Path, name: str = "cua-ws1") -> Any:
    return run(provider.create_environment(make_ctx(workspace=provider._workspace), name))


def metadata_path(provider: Any, name: str) -> Path:
    return Path(provider._state_dir) / f"{name}.json"


class _CasesBase:
    """同构用例绑定面：子类以类属性绑定本文件的 provider 面料。"""

    make_provider: Any  # 本文件的 provider 工厂（签名同各文件 _make_provider）
    provider_mod: Any  # 本文件动态加载的 provider 模块


class FindByNameCases(_CasesBase):
    """find_environment_by_name 四态（D6 语义，两原生 provider 同构）。"""

    def test_find_returns_ready_env(self, tmp_path: Path) -> None:
        provider = self.make_provider(tmp_path)
        create_env(provider, tmp_path, name="cua-ws1")
        provider._environments.clear()  # 模拟服务重启后内存登记为空
        found = run(provider.find_environment_by_name("cua-ws1"))
        assert found is not None
        assert found.env_id == "cua-ws1"
        assert found.status == EnvironmentStatus.READY.value
        assert found.provider_info["container_name"] == "cua-ws1"
        assert "exec_backend" in found.provider_info

    def test_find_missing_metadata(self, tmp_path: Path) -> None:
        provider = self.make_provider(tmp_path)
        assert run(provider.find_environment_by_name("cua-none")) is None

    def test_find_workspace_gone_cleans_metadata(self, tmp_path: Path) -> None:
        provider = self.make_provider(tmp_path)
        create_env(provider, tmp_path, name="cua-ws1")
        # workspace 目录被外力删除：坏环境 → 清档返回 None（上层走重建）
        import shutil as _shutil

        _shutil.rmtree(provider._workspace)
        assert run(provider.find_environment_by_name("cua-ws1")) is None
        assert metadata_path(provider, "cua-ws1").exists() is False

    def test_find_corrupt_metadata(self, tmp_path: Path) -> None:
        provider = self.make_provider(tmp_path)
        metadata_path(provider, "cua-bad").parent.mkdir(parents=True, exist_ok=True)
        metadata_path(provider, "cua-bad").write_text("{not json", encoding="utf-8")
        assert run(provider.find_environment_by_name("cua-bad")) is None
        assert metadata_path(provider, "cua-bad").exists() is False


class DestroyEnvCases(_CasesBase):
    """destroy_environment 三态 + 删档失败如实（D6③，两原生 provider 同构）。"""

    def test_destroy_registered(self, tmp_path: Path) -> None:
        provider = self.make_provider(tmp_path)
        create_env(provider, tmp_path, name="cua-ws1")
        assert run(provider.destroy_environment("cua-ws1")) is True
        assert metadata_path(provider, "cua-ws1").exists() is False
        assert "cua-ws1" not in provider._environments

    def test_destroy_without_registration_idempotent_d6_3(self, tmp_path: Path) -> None:
        provider = self.make_provider(tmp_path)
        # 无登记 + 无 metadata = 底层真不存在，幂等成功（非谎报：
        # 原生后端无常驻资源，档不存在即环境不存在）
        assert run(provider.destroy_environment("cua-never")) is True

    def test_destroy_without_registration_removes_metadata_d6_3(self, tmp_path: Path) -> None:
        provider = self.make_provider(tmp_path)
        create_env(provider, tmp_path, name="cua-ws1")
        provider._environments.clear()  # 模拟重启后按名销毁
        assert run(provider.destroy_environment("cua-ws1")) is True
        assert metadata_path(provider, "cua-ws1").exists() is False

    def test_destroy_failure_reported_honestly_d6_3(self, tmp_path: Path) -> None:
        provider = self.make_provider(tmp_path)
        create_env(provider, tmp_path, name="cua-ws1")
        provider._environments.clear()  # 模拟重启后按名销毁

        # Path.unlink 打补丁模拟删档失败
        import pathlib

        original_unlink = pathlib.Path.unlink

        def fake_unlink(self: Path, missing_ok: bool = False) -> None:
            if self.name.endswith(".json"):
                raise OSError("disk on fire")
            original_unlink(self, missing_ok=missing_ok)

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(pathlib.Path, "unlink", fake_unlink)
        try:
            assert run(provider.destroy_environment("cua-ws1")) is False
        finally:
            monkeypatch.undo()


class ExecCommonCases(_CasesBase):
    """execute_in_environment 公共六态（两原生 provider 同构的失败/分派支）。"""

    def test_unknown_env(self, tmp_path: Path) -> None:
        provider = self.make_provider(tmp_path)
        result = run(provider.execute_in_environment("cua-none", {"type": "command", "command": "ls"}))
        assert result.success is False
        assert "环境不存在" in (result.error or "")

    def test_error_env_replays_error(self, tmp_path: Path) -> None:
        provider = self.make_provider(tmp_path)
        env = run(provider.create_environment(make_ctx(workspace=None), "cua-bad"))
        result = run(provider.execute_in_environment(env.env_id, {"type": "command", "command": "ls"}))
        assert result.success is False
        assert "工作空间为空" in (result.error or "")

    def test_command_nonzero_exit(self, tmp_path: Path) -> None:
        provider = self.make_provider(tmp_path)
        env = create_env(provider, tmp_path, name="cua-ws1")
        provider._popen_run = Recorder(script=lambda args: (1, b"", b"boom"))
        result = run(provider.execute_in_environment(env.env_id, {"type": "command", "command": "false"}))
        assert result.success is False
        assert result.error == "boom"
        assert result.output["return_code"] == 1

    def test_empty_command(self, tmp_path: Path) -> None:
        provider = self.make_provider(tmp_path)
        env = create_env(provider, tmp_path, name="cua-ws1")
        result = run(provider.execute_in_environment(env.env_id, {"type": "command", "command": ""}))
        assert result.success is False
        assert "命令不能为空" in (result.error or "")

    def test_unsupported_op(self, tmp_path: Path) -> None:
        provider = self.make_provider(tmp_path)
        env = create_env(provider, tmp_path, name="cua-ws1")
        result = run(provider.execute_in_environment(env.env_id, {"type": "teleport"}))
        assert result.success is False
        assert "不支持的操作类型" in (result.error or "")

    def test_file_op_exists_two_states(self, tmp_path: Path) -> None:
        provider = self.make_provider(tmp_path)
        env = create_env(provider, tmp_path, name="cua-ws1")
        provider._popen_run = Recorder(script=lambda args: (0, b"yes\n", b""))
        result = run(
            provider.execute_in_environment(
                env.env_id, {"type": "file_operation", "operation": "exists", "path": "/workspace/a.txt"}
            )
        )
        assert result.success is True
        assert result.output == {"exists": True}
        provider._popen_run = Recorder(script=lambda args: (0, b"no\n", b""))
        result = run(
            provider.execute_in_environment(
                env.env_id, {"type": "file_operation", "operation": "exists", "path": "/workspace/b.txt"}
            )
        )
        assert result.output == {"exists": False}


class PopenRunTimeoutCases(_CasesBase):
    """_popen_run 超时杀树纪律（两原生 provider 同构；argv/进程名按 provider 绑定）。"""

    proc_cmd: str  # FakeProc TimeoutExpired 的 cmd 名（bwrap / wsl）
    argv_timeout: list[str]  # 超时杀树用例 argv
    argv_killfail: list[str]  # 杀树失败用例 argv
    argv_normal: list[str]  # 正常回放用例 argv

    def test_timeout_kills_tree_then_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = self.make_provider(tmp_path)
        del provider._popen_run  # 还原真实实现（_make_provider 默认装了记录替身）
        proc = FakeProc(pid=4321, behavior="timeout", cmd=self.proc_cmd)
        monkeypatch.setattr(self.provider_mod.subprocess, "Popen", lambda *a, **k: proc)
        killed: list[int] = []

        def fake_tree_kill(pid: int) -> list[str]:
            killed.append(pid)
            return []

        monkeypatch.setattr(self.provider_mod, "kill_process_tree", fake_tree_kill)
        with pytest.raises(TimeoutError, match="命令执行超时"):
            run(provider._popen_run(self.argv_timeout, timeout=0.2))
        assert killed == [4321]
        assert proc.waited  # 树已终止后回收子进程资源

    def test_timeout_kill_failure_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = self.make_provider(tmp_path)
        del provider._popen_run  # 还原真实实现
        proc = FakeProc(pid=4321, behavior="timeout", cmd=self.proc_cmd)
        monkeypatch.setattr(self.provider_mod.subprocess, "Popen", lambda *a, **k: proc)
        monkeypatch.setattr(self.provider_mod, "kill_process_tree", lambda pid: ["pid-4321 清理失败"])
        with pytest.raises(TimeoutError, match="清理失败"):
            run(provider._popen_run(self.argv_killfail, timeout=0.2))

    def test_normal_run_returns_triplet(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = self.make_provider(tmp_path)
        del provider._popen_run  # 还原真实实现
        proc = FakeProc(pid=1, behavior="normal", cmd=self.proc_cmd)
        monkeypatch.setattr(self.provider_mod.subprocess, "Popen", lambda *a, **k: proc)
        rc, out, err = run(provider._popen_run(self.argv_normal, timeout=5))
        assert (rc, out, err) == (0, b"out", b"err")
