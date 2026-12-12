#!/usr/bin/env python3
# @feature: FP-0.2.内核内存治理 同负载基准测量脚手架（进程树三列采样） | @ci: scripts-lint
"""同负载基准：进程树定时快照——三列同采（总工作集 / 私有工作集 / 提交量）+ CPU 时间。

设计真值 = docs/working/perf_20261209/基准场景与测量规程.md。

口径（与 2026-12-09 现状采样同源，另补私有工作集一列）：
- 总工作集 = Win32_Process.WorkingSetSize（含跨进程共享页的重复计数，只作参考列）；
- 提交量 = Win32_Process.PrivatePageCount（任务管理器「提交大小」）；
- 私有工作集 = Win32_PerfRawData_PerfProc_Process.WorkingSetPrivate（任务管理器
  「内存」列，主口径）——12-09 的三份快照都没采这一列，本模块补上；
- CPU 时间 = (KernelModeTime + UserModeTime) / 1e7 秒（累计值，两拍相减得占用）；
- 读 IO = ReadOperationCount / ReadTransferCount（内核读风暴的观测面）。

子系统归类沿用 measure_scripts/cpu_footprint.ps1 的判定链（口径不另造），按
指标总结 M6 的 10 个子系统细分：Electron 渲染 / GPU / 主进程 / 音频服务 / 网络 /
第二渲染、Rust 内核、Python 合宿宿主、旁路服务、启动器垫片 + conhost。两处差异：
旁路服务里的 hindsight_api 单列（50% 核算只剔除模型固有体积，须逐拍可见）；
conhost 归「垫片 + conhost」（cpu_footprint.ps1 归内核）。

采样只查询、不启停不触碰任何 AgentOS 进程。采集失败不吞：出错那一拍照样留一条
带 error 的记录，由出报告时判缺口。
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, fields
from enum import StrEnum
from pathlib import Path
from typing import Any, TextIO


class Subsystem(StrEnum):
    """进程树子系统（指标总结 M6 的 10 个 + hindsight 单列 + 其它）。"""

    RENDERER_MAIN = "renderer_main"
    RENDERER_OTHER = "renderer_other"
    GPU = "gpu"
    ELECTRON_MAIN = "electron_main"
    AUDIO_SERVICE = "audio_service"
    NETWORK_SERVICE = "network_service"
    ELECTRON_UTILITY = "electron_utility"
    KERNEL = "kernel"
    PYHOST = "pyhost"
    HINDSIGHT = "hindsight"
    SIDECAR = "sidecar"
    SHIM = "shim"
    OTHER = "other"


class HindsightState(StrEnum):
    """hindsight_api 进程在某一拍的状态。"""

    ABSENT = "absent"
    IDLE = "idle"
    BUSY = "busy"
    UNKNOWN = "unknown"


#: hindsight 判「正在向量化」的单核 CPU 阈值（%）：两拍之间超过即记 busy。
#: 属启发式默认值，阶段 B 试跑后按实测订正。
HINDSIGHT_BUSY_CPU_PCT = 20.0


class CollectError(RuntimeError):
    """一次进程快照采集失败（脚本退出码非零、载荷非法、无法启动采集器）。"""


@dataclass(frozen=True)
class ProcRow:
    """进程树内一个进程的一拍读数。缺读数的列保持 None，不计入合计、单独计数。"""

    pid: int
    ppid: int
    name: str
    ws: int | None
    ws_private: int | None
    commit: int | None
    cpu_s: float | None
    read_ops: int | None
    read_bytes: int | None
    cmdline: str
    created: str | None


_PYTHON_NAME_RE = re.compile(r"^(?:pythonw?|python3\d*|uvx?)\.exe$", re.IGNORECASE)
_KERNEL_NAMES = frozenset({"agentos-kernel.exe"})
_ELECTRON_NAMES = frozenset({"electron.exe", "灵汐助手.exe"})


def interpreter_args(cmdline: str) -> str:
    """解释器令牌之后的部分：``C:\\x\\python.exe host.py --group g`` → ``host.py --group g``。"""
    match = re.match(r'^(?:"[^"]*"|\S+)\s*(.*)$', cmdline, flags=re.DOTALL)
    return match.group(1) if match else ""


def cmd_arg(cmdline: str, key: str) -> str | None:
    """取命令行里 ``key=值`` 或 ``key 值`` 形态的参数值。"""
    match = re.search(rf"(?:^|\s){re.escape(key)}[= ](\S+)", cmdline)
    return match.group(1) if match else None


def _created_not_before(child: ProcRow, parent: ProcRow) -> bool:
    """父子判定的创建时间闸：任一方缺创建时间则放行，否则子不得早于父。

    Windows 上父进程退出后子进程的 ppid 不变，pid 被复用时会把无关进程错认成后代；
    同格式的 UTC ISO 串按字典序比较即时间序。
    """
    if child.created is None or parent.created is None:
        return True
    return child.created >= parent.created


def tree_closure(rows: Sequence[ProcRow], root_pids: Sequence[int]) -> dict[int, ProcRow]:
    """进程树闭包：根及其全部后代（按 ppid 向下，过创建时间闸）。开发形态下桌面壳与
    内核是两棵互不隶属的树，所以根可以给多个。"""
    by_pid = {r.pid: r for r in rows}
    children: dict[int, list[int]] = defaultdict(list)
    for r in rows:
        if r.pid != r.ppid:
            children[r.ppid].append(r.pid)
    tree: dict[int, ProcRow] = {}
    queue = [pid for pid in root_pids if pid in by_pid and pid not in tree]
    while queue:
        pid = queue.pop()
        if pid in tree:
            continue
        tree[pid] = by_pid[pid]
        for child_pid in children.get(pid, []):
            if child_pid not in tree and _created_not_before(by_pid[child_pid], by_pid[pid]):
                queue.append(child_pid)
    return tree


def missing_roots(rows: Sequence[ProcRow], root_pids: Sequence[int]) -> list[int]:
    """快照里找不到的根（实例没起、pid 给错或已退出）。"""
    present = {r.pid for r in rows}
    return sorted({pid for pid in root_pids if pid not in present})


def _is_shim(pid: int, tree: dict[int, ProcRow], children: dict[int, list[int]], python: set[int]) -> bool:
    """venv 启动器垫片：唯一的子进程是 python 且命令行与自己相同。"""
    kids = children.get(pid, [])
    if len(kids) != 1 or kids[0] not in python:
        return False
    return interpreter_args(tree[kids[0]].cmdline) == interpreter_args(tree[pid].cmdline)


def _classify_python(pid: int, row: ProcRow, shims: set[int]) -> Subsystem:
    if pid in shims:
        return Subsystem.SHIM
    if re.search(r"\shost\.py\s", row.cmdline):
        return Subsystem.PYHOST
    if "hindsight_api.main" in row.cmdline:
        return Subsystem.HINDSIGHT
    return Subsystem.SIDECAR


def _pick_main_renderer(cands: list[ProcRow]) -> int:
    """主窗口渲染进程：有创建时间取最早创建的；都没有则取总工作集最大的。"""
    if any(r.created for r in cands):
        return min(cands, key=lambda r: (r.created is None, r.created or "", r.pid)).pid
    return max(cands, key=lambda r: (r.ws if r.ws is not None else -1, -r.pid)).pid


def classify_tree(rows: Sequence[ProcRow], root_pids: Sequence[int]) -> dict[int, Subsystem]:
    """给进程树内每个进程归一个子系统。"""
    tree = tree_closure(rows, root_pids)
    children: dict[int, list[int]] = defaultdict(list)
    for r in tree.values():
        if r.ppid in tree and r.pid != r.ppid:
            children[r.ppid].append(r.pid)
    python = {pid for pid, r in tree.items() if _PYTHON_NAME_RE.match(r.name)}
    shims = {pid for pid in python if _is_shim(pid, tree, children, python)}
    subs: dict[int, Subsystem] = {}
    renderers: list[ProcRow] = []
    for pid, r in tree.items():
        name = r.name.lower()
        if pid in python:
            subs[pid] = _classify_python(pid, r, shims)
        elif name in _KERNEL_NAMES:
            subs[pid] = Subsystem.KERNEL
        elif name == "conhost.exe":
            subs[pid] = Subsystem.SHIM
        elif name in _ELECTRON_NAMES:
            kind = cmd_arg(r.cmdline, "--type")
            if kind == "renderer":
                renderers.append(r)
            elif not kind:
                subs[pid] = Subsystem.ELECTRON_MAIN
            elif kind == "gpu-process":
                subs[pid] = Subsystem.GPU
            else:
                utility = cmd_arg(r.cmdline, "--utility-sub-type") or ""
                if utility.startswith("audio."):
                    subs[pid] = Subsystem.AUDIO_SERVICE
                elif utility.startswith("network."):
                    subs[pid] = Subsystem.NETWORK_SERVICE
                else:
                    subs[pid] = Subsystem.ELECTRON_UTILITY
        else:
            subs[pid] = Subsystem.OTHER
    if renderers:
        main_pid = _pick_main_renderer(renderers)
        for r in renderers:
            subs[r.pid] = Subsystem.RENDERER_MAIN if r.pid == main_pid else Subsystem.RENDERER_OTHER
    return subs


def hindsight_rows(rows: Sequence[ProcRow], subs: dict[int, Subsystem]) -> list[ProcRow]:
    return [r for r in rows if subs.get(r.pid) is Subsystem.HINDSIGHT]


def hindsight_port(row: ProcRow) -> int | None:
    """hindsight-api 的监听端口（取命令行 --port）。"""
    value = cmd_arg(row.cmdline, "--port")
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def hindsight_ports(rows: Sequence[ProcRow]) -> set[int]:
    return {port for port in (hindsight_port(r) for r in rows) if port is not None}


@dataclass(frozen=True)
class HindsightObservation:
    """一拍里 hindsight_api 进程的状态与三列读数（进程不在树内时全为 None）。"""

    state: HindsightState
    cpu_pct: float | None
    ws: int | None
    ws_private: int | None
    commit: int | None
    ports: tuple[int, ...]


def _sum_or_none(rows: Sequence[ProcRow], column: str) -> int | None:
    values = [getattr(r, column) for r in rows]
    present = [v for v in values if v is not None]
    return sum(present) if len(present) == len(values) and values else None


def hindsight_state(
    cur: Sequence[ProcRow],
    prev: Sequence[ProcRow],
    dt_s: float | None,
    busy_cpu_pct: float = HINDSIGHT_BUSY_CPU_PCT,
) -> HindsightObservation:
    """由当前拍与上一拍判 hindsight 状态。没有可比的上一拍（刚出现、换 pid、缺 CPU
    读数）记 UNKNOWN，不冒充空闲。"""
    ports = tuple(sorted(hindsight_ports(cur)))
    if not cur:
        return HindsightObservation(HindsightState.ABSENT, None, None, None, None, ())
    prev_by_pid = {r.pid: r for r in prev}
    cpu_pct: float | None = None
    if dt_s is not None and dt_s > 0:
        deltas: list[float] = []
        for r in cur:
            before = prev_by_pid.get(r.pid)
            if before is None or before.cpu_s is None or r.cpu_s is None:
                break
            deltas.append(r.cpu_s - before.cpu_s)
        if len(deltas) == len(cur):
            cpu_pct = sum(deltas) / dt_s * 100.0
    if cpu_pct is None:
        state = HindsightState.UNKNOWN
    else:
        state = HindsightState.BUSY if cpu_pct >= busy_cpu_pct else HindsightState.IDLE
    return HindsightObservation(
        state,
        cpu_pct,
        _sum_or_none(cur, "ws"),
        _sum_or_none(cur, "ws_private"),
        _sum_or_none(cur, "commit"),
        ports,
    )


@dataclass(frozen=True)
class SubsystemTotals:
    """一个子系统（或整树）在某几拍上的三列合计与读数缺失计数。"""

    n: int = 0
    ws: int = 0
    ws_private: int = 0
    commit: int = 0
    cpu_s: float = 0.0
    read_ops: int = 0
    read_bytes: int = 0
    missing_ws_private: int = 0
    missing_commit: int = 0
    missing_cpu: int = 0

    def __add__(self, other: SubsystemTotals) -> SubsystemTotals:
        return SubsystemTotals(
            n=self.n + other.n,
            ws=self.ws + other.ws,
            ws_private=self.ws_private + other.ws_private,
            commit=self.commit + other.commit,
            cpu_s=self.cpu_s + other.cpu_s,
            read_ops=self.read_ops + other.read_ops,
            read_bytes=self.read_bytes + other.read_bytes,
            missing_ws_private=self.missing_ws_private + other.missing_ws_private,
            missing_commit=self.missing_commit + other.missing_commit,
            missing_cpu=self.missing_cpu + other.missing_cpu,
        )


def totals_of(rows: Sequence[ProcRow]) -> SubsystemTotals:
    """一组进程的合计；缺读数的列不计入合计、计入 missing_*。"""
    return SubsystemTotals(
        n=len(rows),
        ws=sum(r.ws for r in rows if r.ws is not None),
        ws_private=sum(r.ws_private for r in rows if r.ws_private is not None),
        commit=sum(r.commit for r in rows if r.commit is not None),
        cpu_s=sum(r.cpu_s for r in rows if r.cpu_s is not None),
        read_ops=sum(r.read_ops for r in rows if r.read_ops is not None),
        read_bytes=sum(r.read_bytes for r in rows if r.read_bytes is not None),
        missing_ws_private=sum(1 for r in rows if r.ws_private is None),
        missing_commit=sum(1 for r in rows if r.commit is None),
        missing_cpu=sum(1 for r in rows if r.cpu_s is None),
    )


def totals_by_subsystem(rows: Sequence[ProcRow], subs: dict[int, Subsystem]) -> dict[Subsystem, SubsystemTotals]:
    grouped: dict[Subsystem, list[ProcRow]] = defaultdict(list)
    for r in rows:
        grouped[subs[r.pid]].append(r)
    return {sub: totals_of(group) for sub, group in sorted(grouped.items(), key=lambda kv: kv[0].value)}


def tree_totals(totals: dict[Subsystem, SubsystemTotals]) -> SubsystemTotals:
    out = SubsystemTotals()
    for part in totals.values():
        out = out + part
    return out


def _opt_int(value: object, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value):
        raise ValueError(f"{field_name} 不是整数：{value!r}")
    return int(value)


def _row_from_mapping(item: object) -> ProcRow:
    if not isinstance(item, dict):
        raise ValueError("行不是对象")
    pid = _opt_int(item.get("pid"), "pid")
    ppid = _opt_int(item.get("ppid"), "ppid")
    name = item.get("name")
    if pid is None or ppid is None or not isinstance(name, str):
        raise ValueError("缺 pid / ppid / name")
    cpu_raw = item.get("cpu_s")
    cpu_s: float | None = None
    if cpu_raw is not None:
        if isinstance(cpu_raw, bool) or not isinstance(cpu_raw, (int, float)):
            raise ValueError(f"cpu_s 不是数：{cpu_raw!r}")
        cpu_s = float(cpu_raw)
    cmdline = item.get("cmdline")
    created = item.get("created")
    if cmdline is not None and not isinstance(cmdline, str):
        raise ValueError("cmdline 不是字符串")
    if created is not None and not isinstance(created, str):
        raise ValueError("created 不是字符串")
    return ProcRow(
        pid=pid,
        ppid=ppid,
        name=name,
        ws=_opt_int(item.get("ws"), "ws"),
        ws_private=_opt_int(item.get("ws_private"), "ws_private"),
        commit=_opt_int(item.get("commit"), "commit"),
        cpu_s=cpu_s,
        read_ops=_opt_int(item.get("read_ops"), "read_ops"),
        read_bytes=_opt_int(item.get("read_bytes"), "read_bytes"),
        cmdline=cmdline or "",
        created=created,
    )


def rows_from_payload(payload: object) -> list[ProcRow]:
    """把 bench_collect.ps1 的 JSON 载荷解析成进程行；失败载荷原样上抛。"""
    if not isinstance(payload, dict):
        raise CollectError("采集载荷不是对象")
    if "ok" not in payload:
        raise CollectError("采集载荷缺 ok 字段")
    if payload["ok"] is not True:
        raise CollectError(str(payload.get("error") or "采集脚本报告失败"))
    raw_rows = payload.get("rows")
    if not isinstance(raw_rows, list):
        raise CollectError("采集载荷缺 rows 数组")
    out: list[ProcRow] = []
    for index, item in enumerate(raw_rows):
        try:
            out.append(_row_from_mapping(item))
        except ValueError as exc:
            raise CollectError(f"采集载荷 rows[{index}] 形态非法：{exc}") from exc
    return out


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[list[str], float], RunResult]


def _default_runner(cmd: list[str], timeout_s: float) -> RunResult:
    proc = subprocess.run(cmd, capture_output=True, timeout=timeout_s, check=False)
    return RunResult(
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


class PowerShellCimCollector:
    """经 bench_collect.ps1 做一次只读 CIM 快照。"""

    def __init__(
        self,
        script_path: Path,
        runner: Runner | None = None,
        timeout_s: float = 120.0,
        executable: str = "powershell.exe",
    ) -> None:
        self._script_path = script_path
        self._runner = runner or _default_runner
        self._timeout_s = timeout_s
        self._executable = executable

    def collect(self) -> list[ProcRow]:
        cmd = [
            self._executable,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(self._script_path),
        ]
        try:
            result = self._runner(cmd, self._timeout_s)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CollectError(f"无法完成采集：{exc}") from exc
        if result.returncode != 0:
            raise CollectError(f"采集脚本退出码 {result.returncode}：{result.stderr.strip()[:400]}")
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise CollectError("采集脚本输出不是合法 JSON") from exc
        return rows_from_payload(payload)


@dataclass(frozen=True)
class Sample:
    """一拍采样：取数时刻、进程树逐进程读数、归类、hindsight 状态。"""

    t: float
    t_rel: float
    collect_ms: float
    error: str | None
    rows: tuple[ProcRow, ...]
    pid_subs: dict[int, Subsystem]
    hindsight: HindsightObservation

    def to_json_line(self) -> str:
        return json.dumps(self._to_mapping(), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json_line(cls, text: str) -> Sample:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"采样记录不是合法 JSON：{exc}") from exc
        try:
            hind = payload["hindsight"]
            return cls(
                t=float(payload["t"]),
                t_rel=float(payload["t_rel"]),
                collect_ms=float(payload["collect_ms"]),
                error=payload["error"],
                rows=tuple(_row_from_mapping(r) for r in payload["rows"]),
                pid_subs={int(pid): Subsystem(sub) for pid, sub in payload["pid_subs"].items()},
                hindsight=HindsightObservation(
                    HindsightState(hind["state"]),
                    hind["cpu_pct"],
                    hind["ws"],
                    hind["ws_private"],
                    hind["commit"],
                    tuple(hind["ports"]),
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"采样记录缺字段或形态非法：{exc}") from exc

    def _to_mapping(self) -> dict[str, Any]:
        return {
            "t": self.t,
            "t_rel": self.t_rel,
            "collect_ms": self.collect_ms,
            "error": self.error,
            "rows": [{f.name: getattr(r, f.name) for f in fields(r)} for r in self.rows],
            "pid_subs": {str(pid): sub.value for pid, sub in self.pid_subs.items()},
            "hindsight": {
                "state": self.hindsight.state.value,
                "cpu_pct": self.hindsight.cpu_pct,
                "ws": self.hindsight.ws,
                "ws_private": self.hindsight.ws_private,
                "commit": self.hindsight.commit,
                "ports": list(self.hindsight.ports),
            },
        }


@dataclass(frozen=True)
class SamplerStats:
    collected: int
    errors: int
    skipped: int


class Sampler:
    """定栅采样循环：采样时刻钉在 k·interval 的栅格上；采集拖过了栅格点就跳过那一拍
    （记 skipped），不连采、不补采。时钟、睡眠、落点都可注入，便于 fake clock 驱动。"""

    def __init__(
        self,
        collector: PowerShellCimCollector,
        root_pids: Sequence[int],
        sink: Callable[[Sample], None],
        *,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        lag_tolerance_s: float = 0.5,
        hindsight_busy_cpu_pct: float = HINDSIGHT_BUSY_CPU_PCT,
    ) -> None:
        self._collector = collector
        self._root_pids = tuple(root_pids)
        self._sink = sink
        self._clock = clock
        self._wall = wall
        self._sleep = sleep
        self._lag = lag_tolerance_s
        self._busy = hindsight_busy_cpu_pct

    def run(self, duration_s: float, interval_s: float) -> SamplerStats:
        if not duration_s > 0 or not interval_s > 0:
            raise ValueError(f"duration_s 与 interval_s 必须为正数，现 {duration_s!r} / {interval_s!r}")
        start = self._clock()
        collected = errors = skipped = 0
        prev_hindsight: list[ProcRow] = []
        prev_t_rel: float | None = None
        k = 0
        while (target := k * interval_s) <= duration_s + 1e-9:
            now = self._clock() - start
            if now > target + self._lag:
                skipped += 1
                k += 1
                continue
            wait = target - now
            if wait > 0:
                self._sleep(wait)
            t_rel = self._clock() - start
            t_wall = self._wall()
            started = self._clock()
            rows: tuple[ProcRow, ...] = ()
            error: str | None = None
            try:
                rows = tuple(self._collector.collect())
            except CollectError as exc:
                error = str(exc)
            collect_ms = (self._clock() - started) * 1000.0
            pid_subs = classify_tree(rows, self._root_pids)
            hind = hindsight_rows(rows, pid_subs)
            observation = hindsight_state(
                hind,
                prev_hindsight,
                None if prev_t_rel is None else t_rel - prev_t_rel,
                self._busy,
            )
            self._sink(Sample(t_wall, t_rel, collect_ms, error, rows, pid_subs, observation))
            prev_hindsight = hind
            prev_t_rel = t_rel
            if error is None:
                collected += 1
            else:
                errors += 1
            k += 1
        return SamplerStats(collected, errors, skipped)


class JsonlLog:
    """线程安全的 JSONL 追加写：多个负载线程共写一个事件文件。"""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._fh: TextIO | None = path.open("a", encoding="utf-8", newline="\n")

    def append(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, sort_keys=True)
        assert self._fh is not None, "JsonlLog 已关闭"
        with self._lock:
            self._fh.write(line + "\n")
            self._fh.flush()

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None

    def __enter__(self) -> JsonlLog:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def read_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    """逐行读 JSONL；空行跳过，坏行上抛（不静默丢记录）。"""
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path.name} 第 {lineno} 行不是合法 JSON：{exc}") from exc
            if not isinstance(record, dict):
                raise ValueError(f"{path.name} 第 {lineno} 行不是对象")
            yield record


def main(argv: list[str] | None = None) -> int:
    """CLI：按定栅节拍采样到 JSONL（阶段 B 用）。

    根 pid 可给多个：开发形态下桌面壳与内核是两棵互不隶属的树，各自做闭包。
    采集失败不吞——出错拍照样落记录，退出码非零让调用面看见缺口。
    """
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="进程树定栅采样（只查询，不触碰任何 AgentOS 进程）")
    parser.add_argument("--root-pid", type=int, action="append", required=True, help="进程树根 pid（可重复）")
    parser.add_argument("--duration", type=float, default=900.0, help="采样总时长（秒，默认热身+取数）")
    parser.add_argument("--interval", type=float, default=5.0, help="采样间隔（秒，默认 5 s 栅格）")
    parser.add_argument("--out", required=True, type=Path, help="采样 JSONL 输出路径")
    parser.add_argument(
        "--script",
        type=Path,
        default=Path(__file__).with_name("bench_collect.ps1"),
        help="采集脚本路径（默认与本模块同目录的 bench_collect.ps1）",
    )
    parser.add_argument(
        "--hindsight-busy-cpu", type=float, default=HINDSIGHT_BUSY_CPU_PCT, help="hindsight busy 阈值（单核 %%）"
    )
    args = parser.parse_args(argv)
    collector = PowerShellCimCollector(args.script)
    stats: SamplerStats | None = None
    with args.out.open("w", encoding="utf-8", newline="\n") as sink:

        def write_sample(sample: Sample) -> None:
            sink.write(sample.to_json_line() + "\n")
            sink.flush()

        try:
            stats = Sampler(
                collector,
                args.root_pid,
                write_sample,
                hindsight_busy_cpu_pct=args.hindsight_busy_cpu,
            ).run(args.duration, args.interval)
        except (CollectError, OSError) as exc:
            print(f"[sampler] 采样循环失败：{exc}", file=sys.stderr)
            return 2
    print(json.dumps({"collected": stats.collected, "errors": stats.errors, "skipped": stats.skipped}))
    return 1 if stats.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
