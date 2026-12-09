# @feature: FP-0.2.一 上下文窗口守卫 | @vision: V3 可嵌入 | @ci: pytest-plugins
"""压缩块消息化三态测试（ADR 2026-08-28-compression-block-pointer-indirection）。

压缩 = 对 message 序列的一次原地编辑：压缩块是排在序列头部的普通
system 消息（role/name/content 完整），自带 metadata.compression_ref
引用元数据（指向记忆库落库锚点，供回溯/展开/审计；LLM 输入只消费块
消息自身的摘要内容）。块消息经引擎 messages ops 与普通消息同机制持久化
（message_slots/blobs 账本），读路径零额外操作。

三态（行为断言，输入 → 序列装配结果/落库调用记录）：
1. 压缩触发 → 序列头部被替换为块消息且块带引用（L1/L2/快照落库 id）；
2. 未触发 → 序列原样（无删除、零落库写）；
3. 写记忆库失败 → 块内容降级为仅内联摘要、引用留空并 warning，流程
   不阻塞（fail-open；存储放置是策略不是定式，默认存记忆库）。

另含跨模块行为断言：llm_core._build_messages 对块消息零特判——块消息
作为 history 普通成员流动，仅经既有通用内部字段清理（seq/_context_form）。

memory backend 属外部依赖，用 FakeBackend/_FlakyBackend 替身；LLM 用
fake llm_call_fn；断言不 mock 内部函数。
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

_SDK_SRC = str(_PLUGIN_DIR.parents[1] / "sdk" / "src")
if _SDK_SRC not in sys.path:
    sys.path.insert(0, _SDK_SRC)


def _load_guard_module() -> Any:
    """动态加载 guard plugin.py（唯一模块名，避免裸名串扰）。"""
    mod_name = "cwg_block_messages_test"
    sys.modules.pop(mod_name, None)
    spec = importlib.util.spec_from_file_location(mod_name, str(_PLUGIN_DIR / "plugin.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _load_llm_core_module() -> Any:
    """动态加载 llm_core plugin.py（拼消息零特判断言的被测方）。

    plugin.py 内部平铺 import 裸名 'adapter'。pytest 单进程收集多插件，
    sys.modules['adapter'] 可能已指向其他插件的 adapter.py（channel_*/llm/
    multimodal 同名，生产 sidecar 每插件独立进程无此冲突）——逐出指向
    llm_core 目录之外的缓存并把自身目录置顶，保证平铺 import 命中
    llm_core 自己的 adapter.py（与 bash 测试 conftest 同款防御）。
    """
    llm_core_dir = _PLUGIN_DIR.parents[0] / "llm_core"
    # 强制置顶：目录已存在但位于他插件目录（如 multimodal）之后时，
    # 平铺 import 'adapter' 仍会先命中排在前面的同名模块
    llm_core_str = str(llm_core_dir)
    if llm_core_str in sys.path:
        sys.path.remove(llm_core_str)
    sys.path.insert(0, llm_core_str)
    cached = sys.modules.get("adapter")
    cached_file = getattr(cached, "__file__", None)
    if cached is not None and not (
        cached_file and Path(cached_file).resolve().is_relative_to(llm_core_dir.resolve())
    ):
        sys.modules.pop("adapter", None)
    mod_name = "llm_core_block_messages_test"
    sys.modules.pop(mod_name, None)
    spec = importlib.util.spec_from_file_location(mod_name, str(llm_core_dir / "plugin.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _run(coro: Any) -> Any:
    """同步执行协程（新建事件循环，避免 pytest-asyncio 冲突）。"""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _valid_compress_json() -> str:
    """合法的标签分块压缩响应（五段各在一个同名标签里，段内 JSON）。"""
    return """<l1>
{
  "session_title": "测试会话",
  "workflow": "完成了 X 任务",
  "errors_and_corrections": null,
  "decisions": null,
  "key_results": null
}
</l1>
<l2>
{
  "intent": "做 X",
  "process": "步骤 A 然后 B",
  "results": "产出 X | 待办 Y"
}
</l2>
<keywords>
["关键词1", "关键词2"]
</keywords>
<state_snapshot>
{
  "current_state": "进行中",
  "task_specification": "测试任务",
  "pending": "收尾",
  "key_entities": "entity_a",
  "domain_knowledge": "约束 Z",
  "user_feedback": "",
  "attention_hints": "注意 Q"
}
</state_snapshot>
<memory_items>
{
  "user_profile_updates": "偏好 P",
  "project_knowledge_updates": "决策 D",
  "experience_updates": null
}
</memory_items>"""


class FakeBackend:
    """记录 add 调用并按序返回 mem-{n} id 的伪 IMemoryBackend。"""

    def __init__(self) -> None:
        self.add_calls: list[dict[str, Any]] = []

    async def add(self, **kwargs: Any) -> str:
        self.add_calls.append(kwargs)
        return f"mem-{len(self.add_calls)}"

    async def search(self, **kwargs: Any) -> list[dict[str, Any]]:
        return []


class FlakyBackend(FakeBackend):
    """指定序号的 add 调用抛错的伪 IMemoryBackend（写库故障替身）。

    message 可指定异常文案（服务失败/形状错配两种失败形态的打点断言用）。
    """

    def __init__(
        self, fail_calls: set[int], message: str = "backend write boom"
    ) -> None:
        super().__init__()
        self._fail_calls = fail_calls
        self._message = message

    async def add(self, **kwargs: Any) -> str:
        n = len(self.add_calls) + 1
        if n in self._fail_calls:
            self.add_calls.append(kwargs)
            raise RuntimeError(self._message)
        return await super().add(**kwargs)


def _round_msgs(n: int) -> list[dict[str, Any]]:
    """n 条各约 200 token 的消息（seq 1..n，user/assistant 交替）。"""
    roles = ["user", "assistant"]
    return [
        {"role": roles[i % 2], "content": "A" * 400, "seq": i + 1} for i in range(n)
    ]


def _make_service(mod: Any, backend: Any) -> Any:
    async def fake_llm(payload: list) -> str:
        return _valid_compress_json()

    svc = mod.CompressionService(backend=backend, llm_call_fn=fake_llm)
    svc.setup(pipeline_id="pipe-bm", session_id="sess-bm")
    return svc


def _blocks_of(compressed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [m for m in compressed if m.get("metadata", {}).get("compression_ref")]


# ═══════════════════════════════════════════════════════════
# 状态 1：压缩触发 → 序列头部被块消息替换且块带引用
# ═══════════════════════════════════════════════════════════


class TestTriggeredHeadReplacedByBlocks:
    @pytest.mark.parametrize(
        ("recent_budget", "old_max_seq", "freed_expected"),
        [
            (300, 3, [3]),  # old=[m1,m2,m3] 单批：块占 1,2，槽 3 留 gap
            (500, 2, []),  # old=[m1,m2] 单批：块占满 1,2，无留 gap
        ],
        ids=["three-old", "two-old"],
    )
    def test_head_replaced_by_blocks_with_refs(
        self,
        recent_budget: int,
        old_max_seq: int,
        freed_expected: list[int],
    ) -> None:
        """压缩触发：头部两槽原位变为过程块/快照块，块带记忆库引用元数据。

        recent 预算决定 old 段大小（≥2 保证快照块有落槽）；两组输入区分
        「块占满被压区间」与「块占头部、中段留 gap」两种几何。
        """
        mod = _load_guard_module()
        backend = FakeBackend()
        svc = _make_service(mod, backend)
        msgs = _round_msgs(4)

        result = _run(
            mod.CompressionService._do_compress_round(
                svc, msgs, 10000, {"recent": recent_budget}
            )
        )
        assert result is not None
        compressed, deleted = result

        # 序列头两槽 = 过程块 + 快照块（原位编辑：seq 不顺延）
        by_seq = {m["seq"]: m for m in compressed}
        process = by_seq[1]
        snapshot = by_seq[2]
        assert process["role"] == "system" and process["name"] == "compressed"
        assert snapshot["role"] == "system" and snapshot["name"] == "state_snapshot"
        # LLM 输入只消费块自身摘要内容：过程块内联 L1，快照块内联 <current_state>
        assert "完成了 X 任务" in process["content"]
        assert "<current_state>" in snapshot["content"]
        # 语义标记（既有通用内部字段词汇表）
        assert process["_context_form"] == "recall"
        assert snapshot["_context_form"] == "snapshot"

        # 引用元数据：指向记忆库落库锚点（FakeBackend 按 add 顺序发 mem-1..）
        ref = process["metadata"]["compression_ref"]
        assert ref["kind"] == "process"
        assert ref["seq_range"] == [1, old_max_seq]
        assert {e["level"]: e["id"] for e in ref["memory_ids"]} == {
            "L1": "mem-1",
            "L2": "mem-2",
        }
        assert ref["stored_at"]  # 落块时间
        sref = snapshot["metadata"]["compression_ref"]
        assert sref["kind"] == "state_snapshot"
        assert {e["level"]: e["id"] for e in sref["memory_ids"]} == {
            "state_snapshot": "mem-3"
        }

        # 未被块占用的被压槽位进入删除列表（留 gap）；recent 段原样保留
        assert sorted(deleted) == freed_expected
        recent_seqs = [m["seq"] for m in compressed if m not in (process, snapshot)]
        assert recent_seqs == sorted(recent_seqs)
        for s in range(old_max_seq + 1, 5):
            assert by_seq[s]["content"] == "A" * 400

        # 块消息登记给插件 emit set(seq, block) ops
        assert [m["seq"] for m in svc._last_block_msgs] == [1, 2]

    def test_memory_tags_contract_unchanged(self) -> None:
        """既有 tags/pipeline 落库契约保留：chunk 类型 + L1/L2/STATE_SNAPSHOT/
        pipeline:{id}/seq 标签原样（外部引用可按 tag 定向检索）。"""
        mod = _load_guard_module()
        backend = FakeBackend()
        svc = _make_service(mod, backend)
        msgs = _round_msgs(4)

        _run(
            mod.CompressionService._do_compress_round(
                svc, msgs, 10000, {"recent": 300}
            )
        )
        chunk_calls = [c for c in backend.add_calls if c.get("memory_type") == "chunk"]
        assert len(chunk_calls) == 3  # L1 + L2 + STATE_SNAPSHOT
        assert "L1" in chunk_calls[0]["tags"]
        assert "pipeline:pipe-bm" in chunk_calls[0]["tags"]
        assert "seq:1-3" in chunk_calls[0]["tags"]
        assert "L2" in chunk_calls[1]["tags"]
        assert "STATE_SNAPSHOT" in chunk_calls[2]["tags"]


# ═══════════════════════════════════════════════════════════
# 状态 2：未触发 → 序列原样
# ═══════════════════════════════════════════════════════════


class TestNotTriggeredSequenceUnchanged:
    def test_within_budget_no_blocks_no_writes(self) -> None:
        """消息全在 recent 预算内 → 整轮 None：零删除、零块、零落库写。"""
        mod = _load_guard_module()
        backend = FakeBackend()
        svc = _make_service(mod, backend)
        msgs = _round_msgs(4)

        result = _run(
            mod.CompressionService._do_compress_round(
                svc, msgs, 10000, {"recent": 10**9}
            )
        )
        assert result is None
        assert backend.add_calls == []
        assert svc._last_block_msgs == []
        assert svc._last_deleted_seqs == []


# ═══════════════════════════════════════════════════════════
# 状态 3：写记忆库失败 → 内联摘要 + 引用留空 + warning，不阻塞
# ═══════════════════════════════════════════════════════════


class TestMemoryWriteFailureFailOpen:
    def test_all_writes_fail_blocks_still_inline(self, caplog: Any) -> None:
        """全部落库失败 → 块消息照常产出（仅内联摘要、引用留空），
        被压区间照常替换（fail-open），warning 留痕。"""
        mod = _load_guard_module()
        backend = FlakyBackend({1, 2, 3, 4, 5})
        svc = _make_service(mod, backend)
        msgs = _round_msgs(4)

        result = _run(
            mod.CompressionService._do_compress_round(
                svc, msgs, 10000, {"recent": 300}
            )
        )
        assert result is not None, "写库失败不得阻塞压缩流程"
        compressed, deleted = result
        by_seq = {m["seq"]: m for m in compressed}
        process = by_seq[1]
        snapshot = by_seq[2]
        # 块内容降级为仅内联摘要（内容仍在，LLM 输入不受影响）
        assert "完成了 X 任务" in process["content"]
        assert "<current_state>" in snapshot["content"]
        # 引用留空（诚实：无处可指）
        assert process["metadata"]["compression_ref"]["memory_ids"] == []
        assert snapshot["metadata"]["compression_ref"]["memory_ids"] == []
        # 序列编辑照常完成
        assert sorted(deleted) == [3]
        assert [m["seq"] for m in svc._last_block_msgs] == [1, 2]
        # warning 留痕
        assert "落库失败" in caplog.text

    def test_partial_write_failure_keeps_successful_refs(self) -> None:
        """仅 L1 写入失败 → 过程块缺 L1 引用但保留 L2 引用（逐工件降级）。"""
        mod = _load_guard_module()
        backend = FlakyBackend({1})
        svc = _make_service(mod, backend)
        msgs = _round_msgs(4)

        result = _run(
            mod.CompressionService._do_compress_round(
                svc, msgs, 10000, {"recent": 300}
            )
        )
        assert result is not None
        compressed, _deleted = result
        process = next(m for m in compressed if m["seq"] == 1)
        levels = {
            e["level"]: e["id"]
            for e in process["metadata"]["compression_ref"]["memory_ids"]
        }
        assert "L1" not in levels, "写入失败的工件不得伪造引用"
        assert levels.get("L2") == "mem-2"  # 失败调用也占替身序号，L2 落库拿到 mem-2

    def test_shape_mismatch_failure_degrades_with_distinct_log(self, caplog: Any) -> None:
        """形状错配失败（BUG-64 形态：retain 响应无 id）与服务失败同款
        fail-open——引用留空、块内联摘要照常、序列编辑照常；异常文案原样
        进日志，「形状错配」标记可与「服务失败」区分。"""
        mod = _load_guard_module()
        backend = FlakyBackend(
            {1, 2, 3, 4, 5},
            message="hindsight.retain 响应形状错配: 未返回 memory id（写入未确认）",
        )
        svc = _make_service(mod, backend)
        msgs = _round_msgs(4)

        result = _run(
            mod.CompressionService._do_compress_round(
                svc, msgs, 10000, {"recent": 300}
            )
        )
        assert result is not None, "形状错配失败不得阻塞压缩流程"
        compressed, deleted = result
        by_seq = {m["seq"]: m for m in compressed}
        assert by_seq[1]["metadata"]["compression_ref"]["memory_ids"] == []
        assert by_seq[2]["metadata"]["compression_ref"]["memory_ids"] == []
        assert "完成了 X 任务" in by_seq[1]["content"]
        assert sorted(deleted) == [3]
        assert "落库失败" in caplog.text
        assert "形状错配" in caplog.text


# ═══════════════════════════════════════════════════════════
# llm_core 拼消息对块消息零特判（跨模块行为断言）
# ═══════════════════════════════════════════════════════════


def _process_block_fixture() -> dict[str, Any]:
    return {
        "role": "system",
        "name": "compressed",
        "content": '<compressed seq="1-3" level="L1">\n## 过程摘要\n{"workflow": "完成了 X 任务"}\n</compressed>',
        "seq": 1,
        "_context_form": "recall",
        "metadata": {
            "compression_ref": {
                "kind": "process",
                "seq_range": [1, 3],
                "stored_at": "2026-08-28T00:00:00+00:00",
                "memory_ids": [{"level": "L1", "id": "mem-1"}],
            }
        },
    }


def _snapshot_block_fixture() -> dict[str, Any]:
    return {
        "role": "system",
        "name": "state_snapshot",
        "content": "<current_state>\n{\"current_state\": \"进行中\"}\n</current_state>",
        "seq": 2,
        "_context_form": "snapshot",
        "metadata": {
            "compression_ref": {
                "kind": "state_snapshot",
                "memory_ids": [{"level": "state_snapshot", "id": "mem-3"}],
            }
        },
    }


class TestLlmCoreAssemblyZeroSpecialCasing:
    @pytest.mark.parametrize(
        "block",
        [_process_block_fixture(), _snapshot_block_fixture()],
        ids=["process-block", "snapshot-block"],
    )
    def test_block_flows_as_ordinary_history_message(self, block: dict[str, Any]) -> None:
        """块消息在 history 中按普通成员装配：位置与内容原样，仅经既有
        通用内部字段清理（seq/_context_form），无任何块专属分支。"""
        llm_mod = _load_llm_core_module()
        core = llm_mod.LLMCore({})
        state: dict[str, Any] = {
            "messages": [dict(block), {"role": "user", "content": "hi", "seq": 99}]
        }
        out = core._build_messages(state)

        assert len(out) == 2
        head = out[0]
        assert head["role"] == "system"
        assert head["name"] == block["name"]
        assert head["content"] == block["content"], "块内容必须原样进入载荷"
        # 通用内部字段清理（既有机制，非块专属特判）
        assert "seq" not in head
        assert "_context_form" not in head
        # 位置：序列头部（历史顺序保持）
        assert out[1]["content"] == "hi"


# ═══════════════════════════════════════════════════════════
# 插件级集成：execute 产出 set(seq, block) + set(seq, null) ops
# ═══════════════════════════════════════════════════════════


class TestPluginOpsIntegration:
    def test_execute_emits_block_ops_and_null_ops(self) -> None:
        """真实 CompressionService 注入插件：压缩触发后 ops = 头部两槽
        set(seq, 块) + 未占用被压槽 set(seq, null)；未压消息无 op。"""
        mod = _load_guard_module()
        backend = FakeBackend()
        mod.set_memory_backend(backend)

        svc = _make_service(mod, backend)
        plugin = mod.ContextWindowGuardPlugin({"trigger_ratio": 0.55})
        messages = _round_msgs(6)
        ctx = mod._make_minimal_ctx(
            state={"context_window": 2000, "messages": messages},
            pipeline_id="pipe-bm",
        )
        ctx._services["context_service"] = svc

        result = _run(plugin.execute(ctx))
        updates = result.state_updates
        ops_list = updates["messages"]["_ops"]
        ops = {op["seq"]: op for op in ops_list if isinstance(op, dict) and "seq" in op}

        # 头部两槽：原位替换为块消息
        assert ops[1]["op"] == "set"
        block_msg = ops[1]["msg"]
        assert block_msg["name"] == "compressed"
        assert block_msg["metadata"]["compression_ref"]["kind"] == "process"
        assert ops[2]["msg"]["name"] == "state_snapshot"
        # 被压区间剩余槽位：留 gap
        for s in (3, 4, 5):
            assert ops[s] == {"op": "set", "seq": s, "msg": None}
        # recent 消息无 op
        assert 6 not in ops
        assert set(ops.keys()) == {1, 2, 3, 4, 5}


# ═══════════════════════════════════════════════════════════
# 状态单件收敛：current_state 每轮只保留一份最新（覆盖写，不随过程累积）
# ═══════════════════════════════════════════════════════════


def _snapshot_msg(seq: int, state_text: str = "旧状态") -> dict[str, Any]:
    """构造一个既存快照块消息（模拟上一轮压缩的产物，走 pure_system 保留面）。"""
    return {
        "role": "system",
        "name": "state_snapshot",
        "seq": seq,
        "content": (
            "<current_state>\n"
            + '{"current_state": "' + state_text + '"}\n'
            + "</current_state>"
        ),
        "_context_form": "snapshot",
        "metadata": {
            "compression_ref": {
                "kind": "state_snapshot",
                "seq_range": [seq, seq],
                "stored_at": "2026-08-01T00:00:00+00:00",
                "memory_ids": [{"level": "state_snapshot", "id": "mem-legacy"}],
            }
        },
    }


def _snaps_of(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [m for m in messages if m.get("name") == "state_snapshot"]


class TestSnapshotConvergesToSingleLatest:
    """设计真相：过程块累积保留，状态快照只有一份且是最新。

    快照块是 system 消息，走 pure_system 原样保留面——旧快照从不淘汰
    就是累积根因。收敛规则：新快照产出时，同轮早批次快照与序列既有
    旧快照一并淘汰，只留最后成功批次的快照；无新快照产出时既有快照
    原样保留（仍是最新可用状态）。
    """

    def test_multi_batch_single_snapshot_at_last_batch(self) -> None:
        """多批压缩：只保留最后成功批次的快照块，早批次快照槽留 gap 删除。

        32 条 ×200token，recent=1000 → 尾 5 条保留，old=[m1..m27]（5400
        tokens）→ 2 批（批1=[1..13] 批2=[14..27]）。过程块两块都在（过程
        累积不丢信息），快照收敛为一份（seq=15，批2 次槽）；批1 快照槽
        （seq=2）进删除。
        """
        mod = _load_guard_module()
        backend = FakeBackend()
        svc = _make_service(mod, backend)
        msgs = _round_msgs(32)

        result = _run(
            mod.CompressionService._do_compress_round(
                svc, msgs, 10000, {"recent": 1000}
            )
        )
        assert result is not None
        compressed, deleted = result

        # 快照只有一份且在最后成功批次次槽
        snaps = _snaps_of(compressed)
        assert len(snaps) == 1, f"快照必须收敛为一份，实际 {[s['seq'] for s in snaps]}"
        assert snaps[0]["seq"] == 15

        # 批1 快照槽淘汰：不在块登记、进删除列表（_last_deleted_seqs 累计器
        # 由 _compress_messages_impl 外层填充，直调 _do_compress_round 恒空，
        # execute 级断言见 test_execute_emits_null_op_for_converged_snapshot_slot）
        block_seqs = [m["seq"] for m in svc._last_block_msgs]
        assert 2 not in block_seqs
        assert 2 in deleted

        # 过程块累积保留：两块都在且各含本批摘要（信息不丢）
        processes = [m for m in compressed if m.get("name") == "compressed"]
        assert len(processes) == 2
        assert all("完成了 X 任务" in m["content"] for m in processes)

        # 装配顺序：快照单件在所有过程块之后
        assert snaps[0]["seq"] > max(m["seq"] for m in processes)

    def test_execute_emits_null_op_for_converged_snapshot_slot(self) -> None:
        """execute 级：被收敛淘汰的快照槽发出 set(seq,null) op，不被块槽位
        守卫吞掉（同调用早批次的快照块已从块登记摘除）。"""
        mod = _load_guard_module()
        backend = FakeBackend()
        mod.set_memory_backend(backend)
        svc = _make_service(mod, backend)
        plugin = mod.ContextWindowGuardPlugin({"trigger_ratio": 0.55})
        ctx = mod._make_minimal_ctx(
            state={"context_window": 2000, "messages": _round_msgs(32)},
            pipeline_id="pipe-bm",
        )
        ctx._services["context_service"] = svc

        result = _run(plugin.execute(ctx))
        ops_list = result.state_updates["messages"]["_ops"]
        snap_ops = [
            op
            for op in ops_list
            if isinstance(op, dict)
            and op.get("op") == "set"
            and isinstance(op.get("msg"), dict)
            and op["msg"].get("name") == "state_snapshot"
        ]
        # 只落一个快照块 op
        assert len(snap_ops) == 1
        # 早批次快照槽照常删除（批1=[m1..m5] 次槽 seq=2）
        ops = {op["seq"]: op for op in ops_list if isinstance(op, dict) and "seq" in op}
        assert ops[2] == {"op": "set", "seq": 2, "msg": None}

    def test_legacy_snapshot_replaced_by_new(self) -> None:
        """序列中既有的旧快照块（pure_system 保留面，位于 recent 区）随新
        快照产出被淘汰：新快照成为唯一一份，旧槽进删除列表。"""
        mod = _load_guard_module()
        backend = FakeBackend()
        svc = _make_service(mod, backend)
        legacy = _snapshot_msg(5, "旧状态")
        msgs = [
            *_round_msgs(4),  # seq 1..4
            legacy,  # seq 5：recent 区旧快照
            {"role": "user", "content": "A" * 400, "seq": 6},
        ]

        result = _run(
            mod.CompressionService._do_compress_round(
                svc, msgs, 10000, {"recent": 200}
            )
        )
        assert result is not None
        compressed, deleted = result

        snaps = _snaps_of(compressed)
        assert len(snaps) == 1
        assert snaps[0]["seq"] == 2  # 新快照在批次次槽
        assert 5 in deleted, "旧快照槽必须淘汰"
        # _last_deleted_seqs 累计器由 _compress_messages_impl 外层填充，
        # 直调 _do_compress_round 恒空；ops 落账面由 execute 级测试覆盖
        assert all("旧状态" not in m["content"] for m in compressed), (
            "旧快照内容不得残留在装配序列"
        )

    def test_legacy_snapshot_kept_when_no_new_snapshot(self) -> None:
        """本轮无新快照产出（单条批次不产快照）→ 既有旧快照原样保留：
        仍是最新可用状态，不因收敛误删。"""
        mod = _load_guard_module()
        backend = FakeBackend()
        svc = _make_service(mod, backend)
        legacy = _snapshot_msg(1, "旧状态")
        msgs = [legacy, *_round_msgs(2)]  # other=[m2,m3] → old=[m2] 单条批次

        result = _run(
            mod.CompressionService._do_compress_round(
                svc, msgs, 10000, {"recent": 200}
            )
        )
        assert result is not None
        compressed, _deleted = result

        snaps = _snaps_of(compressed)
        assert len(snaps) == 1
        assert snaps[0]["content"] == legacy["content"]

    def test_second_round_replaces_first_round_snapshot(self) -> None:
        """连续两轮压缩（模拟管道连续两次 execute）：第二轮新快照产出后
        第一轮快照被淘汰，终态只有一份且是第二轮的。"""
        mod = _load_guard_module()
        backend = FakeBackend()
        mod.set_memory_backend(backend)
        svc = _make_service(mod, backend)
        plugin = mod.ContextWindowGuardPlugin({"trigger_ratio": 0.55})

        # 轮1：20 条触发压缩，产快照若干 → 收敛后活快照在最后批次次槽
        msgs1 = _round_msgs(20)
        ctx1 = mod._make_minimal_ctx(
            state={"context_window": 2000, "messages": msgs1},
            pipeline_id="pipe-bm",
        )
        ctx1._services["context_service"] = svc
        result1 = _run(plugin.execute(ctx1))
        assert result1 is not None
        assert "messages" in result1.state_updates
        # 轮1 ops 回放到消息序列（内核账本语义）
        msgs_after_r1 = list(msgs1)
        for op in result1.state_updates["messages"]["_ops"]:
            if isinstance(op, dict) and op.get("op") == "set" and isinstance(op.get("seq"), int):
                msgs_after_r1 = [m for m in msgs_after_r1 if m.get("seq") != op["seq"]]
                if op.get("msg") is not None:
                    msgs_after_r1.append(op["msg"])

        # 轮2：追加 3 条消息再次触发，新批次产新快照
        for i in range(21, 24):
            msgs_after_r1.append({"role": "user", "content": "A" * 400, "seq": i})
        ctx2 = mod._make_minimal_ctx(
            state={"context_window": 2000, "messages": msgs_after_r1},
            pipeline_id="pipe-bm",
        )
        ctx2._services["context_service"] = svc
        result2 = _run(plugin.execute(ctx2))
        assert result2 is not None
        assert "messages" in result2.state_updates

        # 回放轮2 ops 到轮1 终态序列
        final_msgs = list(msgs_after_r1)
        for op in result2.state_updates["messages"]["_ops"]:
            if not (isinstance(op, dict) and isinstance(op.get("seq"), int)):
                continue
            final_msgs = [m for m in final_msgs if m.get("seq") != op["seq"]]
            if op.get("op") == "set" and op.get("msg") is not None:
                final_msgs.append(op["msg"])

        snaps = _snaps_of(final_msgs)
        assert len(snaps) == 1, f"两轮压缩后快照必须只有一份，实际 {[s['seq'] for s in snaps]}"
        # 轮2 execute 被压批次 = [m20,m21,m22] → 过程块@20 快照@21；轮1 唯一
        # 快照@19 经 pure_system 收敛淘汰
        assert snaps[0]["seq"] == 21

    def test_process_content_preserved_across_rounds(self) -> None:
        """压缩不丢信息：多批压缩后各批次的决策/过程记录（过程块）仍在，
        与快照单件并存。"""
        mod = _load_guard_module()
        backend = FakeBackend()
        svc = _make_service(mod, backend)
        legacy = _snapshot_msg(1, "旧状态")
        msgs = [legacy, *_round_msgs(32)]

        result = _run(
            mod.CompressionService._do_compress_round(
                svc, msgs, 10000, {"recent": 1000}
            )
        )
        assert result is not None
        compressed, _deleted = result

        processes = [m for m in compressed if m.get("name") == "compressed"]
        assert len(processes) == 2
        assert all("完成了 X 任务" in m["content"] for m in processes)
        snaps = _snaps_of(compressed)
        assert len(snaps) == 1
        assert "<current_state>" in snaps[0]["content"]


# ═══════════════════════════════════════════════════════════
# 读面状态单件回填：存量多份快照块在守卫执行时淘汰（不依赖压缩成功）
# ═══════════════════════════════════════════════════════════


def _plain(seq: int, role: str = "user") -> dict[str, Any]:
    return {"role": role, "content": "A" * 400, "seq": seq}


def _slot_ops(updates: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return {
        op["seq"]: op
        for op in updates.get("messages", {}).get("_ops", [])
        if isinstance(op, dict) and "seq" in op
    }


class TestLegacySnapshotsConvergeOnRead:
    """设计真相：状态快照只有一份且是最新——写面收敛之外，读面回填同一不变量。

    写面收敛（converge_snapshot_singleton）只在新快照产出时执行；收敛上线前
    压出的存量快照，以及压缩持续失败的管道里的过期快照，由守卫每次执行时的
    读面回填淘汰（2026-12-08 装机实证：主会话 7fb38fe89e82 并存 9 份快照块）。
    """

    @pytest.mark.parametrize("count", [0, 1], ids=["none", "single"])
    def test_converge_legacy_snapshots_noop_below_two(self, count: int) -> None:
        """快照不足两份时原样返回（同一列表对象），零淘汰。"""
        mod = _load_guard_module()
        msgs = [*_round_msgs(3), *(_snapshot_msg(10 + i) for i in range(count))]

        kept, stale = mod.converge_legacy_snapshots(msgs)

        assert kept is msgs
        assert stale == []

    def test_converge_legacy_snapshots_keeps_max_seq(self) -> None:
        """多份快照只留 seq 最大的一份（与列表次序无关）；过程块与普通消息保序不动。"""
        mod = _load_guard_module()
        msgs = [
            _process_block_fixture(),  # seq 1 过程块
            _snapshot_msg(9, "最新"),
            _plain(3),
            _snapshot_msg(2, "最旧"),
            _plain(4, "assistant"),
            _snapshot_msg(5, "次新"),
        ]

        kept, stale = mod.converge_legacy_snapshots(msgs)

        assert [m["seq"] for m in kept] == [1, 9, 3, 4]
        assert [m["seq"] for m in _snaps_of(kept)] == [9]
        assert [m["seq"] for m in stale] == [2, 5]

    def test_execute_prunes_stale_snapshots_without_compressing(self) -> None:
        """存量快照淘汰以 set(seq,null) 上报（派生物，不冻结段），不触发压缩、
        零落库写，并推 compression_applied 让前端按新指纹对账。"""
        mod = _load_guard_module()
        backend = FakeBackend()
        mod.set_memory_backend(backend)
        svc = _make_service(mod, backend)
        plugin = mod.ContextWindowGuardPlugin({"trigger_ratio": 0.55})
        emitted: list[str] = []

        async def fake_emit(event: str, payload: dict[str, Any], thread_id: str) -> None:
            emitted.append(event)

        mod.set_frontend_emit(fake_emit)
        msgs = [
            _process_block_fixture(),
            _snapshot_msg(2, "最旧"),
            _plain(3),
            _snapshot_msg(4, "较旧"),
            _plain(5, "assistant"),
            _snapshot_msg(6, "最新"),
            _plain(7),
        ]
        ctx = mod._make_minimal_ctx(state={"context_window": 2000, "messages": msgs}, pipeline_id="pipe-bm")
        ctx._services["context_service"] = svc

        result = _run(plugin.execute(ctx))
        updates = result.state_updates

        assert _slot_ops(updates) == {
            2: {"op": "set", "seq": 2, "msg": None},
            4: {"op": "set", "seq": 4, "msg": None},
        }
        assert all(op.get("op") != "freeze_segment" for op in updates["messages"]["_ops"])
        assert backend.add_calls == []
        assert "context.compression" not in updates
        assert updates["_tracked_msg_count"] == 3
        assert emitted == ["compression_applied"]

    def test_execute_stale_snapshot_removal_lowers_prev_baseline(self) -> None:
        """上一轮真实 input_tokens 含旧快照：读面淘汰后基线同步扣除，原本过线的
        估算回落到触发线以下，不再触发压缩。"""
        mod = _load_guard_module()
        backend = FakeBackend()
        mod.set_memory_backend(backend)
        svc = _make_service(mod, backend)
        plugin = mod.ContextWindowGuardPlugin({"trigger_ratio": 0.5})
        stale = _snapshot_msg(1, "旧" * 1600)
        msgs = [stale, _plain(2), _plain(3, "assistant"), _snapshot_msg(4, "新" * 1600), _plain(5)]
        ctx = mod._make_minimal_ctx(
            state={"context_window": 2000, "messages": msgs, "llm_usage": {"input_tokens": 800}},
            pipeline_id="pipe-bm",
        )
        ctx._services["context_service"] = svc
        trigger = 2000 * 0.5
        delta = sum(mod.ContextWindowGuardPlugin._estimate_msg_tokens(m) for m in msgs if m["role"] != "system")

        result = _run(plugin.execute(ctx))

        # 用例自检：不扣基线必然过线，扣除量足以跨回线内
        assert trigger <= 800 + delta
        assert 800 - mod.ContextWindowGuardPlugin._estimate_msg_tokens(stale) + delta < trigger
        assert "context.compression" not in result.state_updates
        assert backend.add_calls == []
        assert _slot_ops(result.state_updates) == {1: {"op": "set", "seq": 1, "msg": None}}

    def test_stale_snapshot_pruned_before_compression_fork(self) -> None:
        """压缩仍然触发时：旧快照先在读面淘汰——不进压缩读入面（prior_blocks），
        其删除 op 排在块 op 之前。"""
        mod = _load_guard_module()
        backend = FakeBackend()
        mod.set_memory_backend(backend)
        svc = _make_service(mod, backend)
        read_face: list[list[dict[str, Any]]] = []
        original = svc.compress_messages

        async def spy(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
            read_face.append(messages)
            return await original(messages, **kwargs)

        svc.compress_messages = spy  # type: ignore[method-assign]
        plugin = mod.ContextWindowGuardPlugin({"trigger_ratio": 0.5})
        msgs = [_snapshot_msg(1, "最旧"), *(_plain(n) for n in range(2, 7)), _snapshot_msg(7, "最新")]
        ctx = mod._make_minimal_ctx(state={"context_window": 1000, "messages": msgs}, pipeline_id="pipe-bm")
        ctx._services["context_service"] = svc

        result = _run(plugin.execute(ctx))

        assert len(read_face) == 1, "压缩必须被触发（用例自检）"
        assert [m["seq"] for m in _snaps_of(read_face[0])] == [7], "旧快照不得进入压缩读入面"
        ops = result.state_updates["messages"]["_ops"]
        stale_idx = ops.index({"op": "set", "seq": 1, "msg": None})
        block_idx = next(i for i, op in enumerate(ops) if isinstance(op.get("msg"), dict))
        assert stale_idx < block_idx
