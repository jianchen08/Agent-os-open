# @feature: FP-0.2.spill_guard bash 工具面 | @ci: python-coverage
"""log 工具（block=false）双路径测试。

log(block=false) 应在两种场景都能工作：
1. 进程活跃（在 active_processes）→ 从内存读，含实时 status
2. 进程已清（completed 后被 _on_output_task_done 清理）→ 凭 handle 内的命令身份
   （pid + run_id）与 owner 落点定位磁盘日志读（不凭 pid 扫目录，ADR 2026-11-25）

同时验证 LOG_FILE_NOT_FOUND 失败路径和 command 解析（用于 LogCompressor 类型推断
+ terminal 卡 render binding 的 result.command 字段）。

2026-11-07 四工具重构（ADR T2）：read_log action 退役 → log(block=false)；
pid 参数退役 → handle。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tool import BashTool, encode_handle

from agentos_plugin_sdk.process_runtime import ProcessInfo, ProcessManager, ProcessRef

pytestmark = pytest.mark.unit


@pytest.fixture
def pm(tmp_path):
    return ProcessManager(log_dir=tmp_path / "logs")


@pytest.fixture
def tool(tmp_path):
    """BashTool 实例，日志写到临时目录。"""
    t = BashTool()
    # 让 process_manager 用临时目录，避免污染真实 logs/bash
    t.process_manager = ProcessManager(log_dir=tmp_path / "logs")
    return t


# 合成命令的命令身份（句柄、进程表键、日志文件名三处同源）
_RUN = "run-x"
_NO_OWNER = ProcessManager._NO_OWNER_DIR


def _ref(pid: int) -> ProcessRef:
    return ProcessRef(pid, _RUN)


def _write_log_file(
    log_dir: Path, pid: int, command: str, content: str, owner: str | None = None
) -> Path:
    """按生产格式在该命令的落点写一个磁盘日志文件（含头部 # Command:）。

    落点 = ProcessManager 的落盘规则：owner 有值落 <根>/<会话键>/，缺失落
    <根>/_no_owner/；文件名带命令身份。
    """
    log_dir = log_dir / (owner if owner is not None else _NO_OWNER)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"bash_{pid}_{_RUN}.log"
    header = f"# Bash Command Log\n# Command: {command}\n# PID: {pid}\n# Started: 2026-01-01T00:00:00\n# Platform: Linux\n# ==================================================\n\n"
    log_file.write_text(header + content, encoding="utf-8")
    return log_file


# ============================================================
# read_log 辅助方法（磁盘路径，凭命令引用精确定位）
# ============================================================


def test_read_log_returns_none_when_file_missing(pm, tmp_path):
    """文件不存在时返回 None：未登记、规则路径（有身份 / 无身份落点）都查无此命令。"""
    assert pm.read_log(_ref(99999)) is None
    assert pm.read_log(_ref(99999), owner="sess-1") is None


def test_read_log_io_error_raises_process_log_read_error(pm, tmp_path, monkeypatch):
    """日志文件存在但读取失败（IO）→ 上抛 ProcessLogReadError，与「不存在返回 None」区分。"""
    import builtins

    import agentos_plugin_sdk.process_runtime.manager as pm_mod

    _write_log_file(
        tmp_path / "logs", pid=55501, command="echo hi", content="out\n", owner="sess-1"
    )
    monkeypatch.setattr(
        builtins, "open", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk on fire"))
    )
    # except 块会 logger.warning：全量车道下 root logger 可能挂着 FileHandler，
    # 警告自身再触发 open 会顶掉被测异常——静音被测模块 logger，断言只看传播。
    monkeypatch.setattr(pm_mod.logger, "warning", lambda *a, **k: None)
    # 类身份无关匹配：全量车道存在平铺模块克隆场景（同文件被二次装载为另一
    # 模块对象），按类对象匹配会误判 DID NOT raise；契约断言 = RuntimeError 族
    # + 专用类型名 + 根因消息，语义不减。
    with pytest.raises(RuntimeError, match="disk on fire") as ei:
        pm.read_log(_ref(55501), owner="sess-1")
    assert type(ei.value).__name__ == "ProcessLogReadError"


def test_read_log_reads_content_and_parses_command(pm, tmp_path):
    """磁盘日志应被读出 output，并从 # Command: 头部解析 command。"""
    _write_log_file(
        tmp_path / "logs",
        pid=12345,
        command="npm install express lodash",
        content="added 2 packages in 1s\n",
        owner="sess-1",
    )

    result = pm.read_log(_ref(12345), owner="sess-1")
    assert result is not None
    assert "added 2 packages" in result["output"]
    assert result["command"] == "npm install express lodash"
    # 更强：同 pid、仅命令身份不同的引用读不到这份日志
    assert pm.read_log(ProcessRef(12345, "run-other"), owner="sess-1") is None


def test_read_log_same_pid_in_another_owner_dir_not_hit(pm, tmp_path):
    """性质：别的会话目录下同号 pid 的日志不得被本会话的引用命中（跨会话串扰根因）。"""
    _write_log_file(tmp_path / "logs", 12348, "echo foreign", "FOREIGN-OUTPUT\n", owner="aaaa-other")
    own_log = _write_log_file(tmp_path / "logs", 12348, "echo own", "OWN-OUTPUT\n", owner="sess-zulu")

    data = pm.read_log(_ref(12348), owner="sess-zulu")

    assert data is not None
    assert data["log_file"] == str(own_log)
    assert "OWN-OUTPUT" in data["output"]
    assert "FOREIGN-OUTPUT" not in data["output"]


def test_read_log_by_pid_summary_includes_type_inference(pm, tmp_path):
    """LogCompressor 应根据 command 推断输出类型（npm install 等）。"""
    _write_log_file(
        tmp_path / "logs",
        pid=12346,
        command="npm install react",
        content=("".join(f"added package {i}\n" for i in range(20))),
        owner="sess-1",
    )

    result = pm.read_log(_ref(12346), owner="sess-1")
    assert result is not None
    # summary 应包含类型信息（LogCompressor 检测到 npm install）
    summary_text = " ".join(result["summary"])
    assert "npm install" in summary_text


def test_read_log_by_pid_strips_header_lines(pm, tmp_path):
    """output 应不含 # 头部行，只含实际输出。"""
    _write_log_file(
        tmp_path / "logs",
        pid=12347,
        command="echo hi",
        content="real output line\n",
        owner="sess-1",
    )

    result = pm.read_log(_ref(12347), owner="sess-1")
    assert result is not None
    assert "# Bash Command Log" not in result["output"]
    assert "# Command:" not in result["output"]
    assert "real output line" in result["output"]


# ============================================================
# log 工具（block=false）双路径
# ============================================================


@pytest.mark.asyncio
async def test_read_log_active_process_from_memory(tool, tmp_path):
    """进程活跃（在 active_processes）→ 走内存路径，返回实时 status + command。"""
    log_file = tmp_path / "logs" / _NO_OWNER / f"bash_42_{_RUN}.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text("running output line\n", encoding="utf-8")

    # 注入一个活跃进程到 active_processes
    info = ProcessInfo(
        pid=42,
        command="some running cmd",
        start_time=0,
        log_file=log_file,
        status="running",
    )
    tool.process_manager.active_processes[_ref(42)] = info

    result = await tool.read_log({"handle": encode_handle(42, None, _RUN)})

    assert result.success
    assert result.output["status"] == "running"
    assert result.output["command"] == "some running cmd"
    assert "running output line" in result.output["output"]
    assert result.metadata["source"] == "memory"


@pytest.mark.asyncio
async def test_read_log_cleared_process_from_disk(tool, tmp_path):
    """进程已清（不在 active_processes）→ 自动走磁盘路径。"""
    _write_log_file(
        tmp_path / "logs",
        pid=7777,
        command="grep -r foo .",
        content="path/to/file.py:foo = 1\npath/to/other.py:foo = 2\n",
    )
    # 确保进程表里没有这条命令（模拟已被即时清理）
    assert _ref(7777) not in tool.process_manager.active_processes

    # owner 缺失：句柄不带会话身份也要能定位（不依赖会话键存在）
    result = await tool.read_log({"handle": encode_handle(7777, None, _RUN)})

    assert result.success
    assert result.output["status"] == "completed"  # 磁盘读到的都是已结束的
    assert result.output["command"] == "grep -r foo .", "磁盘路径 command 供 terminal 卡 binding"
    assert "foo = 1" in result.output["output"]
    assert result.metadata["source"] == "file"


@pytest.mark.asyncio
async def test_read_log_missing_handle_and_no_file_returns_failure(tool):
    """handle 无对应进程且无日志文件 → LOG_FILE_NOT_FOUND 失败。"""
    result = await tool.read_log({"handle": encode_handle(88888, None, _RUN)})

    assert not result.success
    assert result.error_code == "LOG_FILE_NOT_FOUND"


@pytest.mark.asyncio
async def test_read_log_no_handle_returns_failure(tool):
    """没传 handle → MISSING_HANDLE 失败。"""
    result = await tool.read_log({})

    assert not result.success
    assert result.error_code == "MISSING_HANDLE"


# ============================================================
# get_output：日志读取失败与"无日志/无输出"显式区分
# ============================================================


def _register_completed_process(pm, pid: int, log_file):
    """向 active_processes 注册一个已完成进程（get_output 走 _read_log_lines 路径）。"""
    info = ProcessInfo(
        pid=pid,
        command="ls",
        start_time=0.0,
        log_file=log_file,
        status="completed",
    )
    pm.active_processes[_ref(pid)] = info
    return info


def test_get_output_marks_io_error_when_log_unreadable(pm, tmp_path):
    """日志路径存在但不可读（IO 错误）→ 返回显式错误标识，不静默成空输出。

    用目录冒充日志文件：exists() 为真但 open() 必抛 IsADirectoryError(OSError)，
    是不依赖权限位的跨平台确定性构造。
    """
    log_as_dir = pm.log_dir / "bash_42.log"  # 目录冒充日志文件：仅测 IO 错误标识，不参与定位
    log_as_dir.mkdir(parents=True)
    _register_completed_process(pm, 42, log_as_dir)

    out = pm.get_output(_ref(42))

    assert "日志读取失败" in out
    assert str(log_as_dir) in out


def test_get_output_empty_when_no_log(pm, tmp_path):
    """磁盘降级读：文件缺失 → 空串（既有契约，区分于 IO 错误）；凭命令引用定位。"""
    assert pm.read_log(_ref(99999)) is None
    assert pm.get_output(_ref(99999)) == ""


def test_get_output_returns_lines_without_comments(pm, tmp_path):
    """正常读取：行拼接、过滤 # 注释头（性质：内容行数与输入一致）。"""
    log_file = _write_log_file(pm.log_dir, 7, "echo hi", "line1\nline2\n")
    _register_completed_process(pm, 7, log_file)

    out = pm.get_output(_ref(7))

    assert "line1" in out
    assert "line2" in out
    assert "# Command:" not in out
