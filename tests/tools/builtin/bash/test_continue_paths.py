# @feature: FP-0.2.spill_guard bash 工具面 | @ci: python-coverage
"""log(block=true) 路径测试。

验证两个新增/改动行为：
1. log(block=true) 完成路径返回 output 字段（对齐 bash 完成路径，原只有 summary）
2. log(block=true) 在记录已清（completed 即时清理后）时降级走磁盘日志，而非粗暴失败

2026-11-07 四工具重构（ADR T2）：continue action 退役 → log(block=true)；
pid 参数退役 → handle。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tool import BashTool, encode_handle

from agentos_plugin_sdk.process_runtime import ProcessInfo, ProcessManager, ProcessRef

pytestmark = pytest.mark.unit

# 合成命令的命令身份：句柄、进程表键、日志文件名三处同源
_RUN = "run-x"
_NO_OWNER = ProcessManager._NO_OWNER_DIR


def _ref(pid: int) -> ProcessRef:
    return ProcessRef(pid, _RUN)


@pytest.fixture
def tool(tmp_path):
    t = BashTool()
    t.process_manager = ProcessManager(log_dir=tmp_path / "logs")
    return t


def _write_log_file(log_dir: Path, pid: int, command: str, content: str) -> Path:
    """按生产格式在该命令的落点写日志（owner 缺失 → <根>/_no_owner/，文件名带命令身份）。"""
    log_dir = log_dir / _NO_OWNER
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"bash_{pid}_{_RUN}.log"
    header = (
        f"# Bash Command Log\n# Command: {command}\n# PID: {pid}\n"
        f"# Started: 2026-01-01T00:00:00\n# Platform: Linux\n"
        f"# ==================================================\n\n"
    )
    log_file.write_text(header + content, encoding="utf-8")
    return log_file


@pytest.mark.asyncio
async def test_block_true_completed_includes_output(tool, tmp_path):
    """log(block=true) 完成路径应返回 output 字段（不只是 summary）。"""
    log_file = _write_log_file(
        tmp_path / "logs", pid=300, command="echo done",
        content="real result line\n",
    )
    info = ProcessInfo(
        pid=300,
        command="echo done",
        start_time=0,
        log_file=log_file,
        status="completed",
        exit_code=0,
    )
    tool.process_manager.active_processes[_ref(300)] = info

    # 等待上限内第一拍即发现进程已完成（status != running 直接返回）
    result = await tool.read_log({"handle": encode_handle(300, None, _RUN), "block": True})

    assert result.success
    assert result.output["status"] == "completed"
    assert "real result line" in result.output["output"], "完成路径应含 output"
    assert "summary" in result.output or "output" in result.output  # 至少有其一


@pytest.mark.asyncio
async def test_block_true_cleared_pid_falls_back_to_disk(tool, tmp_path):
    """log(block=true) 在记录已清时应降级走磁盘，而非 PROCESS_NOT_FOUND。

    场景：bash 启动→进程完成被即时清理→LLM 调 log(block=true) 想确认结果。
    应自动从磁盘读最后输出，告诉 LLM "进程已结束"+输出。
    """
    _write_log_file(
        tmp_path / "logs", pid=301, command="some completed cmd",
        content="final output line 1\nfinal output line 2\n",
    )
    # 确保进程表里没有这条命令（模拟已即时清理）
    assert _ref(301) not in tool.process_manager.active_processes

    result = await tool.read_log({"handle": encode_handle(301, None, _RUN), "block": True})

    assert result.success, "应降级成功，而非失败"
    assert result.output["status"] == "completed"
    assert "final output line 1" in result.output["output"]
    assert result.metadata["source"] == "file"
    # 更强：同 pid、仅命令身份不同的句柄读不到这份日志（定位不凭 pid）
    stranger = await tool.read_log({"handle": encode_handle(301, None, "run-other"), "block": True})
    assert not stranger.success
    assert stranger.error_code == "PROCESS_NOT_FOUND"


@pytest.mark.asyncio
async def test_block_true_no_handle_no_file_returns_failure(tool):
    """handle 无对应进程且无磁盘日志 → PROCESS_NOT_FOUND 失败。"""
    result = await tool.read_log({"handle": encode_handle(99998, None, _RUN), "block": True})

    assert not result.success
    assert result.error_code == "PROCESS_NOT_FOUND"


@pytest.mark.asyncio
async def test_block_true_missing_handle_returns_failure(tool):
    """没传 handle → MISSING_HANDLE 失败。"""
    result = await tool.read_log({"block": True})

    assert not result.success
    assert result.error_code == "MISSING_HANDLE"
