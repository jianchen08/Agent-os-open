# @feature: FP-0.2.内核内存治理 同负载基准测量脚手架（负载生成） | @ci: timing
"""bench_load 行为测试：环境预检（hindsight 三变量 fail-closed）、开环执行器、事件落盘。

执行器用 fake clock + 假 runner 驱动；预检是纯函数，直接给 env 字典。
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

_BENCH_DIR = Path(__file__).resolve().parents[1] / "scripts" / "perf_baseline"
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

import bench_load as bl  # noqa: E402
import bench_schedule as sched  # noqa: E402
from bench_sampler import JsonlLog  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.timing]


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def wall(self) -> float:
        return 1_700_000_000.0 + self.now

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.now += seconds


ISOLATED_ENV: dict[str, str] = {
    "AGENTOS_KERNEL_PORT": "19100",
    "AGENTOS_DB_PATH": "D:/iso/user_root/bench.db",
    "AGENTOS_USER_ROOT": "D:/iso/user_root",
    "HINDSIGHT_PORT": "18420",
    "HINDSIGHT_API_DATABASE_URL": "D:/iso/hindsight/pgdata",
    "HINDSIGHT_DATA_DIR": "D:/iso/hindsight/data",
}


class TestPreflight:
    def test_fully_isolated_env_passes(self) -> None:
        assert bl.preflight(ISOLATED_ENV) == []
        assert (
            bl.preflight(
                {k: v for k, v in ISOLATED_ENV.items() if not k.startswith("HINDSIGHT")}, hindsight_enabled=False
            )
            == []
        )

    @pytest.mark.parametrize(
        "env",
        [
            # 装机默认端口 9101 / 开发默认 9100 都不放行
            {**ISOLATED_ENV, "AGENTOS_KERNEL_PORT": "9101"},
            {**ISOLATED_ENV, "AGENTOS_KERNEL_PORT": "9100"},
            {**ISOLATED_ENV, "AGENTOS_KERNEL_PORT": ""},
            {**ISOLATED_ENV, "AGENTOS_KERNEL_PORT": "abc"},
        ],
    )
    def test_kernel_port_must_be_explicit_and_non_default(self, env: dict[str, str]) -> None:
        problems = bl.preflight(env)
        assert any("AGENTOS_KERNEL_PORT" in p for p in problems)

    @pytest.mark.parametrize(
        "field",
        ["AGENTOS_DB_PATH", "AGENTOS_USER_ROOT"],
    )
    def test_installed_paths_are_rejected(self, field: str) -> None:
        installed = {
            "AGENTOS_DB_PATH": "AGENTOS_DB_PATH",
            "AGENTOS_USER_ROOT": "AGENTOS_USER_ROOT",
        }
        for value in (
            r"C:\Users\x\AppData\Roaming\agentos\agentos_kernel.db",
            "D:/agentos-r297-main/resources/kernel.db",
        ):
            problems = bl.preflight({**ISOLATED_ENV, installed[field]: value})
            assert any(field in p and "装机" in p for p in problems), (field, value)

    def test_missing_db_or_user_root_flagged(self) -> None:
        for key in ("AGENTOS_DB_PATH", "AGENTOS_USER_ROOT"):
            env = {k: v for k, v in ISOLATED_ENV.items() if k != key}
            problems = bl.preflight(env)
            assert any(key in p for p in problems)

    def test_hindsight_vars_required_when_enabled(self) -> None:
        bare = {k: v for k, v in ISOLATED_ENV.items() if not k.startswith("HINDSIGHT")}
        problems = bl.preflight(bare)
        assert len(problems) == 3
        assert all("HINDSIGHT" in p for p in problems)
        # 装机默认 8420 不放行
        problems = bl.preflight(
            {**bare, "HINDSIGHT_PORT": "8420", "HINDSIGHT_API_DATABASE_URL": "d:/x", "HINDSIGHT_DATA_DIR": "d:/y"}
        )
        assert any("HINDSIGHT_PORT" in p and "8420" in p for p in problems)
        # 显式声明不装载 hindsight 相关插件 → 不要求三变量（口径里注明“不含向量模型进程”）
        assert bl.preflight(bare, hindsight_enabled=False) == []


class _SeqChat:
    """假管道 runner：每次调用推进假时钟，可指定哪些轮失败。"""

    def __init__(self, clock: _FakeClock, cost_s: float, fail_runs: set[int] = frozenset()) -> None:
        self.clock = clock
        self.cost_s = cost_s
        self.fail_runs = fail_runs
        self.calls: list[tuple[int, int]] = []

    def __call__(self, slot: int, run_no: int) -> bl.RunOutcome:
        self.calls.append((slot, run_no))
        self.clock.now += self.cost_s
        if run_no in self.fail_runs:
            return bl.RunOutcome(False, self.cost_s * 1000, "上游 509")
        return bl.RunOutcome(True, self.cost_s * 1000, None)


class _SeqQuery:
    def __init__(self, clock: _FakeClock, cost_s: float) -> None:
        self.clock = clock
        self.cost_s = cost_s
        self.calls: list[tuple[int, int]] = []

    def __call__(self, client: int, round_no: int) -> bl.RunOutcome:
        self.calls.append((client, round_no))
        self.clock.now += self.cost_s
        return bl.RunOutcome(True, self.cost_s * 1000, None)


def _events_of(path: Path) -> list[dict[str, Any]]:
    return list(bl.read_events(path))


class TestExecutor:
    def test_single_slot_full_timeline_and_event_shapes(self, tmp_path: Path) -> None:
        clock = _FakeClock()
        with JsonlLog(tmp_path / "events.jsonl") as log:
            chat = _SeqChat(clock, cost_s=20.0)
            executor = bl.LoadExecutor(
                sched.build_plan(
                    sched.find_scenario("S1"),
                    sched.Timing(warmup_s=0.0, measure_s=900.0, pipeline_period_s=60.0, sample_interval_s=1.0),
                ),
                chat=chat,
                query=None,
                log=log,
                clock=clock.monotonic,
                wall=clock.wall,
                sleep=clock.sleep,
            )
            stats = executor.run()
        events = _events_of(tmp_path / "events.jsonl")
        # 900s 周期 60s → 15 班全部执行，无跳过
        assert (stats.chat_issues, stats.chat_skips, stats.chat_errors) == (15, 0, 0)
        assert [e["kind"] for e in events[:4]] == ["chat_issue", "chat_done", "chat_issue", "chat_done"]
        issue = events[0]
        assert set(issue) == {"t", "t_rel", "kind", "slot", "run", "ok", "ms", "error"}
        assert issue["slot"] == 0
        assert issue["run"] == 1
        assert issue["ok"] is True
        done = events[1]
        assert done["ms"] == pytest.approx(20000.0)
        assert done["t_rel"] >= done["t_rel"]  # 同拍字段在位
        assert chat.calls == [(0, n) for n in range(1, 16)]

    def test_slow_runs_skip_grid_points_without_catching_up(self, tmp_path: Path) -> None:
        clock = _FakeClock()
        with JsonlLog(tmp_path / "events.jsonl") as log:
            chat = _SeqChat(clock, cost_s=20.0)
            executor = bl.LoadExecutor(
                sched.build_plan(
                    sched.make_scenario("SX", 1, 0),
                    sched.Timing(warmup_s=0.0, measure_s=900.0, pipeline_period_s=10.0, sample_interval_s=1.0),
                ),
                chat=chat,
                query=None,
                log=log,
                clock=clock.monotonic,
                wall=clock.wall,
                sleep=clock.sleep,
            )
            stats = executor.run()
        events = _events_of(tmp_path / "events.jsonl")
        # 周期 10s、单轮耗时 20s：发车 0/10/.../890；每逢 10s 的栅格点上一轮还在跑 → 隔班跳过
        assert (stats.chat_issues, stats.chat_skips) == (45, 45)
        kinds = [e["kind"] for e in events]
        assert kinds[0] == "chat_issue"
        assert kinds[1] == "chat_done"
        assert kinds[2] == "chat_skip"
        skip = events[2]
        assert skip["ok"] is False
        assert skip["error"] is not None
        assert "在飞" in skip["error"]

    def test_query_clients_and_chat_together(self, tmp_path: Path) -> None:
        clock = _FakeClock()
        with JsonlLog(tmp_path / "events.jsonl") as log:
            chat = _SeqChat(clock, cost_s=1.0, fail_runs={2})
            query = _SeqQuery(clock, cost_s=0.5)
            executor = bl.LoadExecutor(
                sched.build_plan(
                    sched.make_scenario("S4", 1, 1),
                    sched.Timing(
                        warmup_s=0.0,
                        measure_s=900.0,
                        pipeline_period_s=60.0,
                        query_period_s=90.0,
                        sample_interval_s=1.0,
                    ),
                ),
                chat=chat,
                query=query,
                log=log,
                clock=clock.monotonic,
                wall=clock.wall,
                sleep=clock.sleep,
                lag_tolerance_s=2.0,  # 顺序模式下同刻的查询排在管道后，需容住管道 1s 的耗时
            )
            stats = executor.run()
        events = _events_of(tmp_path / "events.jsonl")
        assert stats.chat_issues == 15
        assert stats.query_issues == 10
        assert stats.chat_errors == 1
        assert any(e["kind"] == "chat_done" and e["ok"] is False and e["error"] == "上游 509" for e in events)
        assert all(e["client"] == 0 for e in events if "client" in e)
        assert chat.calls == [(0, n) for n in range(1, 16)]
        assert query.calls == [(0, n) for n in range(1, 11)]

    def test_dry_run_never_calls_runners(self, tmp_path: Path) -> None:
        clock = _FakeClock()
        with JsonlLog(tmp_path / "events.jsonl") as log:
            chat = _SeqChat(clock, cost_s=0.0)
            query = _SeqQuery(clock, cost_s=0.0)
            executor = bl.LoadExecutor(
                sched.build_plan(
                    sched.find_scenario("S4"), sched.Timing(warmup_s=0.0, measure_s=900.0, sample_interval_s=1.0)
                ),
                chat=chat,
                query=query,
                log=log,
                clock=clock.monotonic,
                wall=clock.wall,
                sleep=clock.sleep,
                dry_run=True,
            )
            stats = executor.run()
        assert stats.chat_issues == 15
        assert stats.query_issues == 15
        assert chat.calls == []
        assert query.calls == []
        events = _events_of(tmp_path / "events.jsonl")
        assert all(e["ms"] == 0.0 and e["error"] is None for e in events if e["kind"].endswith("done"))

    def test_dry_run_requires_no_kernel(self) -> None:
        # 干跑的预检只校验场景与计划，不要求任何环境变量
        problems = bl.preflight({}, hindsight_enabled=False, dry_run=True)
        assert problems == []


class TestKernelClient:
    def test_health_and_chat_round_trip(self) -> None:
        received: list[tuple[str, bytes]] = []

        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Length", "15")
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                received.append((self.path, body))
                payload = (
                    json.dumps({"thread_id": "thread-bench-0"}).encode("utf-8")
                    if self.path == "/api/v1/sessions"
                    else json.dumps({"content": "ok", "failed": False}).encode("utf-8")
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        import threading

        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = bl.KernelClient(f"http://127.0.0.1:{server.server_address[1]}", token="t0k")
            assert client.health() is True
            outcome = client.chat(0, 1, "BENCH-P00-R0001 请回复")
            assert outcome.ok is True
            assert outcome.error is None
            assert [p for p, _b in received] == ["/api/v1/sessions", "/api/v1/chat"]
            path, body = received[1]
            payload = json.loads(body)
            assert payload["message"].startswith("BENCH-P00-R0001")
            assert payload["session_id"]
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_health_false_when_refused(self) -> None:
        client = bl.KernelClient("http://127.0.0.1:1", token="t")
        assert client.health() is False


class TestMain:
    def test_dry_run_writes_events_and_stats(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        out = tmp_path / "events.jsonl"
        rc = bl.main(["--scenario", "S1", "--warmup", "0", "--measure", "180", "--dry-run", "--out", str(out)])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["scenario"] == "S1"
        assert payload["chat_issues"] == 3
        assert len(list(bl.read_events(out))) == 6  # 3 发车 + 3 收束

    def test_non_dry_mode_requires_isolated_env(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for key in ISOLATED_ENV:
            monkeypatch.delenv(key, raising=False)
        out = tmp_path / "events.jsonl"
        assert bl.main(["--scenario", "S1", "--out", str(out), "--token", "t0k"]) == 2
        err = capsys.readouterr().err
        assert "[preflight]" in err
        assert "AGENTOS_KERNEL_PORT" in err

    def test_non_dry_mode_requires_token(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for key, value in ISOLATED_ENV.items():
            monkeypatch.setenv(key, value)
        out = tmp_path / "events.jsonl"
        assert bl.main(["--scenario", "S1", "--out", str(out)]) == 2
        assert "--token" in capsys.readouterr().err

    def test_non_dry_mode_health_gate(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for key, value in ISOLATED_ENV.items():
            monkeypatch.setenv(key, value)
        out = tmp_path / "events.jsonl"
        rc = bl.main(["--scenario", "S1", "--out", str(out), "--token", "t0k", "--base-url", "http://127.0.0.1:1"])
        assert rc == 3
        assert "健康闸失败" in capsys.readouterr().err


class _SlowChat:
    """真睡眠的管道 runner：记录并发峰值，供 threaded 模式断言。"""

    def __init__(self, cost_s: float) -> None:
        self.cost_s = cost_s
        self.calls: list[tuple[int, int]] = []
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def __call__(self, slot: int, run_no: int) -> bl.RunOutcome:
        with self._lock:
            self.calls.append((slot, run_no))
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            time.sleep(self.cost_s)
        finally:
            with self._lock:
                self.active -= 1
        return bl.RunOutcome(True, self.cost_s * 1000.0, None)


class TestThreadedExecutor:
    def test_sources_run_concurrently(self, tmp_path: Path) -> None:
        scenario = sched.make_scenario("T2", 2, 0)
        timing = sched.Timing(warmup_s=0.0, measure_s=0.3, pipeline_period_s=0.1)
        chat = _SlowChat(cost_s=0.12)
        with JsonlLog(tmp_path / "events.jsonl") as log:
            stats = bl.LoadExecutor(
                sched.build_plan(scenario, timing),
                chat=chat,
                query=None,
                log=log,
            ).run(threaded=True)
        assert chat.max_active >= 2, "两个管道槽的轮次必须在时间上重叠"
        assert stats.chat_issues == 6
        assert stats.chat_errors == 0
        assert sorted(chat.calls) == [(0, 1), (0, 2), (0, 3), (1, 1), (1, 2), (1, 3)]

    def test_overrun_source_skips_grid_points(self, tmp_path: Path) -> None:
        scenario = sched.make_scenario("T1", 1, 0)
        timing = sched.Timing(warmup_s=0.0, measure_s=0.4, pipeline_period_s=0.1)
        chat = _SlowChat(cost_s=0.3)
        with JsonlLog(tmp_path / "events.jsonl") as log:
            stats = bl.LoadExecutor(
                sched.build_plan(scenario, timing),
                chat=chat,
                query=None,
                log=log,
                lag_tolerance_s=0.05,
            ).run(threaded=True)
        assert stats.chat_issues == 2
        assert stats.chat_skips == 2
        assert stats.chat_errors == 0
        kinds = [e["kind"] for e in _events_of(tmp_path / "events.jsonl")]
        assert kinds.count("chat_skip") == 2

    def test_runner_exception_is_recorded_as_failed_run(self, tmp_path: Path) -> None:
        clock = _FakeClock()

        def boom(slot: int, run_no: int) -> bl.RunOutcome:
            del slot, run_no
            raise RuntimeError("连接被重置")

        with JsonlLog(tmp_path / "events.jsonl") as log:
            stats = bl.LoadExecutor(
                sched.build_plan(sched.find_scenario("S1"), sched.Timing(warmup_s=0.0, measure_s=60.0)),
                chat=boom,
                query=None,
                log=log,
                clock=clock.monotonic,
                wall=clock.wall,
                sleep=clock.sleep,
            ).run()
        assert stats.chat_errors == 1
        assert stats.chat_issues == 1
        done = [e for e in _events_of(tmp_path / "events.jsonl") if e["kind"] == "chat_done"]
        assert done[0]["ok"] is False
        assert "连接被重置" in str(done[0]["error"])


class TestKernelQueryClient:
    def test_fixed_sequence_all_get_with_bearer(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        seen: list[tuple[str, str]] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                seen.append((self.path, self.headers.get("Authorization") or ""))
                payload = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = bl.KernelQueryClient(f"http://127.0.0.1:{server.server_address[1]}", token="t0k")
            outcome = client(0, 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        assert outcome.ok is True
        assert [p for p, _auth in seen] == list(bl.KernelQueryClient.PATHS)
        assert all(auth == "Bearer t0k" for _p, auth in seen)

    def test_non_200_fails_the_round(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = bl.KernelQueryClient(f"http://127.0.0.1:{server.server_address[1]}", token="t")
            outcome = client(0, 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        assert outcome.ok is False
        assert "500" in str(outcome.error)
