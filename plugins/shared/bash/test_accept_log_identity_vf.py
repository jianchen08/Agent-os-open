# @feature: FP-0.2.spill_guard bash 工具面 | @ci: plugins-coverage
"""验收 V-F 独立验收测试（bash 四工具层）：凭句柄定位不得串到别的命令（ADR 2026-11-25）。

由独立验收方签发，对实现方只读；与实现方自产用例（test_log_identity_crosstalk.py）
互不依赖。全部经四工具公开面（run_command / read_log / send_input / terminate）
断言行为，钉五组性质：

a) 对抗性 pid 复用：同会话 / 跨会话，两条命令的句柄与日志路径不同，log 工具读回
   的都是各自命令自己的输出与退出码；
b) owner 缺失：两条无身份命令落 _no_owner 专用目录、落点不同、互不可读，逐条
   WARNING 留痕；
c) 句柄寻址：两条同 pid 命令并发存活 / 一条已结束另一条复用 pid——凭任一句柄
   log / input / kill 只触达它自己那条命令；上一版 bs1 句柄对三工具一律
   INVALID_HANDLE 且不产生任何副作用；伪造 owner 的句柄在磁盘路径被拒；
d) 磁盘降级：条目退表、已收尾登记不可用（sidecar 重启）后，凭句柄仍只读回
   自己的日志（block 两态）；前台完成路径返回的是本命令自己的输出与退出码；
e) 性质：N 条同 pid 命令的句柄两两不同，对应日志路径两两不同。

确定性：OS spawn 与击杀后端全打桩（pid / 输出 / 退出由用例编排），事件驱动收尾，
不睡真实时间，不依赖机器上的 shell 与真实 pid 复用。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from tool import BashTool, ToolResult, decode_handle, encode_handle

import agentos_plugin_sdk.process_runtime.manager as manager_module
from agentos_plugin_sdk.process_runtime import ProcessManager, ProcessRef

pytestmark = pytest.mark.unit

# 全文件复用同一个宿主 pid：pid 复用由桩编排（不依赖 OS），被测面是身份与定位。
PID = 13579
_NO_OWNER_DIR = "_no_owner"

# 上一版句柄（scheme bs1，仅 pid + owner）：由修复前代码（a0d462a2a5^ 的 tool.encode_handle）
# 实际生成，校验和合法。pid 与同号活命令对应，用来证明旧句柄够不到它。
LEGACY_PID = 43210
LEGACY_HANDLE_OWNER = "bs1.eyJwaWQiOjQzMjEwLCJvd25lciI6InNlc3MtYSJ9.8887495a"  # pid=43210 owner=sess-a
LEGACY_HANDLE_OWNERLESS = "bs1.eyJwaWQiOjQzMjEwLCJvd25lciI6bnVsbH0.e6a37ac9"  # pid=43210 owner=None

# 会话身份 → 日志落点目录名（ADR 2026-11-25 D4：有身份落 <根>/<会话键>/，缺失落专用目录）
_SESSION_DIRS = {"sess-a": "sess-a", "sess-b": "sess-b", "sess/a": "sess_a", "sess a": "sess_a"}


class _Stdin:
    """stdin 桩：记录收到的字节（断言输入没有写进别的命令）。"""

    def __init__(self) -> None:
        self.received: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.received.append(data)

    async def drain(self) -> None:
        """asyncio stdin.drain 的桩：立即返回。"""


class _Proc:
    """最小子进程桩（只实现 ProcessManager 消费的面）。"""

    def __init__(self, marker: str, pid: int = PID) -> None:
        self.pid = pid
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdin = _Stdin()
        self.returncode: int | None = None
        self._code = 0
        self._exited = asyncio.Event()
        self.stdout.feed_data(f"{marker}\n".encode())

    def finish(self, code: int = 0) -> None:
        """管道 EOF + 宿主进程退出（普通退出形态）。"""
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self.host_exit(code)

    def host_exit(self, code: int) -> None:
        self.returncode = code
        self._code = code
        self._exited.set()

    async def wait(self) -> int:
        await self._exited.wait()
        return self._code

    def kill(self) -> None:
        if self.returncode is None:
            self.finish(-9)


class _Backend:
    """击杀后端桩：只记录击杀目标并让对应桩进程退出，绝不触碰真实 OS 进程。"""

    def __init__(self, proc: _Proc) -> None:
        self.proc = proc
        self.killed: list[int] = []

    async def kill(self, unit: Any, force: bool = True) -> None:
        self.killed.append(unit.pid)
        self.proc.kill()

    async def kill_host_tree(self, host_pid: int) -> None:
        self.killed.append(host_pid)
        self.proc.kill()

    async def sample_memory(self) -> float | None:
        return None

    async def sample_unit_memory(self, unit: Any) -> int | None:
        return None


class _Rig:
    """真 BashTool + 真 ProcessManager；只打桩 OS spawn 与击杀后端。"""

    def __init__(self, tmp_path: Path) -> None:
        self.tool = BashTool()
        self.workspace = str(tmp_path / "ws")
        self.project_root = str(tmp_path / "proj")
        self.log_root = (tmp_path / "proj" / "logs" / "bash").resolve()
        self.tool.process_manager = ProcessManager(log_dir=self.log_root)
        self.pending: list[_Proc] = []
        self.backends: dict[int, _Backend] = {}
        self._last: _Proc | None = None

    async def spawn(self, command: str, working_dir: str | None, env: dict[str, str], is_windows: bool) -> _Proc:
        self._last = self.pending.pop(0)
        return self._last

    def local_backend(self) -> _Backend:
        assert self._last is not None, "本地后端必在 spawn 之后取"
        backend = _Backend(self._last)
        self.backends[id(self._last)] = backend
        return backend


class _Cmd(NamedTuple):
    """一条已登记命令：句柄 + 它的桩进程 / 击杀后端 / 进程表键 / 日志路径。"""

    handle: str
    proc: _Proc
    backend: _Backend
    ref: ProcessRef
    log_path: Path


@pytest.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Rig]:
    # 缺省日志根落 tmp：本夹具显式传 project_root，只是不让构造的目录创建/清扫落到仓内运行目录。
    monkeypatch.setenv("AGENTOS_PROJECT_ROOT", str(tmp_path / "default_root"))
    stubs = _Rig(tmp_path)
    monkeypatch.setattr(manager_module, "spawn_local_process", stubs.spawn)
    monkeypatch.setattr(manager_module, "_get_local_backend", stubs.local_backend)
    yield stubs
    await stubs.tool.process_manager.shutdown_all()


def _inputs(rig: _Rig, owner: str | None, **extra: Any) -> dict[str, Any]:
    """工具入参：workspace 必带；owner 有值时经内核注入键 _owner 传入。"""
    inputs: dict[str, Any] = {"workspace": rig.workspace}
    if owner is not None:
        inputs["_owner"] = owner
    inputs.update(extra)
    return inputs


def _no_owner(inputs: dict[str, Any]) -> None:
    """owner 解析桩：恒无身份。"""


def _markers(text: str, markers: tuple[str, ...]) -> set[str]:
    """文本里出现的命令标记集合（按整行匹配）。"""
    return {marker for marker in markers if marker in text.splitlines()}


async def _spawn(
    rig: _Rig,
    marker: str,
    owner: str | None,
    *,
    live: bool = False,
    code: int = 0,
    pid: int = PID,
) -> _Cmd:
    """经真实 bash 工具登记一条命令（background 形态，句柄恒可得）。

    命令文本不含标记，标记只出现在输出里；live=False 时登记后即让桩进程以 code 退出。
    """
    proc = _Proc(marker, pid)
    rig.pending.append(proc)
    # 活命令走后台立即返回，避免前台轮询的真实计时
    result = await rig.tool.run_command(
        _inputs(rig, owner, project_root=rig.project_root, command="true", background=True)
    )
    assert result.success, f"命令 {marker!r} 登记失败：{result.error}"
    handle = str(result.output["handle"])
    decoded = decode_handle(handle)
    assert decoded is not None, "bash 返回的句柄应可解码"
    ref = ProcessRef(decoded.pid, decoded.run_id)
    backend = rig.backends[id(proc)]
    info = rig.tool.process_manager.get_process_info(ref)
    assert info is not None, "前置：刚登记的命令在进程表里"
    cmd = _Cmd(handle, proc, backend, ref, info.log_file)
    if not live:
        await _finish(rig, cmd, code)
    else:
        # 活命令的输出由异步 reader 落盘：等到本命令的标记进了它自己的日志再放行
        await _wait_logged(cmd, marker)
    return cmd


async def _wait_logged(cmd: _Cmd, marker: str) -> None:
    """等 marker 出现在这条命令自己的日志里（事件循环让点驱动 reader，不睡真实时间）。"""
    for _ in range(500):
        if cmd.log_path.exists() and marker in _markers(cmd.log_path.read_text(encoding="utf-8"), (marker,)):
            return
        await asyncio.sleep(0)
    raise AssertionError(f"前置未达成：命令 {marker!r} 的输出没有落进它自己的日志")


async def _finish(rig: _Rig, cmd: _Cmd, code: int = 0) -> None:
    """让桩进程退出并等命令收尾退表（EOF 驱动 + 事件循环让点，不睡真实时间）。"""
    cmd.proc.finish(code)
    await rig.tool.process_manager.wait_output_settled(cmd.ref, timeout=10.0)
    for _ in range(50):
        if cmd.ref not in rig.tool.process_manager.active_processes:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"前置未达成：命令 {cmd.handle!r} 收尾后条目应已退表")


async def _foreground(rig: _Rig, marker: str, owner: str | None, *, code: int = 0) -> ToolResult:
    """前台完成路径：命令在轮询前已退出，bash 工具的返回即命令结果。"""
    proc = _Proc(marker)
    proc.finish(code)
    rig.pending.append(proc)
    return await rig.tool.run_command(_inputs(rig, owner, project_root=rig.project_root, command="true", timeout=5))


def _assert_read(
    result: ToolResult,
    marker: str,
    code: int | None,
    others: tuple[str, ...],
    *,
    status: str = "completed",
) -> None:
    """log 工具读回的必须恰好是 marker 这条命令：自己的输出在、别人的不在、退出码是自己的。"""
    assert result.success, f"log 工具没读回命令 {marker!r} 自己的日志：{result.error}"
    output = str(result.output["output"])
    assert marker in _markers(output, (marker, *others)), f"命令 {marker!r} 自己的输出缺失：{output!r}"
    assert not _markers(output, others), f"读回了别的命令的输出：{output!r}"
    assert result.output["status"] == status, f"状态不是 {status}：{result.output!r}"
    if code is not None:
        assert result.output.get("exit_code") == code, f"退出码不是命令 {marker!r} 自己的：{result.output!r}"


async def _restart(rig: _Rig) -> None:
    """模拟 sidecar 重启：全新 ProcessManager（进程表与已收尾登记皆空），日志根不变。"""
    await rig.tool.process_manager.shutdown_all()
    rig.tool.process_manager = ProcessManager(log_dir=rig.log_root)


# ── a) 对抗性 pid 复用 ──────────────────────────────────────────────


class TestSamePidSameSession:
    async def test_each_command_gets_its_own_handle_log_and_read_back(self, rig: _Rig) -> None:
        cmd_a = await _spawn(rig, "OUT-A", "sess-a", code=0)
        cmd_b = await _spawn(rig, "OUT-B", "sess-a", code=5)

        assert cmd_a.ref.pid == cmd_b.ref.pid == PID, "前置：两条命令宿主 pid 相同"
        assert cmd_a.handle != cmd_b.handle, "同 pid 同 owner 的两条命令句柄相同"
        assert cmd_a.log_path.parent == cmd_b.log_path.parent, "前置：同一会话落同一目录"
        assert cmd_a.log_path != cmd_b.log_path, "同 pid 的两条命令共用日志文件"
        assert _markers(cmd_a.log_path.read_text(encoding="utf-8"), ("OUT-A", "OUT-B")) == {"OUT-A"}
        assert _markers(cmd_b.log_path.read_text(encoding="utf-8"), ("OUT-A", "OUT-B")) == {"OUT-B"}

        _assert_read(
            await rig.tool.read_log(_inputs(rig, "sess-a", handle=cmd_a.handle)), "OUT-A", 0, ("OUT-B",)
        )
        _assert_read(
            await rig.tool.read_log(_inputs(rig, "sess-a", handle=cmd_b.handle)), "OUT-B", 5, ("OUT-A",)
        )


class TestSamePidAcrossSessions:
    async def test_each_session_reads_only_its_own_command(self, rig: _Rig) -> None:
        cmd_a = await _spawn(rig, "OUT-A", "sess-a", code=0)
        cmd_b = await _spawn(rig, "OUT-B", "sess-b", code=4)

        assert cmd_a.log_path.parent != cmd_b.log_path.parent, "不同会话的日志落进了同一目录"
        assert cmd_a.log_path.parent == rig.log_root / "sess-a"
        assert cmd_b.log_path.parent == rig.log_root / "sess-b"
        _assert_read(
            await rig.tool.read_log(_inputs(rig, "sess-a", handle=cmd_a.handle)), "OUT-A", 0, ("OUT-B",)
        )
        _assert_read(
            await rig.tool.read_log(_inputs(rig, "sess-b", handle=cmd_b.handle)), "OUT-B", 4, ("OUT-A",)
        )
        # 拿别的会话的句柄来读：越权拒绝（不是读到别人的日志）
        stolen = await rig.tool.read_log(_inputs(rig, "sess-a", handle=cmd_b.handle))
        assert not stolen.success, "凭别的会话的句柄读到了日志"
        assert stolen.error_code == "PROCESS_FORBIDDEN"


# ── b) owner 缺失 ───────────────────────────────────────────────────


class TestOwnerlessCommands:
    async def test_ownerless_commands_land_apart_stay_isolated_and_leave_a_trace(
        self, rig: _Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # 无身份调用：工具侧 owner 解析恒 None（隔离上下文未注入会话身份的形态）
        monkeypatch.setattr(BashTool, "_owner_from_inputs", staticmethod(_no_owner))
        with caplog.at_level(logging.WARNING, logger=manager_module.logger.name):
            cmd_a = await _spawn(rig, "OUT-A", None, code=0)
            cmd_b = await _spawn(rig, "OUT-B", None, code=3)

        assert cmd_a.log_path.parent == cmd_b.log_path.parent == rig.log_root / _NO_OWNER_DIR, (
            "无身份命令没有落专用目录"
        )
        assert cmd_a.log_path != cmd_b.log_path, "两条无身份命令共用日志文件"
        assert list(rig.log_root.glob("bash_*.log")) == [], "日志根目录出现了平铺的命令日志"

        traces = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and record.name == manager_module.logger.name
        ]
        assert len(traces) == 2, f"owner 缺失应逐条告警留痕，实际 {len(traces)} 条"
        assert all(_NO_OWNER_DIR in trace for trace in traces), "留痕未如实说明落点"

        _assert_read(await rig.tool.read_log({"handle": cmd_a.handle, "workspace": rig.workspace}), "OUT-A", 0, ("OUT-B",))
        _assert_read(await rig.tool.read_log({"handle": cmd_b.handle, "workspace": rig.workspace}), "OUT-B", 3, ("OUT-A",))


# ── c) 句柄寻址 ─────────────────────────────────────────────────────


class TestHandleAddressing:
    async def test_concurrent_live_same_pid_each_handle_reaches_only_its_own_command(self, rig: _Rig) -> None:
        cmd_a = await _spawn(rig, "OUT-A", "sess-a", live=True)
        cmd_b = await _spawn(rig, "OUT-B", "sess-a", live=True)
        assert set(rig.tool.process_manager.active_processes) == {cmd_a.ref, cmd_b.ref}, (
            "两条同 pid 的活命令应各占一个进程表条目"
        )
        assert cmd_a.log_path != cmd_b.log_path, "同 pid 的两条活命令共用日志文件"
        assert _markers(cmd_a.log_path.read_text(encoding="utf-8"), ("OUT-A", "OUT-B")) == {"OUT-A"}
        assert _markers(cmd_b.log_path.read_text(encoding="utf-8"), ("OUT-A", "OUT-B")) == {"OUT-B"}

        sent_a = await rig.tool.send_input(_inputs(rig, "sess-a", handle=cmd_a.handle, text="for-a"))
        assert sent_a.success, sent_a.error
        assert any(b"for-a" in chunk for chunk in cmd_a.proc.stdin.received), "输入没有到达目标命令"
        assert cmd_b.proc.stdin.received == [], "发给命令 A 的输入写进了同 pid 的命令 B"
        _assert_read(
            await rig.tool.read_log(_inputs(rig, "sess-a", handle=cmd_a.handle)), "OUT-A", None, ("OUT-B",), status="running"
        )

        killed = await rig.tool.terminate(_inputs(rig, "sess-a", handle=cmd_a.handle))
        assert killed.success, killed.error
        assert cmd_a.backend.killed == [PID]
        assert cmd_b.backend.killed == [], "终止命令 A 触达了同 pid 的命令 B"

        await _retire_of(rig, cmd_a)
        info_b = rig.tool.process_manager.get_process_info(cmd_b.ref)
        assert info_b is not None, "命令 B 的条目被同 pid 的命令 A 收尾时清掉"
        assert info_b.status == "running", f"命令 B 的状态被改写为 {info_b.status}"
        assert cmd_b.proc.returncode is None, "命令 B 的进程被杀"
        _assert_read(
            await rig.tool.read_log(_inputs(rig, "sess-a", handle=cmd_b.handle)), "OUT-B", None, ("OUT-A",), status="running"
        )

        # 命令 A 已收尾：它的句柄 input / kill 查无，落不到还在跑的命令 B 上
        late = await rig.tool.send_input(_inputs(rig, "sess-a", handle=cmd_a.handle, text="late"))
        assert not late.success, "已收尾命令的句柄把输入发给了同 pid 的活命令"
        assert late.error_code == "PROCESS_NOT_FOUND"
        assert cmd_b.proc.stdin.received == []
        stale_kill = await rig.tool.terminate(_inputs(rig, "sess-a", handle=cmd_a.handle))
        assert not stale_kill.success, "已收尾命令的句柄杀掉了同 pid 的活命令"
        assert stale_kill.error_code == "PROCESS_NOT_FOUND"
        assert cmd_b.backend.killed == []

    async def test_stale_handle_never_reaches_the_command_that_reused_the_pid(self, rig: _Rig) -> None:
        first = await _spawn(rig, "OUT-A", "sess-a", code=0)
        second = await _spawn(rig, "OUT-B", "sess-a", live=True)

        for block in (False, True):
            _assert_read(
                await rig.tool.read_log(_inputs(rig, "sess-a", handle=first.handle, block=block)),
                "OUT-A",
                0,
                ("OUT-B",),
            )
        sent = await rig.tool.send_input(_inputs(rig, "sess-a", handle=first.handle, text="x"))
        assert not sent.success, "旧句柄把输入发给了复用该 pid 的命令"
        assert sent.error_code == "PROCESS_NOT_FOUND"
        assert second.proc.stdin.received == []
        killed = await rig.tool.terminate(_inputs(rig, "sess-a", handle=first.handle))
        assert not killed.success, "旧句柄杀掉了复用该 pid 的命令"
        assert killed.error_code == "PROCESS_NOT_FOUND"
        assert second.backend.killed == []
        assert second.proc.returncode is None

    @pytest.mark.parametrize(
        ("legacy_handle", "ownerless"),
        [(LEGACY_HANDLE_OWNER, False), (LEGACY_HANDLE_OWNERLESS, True)],
        ids=["legacy_owner_sess_a", "legacy_ownerless"],
    )
    async def test_legacy_bs1_handle_is_invalid_for_all_three_tools_and_has_no_side_effect(
        self, rig: _Rig, monkeypatch: pytest.MonkeyPatch, legacy_handle: str, ownerless: bool
    ) -> None:
        """旧句柄的 pid 上恰有一条同号活命令、调用方身份与旧句柄 owner 一致：仍必须显式失效。"""
        if ownerless:
            monkeypatch.setattr(BashTool, "_owner_from_inputs", staticmethod(_no_owner))
        owner = None if ownerless else "sess-a"
        live = await _spawn(rig, "OUT-LIVE", owner, live=True, pid=LEGACY_PID)
        inputs = _inputs(rig, owner, handle=legacy_handle)

        read = await rig.tool.read_log(inputs)
        sent = await rig.tool.send_input({**inputs, "text": "y"})
        killed = await rig.tool.terminate(inputs)
        for result in (read, sent, killed):
            assert not result.success, "上一版 bs1 句柄被接受了"
            assert result.error_code == "INVALID_HANDLE", result.error_code

        assert live.proc.stdin.received == [], "旧句柄的 input 写进了同号活命令的 stdin"
        assert live.backend.killed == [], "旧句柄的 kill 杀掉了同号活命令"
        assert live.proc.returncode is None
        probe = await rig.tool.read_log(_inputs(rig, owner, handle=live.handle))
        assert probe.success, probe.error
        assert probe.output["status"] == "running", "同号活命令被旧句柄影响"

    async def test_forged_owner_handle_is_forbidden_on_the_disk_path(self, rig: _Rig) -> None:
        """会话键碰撞："sess/a" 与 "sess a" 归一后同落一个会话目录——磁盘路径的身份链第二段必须拒绝。"""
        victim = await _spawn(rig, "OUT-VICTIM", "sess/a", code=0)
        assert victim.log_path.parent == rig.log_root / "sess_a", "前置：受害命令的日志落在归一后的会话目录"
        victim_id = decode_handle(victim.handle)
        assert victim_id is not None, "前置：受害命令的句柄应可解码"
        assert victim_id.run_id, "前置：句柄携带命令身份"
        _assert_read(
            await rig.tool.read_log(_inputs(rig, "sess/a", handle=victim.handle)), "OUT-VICTIM", 0, ()
        )
        # 调用方自称 "sess a"（过第一段校验），冒用受害命令的 (pid, run_id)
        forged = encode_handle(victim_id.pid, "sess a", victim_id.run_id)

        rejected = await rig.tool.read_log(_inputs(rig, "sess a", handle=forged))
        assert not rejected.success, "伪造 owner 的句柄读到了别的会话的命令日志"
        assert rejected.error_code == "PROCESS_FORBIDDEN"

        await _restart(rig)  # 已收尾登记不可用 → 规则路径落到同一会话目录：同样拒绝
        rejected_again = await rig.tool.read_log(_inputs(rig, "sess a", handle=forged))
        assert not rejected_again.success, "sidecar 重启后伪造 owner 的句柄读到了别的会话的命令日志"
        assert rejected_again.error_code == "PROCESS_FORBIDDEN"


async def _retire_of(rig: _Rig, cmd: _Cmd) -> None:
    """等一条（已被终止的）命令收尾退表。"""
    await rig.tool.process_manager.wait_output_settled(cmd.ref, timeout=10.0)
    for _ in range(50):
        if cmd.ref not in rig.tool.process_manager.active_processes:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"前置未达成：命令 {cmd.handle!r} 收尾后条目应已退表")


# ── d) 磁盘降级 ─────────────────────────────────────────────────────


class TestDegradedReadByHandle:
    async def test_after_cleanup_each_handle_reads_only_its_own_log(self, rig: _Rig) -> None:
        cmd_a = await _spawn(rig, "OUT-A", "sess-a", code=0)
        cmd_b = await _spawn(rig, "OUT-B", "sess-a", code=5)
        for handle, marker, code, other in (
            (cmd_a.handle, "OUT-A", 0, "OUT-B"),
            (cmd_b.handle, "OUT-B", 5, "OUT-A"),
        ):
            for block in (False, True):
                result = await rig.tool.read_log(_inputs(rig, "sess-a", handle=handle, block=block))
                _assert_read(result, marker, code, (other,))
                assert result.metadata["source"] == "file", "前置：条目已退表，应走磁盘路径"

    async def test_after_sidecar_restart_each_handle_still_reads_only_its_own_log(self, rig: _Rig) -> None:
        cmd_a = await _spawn(rig, "OUT-A", "sess-a", code=0)
        cmd_b = await _spawn(rig, "OUT-B", "sess-a", code=5)
        cmd_c = await _spawn(rig, "OUT-C", "sess-b", code=2)
        await _restart(rig)
        assert rig.tool.process_manager.active_processes == {}, "前置：重启后进程表为空"

        for owner, handle, marker, code in (
            ("sess-a", cmd_a.handle, "OUT-A", 0),
            ("sess-a", cmd_b.handle, "OUT-B", 5),
            ("sess-b", cmd_c.handle, "OUT-C", 2),
        ):
            others = tuple(m for m in ("OUT-A", "OUT-B", "OUT-C") if m != marker)
            result = await rig.tool.read_log(_inputs(rig, owner, handle=handle))
            _assert_read(result, marker, code, others)
            assert result.metadata["source"] == "file"

    async def test_foreground_completion_returns_each_commands_own_output_and_exit_code(self, rig: _Rig) -> None:
        """最高频路径：快命令在轮询前已结束，bash 工具的返回即命令结果。"""
        first = await _foreground(rig, "OUT-A", "sess-a", code=0)
        assert first.success, first.error
        assert _markers(str(first.output["output"]), ("OUT-A", "OUT-B")) == {"OUT-A"}
        assert first.output["exit_code"] == 0

        second = await _foreground(rig, "OUT-B", "sess-a", code=6)
        assert not second.success, "rc=6 的命令被判成功"
        assert second.error_code == "COMMAND_FAILED"
        assert second.metadata["exit_code"] == 6, "退出码不是本命令自己的"
        assert _markers(str(second.metadata["stdout"]), ("OUT-A", "OUT-B")) == {"OUT-B"}

        third = await _foreground(rig, "OUT-C", "sess-a", code=0)
        assert third.success, third.error
        assert _markers(str(third.output["output"]), ("OUT-A", "OUT-B", "OUT-C")) == {"OUT-C"}
        assert third.output["exit_code"] == 0


# ── e) 性质：N 条同 pid 命令句柄与日志路径两两不同 ──────────────────

_N = 18
_OWNER_PLANS = {
    "single_session": ("sess-a",) * _N,
    "two_sessions_alternating": tuple(("sess-a", "sess-b")[i % 2] for i in range(_N)),
}


class TestPairwiseDistinctHandles:
    @pytest.mark.parametrize("plan_name", sorted(_OWNER_PLANS))
    async def test_n_same_pid_commands_get_pairwise_distinct_handles_and_logs(
        self, rig: _Rig, plan_name: str
    ) -> None:
        owners = _OWNER_PLANS[plan_name]
        markers = tuple(f"OUT-{i:02d}" for i in range(_N))
        cmds = [await _spawn(rig, marker, owner, code=i % 7) for i, (marker, owner) in enumerate(zip(markers, owners, strict=True))]

        handles = [cmd.handle for cmd in cmds]
        assert len(set(handles)) == _N, f"出现了重复的句柄（{len(set(handles))} / {_N}）"
        assert len({cmd.ref for cmd in cmds}) == _N, "出现了重复的进程表键"
        paths = [cmd.log_path for cmd in cmds]
        assert len(set(paths)) == _N, f"出现了重复的日志路径（{len(set(paths))} / {_N}）"
        assert all(cmd.ref.pid == PID for cmd in cmds), "前置：全部命令宿主 pid 相同"

        for i, (cmd, marker, owner) in enumerate(zip(cmds, markers, owners, strict=True)):
            text = cmd.log_path.read_text(encoding="utf-8")
            assert _markers(text, markers) == {marker}, f"日志 {marker!r} 的内容掺杂了别的命令的输出"
            result = await rig.tool.read_log(_inputs(rig, owner, handle=cmd.handle))
            _assert_read(result, marker, i % 7, tuple(m for m in markers if m != marker))
