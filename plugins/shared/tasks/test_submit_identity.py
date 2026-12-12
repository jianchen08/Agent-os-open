# @feature: FP-0.2.〇 管道引擎与插件执行模型(内核地基) | @ci: python-coverage
"""submit_identity 纯函数簇分支全量直测。

五函数（拓扑提示 / 短 id 映射 / 短 id 解析 / 继承源解析 / 退役参数探测）
自 submit_tool 拆出后的行为回归锁：每函数 ≥2 组有区分度输入 + 字面期望，
分支全量覆盖（含空串、嵌套 dict、无命中等边界）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_TE_DIR = Path(__file__).resolve().parent
if str(_TE_DIR) not in sys.path:
    sys.path.insert(0, str(_TE_DIR))

import submit_identity  # noqa: E402 — 同插件平铺模块（本文件专测对象）


def test_topology_hint_worktree_plain_and_missing() -> None:
    assert submit_identity._inherit_topology_hint({"mode": "worktree"}) == "worktree"
    assert submit_identity._inherit_topology_hint({"mode": "plain"}) == "plain"
    assert submit_identity._inherit_topology_hint({}) == "plain"


def test_short_id_truncate_passthrough_and_empty() -> None:
    assert submit_identity._short_id("a1b2c3d4e5f67890") == "a1b2c3d4e5f6"
    assert submit_identity._short_id("a1b2c3d4e5f6") == "a1b2c3d4e5f6"
    assert submit_identity._short_id("") == ""


@pytest.mark.asyncio
async def test_resolve_short_id_empty_candidate_passthrough() -> None:
    assert await submit_identity._resolve_short_id([{"pipeline_id": "x1"}], "") == ""


@pytest.mark.asyncio
async def test_resolve_short_id_owned_exact_hit_passthrough() -> None:
    rows = [{"pipeline_id": "zzz999", "task.owned.a1b2c3d4e5f6.status": "completed"}]
    assert await submit_identity._resolve_short_id(rows, "a1b2c3d4e5f6") == "a1b2c3d4e5f6"


@pytest.mark.asyncio
async def test_resolve_short_id_no_match_long_candidate_passthrough() -> None:
    assert await submit_identity._resolve_short_id([{"pipeline_id": "qqq111"}], "a1b2c3d4e5f67890abcd") == "a1b2c3d4e5f67890abcd"


def test_inherit_source_id_flat_nested_missing_and_non_dict() -> None:
    assert submit_identity._inherit_source_id({"inherit_from": " a1b2c3d4e5f6 "}) == "a1b2c3d4e5f6"
    assert submit_identity._inherit_source_id({"inherit": {"from": "b2c3d4e5f6a1"}}) == "b2c3d4e5f6a1"
    assert submit_identity._inherit_source_id({}) == ""
    assert submit_identity._inherit_source_id({"inherit": "not-a-dict"}) == ""


def test_retired_inherit_mode_given_matrix() -> None:
    assert submit_identity._retired_inherit_mode_given({"inherit_mode": "pipe"}) is True
    assert submit_identity._retired_inherit_mode_given({"inherit": {"mode": "pipe"}}) is True
    assert submit_identity._retired_inherit_mode_given({}) is False
    assert submit_identity._retired_inherit_mode_given({"inherit": {"other": 1}}) is False
