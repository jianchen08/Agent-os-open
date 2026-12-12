# @feature: FP-0.2.〇 管道引擎与插件执行模型 | @vision: V3 可嵌入 | @ci: python-coverage
"""task_reminder server.py 适配层测试——execute 工具入口与生命周期钩子。

server.py 是纯接口适配层：把 MCP 工具调用翻译成 TaskReminder.execute 的
PluginContext/OutputResult 信封（core 型 dict 与 PluginResult 两形态都要能回传）。
本文件覆盖：

1. execute 工具入口：dict 返回（pending→running 推进走 core 分支）、
   OutputResult 返回（state_updates/skip_remaining 展开）、config 覆盖传入；
2. on_load 预热单例、on_unload 清缓存；
3. get_instance 单例缓存复用（同实例对象）。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_DIR = Path(__file__).resolve().parent
_SHARED = _DIR.parents[0]  # plugins/shared/

for _d in [_DIR, _SHARED]:
    if str(_d) not in sys.path:
        sys.path.insert(0, str(_d))


def _load_server() -> Any:
    """按显式路径加载 server.py（裸名 server 全车道共跑会被劫持）。

    先逐出陈旧裸名 `plugin`：server.py 顶层 `from plugin import TaskReminder`
    走 sys.modules 缓存——共跑车道里其他插件的测试（如 prompt_build）会把
    自身 plugin.py 装进裸名缓存，不逐出则劫持到错误实现上 ImportError。
    """
    sys.modules.pop("plugin", None)
    mod_name = "task_reminder_server_test"
    spec = importlib.util.spec_from_file_location(mod_name, str(_DIR / "server.py"))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestExecuteToolEntry:
    async def test_dict_result_passthrough(self) -> None:
        """pending 状态 → 插件返回 OutputResult（仅 state_updates），信封原样展开。"""
        srv = _load_server()
        resp = await srv.task_reminder_execute(
            state={
                # task.id 出生协议必写（ADR 2026-11-06 D5 N3：pending 推进门
                # 只作用于任务管道）
                "task.id": "task-x",
                "task.status": "pending", "iteration": 1, "raw_tool_calls": [], "raw_result": "",
            },
        )
        # llm_call 轮（create_initial_state 补 core_type）经包装层幂等推进产出基线
        assert resp == {"state_updates": {
            "task.status": "running",
            "reminder_seen_result_fp": "da39a3ee5e6b4b0d3255bfef95601890afd80709",  # sha1("")
        }}

    async def test_output_result_expands_state_updates(self) -> None:
        """L2 纯文本无子任务 → OutputResult 展开 state_updates（回 LLM 经状态键）。"""
        srv = _load_server()
        resp = await srv.task_reminder_execute(
            state={
                "task.id": "task-x",
                "task.status": "running",
                "agent_level": "L2",
                "core_type": "llm_call",
                "iteration": 1,
                "raw_tool_calls": [],
                "raw_result": "阶段性输出",
                "messages": [],
            },
        )
        assert "evaluate_reminder_count" in resp["state_updates"]
        assert resp["state_updates"].get("_has_new_llm_input") is True
        assert "route_signal" not in resp

    async def test_skip_remaining_flag_propagates(self) -> None:
        """OutputResult.skip_remaining=True → 信封带 skip_remaining。"""
        srv = _load_server()
        # 用不可达的自定义 result 形状：直接把 get_instance 换成假插件验证信封展开
        fake = _FakeOutput()
        orig = srv.reminder_get_instance
        srv.reminder_get_instance = lambda: fake  # type: ignore[method-assign]
        try:
            resp = await srv.task_reminder_execute(state={"task.id": "t", "task.status": "running"})
        finally:
            srv.reminder_get_instance = orig  # type: ignore[method-assign]
        assert resp["state_updates"] == {"k": "v"}
        assert "route_signal" not in resp
        assert resp["skip_remaining"] is True

    async def test_config_override_passed_to_plugin(self) -> None:
        """config 参数传入 PluginContext（构造单例时也带）。"""
        srv = _load_server()
        seen: dict[str, Any] = {}

        class _Recording:
            async def execute(self, ctx: Any) -> Any:
                seen["config"] = ctx.config
                from _libs.pipeline_base.plugin import OutputResult

                return OutputResult(state_updates={})

        orig = srv.reminder_get_instance
        srv.reminder_get_instance = lambda: _Recording()  # type: ignore[method-assign]
        try:
            await srv.task_reminder_execute(state={"task.id": "t"}, config={"max_reminders": 3})
        finally:
            srv.reminder_get_instance = orig  # type: ignore[method-assign]
        assert seen["config"] == {"max_reminders": 3}


class _FakeOutput:
    """伪造 OutputResult 形状（验证信封展开只携带状态与跳过标志）。"""

    def __init__(self) -> None:
        self.state_updates = {"k": "v"}
        self.skip_remaining = True

    async def execute(self, ctx: Any) -> Any:
        return self


class TestLifecycleHooks:
    async def test_on_load_preheats_and_unload_clears_cache(self) -> None:
        srv = _load_server()
        await srv._on_load({})
        first = srv.reminder_get_instance()
        assert first is srv.reminder_get_instance()  # 预热 + 单例缓存
        await srv._reminder_on_unload({})
        second = srv.reminder_get_instance()
        assert second is not first  # 缓存已清，重新构建

    async def test_get_instance_reads_plugin_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        srv = _load_server()
        monkeypatch.setattr(srv.plugin, "get_config", lambda: {"max_reminders": 7})
        inst = srv.reminder_get_instance()
        assert inst._default_max_reminders == 7


class TestNamedStepRegistration:
    def test_declared_steps_match_sdk_step_table(self) -> None:
        """manifest 声明的步骤名 == SDK steps 表（具名步骤的调用面）。

        步骤名 ≠ 插件 id 时内核按 manifest 具名分发到 SDK steps 表：只在
        tool 面注册而 steps 表缺席，调用即 STEP_NOT_FOUND。
        """
        srv = _load_server()
        manifest = json.loads((_DIR / "plugin.json").read_text(encoding="utf-8"))
        declared = sorted(s["name"] for s in manifest["capabilities"].get("steps", []))
        assert declared, "task_service 须至少声明一个具名步骤"
        assert srv.plugin.get_declared_steps() == declared


class TestVerdictPlaneWiring:
    def test_setup_injects_judgment_plane_into_tool_module(self) -> None:
        """装配期把判定面模块注入管理面（tool.py 不直接 import 判定面）。"""
        srv = _load_server()
        srv.tool_mod.set_verdict_plane(None)
        srv._setup_eval_executor()
        assert srv.tool_mod._verdict() is srv.verdict_plane
