# @feature: FP-0.2.〇 管道引擎 | @vision: V3 可嵌入 | @ci: python-coverage
"""{{state:context.task_id}} dynamic_vars 注入行为测试（执行侧 task_id 落位链路）。

设计契约：agent 配置 dynamic_vars.items 声明 ``任务ID: {{state:context.task_id}}``
后，prompt_build 每轮注入的 dynamic_vars 消息必须含真实任务 ID——执行 agent
凭此行把任务书 ``{{task_id}}`` 模板解析成真实 ID 落盘，不再产字面名文件
（实测 a82fe1ac592d 任务产出 ``{{task_id}}_...md`` 字面名报告的根因 = 配置
缺声明 + prompt_build 零兜底）。

行为断言（输入 → 输出，多组区分度输入 + 性质断言）：
1. 占位符解析：state 含 context.task_id → _resolve_placeholders 展开真实 ID；
   state 无该键 → 空串（零兜底契约，不注入错误锚点）；
2. 端到端：_build_dynamic_vars 产出的消息含真实任务 ID、不含任何 ``{{...}}``
   字面占位符（性质断言：替换后的注入文本不得再带字面量——字面量就是本 bug
   的事故形态）；
3. 区分度：两个不同任务 ID 各自展开为各自值（防硬编码单点拟合）。
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_THIS_DIR = Path(__file__).resolve().parent
_SHARED_DIR = Path(__file__).resolve().parents[1]  # plugins/shared/
for _d in (str(_SHARED_DIR), str(_THIS_DIR)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

from _libs.pipeline_base.plugin import PluginContext  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "prompt_build_plugin_taskid_inject", str(_THIS_DIR / "plugin.py")
)
assert _spec is not None and _spec.loader is not None  # noqa: PT018 （装载守卫对，拆开无新信息）
_mod = importlib.util.module_from_spec(_spec)
sys.modules["prompt_build_plugin_taskid_inject"] = _mod
_spec.loader.exec_module(_mod)
PromptBuildPlugin: Any = _mod.PromptBuildPlugin

DECL_ITEM = "任务ID: {{state:context.task_id}}"
TASK_IDS = ["f510aeb68000", "a82fe1ac592d"]  # 两个区分度输入（真实任务 ID 形态）


def _plugin() -> Any:
    return PromptBuildPlugin(config={})


def _ctx(state: dict[str, Any] | None = None) -> Any:
    return PluginContext(state=dict(state or {}), _services={})


class TestStatePlaceholderResolution:
    def test_resolves_to_real_task_id(self) -> None:
        """state 含 context.task_id → 占位符展开真实 ID。"""
        p = _plugin()
        for tid in TASK_IDS:
            out = asyncio.run(
                p._resolve_placeholders(_ctx({"context.task_id": tid}), DECL_ITEM)  # noqa: SLF001
            )
            assert out == f"任务ID: {tid}"

    def test_missing_state_key_resolves_empty(self) -> None:
        """state 无 context.task_id → 空串（零兜底：不注入错误锚点）。"""
        p = _plugin()
        out = asyncio.run(p._resolve_placeholders(_ctx({}), DECL_ITEM))  # noqa: SLF001
        assert out == "任务ID: "


class TestDynamicVarsEndToEnd:
    def test_injected_message_contains_real_id_no_literal(self) -> None:
        """端到端：声明在位 → 注入消息含真实任务 ID 且无任何 {{...}} 字面占位符。"""
        p = _plugin()
        p._config = {"dynamic_vars": ["{{timestamp}}", DECL_ITEM]}
        for tid in TASK_IDS:
            msg = asyncio.run(
                p._build_dynamic_vars(
                    _ctx({"context.dynamic_vars": ["{{timestamp}}", DECL_ITEM], "context.task_id": tid})
                )
            )
            assert msg is not None
            content = msg["content"]
            assert isinstance(content, str)
            # 行为断言 1：真实任务 ID 在注入文本里
            assert tid in content
            # 性质断言（本 bug 的事故形态）：注入文本不得残留字面占位符
            assert "{{state:context.task_id}}" not in content
            assert "{{task_id}}" not in content

    def test_without_declaration_no_task_id_line(self) -> None:
        """对照：未声明（历史缺配形态）→ 注入消息不含任务 ID 行（重现事故根因面）。"""
        p = _plugin()
        msg = asyncio.run(
            p._build_dynamic_vars(
                _ctx({"context.dynamic_vars": ["{{timestamp}}"], "context.task_id": TASK_IDS[0]})
            )
        )
        assert msg is not None
        content = msg["content"]
        assert TASK_IDS[0] not in content
