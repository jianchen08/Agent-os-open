# @feature: FP-0.2.〇 管道引擎（压缩优化） | @vision: V3 可嵌入 | @ci: pytest-plugins
"""压缩 fork 与执行请求的历史前缀对齐（2026-11-24）。

fork 压缩的设计前提（ADR 2026-08-14-compression-fork-queue）：压缩请求 =
执行请求的真前缀，同模型时命中供应商前缀缓存。执行请求发往模型前会经出站
历史投影（``_libs.outbound_history.project_outbound_history``：裁掉已被取代/
已被消费的系统通知、剔除引擎合成的失败终态消息）；fork 曾直接用持久层原始
消息——装机 2026-11-24（管道 7fb38fe89e82）被压缩批次第 17 条即是一条已消费
通知，fork 自那里起与前缀分叉，其后约 97% 内容命不中缓存。

契约：
1. fork 送进压缩模型的批次 = 出站投影后的批次（已被消费/取代的通知、合成
   失败消息不进压缩输入）；
2. 投影只影响压缩模型的读入面——被压区间（删除 ops / 段冻结成员）仍是完整
   批次：陈旧通知随批次一起退出上下文；
3. 投影决策按完整历史算（「已消费」取决于通知之后是否有工具调用），不因
   recent 切分而失真。
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

_SHARED_DIR = str(_PLUGIN_DIR.parents[0])  # plugins/shared/
if _SHARED_DIR not in sys.path:
    sys.path.insert(0, _SHARED_DIR)


def _load_plugin_module() -> Any:
    mod_name = "context_window_guard_fork_parity_test"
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


def _notify(task_id: str, text: str, seq: int) -> dict[str, Any]:
    return {"role": "user", "content": f"[系统通知] 子任务 'x' (ID: {task_id}) {text}", "seq": seq}


def _tool_call(seq: int, call_id: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": call_id, "function": {"name": "bash", "arguments": "{}"}}],
        "seq": seq,
    }


class _RecordingBackend:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def add(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return f"mem-{len(self.calls)}"

    async def search(self, **kwargs: Any) -> list[dict[str, Any]]:
        return []


def _fork_contents(fork: list[dict[str, Any]]) -> list[Any]:
    """fork 读入面的内容序列（末尾的压缩指令除外）。"""
    return [m.get("content") for m in fork[:-1]]


class TestForkReadsProjectedBatch:
    def _round(self, mod: Any, history: list[dict[str, Any]]) -> tuple[Any, list[list[dict[str, Any]]]]:
        """跑一轮压缩，返回 (压缩结果, 压缩模型各次读入的 fork 消息列表)。

        尾消息统一 398 字符（字符数//2 ≈ 199 token），配合 recent 预算 200：
        再往前一条即超预算 → old 段恰好 = 尾消息之前的全部消息。
        """
        seen: list[list[dict[str, Any]]] = []

        async def fake_llm(payload: list) -> str:
            seen.append(payload)
            return _valid_compress_json()

        svc = mod.CompressionService(backend=_RecordingBackend(), llm_call_fn=fake_llm)
        svc.setup(pipeline_id="pipe-parity", session_id="sess-parity")
        result = _run(mod.CompressionService._do_compress_round(svc, history, 800, {"recent": 200}))
        return result, seen

    def test_consumed_notification_and_synthetic_message_are_not_fed_to_compress_llm(self) -> None:
        """已被消费的通知 + 合成失败消息不进 fork；普通消息与工具配对原样保留。"""
        mod = _load_plugin_module()
        history = [
            {"role": "user", "content": "做 X " + "甲" * 180, "seq": 1},
            _notify("t1", "失败", 2),
            _tool_call(3, "c1"),
            {"role": "tool", "tool_call_id": "c1", "content": "结果 " + "乙" * 180, "seq": 4},
            {"role": "assistant", "content": "供应商限流", "synthetic": True, "seq": 5},
            {"role": "user", "content": "recent " + "丁" * 391, "seq": 6},
        ]

        result, seen = self._round(mod, history)

        assert result is not None, "批次有可压内容，压缩须成功"
        assert len(seen) == 1, "一批一次压缩调用"
        # fork 副本已剥离 seq 等内部字段，按内容比对（夹具内容互不相同）
        assert _fork_contents(seen[0]) == [history[0]["content"], history[2]["content"], history[3]["content"]], (
            "fork 读入 = 出站投影后的批次（通知与合成消息不在内）"
        )
        assert seen[0][-1]["content"] == mod.ContextCompressor.COMPACTION_INSTRUCTION

    def test_compressed_range_still_covers_whole_batch(self) -> None:
        """读入面裁掉的通知仍随批次被压：删除 ops 与段冻结成员覆盖完整批次。"""
        mod = _load_plugin_module()
        history = [
            {"role": "user", "content": "做 X " + "甲" * 180, "seq": 1},
            _notify("t1", "失败", 2),
            _tool_call(3, "c1"),
            {"role": "tool", "tool_call_id": "c1", "content": "结果 " + "乙" * 180, "seq": 4},
            {"role": "assistant", "content": "供应商限流", "synthetic": True, "seq": 5},
            {"role": "user", "content": "recent " + "丁" * 391, "seq": 6},
        ]

        result, _seen = self._round(mod, history)

        assert result is not None
        compressed, deleted = result
        svc_blocks = [m for m in compressed if m.get("metadata", {}).get("compression_ref")]
        covered = set(deleted)
        for block in svc_blocks:
            lo, hi = block["metadata"]["compression_ref"]["seq_range"]
            covered.update(range(lo, hi + 1))
        assert covered == {1, 2, 3, 4, 5}, "被压区间（含陈旧通知与合成消息）整体退出上下文"
        assert [m.get("seq") for m in compressed if m.get("role") != "system"] == [6]

    def test_projection_decided_on_full_history(self) -> None:
        """通知之后在 recent 段里才有工具调用：仍判「已消费」——不因切分失真。"""
        mod = _load_plugin_module()
        history = [
            {"role": "user", "content": "做 X " + "甲" * 180, "seq": 1},
            _notify("t1", "失败", 2),
            {"role": "assistant", "content": "好的", "seq": 3},
            # 尾部工具对占 2 token：本条压到 198 token，recent 段 = [本条, 工具对]
            {"role": "user", "content": "recent " + "丁" * 389, "seq": 4},
            _tool_call(5, "c9"),
            {"role": "tool", "tool_call_id": "c9", "content": "r", "seq": 6},
        ]

        result, seen = self._round(mod, history)

        assert result is not None
        assert _fork_contents(seen[0]) == [history[0]["content"], history[2]["content"]], (
            "消费动作在 recent 段，通知同样不进 fork"
        )

    def test_unconsumed_notification_stays_in_fork(self) -> None:
        """对照：通知之后没有任何动作 → 出站保留，fork 同样保留。"""
        mod = _load_plugin_module()
        history = [
            {"role": "user", "content": "做 X " + "甲" * 180, "seq": 1},
            _notify("t1", "失败", 2),
            {"role": "user", "content": "recent " + "丁" * 391, "seq": 3},
        ]

        result, seen = self._round(mod, history)

        assert result is not None
        assert _fork_contents(seen[0]) == [history[0]["content"], history[1]["content"]]

    def test_plain_history_fork_is_unchanged(self) -> None:
        """对照：无通知/合成消息的历史，fork 逐条原样（内容字节不变）。"""
        mod = _load_plugin_module()
        body = "正文 " + "戊" * 180
        history = [
            {"role": "user", "content": body, "seq": 1},
            {"role": "assistant", "content": "答 " + "己" * 180, "seq": 2},
            {"role": "user", "content": "recent " + "丁" * 391, "seq": 3},
        ]

        result, seen = self._round(mod, history)

        assert result is not None
        assert [(m.get("role"), m.get("content")) for m in seen[0][:2]] == [
            ("user", body),
            ("assistant", history[1]["content"]),
        ]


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
