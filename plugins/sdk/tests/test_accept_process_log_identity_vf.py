# @feature: FP-0.2.spill_guard bash 工具面 | @ci: python-coverage
"""验收 V-F 独立验收测试（SDK 层）：命令输出日志身份全局唯一（ADR 2026-11-25）。

由独立验收方签发，对实现方只读；与实现方自产用例（test_process_log_identity.py）
互不依赖。只经 SDK 公开面（start_process / read_log / get_summary / get_output /
send_input / terminate_process）断言行为，钉五组性质：

a) 对抗性 pid 复用：同会话 / 跨会话 / 两条并发存活——日志路径不同、互不可读；
   一条命令的 reader 收尾不改写另一条的状态与退出码；
b) owner 缺失：两条无身份命令落点不同、互不可读，逐条 WARNING 留痕（有身份命令不留）；
c) 定位只认命令引用：裸 pid、同 pid 的另一个命令身份，都定位不到条目、杀不到、写不进；
d) 磁盘降级：条目退表且已收尾登记不可用（登记淘汰 / sidecar 重启）后，凭命令引用 +
   owner 仍只读回自己的日志；换 owner 或去掉 owner 都定位不到别人的；
e) 性质：N 条同 pid 命令的日志路径两两不同，每份日志只含自己的输出与退出码。

确定性：OS spawn 与击杀后端全打桩（pid / 输出 / 退出由用例编排），事件驱动收尾，
不睡真实时间，不依赖机器上的 shell 与真实 pid 复用。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

import agentos_plugin_sdk.process_runtime.manager as manager_module
from agentos_plugin_sdk.process_runtime import ProcessManager, ProcessRef

pytestmark = pytest.mark.unit

# 全文件复用同一个宿主 pid：pid 复用由桩编排（不依赖 OS），被测面是身份与定位。
PID = 24680
_LOG_ROOT_NAME = "logs"


class _Stdin:
    """stdin 桩：记录收到的字节（断言输入没有写进别的命令）。"""

    def __init__(self) -> None:
        self.received: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.received.append(data)

    async def drain(self) -> None:
        return None


class _Proc:
    """最小子进程桩（只实现 ProcessManager 消费的面）。"""

    def __init__(self, marker: str) -> None:
        self.pid = PID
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
    """打桩接线：spawn 按序吐出用例排好的桩进程，每个桩进程配一个独立击杀后端。"""

    def __init__(self) -> None:
        self.pending: list[_Proc] = []
        self.backends: dict[int, _Backend] = {}
        self.spawn_count = 0
        self._last: _Proc | None = None

    async def spawn(self, command: str, working_dir: str | None, env: dict[str, str], is_windows: bool) -> _Proc:
        self.spawn_count += 1
        self._last = self.pending.pop(0)
        return self._last

    def local_backend(self) -> _Backend:
        assert self._last is not None, "本地后端必在 spawn 之后取"
        backend = _Backend(self._last)
        self.backends[id(self._last)] = backend
        return backend


@pytest.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[ProcessManager, _Rig]]:
    # 缺省日志根落 tmp：本夹具不使用缺省根，只是不让构造的目录创建/清扫落到仓内运行目录。
    monkeypatch.setenv("AGENTOS_PROJECT_ROOT", str(tmp_path / "default_root"))
    mgr = ProcessManager(log_dir=tmp_path / _LOG_ROOT_NAME)
    stubs = _Rig()
    monkeypatch.setattr(manager_module, "spawn_local_process", stubs.spawn)
    monkeypatch.setattr(manager_module, "_get_local_backend", stubs.local_backend)
    yield mgr, stubs
    await mgr.shutdown_all()


def _markers(text: str, markers: tuple[str, ...]) -> set[str]:
    """文本里出现的命令标记集合（输出行，不含日志头）。"""
    return {marker for marker in markers if f"\n{marker}\n" in f"\n{text}\n"}


async def _retired(mgr: ProcessManager, ref: ProcessRef) -> None:
    """等 reader 收尾并把条目退表（EOF 驱动 + 事件循环让点，不睡真实时间）。"""
    await mgr.wait_output_settled(ref, timeout=10.0)
    for _ in range(50):
        if ref not in mgr.active_processes:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"前置未达成：命令 {ref!r} 收尾后条目应已退表")


async def _start(
    mgr: ProcessManager,
    stubs: _Rig,
    marker: str,
    owner: str | None,
    *,
    live: bool = False,
    code: int = 0,
) -> tuple[ProcessRef, Path, _Proc]:
    """经真实 start_process 登记一条命令（命令文本不含标记，标记只出现在输出里）。"""
    proc = _Proc(marker)
    if not live:
        proc.finish(code)
    stubs.pending.append(proc)
    ref, log_file = await mgr.start_process("true", owner=owner)
    assert ref.pid == PID, "前置：桩进程 pid 即命令引用的宿主 pid"
    if not live:
        await _retired(mgr, ref)
    return ref, log_file, proc


def _assert_own_log(data: dict[str, Any] | None, marker: str, code: int, others: tuple[str, ...]) -> None:
    assert data is not None, f"读不回命令 {marker!r} 自己的日志"
    assert marker in data["output"]
    assert not any(other in data["output"] for other in others), f"读到了别的命令的输出：{data['output']!r}"
    assert data["exit_code"] == code, f"退出码不是命令 {marker!r} 自己的"


# ── a) 对抗性 pid 复用 ──────────────────────────────────────────────


class TestPidReuseSameSession:
    async def test_two_commands_with_same_host_pid_keep_separate_logs(self, rig: tuple[ProcessManager, _Rig]) -> None:
        mgr, stubs = rig
        ref_a, log_a, _ = await _start(mgr, stubs, "OUT-A", "sess-a", code=0)
        ref_b, log_b, _ = await _start(mgr, stubs, "OUT-B", "sess-a", code=5)

        assert ref_a.pid == ref_b.pid == PID
        assert ref_a != ref_b, "同会话同 pid 的两条命令是同一个进程表键"
        assert log_a.parent == log_b.parent, "前置：同一调用方的日志落同一目录"
        assert log_a != log_b, "复用同一 pid 的两条命令共用了日志文件"
        assert _markers(log_a.read_text(encoding="utf-8"), ("OUT-A", "OUT-B")) == {"OUT-A"}
        assert _markers(log_b.read_text(encoding="utf-8"), ("OUT-A", "OUT-B")) == {"OUT-B"}

        _assert_own_log(mgr.read_log(ref_a, owner="sess-a"), "OUT-A", 0, ("OUT-B",))
        _assert_own_log(mgr.read_log(ref_b, owner="sess-a"), "OUT-B", 5, ("OUT-A",))


class TestPidReuseAcrossSessions:
    async def test_same_host_pid_in_two_sessions_never_cross_reads(self, rig: tuple[ProcessManager, _Rig]) -> None:
        mgr, stubs = rig
        ref_a, log_a, _ = await _start(mgr, stubs, "OUT-A", "sess-a", code=0)
        ref_b, log_b, _ = await _start(mgr, stubs, "OUT-B", "sess-b", code=4)

        assert log_a.parent != log_b.parent, "不同会话的日志落进了同一目录"
        assert log_a != log_b
        _assert_own_log(mgr.read_log(ref_a, owner="sess-a"), "OUT-A", 0, ("OUT-B",))
        _assert_own_log(mgr.read_log(ref_b, owner="sess-b"), "OUT-B", 4, ("OUT-A",))
        # 命令引用才是定位键：条目仍在（活跃 / 已收尾登记）时 owner 入参不参与定位，
        # 但返回的 owner 恒为日志头记录的写入时身份（调用方据此做越权校验），不取入参。
        foreign = mgr.read_log(ref_b, owner="sess-a")
        assert foreign is not None, "登记在时命令引用即定位键，应读得到"
        assert foreign["owner"] == "sess-b", "返回的 owner 取了调用方入参"
        assert mgr.read_log(ref_a)["owner"] == "sess-a"
        # 换 owner / 去 owner 的交叉定位在登记不可用时必须查无——见 TestDegradedReadAfterRetire


class TestConcurrentLiveSamePid:
    async def test_input_kill_output_and_reader_cleanup_stay_on_their_own_entry(
        self, rig: tuple[ProcessManager, _Rig]
    ) -> None:
        mgr, stubs = rig
        ref_a, _log_a, proc_a = await _start(mgr, stubs, "OUT-A", "sess-a", live=True)
        ref_b, _log_b, proc_b = await _start(mgr, stubs, "OUT-B", "sess-a", live=True)
        assert set(mgr.active_processes) == {ref_a, ref_b}, "两条同 pid 的活命令应各占一个进程表条目"

        ok, err = await mgr.send_input(ref_a, "for-a")
        assert ok, err
        assert b"for-a" in b"".join(proc_a.stdin.received), "输入没有到达目标命令"
        assert proc_b.stdin.received == [], "发给命令 A 的输入写进了同 pid 的命令 B"

        ok, err = await mgr.terminate_process(ref_a, force=True, reason="acceptance")
        assert ok, err
        assert stubs.backends[id(proc_a)].killed == [PID]
        assert stubs.backends[id(proc_b)].killed == [], "终止命令 A 触达了同 pid 的命令 B"

        # A 的 reader 收尾后：B 的条目状态与退出码不得被改写，B 仍在运行
        await _retired(mgr, ref_a)
        info_b = mgr.get_process_info(ref_b)
        assert info_b is not None, "命令 B 的条目被同 pid 的命令 A 收尾时清掉"
        assert info_b.status == "running", f"命令 B 的状态被改写为 {info_b.status}"
        assert info_b.exit_code is None, f"命令 B 的退出码被改写为 {info_b.exit_code}"
        assert proc_b.returncode is None, "命令 B 的进程被杀"

        assert _markers(mgr.get_output(ref_a), ("OUT-A", "OUT-B")) == {"OUT-A"}
        assert _markers(mgr.get_output(ref_b), ("OUT-A", "OUT-B")) == {"OUT-B"}


# ── b) owner 缺失 ───────────────────────────────────────────────────


class TestMissingOwner:
    async def test_two_ownerless_commands_land_apart_stay_isolated_and_leave_a_trace(
        self,
        rig: tuple[ProcessManager, _Rig],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        mgr, stubs = rig
        with caplog.at_level(logging.WARNING, logger=manager_module.logger.name):
            ref_a, log_a, _ = await _start(mgr, stubs, "OUT-A", None, code=0)
            ref_b, log_b, _ = await _start(mgr, stubs, "OUT-B", None, code=3)
            ref_c, _log_c, _ = await _start(mgr, stubs, "OUT-C", "sess-c")  # 对照组：有身份不留痕

        no_owner_dir = mgr.log_dir / "_no_owner"
        assert log_a.parent == log_b.parent == no_owner_dir, "无身份命令没有落专用目录"
        assert log_a != log_b, "两条无身份命令共用了日志文件"
        assert list(mgr.log_dir.glob("bash_*.log")) == [], "日志根目录出现了平铺的命令日志"

        traces = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and record.name == manager_module.logger.name
        ]
        assert len(traces) == 2, f"owner 缺失应逐条告警留痕（有身份命令不留），实际 {len(traces)} 条"
        assert all("_no_owner" in trace for trace in traces)

        _assert_own_log(mgr.read_log(ref_a), "OUT-A", 0, ("OUT-B", "OUT-C"))
        _assert_own_log(mgr.read_log(ref_b), "OUT-B", 3, ("OUT-A", "OUT-C"))
        assert mgr.read_log(ref_a)["owner"] is None, "无身份命令的日志头不应带 owner"
        # 有身份命令被无身份入参读到时，返回的 owner 仍是日志头身份（调用方据此拒绝）
        assert mgr.read_log(ref_c)["owner"] == "sess-c"


# ── c) 定位只认命令引用 ─────────────────────────────────────────────


class TestAddressingByCommandReference:
    async def test_bare_pid_and_foreign_run_id_reach_no_entry(self, rig: tuple[ProcessManager, _Rig]) -> None:
        mgr, stubs = rig
        ref_a, _log_a, proc_a = await _start(mgr, stubs, "OUT-A", "sess-a", live=True)
        foreign = ProcessRef(PID, "0" * 32)
        assert foreign != ref_a
        assert mgr.get_process_info(ref_a) is not None, "前置：条目在表"

        assert mgr.get_process_info(foreign) is None, "同 pid 的另一个命令身份命中了条目"
        assert mgr.get_output(foreign) == ""
        assert mgr.get_summary(foreign) is None
        ok, _err = await mgr.terminate_process(foreign, force=True)
        assert ok is False, "同 pid 的另一个命令引用杀到了条目"
        ok, _err = await mgr.send_input(foreign, "x")
        assert ok is False, "同 pid 的另一个命令引用写进了条目的 stdin"

        # 裸 pid 不是进程表的键：同样定位不到、杀不到、写不进
        bare: Any = PID  # 故意传错类型：探测裸 pid 是否仍能命中条目
        assert mgr.get_process_info(bare) is None, "裸 pid 命中了条目"
        ok, _err = await mgr.terminate_process(bare, force=True)
        assert ok is False, "裸 pid 杀到了条目"
        ok, _err = await mgr.send_input(bare, "x")
        assert ok is False, "裸 pid 写进了条目的 stdin"

        assert proc_a.stdin.received == [], "条目的 stdin 收到了发给别的引用的输入"
        assert stubs.backends[id(proc_a)].killed == [], "条目的进程被别的引用终止"
        assert proc_a.returncode is None
        info = mgr.get_process_info(ref_a)
        assert info is not None, "条目被清出进程表"
        assert info.status == "running"


# ── d) 磁盘降级 ─────────────────────────────────────────────────────


async def _start_one_per_owner(mgr: ProcessManager, stubs: _Rig) -> list[tuple[ProcessRef, str | None, str, int]]:
    """同 pid 三条命令分属三种身份（有身份 ×2、无身份），全部收尾退表。"""
    plan: list[tuple[str | None, str, int]] = [("sess-a", "OUT-A", 0), ("sess-b", "OUT-B", 4), (None, "OUT-C", 2)]
    started: list[tuple[ProcessRef, str | None, str, int]] = []
    for owner, marker, code in plan:
        ref, _log_file, _proc = await _start(mgr, stubs, marker, owner, code=code)
        started.append((ref, owner, marker, code))
    return started


def _assert_rule_path_is_exact(
    reader: ProcessManager, started: list[tuple[ProcessRef, str | None, str, int]]
) -> None:
    markers = tuple(marker for _ref, _owner, marker, _code in started)
    for ref, owner, marker, code in started:
        _assert_own_log(reader.read_log(ref, owner=owner), marker, code, tuple(m for m in markers if m != marker))
        # 换一个身份、或去掉身份，都定位不到这条命令（不按 pid、不跨目录找）
        for wrong_owner in (None, "sess-a", "sess-b"):
            if wrong_owner == owner:
                continue
            assert reader.read_log(ref, owner=wrong_owner) is None, (
                f"凭身份 {wrong_owner!r} 定位到了身份 {owner!r} 的命令 {marker!r}"
            )


class TestDegradedReadAfterRetire:
    async def test_each_reference_reads_only_its_own_log_after_retire(self, rig: tuple[ProcessManager, _Rig]) -> None:
        mgr, stubs = rig
        ref_a, _log_a, _ = await _start(mgr, stubs, "OUT-A", "sess-a", code=0)
        ref_b, _log_b, _ = await _start(mgr, stubs, "OUT-B", "sess-a", code=5)

        assert _markers(mgr.get_output(ref_a), ("OUT-A", "OUT-B")) == {"OUT-A"}
        assert _markers(mgr.get_output(ref_b), ("OUT-A", "OUT-B")) == {"OUT-B"}
        summary_a = mgr.get_summary(ref_a)
        summary_b = mgr.get_summary(ref_b)
        assert summary_a is not None, "命令 A 退表后摘要不可得"
        assert summary_a["exit_code"] == 0, "命令 A 的退出码被改写"
        assert summary_b is not None, "命令 B 退表后摘要不可得"
        assert summary_b["exit_code"] == 5, "命令 B 的退出码被改写"

    async def test_sidecar_restart_fresh_manager_reads_exact_by_owner(self, rig: tuple[ProcessManager, _Rig]) -> None:
        mgr, stubs = rig
        started = await _start_one_per_owner(mgr, stubs)

        restarted = ProcessManager(log_dir=mgr.log_dir)  # 全新实例：进程表与已收尾登记皆空
        try:
            assert restarted.active_processes == {}
            _assert_rule_path_is_exact(restarted, started)
        finally:
            await restarted.shutdown_all()

    @pytest.mark.whitebox
    async def test_registry_eviction_then_rule_path_reads_exact_by_owner(
        self, rig: tuple[ProcessManager, _Rig], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mgr, stubs = rig
        monkeypatch.setattr(ProcessManager, "_FINISHED_LOGS_MAX", 1)  # 已收尾登记只剩最新一条
        started = await _start_one_per_owner(mgr, stubs)
        flush_ref, _flush_log, _flush_proc = await _start(mgr, stubs, "OUT-D", "sess-d")  # 把 OUT-C 的登记挤掉

        assert list(mgr._finished_logs) == [flush_ref], "前置：三条被测命令的登记已全部淘汰"
        _assert_rule_path_is_exact(mgr, started)


# ── e) 性质：N 条同 pid 命令日志路径两两不同 ────────────────────────

_N = 24
_OWNER_PLANS = {
    "single_session": ("sess-a",) * _N,
    "mixed_sessions_and_ownerless": tuple(("sess-a", "sess-b", None)[i % 3] for i in range(_N)),
}


class TestPairwiseDistinctLogPaths:
    @pytest.mark.parametrize("plan_name", sorted(_OWNER_PLANS))
    async def test_n_same_pid_commands_get_pairwise_distinct_logs(
        self, rig: tuple[ProcessManager, _Rig], plan_name: str
    ) -> None:
        mgr, stubs = rig
        owners = _OWNER_PLANS[plan_name]
        markers = tuple(f"OUT-{i:02d}" for i in range(_N))
        started = [
            await _start(mgr, stubs, marker, owner, code=i % 7)
            for i, (marker, owner) in enumerate(zip(markers, owners, strict=True))
        ]

        paths = [log_file for _ref, log_file, _proc in started]
        assert len(set(paths)) == _N, f"出现了重复的日志路径（{len(set(paths))} / {_N}）"
        assert all(path.is_file() for path in paths)
        refs = [ref for ref, _log_file, _proc in started]
        assert len(set(refs)) == _N, "出现了重复的进程表键"

        for i, ((ref, log_file, _proc), marker, owner) in enumerate(zip(started, markers, owners, strict=True)):
            text = log_file.read_text(encoding="utf-8")
            assert _markers(text, markers) == {marker}, f"日志 {marker!r} 的内容掺杂了别的命令的输出"
            _assert_own_log(mgr.read_log(ref, owner=owner), marker, i % 7, tuple(m for m in markers if m != marker))
