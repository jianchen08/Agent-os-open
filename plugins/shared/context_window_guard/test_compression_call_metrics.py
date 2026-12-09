# @feature: FP-0.2.〇 管道引擎（压缩优化） | @vision: V3 可嵌入 | @ci: python-coverage
"""压缩调用用量观测（2026-11-24）。

背景：压缩 LLM 调用由守卫自己发起（不经 llm_core），其 usage（输入/缓存命中/
输出 token）被丢弃，只取正文；内核日志、管道 traces、网关流水均无记录。
装机 2026-11-24（管道 7fb38fe89e82）排查「压缩首字节 30s 是否因为前缀缓存
未命中」时，这一项完全无据可查——同模型当天另有两次调用缓存命中 99% 而首字节
同为 30s，首字节耗时不构成命中与否的证据。

契约：
1. 生产调用函数返回的响应文本携带本次用量与耗时（usage 归一为
   input_tokens/cached_tokens/output_tokens/total_tokens，与管道 llm_usage
   同词表）；测试桩返回裸 str 同样合法（无用量即不记）；
2. 压缩器每次调用把用量记入 INFO 日志并保留最近一次用量；压缩服务按批次
   收集用量清单；
3. 压缩终态留痕（state ``context.compression``）携带 ``llm_calls`` 用量清单，
   管道状态/库查询可直接读到。
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

_SHARED_DIR = str(_PLUGIN_DIR.parents[0])  # plugins/shared/
if _SHARED_DIR not in sys.path:
    sys.path.insert(0, _SHARED_DIR)


def _load_plugin_module() -> Any:
    mod_name = "context_window_guard_call_metrics_test"
    spec = importlib.util.spec_from_file_location(mod_name, _PLUGIN_DIR / "plugin.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


_WIRE_USAGE = {
    "prompt_tokens": 500000,
    "completion_tokens": 6000,
    "total_tokens": 506000,
    "cached_tokens": 4000,
}
_METRICS = {
    "input_tokens": 500000,
    "cached_tokens": 4000,
    "output_tokens": 6000,
    "total_tokens": 506000,
}


def _valid_compress_json() -> str:
    return """<l1>
{"session_title": "t", "workflow": "w", "errors_and_corrections": null, "decisions": null, "key_results": null}
</l1>
<l2>
{"intent": "i", "process": "p", "results": "r"}
</l2>
<keywords>
["k"]
</keywords>
<state_snapshot>
{"current_state": "s", "pending": "n"}
</state_snapshot>
<memory_items>
{"user_profile_updates": "P", "project_knowledge_updates": "D", "experience_updates": null}
</memory_items>"""


def _service(mod: Any, response_factory: Any) -> Any:
    class _Backend:
        async def add(self, **kwargs: Any) -> str:
            return "mem-x"

        async def search(self, **kwargs: Any) -> list[dict[str, Any]]:
            return []

    async def fake_llm(payload: Any) -> Any:
        return response_factory()

    svc = mod.CompressionService(backend=_Backend(), llm_call_fn=fake_llm)
    svc.setup(pipeline_id="pipe-metrics", session_id="sess-metrics")
    return svc


def _two_batch_history() -> list[dict[str, Any]]:
    """4 条各约 200 token（seq 1-4）；recent 预算 300 留 m4，old=[m1,m2,m3]；
    context_window=800 → 批预算 400 → 两批：b0=[m1]，b1=[m2,m3]。"""
    roles = ["user", "assistant", "user", "assistant"]
    return [{"role": roles[i], "content": "A" * 400, "seq": i + 1} for i in range(4)]


class TestCallFnExposesUsage:
    def _call_fn(self, mod: Any, data: dict[str, Any]) -> Any:
        caller = AsyncMock(return_value={"success": True, "data": data})
        return _build(mod, caller)

    async def test_response_text_carries_normalized_usage_and_elapsed(self) -> None:
        mod = _load_plugin_module()
        call_fn = self._call_fn(mod, {"text": "摘要", "usage": dict(_WIRE_USAGE), "partial": None})

        response = await call_fn([{"role": "user", "content": "x"}])

        assert isinstance(response, str)
        assert response == "摘要"
        assert response.usage == _METRICS
        assert response.elapsed_s >= 0.0

    async def test_missing_usage_yields_empty_usage(self) -> None:
        """上游未回 usage（降级形态）：用量为空字典，文本照常返回。"""
        mod = _load_plugin_module()
        call_fn = self._call_fn(mod, {"text": "摘要", "partial": None})

        response = await call_fn([{"role": "user", "content": "x"}])

        assert response == "摘要"
        assert response.usage == {}

    @pytest.mark.parametrize(
        "usage",
        [{}, {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cached_tokens": 0}, None],
        ids=["empty-dict", "all-zero", "missing"],
    )
    async def test_zero_usage_is_not_reported_as_zero_cache_hit(self, usage: Any) -> None:
        """有区分度输入：空 usage / 全零 / 缺键 → 用量为空（不得读成命中 0%）。"""
        mod = _load_plugin_module()
        caller = AsyncMock(return_value={"success": True, "data": {"text": "摘要", "usage": usage}})
        call_fn = _build(mod, caller)

        response = await call_fn([{"role": "user", "content": "x"}])

        assert response.usage == {}

    def test_payload_still_sent_as_is(self) -> None:
        """观测面不改调用形态：wire 仍是 {model, messages}（调用方覆盖参数透传）。"""
        mod = _load_plugin_module()
        caller = AsyncMock(return_value={"success": True, "data": {"text": "ok"}})
        messages = [{"role": "user", "content": "x"}]

        async def go() -> None:
            await _build(mod, caller, extra={"reasoning_effort": "low"})(messages)

        _run(go())
        assert caller.await_args is not None
        params = caller.await_args.args[1]
        assert params["args"] == {
            "model": "model-x",
            "messages": messages,
            "reasoning_effort": "low",
        }


class TestCompressorRecordsUsage:
    def test_usage_logged_and_kept_on_compressor(self, caplog: Any) -> None:
        mod = _load_plugin_module()
        response = mod.CompressResponse(_valid_compress_json(), usage=_METRICS, elapsed_s=93.0)

        async def fake_llm(payload: Any) -> Any:
            return response

        compressor = mod.ContextCompressor(llm_call_fn=fake_llm)
        with caplog.at_level(logging.INFO, logger=mod.logger.name):
            result = _run(compressor.compress_all([{"role": "user", "content": "x"}]))

        assert result is not None
        metrics = compressor.last_call_metrics
        assert metrics == {**_METRICS, "elapsed_s": 93.0}
        line = next(r.getMessage() for r in caplog.records if "压缩调用用量" in r.getMessage())
        assert "input=500000" in line
        assert "cached=4000" in line
        assert "output=6000" in line
        assert "hit=0.8%" in line, "命中率 = cached/input"

    def test_full_cache_hit_is_distinguishable(self, caplog: Any) -> None:
        """有区分度输入：命中 99.5% 与上例 0.8% 在日志里可辨。"""
        mod = _load_plugin_module()
        response = mod.CompressResponse(
            _valid_compress_json(),
            usage={**_METRICS, "cached_tokens": 497500},
            elapsed_s=5.0,
        )

        async def fake_llm(payload: Any) -> Any:
            return response

        with caplog.at_level(logging.INFO, logger=mod.logger.name):
            _run(mod.ContextCompressor(llm_call_fn=fake_llm).compress_all([{"role": "user", "content": "x"}]))

        line = next(r.getMessage() for r in caplog.records if "压缩调用用量" in r.getMessage())
        assert "hit=99.5%" in line

    def test_plain_str_response_records_nothing(self, caplog: Any) -> None:
        """对照：裸 str 响应（测试桩/旧调用方）无用量可记——不记日志、不抛。"""
        mod = _load_plugin_module()

        async def fake_llm(payload: Any) -> str:
            return _valid_compress_json()

        compressor = mod.ContextCompressor(llm_call_fn=fake_llm)
        with caplog.at_level(logging.INFO, logger=mod.logger.name):
            result = _run(compressor.compress_all([{"role": "user", "content": "x"}]))

        assert result is not None
        assert compressor.last_call_metrics is None
        assert not any("压缩调用用量" in r.getMessage() for r in caplog.records)


class TestServiceCollectsUsagePerBatch:
    def test_one_entry_per_batch_in_call_order(self) -> None:
        mod = _load_plugin_module()
        calls = {"n": 0}

        def factory() -> Any:
            calls["n"] += 1
            return mod.CompressResponse(
                _valid_compress_json(), usage={**_METRICS, "input_tokens": 1000 + calls["n"]}, elapsed_s=1.5
            )

        svc = _service(mod, factory)
        result = _run(
            mod.CompressionService._do_compress_round(svc, _two_batch_history(), 800, {"recent": 300})
        )

        assert result is not None
        assert [m["input_tokens"] for m in svc.last_llm_calls] == [1001, 1002]
        assert svc.last_llm_calls[0]["elapsed_s"] == 1.5

    def test_reset_per_compress_messages_call(self) -> None:
        """每次 compress_messages 重置清单，不跨次累加。"""
        mod = _load_plugin_module()
        svc = _service(mod, lambda: mod.CompressResponse(_valid_compress_json(), usage=_METRICS, elapsed_s=1.0))
        svc._last_llm_calls = [{"stale": True}]

        _run(svc.compress_messages(_two_batch_history(), 800, 0.5))

        assert svc.last_llm_calls == [{**_METRICS, "elapsed_s": 1.0}] * 2, "两批两次调用，上次的残留不带入"

    def test_no_llm_call_leaves_empty_list(self) -> None:
        mod = _load_plugin_module()

        class _NeverLlm:
            async def __call__(self, payload: Any) -> str:
                raise AssertionError("无消息不应调用 LLM")

        svc = mod.CompressionService(llm_call_fn=_NeverLlm())
        _run(svc.compress_messages([], 800, 0.5))
        assert svc.last_llm_calls == []


class TestCompressionStatusPayload:
    def test_payload_carries_llm_calls(self) -> None:
        mod = _load_plugin_module()
        entry = {**_METRICS, "elapsed_s": 93.0}

        payload = mod._compression_status_payload("applied", llm_calls=[entry])

        assert payload["status"] == "applied"
        assert payload["llm_calls"] == [entry]

    def test_payload_defaults_to_empty_list(self) -> None:
        mod = _load_plugin_module()

        assert mod._compression_status_payload("failed")["llm_calls"] == []

    def test_execute_writes_service_usage_into_state(self) -> None:
        """压缩成功终态留痕带上压缩调用的用量（管道状态可查）。"""
        mod = _load_plugin_module()
        mod._memory_backend = None
        mod._capability_caller = None
        entry = {**_METRICS, "elapsed_s": 30.0}
        service = MagicMock()
        service.setup = MagicMock()
        service._last_block_msgs = [
            {"role": "system", "name": "compressed", "seq": 1, "content": "<compressed/>"}
        ]
        service._last_deleted_seqs = []
        service._last_freeze_ops = []
        service.last_llm_calls = [entry]
        service.compress_messages = AsyncMock(return_value=service._last_block_msgs)
        state = {
            "pipeline_id": "pipe-usage",
            "context_window": 128_000,
            # llm_usage 80k + 消息增量 → 越过 0.5×128k 触发线
            "llm_usage": {"input_tokens": 80_000},
            "messages": [
                {"role": "user", "content": f"msg {i} " + "x" * 4000, "seq": i}
                for i in range(1, 16)
            ],
        }
        ctx = mod._make_minimal_ctx(state=state, pipeline_id="pipe-usage")
        ctx._services["context_service"] = service
        mod.set_frontend_emit(None)

        result = _run(mod.ContextWindowGuardPlugin({"trigger_ratio": 0.5}).execute(ctx))

        assert result.state_updates["context.compression"]["llm_calls"] == [entry]


def _build(mod: Any, caller: AsyncMock, extra: dict[str, Any] | None = None) -> Any:
    return mod._build_compress_llm_call_fn(caller, model_id="model-x", extra_params=extra)
