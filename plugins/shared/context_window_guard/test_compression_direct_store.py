# @feature: FP-0.2.〇 管道引擎（压缩优化） | @vision: V3 可嵌入 | @ci: python-coverage
"""压缩产物直存契约（2026-11-24 用户裁定：压缩即抽取，压缩后直存）。

现象（装机 2026-11-24，管道 7fb38fe89e82）：压缩 LLM 已产出 L1/L2/快照/记忆
条目，落记忆库却走默认同步 retain——hindsight-api 对每件产物再内嵌一次 LLM
事实抽取；抽取上游 502，六件产物串行各重试三次，压缩 263s 里 167s 耗在这段
必然失败的重复工序上（契约本意是 fail-open「流程不阻塞」）。

契约：
1. 压缩产物落库一律直存（backend.add(extract=False)）：抽取已在压缩 LLM
   完成，落库不二次抽取；
2. 同批工件写入不串行：一件挂起不得阻塞其余工件，落库阶段等待面不随工件数
   线性放大（存储后端故障时尤其）；
3. 并发下引用清单仍按工件固定序回填（L1 → L2 → 快照）；逐工件 fail-open
   语义不变（失败工件引用留空 + warning，不阻塞压缩）。
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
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
    """动态加载 plugin.py（每次新建，避免模块级注入面跨测试污染）。"""
    mod_name = "context_window_guard_direct_store_test"
    spec = importlib.util.spec_from_file_location(mod_name, _PLUGIN_DIR / "plugin.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _run(coro: Any) -> Any:
    """同步执行协程（新建事件循环）。"""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _comp_result(
    *,
    l2: str = '{"intent": "做 X"}',
    snapshot: dict | None = None,
    memory_items: dict | None = None,
) -> dict:
    """压缩 LLM 产物（5 部分字典；各字段可裁剪构造有区分度的输入）。"""
    return {
        "l1": "## 过程摘要\n完成了 X",
        "l2": l2,
        "keywords": ["X"],
        "state_snapshot": (
            {"current_state": "已完成 X", "pending": "无"} if snapshot is None else snapshot
        ),
        "memory_items": (
            {"user_profile_updates": "偏好 P", "project_knowledge_updates": None}
            if memory_items is None
            else memory_items
        ),
    }


def _old_msgs() -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": "做 X", "seq": 1},
        {"role": "assistant", "content": "好的", "seq": 2},
    ]


class _RecordingBackend:
    """记录 add 调用、可按 memory_type 定点失败的伪记忆后端。"""

    def __init__(self, fail_types: set[str] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_types = fail_types or set()

    async def add(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        if kwargs.get("memory_type") in self.fail_types:
            raise RuntimeError("hindsight 后端降级: direct-store channel unavailable")
        return f"mem-{len(self.calls)}"

    async def search(self, **kwargs: Any) -> list[dict[str, Any]]:
        return []


def _save(mod: Any, backend: Any, comp_result: dict[str, Any]) -> list[dict[str, str]]:
    svc = mod.CompressionService(backend=backend)
    svc.setup(pipeline_id="pipe-direct", session_id="sess-direct")
    return _run(
        svc.save_compression_result(
            old_msgs=_old_msgs(),
            comp_result=comp_result,
            pipeline_id="pipe-direct",
            session_id="sess-direct",
            context_window=128000,
        )
    )


class TestArtifactsStoredDirectly:
    def test_full_artifact_set_all_direct(self) -> None:
        """全量产物（L1/L2/快照/1 条记忆条目）：每件落库都是直存。"""
        mod = _load_plugin_module()
        backend = _RecordingBackend()

        refs = _save(mod, backend, _comp_result())

        assert len(backend.calls) == 4, "L1 + L2 + 快照 + 1 条非空 memory_item"
        assert all(c.get("extract") is False for c in backend.calls), (
            "压缩即抽取：压缩产物落库不得再走 LLM 抽取"
        )
        assert {c["memory_type"] for c in backend.calls} == {"chunk", "semantic"}
        assert [r["level"] for r in refs] == ["L1", "L2", "state_snapshot"]

    def test_l1_only_artifact_set_all_direct(self) -> None:
        """仅 L1（L2 空、快照空、无记忆条目）：唯一的落库也是直存。"""
        mod = _load_plugin_module()
        backend = _RecordingBackend()

        refs = _save(mod, backend, _comp_result(l2="", snapshot={}, memory_items={}))

        assert len(backend.calls) == 1
        assert backend.calls[0].get("extract") is False
        assert [r["level"] for r in refs] == ["L1"]

    def test_compress_round_stores_every_batch_directly(self) -> None:
        """整轮压缩（两批）落库全程直存——契约钉在压缩主路径而非仅落库函数。"""
        mod = _load_plugin_module()
        backend = _RecordingBackend()

        async def fake_llm(payload: list) -> str:
            return _valid_compress_json()

        svc = mod.CompressionService(backend=backend, llm_call_fn=fake_llm)
        svc.setup(pipeline_id="pipe-direct", session_id="sess-direct")
        result = _run(
            mod.CompressionService._do_compress_round(svc, _round_messages(), 800, {"recent": 300})
        )

        assert result is not None
        compressed, _deleted = result
        blocks = [
            m for m in compressed
            if m.get("metadata", {}).get("compression_ref", {}).get("kind") == "process"
        ]
        assert len(blocks) == 2, "两批各产出一块（b0=[m1]，b1=[m2,m3]）"
        assert len(backend.calls) == 10, "每批 L1/L2/快照/2 条记忆条目 = 5 次落库"
        assert all(c.get("extract") is False for c in backend.calls)

    def test_direct_store_failure_stays_fail_open(self, caplog: Any) -> None:
        """直存通道失败（如 bank strategy 核验不过）：引用留空 + warning，
        不向压缩流程抛异常。"""
        mod = _load_plugin_module()
        backend = _RecordingBackend(fail_types={"chunk"})

        with caplog.at_level(logging.WARNING):
            refs = _save(mod, backend, _comp_result())

        assert [r["level"] for r in refs] == [], "失败工件不得出现在引用清单"
        assert any("落库失败" in r.getMessage() for r in caplog.records)


class TestArtifactWritesDoNotSerialize:
    def test_one_hanging_write_does_not_block_the_rest(self) -> None:
        """一件写入挂起时其余工件全部已进入写入（不串行）。

        串行实现下首件挂起 → 其余永不进入 → 等待全部进入超时（死锁护栏，
        非墙钟断言）。
        """
        mod = _load_plugin_module()

        class _GatedBackend(_RecordingBackend):
            def __init__(self) -> None:
                super().__init__()
                self.all_entered = asyncio.Event()
                self.release = asyncio.Event()

            async def add(self, **kwargs: Any) -> str:
                await super().add(**kwargs)
                if len(self.calls) == 4:
                    self.all_entered.set()
                await self.release.wait()
                return f"mem-{len(self.calls)}"

        backend = _GatedBackend()
        svc = mod.CompressionService(backend=backend)
        svc.setup(pipeline_id="pipe-direct", session_id="sess-direct")

        async def scenario() -> list[dict[str, str]]:
            task = asyncio.ensure_future(
                svc.save_compression_result(
                    old_msgs=_old_msgs(),
                    comp_result=_comp_result(),
                    pipeline_id="pipe-direct",
                    session_id="sess-direct",
                    context_window=128000,
                )
            )
            await asyncio.wait_for(backend.all_entered.wait(), timeout=0.5)
            backend.release.set()
            return await task

        refs = _run(scenario())

        assert [r["level"] for r in refs] == ["L1", "L2", "state_snapshot"]

    def test_refs_keep_artifact_order_when_completion_order_flips(self) -> None:
        """完成序与发起序相反时，引用仍按工件固定序（L1 → L2 → 快照）且 id
        对得上各自工件（不按完成序追加）。"""
        mod = _load_plugin_module()

        class _ReversedCompletionBackend(_RecordingBackend):
            async def add(self, **kwargs: Any) -> str:
                await super().add(**kwargs)
                # id 取发起序；发起越早让出越多（本例 4 件：7/6/5/4 次）→
                # 完成序与发起序相反（纯调度，不测墙钟）
                mem_id = f"mem-{len(self.calls)}"
                for _ in range(8 - len(self.calls)):
                    await asyncio.sleep(0)
                return mem_id

        refs = _save(mod, _ReversedCompletionBackend(), _comp_result())

        assert [(r["level"], r["id"]) for r in refs] == [
            ("L1", "mem-1"),
            ("L2", "mem-2"),
            ("state_snapshot", "mem-3"),
        ]


# ── 夹具数据 ──────────────────────────────────────────────────────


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


def _round_messages() -> list[dict[str, Any]]:
    """4 条各约 200 token 的消息（seq 1-4）→ recent 预算 300 留 m4，old=[m1,m2,m3]；
    context_window=800 → 批预算 400 → 两批：b0=[m1]，b1=[m2,m3]。"""
    roles = ["user", "assistant", "user", "assistant"]
    return [{"role": roles[i], "content": "A" * 400, "seq": i + 1} for i in range(4)]
