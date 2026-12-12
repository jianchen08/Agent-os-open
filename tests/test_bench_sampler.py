# @feature: FP-0.2.内核内存治理 同负载基准测量脚手架（进程树三列采样） | @ci: timing
"""bench_sampler 行为测试：进程树闭包、子系统归类、三列同采解析、定栅采样循环。

采样循环用 fake clock + fake sleep + 假采集器驱动，不读真实进程表、不起
PowerShell。夹具按 2026-12-09 装机进程树快照的形状造（30 进程那一份的子集）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_BENCH_DIR = Path(__file__).resolve().parents[1] / "scripts" / "perf_baseline"
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

import bench_sampler as spl  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.timing]

MB = 1024 * 1024
_T0 = "2026-12-09T02:58:17.0000000Z"


def row(
    pid: int,
    ppid: int,
    name: str = "python.exe",
    ws: int | None = 100 * MB,
    ws_private: int | None = 50 * MB,
    commit: int | None = 200 * MB,
    cpu_s: float | None = 1.0,
    cmdline: str = "",
    created: str | None = _T0,
) -> spl.ProcRow:
    return spl.ProcRow(
        pid=pid,
        ppid=ppid,
        name=name,
        ws=ws,
        ws_private=ws_private,
        commit=commit,
        cpu_s=cpu_s,
        read_ops=10,
        read_bytes=4096,
        cmdline=cmdline,
        created=created,
    )


def installed_like_tree() -> list[spl.ProcRow]:
    """装机形态进程树的子集（共 17 个）：壳 6 个、内核与 conhost 2 个、合宿宿主 2 对、
    hindsight 与 llm 旁路各 1 对（每对 = 垫片 + 真解释器）、任务遗留子进程 1 个。
    """
    py = "C:\\x\\.venv\\Scripts\\python.exe "
    return [
        row(75252, 13152, "灵汐助手.exe", cmdline='"D:\\app\\灵汐助手.exe" --remote-debugging-port=9222', created=_T0),
        row(
            48388,
            75252,
            "灵汐助手.exe",
            cmdline="x --type=renderer --renderer-client-id=4",
            created="2026-12-09T02:58:18.1000000Z",
        ),
        row(
            21436,
            75252,
            "灵汐助手.exe",
            cmdline="x --type=renderer --renderer-client-id=5",
            created="2026-12-09T02:58:19.1000000Z",
        ),
        row(71544, 75252, "灵汐助手.exe", cmdline="x --type=gpu-process", created="2026-12-09T02:58:18.2000000Z"),
        row(64520, 75252, "灵汐助手.exe", cmdline="x --type=utility --utility-sub-type=audio.mojom.AudioService"),
        row(45032, 75252, "灵汐助手.exe", cmdline="x --type=utility --utility-sub-type=network.mojom.NetworkService"),
        row(59236, 75252, "agentos-kernel.exe", cmdline="D:\\app\\resources\\kernel\\agentos-kernel.exe"),
        row(69092, 59236, "conhost.exe", cmdline=r"\??\C:\WINDOWS\system32\conhost.exe 0x4"),
        # 合宿宿主：垫片 python.exe → 真解释器 python.exe（同一命令行）
        row(
            68652,
            59236,
            cmdline=py + "host.py --group light_stable --slot 1 --members monitoring",
            created="2026-12-09T02:58:51.0000000Z",
        ),
        row(
            55580,
            68652,
            ws=113 * MB,
            cmdline=py + "host.py --group light_stable --slot 1 --members monitoring",
            created="2026-12-09T02:58:53.0000000Z",
        ),
        row(32084, 59236, cmdline=py + "host.py --group light --slot 3 --members bash_tool"),
        row(66884, 32084, cmdline=py + "host.py --group light --slot 3 --members bash_tool"),
        # hindsight：垫片 + 真进程，端口写在命令行里
        row(76012, 59236, cmdline=py + "-m hindsight_api.main --port 8420 --host 127.0.0.1"),
        row(
            48044,
            76012,
            ws=73 * MB,
            commit=2034 * MB,
            cmdline=py + "-m hindsight_api.main --port 8420 --host 127.0.0.1",
        ),
        # llm 旁路 server.py：垫片 + 真进程
        row(73220, 59236, cmdline=py + "server.py"),
        row(2520, 73220, cmdline=py + "server.py"),
        # 任务遗留子进程
        row(48001, 59236, "wsl.exe", cmdline="wsl.exe -e ls"),
    ]


class TestTreeClosure:
    def test_includes_descendants_only(self) -> None:
        rows = installed_like_tree() + [row(99999, 13152, "explorer.exe"), row(1, 0, "System")]
        tree = spl.tree_closure(rows, [75252])
        assert 99999 not in tree
        assert 1 not in tree
        assert 75252 in tree
        assert 59236 in tree
        assert 55580 in tree
        assert 48044 in tree
        assert len(tree) == 17

    def test_multiple_roots_are_unioned(self) -> None:
        # 开发形态：桌面壳与内核是两棵互不隶属的树
        rows = installed_like_tree()
        dev = [row(50000, 13152, "electron.exe", cmdline="electron.exe .")]
        tree = spl.tree_closure(rows + dev, [50000, 59236])
        assert 50000 in tree
        assert 59236 in tree
        assert 55580 in tree
        assert 75252 not in tree
        assert 48388 not in tree

    def test_stale_ppid_is_rejected_by_creation_time(self) -> None:
        # 父进程先于子进程创建才算父子；ppid 指向一个更晚创建的同号进程 = pid 复用
        rows = [row(10, 1, created="2026-12-09T03:00:00.0000000Z"), row(11, 10, created="2026-12-09T02:00:00.0000000Z")]
        assert 11 not in spl.tree_closure(rows, [10])

    def test_root_missing_from_snapshot_yields_empty_tree(self) -> None:
        assert spl.tree_closure(installed_like_tree(), [424242]) == {}

    def test_missing_root_is_reported(self) -> None:
        roots = [75252, 424242]
        spl.tree_closure(installed_like_tree(), roots)
        assert spl.missing_roots(installed_like_tree(), roots) == [424242]
        assert spl.missing_roots(installed_like_tree(), [75252]) == []


class TestClassification:
    def test_installed_shape_maps_to_wpj_subsystems(self) -> None:
        rows = installed_like_tree()
        subs = spl.classify_tree(rows, [75252])
        assert set(subs) == set(spl.tree_closure(rows, [75252]))
        want = {
            75252: spl.Subsystem.ELECTRON_MAIN,
            48388: spl.Subsystem.RENDERER_MAIN,
            21436: spl.Subsystem.RENDERER_OTHER,
            71544: spl.Subsystem.GPU,
            64520: spl.Subsystem.AUDIO_SERVICE,
            45032: spl.Subsystem.NETWORK_SERVICE,
            59236: spl.Subsystem.KERNEL,
            69092: spl.Subsystem.SHIM,
            55580: spl.Subsystem.PYHOST,
            66884: spl.Subsystem.PYHOST,
            68652: spl.Subsystem.SHIM,
            32084: spl.Subsystem.SHIM,
            48044: spl.Subsystem.HINDSIGHT,
            76012: spl.Subsystem.SHIM,
            2520: spl.Subsystem.SIDECAR,
            73220: spl.Subsystem.SHIM,
            48001: spl.Subsystem.OTHER,
        }
        assert subs == want

    def test_dev_electron_names_are_recognized(self) -> None:
        rows = [
            row(50000, 1, "electron.exe", cmdline="electron.exe ."),
            row(
                50001,
                50000,
                "electron.exe",
                cmdline="y --type=renderer --renderer-client-id=4",
                created="2026-12-10T01:00:02.0000000Z",
            ),
            row(
                50002,
                50000,
                "electron.exe",
                cmdline="y --type=renderer --renderer-client-id=5",
                created="2026-12-10T01:00:03.0000000Z",
            ),
            row(50003, 50000, "electron.exe", cmdline="y --type=gpu-process"),
        ]
        subs = spl.classify_tree(rows, [50000])
        assert subs[50000] is spl.Subsystem.ELECTRON_MAIN
        assert subs[50001] is spl.Subsystem.RENDERER_MAIN  # 最早创建的渲染进程 = 主窗口
        assert subs[50002] is spl.Subsystem.RENDERER_OTHER
        assert subs[50003] is spl.Subsystem.GPU

    def test_renderer_main_falls_back_to_largest_ws_without_creation_time(self) -> None:
        rows = [
            row(1, 0, "electron.exe", cmdline="e .", created=None),
            row(2, 1, "electron.exe", ws=98 * MB, cmdline="r --type=renderer", created=None),
            row(3, 1, "electron.exe", ws=1383 * MB, cmdline="r --type=renderer", created=None),
        ]
        subs = spl.classify_tree(rows, [1])
        assert subs[3] is spl.Subsystem.RENDERER_MAIN
        assert subs[2] is spl.Subsystem.RENDERER_OTHER

    def test_python_child_with_two_kids_is_not_a_shim(self) -> None:
        py = "python.exe "
        rows = [
            row(1, 0, cmdline=py + "server.py"),
            row(2, 1, cmdline=py + "server.py"),
            row(3, 1, cmdline=py + "-m other"),
        ]
        subs = spl.classify_tree(rows, [1])
        assert subs[1] is spl.Subsystem.SIDECAR
        assert subs[2] is spl.Subsystem.SIDECAR
        assert subs[3] is spl.Subsystem.SIDECAR

    def test_totals_sum_three_columns_and_count_missing(self) -> None:
        rows = installed_like_tree()
        rows[9] = row(
            55580,
            68652,
            ws=113 * MB,
            ws_private=None,
            commit=128 * MB,
            cmdline="python.exe host.py --group light_stable --slot 1 --members monitoring",
            created="2026-12-09T02:58:53.0000000Z",
        )
        subs = spl.classify_tree(rows, [75252])
        totals = spl.totals_by_subsystem(rows, subs)
        host = totals[spl.Subsystem.PYHOST]
        assert host.n == 2
        assert host.ws == (113 + 100) * MB
        assert host.ws_private == 50 * MB  # 缺读数的那一行不计入
        assert host.missing_ws_private == 1
        assert host.commit == (128 + 200) * MB
        hind = totals[spl.Subsystem.HINDSIGHT]
        assert (hind.n, hind.commit, hind.missing_ws_private) == (1, 2034 * MB, 0)
        assert spl.Subsystem.SHIM in totals
        assert totals[spl.Subsystem.SHIM].n == 5
        tree = spl.tree_totals(totals)
        assert tree.n == 17
        assert tree.commit == sum(r.commit or 0 for r in rows)


class TestHindsight:
    def test_port_from_command_line(self) -> None:
        assert (
            spl.hindsight_port(row(1, 0, cmdline="python -m hindsight_api.main --port 8420 --host 127.0.0.1")) == 8420
        )
        assert spl.hindsight_port(row(1, 0, cmdline="python -m hindsight_api.main --port=18420")) == 18420
        assert spl.hindsight_port(row(1, 0, cmdline="python -m hindsight_api.main")) is None

    def test_hindsight_rows_only_match_real_interpreters(self) -> None:
        py = "python.exe "
        rows = [
            row(1, 0, cmdline=py + "-m hindsight_api.main --port 18420"),
            row(2, 1, cmdline=py + "-m hindsight_api.main --port 18420"),
            row(3, 0, cmdline=py + "server.py"),
        ]
        subs = spl.classify_tree(rows, [1, 3])
        found = spl.hindsight_rows(rows, subs)
        assert [r.pid for r in found] == [2]  # 垫片不算
        assert spl.hindsight_ports(found) == {18420}

    def test_hindsight_cpu_state(self) -> None:
        py = "python.exe -m hindsight_api.main --port 18420"
        idle = spl.hindsight_state(
            cur=[row(2, 1, cpu_s=10.2, cmdline=py)], prev=[row(2, 1, cpu_s=10.0, cmdline=py)], dt_s=5.0
        )
        assert idle.state is spl.HindsightState.IDLE
        assert idle.cpu_pct == pytest.approx(4.0)
        busy = spl.hindsight_state(
            cur=[row(2, 1, cpu_s=13.0, cmdline=py)], prev=[row(2, 1, cpu_s=10.2, cmdline=py)], dt_s=5.0
        )
        assert busy.state is spl.HindsightState.BUSY
        assert busy.cpu_pct == pytest.approx(56.0)
        assert spl.hindsight_state(cur=[], prev=[], dt_s=5.0).state is spl.HindsightState.ABSENT
        # 上一拍没有可比进程（刚启动 / 换 pid）→ 未知，不冒充空闲
        unknown = spl.hindsight_state(cur=[row(2, 1, cpu_s=13.0, cmdline=py)], prev=[], dt_s=5.0)
        assert unknown.state is spl.HindsightState.UNKNOWN
        assert unknown.cpu_pct is None


class TestPayload:
    def test_rows_from_payload_keeps_missing_private_ws_as_none(self) -> None:
        payload = {
            "ok": True,
            "rows": [
                {
                    "pid": 10,
                    "ppid": 1,
                    "name": "a.exe",
                    "ws": 100,
                    "ws_private": 60,
                    "commit": 200,
                    "cpu_s": 1.5,
                    "read_ops": 7,
                    "read_bytes": 4096,
                    "cmdline": "a.exe --x",
                    "created": "2026-12-09T02:58:17.0000000Z",
                },
                {
                    "pid": 11,
                    "ppid": 10,
                    "name": "b.exe",
                    "ws": 1,
                    "ws_private": None,
                    "commit": 2,
                    "cpu_s": 0,
                    "read_ops": 0,
                    "read_bytes": 0,
                    "cmdline": None,
                    "created": None,
                },
            ],
        }
        rows = spl.rows_from_payload(payload)
        assert rows[0] == spl.ProcRow(
            10, 1, "a.exe", 100, 60, 200, 1.5, 7, 4096, "a.exe --x", "2026-12-09T02:58:17.0000000Z"
        )
        assert rows[1].ws_private is None
        assert rows[1].cmdline == ""
        assert rows[1].created is None

    def test_rows_from_payload_rejects_failed_or_malformed(self) -> None:
        with pytest.raises(spl.CollectError, match="CIM 查询失败"):
            spl.rows_from_payload({"ok": False, "error": "CIM 查询失败: 拒绝访问"})
        with pytest.raises(spl.CollectError, match="载荷"):
            spl.rows_from_payload({"unexpected": 1})
        with pytest.raises(spl.CollectError, match="rows\\[1\\]"):
            spl.rows_from_payload(
                {"ok": True, "rows": [{"pid": 1, "ppid": 0, "name": "ok.exe"}, {"pid": "x", "ppid": 1, "name": "a"}]}
            )


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def wall(self) -> float:
        return 1_700_000_000.0 + self.now

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.now += seconds


class _FakeCollector:
    """假采集器：按 cost_s 推进假时钟，可在第 N 次调用时抛错。"""

    def __init__(self, clock: _FakeClock, cost_s: float = 0.0, fail_at: set[int] | None = None) -> None:
        self.clock = clock
        self.cost_s = cost_s
        self.fail_at = fail_at or set()
        self.calls: list[float] = []

    def collect(self) -> list[spl.ProcRow]:
        self.calls.append(self.clock.now)
        if len(self.calls) in self.fail_at:
            raise spl.CollectError("boom")
        self.clock.now += self.cost_s
        return installed_like_tree()


def make_sampler(
    cost_s: float = 0.0, fail_at: set[int] | None = None
) -> tuple[spl.Sampler, _FakeCollector, list[spl.Sample]]:
    clock = _FakeClock()
    sink: list[spl.Sample] = []
    collector = _FakeCollector(clock, cost_s, fail_at)
    sampler = spl.Sampler(collector, [75252], sink.append, clock=clock.monotonic, wall=clock.wall, sleep=clock.sleep)
    return sampler, collector, sink


class TestSamplerLoop:
    def test_samples_on_fixed_grid(self) -> None:
        sampler, collector, sink = make_sampler()
        stats = sampler.run(duration_s=20.0, interval_s=5.0)
        assert collector.calls == pytest.approx([1000.0 + 5 * k for k in range(5)])
        assert [s.t_rel for s in sink] == pytest.approx([0.0, 5.0, 10.0, 15.0, 20.0])
        assert (stats.collected, stats.errors, stats.skipped) == (5, 0, 0)
        assert all(s.error is None for s in sink)

    def test_slow_collector_skips_grid_points_instead_of_catching_up(self) -> None:
        sampler, collector, sink = make_sampler(cost_s=7.0)
        stats = sampler.run(duration_s=20.0, interval_s=5.0)
        # 0 拍采到 7 s：5 s 那一栅已过，跳过；睡到 10 s 再采（采到 17 s）；15 s 跳过；20 s 采
        assert collector.calls == pytest.approx([1000.0, 1010.0, 1020.0])
        assert (stats.collected, stats.skipped) == (3, 2)
        assert [s.t_rel for s in sink] == pytest.approx([0.0, 10.0, 20.0])
        assert all(s.collect_ms == pytest.approx(7000.0) for s in sink)

    def test_collection_error_is_recorded_as_value_and_loop_continues(self) -> None:
        sampler, collector, sink = make_sampler(fail_at={2})
        stats = sampler.run(duration_s=10.0, interval_s=5.0)
        assert (stats.collected, stats.errors) == (2, 1)
        assert len(sink) == 3  # 出错那一拍照样留一条带 error 的记录
        assert sink[1].error == "boom"
        assert sink[1].rows == ()
        assert len(sink[0].rows) == 17
        assert sink[0].error is None

    def test_each_sample_carries_classification(self) -> None:
        sampler, _collector, sink = make_sampler()
        sampler.run(duration_s=5.0, interval_s=5.0)
        assert sink[0].pid_subs[59236] is spl.Subsystem.KERNEL
        assert sink[0].pid_subs[48044] is spl.Subsystem.HINDSIGHT

    @pytest.mark.parametrize(("duration", "interval"), [(0.0, 5.0), (-1.0, 5.0), (10.0, 0.0), (10.0, float("nan"))])
    def test_rejects_non_positive_duration_or_interval(self, duration: float, interval: float) -> None:
        sampler, _collector, _sink = make_sampler()
        with pytest.raises(ValueError, match="duration|interval"):
            sampler.run(duration_s=duration, interval_s=interval)


class TestSampleCodec:
    def test_json_roundtrip_preserves_rows_and_classification(self) -> None:
        sampler, _collector, sink = make_sampler()
        sampler.run(duration_s=5.0, interval_s=5.0)
        text = sink[0].to_json_line()
        back = spl.Sample.from_json_line(text)
        assert back == sink[0]
        payload = json.loads(text)
        assert set(payload) == {"t", "t_rel", "collect_ms", "error", "rows", "pid_subs", "hindsight"}
        assert payload["pid_subs"]["48044"] == "hindsight"

    def test_malformed_line_raises(self) -> None:
        with pytest.raises(ValueError, match="采样记录"):
            spl.Sample.from_json_line("{}")


class TestCollectorCommand:
    def _collector(self, runner: Any) -> spl.PowerShellCimCollector:
        return spl.PowerShellCimCollector(script_path=Path("bench_collect.ps1"), runner=runner, timeout_s=30)

    def test_parses_ok_payload_and_uses_noninteractive_flags(self) -> None:
        seen: dict[str, Any] = {}

        def runner(cmd: list[str], timeout: float) -> spl.RunResult:
            seen["cmd"], seen["timeout"] = cmd, timeout
            return spl.RunResult(0, json.dumps({"ok": True, "rows": [{"pid": 3, "ppid": 1, "name": "c.exe"}]}), "")

        rows = self._collector(runner).collect()
        assert [r.pid for r in rows] == [3]
        assert seen["cmd"][0] == "powershell.exe"
        assert "-NoProfile" in seen["cmd"]
        assert "-NonInteractive" in seen["cmd"]
        assert seen["cmd"][-1].endswith("bench_collect.ps1")
        assert seen["timeout"] == 30.0

    def test_nonzero_exit_is_raised_not_swallowed(self) -> None:
        def runner(cmd: list[str], timeout: float) -> spl.RunResult:
            return spl.RunResult(1, "", "Get-CimInstance : 拒绝访问。")

        with pytest.raises(spl.CollectError, match="拒绝访问"):
            self._collector(runner).collect()

    def test_failed_payload_is_raised(self) -> None:
        def runner(cmd: list[str], timeout: float) -> spl.RunResult:
            return spl.RunResult(0, json.dumps({"ok": False, "error": "CIM 查询失败: x"}), "")

        with pytest.raises(spl.CollectError, match="CIM 查询失败"):
            self._collector(runner).collect()


class TestMainCli:
    def test_cli_writes_samples_jsonl(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rows = [row(100, 100, name="electron.exe"), row(200, 100, name="python.exe", cmdline="host.py --group g")]

        class FakeCollector:
            def __init__(self, script_path: Path) -> None:
                self.script_path = script_path

            def collect(self) -> list[spl.ProcRow]:
                return rows

        monkeypatch.setattr(spl, "PowerShellCimCollector", FakeCollector)
        out = tmp_path / "samples.jsonl"
        rc = spl.main(["--root-pid", "100", "--duration", "0.12", "--interval", "0.05", "--out", str(out)])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["collected"] >= 2
        assert payload["errors"] == 0
        samples = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(samples) == payload["collected"]
        first = samples[0]
        assert {"t", "t_rel", "collect_ms", "error", "rows", "pid_subs", "hindsight"} <= set(first)
        assert first["rows"][0]["pid"] == 100
        assert first["pid_subs"]["100"] == "electron_main"
        assert first["hindsight"]["state"] == "absent"

    def test_cli_returns_nonzero_when_collection_errors(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        class FailingCollector:
            def __init__(self, script_path: Path) -> None:
                self.script_path = script_path

            def collect(self) -> list[spl.ProcRow]:
                raise spl.CollectError("采集脚本退出码 1")

        monkeypatch.setattr(spl, "PowerShellCimCollector", FailingCollector)
        out = tmp_path / "samples.jsonl"
        rc = spl.main(["--root-pid", "100", "--duration", "0.12", "--interval", "0.06", "--out", str(out)])
        assert rc == 1
        samples = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert samples
        assert all(s["error"] for s in samples)
