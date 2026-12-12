# @feature: FP-JUDGMENT 统一判断与验证体系 | @ci: python-coverage
"""C5 结论写面：task_evaluate action=record_ac_verdicts（审查方逐 AC 结论落账）。

AC 依据：FP-JUDGMENT AC-10「判定结论复用现有评估记录位」（判定结论只经
verdict.write_ac_verdicts 单一写面落 evaluation.ac_verdicts，不新建表——F1）
+ AC-9 环③「出结论：逐层逐条给结论，结构统一」+ 环⑤「消费结论：收尾闸只读
一处」+ M-ENGINE AC-6「结论同落点」。独立性依据（§4.1.4 条件 1 写入方 ≠ 被
评方）：执行者自记只允许代码执行者 AC 的机械结论（source=gate，§4.1.2「结论
由执行者自派产生还是脚本产生一视同仁」）；模型/人类执行者 AC 的语义结论自记
= 自审自判，机械拒绝（SELF_JUDGING）。

兼容面：评估/完成链（auto_complete/evaluate_single）零触碰——旧任务行为由
test_merge_gate_ac_align / test_tool_extra 既有测试锁定；record 面只对带
ac_refs 的目标任务有意义（无引用 → TARGET_HAS_NO_AC_REFS 拒绝）。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

_DIR = Path(__file__).resolve().parent
_SHARED = _DIR.parent
for _d in (_DIR, _SHARED):
    if str(_d) not in sys.path:
        sys.path.insert(0, str(_d))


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


tool_mod = _load("task_record_action_test_mod", "tool.py")
# 判定面装配注入（生产接线点 = server.py 的 tool_mod.set_verdict_plane）
tool_mod.set_verdict_plane(_load("task_record_action_verdict_plane", "verdict.py"))

sys.modules.pop("service", None)
from service import TaskService  # noqa: E402
from task_types import TaskModel, TaskStatus  # noqa: E402

_DOC_REL = "docs/req/M-ENGINE/FP-X/FP-X.md"
_TABLE = (
    "**判定条件**\n\n| 维度 | 契约 | 执行者 | 载体 | 阻断 |\n|---|---|---|---|---|\n"
)


def _make_docs(tmp_path: Path) -> None:
    """代码/模型/人类三路由的引用文档（自记守卫的路由判据源）。"""
    body = (
        "---\ntype: feature\n---\n\n# FP-X\n\n"
        "### AC-1 代码执行者\n\n**判定条件**\n\n"
        + _TABLE
        + "| 断言 | foo | 代码 | tests/t.py | block |\n\n"
        + "### AC-2 模型执行者\n\n**判定条件**\n\n"
        + _TABLE
        + "| 语义 | bar | 模型 | 判定记录 | warn |\n\n"
        + "### AC-3 人类执行者\n\n**判定条件**\n\n"
        + _TABLE
        + "| 手感 | baz | 人类 | 判断卡 | warn |\n"
    )
    p = tmp_path / _DOC_REL
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")


def _entry(
    ac_id: str = "AC-2",
    verdict: str = "pass",
    missing: list[str] | None = None,
    source: str | None = None,
    dimension: str = "语义",
) -> dict[str, Any]:
    entry: dict[str, Any] = {"ac_id": ac_id, "verdict": verdict, "dimension": dimension}
    if missing is not None:
        entry["missing"] = missing
    if source is not None:
        entry["source"] = source
    return entry


def _ref(ac: str) -> dict[str, str]:
    return {"doc": _DOC_REL, "ac_id": ac}


def _state_row(
    task_id: str,
    refs: list[dict[str, str]] | None,
    verdicts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {"pipeline_id": task_id, "task.status": "running"}
    if refs is not None:
        row["task.acceptance_criteria"] = {"ac_refs": refs}
    if verdicts is not None:
        row["evaluation.ac_verdicts"] = verdicts
    return row


def _make_task(task_id: str) -> TaskModel:
    task = TaskModel(id=task_id, title="被审任务", status=TaskStatus.RUNNING)
    return task


class RecordActionHarness:
    """record action 测试装配：service + state 行 + 写面 mock + 仓库根。"""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        *,
        own_task: str = "aaaa1111bbbb",
        target_task: str = "cccc3333dddd",
        target_refs: list[dict[str, str]] | None = None,
        target_verdicts: list[dict[str, Any]] | None = None,
        target_exists: bool = True,
        repo_root: Path | None = "unset",  # type: ignore[assignment]
    ) -> None:
        if repo_root == "unset":  # type: ignore[comparison-overlap]
            _make_docs(tmp_path)
            repo_root = tmp_path
        self.service = TaskService(data_dir=str(tmp_path / "tasks"))
        if target_exists:
            self.service._storage.save(_make_task(target_task))
        rows = [_state_row(target_task, target_refs, target_verdicts)]
        monkeypatch.setattr(tool_mod, "_state_reader", lambda: rows)
        monkeypatch.setattr(tool_mod, "_resolve_repo_root", lambda: repo_root)
        self.writer = AsyncMock()
        monkeypatch.setattr(tool_mod, "_state_writer", self.writer)
        import service_access

        holder = {"service": self.service}
        monkeypatch.setattr(service_access, "get_task_service", lambda: holder["service"])
        self.tool = tool_mod.TaskEvaluateTool()
        self.own_task = own_task
        self.target_task = target_task

    async def call(self, **overrides: Any) -> Any:
        inputs: dict[str, Any] = {
            "action": "record_ac_verdicts",
            "task_id": self.own_task,
            "target_task_id": self.target_task,
            "verdicts": [_entry()],
        }
        inputs.update(overrides)
        return await self.tool.execute(inputs)


@pytest.fixture
def harness_factory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    def _factory(**kwargs: Any) -> RecordActionHarness:
        return RecordActionHarness(monkeypatch, tmp_path, **kwargs)

    return _factory


# ── 正常落账路径 ──


@pytest.mark.asyncio
async def test_cross_record_writes_merged_verdicts(harness_factory) -> None:
    """审查方跨任务落账：写面收到目标任务的 evaluation.ac_verdicts（F1 记录位）。"""
    h = harness_factory(target_refs=[_ref("AC-2")])
    result = await h.call()
    assert result.success
    h.writer.assert_awaited_once()
    args = h.writer.await_args.args
    assert args[0] == h.target_task
    fields = args[1]
    assert "evaluation.ac_verdicts" in fields
    recorded = fields["evaluation.ac_verdicts"]
    assert recorded[0]["ac_id"] == "AC-2"
    assert recorded[0]["verdict"] == "pass"
    assert recorded[0]["source"] == "review"


@pytest.mark.asyncio
async def test_record_response_carries_progress_and_gate(harness_factory) -> None:
    """回执带逐 AC 进度与引用门裁决（审查方能看出落账后门走向）。"""
    h = harness_factory(target_refs=[_ref("AC-2")])
    result = await h.call()
    assert result.success
    data = result.output
    assert data["recorded"] == ["AC-2"]
    assert data["ac_progress"][0]["ac_id"] == "AC-2"
    assert data["ac_progress"][0]["status"] == "pass"
    assert data["gate"]["allow_complete"] is True


@pytest.mark.asyncio
async def test_merge_preserves_other_ac_records(harness_factory) -> None:
    """同任务既有他 AC 结论不被覆盖（按 ac_id 叠加，last-wins 只作用本次条目）。"""
    existing = {
        "ac_id": "AC-5",
        "dimension": "引用 AC",
        "verdict": "pass",
        "missing": [],
        "source": "gate",
        "at": 1765300000.0,
    }
    h = harness_factory(
        target_refs=[_ref("AC-2"), _ref("AC-5")],
        target_verdicts=[existing],
    )
    result = await h.call()
    assert result.success
    merged = h.writer.await_args.args[1]["evaluation.ac_verdicts"]
    assert {r["ac_id"] for r in merged} == {"AC-2", "AC-5"}


@pytest.mark.asyncio
async def test_last_write_wins_on_same_ac(harness_factory) -> None:
    """同 AC 重判（复审后改判）：新结论覆盖旧结论。"""
    stale = {
        "ac_id": "AC-2",
        "dimension": "语义",
        "verdict": "fail",
        "missing": ["首轮缺实现"],
        "source": "review",
        "at": 1765300000.0,
    }
    h = harness_factory(target_refs=[_ref("AC-2")], target_verdicts=[stale])
    result = await h.call()
    assert result.success
    merged = h.writer.await_args.args[1]["evaluation.ac_verdicts"]
    assert len(merged) == 1
    assert merged[0]["verdict"] == "pass"


@pytest.mark.asyncio
async def test_needs_human_record_gate_holds(harness_factory) -> None:
    """人类执行者 AC 由审查方标 needs_human → 回执 gate.hold=true（C7 挂起衔接）。"""
    h = harness_factory(
        target_refs=[_ref("AC-2"), _ref("AC-3")],
        target_verdicts=[
            {"ac_id": "AC-2", "dimension": "语义", "verdict": "pass",
             "missing": [], "source": "review", "at": 1765300000.0},
        ],
    )
    result = await h.call(verdicts=[_entry("AC-3", "needs_human", missing=["待人工审美判断"])])
    assert result.success
    assert result.output["gate"]["hold"] is True
    recorded = h.writer.await_args.args[1]["evaluation.ac_verdicts"]
    by_id = {r["ac_id"]: r for r in recorded}
    assert by_id["AC-3"]["verdict"] == "needs_human"


@pytest.mark.asyncio
async def test_human_source_allowed_cross_record(harness_factory) -> None:
    """跨任务落账 source=human 合法（人判结论经同一写面回灌）。"""
    h = harness_factory(target_refs=[_ref("AC-2")])
    result = await h.call(verdicts=[_entry(source="human")])
    assert result.success
    assert h.writer.await_args.args[1]["evaluation.ac_verdicts"][0]["source"] == "human"


# ── 独立性守卫（写入方 ≠ 被评方）──


@pytest.mark.asyncio
async def test_self_record_code_route_allowed(harness_factory) -> None:
    """执行者自记代码执行者 AC 的机械结论：允许，source 强制 gate（§4.1.2）。"""
    h = harness_factory(target_task="aaaa1111bbbb", target_refs=[_ref("AC-1")])
    result = await h.call(verdicts=[_entry("AC-1", "pass", dimension="断言")])
    assert result.success
    recorded = h.writer.await_args.args[1]["evaluation.ac_verdicts"]
    assert recorded[0]["source"] == "gate"


@pytest.mark.asyncio
async def test_self_record_model_route_rejected(harness_factory) -> None:
    """执行者给自己任务的模型执行者 AC 落 pass = 自审自判 → SELF_JUDGING 拒绝。"""
    h = harness_factory(target_task="aaaa1111bbbb", target_refs=[_ref("AC-2")])
    result = await h.call()
    assert not result.success
    assert result.error_code == "SELF_JUDGING"
    h.writer.assert_not_awaited()


@pytest.mark.asyncio
async def test_self_record_human_route_rejected(harness_factory) -> None:
    """执行者给自己任务的人类执行者 AC 落结论 → 同样拒绝（语义面不得自判）。"""
    h = harness_factory(target_task="aaaa1111bbbb", target_refs=[_ref("AC-3")])
    result = await h.call(verdicts=[_entry("AC-3", "needs_human")])
    assert not result.success
    assert result.error_code == "SELF_JUDGING"


@pytest.mark.asyncio
async def test_self_record_without_repo_root_rejected(harness_factory, tmp_path: Path) -> None:
    """仓库根不可用 → 路由不可证 → 自记拒绝（fail-closed：不可证不当代码执行者）。"""
    h = harness_factory(
        target_task="aaaa1111bbbb",
        target_refs=[_ref("AC-1")],
        repo_root=None,
    )
    result = await h.call(verdicts=[_entry("AC-1", "pass")])
    assert not result.success
    assert result.error_code == "SELF_JUDGING"


# ── 作用域绑定与 fail-closed 校验 ──


@pytest.mark.asyncio
async def test_unreferenced_ac_rejected(harness_factory) -> None:
    """被判 AC 不在目标任务引用面 → UNREFERENCED_AC（只判引用的 AC）。"""
    h = harness_factory(target_refs=[_ref("AC-2")])
    result = await h.call(verdicts=[_entry("AC-9")])
    assert not result.success
    assert result.error_code == "UNREFERENCED_AC"
    h.writer.assert_not_awaited()


@pytest.mark.asyncio
async def test_cross_record_gate_source_rejected(harness_factory) -> None:
    """跨任务落账 source=gate 拒绝（gate 结论只由门控代码产出，审查方不可伪造）。"""
    h = harness_factory(target_refs=[_ref("AC-2")])
    result = await h.call(verdicts=[_entry(source="gate")])
    assert not result.success
    assert result.error_code == "GATE_SOURCE_FORBIDDEN"


@pytest.mark.asyncio
async def test_invalid_verdict_value_rejected(harness_factory) -> None:
    """域外 verdict 值 → INVALID_VERDICT_ENTRY（make_verdict fail-closed）。"""
    h = harness_factory(target_refs=[_ref("AC-2")])
    result = await h.call(verdicts=[_entry(verdict="bogus")])
    assert not result.success
    assert result.error_code == "INVALID_VERDICT_ENTRY"


@pytest.mark.asyncio
async def test_empty_verdicts_rejected(harness_factory) -> None:
    """空结论清单 → VERDICTS_REQUIRED（没有可落账的结论）。"""
    h = harness_factory(target_refs=[_ref("AC-2")])
    result = await h.call(verdicts=[])
    assert not result.success
    assert result.error_code == "VERDICTS_REQUIRED"


@pytest.mark.asyncio
async def test_missing_target_param_rejected(harness_factory) -> None:
    """缺目标任务 → TARGET_TASK_REQUIRED（零推断：不猜被审任务）。"""
    h = harness_factory()
    result = await h.call(target_task_id="")
    assert not result.success
    assert result.error_code == "TARGET_TASK_REQUIRED"


@pytest.mark.asyncio
async def test_target_not_found_rejected(harness_factory) -> None:
    """目标任务不存在 → TARGET_NOT_FOUND。"""
    h = harness_factory(target_exists=False, target_refs=None)
    result = await h.call(target_task_id="ffff9999eeee")
    assert not result.success
    assert result.error_code == "TARGET_NOT_FOUND"


@pytest.mark.asyncio
async def test_target_without_refs_rejected(harness_factory) -> None:
    """目标任务无 ac_refs（旧任务形态）→ TARGET_HAS_NO_AC_REFS（写面无处消费）。"""
    h = harness_factory(target_refs=None)
    result = await h.call()
    assert not result.success
    assert result.error_code == "TARGET_HAS_NO_AC_REFS"


@pytest.mark.asyncio
async def test_write_failure_surfaces(harness_factory) -> None:
    """写面落账失败（返回 False）→ VERDICT_WRITE_FAILED（承重面必须回告）。"""
    h = harness_factory(target_refs=[_ref("AC-2")])
    h.writer.side_effect = RuntimeError("state 写入失败")
    result = await h.call()
    assert not result.success
    assert result.error_code == "VERDICT_WRITE_FAILED"


@pytest.mark.asyncio
async def test_fail_verdict_blocks_gate(harness_factory) -> None:
    """审查方判 fail → 回执 gate 不放行（fail 阻断完成，返工）。"""
    h = harness_factory(target_refs=[_ref("AC-2")])
    result = await h.call(verdicts=[_entry("AC-2", "fail", missing=["缺实现"])])
    assert result.success  # 落账成功 ≠ 通过：落的是 fail 结论
    assert result.output["gate"]["allow_complete"] is False
    assert result.output["gate"]["hold"] is False


@pytest.mark.asyncio
async def test_missing_defaults_empty_and_dimension_defaults_empty(harness_factory) -> None:
    """missing/dimension 缺省 → 空值（记录结构完整，write 面无键异常）。"""
    h = harness_factory(target_refs=[_ref("AC-2")])
    result = await h.call(
        verdicts=[{"ac_id": "AC-2", "verdict": "pass"}],
    )
    assert result.success
    recorded = h.writer.await_args.args[1]["evaluation.ac_verdicts"][0]
    assert recorded["missing"] == []
    assert recorded["dimension"] == ""


@pytest.mark.asyncio
async def test_ambiguous_target_id_rejected(
    harness_factory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """被审任务短 id 前缀命中多个任务 → AMBIGUOUS_TASK_ID（不猜被审对象）。"""
    h = harness_factory(target_refs=[_ref("AC-2")])
    rows = [
        _state_row("cccc3333dddd", None),
        _state_row("cccc4444eeee", None),
    ]
    monkeypatch.setattr(tool_mod, "_state_reader", lambda: rows)
    result = await h.call(target_task_id="cccc")
    assert not result.success
    assert result.error_code == "AMBIGUOUS_TASK_ID"


@pytest.mark.asyncio
async def test_non_dict_entry_rejected(harness_factory) -> None:
    """verdicts 项非对象形态 → INVALID_VERDICT_ENTRY（fail-closed 不静默跳过）。"""
    h = harness_factory(target_refs=[_ref("AC-2")])
    result = await h.call(verdicts=["not-a-dict"])
    assert not result.success
    assert result.error_code == "INVALID_VERDICT_ENTRY"


# ── 判定面装配注入（管理面不直接 import 判定面，server.py 装配期注入）──


class TestVerdictPlaneInjection:
    """判定面缺席 = 装配缺陷：引用 AC 的门控路径显式失败，不静默放行。"""

    @pytest.mark.asyncio
    async def test_uninjected_plane_raises(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        monkeypatch.setattr(tool_mod, "_verdict_plane", None)
        with pytest.raises(RuntimeError, match="判定面未注入"):
            tool_mod._verdict()

    @pytest.mark.asyncio
    async def test_unreferenced_task_never_touches_plane(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        """旧任务形态（无 ac_refs）：引用门平凡放行，全程不取判定面。"""
        monkeypatch.setattr(tool_mod, "_verdict_plane", None)
        row: dict[str, Any] = {"pipeline_id": "aaaa1111bbbb", "task.status": "running"}
        monkeypatch.setattr(tool_mod, "_state_reader", lambda: [row])
        assert await tool_mod._read_row_ac_gate_inputs("aaaa1111bbbb") == ([], {})
        assert await tool_mod._ac_gate_rejection("aaaa1111bbbb") is None

    @pytest.mark.asyncio
    async def test_referenced_task_fails_closed_without_plane(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        """引用 AC 的任务在判定面缺席时不得被授予完成态（显式抛错）。"""
        monkeypatch.setattr(tool_mod, "_verdict_plane", None)
        row = _state_row("aaaa1111bbbb", [_ref("AC-2")])
        monkeypatch.setattr(tool_mod, "_state_reader", lambda: [row])
        with pytest.raises(RuntimeError, match="判定面未注入"):
            await tool_mod._ac_gate_rejection("aaaa1111bbbb")

    def test_setter_injects_plane(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sentinel = object()
        monkeypatch.setattr(tool_mod, "_verdict_plane", None)
        tool_mod.set_verdict_plane(sentinel)
        assert tool_mod._verdict() is sentinel
