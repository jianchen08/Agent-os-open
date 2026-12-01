# @feature: FP-0.2.五 | @ci: python-coverage
"""manifest state.writes 声明与代码写面漂移守卫（2026-11-22 装机实证回归）。

背景实证（装机 kernel.log 2026-11-22，2 次 + 全历史静默）：human 插件经
pipeline-state.update 持久化审批 ticket（``approval.tickets.<id>`` /
``approval.inbox_rev`` / 消费标记 ``...``.consumed_at``），但 manifest 从未
声明 ``state.writes``——内核声明制校验 fail-closed 全量拒绝，审批 ticket
持久化自功能上线起从未成功过（卡仍弹属设计内降级，state 面静默丢失）。

契约两条：
1. manifest 必须声明 ``state.writes``（声明制 fail-closed 世界里，无声明 =
   无持久写权限）；
2. 声明必须覆盖代码实际写下的每一个 ``approval.*`` 键字面量（含 f-string
   组合键——截到首个 ``{`` 按前缀核对），防止后续加键忘声明再度静默丢写。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
_SOURCES = ("service.py", "server.py")

# 已知运行时组合键形态：代码字面量截到 { 后的前缀 → 声明须以其 .* 通配覆盖
_COMPOSED_PREFIXES = ("approval.tickets.",)


def _manifest() -> dict:
    return json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))


def _declared_writes() -> list[str]:
    state = _manifest().get("state") or {}
    writes = state.get("writes")
    assert isinstance(writes, list), (
        "human 插件 manifest 缺 state.writes 声明——声明制校验下无声明=无持久写权限，"
        "审批 ticket 持久化会被内核全量拒绝（2026-11-22 实证）"
    )
    assert writes, "state.writes 声明为空列表——等同未声明，写面仍会被 fail-closed 拒绝"
    return writes


def _covered(key: str, writes: list[str]) -> bool:
    for w in writes:
        if w.endswith(".*"):
            if key.startswith(w[: -len("*")]):
                return True
        elif w == key:
            return True
    return False


def _written_key_literals() -> list[str]:
    """收集源码里 approval.* 写面键字面量（f-string 组合键截到 { 按前缀核对）。

    按行上下文排除非 state 面：``_emit("approval.taken")`` 是结算广播事件名、
    ``@plugin.step("approval.fold")`` 是管道步骤名——两者与 pipeline-state 键
    共用 approval. 命名空间但语义不同（事件走 ws 广播、步骤走管道装配）。
    """
    keys: set[str] = set()
    pat = re.compile(r"[\"'](approval\.[A-Za-z0-9_.{}]*)[\"']")
    for name in _SOURCES:
        for line in (_PLUGIN_DIR / name).read_text(encoding="utf-8").splitlines():
            if "_emit(" in line or "plugin.step(" in line:
                continue
            for m in pat.finditer(line):
                keys.add(m.group(1).split("{", 1)[0])
    return sorted(keys)


def test_manifest_declares_state_writes() -> None:
    """契约 1：state.writes 在位（红→绿回归锚）。"""
    assert _declared_writes()


def test_declarations_cover_all_written_keys() -> None:
    """契约 2：每个代码写面键字面量都被声明覆盖（精确或前缀通配）。"""
    writes = _declared_writes()
    literals = _written_key_literals()
    assert literals, "源码扫描零 approval.* 键——扫描判据失效"
    uncovered = [k for k in literals if not _covered(k, writes)]
    # 组合键（截到 { 的前缀）须有对应 .* 通配声明
    for prefix in _COMPOSED_PREFIXES:
        assert any(w.rstrip("*") == prefix for w in writes), f"组合键前缀 {prefix} 缺 .* 通配声明（现声明：{writes}）"
    assert not uncovered, f"写面键未被 state.writes 覆盖（内核将 fail-closed 拒绝）：{uncovered}"


@pytest.mark.parametrize(
    "key", ["approval.inbox_rev", "approval.tickets.abc123", "approval.tickets.abc123.consumed_at"]
)
def test_runtime_key_shapes_covered(key: str) -> None:
    """运行时真实键形态（含 consumed_at 标记键）逐个过声明面。"""
    assert _covered(key, _declared_writes())
