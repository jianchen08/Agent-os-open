# @feature: FP-0.2.spill_guard bash 工具面 | @ci: plugins-coverage
"""bash 四工具「输出串扰」复现与回归（命令 A 的返回里出现命令 B 的输出）。

背景实证（装机库 2026-11-25 只读快照）：模型自述被串扰 105 轮 / 28 条管道
（「以为脚本没落盘」「以为测试没跑」而重复劳动）。本机探针：400 次顺序
spawn-and-reap 只有 351 个不同宿主 pid——宿主 pid 在分钟级即被复用。

一条命令的输出日志身份过去 = (会话目录, 宿主 pid)，定位靠「凭 pid 扫目录」。
pid 可复用 → 身份不唯一。本文件钉四条行为（全部经四工具公开面断言，不碰
ProcessManager 内部结构）：

1. 跨会话同号 pid：别的会话目录下的同号 pid 日志（旧命名与新命名两种形态）
   不得进入本命令的返回（输出 / 退出码）。
2. 同会话 pid 复用：两条命令复用同一宿主 pid 时句柄必须不同；旧句柄 log 读回
   的是旧命令自己的日志。
3. 活进程 pid 复用：旧句柄不得命中新进程——log 不读新进程输出、kill 不杀
   新进程、input 不写新进程 stdin。
4. 前一条命令的宿主进程已退出但后代仍持有管道（长命后台进程形态）：其余量
   输出不得写进复用同一 pid 的新命令日志，新命令的退出码不得被污染。

确定性：OS spawn 打桩（可控 pid / 输出 / 退出时序），事件驱动编排，不依赖
机器上的 WSL 与真实 pid 复用。
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

_MANAGER_MODULE = import_module("agentos_plugin_sdk.process_runtime.manager")

# 复现用宿主 pid：固定值即可（spawn 已打桩，pid 复用由测试编排，不依赖 OS）。
_PID = 43210


class _FakeStdin:
    """stdin 桩：记录收到的字节（断言 input 工具没有写到别的进程）。"""

    def __init__(self) -> None:
        self.received: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.received.append(data)

    async def drain(self) -> None:
        return None


class _FakeProcess:
    """最小 asyncio 子进程桩（只实现 ProcessManager 消费的面）。

    三种推进方式对应三种真实时序：
    - exit(code)：普通退出 = 管道 EOF + 宿主进程退出；
    - host_exit(code)：宿主进程先退、管道仍被后代持有（流不 EOF）；
    - close_pipes()：后代退出，管道 EOF。
    """

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdin = _FakeStdin()
        self.returncode: int | None = None
        self._exit_code = 0  # 宿主退出码：wait() 的返回值（_exited 置位后恒为 int）
        self._exited = asyncio.Event()

    def say(self, line: str) -> None:
        self.stdout.feed_data((line + "\n").encode())

    def host_exit(self, code: int) -> None:
        self.returncode = code
        self._exit_code = code
        self._exited.set()

    def close_pipes(self) -> None:
        self.stdout.feed_eof()
        self.stderr.feed_eof()

    def exit(self, code: int) -> None:
        self.close_pipes()
        self.host_exit(code)

    async def wait(self) -> int:
        await self._exited.wait()
        return self._exit_code

    def kill(self) -> None:
        self.exit(-9)


def _exited(pid: int, line: str, code: int = 0) -> _FakeProcess:
    proc = _FakeProcess(pid)
    proc.say(line)
    proc.exit(code)
    return proc


class _SpawnQueue:
    """spawn_local_process 桩：按调用顺序吐出预设进程（pid 复用由测试编排）。"""

    def __init__(self, *procs: _FakeProcess) -> None:
        self.procs = list(procs)
        self.calls = 0

    async def __call__(self, command: str, working_dir: str | None, env: dict[str, str], is_windows: bool) -> _FakeProcess:
        proc = self.procs[self.calls]
        self.calls += 1
        return proc


class _RecordOnlyBackend:
    """kill 桩：只让桩进程退出，绝不触碰真实 OS 进程。

    target = 本后端实例对应的那条命令的桩进程（每条命令各建一个后端实例）。
    """

    def __init__(self, target: _FakeProcess) -> None:
        self.target = target
        self.killed: list[int] = []

    async def kill(self, unit: Any, force: bool = True) -> None:
        self.killed.append(unit.pid)
        self.target.exit(-9)

    async def sample_memory(self) -> float | None:
        return None

    async def sample_unit_memory(self, unit: Any) -> int | None:
        return None


def _header(pid: int, command: str, owner: str | None) -> str:
    lines = ["# Bash Command Log", f"# Command: {command}", f"# PID: {pid}"]
    if owner is not None:
        lines.append(f"# Owner: {owner}")
    lines += ["# Started: 2026-11-01T00:00:00+00:00", "# Platform: Windows", f"# {'=' * 50}", ""]
    return "\n".join(lines)


def _foreign_log(path: Path, pid: int, line: str, exit_code: int, owner: str | None) -> None:
    """落一条「别的命令」的日志（头部格式与 ProcessManager 写头一致）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        _header(pid, f"echo {line}", owner) + f"{line}\n\n# Process ended with exit code: {exit_code}\n",
        encoding="utf-8",
    )


@pytest.fixture
async def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    """真 BashTool + 真 ProcessManager；只打桩 OS spawn 与 kill 后端。"""
    from tool import BashTool

    from agentos_plugin_sdk.process_runtime import ProcessManager

    ws = tmp_path / "ws"
    ws.mkdir()
    tool = BashTool()
    tool.process_manager = ProcessManager(log_dir=ws / "logs" / "bash")
    state: dict[str, Any] = {"tool": tool, "ws": ws, "backends": [], "spawn": None}

    def _local_backend() -> _RecordOnlyBackend:
        # 每条命令注册时取一次后端：按 spawn 顺序与桩进程一一对应
        backend = _RecordOnlyBackend(state["procs"][len(state["backends"])])
        state["backends"].append(backend)
        return backend

    monkeypatch.setattr(_MANAGER_MODULE, "_get_local_backend", _local_backend)
    yield state
    # 收尾：取消看门狗循环并清空进程表，防任务泄漏到后续用例。
    await tool.process_manager.shutdown_all()


def _arm(monkeypatch: pytest.MonkeyPatch, state: dict[str, Any], *procs: _FakeProcess) -> _SpawnQueue:
    spawn = _SpawnQueue(*procs)
    state["spawn"] = spawn
    state["procs"] = list(procs)
    monkeypatch.setattr(_MANAGER_MODULE, "spawn_local_process", spawn)
    return spawn


async def _run(state: dict[str, Any], command: str, owner: str | None, **extra: Any) -> Any:
    inputs: dict[str, Any] = {"command": command, "workspace": str(state["ws"]), "timeout": 20}
    if owner is not None:
        inputs["_owner"] = owner
    inputs.update(extra)
    return await state["tool"].run_command(inputs)


async def _settle(rounds: int = 6) -> None:
    """让事件循环空转若干拍（reader 落盘 / 清理回调执行）；事件驱动，不睡真实时间。"""
    for _ in range(rounds):
        await asyncio.sleep(0)


async def _wait_until(predicate: Any, timeout: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "前置条件在有界时间内未达成"
        await asyncio.sleep(0.01)


# ── 1. 跨会话同号 pid：别的会话目录下的同号日志不得进入本命令返回 ──


class TestOtherSessionSamePid:
    @pytest.mark.parametrize(
        "foreign_name",
        [
            # 旧命名（历史平铺/同号日志，装机位现存 937 个的形态）
            f"bash_{_PID}.log",
            # 现行命名的另一条命令形态（防「改回按 pid 前缀扫描」的拟合）
            f"bash_{_PID}_{('a' * 32)}.log",
        ],
        ids=["legacy_pid_only_name", "pid_prefixed_name"],
    )
    async def test_result_is_own_log_not_other_session_same_pid(
        self, harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch, foreign_name: str
    ) -> None:
        # 字典序更小的会话目录（sess-alpha < sess-zulu）里躺着同号 pid 的他方日志
        log_root = (harness["ws"] / "logs" / "bash").resolve()
        _foreign_log(log_root / "sess-alpha" / foreign_name, _PID, "FOREIGN-OUTPUT", 3, "sess-alpha")
        _arm(monkeypatch, harness, _exited(_PID, "OWN-OUTPUT", 0))

        result = await _run(harness, "echo OWN-OUTPUT", "sess-zulu")

        assert result.success, f"本命令 rc=0 却被判失败：{result.error}"
        assert result.output["exit_code"] == 0, "退出码取自别的会话的同号 pid 日志"
        assert "OWN-OUTPUT" in result.output["output"], "本命令自己的输出缺失"
        assert "FOREIGN-OUTPUT" not in result.output["output"], "别的会话的输出进入了本命令返回"

    async def test_own_session_log_wins_over_lexicographically_smaller_dirs(
        self, harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """区分输入：同一会话内命令跑完后再读回，仍取自己的（非字典序首个目录）。"""
        log_root = (harness["ws"] / "logs" / "bash").resolve()
        _foreign_log(log_root / "aaaa-other" / f"bash_{_PID}.log", _PID, "FOREIGN-OUTPUT", 0, "aaaa-other")
        _arm(monkeypatch, harness, _exited(_PID, "OWN-OUTPUT", 0))

        result = await _run(harness, "echo OWN-OUTPUT", "sess-zulu")
        log = await harness["tool"].read_log({"handle": result.output["handle"], "_owner": "sess-zulu"})

        assert log.success, log.error
        assert "OWN-OUTPUT" in log.output["output"]
        assert "FOREIGN-OUTPUT" not in log.output["output"], "log 工具读回了别的会话的日志"


# ── 2. 同会话 pid 复用：句柄唯一；旧句柄读回旧命令自己的日志 ──


class TestSameSessionPidReuse:
    async def test_same_pid_same_owner_commands_get_distinct_handles(
        self, harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """同会话两条命令复用同一宿主 pid：句柄必须可区分（否则旧句柄 = 新句柄）。"""
        _arm(
            monkeypatch,
            harness,
            _exited(_PID, "FIRST-OUTPUT", 0),
            _exited(_PID, "SECOND-OUTPUT", 0),
        )

        first = await _run(harness, "echo FIRST-OUTPUT", "sess-a")
        second = await _run(harness, "echo SECOND-OUTPUT", "sess-a")

        assert first.success, first.error
        assert second.success, second.error
        assert first.output["handle"] != second.output["handle"], "同 pid 同 owner 的两条命令编出了同一句柄"
        # 各自的返回互不掺杂
        assert "FIRST-OUTPUT" in first.output["output"], "命令 1 的返回缺自己的输出"
        assert "SECOND-OUTPUT" not in first.output["output"], "命令 1 的返回掺入了命令 2 的输出"
        assert "SECOND-OUTPUT" in second.output["output"], "命令 2 的返回缺自己的输出"
        assert "FIRST-OUTPUT" not in second.output["output"], "命令 2 的返回掺入了命令 1 的输出"

    @pytest.mark.parametrize("second_code", [0, 5], ids=["second_rc0", "second_rc5"])
    async def test_stale_handle_reads_its_own_log_after_pid_reuse(
        self, harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch, second_code: int
    ) -> None:
        """区分输入：复用 pid 的第二条命令退出码不同（0 / 5）。

        命令 1 结束后 pid 被命令 2 复用；命令 1 的句柄读回的必须是命令 1 的
        日志与退出码，不是命令 2 的。
        """
        _arm(
            monkeypatch,
            harness,
            _exited(_PID, "FIRST-OUTPUT", 0),
            _exited(_PID, "SECOND-OUTPUT", second_code),
        )

        first = await _run(harness, "echo FIRST-OUTPUT", "sess-a")
        second = await _run(harness, "echo SECOND-OUTPUT", "sess-a")
        log = await harness["tool"].read_log({"handle": first.output["handle"], "_owner": "sess-a"})

        assert log.success, log.error
        assert "FIRST-OUTPUT" in log.output["output"], "旧句柄读不到自己那条命令的输出"
        assert "SECOND-OUTPUT" not in log.output["output"], "旧句柄读到了复用同一 pid 的另一条命令"
        assert log.output["exit_code"] == 0, "旧句柄读回了另一条命令的退出码"
        # 对照：第二条命令的返回是它自己的（两条命令确为不同命令、退出码可区分）
        if second_code == 0:
            assert second.success, second.error
            assert second.output["exit_code"] == 0
        else:
            assert not second.success, "rc=5 的命令被判成功"
            assert second.metadata["exit_code"] == second_code


# ── 3. 活进程 pid 复用：旧句柄不得命中新进程 ──


class TestStaleHandleVersusLiveProcess:
    async def test_stale_handle_log_does_not_read_live_process_output(
        self, harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live = _FakeProcess(_PID)
        _arm(monkeypatch, harness, _exited(_PID, "FIRST-OUTPUT", 0), live)

        first = await _run(harness, "echo FIRST-OUTPUT", "sess-a")
        live.say("SECOND-LIVE-OUTPUT")
        second = await _run(harness, "echo SECOND-LIVE-OUTPUT", "sess-a", background=True)
        assert second.output["status"] == "running"
        log = await harness["tool"].read_log({"handle": first.output["handle"], "_owner": "sess-a"})

        assert log.success, log.error
        assert log.output["status"] == "completed", "旧句柄命中了复用同一 pid 的活进程"
        assert "SECOND-LIVE-OUTPUT" not in log.output["output"], "旧句柄读到了别的命令的实时输出"

    async def test_stale_handle_kill_does_not_kill_live_process(
        self, harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live = _FakeProcess(_PID)
        _arm(monkeypatch, harness, _exited(_PID, "FIRST-OUTPUT", 0), live)

        first = await _run(harness, "echo FIRST-OUTPUT", "sess-a")
        second = await _run(harness, "echo sleep 999", "sess-a", background=True)
        killed = await harness["tool"].terminate({"handle": first.output["handle"], "_owner": "sess-a"})
        probe = await harness["tool"].read_log({"handle": second.output["handle"], "_owner": "sess-a"})

        assert killed.success is False, "旧句柄 kill 成功了——杀掉的是复用同一 pid 的别的命令"
        assert killed.error_code == "PROCESS_NOT_FOUND"
        assert [b.killed for b in harness["backends"]] == [[], []], "旧句柄的 kill 触达了别的命令的进程"
        assert live.returncode is None, "别的命令的进程被旧句柄杀掉"
        assert probe.success, probe.error
        assert probe.output["status"] == "running", "别的命令必须仍在运行"

    async def test_stale_handle_input_does_not_reach_live_process(
        self, harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live = _FakeProcess(_PID)
        _arm(monkeypatch, harness, _exited(_PID, "FIRST-OUTPUT", 0), live)

        first = await _run(harness, "echo FIRST-OUTPUT", "sess-a")
        second = await _run(harness, "echo sleep 999", "sess-a", background=True)
        # 前置：第二条命令确已启动（否则「没触达活进程」可能是命令根本没拉起，
        # 变异①删掉定位逻辑时会因错误原因通过）
        from tool import decode_handle

        from agentos_plugin_sdk.process_runtime import ProcessRef

        decoded = decode_handle(second.output["handle"])
        assert decoded is not None, "前置：第二条命令的句柄应可解码"
        second_ref = ProcessRef(decoded.pid, decoded.run_id)
        assert harness["spawn"].calls == 2, "前置：spawn 应已发生两次"
        assert second_ref in harness["tool"].process_manager.active_processes, (
            "前置：第二条命令（复用同 pid 的活命令）应在进程表里"
        )
        sent = await harness["tool"].send_input({"handle": first.output["handle"], "text": "y", "_owner": "sess-a"})

        assert sent.success is False, "旧句柄 input 成功了——文本写进了别的命令的 stdin"
        assert live.stdin.received == [], "别的命令的 stdin 收到了写给旧命令的输入"


# ── 4. 前一条命令宿主进程已退、后代仍持有管道（长命后台进程形态） ──


class TestLeftoverReaderOfReusedPid:
    async def test_leftover_output_and_exit_code_stay_out_of_new_command(
        self, harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first_proc = _FakeProcess(_PID)
        second_proc = _FakeProcess(_PID)
        _arm(monkeypatch, harness, first_proc, second_proc)

        # 命令 1：后台长命命令，宿主进程以 rc=7 先退，后代继续持有 stdout
        first = await _run(harness, "echo FIRST-EARLY", "sess-a", background=True)
        first_proc.say("FIRST-EARLY")
        first_proc.host_exit(7)
        await _settle()

        # 命令 2：复用同一宿主 pid（OS 侧 pid 已释放）
        second_task = asyncio.get_running_loop().create_task(_run(harness, "echo sleep 999", "sess-a"))
        await _wait_until(lambda: harness["spawn"].calls == 2)
        await _settle()

        # 命令 1 的后代继续产出后退出；命令 2 正常结束
        first_proc.say("LEFTOVER-FROM-FIRST-COMMAND")
        first_proc.close_pipes()
        await _settle()
        second_proc.say("SECOND-OWN-OUTPUT")
        second_proc.exit(0)
        second = await second_task

        assert second.success, f"命令 2 rc=0 却被判失败：{second.error}"
        assert second.output["exit_code"] == 0, "命令 2 的退出码被前一条命令污染"
        assert "SECOND-OWN-OUTPUT" in second.output["output"]
        assert "LEFTOVER-FROM-FIRST-COMMAND" not in second.output["output"], "前一条命令的后代输出写进了新命令的日志"

        # 命令 1 的日志完整保留自己的全部输出，且不含命令 2 的输出
        first_log = await harness["tool"].read_log({"handle": first.output["handle"], "_owner": "sess-a"})
        assert first_log.success, first_log.error
        assert "FIRST-EARLY" in first_log.output["output"]
        assert "LEFTOVER-FROM-FIRST-COMMAND" in first_log.output["output"]
        assert "SECOND-OWN-OUTPUT" not in first_log.output["output"]
