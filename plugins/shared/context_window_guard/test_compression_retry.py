# @feature: FP-0.2.一 上下文窗口守卫 | @ci: pytest-plugins
"""压缩输出解析失败的自动重试（一次）。

解析失败（必需块缺失/截断/修不好）与空响应是残余失败路径：容错修复救不
回的输出，自动重试一次（同一 fork 输入重问，用户裁定 2026-12-10）。重试
在 compress_all 内部收敛——失败路径不产生任何落库/块消息/段冻结，成功
路径只按最终一次产出装配，天然不会二次压缩已压缩内容。

测试不依赖真实 LLM：llm_call_fn 按脚本次序返回预设响应。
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

_SDK_SRC = _PLUGIN_DIR.parents[1] / "sdk" / "src"
if _SDK_SRC.exists() and str(_SDK_SRC) not in sys.path:
    sys.path.insert(0, str(_SDK_SRC))

_SHARED_DIR = str(_PLUGIN_DIR.parents[0])  # plugins/shared/
if _SHARED_DIR not in sys.path:
    sys.path.insert(0, _SHARED_DIR)

_L1 = (
    '{"session_title": "登录修复", "workflow": "改了 auth.py", '
    '"errors_and_corrections": null, "decisions": null, "key_results": "auth.py"}'
)
_SNAPSHOT = (
    '{"current_state": "已完成登录修复", "task_specification": "修登录", '
    '"pending": "跑回归", "key_entities": "auth.py", "domain_knowledge": "无", '
    '"user_feedback": "无", "attention_hints": "无"}'
)
_MEMORY = '{"user_profile_updates": "偏好 P", "project_knowledge_updates": null}'


def _tagged(**blocks: str) -> str:
    """按给定顺序拼出标签分块的压缩输出。"""
    return "\n".join(f"<{name}>\n{body}\n</{name}>" for name, body in blocks.items())


_VALID = _tagged(l1=_L1, state_snapshot=_SNAPSHOT, memory_items=_MEMORY)
# 缺必需块（快照块）：解析失败的最小形态
_MISSING_SNAPSHOT = _tagged(l1=_L1)


def _load_plugin_module() -> Any:
    mod_name = "cwg_retry_test"
    sys.modules.pop(mod_name, None)
    spec = importlib.util.spec_from_file_location(mod_name, _PLUGIN_DIR / "plugin.py")
    assert spec is not None, "Cannot load plugin.py"
    assert spec.loader is not None, "Cannot load plugin.py"
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def mod() -> Any:
    return _load_plugin_module()


def _run(coro: Any) -> Any:
    """同步执行协程（新建事件循环，避免 pytest-asyncio 冲突）。"""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class ScriptedLLM:
    """按脚本次序返回响应并计次的伪 LLM 通道。"""

    def __init__(self, responses: list[str]) -> None:
        self._responses = responses
        self.calls = 0

    async def __call__(self, _messages: Any) -> str:
        response = self._responses[min(self.calls, len(self._responses) - 1)]
        self.calls += 1
        return response


class TestCompressAllParseRetry:
    """compress_all：解析失败 / 空响应自动重试一次，上限一次。"""

    def _compress(self, mod: Any, llm: ScriptedLLM) -> Any:
        compressor = mod.ContextCompressor(llm_call_fn=llm)
        result = _run(
            compressor.compress_all([{"role": "user", "content": "做了什么"}])
        )
        return result, compressor

    def test_parse_failure_retries_once_and_succeeds(self, mod: Any) -> None:
        """首次缺必需块 → 自动重试一次 → 第二次合格即产出。"""
        llm = ScriptedLLM([_MISSING_SNAPSHOT, _VALID])
        result, compressor = self._compress(mod, llm)
        assert llm.calls == 2, "恰好重试一次"
        assert result is not None
        assert result["state_snapshot"]["current_state"] == "已完成登录修复"
        assert compressor.last_error is None, "重试成功后失败原因必须清空"

    def test_parse_failure_twice_gives_up(self, mod: Any) -> None:
        """两次都不合格：上限一次，不多调。"""
        llm = ScriptedLLM([_MISSING_SNAPSHOT, _MISSING_SNAPSHOT])
        result, compressor = self._compress(mod, llm)
        assert llm.calls == 2
        assert result is None
        assert compressor.last_error is not None
        assert "快照块" in compressor.last_error

    def test_success_first_attempt_no_retry(self, mod: Any) -> None:
        """首次合格：不多调一次（无谓成本为零）。"""
        llm = ScriptedLLM([_VALID])
        result, _ = self._compress(mod, llm)
        assert llm.calls == 1
        assert result is not None

    def test_empty_response_retries_once(self, mod: Any) -> None:
        """空响应同属输出不可用：重试一次。"""
        llm = ScriptedLLM(["   ", _VALID])
        result, compressor = self._compress(mod, llm)
        assert llm.calls == 2
        assert result is not None
        assert compressor.last_error is None

    def test_empty_response_twice_gives_up(self, mod: Any) -> None:
        llm = ScriptedLLM(["", "  "])
        result, compressor = self._compress(mod, llm)
        assert llm.calls == 2
        assert result is None
        assert compressor.last_error is not None
        assert "空响应" in compressor.last_error


class TestRetryIdempotency:
    """重试不会二次压缩：失败尝试不产生任何落库与块消息。"""

    def test_failed_attempt_leaves_no_artifacts(self, mod: Any) -> None:
        """首轮解析失败 + 重试成功：落库/块消息/段冻结恰好一批的量。"""

        class FakeBackend:
            def __init__(self) -> None:
                self.add_calls: list[dict[str, Any]] = []

            async def add(self, **kwargs: Any) -> str:
                self.add_calls.append(kwargs)
                return f"mem-{len(self.add_calls)}"

            async def search(self, **kwargs: Any) -> list[dict[str, Any]]:
                return []

        llm = ScriptedLLM([_MISSING_SNAPSHOT, _VALID])
        backend = FakeBackend()
        svc = mod.CompressionService(backend=backend, llm_call_fn=llm)
        svc.setup(pipeline_id="pipe-retry", session_id="sess-retry")
        msgs = [
            {"role": "user", "content": "A" * 400, "seq": 1},
            {"role": "assistant", "content": "A" * 400, "seq": 2},
            {"role": "user", "content": "A" * 400, "seq": 3},
            {"role": "assistant", "content": "A" * 400, "seq": 4},
        ]
        result = _run(
            svc._do_compress_round(msgs, 10000, {"recent": 300})
        )
        assert result is not None, "重试成功后本轮压缩应成立"
        assert llm.calls == 2
        # 失败尝试零落库：只有重试成功那一批的工件（L1/快照引用 + 1 条
        # 非空 memory_items；_VALID 未给 l2 块 → 无 L2 工件）
        assert len(backend.add_calls) == 3
        # 块消息恰好一批（过程块 + 快照块），段冻结恰好一个
        compressed, _deleted = result
        blocks = [
            m for m in compressed if m.get("metadata", {}).get("compression_ref")
        ]
        assert len(blocks) == 2
        assert len(svc._last_freeze_ops) == 1
