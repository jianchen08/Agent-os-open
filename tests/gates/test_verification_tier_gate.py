# @feature: FP-0.2.dev_toolkit 统一门禁入口 | @vision: V1 可进化 | @ci: python-coverage
"""档位执法集成层测试：派发闸（task_submit 接线）+ 指标过滤（task_evaluate 接线）。

编排链条件步骤的机械落点验证：
- T0/T3 档派发审查/验证 agent → 机械拒绝（TIER_GATE_REVIEW_BLOCKED），带推导依据
- T1/T2 档 / 非审查目标 / 不可判定 → 放行（fail-open 方向安全）
- agent 型指标只属 T2 强制；低档剔除、全滤空保护、缺省全量

全部关键路径走真实 git 仓库（tmp 仓内真实 commit + 工作树变更），非 mock。
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SHARED = _REPO_ROOT / "plugins" / "shared"
_SDK = _REPO_ROOT / "plugins" / "sdk" / "src"
for _p in (str(_SHARED), str(_SDK)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _libs import verification_tier_gate as gate  # noqa: E402 — sys.path 前置后导入

_TIER_CFG = """version: 1
mapping:
  - match: "**/plugin.json"
    category: contract
  - match: "docs/**"
    category: content
defaults:
  category: behavior
"""

_CREATED_AT = "2026-01-01T00:00:00Z"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _make_repo(tmp_path: Path, *, t2_seed: bool) -> Path:
    """tmp git 仓：含档位映射配置的基线提交 + 任务变更（T0 内容局部 / T2 契约）。

    T0 形态 = 已跟踪文档的局部修改（改 1/10 行，比例 0.2 < 0.30 阈值 → local
    → R6）；新增文件是 file_added 结构事件（D3），按 R5 落 T1 而非 T0——
    不能拿新增文件冒充 T0 场景（首轮 Red 实证）。
    """
    repo = tmp_path / "ws"
    repo.mkdir()
    (repo / "config").mkdir()
    (repo / "config" / "verification-tier.yaml").write_text(_TIER_CFG, encoding="utf-8")
    (repo / "docs").mkdir()
    lines = [f"line_{i}" for i in range(10)]
    (repo / "docs" / "base.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if t2_seed:
        (repo / "plugins" / "shared" / "x").mkdir(parents=True)
        (repo / "plugins" / "shared" / "x" / "plugin.json").write_text('{"v": 1}\n', encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    # 基线提交日期须早于任务窗口锚（_CREATED_AT）：窗口 diff 只含任务期工作，
    # 基线状态（含映射配置本身）不算任务改动
    base_env = {
        **os.environ,
        "GIT_AUTHOR_DATE": "2025-12-31T00:00:00Z",
        "GIT_COMMITTER_DATE": "2025-12-31T00:00:00Z",
    }
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"],
        cwd=repo,
        check=True,
        capture_output=True,
        env=base_env,
    )
    if t2_seed:
        # 未提交契约面变更 → R1 → T2
        (repo / "plugins" / "shared" / "x" / "plugin.json").write_text('{"v": 2, "tools": []}\n', encoding="utf-8")
    else:
        # 内容局部修改：改 1/10 行（增 1 删 1）→ 比例 0.2 < 0.30 → local → T0
        lines[9] = "line_9_fixed"
        (repo / "docs" / "base.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return repo


# ── 集成层纯函数 ─────────────────────────────────────────────────────


class TestGateDispatch:
    def test_t0_review_target_blocked(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path, t2_seed=False)
        tier = gate.resolve_task_tier(repo, created_at=_CREATED_AT)
        assert tier is not None
        assert tier.tier == "T0"
        verdict = gate.gate_dispatch("mode_coding/code_reviewer_agent", tier)
        assert verdict is not None
        assert verdict["tier"] == "T0"

    def test_t2_review_target_passes(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path, t2_seed=True)
        tier = gate.resolve_task_tier(repo, created_at=_CREATED_AT)
        assert tier is not None
        assert tier.tier == "T2"
        assert gate.gate_dispatch("mode_coding/function_verifier_agent", tier) is None

    def test_unknown_target_passes_even_t0(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path, t2_seed=False)
        tier = gate.resolve_task_tier(repo, created_at=_CREATED_AT)
        assert gate.gate_dispatch("general_agent", tier) is None

    def test_undecidable_passes(self) -> None:
        assert gate.gate_dispatch("mode_coding/code_reviewer_agent", None) is None

    def test_review_target_matching(self) -> None:
        assert gate.is_review_verify_target("mode_coding/code_reviewer_agent")
        assert gate.is_review_verify_target("function_verifier_agent")
        assert not gate.is_review_verify_target("mode_coding/code_writer_agent")
        assert not gate.is_review_verify_target("")


class TestFilterMetricsByTier:
    AGENT_METRICS = {"semantic_check", "human_review"}

    def _tier(self, name: str) -> Any:
        return SimpleNamespace(tier=name, rule="R0", rationale="")

    def test_low_tiers_drop_agent_metrics_with_instance_keys(self) -> None:
        ids = ["file_check::docs/a.md", "semantic_check", "bash_check"]
        for low in ("T0", "T1", "T3"):
            kept = gate.filter_metrics_by_tier(ids, self._tier(low), self.AGENT_METRICS)
            assert "semantic_check" not in kept
            assert "file_check::docs/a.md" in kept  # 实例键按 :: 首段判定

    def test_t2_and_none_keep_all(self) -> None:
        ids = ["file_check::a.md", "semantic_check"]
        assert gate.filter_metrics_by_tier(ids, self._tier("T2"), self.AGENT_METRICS) == ids
        assert gate.filter_metrics_by_tier(ids, None, self.AGENT_METRICS) == ids

    def test_empty_agent_registry_keeps_all(self) -> None:
        ids = ["semantic_check"]
        assert gate.filter_metrics_by_tier(ids, self._tier("T0"), None) == ids
        assert gate.filter_metrics_by_tier(ids, self._tier("T0"), set()) == ids

    def test_all_filtered_protection(self) -> None:
        # 只声明 agent 型指标的低档任务：宁多验不可零验
        ids = ["semantic_check"]
        assert gate.filter_metrics_by_tier(ids, self._tier("T0"), self.AGENT_METRICS) == ids


class TestResolveTaskTier:
    def test_no_config_returns_none(self, tmp_path: Path) -> None:
        bare = tmp_path / "bare"
        bare.mkdir()
        assert gate.resolve_task_tier(bare) is None

    def test_missing_workspace_returns_none(self, tmp_path: Path) -> None:
        assert gate.resolve_task_tier(tmp_path / "nope") is None

    def test_window_commits_counted(self, tmp_path: Path) -> None:
        """已 commit 的契约面变更（窗口内）也参与推导——仅看工作树会漏。"""
        repo = _make_repo(tmp_path, t2_seed=False)
        # 内容变更提交进窗口（created_at 之后），工作树干净
        _git(repo, "add", "-A")
        _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "docs change")
        tier = gate.resolve_task_tier(repo, created_at=_CREATED_AT)
        assert tier is not None
        assert tier.tier == "T0"


# ── task_submit 派发闸接线 ───────────────────────────────────────────


def _load_submit_module() -> Any:
    # 三插件合并后提交面 = tasks/submit_tool.py（工具名 task_submit 与接线不变）
    tool_dir = _REPO_ROOT / "plugins" / "shared" / "tasks"
    for _p in (str(tool_dir), str(_SHARED), str(_SDK)):
        if _p not in sys.path:
            sys.path.insert(0, _p)
    mod_name = "task_submit_tier_gate_under_test"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, tool_dir / "submit_tool.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


class TestSubmitTierGateWiring:
    @pytest.fixture
    def tool(self) -> Any:
        return _load_submit_module().TaskSubmitTool()

    def _set_parent_rows(self, created_at: str | None) -> None:
        import acceptance  # noqa: PLC0415

        row: dict[str, Any] = {"pipeline_id": "parent-task-1"}
        if created_at:
            row["task.created_at"] = created_at
        acceptance.set_state_reader(lambda: [row])

    @pytest.mark.asyncio
    async def test_t0_blocks_reviewer_dispatch(self, tmp_path: Path, tool: Any) -> None:
        repo = _make_repo(tmp_path, t2_seed=False)
        self._set_parent_rows(_CREATED_AT)
        result = await tool._gate_verification_tier("parent-task-1", str(repo), "mode_coding/code_reviewer_agent")
        assert result is not None
        assert result.error_code == "TIER_GATE_REVIEW_VERIFY_BLOCKED"
        assert "T0" in str(result.error)

    @pytest.mark.asyncio
    async def test_t0_block_logs_rejection(self, tmp_path: Path, tool: Any, caplog: pytest.LogCaptureFixture) -> None:
        """验收 3 证据：T0 拦截留 warning 日志（编排链未派发的可审计痕迹）。"""
        import logging

        repo = _make_repo(tmp_path, t2_seed=False)
        self._set_parent_rows(_CREATED_AT)
        with caplog.at_level(logging.WARNING, logger="task_submit_tier_gate_under_test"):
            await tool._gate_verification_tier("parent-task-1", str(repo), "mode_coding/code_reviewer_agent")
        assert any("档位闸拦截" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_t2_allows_reviewer_dispatch(self, tmp_path: Path, tool: Any) -> None:
        repo = _make_repo(tmp_path, t2_seed=True)
        self._set_parent_rows(_CREATED_AT)
        result = await tool._gate_verification_tier("parent-task-1", str(repo), "mode_coding/code_reviewer_agent")
        assert result is None

    @pytest.mark.asyncio
    async def test_t0_allows_non_review_target(self, tmp_path: Path, tool: Any) -> None:
        repo = _make_repo(tmp_path, t2_seed=False)
        self._set_parent_rows(_CREATED_AT)
        result = await tool._gate_verification_tier("parent-task-1", str(repo), "general_agent")
        assert result is None

    @pytest.mark.asyncio
    async def test_missing_window_anchor_fail_open(self, tmp_path: Path, tool: Any) -> None:
        repo = _make_repo(tmp_path, t2_seed=False)
        self._set_parent_rows(None)
        result = await tool._gate_verification_tier("parent-task-1", str(repo), "mode_coding/code_reviewer_agent")
        assert result is None  # 不可判定 → 放行（不拿无关脏文件误判档）

    @pytest.mark.asyncio
    async def test_no_parent_task_passes(self, tmp_path: Path, tool: Any) -> None:
        result = await tool._gate_verification_tier(None, str(tmp_path), "mode_coding/code_reviewer_agent")
        assert result is None


# ── task_evaluate 指标过滤接线 ───────────────────────────────────────


def _load_evaluate_module() -> Any:
    # 三插件合并后评估面 = tasks/tool.py（工具名 task_evaluate 与接线不变）
    te_dir = _SHARED / "tasks"
    for _p in (str(te_dir), str(_SHARED), str(_SDK)):
        if _p not in sys.path:
            sys.path.insert(0, _p)
    mod_name = "task_eval_tier_filter_under_test"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, te_dir / "tool.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


class TestEvaluateMetricsByTierWiring:
    @pytest.fixture
    def tool(self) -> Any:
        return _load_evaluate_module().TaskEvaluateTool()

    @pytest.fixture
    def metric_defs(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, str]]:
        defs = {"semantic_check": {"evaluator_type": "agent"}, "file_check": {"evaluator_type": "tool"}}
        mod = _load_evaluate_module()
        monkeypatch.setattr(mod, "load_metric_definitions", lambda *_a, **_k: dict(defs))
        return defs

    def _task(self, repo: Path | None) -> Any:
        metadata: dict[str, Any] = {
            "evaluation_metric_ids": ["file_check::docs/a.md", "semantic_check"],
        }
        if repo is not None:
            metadata["ws_meta"] = {"path": str(repo)}
            metadata["created_at"] = _CREATED_AT
        return SimpleNamespace(id="t1", metadata=metadata)

    def test_t0_task_drops_agent_metric(self, tmp_path: Path, tool: Any, metric_defs: dict) -> None:
        repo = _make_repo(tmp_path, t2_seed=False)
        kept = tool._metrics_by_tier(self._task(repo))
        assert "semantic_check" not in kept
        assert "file_check::docs/a.md" in kept

    def test_t2_task_keeps_all(self, tmp_path: Path, tool: Any, metric_defs: dict) -> None:
        repo = _make_repo(tmp_path, t2_seed=True)
        kept = tool._metrics_by_tier(self._task(repo))
        assert kept == ["file_check::docs/a.md", "semantic_check"]

    def test_no_window_anchor_keeps_all(self, tool: Any, metric_defs: dict) -> None:
        # 无 ws_meta/created_at → 不可判定 → 全量（fail-open，不降 T2 强度）
        kept = tool._metrics_by_tier(self._task(None))
        assert kept == ["file_check::docs/a.md", "semantic_check"]

    def test_no_declared_metrics_passthrough(self, tool: Any, metric_defs: dict) -> None:
        task = SimpleNamespace(id="t2", metadata={})
        assert tool._metrics_by_tier(task) == []
