# @feature: FP-0.2.〇 管道引擎 | @vision: V3 可观测 | @ci: python-coverage
"""mem_watch 细粒度内存观测器单元测试。

覆盖（对齐 plugins/shared/monitoring/mem_watch.py）：
1. filter_target 三族匹配与排除
2. detect_jump 跳变判定（首样/增量/回落；同一阈值适用于渲染进程私有提交口径）
3. rotate_if_needed 轮转（未达阈不动 / 达阈改名 .1）
4. collect_sample 结构与排序（psutil 伪进程注入，不依赖真实进程面）
5. find_kernel_rss_mb 命中与代际间隙
6. collect_sample 只对命中目标名的进程取内存；样本与容错映射（取值被拒记 0、
   进程消失丢弃）不随取数时机改变；真实进程表冒烟
7. 渲染进程行（电子壳家族 + --type=renderer）带 private_mb/peak_ws_mb，非渲染行
   与取不到值时（cmdline 被拒 / 平台无扩展字段）新键缺省不输出；非目标进程
   零 cmdline/memory 取值
8. find_renderer_private_mb 多渲染进程取最大、无渲染进程为 None
9. MemWatch 渲染进程私有提交跳变告警（首样建基线、超阈告警、小增量不刷屏）
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import mem_watch

_MIB = 1024 * 1024

# 伪进程表行：4 元组（基础）或 5 元组（末位 = cmdline 列表或取值异常）。
_ProcRowT = (
    tuple[int, str, float, Exception | None] | tuple[int, str, float, Exception | None, list[str] | Exception | None]
)


class _FakeProc:
    """psutil.Process 桩：``memory_info()`` 取值记入宿主桩的调用账。

    ``private``/``peak_wset`` 默认 None（模拟无 Windows 扩展字段的平台）；
    ``cmdline`` 为列表或异常实例（异常模拟取值被拒）。
    """

    def __init__(
        self,
        owner: _FakePsutil,
        pid: int,
        name: str,
        rss: float,
        error: Exception | None,
        cmdline: list[str] | Exception | None = None,
    ) -> None:
        self._owner = owner
        self.pid = pid
        self._name = name
        self._rss = rss
        self._error = error
        self._cmdline = cmdline
        self._private: float | None = None
        self._peak_wset: float | None = None
        self.info: dict[str, Any] = {}

    def cmdline(self) -> list[str]:
        self._owner.cmdline_pids.append(self.pid)
        if isinstance(self._cmdline, Exception):
            raise self._cmdline
        return list(self._cmdline or [])

    def memory_info(self) -> SimpleNamespace:
        self._owner.memory_info_pids.append(self.pid)
        if self._error is not None:
            raise self._error
        return SimpleNamespace(rss=self._rss, private=self._private, peak_wset=self._peak_wset)


class _FakePsutil:
    """psutil 桩：复刻真实 ``process_iter`` 取值的容错映射。

    ``process_iter(attrs)`` 逐属性取值：取值抛 AccessDenied/ZombieProcess 时该
    属性记 None，抛 NoSuchProcess 时该进程不产出；``memory_info_pids`` 记下
    每一次内存取值的进程 pid（无论由属性预取还是显式调用触发）。
    """

    class NoSuchProcess(Exception):
        pass

    class AccessDenied(Exception):
        pass

    class ZombieProcess(Exception):
        pass

    def __init__(
        self,
        rows: Iterable[_ProcRowT],
        vm: tuple[float, int] = (50.0, 2 * 1024 * 1024 * 1024),
    ) -> None:
        """rows：(pid, name, rss_mb, memory_info 异常或 None[, cmdline 列表或异常])；vm：(percent, available)。"""
        self.memory_info_pids: list[int] = []
        self.cmdline_pids: list[int] = []
        self._procs = []
        for row in rows:
            pid, name, rss_mb, error, *rest = row
            cmdline = rest[0] if rest else None
            self._procs.append(_FakeProc(self, pid, name, rss_mb * _MIB, error, cmdline))
        self._vm = vm

    def _as_dict(self, proc: _FakeProc, attrs: list[str]) -> dict[str, Any]:
        info: dict[str, Any] = {}
        for attr in attrs:
            try:
                if attr == "pid":
                    info["pid"] = proc.pid
                elif attr == "name":
                    info["name"] = proc._name
                else:
                    info[attr] = proc.memory_info()
            except (self.AccessDenied, self.ZombieProcess):
                info[attr] = None
        return info

    def process_iter(self, attrs: list[str]) -> Iterator[_FakeProc]:
        for proc in self._procs:
            try:
                proc.info = self._as_dict(proc, attrs)
            except self.NoSuchProcess:
                # 与真实 process_iter 一致：属性取值期消失的进程不产出
                continue
            yield proc

    def virtual_memory(self) -> SimpleNamespace:
        return SimpleNamespace(percent=self._vm[0], available=self._vm[1])


def _install(monkeypatch: Any, fake: _FakePsutil) -> _FakePsutil:
    monkeypatch.setattr(mem_watch, "psutil", fake)
    return fake


def test_filter_target_matches_three_families() -> None:
    assert mem_watch.filter_target("agentos-kernel.exe") is True
    assert mem_watch.filter_target("灵汐助手.exe") is True
    assert mem_watch.filter_target("PYTHON.EXE") is True
    assert mem_watch.filter_target("chrome.exe") is False
    assert mem_watch.filter_target("svchost.exe") is False
    assert mem_watch.filter_target("") is False


def test_detect_jump_first_sample_and_threshold() -> None:
    assert mem_watch.detect_jump(None, 500.0) is False
    assert mem_watch.detect_jump(100.0, 399.9) is False
    assert mem_watch.detect_jump(100.0, 400.0) is True
    assert mem_watch.detect_jump(100.0, 50.0) is False


def test_rotate_if_needed(tmp_path: Path) -> None:
    small = tmp_path / "mem_watch.jsonl"
    small.write_text("x", encoding="utf-8")
    mem_watch.rotate_if_needed(small, max_bytes=100)
    assert small.exists()
    assert not Path(str(small) + ".1").exists()
    small.write_text("y" * 200, encoding="utf-8")
    mem_watch.rotate_if_needed(small, max_bytes=100)
    assert not small.exists()
    rotated = Path(str(small) + ".1")
    assert rotated.exists()
    assert len(rotated.read_text(encoding="utf-8")) == 200


def test_collect_sample_shape_and_sort(monkeypatch: Any) -> None:
    _install(
        monkeypatch,
        _FakePsutil(
            rows=[
                (1, "python.exe", 100.0, None),
                (2, "agentos-kernel.exe", 300.0, None),
                (3, "灵汐助手.exe", 200.0, None),
                (4, "chrome.exe", 999.0, None),
            ],
            vm=(55.5, 7 * 1024 * 1024 * 1024),
        ),
    )
    sample = mem_watch.collect_sample()
    assert sample["sys_used_pct"] == 55.5
    assert sample["sys_avail_mb"] == 7168.0
    names = [p["name"] for p in sample["procs"]]
    assert names == ["agentos-kernel.exe", "灵汐助手.exe", "python.exe"]
    assert sample["procs"][0]["rss_mb"] == 300.0
    assert set(sample.keys()) == {"ts", "sys_used_pct", "sys_avail_mb", "procs"}


def test_collect_sample_survives_dying_process(monkeypatch: Any) -> None:
    _install(
        monkeypatch,
        _FakePsutil(
            rows=[(8, "agentos-kernel.exe", 0.0, _FakePsutil.AccessDenied()), (9, "python.exe", 10.0, None)],
            vm=(1.0, 1),
        ),
    )
    sample = mem_watch.collect_sample()
    assert len(sample["procs"]) == 2
    by_name = {p["name"]: p["rss_mb"] for p in sample["procs"]}
    assert by_name["agentos-kernel.exe"] == 0.0
    assert by_name["python.exe"] == 10.0


def test_collect_sample_queries_memory_info_only_for_targets(monkeypatch: Any) -> None:
    """混合进程名：只有命中目标三族的进程发生内存取值，非目标进程零内存查询。"""
    fake = _install(
        monkeypatch,
        _FakePsutil(
            rows=[
                (101, "chrome.exe", 900.0, None),
                (102, "svchost.exe", 800.0, None),
                (103, "python.exe", 12.5, None),
                (104, "agentos-kernel.exe", 300.0, None),
                (105, "灵汐助手.exe", 45.0, None),
            ]
        ),
    )

    sample = mem_watch.collect_sample()

    # 性质：被查过内存的进程集合 == 进样本的进程集合（不多查系统进程、不漏查目标）
    assert sorted(fake.memory_info_pids) == sorted(p["pid"] for p in sample["procs"])
    assert [p["pid"] for p in sample["procs"]] == [104, 105, 103]


@pytest.mark.parametrize(
    ("rows", "expected_procs"),
    [
        pytest.param(
            [
                (11, "python.exe", 50.0, None),
                (12, "agentos-kernel.exe", 210.0, None),
                (13, "灵汐助手.exe", 140.0, None),
            ],
            [
                {"pid": 12, "name": "agentos-kernel.exe", "rss_mb": 210.0},
                {"pid": 13, "name": "灵汐助手.exe", "rss_mb": 140.0},
                {"pid": 11, "name": "python.exe", "rss_mb": 50.0},
            ],
            id="all-targets",
        ),
        pytest.param(
            [
                (21, "explorer.exe", 700.0, None),
                (22, "python.exe", 30.0, None),
                # 目标进程取值期消失 → 丢弃；取值被拒/进程僵死 → 保留该行、RSS 记 0
                (23, "agentos-kernel.exe", 0.0, _FakePsutil.NoSuchProcess()),
                (24, "灵汐助手.exe", 0.0, _FakePsutil.AccessDenied()),
                (25, "python.exe", 5.0, None),
                (26, "python.exe", 0.0, _FakePsutil.ZombieProcess()),
            ],
            [
                {"pid": 22, "name": "python.exe", "rss_mb": 30.0},
                {"pid": 25, "name": "python.exe", "rss_mb": 5.0},
                {"pid": 24, "name": "灵汐助手.exe", "rss_mb": 0.0},
                {"pid": 26, "name": "python.exe", "rss_mb": 0.0},
            ],
            id="partial-targets-with-vanished-denied-and-zombie",
        ),
        pytest.param(
            [
                (31, "chrome.exe", 900.0, None),
                (32, "svchost.exe", 1.0, None),
            ],
            [],
            id="no-target",
        ),
        pytest.param([], [], id="empty-table"),
    ],
)
def test_collect_sample_rows_match_tolerance_mapping(
    monkeypatch: Any, rows: list[tuple[int, str, float, Exception | None]], expected_procs: list[dict[str, Any]]
) -> None:
    """样本逐字段：目标全收（按 RSS 降序）、非目标与消失进程不进样本、被拒进程 RSS 为 0。"""
    fake = _install(monkeypatch, _FakePsutil(rows=rows))

    sample = mem_watch.collect_sample()

    assert sample["sys_used_pct"] == 50.0
    assert sample["sys_avail_mb"] == 2048.0
    assert sample["procs"] == expected_procs
    # 性质：进样本的每个进程都被查过内存（样本行必来自一次内存取值）
    assert {p["pid"] for p in sample["procs"]} <= set(fake.memory_info_pids)


def test_collect_sample_against_real_process_table() -> None:
    """关键路径真实依赖：真实 psutil 进程表上采样不抛异常，样本只含目标三族且按 RSS 降序。"""
    sample = mem_watch.collect_sample()

    procs = sample["procs"]
    assert all(mem_watch.filter_target(p["name"]) for p in procs)
    assert [p["rss_mb"] for p in procs] == sorted((p["rss_mb"] for p in procs), reverse=True)
    assert len(procs) <= mem_watch.MAX_PROCS_PER_SAMPLE
    if len(procs) < mem_watch.MAX_PROCS_PER_SAMPLE:
        # 未截断时本测试进程（解释器名命中 python 族）必在样本内
        assert os.getpid() in {p["pid"] for p in procs}


def test_find_kernel_rss_mb_hit_and_gap() -> None:
    hit = {"procs": [{"name": "python.exe", "rss_mb": 1.0}, {"name": "agentos-kernel.exe", "rss_mb": 213.0}]}
    assert mem_watch.find_kernel_rss_mb(hit) == 213.0
    assert mem_watch.find_kernel_rss_mb({"procs": [{"name": "python.exe", "rss_mb": 1.0}]}) is None
    assert mem_watch.find_kernel_rss_mb({"procs": []}) is None


def test_collect_sample_renderer_rows_carry_private_and_peak(monkeypatch: Any) -> None:
    """对照组 1：电子壳家族内只有 --type=renderer 行带 private_mb/peak_ws_mb，
    值来自同一次 memory_info 取值（Windows 扩展字段），新键按序追加在行尾。"""
    fake = _install(
        monkeypatch,
        _FakePsutil(
            rows=[
                (301, "灵汐助手.exe", 250.0, None, ["灵汐助手.exe"]),
                (302, "灵汐助手.exe", 400.0, None, ["灵汐助手.exe", "--type=renderer"]),
                (303, "灵汐助手.exe", 100.0, None, ["灵汐助手.exe", "--type=gpu-process"]),
                (304, "python.exe", 30.0, None),
                (305, "agentos-kernel.exe", 300.0, None),
            ]
        ),
    )
    renderer = next(p for p in fake._procs if p.pid == 302)
    renderer._private = 500.0 * _MIB
    renderer._peak_wset = 1536.0 * _MIB

    sample = mem_watch.collect_sample()

    by_pid = {p["pid"]: p for p in sample["procs"]}
    assert list(by_pid[302].keys()) == ["pid", "name", "rss_mb", "private_mb", "peak_ws_mb"]
    assert by_pid[302]["private_mb"] == 500.0
    assert by_pid[302]["peak_ws_mb"] == 1536.0
    # 非渲染行（主进程/GPU/python/内核）不带新键
    for pid in (301, 303, 304, 305):
        assert list(by_pid[pid].keys()) == ["pid", "name", "rss_mb"]
    # cmdline 读只在电子壳家族内发生；家族外的渲染器标记进程（chrome）零取值
    assert set(fake.cmdline_pids) == {301, 302, 303}
    assert 302 in fake.memory_info_pids


def test_collect_sample_renderer_fields_absent_variants(monkeypatch: Any) -> None:
    """对照组 2：cmdline 被拒 / 平台无扩展字段 / 非电子壳进程 → 新键缺省不输出，
    既有行字段与排序不受影响。"""
    fake = _install(
        monkeypatch,
        _FakePsutil(
            rows=[
                (401, "灵汐助手.exe", 200.0, None, _FakePsutil.AccessDenied()),
                (402, "灵汐助手.exe", 220.0, None, ["灵汐助手.exe", "--type=renderer"]),
                (403, "python.exe", 10.0, None),
                (404, "chrome.exe", 900.0, None, ["chrome.exe", "--type=renderer"]),
            ]
        ),
    )

    sample = mem_watch.collect_sample()

    # chrome 不进样本、未被取内存也未被读 cmdline（名字闸先于 cmdline 闸）
    assert 404 not in {p["pid"] for p in sample["procs"]}
    assert 404 not in fake.memory_info_pids
    assert 404 not in fake.cmdline_pids
    # 渲染进程行无扩展字段（fake 默认 private/peak_wset=None）、cmdline 被拒行按普通行收
    for row in sample["procs"]:
        assert "private_mb" not in row
        assert "peak_ws_mb" not in row
    assert [p["pid"] for p in sample["procs"]] == [402, 401, 403]
    assert [p["rss_mb"] for p in sample["procs"]] == [220.0, 200.0, 10.0]


def test_detect_jump_threshold_applies_to_renderer_private_metric() -> None:
    """渲染进程私有提交沿用内核同一 300MB 口径：首样/回落/不足阈不告警。"""
    assert mem_watch.detect_jump(None, 1500.0) is False
    assert mem_watch.detect_jump(1200.0, 1499.9) is False
    assert mem_watch.detect_jump(1200.0, 1500.0) is True
    assert mem_watch.detect_jump(1500.0, 900.0) is False


def test_find_renderer_private_mb_max_and_gap() -> None:
    """多渲染进程取最大私有提交（阈值按单进程冲高标定）；无渲染进程返回 None。"""
    sample = {
        "procs": [
            {"name": "灵汐助手.exe", "rss_mb": 100.0, "private_mb": 300.0, "peak_ws_mb": 400.0},
            {"name": "灵汐助手.exe", "rss_mb": 200.0, "private_mb": 700.0, "peak_ws_mb": 800.0},
            {"name": "agentos-kernel.exe", "rss_mb": 500.0},
        ]
    }
    assert mem_watch.find_renderer_private_mb(sample) == 700.0
    assert mem_watch.find_renderer_private_mb({"procs": [{"name": "python.exe", "rss_mb": 1.0}]}) is None
    assert mem_watch.find_renderer_private_mb({"procs": []}) is None


def test_mem_watch_renderer_private_jump_alerts(tmp_path: Path, caplog: Any) -> None:
    """渲染进程私有提交跳变：首样建基线不告警；+600MB 告警一次；小增量不刷屏。"""
    watch = mem_watch.MemWatch(log_path=tmp_path / "w.jsonl", interval_secs=5.0)
    row = {
        "pid": 302,
        "name": "灵汐助手.exe",
        "rss_mb": 400.0,
        "private_mb": 900.0,
        "peak_ws_mb": 950.0,
    }

    with caplog.at_level(logging.WARNING, logger="mem_watch"):
        watch._check_jumps({"ts": "T0", "procs": [dict(row)]})
        assert caplog.records == []

        watch._check_jumps({"ts": "T1", "procs": [dict(row, private_mb=1500.0)]})
        assert any("渲染进程" in record.getMessage() for record in caplog.records)
        assert all("内核" not in record.getMessage() for record in caplog.records)
        caplog.clear()

        watch._check_jumps({"ts": "T2", "procs": [dict(row, private_mb=1600.0)]})
        assert caplog.records == []


def test_mem_watch_record_and_rotate_end_to_end(tmp_path: Path) -> None:
    log_path = tmp_path / "mem_watch.jsonl"
    watch = mem_watch.MemWatch(log_path=log_path, interval_secs=5.0)
    watch._record({"ts": "T1", "procs": []})
    watch._record({"ts": "T2", "procs": []})
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["ts"] for line in lines] == ["T1", "T2"]
    assert watch._interval == 5.0


def test_mem_watch_interval_env_floor(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("AGENTOS_MEM_WATCH_INTERVAL_SEC", "0.5")
    watch = mem_watch.MemWatch(log_path=tmp_path / "w.jsonl")
    assert watch._interval == mem_watch.MIN_INTERVAL_SECS
    monkeypatch.setenv("AGENTOS_MEM_WATCH_INTERVAL_SEC", "not-a-number")
    watch2 = mem_watch.MemWatch(log_path=tmp_path / "w2.jsonl", interval_secs=15.0)
    assert watch2._interval == 15.0
