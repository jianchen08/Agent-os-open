"""
Bash 工具类型定义

暴露接口：
- BashAction：BashAction类
- OutputType：OutputType类
- OutputSummary：OutputSummary类
- ProcessInfo：ProcessInfo类
- ProcessBackend：进程执行/清理后端抽象（工具层）
- WorkUnit：一次命令执行的可追踪、可杀句柄
- LogCompressorConfig：LogCompressorConfig类
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, NamedTuple

from pydantic import BaseModel


class BashAction(StrEnum):
    """Bash 工具操作类型"""

    EXECUTE = "execute"  # 执行新命令
    CONTINUE = "continue"  # 继续运行中的命令
    TERMINATE = "terminate"  # 终止运行中的命令
    INPUT = "input"  # 向运行中的进程发送输入
    READ_LOG = "read_log"  # 读取命令日志


class OutputType(StrEnum):
    """输出类型检测"""

    NPM_INSTALL = "npm_install"
    PIP_INSTALL = "pip_install"
    DOCKER_BUILD = "docker_build"
    PYTEST = "pytest"
    COMPILATION = "compilation"
    GIT = "git"
    GENERAL = "general"


class LogCompressorConfig(BaseModel):
    """
    日志压缩配置

    用于控制日志压缩器的行为参数，包括压缩阈值、显示行数、错误处理等。

    Attributes:
        compress_threshold: 压缩阈值（行数），当日志行数超过此值时触发压缩
        recent_lines: 最近行数，压缩时保留的最近日志行数
        show_errors: 是否显示错误列表
        dedup_errors: 是否合并重复错误
    """

    compress_threshold: int = 1000  # 压缩阈值（行数）
    recent_lines: int = 10  # 最近行数
    show_errors: bool = True  # 是否显示错误列表
    dedup_errors: bool = True  # 是否合并重复错误


@dataclass
class OutputSummary:
    """输出摘要"""

    lines: list[str] = field(default_factory=list)
    output_type: OutputType = OutputType.GENERAL
    total_lines: int = 0
    warnings: int = 0
    errors: int = 0
    progress: str | None = None
    latest_message: str = ""
    # 错误行原文列表（去重后），供失败路径直接回传给 LLM。
    # 与 errors（计数）区分：errors 是"有几条"，error_lines 是"具体哪几条"。
    error_lines: list[str] = field(default_factory=list)


class ProcessRef(NamedTuple):
    """一条命令的全局唯一引用（进程句柄，进程表与磁盘日志的定位键）。

    pid 是宿主 OS pid（击杀 / 排障用）；run_id 是命令身份，由日志文件名派生。
    pid 在任何 pid 空间里都会被复用（Windows 宿主分钟级即复用），不能单独
    当身份；(pid, run_id) 恒唯一——同 pid 复用出的两条命令是两个不同的引用。
    """

    pid: int
    run_id: str


@dataclass
class ProcessInfo:
    """进程信息"""

    pid: int
    command: str
    start_time: float
    log_file: Path
    process: asyncio.subprocess.Process | None = None
    status: str = "running"  # running, completed, terminated, error
    exit_code: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    output_task: asyncio.Task[None] | None = None  # 输出读取任务引用，防止垃圾回收
    # 最近一次被外部访问的时间（任何 get/send_input/terminate 调用都更新）。
    # 看门狗内存压力判据据此按 idle(=now-last_access) 排序，杀最久没访问的；
    # 活跃进程(agent 一直访问) idle≈0，排最后。
    last_access_time: float = 0.0
    # 最近一次产出输出的时刻（_read_output 每读到一个输出块即刷新；注册时
    # 初始化为注册时刻，从未产出为 0.0 → 看门狗退化用 start_time 起算）。
    # 孤儿兜底判据看「无输出时长」（ADR 2026-11-07：只杀真失控）——有持续
    # 输出的长任务（cargo build）不被孤儿杀；无输出挂死（即使 agent 还在
    # 轮询访问）仍按 _orphan_timeout 无条件杀。
    last_output_time: float = 0.0
    # 该工作单元所属的进程后端（看门狗杀进程时调 backend.kill）。
    # 本地 bash 用 LocalProcessBackend，容器隔离用 ContainerProcessBackend。
    backend: ProcessBackend | None = None
    # 真实终止原因（terminate_process 落值，sanitize 后单行；内存读路径据此
    # 回传 terminated_by——终止行只落磁盘日志，进程表仍在活跃表时 block=false
    # 读走内存面，缺此字段会丢终止语义，2026-12-04 CI 实证）。
    terminated_by: str | None = None


@dataclass
class WorkUnit:
    """一次命令执行的可追踪、可杀句柄。

    进程后端 launch 时返回。看门狗通过它定位并杀掉对应工作单元的进程。
    - 本地后端：pid 是真实 OS pid，psutil 据此递归杀整棵进程树（防 cargo/rustc 孤儿）。
    - 容器后端：pid 是容器内 pid（存 metadata['container_pid']），docker exec kill
      <cid> kill <sig> <pid> 单进程杀——不在容器内整组杀（kill -9 -- -PGID 会触发
      runc cgroup shim race 导致容器永久卡死，见 docker_provider.py 注释）。
    """

    pid: int  # 主进程 pid（本地=OS pid；容器=容器内 pid，配 metadata['container_id']）
    command: str
    pgid: int | None = None  # 进程组号（容器后端不用，本地后端整树杀走 psutil）
    metadata: dict[str, Any] = field(default_factory=dict)


class ProcessBackend(ABC):
    """进程执行/清理后端抽象（工具层）。

    杀进程是工具的能力，隔离模式只是接入这个抽象的一种后端实现。
    - LocalProcessBackend：本地宿主执行，psutil 递归杀进程树（防孙子进程变孤儿）。
    - ContainerProcessBackend：容器内 docker exec 执行，单进程 kill（不整组杀，
      避免 runc 卡死）。

    看门狗（ProcessManager）的策略层只依赖此抽象，不关心进程跑在哪。
    """

    @abstractmethod
    async def kill(self, unit: WorkUnit, force: bool = True) -> None:
        """杀掉该工作单元的整棵进程树。

        必须杀整树（含所有后代），否则孙子进程(cargo/rustc/cc)变孤儿继续跑，
        是 setns 故障和 PID 耗尽的根因。
        """

    @abstractmethod
    async def sample_memory(self) -> float | None:
        """采样当前后端的内存使用率（0~1）。

        返回 None 表示采样不可用（如容器 cgroup 读失败），看门狗据此降级
        （退到 idle 兜底判据）。本地=宿主进程 RSS/total；容器=容器内存/limit。
        """

    async def sample_unit_memory(self, unit: WorkUnit) -> int | None:
        """采样单个工作单元的内存占用（RSS 字节）。

        默认实现返回 None（后端不支持单进程采样时降级）。看门狗据此判断
        某个具体进程是否自己吃内存过多——比 sample_memory(系统整体水位)
        对单进程失控更灵敏：31GB 宿主上单进程吃 2GB 只占 6% 触发不了
        系统水位，但该进程自身 RSS 已远超其应有上限，应判为失控。
        本地用 psutil 查单进程 RSS；容器读 /proc/<pid>/status 的 VmRSS。
        返回 None 表示采样不可用。
        """
        return None

    async def probe_health(self) -> bool | None:
        """探测后端传输通道是否可用（供 spawn 失败后的重试决策）。

        返回 True=通道健康（可重试）、False=不可用（快速失败+熔断）、
        None=该后端不支持探测（不做重试决策，按不可用处理）。默认 None。
        """
        return None

    async def kill_host_tree(self, host_pid: int) -> None:
        """宿主级杀 spawn 客户端进程树——**不依赖后端传输通道**。

        spawn 阶段失败（如 ``wsl.exe`` 阻塞在服务连接、``docker.exe`` 卡在
        daemon 握手）时，后端自身的 kill 实现要再走一遍同一通道（wsl/docker
        exec），通道已坏时必然失败——2026-11-17 事故中 348 个挂死 wsl.exe
        客户端正是由此堆积。故 spawn 失败收尾必须走宿主机进程树杀。
        """
        try:
            import psutil  # noqa: PLC0415
        except ImportError:
            await self._kill_host_tree_os_fallback(host_pid)
            return
        try:
            parent = psutil.Process(host_pid)
        except psutil.NoSuchProcess:
            return
        try:
            descendants = parent.children(recursive=True)
        except psutil.NoSuchProcess:
            descendants = []
        for proc in descendants:
            try:
                proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        try:
            parent.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    @staticmethod
    async def _kill_host_tree_os_fallback(host_pid: int) -> None:
        """psutil 缺失时的 OS 级兜底。

        psutil 可用时不走此兜底（``kill_host_tree`` 主路径 psutil 递归杀全树）；
        此处 Windows 走 taskkill /T /F 杀整树，POSIX 无 psutil 场景仅
        ``os.kill`` 杀父进程（不保证后代——后代成孤儿为已知取舍）。
        """
        import os  # noqa: PLC0415
        import subprocess  # noqa: PLC0415

        if os.name == "nt":
            try:
                await asyncio.to_thread(
                    subprocess.run,  # noqa: S603,S607
                    ["taskkill", "/T", "/F", "/PID", str(host_pid)],  # noqa: S607
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                return
            return
        try:
            os.kill(host_pid, 9)  # SIGKILL
        except (ProcessLookupError, PermissionError):
            return
