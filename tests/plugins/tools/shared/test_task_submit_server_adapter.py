# @feature: FP-MIGR 模式体系测试补标 | @ci: python-coverage
# @feature: 模式体系P2 编排运行面 | @ci: python-coverage
"""task_submit 工具适配层（tasks/server.py）失败载荷契约测试。

C4/三插件合并（2026-12-10，74387048c）后适配层真身 =
plugins/shared/tasks/server.py（原 task_submit/server.py 随目录退役）。
信封契约保持合并前扁平形态（4522028de 恢复）：成功 = output 原样返回；
失败 = 显式 success=False + error/error_code + metadata 键展平随行。
内核可见载荷链：handler 返回值（dict）→ SDK server 序列化 → 内核 invoker
normalize_mcp_tool_result ②-b 按显式 success 键分流、metadata 随行。

契约（断扁平 dict = 内核实际消费形状）：
- 失败显式 success=False（内核归一化只认显式 success 键——无该键的载荷
  会被包成 success=true 信封，tasks/http_api 等按 success 判定的消费方会把
  拒绝载荷当成功 data）；
- error_code 与结构化 metadata 透传、可编程消费（H3/M2：编排键不存在/
  完备性失败等错误携 {missing_fields, orchestration_key, suggestion,
  available_orchestrations}——错误是值，不只给人读文本；metadata 键位
  展平进载荷顶层，与合并前 task_submit/server.py 逐键同构）；
- 成功路径 output 原样、无错误键混入。

装配同车道先例（test_task_submit_orchestration.py 等）：importlib 显式路径
唯一模块名 + 裸名闭包逐出/还原（tasks/server.py 裸名依赖清单与
plugins/shared/tasks/test_server_adapter.py 同源）。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[4]
_TASKS_DIR = _REPO_ROOT / "plugins" / "shared" / "tasks"
_SHARED_ROOT = _REPO_ROOT / "plugins" / "shared"
for _d in (str(_SHARED_ROOT), str(_TASKS_DIR)):
    if str(_d) not in sys.path:
        sys.path.insert(0, str(_d))

# tasks/server.py 模块导入闭包的平铺裸名（合宿/测试语境下可能被其他插件或
# 先前收集文件的同名模块占据槽位）：装载前逐出、装载后还原（tasks 域
# test_server_adapter 同款清单，另含 server.py 顶部 tasks 独占平铺件）。
# tasks.service 等 tasks 命名空间包与裸名同权逐出/还原，防跨例模块代际残留。
_EVICT_NAMES = (
    "task_types",
    "state_machine",
    "storage",
    "service",
    "timer_manager",
    "agents_types",
    "enum_utils",
    "workspace",
    "service_access",
    "_task_cleanup",
    "_task_crud",
    "_task_state",
    "server",
    "events",
    "http_api",
    "submit_tool",
    "task_reminder_impl",
    "tool",
    "acceptance",
    "tasks",
    "tasks.service",
    "tasks.service_access",
)

_SERVER_MOD: Any = None


def _load_server() -> Any:
    """装载 tasks/server.py（唯一模块名，进程内缓存一次，跑序无关）。"""
    global _SERVER_MOD
    if _SERVER_MOD is not None:
        return _SERVER_MOD
    mod_name = "task_submit_server_adapter_test"
    if mod_name in sys.modules:
        _SERVER_MOD = sys.modules[mod_name]
        return _SERVER_MOD
    # 装载前把 tasks 目录推到 sys.path 最前：server.py 顶部裸名
    # `import tool` / `import submit_tool` 等解析到 tasks 权威位，不被
    # task/tool.py 等竞争件截胡（bootstrap_plugin 亦注入，此处显式置前
    # 保证测试语境下的解析序）。
    while str(_TASKS_DIR) in sys.path:
        sys.path.remove(str(_TASKS_DIR))
    sys.path.insert(0, str(_TASKS_DIR))
    evicted: dict[str, ModuleType] = {}
    for name in _EVICT_NAMES:
        if name in sys.modules:
            evicted[name] = sys.modules.pop(name)
    spec = importlib.util.spec_from_file_location(mod_name, _TASKS_DIR / "server.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[mod_name]
        raise
    finally:
        for name, mod in evicted.items():
            sys.modules[name] = mod
    _SERVER_MOD = module
    return module


class _FakeTool:
    """execute 返回预置结果的工具替身（server 适配层不触达真实闸门）。"""

    def __init__(self, result: Any) -> None:
        self._result = result
        self.seen_inputs: dict[str, Any] | None = None

    async def execute(self, inputs: dict[str, Any]) -> Any:
        self.seen_inputs = inputs
        return self._result


async def test_failure_payload_carries_structured_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H3 结构化错误随载荷透传：显式 success=False + error/error_code +
    结构化 metadata（内核 ②-b 按 success 分流、metadata 随行，可编程消费）。"""
    from agentos_plugin_sdk import create_failure_result

    fake = _FakeTool(
        create_failure_result(
            error="编排键不存在: mode_writing/nope。当前可用编排: ['autonomous']",
            error_code="ORCHESTRATION_KEY_NOT_FOUND",
            metadata={
                "action": "task_submit",
                "orchestration_key": "mode_writing/nope",
                "available_orchestrations": ["autonomous"],
            },
        )
    )
    srv = _load_server()
    monkeypatch.setattr(srv, "submit_tool", SimpleNamespace(TaskSubmitTool=lambda: fake))
    out = await srv.task_submit(goal_title="t", goal_description="d")
    # 扁平失败信封：metadata 键位展平进载荷顶层（合并前 task_submit 逐键同构）。
    payload = out
    assert payload["success"] is False
    assert payload["error_code"] == "ORCHESTRATION_KEY_NOT_FOUND"
    assert payload["action"] == "task_submit"
    assert payload["orchestration_key"] == "mode_writing/nope"
    assert payload["available_orchestrations"] == ["autonomous"]
    assert "mode_writing/nope" in payload["error"]
    # 入参原样进 execute（schema 展开 kwargs）
    assert fake.seen_inputs == {"goal_title": "t", "goal_description": "d"}


async def test_failure_payload_carries_completeness_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M2 完备性错误结构：{missing_fields, orchestration_key, suggestion}。"""
    from agentos_plugin_sdk import create_failure_result

    fake = _FakeTool(
        create_failure_result(
            error="初始输入不完备",
            error_code="INCOMPLETE_INITIAL_INPUTS",
            metadata={
                "missing_fields": ["tool_ids"],
                "orchestration_key": "autonomous",
                "suggestion": "补齐后重提",
            },
        )
    )
    srv = _load_server()
    monkeypatch.setattr(srv, "submit_tool", SimpleNamespace(TaskSubmitTool=lambda: fake))
    out = await srv.task_submit(goal_title="t", goal_description="d")
    payload = out
    assert payload["success"] is False
    assert payload["error_code"] == "INCOMPLETE_INITIAL_INPUTS"
    assert payload["missing_fields"] == ["tool_ids"]
    assert payload["orchestration_key"] == "autonomous"
    assert payload["suggestion"] == "补齐后重提"


async def test_success_returns_output_verbatim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成功路径原样返回 output（data dict），无错误键混入。"""
    from agentos_plugin_sdk import create_success_result

    fake = _FakeTool(
        create_success_result(
            data={"task_id": "abcdef123456", "status": "running"},
            metadata={"action": "task_submit"},
        )
    )
    srv = _load_server()
    monkeypatch.setattr(srv, "submit_tool", SimpleNamespace(TaskSubmitTool=lambda: fake))
    out = await srv.task_submit(goal_title="t", goal_description="d")
    assert out == {"task_id": "abcdef123456", "status": "running"}
    assert "success" not in out
    assert "error" not in out
    assert "error_code" not in out


async def test_plain_failure_keeps_legacy_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无 error_code/metadata 的失败仍显式 success=False（成败只认该键）。"""
    from agentos_plugin_sdk import create_failure_result

    fake = _FakeTool(create_failure_result(error="必须提供 goal（含 title 字段）"))
    srv = _load_server()
    monkeypatch.setattr(srv, "submit_tool", SimpleNamespace(TaskSubmitTool=lambda: fake))
    out = await srv.task_submit(goal_title="t", goal_description="d")
    assert out == {"success": False, "error": "必须提供 goal（含 title 字段）"}
    assert "error_code" not in out
    assert "metadata" not in out
