# @feature: FP-0.2.多端同步 2b sync_agent | @ci: python-coverage
"""sync_agent 捕获步 `state.reads` 尾部切片回归（切片投喂契约）。

invoker 按 manifest `state.reads` 切片投喂（kernel/crates/invoker/src/shared.rs
`state_feed_payload`：声明非空 → 控制键白名单 ∪ 声明键切片；未声明键插件永远
读不到，静默缺省无任何日志）。

1.10.1 起声明 `messages_tail:64`（不再全量 messages）：捕获步 diff 以
「seen 指纹集跨轮持久 + 尾部窗口」承载——每轮新增消息恒在尾部（LLM 轮
2 条/轮），64 条尾部覆盖增量。本回归锁两件事：
1. 机械扫描 agent_core.py + capture.py 全部 `state.get(<字面量>)` 读取点 ∈
   reads ∪ 控制键白名单 ∪ TASK_STATE_KEYS（漏声明即静默，故须静态锁）；
2. 行为面：按 manifest 声明切片投喂（messages 只给尾部 64 条），捕获步的
   增量 diff（首轮边界 + 后续轮只捕新增）与任务漂移捕获必须照常工作。

控制键白名单镜像自 STATE_SLICE_CONTROL_KEYS（shared.rs），漂移时以 Rust 侧
为真源同步本表（与 duplicate_check/test_state_reads_declaration.py 同款）。
时序/装配面与 test_agent_core 同款（注入 fake clock / 记录桩，零真睡）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from agent_core import AgentConfig, SyncAgentEngine
from agent_state import AgentStateStore
from capture import TASK_STATE_KEYS
from outbox_store import OutboxStore

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PLUGIN_DIR = _REPO_ROOT / "plugins" / "shared" / "sync_agent"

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

_TAIL_KEY = "messages_tail:64"


def _manifest_reads_raw() -> list[str]:
    manifest = json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
    reads = (manifest.get("state") or {}).get("reads") or []
    assert reads, "state.reads 已声明（非空声明 = 切片投喂前提），不得回退全量"
    return reads


def _manifest_reads() -> set[str]:
    reads = _manifest_reads_raw()
    assert "messages" not in reads, (
        "裸 messages = 全轨道投喂（装机 4f842e768aca 实测轨道膨胀至 110 万字符、"
        "post 组 35~50s/轮的投喂面根因），必须用 messages_tail:N 尾部切片"
    )
    # 切片条目形态归一：messages_tail:N 投喂键仍是 messages（尾部 N 条）。
    return {"messages" if r.startswith("messages_tail:") else r for r in reads}


def _slice_feed(full_state: dict[str, Any]) -> dict[str, Any]:
    """按内核切片契约组装投喂 state（控制键白名单 ∪ 声明键；缺键省略）。"""
    out: dict[str, Any] = {k: full_state[k] for k in _CONTROL_KEYS if k in full_state}
    for entry in _manifest_reads_raw():
        if entry.startswith("messages_tail:"):
            n = int(entry.split(":", 1)[1])
            if isinstance(full_state.get("messages"), list):
                out["messages"] = full_state["messages"][-n:] if n else []
        elif entry in full_state:
            out[entry] = full_state[entry]
    return out


class TestReadsDeclaration:
    """机械扫描：插件源码的每个 state 读取点必须在切片可见面内。"""

    def test_all_state_reads_declared(self) -> None:
        reads = _manifest_reads()
        used: set[str] = set()
        for name in ("agent_core.py", "capture.py"):
            source = (_PLUGIN_DIR / name).read_text(encoding="utf-8")
            used |= set(_STATE_GET.findall(source))
            used |= set(_STATE_GET_SQ.findall(source))
        undeclared = sorted(used - reads - _CONTROL_KEYS)
        assert undeclared == [], (
            "以下读取键未在 manifest state.reads 声明（切片投喂下恒读不到，"
            f"行为静默降级）: {undeclared}"
        )

    def test_task_keys_reads_match_capture_constants(self) -> None:
        """task.* 读取常量（TASK_STATE_KEYS）与 manifest 声明逐键一致：
        漂移任一侧 = 捕获步静默丢任务域（快照按 `k in state` 过滤）。"""
        reads = _manifest_reads()
        missing = sorted(set(TASK_STATE_KEYS) - reads)
        assert missing == [], f"TASK_STATE_KEYS 有键未声明: {missing}"


class TestCaptureStepUnderSliceFeed:
    """行为面：尾部 64 条切片投喂下，捕获步照常工作（全量依赖回潮即红）。"""

    def _engine(self, tmp_path: Path) -> SyncAgentEngine:
        cfg = AgentConfig(
            relay_url="http://relay.test/ext/sync_relay",
            token="tok-a",
            device_id="desktop-a",
            device_tier="desktop",
            app_version="1.0.0",
            watch_root=tmp_path / "config",
            poll_interval_secs=1.0,
            heartbeat_interval_secs=30.0,
        )
        (tmp_path / "config").mkdir(exist_ok=True)
        return SyncAgentEngine(
            cfg,
            state=AgentStateStore(tmp_path / "state.db"),
            outbox=OutboxStore(tmp_path / "outbox.jsonl"),
            post_json=_stub_post,
            get_json=_stub_get,
        )

    def _state(self, total: int, extra: int = 0) -> dict[str, Any]:
        """管道真实形态 state：total 条历史 + extra 条本轮新增（尾缀）。"""
        messages = [
            {"role": "assistant", "content": f"历史轮 {idx}", "seq": 2 * idx + 1}
            for idx in range(total)
        ]
        messages += [
            {"role": "assistant", "content": f"本轮新增 {idx}", "seq": 2 * total + idx + 1}
            for idx in range(extra)
        ]
        return {
            "pipeline_id": "bca69acbfeec",
            "session_id": "thread-test",
            "messages": messages,
            "task.id": "bca69acbfeec",
            "task.status": "running",
            "task.goal": "审查",
            "task.description": "审查方案",
            "task.acceptance_criteria": "{}",
            "task.created_at": "2026-11-24T01:54:56+00:00",
        }

    def _message_events(self, engine: SyncAgentEngine) -> list[dict[str, Any]]:
        batch = engine._outbox.peek(500)
        return [e for e in batch if e.get("asset_type") == "message"]

    def test_first_attach_captures_tail_edge_then_only_fresh(self, tmp_path: Path) -> None:
        """首轮边界（诚实降级）：管道深于窗口时首挂只捕尾部 64 条；下一轮
        2 条新增 → 恰捕 2 条（seen 指纹集持久，旧消息不重发）。"""
        engine = self._engine(tmp_path)
        engine.capture_step(_slice_feed(self._state(total=100)))

        first = self._message_events(engine)
        assert len(first) == 64, f"首挂边界应恰好捕获尾部 64 条，实得 {len(first)}"

        engine.capture_step(_slice_feed(self._state(total=100, extra=2)))
        second = self._message_events(engine)
        assert len(second) == 64 + 2, f"增量轮应只新增 2 条，实得 {len(second) - 64}"

    def test_no_new_round_emits_zero(self, tmp_path: Path) -> None:
        """无新增轮（last_fp/count 未变）零事件——热缓存触发不因尾长恒定失效。"""
        engine = self._engine(tmp_path)
        engine.capture_step(_slice_feed(self._state(total=100, extra=2)))
        before = len(self._message_events(engine))
        engine.capture_step(_slice_feed(self._state(total=100, extra=2)))
        assert len(self._message_events(engine)) == before, "同内容轮不得重发消息事件"

    def test_task_drift_captured_from_declared_keys(self, tmp_path: Path) -> None:
        """任务漂移捕获在切片投喂下照常（task.* 均在声明面内）。"""
        engine = self._engine(tmp_path)
        engine.capture_step(_slice_feed(self._state(total=80)))
        batch = engine._outbox.peek(500)
        assert any(e.get("asset_type") == "task" for e in batch), "首轮任务快照必须入队"
        before = len(engine._outbox.peek(500))
        engine.capture_step(_slice_feed(self._state(total=80)))
        assert len(engine._outbox.peek(500)) == before, "task.* 未漂移零事件"


async def _stub_post(url: str, token: str, payload: dict[str, Any]) -> None:
    """注入桩：捕获步不触发上行面，签名对齐即可。"""


async def _stub_get(url: str, token: str) -> dict[str, Any]:
    """注入桩：捕获步不触发下行面，签名对齐即可。"""
    return {}
