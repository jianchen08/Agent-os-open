# @feature: FP-0.2.内核内存治理 同负载基准测量脚手架（确定性上游替身） | @ci: timing
"""bench_llm_stub 行为测试：脚本化决策、定拍回放、SSE 线上形态、请求时间戳日志。

时序全部用 fake clock + fake sleep 驱动；HTTP 面在本进程内起回环服务实测
（不碰任何外部系统）。
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

_BENCH_DIR = Path(__file__).resolve().parents[1] / "scripts" / "perf_baseline"
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

import bench_llm_stub as stub_mod  # noqa: E402
import bench_schedule as sched  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.timing]


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.now += seconds


def user_msg(text: str) -> dict[str, Any]:
    return {"role": "user", "content": text}


def tool_result(call_id: str = "call_stub_0") -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": '[{"name": "a.txt"}]'}


def assistant_tool_call() -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "call_stub_0", "type": "function", "function": {"name": "file_read", "arguments": "{}"}}],
    }


SPEC = sched.WorkloadSpec()


class TestDecision:
    def test_latest_tag_comes_from_last_user_message(self) -> None:
        messages = [
            {"role": "system", "content": "系统提示"},
            user_msg(f"{sched.run_tag(0, 1)} 第一轮"),
            assistant_tool_call(),
            tool_result(),
            user_msg(f"{sched.run_tag(0, 2)} 第二轮"),
        ]
        assert stub_mod.latest_tag(messages) == (0, 2)
        assert stub_mod.latest_tag([{"role": "system", "content": "x"}]) is None

    def test_trailing_tool_results_resets_on_new_user_message(self) -> None:
        assert stub_mod.trailing_tool_results([user_msg("a")]) == 0
        assert stub_mod.trailing_tool_results([user_msg("a"), assistant_tool_call(), tool_result()]) == 1
        assert stub_mod.trailing_tool_results([user_msg("a"), assistant_tool_call(), tool_result(), user_msg("b")]) == 0

    def test_decide_kind_follows_tool_rounds_statelessly(self) -> None:
        first = [user_msg(f"{sched.run_tag(1, 3)} 走起")]
        after_tool = [*first, assistant_tool_call(), tool_result()]
        assert stub_mod.decide_kind(first, SPEC) == "tool"
        assert stub_mod.decide_kind(after_tool, SPEC) == "text"
        # 工具轮数是参数：两轮配置下，一次工具结果之后仍要再调一次工具
        two_rounds = sched.WorkloadSpec(tool_rounds=2)
        assert stub_mod.decide_kind(after_tool, two_rounds) == "tool"
        # 没有用户消息（系统类调用）不调工具，直接收束
        assert stub_mod.decide_kind([{"role": "system", "content": "x"}], SPEC) == "text"


class TestPlan:
    def test_tool_plan_has_call_and_no_text(self) -> None:
        plan = stub_mod.completion_plan("tool", SPEC, 0, 7)
        assert plan.kind == "tool"
        assert plan.tool_call == ("file_read", {"path": ".", "pattern": "r0007*"})
        assert plan.chunks == ()
        assert (plan.ttft_s, plan.interval_s) == (3.0, 1.0)

    def test_text_plan_splits_fixed_text_into_fixed_chunks(self) -> None:
        plan = stub_mod.completion_plan("text", SPEC, 0, 7)
        assert plan.tool_call is None
        assert len(plan.chunks) == SPEC.chunks == 10
        assert "".join(plan.chunks) == SPEC.text(0, 7)
        again = stub_mod.completion_plan("text", SPEC, 0, 7)
        assert again == plan  # 同一轮两次规划一致（固定可复现）
        assert stub_mod.completion_plan("text", SPEC, 0, 8).chunks != plan.chunks

    def test_unplanned_request_gets_bounded_text(self) -> None:
        plan = stub_mod.completion_plan("text", SPEC, None, None)
        assert plan.tool_call is None
        assert "".join(plan.chunks) == stub_mod.UNPLANNED_TEXT


class TestSseFrames:
    @staticmethod
    def _payloads(frames: list[str]) -> list[Any]:
        assert all(frame.startswith("data: ") and frame.endswith("\n\n") for frame in frames)
        assert frames[-1] == "data: [DONE]\n\n"
        return [json.loads(frame[len("data: ") : -2]) for frame in frames[:-1]]

    def test_tool_frames_carry_one_tool_call(self) -> None:
        frames = stub_mod.sse_frames(stub_mod.completion_plan("tool", SPEC, 2, 9), model="bench-model")
        payloads = self._payloads(frames)
        finishes = [c["finish_reason"] for p in payloads for c in p.get("choices", [])]
        assert finishes[-1] == "tool_calls"
        calls = [tc for p in payloads for c in p.get("choices", []) for tc in c["delta"].get("tool_calls", [])]
        assert len(calls) == 1
        assert calls[0]["function"]["name"] == "file_read"
        assert json.loads(calls[0]["function"]["arguments"]) == {"path": ".", "pattern": "r0009*"}
        assert payloads[0]["model"] == "bench-model"
        usage = payloads[-1]["usage"]
        assert usage["prompt_tokens"] > 0
        assert usage["completion_tokens"] > 0

    def test_text_frames_reassemble_content(self) -> None:
        plan = stub_mod.completion_plan("text", SPEC, 2, 9)
        payloads = self._payloads(stub_mod.sse_frames(plan, model="m"))
        content = "".join(c["delta"].get("content") or "" for p in payloads for c in p.get("choices", []))
        assert content == SPEC.text(2, 9)
        finishes = [c["finish_reason"] for p in payloads for c in p.get("choices", [])]
        assert finishes[-1] == "stop"


class TestPlay:
    def test_text_play_timing_is_first_packet_plus_chunk_cadence(self) -> None:
        clock = _FakeClock()
        written: list[str] = []
        timing = stub_mod.play(
            stub_mod.completion_plan("text", SPEC, 0, 1),
            written.append,
            clock=clock.time,
            sleeper=clock.sleep,
            t_recv=clock.now,
            model="m",
        )
        # 10 片：首片在首包延迟处，其后每 1 s 一片，收尾帧紧随末片
        assert timing.t_first - timing.t_recv == pytest.approx(SPEC.ttft_ms / 1000)
        assert timing.t_done - timing.t_recv == pytest.approx(SPEC.call_ms / 1000)
        assert written[-1] == "data: [DONE]\n\n"
        assert len(written) == 10 + 3  # 10 片正文 + finish + usage + DONE

    def test_tool_play_timing_is_first_packet_only(self) -> None:
        clock = _FakeClock()
        timing = stub_mod.play(
            stub_mod.completion_plan("tool", SPEC, 0, 1),
            lambda _frame: None,
            clock=clock.time,
            sleeper=clock.sleep,
            t_recv=clock.now,
            model="m",
        )
        assert timing.t_done == timing.t_first
        assert timing.t_first - timing.t_recv == pytest.approx(3.0)

    def test_play_emits_no_frames_before_first_packet(self) -> None:
        clock = _FakeClock()
        seen: list[float] = []

        def write(frame: str) -> None:
            seen.append(clock.now)

        stub_mod.play(
            stub_mod.completion_plan("text", SPEC, 0, 1),
            write,
            clock=clock.time,
            sleeper=clock.sleep,
            t_recv=clock.now,
            model="m",
        )
        assert min(seen) == pytest.approx(1_003.0)  # 首包延迟 3 s 之前不出帧


def _post(url: str, payload: dict[str, Any]) -> tuple[int, str]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 —— 仅回环地址
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def _sse_content(body: str) -> str:
    """把 SSE 应答里的正文增量拼回整段（usage 块 choices 为空，跳过）。"""
    out: list[str] = []
    for line in body.split("\n\n"):
        if not line.startswith("data: {"):
            continue
        choices = json.loads(line[len("data: ") :]).get("choices") or []
        if choices:
            out.append(str(choices[0]["delta"].get("content") or ""))
    return "".join(out)


class TestHttpFace:
    @pytest.fixture
    def stub(self) -> tuple[stub_mod.BenchLlmStub, list[dict[str, Any]], _FakeClock]:
        clock = _FakeClock()
        records: list[dict[str, Any]] = []
        server = stub_mod.BenchLlmStub(SPEC, clock=clock.time, sleeper=clock.sleep, log=records.append)
        server.start()
        yield server, records, clock
        server.stop()

    def test_stream_request_round_trip_and_log(
        self, stub: tuple[stub_mod.BenchLlmStub, list[dict[str, Any]], _FakeClock]
    ) -> None:
        server, records, _clock = stub
        tag = sched.run_tag(0, 7)
        status, body = _post(
            f"{server.api_base}/chat/completions",
            {
                "model": "bench-llm",
                "stream": True,
                "messages": [{"role": "system", "content": "s"}, user_msg(f"{tag} 开始")],
            },
        )
        assert status == 200
        assert "file_read" in body
        assert body.rstrip().endswith("data: [DONE]")
        assert len(records) == 1
        rec = records[0]
        assert (rec["slot"], rec["run"], rec["kind"]) == (0, 7, "tool")
        assert rec["t_done"] == rec["t_first"]  # 工具轮没有正文分片
        assert rec["t_first"] - rec["t_recv"] == pytest.approx(3.0)
        assert rec["prompt_chars"] > 0

        # 同一轮的工具结果回来之后 → 固定应答正文
        status, body = _post(
            f"{server.api_base}/chat/completions",
            {
                "model": "bench-llm",
                "stream": True,
                "messages": [
                    user_msg(f"{tag} 开始"),
                    assistant_tool_call(),
                    tool_result(),
                ],
            },
        )
        assert status == 200
        assert _sse_content(body) == SPEC.text(0, 7)
        assert records[1]["kind"] == "text"
        assert records[1]["t_done"] - records[1]["t_recv"] == pytest.approx(SPEC.call_ms / 1000)

    def test_unplanned_request_is_answered_and_counted(
        self, stub: tuple[stub_mod.BenchLlmStub, list[dict[str, Any]], _FakeClock]
    ) -> None:
        server, records, _clock = stub
        status, body = _post(
            f"{server.api_base}/chat/completions",
            {"model": "bench-llm", "stream": True, "messages": [user_msg("后台摘要任务，没有标记")]},
        )
        assert status == 200
        assert "file_read" not in body
        assert _sse_content(body) == stub_mod.UNPLANNED_TEXT
        assert records[-1]["slot"] is None
        assert server.unplanned_requests == 1

    def test_non_stream_embeddings_health_and_404(
        self, stub: tuple[stub_mod.BenchLlmStub, list[dict[str, Any]], _FakeClock]
    ) -> None:
        server, records, _clock = stub
        status, body = _post(
            f"{server.api_base}/chat/completions",
            {"model": "bench-llm", "stream": False, "messages": [user_msg(f"{sched.run_tag(1, 2)} 开始")]},
        )
        payload = json.loads(body)
        assert status == 200
        assert payload["choices"][0]["finish_reason"] == "tool_calls"
        assert payload["usage"]["total_tokens"] > 0
        status, body = _post(f"{server.api_base}/embeddings", {"model": "stub-embedding", "input": ["a", "b"]})
        emb = json.loads(body)
        assert status == 200
        assert [d["index"] for d in emb["data"]] == [0, 1]
        assert len(emb["data"][0]["embedding"]) == stub_mod.EMBEDDING_DIM
        with urllib.request.urlopen(f"{server.base_url}/health", timeout=10) as resp:  # noqa: S310 —— 仅回环地址
            assert resp.status == 200
        status, _body = _post(f"{server.base_url}/v1/nothing", {})
        assert status == 404
        # embeddings 不进 LLM 请求日志（它不是 LLM 调用）
        assert len(records) == 1


class TestLifecycle:
    def test_start_twice_and_stop_twice(self) -> None:
        clock = _FakeClock()
        server = stub_mod.BenchLlmStub(SPEC, clock=clock.time, sleeper=clock.sleep)
        server.start()
        api_base = server.api_base
        assert api_base.startswith("http://127.0.0.1:")
        assert api_base.endswith("/v1")
        with pytest.raises(RuntimeError, match="已启动"):
            server.start()
        server.stop()
        server.stop()  # 幂等
        with pytest.raises(RuntimeError, match="未启动"):
            _ = server.api_base

    def test_port_and_urls_are_consistent(self) -> None:
        clock = _FakeClock()
        server = stub_mod.BenchLlmStub(SPEC, port=0, clock=clock.time, sleeper=clock.sleep)
        server.start()
        try:
            assert server.port > 0
            assert server.base_url == f"http://127.0.0.1:{server.port}"
            assert server.api_base == server.base_url + "/v1"
        finally:
            server.stop()


class TestMain:
    def test_main_starts_and_stops_on_interrupt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def fake_sleep(_seconds: float) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(stub_mod.time, "sleep", fake_sleep)
        log_path = tmp_path / "stub.jsonl"
        rc = stub_mod.main(["--port", "0", "--log", str(log_path)])
        assert rc == 0
        assert capsys.readouterr().out.strip().startswith("http://127.0.0.1:")
