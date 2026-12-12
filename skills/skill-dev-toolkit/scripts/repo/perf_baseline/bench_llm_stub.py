#!/usr/bin/env python3
# @feature: FP-0.2.内核内存治理 同负载基准测量脚手架（确定性上游替身） | @ci: scripts-lint
"""同负载基准：确定性 LLM 上游替身（OpenAI 兼容，标准库实现，零外呼）。

设计真值 = docs/working/perf_20261209/基准场景与测量规程.md。真实供应商的响应
时延和输出不可复现，标准场景的 LLM 调用全部打到本替身：

- POST /v1/chat/completions（SSE 流式 + 非流式）、POST /v1/embeddings（固定向量，
  杜绝真实 embedding 外呼）、GET /health。
- 决策无状态：看最后一条用户消息里的轮次标记认出是哪个槽的第几轮；数它之后
  已有几个工具结果，不足 tool_rounds 就回一次工具调用，够了回固定正文。
  脚本不靠计数器对位，某轮多调或少调一次也不会错位。
- 时延是固定常量：首包延迟 ttft_ms，之后每片正文隔 chunk_interval_ms，末片之后
  再隔一个间隔出收尾帧；工具轮没有正文分片，全部帧在首包延迟处一次写出。
- 每次请求记一行时间戳（收到 / 首帧 / 完成），出报告时据此拆「发出前我方开销」
  与「轮间间隔」。没有轮次标记的请求（后台摘要、触发器等计划外调用）回一句
  有界正文并计数——计划外调用数是场景有效性的判据之一。

与 tests/e2e_02/stub_llm_server.py 同一线上协议形态。差异有三处，e2e 桩没有、也
不宜改测试夹具：固定首包延迟与分片节奏、请求时间戳日志、无状态决策。
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

from bench_schedule import WorkloadSpec, parse_run_tag

_COMPLETIONS_PATHS = frozenset({"/v1/chat/completions", "/chat/completions"})
_EMBEDDINGS_PATHS = frozenset({"/v1/embeddings", "/embeddings"})

#: 固定向量维数（配置里 stub-embedding 的 dimension 须与之一致）。
EMBEDDING_DIM = 8

#: 计划外请求（没有轮次标记）的应答：不调工具，一轮收束。
UNPLANNED_TEXT = "BENCH 未脚本化请求：本轮没有基准标记，请直接结束。"

#: usage 取非零常量即可（全 0 会被 llm_usage 指纹防呆判成假跑）。
_USAGE_PROMPT_TOKENS = 120
_USAGE_COMPLETION_TOKENS = 40


def latest_tag(messages: list[dict[str, Any]]) -> tuple[int, int] | None:
    """最后一条用户消息里的轮次标记（槽号, 轮号）；没有用户消息或没有标记返回 None。"""
    for message in reversed(messages):
        if message.get("role") == "user":
            return parse_run_tag(str(message.get("content") or ""))
    return None


def trailing_tool_results(messages: list[dict[str, Any]]) -> int:
    """最后一条用户消息之后已有的工具结果个数。"""
    count = 0
    for message in reversed(messages):
        role = message.get("role")
        if role == "user":
            break
        if role == "tool":
            count += 1
    return count


def decide_kind(messages: list[dict[str, Any]], spec: WorkloadSpec) -> str:
    """这一轮回工具调用（tool）还是最终正文（text）。没有用户消息的调用一律收束。"""
    has_user = any(message.get("role") == "user" for message in messages)
    if has_user and trailing_tool_results(messages) < spec.tool_rounds:
        return "tool"
    return "text"


@dataclass(frozen=True)
class StreamPlan:
    """一次调用的回放计划：工具调用或正文分片，外加定拍常量。"""

    kind: str
    tool_call: tuple[str, dict[str, str]] | None
    chunks: tuple[str, ...]
    ttft_s: float
    interval_s: float


def split_text(text: str, parts: int) -> tuple[str, ...]:
    """把固定正文等分成至多 parts 片（按字符）。"""
    if parts <= 1 or len(text) <= 1:
        return (text,)
    size = -(-len(text) // parts)
    return tuple(text[i : i + size] for i in range(0, len(text), size))[:parts]


def completion_plan(kind: str, spec: WorkloadSpec, slot: int | None, run_no: int | None) -> StreamPlan:
    if kind == "tool" and slot is not None and run_no is not None:
        return StreamPlan(
            "tool", (spec.tool_name, spec.tool_args(run_no)), (), spec.ttft_ms / 1000, spec.chunk_interval_ms / 1000
        )
    text = UNPLANNED_TEXT if slot is None or run_no is None else spec.text(slot, run_no)
    return StreamPlan("text", None, split_text(text, spec.chunks), spec.ttft_ms / 1000, spec.chunk_interval_ms / 1000)


def _usage() -> dict[str, int]:
    return {
        "prompt_tokens": _USAGE_PROMPT_TOKENS,
        "completion_tokens": _USAGE_COMPLETION_TOKENS,
        "total_tokens": _USAGE_PROMPT_TOKENS + _USAGE_COMPLETION_TOKENS,
    }


def _chunk(model: str, delta: dict[str, Any], finish: str | None = None) -> str:
    payload = {
        "id": "chatcmpl-bench",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def sse_body(plan: StreamPlan, model: str = "bench-model") -> list[str]:
    """正文帧（不含 usage 块与 [DONE]）。"""
    frames: list[str] = []
    if plan.tool_call is not None:
        name, args = plan.tool_call
        frames.append(_chunk(model, {"role": "assistant", "content": ""}))
        frames.append(
            _chunk(
                model,
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_bench_0",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                        }
                    ]
                },
            )
        )
        frames.append(_chunk(model, {}, "tool_calls"))
    else:
        frames.append(_chunk(model, {"role": "assistant", "content": plan.chunks[0]}))
        for piece in plan.chunks[1:]:
            frames.append(_chunk(model, {"content": piece}))
        frames.append(_chunk(model, {}, "stop"))
    return frames


def sse_frames(plan: StreamPlan, model: str = "bench-model") -> list[str]:
    """完整帧序列：正文帧 → usage 块 → [DONE]。"""
    usage = {
        "id": "chatcmpl-bench",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": model,
        "choices": [],
        "usage": _usage(),
    }
    return [*sse_body(plan, model), f"data: {json.dumps(usage, ensure_ascii=False)}\n\n", "data: [DONE]\n\n"]


def completion_json(plan: StreamPlan, model: str = "bench-model") -> dict[str, Any]:
    """非流式 chat.completion 载荷（同一计划的整份应答）。"""
    if plan.tool_call is not None:
        name, args = plan.tool_call
        message: dict[str, Any] = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_bench_0",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                }
            ],
        }
        finish = "tool_calls"
    else:
        message = {"role": "assistant", "content": "".join(plan.chunks)}
        finish = "stop"
    return {
        "id": "chatcmpl-bench",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": _usage(),
    }


@dataclass(frozen=True)
class PlayTiming:
    t_recv: float
    t_first: float
    t_done: float


def play(
    plan: StreamPlan,
    write: Callable[[str], None],
    *,
    clock: Callable[[], float],
    sleeper: Callable[[float], None],
    t_recv: float,
    model: str = "bench-model",
) -> PlayTiming:
    """按计划定拍回放一帧序列，返回三个时间戳。

    有正文分片时：首帧在首包延迟处，其后每帧隔一个节奏间隔（末片之后那一帧是
    收尾），所以一次调用的桩内总时长 = 首包延迟 + 分片数 × 间隔。无正文分片
    （工具轮）时全部帧在首包延迟处一次写出。
    """
    body = sse_body(plan, model)
    sleeper(plan.ttft_s)
    t_first = clock()
    if plan.chunks:
        for index, frame in enumerate(body):
            if index > 0:
                sleeper(plan.interval_s)
            write(frame)
    else:
        for frame in body:
            write(frame)
    usage, done = sse_frames(plan, model)[-2:]
    write(usage)
    write(done)
    return PlayTiming(t_recv, t_first, clock())


class _StubServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], stub: BenchLlmStub) -> None:
        super().__init__(address, _Handler)
        self.stub = stub


class BenchLlmStub:
    """确定性上游：起在本机回环地址，按 WorkloadSpec 回放。时钟与睡眠可注入。"""

    def __init__(
        self,
        spec: WorkloadSpec,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], None] = time.sleep,
        log: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.spec = spec
        self.clock = clock
        self.sleeper = sleeper
        self._host = host
        self._port = port
        self._log = log
        self._server: _StubServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._requests = 0
        self._unplanned = 0

    def start(self) -> str:
        if self._server is not None:
            raise RuntimeError("上游替身已启动")
        self._server = _StubServer((self._host, self._port), self)
        self._thread = threading.Thread(target=self._server.serve_forever, name="bench-llm-stub", daemon=True)
        self._thread.start()
        return self.api_base

    def stop(self) -> None:
        server, self._server = self._server, None
        thread, self._thread = self._thread, None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("上游替身未启动")
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self._host}:{self.port}"

    @property
    def api_base(self) -> str:
        """llm.yaml 里 provider api_base 的取值（OpenAI 兼容根路径）。"""
        return f"{self.base_url}/v1"

    @property
    def requests_total(self) -> int:
        with self._lock:
            return self._requests

    @property
    def unplanned_requests(self) -> int:
        with self._lock:
            return self._unplanned

    def _record(self, record: dict[str, Any]) -> None:
        with self._lock:
            self._requests += 1
            if record["slot"] is None:
                self._unplanned += 1
        if self._log is not None:
            self._log(record)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return  # 访问日志静默——观测经请求时间戳日志承载

    def do_GET(self) -> None:  # noqa: N802
        if self.path in ("/health", "/v1/health"):
            self._send_json({"status": "ok"})
            return
        self._send_json({"error": f"not found: {self.path}"}, status=404)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {}
        body = parsed if isinstance(parsed, dict) else {}
        stub = cast(_StubServer, self.server).stub
        if self.path in _COMPLETIONS_PATHS:
            self._completions(stub, body, len(raw))
        elif self.path in _EMBEDDINGS_PATHS:
            self._embeddings(body)
        else:
            self._send_json({"error": f"not found: {self.path}"}, status=404)

    def _completions(self, stub: BenchLlmStub, body: dict[str, Any], prompt_chars: int) -> None:
        t_recv = stub.clock()
        raw_messages = body.get("messages")
        messages = [m for m in raw_messages if isinstance(m, dict)] if isinstance(raw_messages, list) else []
        tag = latest_tag(messages)
        slot, run = tag if tag is not None else (None, None)
        kind = decide_kind(messages, stub.spec) if tag is not None else "text"
        plan = completion_plan(kind, stub.spec, slot, run)
        model = str(body.get("model") or "bench-model")
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            timing = play(plan, self._write_raw, clock=stub.clock, sleeper=stub.sleeper, t_recv=t_recv, model=model)
            self.close_connection = True
        else:
            timing = play(plan, lambda _frame: None, clock=stub.clock, sleeper=stub.sleeper, t_recv=t_recv, model=model)
            self._send_json(completion_json(plan, model))
        stub._record(
            {
                "t_recv": timing.t_recv,
                "t_first": timing.t_first,
                "t_done": timing.t_done,
                "kind": kind,
                "slot": slot,
                "run": run,
                "stream": bool(body.get("stream")),
                "prompt_chars": prompt_chars,
                "messages": len(messages),
            }
        )

    def _embeddings(self, body: dict[str, Any]) -> None:
        inputs = body.get("input") or []
        items = inputs if isinstance(inputs, list) else [inputs]
        self._send_json(
            {
                "object": "list",
                "model": str(body.get("model") or "stub-embedding"),
                "data": [
                    {"object": "embedding", "index": i, "embedding": [0.1] * EMBEDDING_DIM} for i in range(len(items))
                ],
                "usage": {"prompt_tokens": 8, "total_tokens": 8},
            }
        )

    def _write_raw(self, frame: str) -> None:
        self.wfile.write(frame.encode("utf-8"))
        self.wfile.flush()

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main(argv: list[str] | None = None) -> int:
    """CLI：起替身服务直到 Ctrl+C；api_base 打到标准输出（供启动脚本捕获）。"""
    import argparse
    from pathlib import Path as _Path

    from bench_sampler import JsonlLog

    parser = argparse.ArgumentParser(description="确定性 LLM 上游替身")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0, help="默认 0 = 取空闲端口")
    parser.add_argument("--log", type=_Path, default=None, help="请求时间戳 JSONL（缺省不落盘）")
    args = parser.parse_args(argv)
    log = JsonlLog(args.log) if args.log is not None else None
    server = BenchLlmStub(WorkloadSpec(), host=args.host, port=args.port, log=(log.append if log else None))
    api_base = server.start()
    print(api_base, flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
        if log is not None:
            log.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
