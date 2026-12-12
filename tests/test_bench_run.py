# @feature: FP-0.2.内核内存治理 单命令编排（bench_run） | @ci: perf-harness
"""bench_run 行为测试：干跑（计划打印 / 零进程 / 零环境读取 / 参数校验）与真实模式清理路径。

清理路径用真实子进程与真实端口状态（桩日志路径不可写 / 健康闸失败）驱动 finally
必杀语义，不 mock 编排内部；进程孵化是外部边界，仅以哨兵断言「零进程」。
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

_BENCH_DIR = Path(__file__).resolve().parents[1] / "scripts" / "perf_baseline"
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

import bench_run as br  # noqa: E402

pytestmark = [pytest.mark.unit]

_BASELINE = Path(__file__).resolve().parents[1] / "scripts" / "perf_baseline" / "baseline.json"


def no_process_sentinel(*_args: object, **_kwargs: object) -> None:
    """防呆哨兵：被测路径不允许触碰任何进程孵化/执行面。"""
    raise AssertionError("该路径不得启动任何进程")


def free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def setup_bench_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """预检三要件显式给值（临时目录，不指任何装机面）；hindsight 由 --no-hindsight 免查。"""
    monkeypatch.setenv("AGENTOS_KERNEL_PORT", "19100")
    monkeypatch.setenv("AGENTOS_DB_PATH", str(tmp_path / "db.sqlite"))
    monkeypatch.setenv("AGENTOS_USER_ROOT", str(tmp_path / "user_root"))


class TestDryRun:
    def test_all_five_scenarios_print_plan_without_any_process(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(subprocess, "Popen", no_process_sentinel)
        monkeypatch.setattr(subprocess, "run", no_process_sentinel)
        for scenario in ("S0", "S1", "S2", "S3", "S4"):
            out_dir = tmp_path / scenario
            rc = br.main(
                [
                    "--scenario",
                    scenario,
                    "--kernel-port",
                    "19100",
                    "--kernel-pid",
                    "4242",
                    "--out-dir",
                    str(out_dir),
                    "--build-name",
                    "t0",
                    "--dry-run",
                ]
            )
            assert rc == 0, scenario
            out = capsys.readouterr().out
            assert "干跑计划" in out
            assert "干跑通过" in out
            assert f"场景 {scenario}" in out
            for step in ("bench_llm_stub.py", "bench_sampler.py", "bench_load.py", "bench_report.py"):
                assert step in out, scenario
            assert not out_dir.exists()  # 干跑不写任何文件

    def test_dry_run_ignores_environment(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # 禁用端口值放进环境：干跑不读环境变量，只能被显式 --kernel-port 的影响
        monkeypatch.setenv("AGENTOS_KERNEL_PORT", "9100")
        rc = br.main(
            [
                "--scenario",
                "S1",
                "--kernel-port",
                "19100",
                "--out-dir",
                str(tmp_path / "o"),
                "--build-name",
                "t0",
                "--dry-run",
            ]
        )
        assert rc == 0

    def test_dry_run_with_baseline_adds_gate_step(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        rc = br.main(
            [
                "--scenario",
                "S1",
                "--kernel-port",
                "19100",
                "--out-dir",
                str(tmp_path / "o"),
                "--build-name",
                "t0",
                "--baseline",
                str(_BASELINE),
                "--dry-run",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "bench_gate.py" in out
        assert "10 条阈值" in out

    def test_token_is_masked_in_plan(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        rc = br.main(
            [
                "--scenario",
                "S1",
                "--kernel-port",
                "19100",
                "--out-dir",
                str(tmp_path / "o"),
                "--build-name",
                "t0",
                "--token",
                "super-secret-token",
                "--dry-run",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "***" in out
        assert "super-secret-token" not in out

    def test_unknown_scenario_is_env_error(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        rc = br.main(
            [
                "--scenario",
                "S9",
                "--kernel-port",
                "19100",
                "--out-dir",
                str(tmp_path / "o"),
                "--build-name",
                "t0",
                "--dry-run",
            ]
        )
        assert rc == 2
        assert "S0" in capsys.readouterr().err  # 合法值清单

    def test_forbidden_kernel_port_is_env_error(self, tmp_path: Path) -> None:
        rc = br.main(
            [
                "--scenario",
                "S1",
                "--kernel-port",
                "9100",
                "--out-dir",
                str(tmp_path / "o"),
                "--build-name",
                "t0",
                "--dry-run",
            ]
        )
        assert rc == 2

    def test_kernel_and_stub_port_collision_is_env_error(self, tmp_path: Path) -> None:
        rc = br.main(
            [
                "--scenario",
                "S1",
                "--kernel-port",
                "19100",
                "--stub-port",
                "19100",
                "--out-dir",
                str(tmp_path / "o"),
                "--build-name",
                "t0",
                "--dry-run",
            ]
        )
        assert rc == 2

    def test_missing_baseline_file_is_env_error(self, tmp_path: Path) -> None:
        rc = br.main(
            [
                "--scenario",
                "S1",
                "--kernel-port",
                "19100",
                "--out-dir",
                str(tmp_path / "o"),
                "--build-name",
                "t0",
                "--baseline",
                str(tmp_path / "nope.json"),
                "--dry-run",
            ]
        )
        assert rc == 2


class TestRealModeGuards:
    def test_missing_token_exits_2_before_any_process(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        setup_bench_env(monkeypatch, tmp_path)
        monkeypatch.setattr(subprocess, "Popen", no_process_sentinel)
        monkeypatch.setattr(subprocess, "run", no_process_sentinel)
        rc = br.main(
            [
                "--scenario",
                "S0",
                "--kernel-port",
                "19100",
                "--kernel-pid",
                "4242",
                "--out-dir",
                str(tmp_path / "o"),
                "--build-name",
                "t0",
                "--no-hindsight",
            ]
        )
        assert rc == 2
        assert "--token" in capsys.readouterr().err

    def test_missing_kernel_pid_exits_2_before_any_process(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        setup_bench_env(monkeypatch, tmp_path)
        monkeypatch.setattr(subprocess, "Popen", no_process_sentinel)
        monkeypatch.setattr(subprocess, "run", no_process_sentinel)
        rc = br.main(
            [
                "--scenario",
                "S0",
                "--kernel-port",
                "19100",
                "--out-dir",
                str(tmp_path / "o"),
                "--build-name",
                "t0",
                "--token",
                "dummy",
                "--no-hindsight",
            ]
        )
        assert rc == 2
        assert "--kernel-pid" in capsys.readouterr().err

    def test_preflight_fail_exits_2_before_any_process(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 预检三要件缺失（不 setenv）：真实模式 fail-closed，不孵化任何进程
        monkeypatch.setattr(subprocess, "Popen", no_process_sentinel)
        monkeypatch.setattr(subprocess, "run", no_process_sentinel)
        rc = br.main(
            [
                "--scenario",
                "S0",
                "--kernel-port",
                "19100",
                "--kernel-pid",
                "4242",
                "--out-dir",
                str(tmp_path / "o"),
                "--build-name",
                "t0",
                "--token",
                "dummy",
                "--no-hindsight",
            ]
        )
        assert rc == 2
        assert "preflight" in capsys.readouterr().err


class TestCleanupPaths:
    def test_stub_failure_aborts_before_sampler(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 桩日志路径预置为目录：JsonlLog 打开即败，桩秒退；编排须在起采样前中止并清理
        out_dir = tmp_path / "o"
        (out_dir / "stub_log.jsonl").mkdir(parents=True)
        setup_bench_env(monkeypatch, tmp_path)
        rc = br.main(
            [
                "--scenario",
                "S0",
                "--kernel-port",
                "19100",
                "--kernel-pid",
                "999999",
                "--out-dir",
                str(out_dir),
                "--build-name",
                "t0",
                "--token",
                "dummy",
                "--no-hindsight",
            ]
        )
        assert rc == 1
        captured = capsys.readouterr()
        assert "替身未就绪" in captured.err
        assert not (out_dir / "events.jsonl").exists()  # 负载未跑

    def test_health_gate_failure_kills_children_and_skips_report(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 全链清理路径：真桩（空闲端口）+ 真采样器 + 负载健康闸失败（19100 无内核）
        # → finally 必杀 sampler/stub、跳过 report/gate、退出码 1。
        out_dir = tmp_path / "o"
        setup_bench_env(monkeypatch, tmp_path)
        started = time.monotonic()
        rc = br.main(
            [
                "--scenario",
                "S0",
                "--kernel-port",
                "19100",
                "--kernel-pid",
                "999999",
                "--stub-port",
                str(free_port()),
                "--out-dir",
                str(out_dir),
                "--build-name",
                "t0",
                "--token",
                "dummy",
                "--no-hindsight",
            ]
        )
        elapsed = time.monotonic() - started
        assert rc == 1
        assert elapsed < 60.0  # 清理路径必须快（桩起 → 健康闸败 → 收杀，不应挂满时长）
        captured = capsys.readouterr()
        assert "子进程已全部终止" in captured.out
        assert not (out_dir / "events.jsonl").exists()
        assert not (out_dir / "report.jsonl").exists()
        summary = json.loads(captured.out.strip().splitlines()[-1])
        assert summary["scenario"] == "S0"
        assert summary["load_rc"] == 3  # bench_load 健康闸失败码
        assert summary["report_rc"] is None
