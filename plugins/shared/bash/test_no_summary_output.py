# @feature: FP-0.2.二 内部模块统一 manifest 化 | @ci: python-coverage
"""bash/log/input/kill 返回体不含冗余 summary 字段契约测试。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_BASH_DIR = Path(__file__).resolve().parent


def _load_bash_tool_module() -> Any:
    if str(_BASH_DIR) not in sys.path:
        sys.path.insert(0, str(_BASH_DIR))
    spec = importlib.util.spec_from_file_location("bash_tool_no_summary_test", _BASH_DIR / "tool.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bash_tool_no_summary_test"] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeProcessManager:
    def __init__(self, *, live: bool = True) -> None:
        self._live = live
        self._info = SimpleNamespace(
            status="running",
            command="echo hi",
            exit_code=None,
            metadata={"owner": "run-1"},
        )

    def get_process_info(self, _ref: Any) -> Any:
        return self._info if self._live else None

    def get_summary(self, _ref: Any) -> dict[str, Any]:
        return {
            "summary": ["should-not-leak"],
            "warnings": 1,
            "errors": 2,
            "error_lines": ["ERR: boom"],
            "latest_message": "done",
            "progress": "50%",
        }

    def get_output(self, _ref: Any) -> str:
        return "hello\n"

    def read_log(self, _ref: Any, *, owner: str | None = None) -> dict[str, Any]:
        return {
            "output": "disk output\n",
            "summary": ["disk-summary"],
            "exit_code": 0,
            "command": "echo disk",
            "owner": owner or "run-1",
        }

    async def send_input(self, _ref: Any, _text: str) -> tuple[bool, str | None]:
        return True, None

    async def terminate_process(
        self, _ref: Any, *, force: bool = False, reason: str = "agent"
    ) -> tuple[bool, str | None]:
        return True, None


class TestBashToolsOmitSummary:
    def test_compact_result_data_omits_summary(self) -> None:
        mod = _load_bash_tool_module()
        short_data = mod.BashTool._compact_result_data(
            handle="h-1",
            output="ok",
            summary_obj={"summary": ["s"], "errors": 0, "warnings": 0},
            exit_code=0,
            status="completed",
        )
        long_data = mod.BashTool._compact_result_data(
            handle="h-1",
            output="x" * (mod.BashTool.SHORT_OUTPUT_CHAR_THRESHOLD + 50),
            summary_obj={"summary": ["s"], "latest_message": "tail", "progress": "90%"},
            exit_code=None,
            status="running",
        )
        assert "summary" not in short_data
        assert "summary" not in long_data
        assert long_data["latest_message"] == "tail"

    @pytest.mark.asyncio
    async def test_log_input_kill_omit_summary(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mod = _load_bash_tool_module()
        tool = mod.BashTool()
        tool.process_manager = _FakeProcessManager(live=True)
        monkeypatch.setattr(
            tool,
            "_resolve_handle",
            lambda _inputs: SimpleNamespace(pid=123, run_id="r1", owner="run-1"),
        )

        log_mem = await tool.read_log({"handle": "h-1", "block": False})
        assert log_mem.success is True
        assert "summary" not in log_mem.output

        inp = await tool.send_input({"handle": "h-1", "text": "y\n"})
        assert inp.success is True
        assert "summary" not in inp.output

        killed = await tool.terminate({"handle": "h-1"})
        assert killed.success is True
        assert "summary" not in killed.output

        tool.process_manager = _FakeProcessManager(live=False)
        log_disk = await tool.read_log({"handle": "h-1", "block": False})
        assert log_disk.success is True
        assert "summary" not in log_disk.output
