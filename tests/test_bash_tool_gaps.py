# @feature: FP-0.2.spill_guard bash 工具面 | @ci: python-coverage
"""bash 工具缺口补测（2026-09-13 官方车道 tool.py miss=30）。

覆盖缺口：
- SecurityChecker：allowed_commands 白名单拒绝分支、CAUTION 降级、
  手动后台化降级；
- _compact_result_data：信号终止附加 terminated_by_signal；
- _check_owner：无身份调用 / 无归属进程两拒绝分支；
- bash 执行链：command 缺失、日志不可写时的 SUMMARY_ERROR、工作目录不存在时的
  EXECUTION_FAILED（真实子进程 spawn 失败）；
- log(block=true)：磁盘日志 IO 故障、磁盘日志越权、内存完成态非零退出、
  等待轮询完成后非零/零退出（真实子进程）；
- kill/input/log：MISSING_HANDLE / MISSING_TEXT / PROCESS_NOT_FOUND、
  input 越权与禁字输入失败（真实子进程）、log 磁盘 IO 故障。

打桩边界：无——子进程全部真实拉起（python -c 短命/定时退出进程），
文件操作落 tmp_path；owner 越权经 session_id 注入参数走真实校验链。

2026-11-07 四工具重构（ADR T2）：execute/continue/terminate/input/read_log
五 action 退役 → run_command/read_log(block)/send_input/terminate 四方法；
pid 参数退役 → handle（encode_handle 构造）。
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BASH_DIR = _REPO_ROOT / "plugins" / "shared" / "bash"


def _evict_foreign_bare_modules() -> None:
    """逐出指向 bash 目录之外的裸名缓存（tool 等为多插件同名裸模块）。"""
    for name in (
        "tool",
        "bash_types",
        "process_manager",
        "encoding",
        "input_handler",
        "log_compressor",
        "result_types",
    ):
        mod = sys.modules.get(name)
        if mod is None:
            continue
        mod_file = getattr(mod, "__file__", None)
        if mod_file and Path(mod_file).resolve() == (_BASH_DIR / f"{name}.py").resolve():
            continue
        sys.modules.pop(name, None)


_evict_foreign_bare_modules()
if str(_BASH_DIR) not in sys.path or sys.path[0] != str(_BASH_DIR):
    sys.path.insert(0, str(_BASH_DIR))

from tool import BashTool, SecurityChecker, describe_exit_code, encode_handle  # noqa: E402

from agentos_plugin_sdk.process_runtime import (  # noqa: E402
    BackendUnhealthyError,
    ProcessInfo,
    ProcessManager,
    ProcessRef,
    SpawnFirstLineTimeoutError,
)

pytestmark = pytest.mark.unit

# 合成命令的命令身份：句柄、进程表键、日志文件名三处同源（ADR 2026-11-25）
_RUN = "run-x"
# 无对应进程/日志的句柄所带的命令身份（合法即可，定位时自然查无此命令）
_RUN_NONE = "run-none"


def _ref(pid: int) -> ProcessRef:
    return ProcessRef(pid, _RUN)


def _py_cmd(code: str) -> str:
    """跨 shell（WSL/MSYS bash/CMD）安全的 python 单行命令。"""
    return f'"{Path(sys.executable).as_posix()}" -c "{code}"'


def _sleep_exit(seconds: float, code: int) -> str:
    return _py_cmd(f"import time; time.sleep({seconds}); import sys; sys.exit({code})")


def _write_log(log_dir: Path, pid: int, command: str, owner: str | None, body: str) -> Path:
    """按 ProcessManager 落盘约定写日志：owner 有值落 <根>/<会话键>/，缺失落
    <根>/_no_owner/；文件名带命令身份 _RUN（句柄与进程表键同源）。
    """
    session_dir = log_dir / (ProcessManager._session_key(owner) or ProcessManager._NO_OWNER_DIR)
    session_dir.mkdir(parents=True, exist_ok=True)
    log_file = session_dir / f"bash_{pid}_{_RUN}.log"
    lines = [
        "# Bash Command Log",
        f"# Command: {command}",
        f"# PID: {pid}",
    ]
    if owner is not None:
        lines.append(f"# Owner: {owner}")
    lines += [
        "# Started: 2026-01-01T00:00:00",
        "# Platform: Linux",
        "# ==================================================",
        "",
    ]
    log_file.write_text("\n".join(lines) + body, encoding="utf-8")
    return log_file


@pytest.fixture
async def tool(tmp_path, monkeypatch):
    """BashTool + 落 tmp 的 ProcessManager（chdir 隔离默认相对 log_dir 副作用）。"""
    monkeypatch.chdir(tmp_path)
    t = BashTool()
    t.process_manager = ProcessManager(log_dir=tmp_path / "logs")
    yield t
    await t.process_manager.shutdown_all()


# ───────────────────────────── SecurityChecker ─────────────────────────────


class TestSecurityCheckerAllowedList:
    def _checker(self) -> SecurityChecker:
        return SecurityChecker(allowed_commands=["ls", "echo"])

    @pytest.mark.parametrize(
        ("command", "base"),
        [("python -c 'import os'", "python"), ("curl https://example.com", "curl"), ("", "")],
    )
    def test_command_outside_allowlist_rejected(self, command, base):
        safe, warning, message = self._checker().check(command)
        assert safe is False
        assert warning is False
        assert f"命令不在允许列表中: {base}" in message

    def test_allowed_command_passes_through(self):
        safe, warning, message = self._checker().check("ls -la")
        assert (safe, warning, message) == (True, False, None)

    def test_no_allowlist_skips_gate(self):
        safe, warning, message = SecurityChecker().check("python -c 'print(1)'")
        assert safe is True
        assert warning is False
        assert message is None


class TestSecurityCheckerCautionAndBackground:
    @pytest.mark.parametrize(
        "command",
        ["curl https://example.com/data", "wget -O out.bin https://example.com", "echo hi > out.txt"],
    )
    def test_caution_commands_downgraded_to_warning(self, command):
        safe, warning, message = SecurityChecker().check(command)
        assert safe is True
        assert warning is True
        assert "命令包含潜在风险操作" in message

    @pytest.mark.parametrize(
        "command",
        ["nohup python server.py", "setsid python server.py", "echo hi &"],
    )
    def test_manual_background_downgraded_to_warning(self, command):
        safe, warning, message = SecurityChecker().check(command)
        assert safe is True
        assert warning is True
        assert "手动后台化" in message

    def test_dangerous_still_hard_blocked_before_caution(self):
        safe, warning, message = SecurityChecker(allowed_commands=["rm"]).check("rm -rf /")
        assert safe is False
        assert "危险操作" in message


# ───────────────────────────── 结果精简与 owner 校验 ─────────────────────────────


class TestCompactResultDataSignal:
    @pytest.mark.parametrize(
        ("exit_code", "expected"),
        [(137, "信号 9 (SIGKILL) 终止"), (143, "信号 15 (SIGTERM) 终止"), (129, "信号 1 (SIGHUP) 终止")],
    )
    def test_signal_exit_appends_terminated_by_signal(self, exit_code, expected):
        data = BashTool._compact_result_data(
            handle="bs1.sig.7777", output="out", summary_obj={}, exit_code=exit_code
        )
        assert data["terminated_by_signal"] == expected
        assert describe_exit_code(exit_code) == expected

    @pytest.mark.parametrize("exit_code", [0, 1, 124, None])
    def test_non_signal_exit_has_no_signal_field(self, exit_code):
        data = BashTool._compact_result_data(
            handle="bs1.sig.7777", output="out", summary_obj={}, exit_code=exit_code
        )
        assert "terminated_by_signal" not in data


class TestCheckOwner:
    @pytest.mark.parametrize(
        ("caller", "proc", "expect_ok", "fragment"),
        [
            (None, "sess-a", False, "无身份调用被拒绝"),
            ("sess-b", None, False, "无归属会话"),
            ("sess-b", "sess-a", False, "越权操作被拒绝"),
            (None, None, True, ""),
            ("sess-a", "sess-a", True, ""),
        ],
    )
    def test_owner_matrix(self, caller, proc, expect_ok, fragment):
        ok, err = BashTool._check_owner(42, caller, proc)
        assert ok is expect_ok
        if fragment:
            assert fragment in err


# ───────────────────────────── bash 执行链 ─────────────────────────────


class TestBashEntry:
    async def test_execute_without_command_rejected(self, tool):
        result = await tool.run_command({})
        assert result.success is False
        assert result.error_code == "MISSING_COMMAND"


class TestExecuteFailurePaths:
    async def test_unwritable_log_dir_degrades_with_handle(self, tool, tmp_path):
        """日志链路不可写 + 进程已清：摘要无从获取 → 降级信封（handle+degraded），不裸失败。"""
        blocker = tmp_path / "blocker"
        blocker.write_text("i am a file", encoding="utf-8")
        ws = tmp_path / "ws"
        ws.mkdir()

        result = await tool.run_command(
            {
                "command": _py_cmd("print('ignored')"),
                "workspace": str(ws),
                "project_root": str(blocker),  # 日志目录父级是文件 → 永不落盘
                "timeout": 60,
            }
        )

        # 观测失败 ≠ 调用失败：命令已执行完，输出链路坏 → 如实降级
        assert result.success is True
        assert result.output["degraded"] == "summary_unavailable"
        assert result.output["handle"], "handle 必须回传（log 重读凭据）"
        assert result.output["status"] == "completed"
        assert "exit_code" not in result.output, "退出码未知不得伪造"

    async def test_spawn_failure_reports_execution_failed(self, tool, tmp_path):
        """working_dir 不存在：spawn 抛错被收口为 EXECUTION_FAILED。"""
        ws = tmp_path / "ws"
        ws.mkdir()

        result = await tool.run_command(
            {
                "command": "echo hi",
                "workspace": str(ws),
                "working_dir": str(tmp_path / "no-such-dir"),
            }
        )

        assert result.success is False
        assert result.error_code == "EXECUTION_FAILED"
        assert "执行命令失败" in result.error

    async def test_spawn_first_line_timeout_maps_to_spawn_no_first_line(
        self, tool, tmp_path, monkeypatch
    ):
        """首行门控用尽重试：SPAWN_NO_FIRST_LINE + 宿主 pid/日志元数据可诊断。"""
        ws = tmp_path / "ws"
        ws.mkdir()

        async def fake_start(**kwargs):
            raise SpawnFirstLineTimeoutError(
                attempt=2,
                max_attempts=2,
                timeout=15.0,
                host_pid=4242,
                log_file=tmp_path / "logs" / f"bash_4242_{_RUN}.log",
            )

        monkeypatch.setattr(tool.process_manager, "start_process", fake_start)
        result = await tool.run_command({"command": "echo hi", "workspace": str(ws)})

        assert result.success is False
        assert result.error_code == "SPAWN_NO_FIRST_LINE"
        assert "host_pid=4242" in result.error
        assert "attempt 2/2" in result.error

    async def test_backend_unhealthy_maps_to_backend_unhealthy(self, tool, tmp_path, monkeypatch):
        """探测失败/熔断：BACKEND_UNHEALTHY + 可操作排查指引（不 spawn）。"""
        ws = tmp_path / "ws"
        ws.mkdir()

        async def fake_start(**kwargs):
            raise BackendUnhealthyError(
                reason="spawn 首行超时（15.0s）且后端健康探测未通过（probe=False）",
                backend_key="wsl_native:distro=Ubuntu",
            )

        monkeypatch.setattr(tool.process_manager, "start_process", fake_start)
        result = await tool.run_command({"command": "echo hi", "workspace": str(ws)})

        assert result.success is False
        assert result.error_code == "BACKEND_UNHEALTHY"
        assert "wsl -d Ubuntu --exec true" in result.error
        assert "Restart-Service WSLService" in result.error


# ───────────────────────────── log(block=true) 各分支 ─────────────────────────────


class TestLogBlockTruePaths:
    async def test_log_io_error_surfaced(self, tool):
        """磁盘日志存在但读不出（目录占位）→ LOG_FILE_IO_ERROR。"""
        (tool.process_manager.log_dir / "_no_owner" / f"bash_400_{_RUN}.log").mkdir(parents=True)

        result = await tool.read_log({"handle": encode_handle(400, None, _RUN), "block": True})

        assert result.success is False
        assert result.error_code == "LOG_FILE_IO_ERROR"

    async def test_disk_log_owner_mismatch_rejected(self, tool):
        """磁盘日志归属他会话：log(block=true) 越权被拒。"""
        _write_log(tool.process_manager.log_dir, 401, "echo hi", "sess-a", "hi\n")

        result = await tool.read_log(
            {"handle": encode_handle(401, "sess-a", _RUN), "block": True, "session_id": "sess-b"}
        )

        assert result.success is False
        assert result.error_code == "PROCESS_FORBIDDEN"

    async def test_disk_log_owner_match_allowed(self, tool):
        """同会话磁盘降级：success + source=file（对照组）。"""
        _write_log(tool.process_manager.log_dir, 402, "echo hi", "sess-a", "hi\n")

        result = await tool.read_log(
            {"handle": encode_handle(402, "sess-a", _RUN), "block": True, "session_id": "sess-a"}
        )

        assert result.success is True
        assert result.metadata["source"] == "file"
        assert result.output["output"] == "hi"
        # 更强：同 pid、仅命令身份不同的句柄读不到这份日志（定位不凭 pid）
        stranger = await tool.read_log(
            {"handle": encode_handle(402, "sess-a", "run-other"), "block": True, "session_id": "sess-a"}
        )
        assert stranger.success is False
        assert stranger.error_code == "PROCESS_NOT_FOUND"

    async def test_memory_completed_nonzero_exit_fails(self, tool):
        """内存完成态 + 非零退出：COMMAND_FAILED 带失败摘要。"""
        log_file = _write_log(tool.process_manager.log_dir, 310, "failing", None, "boom\n")
        tool.process_manager.active_processes[_ref(310)] = ProcessInfo(
            pid=310,
            command="failing",
            start_time=time.time(),
            log_file=log_file,
            status="completed",
            exit_code=3,
        )

        result = await tool.read_log({"handle": encode_handle(310, None, _RUN), "block": True})

        assert result.success is False
        assert result.error_code == "COMMAND_FAILED"
        assert "退出码: 3" in result.error
        assert result.metadata["exit_code"] == 3

    async def test_memory_completed_signal_exit_reports_signal(self, tool):
        """内存完成态 + 信号退出：失败消息与 metadata 带信号描述（对照组）。"""
        log_file = _write_log(tool.process_manager.log_dir, 311, "killed", None, "part\n")
        tool.process_manager.active_processes[_ref(311)] = ProcessInfo(
            pid=311,
            command="killed",
            start_time=time.time(),
            log_file=log_file,
            status="error",
            exit_code=137,
        )

        result = await tool.read_log({"handle": encode_handle(311, None, _RUN), "block": True})

        assert result.success is False
        assert "信号 9 (SIGKILL) 终止" in result.error
        assert result.metadata["terminated_by_signal"] == "信号 9 (SIGKILL) 终止"

    async def test_wait_loop_completion_nonzero_exit_fails(self, tool, tmp_path):
        """等待轮询期间进程失败退出：COMMAND_FAILED。

        注入真实子进程 + 不挂日志读取任务：真实链路里 _on_output_task_done
        的即时清理与轮询循环存在竞态（清理先到时 proc_info 被弹出，退出码
        落到磁盘降级路径），不挂读取任务即钉住循环内的非 running 迁移，
        使退出码经内存路径进入失败分支。
        """
        ws = tmp_path / "ws"
        ws.mkdir()
        log_file = _write_log(tool.process_manager.log_dir, 320, "delayed-fail", None, "some output\n")
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(0.6); import sys; sys.exit(5)",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        tool.process_manager.active_processes[ProcessRef(proc.pid, _RUN)] = ProcessInfo(
            pid=proc.pid,
            command="delayed-fail",
            start_time=time.time(),
            log_file=log_file,
            process=proc,
            status="running",
            metadata={"owner": "sess-a"},
        )
        try:
            result = await tool.read_log(
                {"handle": encode_handle(proc.pid, "sess-a", _RUN), "block": True, "session_id": "sess-a"}
            )

            assert result.success is False
            assert result.error_code == "COMMAND_FAILED"
            assert "退出码: 5" in result.error
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    async def test_wait_loop_completion_success_returns_output(self, tool, tmp_path):
        """等待轮询期间进程正常退出：success + output（零退出对照组）。"""
        ws = tmp_path / "ws"
        ws.mkdir()

        started = await tool.run_command(
            {"command": _sleep_exit(8, 0), "workspace": str(ws), "timeout": 5}
        )
        assert started.output["status"] == "running"
        handle = started.output["handle"]

        # block=true 等待上限 = min(默认 30s, MAX_TIMEOUT)，8s 进程在上限内完成
        result = await tool.read_log({"handle": handle, "block": True, "workspace": str(ws)})

        assert result.success is True
        assert result.output["status"] == "completed"
        assert result.output["exit_code"] == 0


# ───────────────────────────── kill / input / log 守卫 ─────────────────────────────


class TestTerminateAndInputGuards:
    async def test_terminate_without_handle_rejected(self, tool):
        result = await tool.terminate({})
        assert result.success is False
        assert result.error_code == "MISSING_HANDLE"

    async def test_input_without_handle_rejected(self, tool):
        result = await tool.send_input({})
        assert result.success is False
        assert result.error_code == "MISSING_HANDLE"

    async def test_input_without_text_rejected(self, tool):
        result = await tool.send_input({"handle": encode_handle(424242, None, _RUN_NONE)})
        assert result.success is False
        assert result.error_code == "MISSING_TEXT"

    async def test_input_unknown_process_rejected(self, tool):
        result = await tool.send_input({"handle": encode_handle(424242, None, _RUN_NONE), "text": "hi"})
        assert result.success is False
        assert result.error_code == "PROCESS_NOT_FOUND"

    async def test_input_owner_mismatch_rejected(self, tool, tmp_path):
        """运行中进程归属他会话：input 越权被拒（真实子进程）。"""
        ws = tmp_path / "ws"
        ws.mkdir()
        started = await tool.run_command(
            {"command": _sleep_exit(30, 0), "workspace": str(ws), "session_id": "sess-a", "timeout": 10}
        )
        assert started.output["status"] == "running"
        handle = started.output["handle"]

        result = await tool.send_input({"handle": handle, "text": "hello", "session_id": "sess-b"})

        assert result.success is False
        assert result.error_code == "PROCESS_FORBIDDEN"

    async def test_input_forbidden_char_fails_send(self, tool, tmp_path):
        """运行中进程收到禁字输入：INPUT_FAILED（真实子进程）。"""
        ws = tmp_path / "ws"
        ws.mkdir()
        started = await tool.run_command(
            {"command": _sleep_exit(30, 0), "workspace": str(ws), "session_id": "sess-a", "timeout": 10}
        )
        assert started.output["status"] == "running"
        handle = started.output["handle"]

        result = await tool.send_input(
            {"handle": handle, "text": "bad\x00input", "session_id": "sess-a"}
        )

        assert result.success is False
        assert result.error_code == "INPUT_FAILED"
        assert "禁止字符" in result.error

    async def test_input_owner_match_succeeds(self, tool, tmp_path):
        """同会话向运行中进程发送输入：success（对照组）。"""
        ws = tmp_path / "ws"
        ws.mkdir()
        started = await tool.run_command(
            {"command": _sleep_exit(30, 0), "workspace": str(ws), "session_id": "sess-a", "timeout": 10}
        )
        handle = started.output["handle"]

        result = await tool.send_input({"handle": handle, "text": "hello", "session_id": "sess-a"})

        assert result.success is True
        assert result.output["message"] == "输入已发送"


class TestReadLogPaths:
    async def test_read_log_io_error_surfaced(self, tool):
        """磁盘日志存在但读不出（目录占位）→ LOG_FILE_IO_ERROR。"""
        (tool.process_manager.log_dir / "_no_owner" / f"bash_500_{_RUN}.log").mkdir(parents=True)

        result = await tool.read_log({"handle": encode_handle(500, None, _RUN), "block": False})

        assert result.success is False
        assert result.error_code == "LOG_FILE_IO_ERROR"

    async def test_read_log_owner_mismatch_rejected(self, tool):
        """磁盘日志归属他会话：log 越权被拒（对照链路）。"""
        _write_log(tool.process_manager.log_dir, 501, "echo hi", "sess-a", "hi\n")

        result = await tool.read_log(
            {"handle": encode_handle(501, "sess-a", _RUN), "session_id": "sess-b"}
        )

        assert result.success is False
        assert result.error_code == "PROCESS_FORBIDDEN"
