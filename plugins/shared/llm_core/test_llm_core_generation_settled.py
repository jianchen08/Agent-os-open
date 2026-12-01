# @feature: FP-0.2.〇 管道引擎 | @vision: V6 可即用 | @ci: python-coverage
"""generation_settled 早信号发射测试（任务 ffdb6d087487）。

契约：llm_core 纯文本轮完成时（早于 post 链）经 frontend.emit 直发
generation_settled——前端生成观感先行消除（输出结束 → 状态切换 ≤1s）。
门控：有 tool_calls 不发（工具轮保持执行中）；任务管道（state.task.id）
不发（纯文本轮回 loop 续跑，轮间闪烁由 run 终态收口）。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[3]
_LLM_CORE_DIR = _REPO_ROOT / "plugins" / "shared" / "llm_core"
_SHARED_DIR = _REPO_ROOT / "plugins" / "shared"
_SYSTEM_LLM_DIR = _REPO_ROOT / "plugins" / "shared" / "llm"

for _d in (_SYSTEM_LLM_DIR, _SHARED_DIR, _LLM_CORE_DIR):
    if str(_d) in sys.path:
        sys.path.remove(str(_d))
    sys.path.insert(0, str(_d))

_MOD_NAME = "llm_core_settled_under_test"


def _load_plugin() -> Any:
    if _MOD_NAME in sys.modules:
        return sys.modules[_MOD_NAME]
    spec = importlib.util.spec_from_file_location(_MOD_NAME, _LLM_CORE_DIR / "plugin.py")
    assert spec is not None, "cannot load llm_core plugin.py"
    assert spec.loader is not None, "cannot load llm_core plugin.py"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_MOD_NAME] = mod
    spec.loader.exec_module(mod)
    return mod


_mod = _load_plugin()
LLMCore = _mod.LLMCore
set_capability_caller = _mod.set_capability_caller


class _FakeCaller:
    def __init__(self, result: Any) -> None:
        self._result = result
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, method: str, params: dict[str, Any], timeout: float | None = None) -> Any:
        self.calls.append((method, params))
        return self._result


class _FakeFrontend:
    """伪 FrontendEmitter：记录 emit 调用。"""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def emit(self, event: str, payload: dict[str, Any]) -> None:
        self.events.append((event, payload))


def _ok_response(**overrides: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "streamed",
        "stream_id": "stream_test",
        "partial": None,
        "text": "好的，这是一句回复。",
        "tool_calls": [],
        "thinking_text": None,
        "usage": {},
        "finish_reason": "stop",
    }
    result.update(overrides)
    return result


def _make_plugin(caller: Any) -> Any:
    set_capability_caller(caller)
    return LLMCore({"provider": "openai", "model_name": "deepseek-v3", "default_params": {}})


def _make_ctx(state: dict[str, Any], frontend: Any) -> Any:
    ctx = SimpleNamespace()
    ctx.state = state

    def get_service(name: str) -> Any:
        if name == "frontend" and frontend is not None:
            return frontend
        raise KeyError(name)

    ctx.get_service = get_service
    return ctx


def _base_state() -> dict[str, Any]:
    return {
        "messages": [{"role": "user", "content": "hi"}],
        "streaming": True,
        "pipeline_id": "pipe-settled-1",
        "session_id": "thread-settled-1",
        "message_id": "a_test",
    }


def _inject_llm_config(monkeypatch: Any) -> None:
    import _config_models

    monkeypatch.setattr(
        _config_models,
        "_config",
        {
            "llm": {
                "models": {
                    "deepseek-v3": {
                        "provider": "openai",
                        "model_name": "deepseek-v3",
                        "api_base": "https://api.example.com",
                        "api_key": "k1",
                    }
                },
                "defaults": {"chat": "deepseek-v3"},
            }
        },
    )


async def test_plain_text_round_emits_generation_settled(monkeypatch: Any) -> None:
    """纯文本轮（无 tool_calls、无 task.id）→ 恰发一次 generation_settled，路由键齐全。"""
    _inject_llm_config(monkeypatch)
    frontend = _FakeFrontend()
    caller = _FakeCaller({"success": True, "data": _ok_response()})
    result = await _make_plugin(caller).execute(_make_ctx(_base_state(), frontend))

    settled = [e for e in frontend.events if e[0] == "generation_settled"]
    assert len(settled) == 1, f"纯文本轮应恰发一次 generation_settled，实际 {frontend.events}"
    payload = settled[0][1]
    assert payload["pipeline_id"] == "pipe-settled-1"
    assert payload["thread_id"] == "thread-settled-1"
    assert payload["message_id"] == "a_test"
    # 轮文本随事件携带（前端闪烁对账可读）
    assert result["raw_result"] == "好的，这是一句回复。"


async def test_tool_call_round_does_not_emit(monkeypatch: Any) -> None:
    """工具轮（有 tool_calls）→ 不发（工具轮须保持执行中，等 tool_result/后续轮）。"""
    _inject_llm_config(monkeypatch)
    frontend = _FakeFrontend()
    caller = _FakeCaller({
        "success": True,
        "data": _ok_response(tool_calls=[{"id": "c1", "name": "bash", "arguments": {}}]),
    })
    await _make_plugin(caller).execute(_make_ctx(_base_state(), frontend))
    assert frontend.events == [], "工具轮不得发 generation_settled"


async def test_task_pipeline_round_does_not_emit(monkeypatch: Any) -> None:
    """任务管道（state.task.id 在场）纯文本轮 → 不发（回 loop 续跑，防轮间闪烁）。"""
    _inject_llm_config(monkeypatch)
    frontend = _FakeFrontend()
    caller = _FakeCaller({"success": True, "data": _ok_response()})
    state = {**_base_state(), "task": {"id": "task-1"}, "task.id": "task-1"}
    await _make_plugin(caller).execute(_make_ctx(state, frontend))
    assert frontend.events == [], "任务管道纯文本轮不得发 generation_settled"


async def test_missing_frontend_service_silent(monkeypatch: Any) -> None:
    """frontend 服务未注入（旧内核/单测环境）→ 静默跳过不抛（观测出口不阻断主流程）。"""
    _inject_llm_config(monkeypatch)
    caller = _FakeCaller({"success": True, "data": _ok_response()})
    result = await _make_plugin(caller).execute(_make_ctx(_base_state(), frontend=None))
    assert result["raw_result"] == "好的，这是一句回复。"


async def test_emit_failure_does_not_break_round(monkeypatch: Any) -> None:
    """emit 抛异常 → 本轮 LLM 结果照常返回（观测出口故障不得影响对话面）。"""
    _inject_llm_config(monkeypatch)

    class _BrokenFrontend:
        async def emit(self, event: str, payload: dict[str, Any]) -> None:
            raise RuntimeError("channel closed")

    caller = _FakeCaller({"success": True, "data": _ok_response()})
    result = await _make_plugin(caller).execute(_make_ctx(_base_state(), _BrokenFrontend()))
    assert result["raw_result"] == "好的，这是一句回复。"



async def test_empty_text_round_does_not_emit(monkeypatch: Any) -> None:
    """空文本轮（空回复重试路径）不发 settled——误发会让重试期间执行中被
    误灭且不恢复（审查 MF#2 防回归）。"""
    _inject_llm_config(monkeypatch)
    frontend = _FakeFrontend()
    caller = _FakeCaller({"success": True, "data": _ok_response(text="")})
    await _make_plugin(caller).execute(_make_ctx(_base_state(), frontend))
    assert frontend.events == [], "空文本轮不得发 generation_settled"


def test_manifest_declares_task_id_state_read() -> None:
    """门控读点 task.id 必须声明于 manifest state.reads——未声明键生产恒不可见
    （静默 None）即门控失效（审查 MF#1 防回归）。"""
    manifest = json.loads((_LLM_CORE_DIR / "plugin.json").read_text(encoding="utf-8"))
    assert "task.id" in manifest["state"]["reads"]
