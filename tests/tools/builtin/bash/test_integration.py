# @feature: FP-0.2.spill_guard bash 工具面 | @ci: python-coverage
"""Bash 工具集成测试 — 真实 subprocess 端到端验证。

覆盖：
  Bug1: send_input 交互式输入
  Bug2: terminate_process 终止
  Bug3: shell 变量展开（wsl -e bash -c）

定位契约（ADR 2026-11-25）：start_process 返回命令引用 ProcessRef(pid, run_id)，
进程表键与所有定位方法入参均为命令引用——宿主 pid 会被复用，裸 pid 不是键。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from agentos_plugin_sdk.process_runtime import ProcessInfo
from agentos_plugin_sdk.process_runtime import ProcessManager
from agentos_plugin_sdk.process_runtime import ProcessRef

pytestmark = pytest.mark.integration


# ============================================================
# Helpers
# ============================================================

def _stdout_only(output: str) -> str:
    """从 get_output 中提取纯 stdout（排除 [stderr] 行和 WSL 启动噪音）。"""
    lines = output.splitlines()
    stdout_lines = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("[stderr]"):
            continue
        stdout_lines.append(stripped)
    return "\n".join(stdout_lines)


async def _wait_for_process(
    pm: ProcessManager, ref: ProcessRef, timeout: float = 15,
) -> ProcessInfo:
    """等待进程完成，返回 ProcessInfo。

    进程结束会被即时清理（_on_output_task_done 直接 pop active_processes），
    轮询错过窗口时 get_process_info(ref) 返回 None——此时降级走 get_summary 的
    磁盘路径（与生产 execute/continue 轮询同一条降级链）拿 exit_code/status。
    """
    start = asyncio.get_event_loop().time()
    while True:
        info = pm.get_process_info(ref)
        if info is None:
            summary = pm.get_summary(ref)
            if summary is not None and summary["status"] in ("completed", "error", "terminated"):
                return SimpleNamespace(
                    exit_code=summary.get("exit_code"), status=summary["status"]
                )
            raise RuntimeError(f"Process {ref} not found")
        if info.status in ("completed", "error", "terminated"):
            return info
        if asyncio.get_event_loop().time() - start > timeout:
            try:
                await pm.terminate_process(ref, force=True)
            except Exception:
                pass
            raise TimeoutError(f"Process {ref} did not finish in {timeout}s")
        await asyncio.sleep(0.1)


@pytest.fixture
def pm(tmp_path):
    """创建 ProcessManager 实例，日志写入临时目录。"""
    return ProcessManager(log_dir=tmp_path / "logs" / "bash")


# ============================================================
# Bug3: Shell 变量展开
# ============================================================

class TestShellVariableExpansion:
    """验证 i=5; echo $i / for 循环等 Unix shell 语法。"""

    @pytest.mark.asyncio
    async def test_simple_variable_expansion(self, pm):
        """i=5; echo $i → 输出应包含 5"""
        ref, _ = await pm.start_process("i=5; echo $i")
        proc_info = await _wait_for_process(pm, ref)

        output = _stdout_only(pm.get_output(ref))
        assert proc_info.exit_code == 0, f"exit_code={proc_info.exit_code}, output={output}"
        assert "5" in output, f"Expected '5' in output, got: {output}"

    @pytest.mark.asyncio
    async def test_for_loop_expansion(self, pm):
        """for j in 1 2 3; do echo $j; done → 输出 1 2 3"""
        ref, _ = await pm.start_process("for j in 1 2 3; do echo $j; done")
        proc_info = await _wait_for_process(pm, ref)

        output = _stdout_only(pm.get_output(ref))
        assert proc_info.exit_code == 0, f"exit_code={proc_info.exit_code}"
        assert "1" in output and "2" in output and "3" in output, f"Output: {output}"

    @pytest.mark.asyncio
    async def test_multiline_script(self, pm):
        """多行 shell 脚本（管道 + 变量）"""
        ref, _ = await pm.start_process(
            "count=0; for f in a b c; do count=$((count+1)); done; echo $count"
        )
        proc_info = await _wait_for_process(pm, ref)

        output = _stdout_only(pm.get_output(ref))
        assert proc_info.exit_code == 0
        assert "3" in output, f"Expected '3' in output, got: {output}"


# ============================================================
# Bug1: send_input 交互式输入
# ============================================================

class TestInteractiveInput:
    """验证向运行中的进程发送输入。"""

    @pytest.mark.asyncio
    async def test_send_input_to_read(self, pm):
        """read 等待输入 → send_input → 验证输出"""
        ref, _ = await pm.start_process(
            'bash -c \'read answer; echo "got: $answer"\''
        )
        await asyncio.sleep(0.5)

        ok, err = await pm.send_input(ref, "hello")
        assert ok, f"send_input failed: {err}"

        proc_info = await _wait_for_process(pm, ref)
        output = _stdout_only(pm.get_output(ref))
        assert proc_info.exit_code == 0, f"exit_code={proc_info.exit_code}, output={output}"
        assert "hello" in output, f"Expected 'hello' in output, got: {output}"

    @pytest.mark.asyncio
    async def test_send_input_to_cat(self, pm):
        """cat 等待 stdin → send_input → cat 回显"""
        ref, _ = await pm.start_process("cat")
        await asyncio.sleep(0.3)

        ok, err = await pm.send_input(ref, "test_string")
        assert ok, f"send_input failed: {err}"

        try:
            proc_info = pm.active_processes[ref]
            if proc_info.process and proc_info.process.stdin:
                proc_info.process.stdin.close()
        except Exception:
            pass

        proc_info = await _wait_for_process(pm, ref)
        output = _stdout_only(pm.get_output(ref))
        assert "test_string" in output, f"Expected 'test_string' in output, got: {output}"

    @pytest.mark.asyncio
    async def test_send_input_rejects_on_finished(self, pm):
        """已完成进程拒绝 send_input"""
        ref, _ = await pm.start_process("echo done")
        await _wait_for_process(pm, ref)

        ok, err = await pm.send_input(ref, "should fail")
        assert not ok
        assert any(kw in (err or "").lower() for kw in ("状态", "status", "已结束", "不存在"))


# ============================================================
# Bug2: terminate_process 终止
# ============================================================

class TestTerminateProcess:
    """验证进程终止功能。"""

    @pytest.mark.asyncio
    async def test_terminate_running(self, pm):
        """启动 sleep → terminate → 验证状态与日志收尾。

        击杀排空契约（ADR 2026-11-07）：terminate 内部先等输出任务排空再写终止
        行——排空完成即触发即时清理，terminate 返回后内存条目已被清（确定性
        时序，不再是异步滞后）；状态与终止行经磁盘真理源可查。

        定位契约（ADR 2026-11-25）：清理与日志读取均凭命令引用
        ProcessRef(pid, run_id)——旧 read_log_by_pid（凭 pid 扫目录）已退役；
        同 pid 另一命令身份的引用不得命中本命令的日志。
        """
        ref, _ = await pm.start_process("sleep 30")
        await asyncio.sleep(0.5)

        ok, err = await pm.terminate_process(ref, force=True)
        assert ok, f"terminate failed: {err}"

        assert ref not in pm.active_processes, "排空完成后已终止条目应被即时清理"
        assert ref.pid not in pm.active_processes, "裸宿主 pid 不是进程表的键"
        file_data = pm.read_log(ref)
        assert file_data is not None, "被杀进程日志凭命令引用磁盘可读"
        assert file_data["exit_code"] is not None
        assert file_data["terminated_by"] == "user"
        # 更强：同 pid、仅命令身份不同的引用定位不到这份日志（防改回按 pid 匹配）
        assert pm.read_log(ProcessRef(ref.pid, "0" * 32)) is None, (
            "凭 pid 复用出的另一命令身份读到了本命令的日志"
        )

    @pytest.mark.asyncio
    async def test_terminate_nonexistent(self, pm):
        """不存在的 PID 终止应报错"""
        ok, err = await pm.terminate_process(99999)
        assert not ok


# ============================================================
# Bug1 补充: loop-closed 场景
# ============================================================

class TestSendInputLoopClosed:
    """事件循环已关闭时的 send_input（超时返回后场景）。"""

    @pytest.mark.asyncio
    async def test_send_input_after_loop_closed(self, pm):
        """send_input 在主循环执行，不再有跨循环问题"""
        ref, _ = await pm.start_process("cat")
        await asyncio.sleep(0.3)

        ok, err = await pm.send_input(ref, "main_loop_test")
        assert ok, f"send_input failed: {err}"

        try:
            proc_info = pm.active_processes[ref]
            if proc_info.process and proc_info.process.stdin:
                proc_info.process.stdin.close()
        except Exception:
            pass

        proc_info = await _wait_for_process(pm, ref, timeout=15)
        output = _stdout_only(pm.get_output(ref))
        assert "main_loop_test" in output, f"Expected 'main_loop_test' in output, got: {output}"
