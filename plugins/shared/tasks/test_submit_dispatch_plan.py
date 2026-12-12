# @feature: FP-JUDGMENT 统一判断与验证体系 | @ci: python-coverage
"""C5 接线：task_submit 提交期分流计划随 kickoff 进执行链（review_dispatch）。

AC 依据：FP-JUDGMENT AC-9 环②「派审查：按层派人」（派谁审什么由 AC 执行者
字段定）+ M-ENGINE AC-5「变更审查派发按 AC 标明的执行者派」（active，block）。
设计形态真值 docs/req/M-ENGINE/FP-JUDGMENT/design.md §3.3/§4.1（执行者落点；
gate 不派审查——机制只把分流事实算出来随链下发，派不派由编排链按口径执行）。

行为兼容硬约束（任务书）：旧任务（无 ac_refs）审查派发与现状逐字节等价——
kickoff 不新增任何段；分流段只在任务带 ac_refs 时出现（新链激活面）。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_DIR = Path(__file__).resolve().parent
_SHARED = _DIR.parent


def _load(name: str, filename: str) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _DIR / filename)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def submit_mod() -> Any:
    sys.path.insert(0, str(_DIR))
    sys.path.insert(0, str(_SHARED))
    return _load("task_submit_plan_mod", "submit_tool.py")


_DOC_REL = "docs/req/FP-DEMO/FP-DEMO.md"
_TABLE = (
    "**判定条件**\n\n| 维度 | 契约 | 执行者 | 载体 | 阻断 |\n|---|---|---|---|---|\n"
)


def _make_repo(tmp_path: Path) -> Path:
    body = (
        "---\ntype: feature\n---\n\n# FP-DEMO\n\n"
        "### AC-1 代码执行者\n\n**判定条件**\n\n" + _TABLE
        + "| 断言 | foo | 代码 | tests/t.py | block |\n\n"
        + "### AC-2 模型执行者\n\n**判定条件**\n\n" + _TABLE
        + "| 语义 | bar | 模型 | 判定记录 | warn |\n\n"
        + "### AC-3 人类执行者\n\n**判定条件**\n\n" + _TABLE
        + "| 手感 | baz | 人类 | 判断卡 | warn |\n"
    )
    p = tmp_path / _DOC_REL
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    return tmp_path


def _harness(submit_mod: Any, monkeypatch: pytest.MonkeyPatch, repo_root: Path | None):
    """派发段捕获 harness：fake birth 抓 kickoff，fake 执行上下文，注入仓库根。"""
    captured: dict[str, Any] = {}

    async def _fake_birth(sender: Any, **kwargs: Any) -> str:
        captured.update(kwargs)
        return "pipeline-123"

    monkeypatch.setattr(submit_mod, "_get_chat_sender", object)
    monkeypatch.setattr(submit_mod, "birth_task_pipeline", _fake_birth)
    monkeypatch.setattr(
        submit_mod.TaskSubmitTool, "_build_execution_context",
        lambda _self, _inputs, _explicit: {"workspace": {}},
    )
    monkeypatch.setattr(submit_mod, "_resolve_repo_root", lambda: repo_root)
    tool = submit_mod.TaskSubmitTool()
    return tool, captured


def _refs(*acs: str) -> dict[str, Any]:
    # 派发段收到的是 C1 归一化后的引用清单（{doc, ac_id} 形态）
    return {"ac_refs": [{"doc": _DOC_REL, "ac_id": ac} for ac in acs]}


@pytest.mark.asyncio
async def test_kickoff_carries_dispatch_plan(
    submit_mod: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """带 ac_refs 的任务：kickoff 附审查分流段，逐 AC 标路由去向（新链激活面）。"""
    repo = _make_repo(tmp_path)
    tool, captured = _harness(submit_mod, monkeypatch, repo)
    await tool._dispatch_task_pipeline(
        "标题", "描述", _refs("AC-1", "AC-2", "AC-3"), [], {"user_id": "u1"}, agent_id="agent-1",
    )
    kickoff = str(captured.get("kickoff") or "")
    assert "审查分流" in kickoff
    assert "AC-1" in kickoff
    assert "机械" in kickoff
    assert "AC-2" in kickoff
    assert "审查方逐 AC 结论" in kickoff
    assert "AC-3" in kickoff
    assert "待人判" in kickoff


@pytest.mark.asyncio
async def test_kickoff_plan_fail_safe_on_unreadable_doc(
    submit_mod: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """引用文档不可读 → 该 AC 落 model 路由（保守 = 派审查，不静默漏审）。"""
    tool, captured = _harness(submit_mod, monkeypatch, tmp_path)  # 空仓库：文档缺失
    await tool._dispatch_task_pipeline(
        "标题", "描述", _refs("AC-1"), [], {"user_id": "u1"}, agent_id="agent-1",
    )
    kickoff = str(captured.get("kickoff") or "")
    assert "审查分流" in kickoff
    assert "AC-1" in kickoff
    assert "审查方逐 AC 结论" in kickoff


@pytest.mark.asyncio
async def test_old_task_kickoff_unchanged(
    submit_mod: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """旧任务（无 ac_refs）：kickoff 不出现分流段（逐字节等价兼容面）。"""
    repo = _make_repo(tmp_path)
    tool, captured = _harness(submit_mod, monkeypatch, repo)
    await tool._dispatch_task_pipeline(
        "标题",
        "描述",
        {"command": "pytest -q"},
        [],
        {"user_id": "u1"},
        agent_id="agent-1",
    )
    kickoff = str(captured.get("kickoff") or "")
    assert "审查分流" not in kickoff
    assert "收尾按这些 AC 逐条判定完成" not in kickoff
    # 既有构成原样（与修前逐字节同形：开场句 + 验收标准行）
    assert kickoff.startswith("执行任务「标题」。")
    assert "验收标准" in kickoff


@pytest.mark.asyncio
async def test_ac_refs_task_without_plan_lines_still_renders_refs(
    submit_mod: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """带 ac_refs 的任务保留既有引用行（加法演进：引用行不动，分流段追加）。"""
    repo = _make_repo(tmp_path)
    tool, captured = _harness(submit_mod, monkeypatch, repo)
    await tool._dispatch_task_pipeline(
        "标题", "描述", _refs("AC-1"), [], {"user_id": "u1"}, agent_id="agent-1",
    )
    kickoff = str(captured.get("kickoff") or "")
    assert "收尾按这些 AC 逐条判定完成" in kickoff
    assert "docs/req/FP-DEMO/FP-DEMO.md AC-1" in kickoff
