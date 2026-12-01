# @feature: FP-0.2.〇 管道引擎与插件执行模型 | @ci: python-coverage
"""todo_track `state.reads` 声明完备性 + 尾部切片回归（切片投喂契约）。

invoker 按 manifest `state.reads` 切片投喂（kernel/crates/invoker/src/shared.rs
`state_feed_payload`：声明非空 → 控制键白名单 ∪ 声明键切片；未声明键插件永远
读不到，静默缺省无任何日志）。

1.2.36 起声明 `messages_tail:24`（不再全量 messages）：extract 消费面=尾条
assistant（_last_assistant_text）+ 一次性自愈重放窗口=近 10 条 assistant
（_TODO_REPLAY_WINDOW），LLM 轮节奏 1 assistant+1 动态变量 user/轮，24 条
尾部覆盖重放窗口。本回归锁两件事：
1. 机械扫描 plugin.py 全部 `state.get(<字面量>)` 读取点 ∈ reads ∪ 控制键
   白名单（漏声明即静默，故须静态锁）；
2. 行为面：按 manifest 声明切片投喂（messages 只给尾部 24 条），extract 的
   尾条 assistant 解析与一次性自愈重放都必须照常工作——全量依赖回潮
   （改回裸 messages 或消费面越出窗口）时本用例红。

控制键白名单镜像自 STATE_SLICE_CONTROL_KEYS（shared.rs），漂移时以 Rust 侧
为真源同步本表（与 duplicate_check/test_state_reads_declaration.py 同款）。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_DIR = Path(__file__).resolve().parent
_SHARED = _DIR.parents[0]  # plugins/shared/

for _d in (str(_DIR), str(_SHARED)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

# kernel/crates/invoker/src/shared.rs STATE_SLICE_CONTROL_KEYS（恒带控制键）。
_CONTROL_KEYS = {
    "pipeline_id",
    "session_id",
    "thread_id",
    "message_id",
    "run_id",
    "task_id",
    "workspace",
    "conversation_mode",
    "core_type",
    "core_plugin",
    "suspended",
    "ended",
    "next_phase",
    "agent.id",
    "model_tier",
    "agent_level",
}

_STATE_GET = re.compile(r'\bstate\.get\(\s*"([^"]+)"')
_STATE_GET_SQ = re.compile(r"\bstate\.get\(\s*'([^']+)'")


def _manifest() -> dict[str, Any]:
    return json.loads((_DIR / "plugin.json").read_text(encoding="utf-8"))


def _manifest_reads() -> set[str]:
    reads = (_manifest().get("state") or {}).get("reads") or []
    assert reads, "state.reads 已声明（非空声明 = 切片投喂前提），不得回退全量"
    assert "messages" not in reads, (
        "裸 messages = 全轨道投喂（装机 4f842e768aca 实测轨道膨胀至 110 万字符、"
        "post 组 35~50s/轮的投喂面根因），必须用 messages_tail:N 尾部切片"
    )
    # 切片条目形态归一：messages_tail:N 投喂键仍是 messages（尾部 N 条）。
    return {"messages" if r.startswith("messages_tail:") else r for r in reads}


def _slice_feed(full_state: dict[str, Any], reads: set[str]) -> dict[str, Any]:
    """按内核切片契约组装投喂 state（控制键白名单 ∪ 声明键；缺键省略）。"""
    out: dict[str, Any] = {k: full_state[k] for k in _CONTROL_KEYS if k in full_state}
    for entry in (_manifest().get("state") or {}).get("reads") or []:
        if entry.startswith("messages_tail:"):
            n = int(entry.split(":", 1)[1])
            if isinstance(full_state.get("messages"), list):
                out["messages"] = full_state["messages"][-n:] if n else []
        elif entry in full_state:
            out[entry] = full_state[entry]
    return out


def _load_plugin_module() -> Any:
    mod_name = "todo_track_state_reads_test"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, _DIR / "plugin.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _llm_round_messages(rounds: int) -> list[dict[str, Any]]:
    """LLM 轮节奏形态：每轮 1 assistant + 1 动态变量 user（1.2.36 口径）。"""
    messages: list[dict[str, Any]] = []
    for idx in range(rounds):
        messages.append({"role": "assistant", "content": f"第 {idx} 轮正文"})
        messages.append({"role": "user", "content": f"<dynamic_vars>轮 {idx}</dynamic_vars>"})
    return messages


class TestReadsDeclaration:
    """机械扫描：plugin.py 的每个 state 读取点必须在切片可见面内。"""

    def test_all_state_reads_declared(self) -> None:
        reads = _manifest_reads()
        source = (_DIR / "plugin.py").read_text(encoding="utf-8")
        used: set[str] = set(_STATE_GET.findall(source))
        used |= set(_STATE_GET_SQ.findall(source))
        undeclared = sorted(used - reads - _CONTROL_KEYS)
        assert undeclared == [], (
            "以下读取键未在 manifest state.reads 声明（切片投喂下恒读不到，"
            f"行为静默降级）: {undeclared}"
        )

    def test_replay_window_fits_tail(self) -> None:
        """自愈重放窗口（10 条 assistant）必须被尾部切片覆盖：24 条尾部 =
        12 轮 × (1 assistant + 1 user)，≥ 窗口需求；改窗口须同步改 tail。"""
        mod = _load_plugin_module()
        tail_n = next(
            int(r.split(":", 1)[1])
            for r in (_manifest().get("state") or {}).get("reads") or []
            if r.startswith("messages_tail:")
        )
        assert tail_n >= mod._TODO_REPLAY_WINDOW * 2, (
            f"_TODO_REPLAY_WINDOW={mod._TODO_REPLAY_WINDOW} 需 ≥2×窗口的尾部"
            f"（assistant+user 交替），当前 tail={tail_n}"
        )


class TestExtractUnderSliceFeed:
    """行为面：尾部 24 条切片投喂下，extract 照常工作（全量依赖回潮即红）。"""

    def _extract(self, rounds: int) -> dict[str, Any]:
        mod = _load_plugin_module()
        plugin = mod.TodoTrackPlugin()
        full_state: dict[str, Any] = {
            "pipeline_id": "bca69acbfeec",
            "messages": _llm_round_messages(rounds),
            "prompt.dynamic_vars": {"content": "<dynamic_vars>占位</dynamic_vars>"},
        }
        # 尾条 assistant 带清单操作（深度超窗口，验证尾部投喂取得到最新轮）。
        full_state["messages"][-2] = {
            "role": "assistant",
            "content": "- [ ] 新需求条目甲\n- [ ] 新需求条目乙",
        }
        return asyncio.run(plugin.extract(_slice_feed(full_state, _manifest_reads())))

    def test_tail_feed_extracts_latest_assistant_ops(self) -> None:
        updates = self._extract(rounds=40)
        text = updates.get("context.todo_text", "")
        assert "新需求条目甲" in text
        assert "新需求条目乙" in text

    def test_heal_replay_rebuilds_from_tail_window(self) -> None:
        """状态版本过期（一次性自愈路径）：近轮 assistant 重放须在尾部切片
        投喂下照常重建基座（窗口=近 10 条 assistant，全在 tail 内）。"""
        mod = _load_plugin_module()
        plugin = mod.TodoTrackPlugin()
        full_state: dict[str, Any] = {
            "pipeline_id": "bca69acbfeec",
            "messages": _llm_round_messages(rounds=40),
            "context.todo_state_v": 0,  # 过期 → 触发一次性自愈重放
            "context.todo_text": "",
            "prompt.dynamic_vars": {"content": "<dynamic_vars>占位</dynamic_vars>"},
        }
        # 近 10 条 assistant 各带一条待办（重放窗口内），窗口外历史不带。
        msgs = full_state["messages"]
        for idx in range(10):
            msgs[-(2 * idx + 2)] = {
                "role": "assistant",
                "content": f"- [ ] 近轮条目{idx}",
            }
        updates = asyncio.run(plugin.extract(_slice_feed(full_state, _manifest_reads())))
        assert updates.get("context.todo_state_v") == mod._TODO_STATE_VERSION
        for idx in range(10):
            assert f"近轮条目{idx}" in updates.get("context.todo_text", "")
