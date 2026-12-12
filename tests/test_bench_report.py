# @feature: FP-0.2.内核内存治理 同负载基准测量脚手架（出报告） | @ci: timing
"""bench_report 行为测试：取数窗过滤、逐指标取基准规则、hindsight 核算口径、有效性、前后判定。

输入用手工构造的 Sample / 事件 JSONL，不读真实采集产物。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_BENCH_DIR = Path(__file__).resolve().parents[1] / "scripts" / "perf_baseline"
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

import bench_report as br  # noqa: E402
import bench_sampler as spl  # noqa: E402
from bench_sampler import JsonlLog  # noqa: E402

pytestmark = [pytest.mark.unit]

MB = 1024 * 1024


def row(
    pid: int, ppid: int, ws_mb: float, priv_mb: float | None, commit_mb: float, cpu_s: float, cmdline: str
) -> spl.ProcRow:
    return spl.ProcRow(
        pid=pid,
        ppid=ppid,
        name="python.exe",
        ws=int(ws_mb * MB),
        ws_private=None if priv_mb is None else int(priv_mb * MB),
        commit=int(commit_mb * MB),
        cpu_s=cpu_s,
        read_ops=1,
        read_bytes=4096,
        cmdline=cmdline,
        created=None,
    )


def base_rows(ws: float, priv: float, commit: float, cpu: float) -> list[spl.ProcRow]:
    """一个微型进程树：宿主（根）+ 同宿主第二解释器。"""
    return [
        row(10, 0, ws * 0.6, priv * 0.6, commit * 0.6, cpu, "host.py --group light --slot 1"),
        row(11, 10, ws * 0.4, priv * 0.4, commit * 0.4, cpu, "host.py --group light --slot 2"),
    ]


def hind_rows(commit_mb: float = 2034.0, priv_mb: float = 11.5) -> list[spl.ProcRow]:
    return [row(20, 10, 73.0, priv_mb, commit_mb, 0.5, "python.exe -m hindsight_api.main --port 18420")]


def sample(t_rel: float, rows: list[spl.ProcRow], hind_state: str = "absent", error: str | None = None) -> spl.Sample:
    subs = spl.classify_tree(rows, [rows[0].pid] if rows else [])
    hind = [r for r in rows if subs.get(r.pid) is spl.Subsystem.HINDSIGHT]
    observation = spl.HindsightObservation(
        spl.HindsightState(hind_state),
        4.0 if hind_state == "idle" else None,
        spl._sum_or_none(hind, "ws"),
        spl._sum_or_none(hind, "ws_private"),
        spl._sum_or_none(hind, "commit"),
        tuple(sorted(spl.hindsight_ports(hind))),
    )
    return spl.Sample(1700000000.0 + t_rel, t_rel, 12.0, error, tuple(rows), subs, observation)


class TestPercentile:
    def test_known_arrays(self) -> None:
        assert br.percentile([], 50) is None
        assert br.percentile([10.0], 50) == 10.0
        assert br.percentile([1.0, 2.0, 3.0, 4.0], 50) == pytest.approx(2.5)
        assert br.percentile([1.0, 2.0, 3.0, 4.0], 95) == pytest.approx(3.85)
        assert br.percentile([5.0, 1.0, 3.0], 50) == pytest.approx(3.0)  # 先排序

    def test_distinct_datasets_differ(self) -> None:
        assert br.percentile([1.0] * 100, 95) == 1.0
        # 19 个样本、末尾一个离群值：p95 落在 17→18 的插值上 = 1 + 0.1×99
        assert br.percentile([1.0] * 18 + [100.0], 95) == pytest.approx(10.9)


class TestMemoryMetrics:
    SAMPLES = [
        sample(0.0, base_rows(100, 50, 200, 1.0) + hind_rows()),
        sample(5.0, base_rows(120, 60, 240, 1.5) + hind_rows()),
        sample(10.0, base_rows(110, 55, 220, 1.2) + hind_rows()),
    ]

    def test_window_filter_and_means(self) -> None:
        out = br.memory_metrics(self.SAMPLES, warmup_s=5.0, measure_s=10.0)
        # 窗口 = [5, 15)：只有 5s 与 10s 两拍
        assert out["n_samples"] == 2
        tree = out["tree"]
        # 整树口径含 hindsight 进程（全量实测）：两拍 priv = 60+11.5 / 55+11.5
        assert tree["ws_private_mean"] == pytest.approx((71.5 + 66.5) / 2)
        assert tree["ws_private_max"] == pytest.approx(71.5)
        assert tree["ws_private_last"] == pytest.approx(66.5)
        assert tree["commit_mean"] == pytest.approx((2274 + 2254) / 2)
        assert tree["ratio_vs_private"] == pytest.approx(2264 / 69.0)
        # 总工作集是参考列：比值另报（ws 两拍 = 193 / 183）
        assert tree["ratio_vs_total"] == pytest.approx(2264 / 188.0)

    def test_missing_private_column_is_counted_not_zeroed(self) -> None:
        rows = [
            row(10, 0, 100, None, 200, 1.0, "host.py --group light --slot 1"),
            row(11, 10, 20, 5, 8, 0.1, "python.exe server.py"),
        ]
        out = br.memory_metrics([sample(0.0, rows)], warmup_s=0.0, measure_s=10.0)
        assert out["n_samples"] == 1
        assert out["tree"]["missing_ws_private"] == 1
        # 私有列合计只收有读数的进程
        assert out["tree"]["ws_private_mean"] == pytest.approx(5.0)

    def test_hindsight_full_vs_accounting(self) -> None:
        full = br.memory_metrics(self.SAMPLES, warmup_s=5.0, measure_s=10.0)
        assert full["hindsight"]["state_counts"] == {"absent": 2}
        assert full["hindsight"]["commit_mean"] == pytest.approx(2034.0)
        # 减项默认 0：核算口径 = 全量实测
        assert full["accounting"]["model_inherent_mb"] == 0.0
        assert full["accounting"]["ws_private_mean"] == pytest.approx(full["tree"]["ws_private_mean"])
        assert full["accounting"]["commit_mean"] == pytest.approx(full["tree"]["commit_mean"])
        # 剔除量按口径分别截到 hindsight 的实测贡献以内：commit 侧 1800 < 2034 全额剔；
        # ws_private 侧 hindsight 只有 11.5，剔除被截到 11.5
        cut = br.memory_metrics(self.SAMPLES, warmup_s=5.0, measure_s=10.0, model_inherent_mb=1800.0)
        assert cut["accounting"]["commit_mean"] == pytest.approx(full["tree"]["commit_mean"] - 1800.0)
        assert cut["accounting"]["ws_private_mean"] == pytest.approx(full["tree"]["ws_private_mean"] - 11.5)
        # 参数再大也不超过 hindsight 的实测贡献（防把其他进程的贡献剔掉）
        floor = br.memory_metrics(self.SAMPLES, warmup_s=5.0, measure_s=10.0, model_inherent_mb=99999.0)
        assert floor["accounting"]["commit_mean"] == pytest.approx(full["tree"]["commit_mean"] - 2034.0)
        assert floor["accounting"]["ws_private_mean"] == pytest.approx(full["tree"]["ws_private_mean"] - 11.5)

    def test_sample_errors_are_counted(self) -> None:
        out = br.memory_metrics(
            [sample(0.0, base_rows(1, 1, 1, 0)), sample(5.0, [], error="boom")],
            warmup_s=0.0,
            measure_s=10.0,
        )
        assert out["n_samples"] == 2
        assert out["n_sample_errors"] == 1


class TestLatencyMetrics:
    def _write(self, tmp_path: Path, records: list[dict[str, object]]) -> Path:
        path = tmp_path / "events.jsonl"
        with JsonlLog(path) as log:
            for record in records:
                log.append(record)
        return path

    def test_chat_and_query_split_by_window_and_status(self, tmp_path: Path) -> None:
        path = self._write(
            tmp_path,
            [
                {
                    "t": 0.0,
                    "t_rel": 100.0,
                    "kind": "chat_done",
                    "ok": True,
                    "ms": 10000.0,
                    "error": None,
                    "slot": 0,
                    "run": 1,
                },
                {
                    "t": 0.0,
                    "t_rel": 400.0,
                    "kind": "chat_done",
                    "ok": True,
                    "ms": 15000.0,
                    "error": None,
                    "slot": 0,
                    "run": 2,
                },
                {
                    "t": 0.0,
                    "t_rel": 200.0,
                    "kind": "chat_skip",
                    "ok": False,
                    "ms": 0.0,
                    "error": "发车栅格已过",
                    "slot": 0,
                    "run": 3,
                },
                {
                    "t": 0.0,
                    "t_rel": 500.0,
                    "kind": "chat_done",
                    "ok": False,
                    "ms": 9000.0,
                    "error": "chat HTTP 504",
                    "slot": 0,
                    "run": 4,
                },
                {
                    "t": 0.0,
                    "t_rel": 350.0,
                    "kind": "query_done",
                    "ok": True,
                    "ms": 30.0,
                    "error": None,
                    "client": 0,
                    "round": 1,
                },
                {
                    "t": 0.0,
                    "t_rel": 320.0,
                    "kind": "query_done",
                    "ok": True,
                    "ms": 10.0,
                    "error": None,
                    "client": 0,
                    "round": 2,
                },
            ],
        )
        out = br.latency_metrics(br.read_events(path), warmup_s=300.0, measure_s=600.0)
        chat = out["chat"]
        # 窗口内且 ok 的只有 15000 那一轮；9000 那轮失败不计入时延分位
        assert chat["n_ok"] == 1
        assert chat["p50"] == pytest.approx(15000.0)
        assert chat["errors"] == 1
        assert chat["skips"] == 1  # 跳过事件在热身段也计数（跳过 = 名义负载没跑满）
        assert chat["issues_expected"] == 0  # 未提供计划数时为 0
        query = out["query"]
        assert query["n_ok"] == 2
        assert query["p50"] == pytest.approx(20.0)
        assert query["p95"] == pytest.approx(29.0)

    def test_expected_issue_counts_come_from_plan(self, tmp_path: Path) -> None:
        path = self._write(
            tmp_path,
            [
                {
                    "t": 0.0,
                    "t_rel": 0.0,
                    "kind": "chat_issue",
                    "ok": True,
                    "ms": 0.0,
                    "error": None,
                    "slot": 0,
                    "run": 1,
                },
                {
                    "t": 0.0,
                    "t_rel": 1.0,
                    "kind": "chat_done",
                    "ok": True,
                    "ms": 900.0,
                    "error": None,
                    "slot": 0,
                    "run": 1,
                },
            ],
        )
        out = br.latency_metrics(br.read_events(path), warmup_s=0.0, measure_s=10.0)
        assert out["chat"]["issues_expected"] == 1


class TestValidity:
    def base_memory(self) -> dict[str, object]:
        return {
            "n_samples": 60,
            "n_sample_errors": 0,
            "hindsight": {"state_counts": {"absent": 60}},
            "tree": {"ws_private_mean": 100.0, "commit_mean": 150.0},
        }

    def base_latency(self) -> dict[str, object]:
        return {
            "chat": {"n_ok": 10, "errors": 0, "skips": 0, "issues_expected": 10, "p50": 1.0, "p95": 2.0, "max": 2.0},
            "query": {"n_ok": 5, "errors": 0, "skips": 0, "issues_expected": 5, "p50": 1.0, "p95": 2.0, "max": 2.0},
        }

    def test_clean_run_is_valid(self) -> None:
        assert (
            br.validity(self.base_memory(), self.base_latency(), hindsight_expected="absent", unplanned_requests=0)
            == []
        )

    def test_each_dirty_signal_is_reported(self) -> None:
        mem = self.base_memory()
        mem["n_sample_errors"] = 2
        mem["hindsight"] = {"state_counts": {"busy": 3, "unknown": 1}}
        lat = self.base_latency()
        lat["chat"]["skips"] = 1
        lat["query"]["errors"] = 1
        problems = br.validity(mem, lat, hindsight_expected="absent", unplanned_requests=4)
        assert len(problems) == 5
        assert any("采样错误" in p for p in problems)
        assert any("跳过" in p for p in problems)
        assert any("失败" in p for p in problems)
        assert any("hindsight" in p for p in problems)
        assert any("计划外" in p for p in problems)

    def test_insufficient_samples_is_invalid(self) -> None:
        problems = br.validity(
            {**self.base_memory(), "n_samples": 3}, self.base_latency(), hindsight_expected=None, unplanned_requests=0
        )
        assert any("采样拍数不足" in p for p in problems)


class TestJudgment:
    def test_reduction_and_line(self) -> None:
        assert br.judgment(100.0, 50.0)["reduction_pct"] == pytest.approx(50.0)
        assert br.judgment(100.0, 50.0)["pass_50"] is True
        assert br.judgment(100.0, 51.0)["pass_50"] is False
        assert br.judgment(100.0, 120.0)["reduction_pct"] == pytest.approx(-20.0)
        assert br.judgment(0.0, 0.0)["pass_50"] is False  # 无可比值不判

    def test_compare_memory_rows_cover_both_calibers(self) -> None:
        before = br.memory_metrics(
            [sample(0.0, base_rows(100, 50, 200, 1.0) + hind_rows())],
            warmup_s=0.0,
            measure_s=10.0,
            model_inherent_mb=2034.0,
        )
        after = br.memory_metrics(
            [sample(0.0, base_rows(60, 30, 120, 1.0) + hind_rows())],
            warmup_s=0.0,
            measure_s=10.0,
            model_inherent_mb=2034.0,
        )
        rows = br.compare_memory(before, after, model_inherent_mb=2034.0)
        kinds = {r["kind"] for r in rows}
        assert kinds == {"ws_private_mean", "commit_mean"}
        for r in rows:
            assert r["reduction_pct"] == pytest.approx(40.0)
            assert r["pass_50"] is False
        cut = br.compare_memory(before, after, model_inherent_mb=2034.0)
        # 核算口径两侧同时剔同一减项：差值不变，判定不变
        assert cut[0]["reduction_pct"] == pytest.approx(40.0)


class TestRender:
    def test_report_line_has_build_scenario_and_duration(self) -> None:
        mem = br.memory_metrics([sample(0.0, base_rows(100, 50, 200, 1.0))], warmup_s=0.0, measure_s=10.0)
        line = br.report_line(
            build="2bd1df330",
            scenario="S1",
            duration_s=900.0,
            metric="ws_private_mean",
            value=mem["tree"]["ws_private_mean"],
            method="稳态均值",
            unit="MB",
        )
        payload = json.loads(line)
        assert payload["build"] == "2bd1df330"
        assert payload["scenario"] == "S1"
        assert payload["duration_s"] == 900.0
        assert payload["metric"] == "ws_private_mean"
        assert payload["method"] == "稳态均值"
        assert payload["unit"] == "MB"


class TestMain:
    def _write_samples(self, path: Path, n: int) -> None:
        with JsonlLog(path) as log:
            for k in range(n):
                log.append(json.loads(sample(float(k), base_rows(100, 50, 200, 1.0)).to_json_line()))

    def _write_events(self, path: Path) -> None:
        with JsonlLog(path) as log:
            for record in (
                {
                    "t": 0.0,
                    "t_rel": 301.0,
                    "kind": "chat_issue",
                    "ok": True,
                    "ms": 0.0,
                    "error": None,
                    "slot": 0,
                    "run": 1,
                },
                {
                    "t": 0.0,
                    "t_rel": 302.0,
                    "kind": "chat_done",
                    "ok": True,
                    "ms": 900.0,
                    "error": None,
                    "slot": 0,
                    "run": 1,
                },
            ):
                log.append(record)

    def test_main_without_stub_log_reports_missing_unplanned(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        samples, events = tmp_path / "s.jsonl", tmp_path / "e.jsonl"
        self._write_samples(samples, 30)
        self._write_events(events)
        argv = [
            "--samples",
            str(samples),
            "--events",
            str(events),
            "--scenario",
            "S1",
            "--build",
            "2bd1df330",
            "--warmup",
            "0",
        ]
        assert br.main(argv) == 1  # 计划外计数缺失 → 该轮无效
        summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert summary["valid"] is False
        assert any("计划外" in p for p in summary["problems"])

    def test_main_with_clean_stub_log_passes(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        samples, events, stub = tmp_path / "s.jsonl", tmp_path / "e.jsonl", tmp_path / "stub.jsonl"
        self._write_samples(samples, 30)
        self._write_events(events)
        with JsonlLog(stub) as log:
            log.append(
                {
                    "t_recv": 1.0,
                    "t_first": 4.0,
                    "t_done": 14.0,
                    "kind": "tool",
                    "slot": 0,
                    "run": 1,
                    "stream": True,
                    "prompt_chars": 10,
                    "messages": 1,
                }
            )
        argv = [
            "--samples",
            str(samples),
            "--events",
            str(events),
            "--stub-log",
            str(stub),
            "--scenario",
            "S1",
            "--build",
            "2bd1df330",
            "--warmup",
            "0",
        ]
        assert br.main(argv) == 0
        summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert summary["valid"] is True
        assert summary["problems"] == []
