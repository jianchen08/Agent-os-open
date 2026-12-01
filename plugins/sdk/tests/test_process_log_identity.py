# @feature: FP-0.2.spill_guard bash 工具面 | @ci: python-coverage
"""SDK 进程运行时「命令日志身份」契约测试（ADR 2026-11-25）。

一条命令的输出日志身份必须全局唯一，且不可能被另一条命令命中：
- 不依赖 pid 在任何 pid 空间里唯一（宿主 pid 分钟级即被复用：本机探针 400 次
  顺序 spawn 只有 351 个不同 pid）；
- 不依赖会话键存在（owner 缺失的调用方不得静默落日志根目录平铺）。

钉四条：
1. owner 缺失：日志不落日志根目录平铺（落专用目录）且留痕告警；对照组带
   owner 的日志仍落 <根>/<会话键>/（会话键布局契约不变）。
2. 同目录内 pid 复用（有/无 owner 两组区分输入）：两条命令的日志是不同文件，
   各自内容只含自己的输出——先结束的那条不被后一条截断重写。
3. 历史平铺日志（根目录 bash_<pid>.log）不再是任何命令的落点。
4. 真实子进程关键路径：命令结束后凭启动返回的引用读回自己的输出与退出码。

确定性：1~3 打桩 OS spawn（可控 pid / 输出 / 退出）；4 用真实子进程。
"""

from __future__ import annotations

import asyncio
import builtins
import logging
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agentos_plugin_sdk.process_runtime import ProcessLogCreateError, ProcessManager, ProcessRef
from agentos_plugin_sdk.process_runtime.backends import _get_local_backend

pytestmark = pytest.mark.unit


class _Proc:
    """已结束形态的最小子进程桩：stdout 一行输出 + 管道 EOF + rc=0。"""

    def __init__(self, pid: int, line: str, exit_code: int = 0) -> None:
        self.pid = pid
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdout.feed_data((line + "\n").encode())
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self.returncode = exit_code
        self.stdin: Any = None
        self.killed = False

    async def wait(self) -> int:
        return int(self.returncode)

    def kill(self) -> None:
        self.killed = True


class _SpawnQueue:
    def __init__(self, *procs: _Proc) -> None:
        self.procs = list(procs)

    async def __call__(self, command: str, working_dir: str | None, env: dict[str, str], is_windows: bool) -> _Proc:
        return self.procs.pop(0)


async def _start(mgr: ProcessManager, command: str, owner: str | None, workdir: Path) -> Path:
    _, log_file = await mgr.start_process(command, working_dir=str(workdir), owner=owner)
    return log_file


async def _wait_table_empty(mgr: ProcessManager) -> None:
    """等进程表清空（命令收尾、日志落盘完毕）；有界防挂死。"""
    deadline = asyncio.get_running_loop().time() + 10.0
    while mgr.active_processes:
        assert asyncio.get_running_loop().time() < deadline, "进程表在有界时间内未清空"
        await asyncio.sleep(0.01)


class _NoKillBackend:
    """击杀空转的后端桩：桩进程无 OS 实体，绝不对固定 pid 号做真实击杀。"""

    async def kill(self, unit: Any, force: bool = True) -> None:
        return None

    async def kill_host_tree(self, host_pid: int) -> None:
        return None


@pytest.fixture
async def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ProcessManager]:
    mgr = ProcessManager(log_dir=tmp_path / "logs")
    monkeypatch.setattr("agentos_plugin_sdk.process_runtime.manager._get_local_backend", _NoKillBackend)
    yield mgr
    await mgr.shutdown_all()


# ── 1. owner 缺失：不落日志根目录平铺，留痕 ──


class TestMissingOwnerDirectory:
    async def test_ownerless_command_log_not_flat_in_log_root(
        self, manager: ProcessManager, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(
            "agentos_plugin_sdk.process_runtime.manager.spawn_local_process",
            _SpawnQueue(_Proc(51001, "NO-OWNER-OUTPUT")),
        )

        with caplog.at_level(logging.WARNING, logger="agentos_plugin_sdk.process_runtime.manager"):
            log_file = await _start(manager, "echo NO-OWNER-OUTPUT", None, tmp_path)
        await _wait_table_empty(manager)

        assert log_file.parent != manager.log_dir, "无会话身份的命令日志平铺在日志根目录（与其他调用方混写）"
        assert log_file.is_file(), "日志必须落盘（留痕不得以丢日志为代价）"
        assert "NO-OWNER-OUTPUT" in log_file.read_text(encoding="utf-8")
        assert not list(manager.log_dir.glob("bash_*.log")), "日志根目录下不得出现平铺的命令日志"
        assert any(
            r.levelno == logging.WARNING and "会话身份" in r.getMessage() for r in caplog.records
        ), "owner 缺失必须如实留痕"

    async def test_owned_command_log_lands_under_session_dir(
        self, manager: ProcessManager, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """对照组：带 owner 的日志仍落 <根>/<会话键>/（会话键布局契约不变）。"""
        monkeypatch.setattr(
            "agentos_plugin_sdk.process_runtime.manager.spawn_local_process",
            _SpawnQueue(_Proc(51002, "OWNED-OUTPUT")),
        )

        log_file = await _start(manager, "echo OWNED-OUTPUT", "sess-x", tmp_path)
        await _wait_table_empty(manager)

        assert log_file.parent == manager.log_dir / "sess-x"
        assert "OWNED-OUTPUT" in log_file.read_text(encoding="utf-8")

    async def test_ownerless_command_locatable_by_rule_path_after_restart(
        self, manager: ProcessManager, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """不依赖会话键存在：无身份命令在登记不可用后（sidecar 重启）仍凭命令引用定位。"""
        monkeypatch.setattr(
            "agentos_plugin_sdk.process_runtime.manager.spawn_local_process",
            _SpawnQueue(_Proc(51005, "NO-OWNER-PERSISTED")),
        )
        key, _ = await manager.start_process(
            "echo NO-OWNER-PERSISTED", working_dir=str(tmp_path), owner=None
        )
        await _wait_table_empty(manager)

        restarted = ProcessManager(log_dir=manager.log_dir)  # 全新实例：进程表与登记皆空
        try:
            data = restarted.read_log(key)  # owner 缺省 = 无身份命令的落点
            assert data is not None, "无身份命令在登记不可用后定位不到"
            assert "NO-OWNER-PERSISTED" in data["output"]
        finally:
            await restarted.shutdown_all()


# ── 2. 同目录内 pid 复用：两条命令日志互不覆盖 ──


class TestPidReuseSameDirectory:
    @pytest.mark.parametrize("owner", [None, "sess-x"], ids=["without_owner", "with_owner"])
    async def test_reused_pid_commands_keep_separate_logs(
        self, manager: ProcessManager, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, owner: str | None
    ) -> None:
        """命令 1 结束后宿主 pid 被命令 2 复用：两条日志是不同文件，各自只含自己的输出。"""
        monkeypatch.setattr(
            "agentos_plugin_sdk.process_runtime.manager.spawn_local_process",
            _SpawnQueue(_Proc(51003, "FIRST-OUTPUT"), _Proc(51003, "SECOND-OUTPUT")),
        )

        first_log = await _start(manager, "echo FIRST-OUTPUT", owner, tmp_path)
        await _wait_table_empty(manager)
        second_log = await _start(manager, "echo SECOND-OUTPUT", owner, tmp_path)
        await _wait_table_empty(manager)

        assert first_log.parent == second_log.parent, "前置：同一调用方（同一目录）"
        assert first_log != second_log, "复用同一 pid 的两条命令共用一个日志文件"
        first_text = first_log.read_text(encoding="utf-8")
        second_text = second_log.read_text(encoding="utf-8")
        assert "FIRST-OUTPUT" in first_text, "先结束命令的日志丢失了自己的输出"
        assert "SECOND-OUTPUT" not in first_text, "先结束命令的日志被后一条截断重写"
        assert "SECOND-OUTPUT" in second_text
        assert "FIRST-OUTPUT" not in second_text


# ── 2b. 日志独占新建：身份被占用 vs 日志链路不可写 ──


class TestExclusiveLogCreation:
    async def test_unwritable_log_dir_does_not_block_command(
        self, manager: ProcessManager, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """日志链路不可写：命令照常托管（日志写入失败不影响命令执行），不误判为身份被占用。"""
        proc = _Proc(51007, "UNWRITABLE-DIR")
        monkeypatch.setattr("agentos_plugin_sdk.process_runtime.manager.spawn_local_process", _SpawnQueue(proc))
        # 会话目录被一个同名文件占住：mkdir 抛 FileExistsError，但与命令身份无关
        (manager.log_dir / "sess-x").write_text("i am a file, not a dir", encoding="utf-8")

        key, log_file = await manager.start_process("echo UNWRITABLE-DIR", working_dir=str(tmp_path), owner="sess-x")
        await _wait_table_empty(manager)

        assert key.pid == 51007, "命令照常托管并返回命令引用"
        assert key.run_id, "仍分配命令身份"
        assert not log_file.exists(), "前置：日志确实没能落盘"
        assert proc.killed is False, "日志不可写不得终止进程"
        assert manager.get_output(key) == "", "无日志 → 空输出（既有降级口径）"

    async def test_taken_identity_retried_then_fails_closed(
        self, manager: ProcessManager, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """命令身份被占用：换 id 重试；重试用尽即显式失败并终止已拉起的进程，被占用的日志不被改写。"""
        proc = _Proc(51006, "NEVER-LOGGED")
        monkeypatch.setattr("agentos_plugin_sdk.process_runtime.manager.spawn_local_process", _SpawnQueue(proc))
        fixed = SimpleNamespace(hex="e" * 32)  # 让每次重试都撞同一个身份
        monkeypatch.setattr(
            "agentos_plugin_sdk.process_runtime.manager.uuid", SimpleNamespace(uuid4=lambda: fixed)
        )
        taken = manager.log_dir / "sess-x" / f"bash_51006_{'e' * 32}.log"
        taken.parent.mkdir(parents=True)
        taken.write_text("OTHER-COMMAND-OUTPUT\n", encoding="utf-8")

        with pytest.raises(ProcessLogCreateError):
            await manager.start_process("echo NEVER-LOGGED", working_dir=str(tmp_path), owner="sess-x")

        assert proc.killed is True, "日志身份拿不到时已拉起的进程必须被终止"
        assert taken.read_text(encoding="utf-8") == "OTHER-COMMAND-OUTPUT\n", "被占用的日志不得被改写"
        assert not manager.active_processes

    async def test_log_file_creation_denied_does_not_block_command(
        self, manager: ProcessManager, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """目录建得出来但日志文件创建被拒：容错放行，命令照常托管，进程不被终止。"""
        proc = _Proc(51008, "FILE-CREATE-DENIED")
        monkeypatch.setattr("agentos_plugin_sdk.process_runtime.manager.spawn_local_process", _SpawnQueue(proc))
        real_open = builtins.open

        def denying_open(file: object, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            if isinstance(file, Path) and file.suffix == ".log" and mode in ("x", "w", "a"):
                raise PermissionError("log file create denied")
            return real_open(file, mode, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(builtins, "open", denying_open)

        key, log_file = await manager.start_process(
            "echo FILE-CREATE-DENIED", working_dir=str(tmp_path), owner="sess-x"
        )
        await _wait_table_empty(manager)

        assert key.pid == 51008, "命令照常托管并返回命令引用"
        assert key.run_id, "仍分配命令身份"
        assert not log_file.exists(), "前置：日志确实没能落盘"
        assert proc.killed is False, "日志不可写不得终止进程"
        assert manager.get_output(key) == "", "无日志 → 空输出（既有降级口径）"


# ── 3b. 已收尾登记有界：淘汰后凭 (命令引用, owner) 规则路径仍可读 ──


class TestFinishedLogRegistry:
    async def test_registry_is_bounded_and_rule_path_still_resolves(
        self, manager: ProcessManager, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """登记先进先出有界：被淘汰的最旧命令不带 owner 查不到，带 owner 仍能按落点规则读回。"""
        monkeypatch.setattr(ProcessManager, "_FINISHED_LOGS_MAX", 3)
        refs: list[ProcessRef] = []
        logs: list[Path] = []
        for i in range(5):
            proc = _Proc(51020 + i, f"ORDER-{i}")
            monkeypatch.setattr("agentos_plugin_sdk.process_runtime.manager.spawn_local_process", _SpawnQueue(proc))
            key, log_file = await manager.start_process(f"echo ORDER-{i}", working_dir=str(tmp_path), owner="sess-x")
            await _wait_table_empty(manager)
            refs.append(key)
            logs.append(log_file)

        # 最旧两条已淘汰：不带 owner 的降级读取查无此命令
        assert manager.get_summary(refs[0]) is None
        assert manager.get_summary(refs[1]) is None
        # 仍在登记的三条凭命令引用降级可读
        for key in refs[2:]:
            summary = manager.get_summary(key)
            assert summary is not None
            assert summary["exit_code"] == 0
        # 被淘汰的凭 (命令引用, owner) 按落点规则仍能读回自己的日志
        evicted = manager.read_log(refs[0], owner="sess-x")
        assert evicted is not None
        assert evicted["log_file"] == str(logs[0])
        assert "ORDER-0" in evicted["output"]
        assert "ORDER-1" not in evicted["output"]


# ── 3. 历史平铺日志不再是落点 ──


class TestLegacyFlatLogs:
    async def test_legacy_flat_log_in_root_is_never_overwritten(
        self, manager: ProcessManager, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """日志根目录的历史平铺日志（旧命名）不得被新命令覆盖。"""
        legacy = manager.log_dir / "bash_51004.log"
        legacy.write_text("LEGACY-CONTENT\n", encoding="utf-8")
        monkeypatch.setattr(
            "agentos_plugin_sdk.process_runtime.manager.spawn_local_process",
            _SpawnQueue(_Proc(51004, "NEW-OUTPUT")),
        )

        log_file = await _start(manager, "echo NEW-OUTPUT", "sess-x", tmp_path)
        await _wait_table_empty(manager)

        assert log_file != legacy
        assert legacy.read_text(encoding="utf-8") == "LEGACY-CONTENT\n"


# ── 4. 真实子进程关键路径 ──


class TestRealProcess:
    async def test_real_process_log_read_back_by_its_own_reference(self, manager: ProcessManager) -> None:
        # 直接 exec（不经 shell 路由）：Windows 上本地路由会优先走 WSL，本用例不依赖它
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "print('REAL-OUTPUT')",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.PIPE,
        )
        ref, log_file = manager._register_process(
            command="python print",
            process=proc,
            session_log_dir=manager._session_log_dir(manager.log_dir, "sess-real"),
            on_output=None,
            backend=_get_local_backend(),
            metadata={"owner": "sess-real"},
            owner="sess-real",
        )
        await manager.wait_output_settled(ref, timeout=60.0)
        await _wait_table_empty(manager)

        assert log_file.is_file(), "真实命令日志必须落盘"
        output = manager.get_output(ref)
        summary = manager.get_summary(ref)
        assert "REAL-OUTPUT" in output, "凭启动返回的引用读不回自己的输出"
        assert summary is not None and summary["exit_code"] == 0
