# @feature: FP-0.2.五 审批闭环 | @ci: python-coverage
# @ac: AC-14 审批操作面选项与默认输入
"""阻塞审批的自由输入（FP-APV AC-14）：回复不是批准。

权限审批阻塞等待用户答复；操作面的默认「输入」选项提交
``response_type=answered + feedback=原文``（无 selected_option）。本文件钉死：

- 自由输入绝不按批准恢复管道（fail-closed）；
- 按拒绝裁决回收挂起簿记，回复原文作为拒绝原因回传；
- 显式选项批准路径不受影响（回归锚在 test_approval_timeout_recycle.py）。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

_SDK_DIR = Path(__file__).resolve().parents[3] / "sdk" / "src"
if str(_SDK_DIR) not in sys.path:
    sys.path.insert(0, str(_SDK_DIR))

_SHARED_ROOT = Path(__file__).resolve().parents[1]
if str(_SHARED_ROOT) not in sys.path:
    sys.path.insert(0, str(_SHARED_ROOT))


def _load_server() -> Any:
    name = "approval_free_reply_test"
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, _PLUGIN_DIR / "server.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _inject(module: Any, capability: str, handle: Any) -> None:
    original = module.plugin.get_capability
    module.plugin.get_capability = lambda n: handle if n == capability else original(n)  # type: ignore[method-assign]


class _SilentBus:
    async def notify(self, method: str, params: dict[str, Any]) -> None:  # noqa: ARG002
        return None


class _FreeReplyHi:
    """human-interaction handle：create 成功，wait 回放预设的自由输入应答。"""

    def __init__(self, wait_res: dict[str, Any]) -> None:
        self._wait_res = wait_res

    async def call(self, method: str, params: dict[str, Any]) -> Any:  # noqa: ARG002
        if method == "create":
            return {"request_id": "req-reply"}
        if method == "wait_for_choice":
            return dict(self._wait_res)
        return {}


class _Pipeline:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, method: str, params: dict[str, Any]) -> Any:
        self.calls.append((method, params))
        if method == "suspend":
            return {"status": "suspended", "run_id": "run-r", "branch_id": "main", "seq": 1}
        return {"status": "resumed", "run_id": params.get("run_id", "")}

    def resumes(self) -> list[dict[str, Any]]:
        return [p for m, p in self.calls if m == "resume"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wait_res", "expected_reason"),
    [
        (
            {"response_type": "answered", "feedback": "先别执行，改为只读检查"},
            "先别执行，改为只读检查",
        ),
        (
            {"response_type": "answered", "answers": ["先别执行，改为只读检查"]},
            "先别执行，改为只读检查",
        ),
        ({"response_type": "answered"}, "replied_without_option"),
    ],
)
async def test_free_reply_rejects_blocking_approval(
    wait_res: dict[str, Any], expected_reason: str
) -> None:
    mod = _load_server()
    pipeline = _Pipeline()
    _inject(mod, "event-bus", _SilentBus())
    _inject(mod, "human-interaction", _FreeReplyHi(wait_res))
    _inject(mod, "pipeline-executor", pipeline)

    out = await mod.create_choice(title="t", options=["批准"], run_id="run-r")

    assert out["status"] == "rejected"
    assert out["reason"] == expected_reason
    assert out["resumed"] is True
    resumes = pipeline.resumes()
    assert len(resumes) == 1
    assert resumes[0]["result"] == {"approved": False, "reason": expected_reason}
    decision = mod._decisions["req-reply"]
    assert decision["approved"] is False
    assert decision["reason"] == expected_reason
    assert "req-reply" not in mod._suspended
