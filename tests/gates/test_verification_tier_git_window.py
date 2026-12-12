# @feature: FP-0.2.dev_toolkit 统一门禁入口 | @vision: V1 可进化 | @ci: python-coverage
"""验证分级 git 窗口收集与档位执法边界测试。

补充 tests/gates/test_verification_tier_gate.py 的覆盖面：
1. verification_tier_git.collect_git_changes(since=...)：
   - 无 since 仅工作树（已提交变更不入集）vs 有 since 并入任务窗口提交
   - 同路径在窗口提交与工作树均改动时取改写比例最大值（双向验证）
   - 窗口最老提交为根提交时以空树兜底不报错
   - rev-list 不可得时降级为空窗口，工作树变更不受影响
   - 非 git 目录与无 HEAD 空仓错误返回；_parse_name_status / _parse_numstat 边界
2. verification_tier_gate 边界补齐：
   - probe_config_path（本层命中 / 向上多级命中 / 同名目录跳过 / 根边界 miss）
   - resolve_task_tier（有配置非 git 仓 / 非法配置 / 干净工作树 / T1 推导）
   - is_review_verify_target（全部 4 后缀含 mode 前缀与大小写 / 非后缀负例）
   - gate_dispatch（T3 拦截 / T1 放行 / T3 非审查目标放行）
   - filter_metrics_by_tier（agent 型带 :: 实例键剔除 / 空输入）
3. task_submit / task_evaluate 接线边界：
   - _gate_verification_tier：T1 放行、T3 拦截、父行缺失 fail-open
   - _metrics_by_tier：非 git 目录 tier=None fail-open、全滤空保护、task.created_at 键
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SHARED_ROOT = _REPO_ROOT / "plugins" / "shared"
_SDK_ROOT = _REPO_ROOT / "plugins" / "sdk" / "src"
for _p in (str(_SHARED_ROOT), str(_SHARED_ROOT / "tasks"), str(_SDK_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _libs import verification_tier as vt  # noqa: E402 — sys.path 前置后导入
from _libs import verification_tier_gate as vtg_gate  # noqa: E402
from _libs import verification_tier_git as vtg_git  # noqa: E402

_SAMPLE_CONFIG_YAML = """\
version: 1
mapping:
  - match: "contracts/**"
    category: contract
  - match: "docs/**"
    category: content
  - match: "src/**"
    category: behavior
defaults:
  category: behavior
magnitude:
  ratio_threshold: 0.30
"""


def _git(repo: Path, *args: str, commit_date: str | None = None) -> str:
    """在临时夹具仓执行 git 命令（确定性提交时间戳，无 sleep 抖动）。"""
    env = dict(os.environ)
    if commit_date is not None:
        env["GIT_AUTHOR_DATE"] = commit_date
        env["GIT_COMMITTER_DATE"] = commit_date
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def _init_git_repo(repo: Path, *, with_config: bool = True) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "tier-window@example.local")
    _git(repo, "config", "user.name", "Tier Window Test")
    if with_config:
        cfg_dir = repo / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "verification-tier.yaml").write_text(_SAMPLE_CONFIG_YAML, encoding="utf-8")
    return repo


def _write_lines(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _tier(level: str, rule: str = "R6", rationale: str = "test rationale") -> vt.TierResult:
    return vt.TierResult(tier=level, rule=rule, rationale=rationale, per_file=())


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# ── 1. verification_tier_git：collect_git_changes(since=...) ──────────


class TestCollectGitChangesWindow:
    def test_non_git_and_empty_repo_return_error(self, tmp_path: Path) -> None:
        changes, err = vtg_git.collect_git_changes(tmp_path)
        assert changes == []
        assert err is not None

        empty_repo = _init_git_repo(tmp_path / "empty_git", with_config=False)
        changes2, err2 = vtg_git.collect_git_changes(empty_repo)
        assert changes2 == []
        assert err2 is not None

    def test_without_since_sees_only_working_tree_and_with_since_merges_window(
        self, tmp_path: Path
    ) -> None:
        repo = _init_git_repo(tmp_path / "repo")
        _write_lines(repo / "docs" / "old.md", ["old 1", "old 2"])
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "c1", commit_date="2026-01-01T00:00:00Z")

        # 窗口内提交（2026-03-01）
        _write_lines(repo / "docs" / "in_window.md", [f"w{i}" for i in range(10)])
        _git(repo, "add", "docs/in_window.md")
        _git(repo, "commit", "-qm", "c2", commit_date="2026-03-01T12:00:00Z")

        # 工作树 untracked 文件
        _write_lines(repo / "notes" / "draft.md", ["draft"])

        # 无 since：仅工作树，不包含已 commit 的 in_window.md
        no_since, err1 = vtg_git.collect_git_changes(repo)
        assert err1 is None
        assert {c.path: c.event for c in no_since} == {"notes/draft.md": "file_added"}

        # 有 since 在 c1 与 c2 之间：c2 与工作树并入，c1 不混入
        with_since, err2 = vtg_git.collect_git_changes(repo, since="2026-02-01T00:00:00Z")
        assert err2 is None
        paths_with_since = {c.path for c in with_since}
        assert "docs/in_window.md" in paths_with_since
        assert "notes/draft.md" in paths_with_since
        assert "docs/old.md" not in paths_with_since

    def test_same_path_takes_max_ratio_between_window_and_working_tree(
        self, tmp_path: Path
    ) -> None:
        repo = _init_git_repo(tmp_path / "ratio_repo")
        base_lines = [f"line_{i}" for i in range(20)]
        _write_lines(repo / "src" / "big_in_commit.py", base_lines)
        _write_lines(repo / "src" / "big_in_tree.py", base_lines)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "c1", commit_date="2026-01-01T00:00:00Z")

        # 窗口提交：big_in_commit 大改（10/20 行），big_in_tree 小改（1/20 行）
        _write_lines(
            repo / "src" / "big_in_commit.py",
            [f"commit_new_{i}" for i in range(10)] + base_lines[10:],
        )
        _write_lines(repo / "src" / "big_in_tree.py", ["commit_tiny_0"] + base_lines[1:])
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "c2", commit_date="2026-03-01T12:00:00Z")

        # 工作树：big_in_commit 小改（1/20 行），big_in_tree 大改（10/20 行）
        _write_lines(
            repo / "src" / "big_in_commit.py",
            [f"commit_new_{i}" for i in range(10)] + ["tree_tiny_10"] + base_lines[11:],
        )
        _write_lines(
            repo / "src" / "big_in_tree.py",
            ["commit_tiny_0"] + [f"tree_big_{i}" for i in range(1, 11)] + base_lines[11:],
        )

        tree_only, err_t = vtg_git.collect_git_changes(repo)
        assert err_t is None
        tree_map = {c.path: c.rewrite_ratio for c in tree_only}

        merged, err_m = vtg_git.collect_git_changes(repo, since="2026-02-01T00:00:00Z")
        assert err_m is None
        merged_map = {c.path: c.rewrite_ratio for c in merged}

        # 不变量：同路径取 max(window_ratio, tree_ratio)
        assert merged_map["src/big_in_commit.py"] > tree_map["src/big_in_commit.py"]
        assert merged_map["src/big_in_commit.py"] >= 0.8
        assert merged_map["src/big_in_tree.py"] == pytest.approx(tree_map["src/big_in_tree.py"])
        assert merged_map["src/big_in_tree.py"] >= 0.8

    def test_root_commit_in_window_falls_back_to_empty_tree(self, tmp_path: Path) -> None:
        repo = _init_git_repo(tmp_path / "root_window")
        _write_lines(repo / "docs" / "root_doc.md", ["first commit content"])
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "root", commit_date="2026-03-01T00:00:00Z")

        changes, err = vtg_git.collect_git_changes(repo, since="2026-01-01T00:00:00Z")
        assert err is None
        assert {c.path: c.event for c in changes}["docs/root_doc.md"] == "file_added"

    def test_rev_list_failure_yields_empty_window_preserving_tree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = _init_git_repo(tmp_path / "rev_fail")
        _write_lines(repo / "docs" / "a.md", ["v1"])
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "c1", commit_date="2026-01-01T00:00:00Z")
        _write_lines(repo / "docs" / "a.md", ["v2"])

        real_run_git = vtg_git._run_git

        def _fail_rev_list(r: Path, args: list[str]) -> str | None:
            if args and args[0] == "rev-list":
                return None
            return real_run_git(r, args)

        monkeypatch.setattr(vtg_git, "_run_git", _fail_rev_list)
        changes, err = vtg_git.collect_git_changes(repo, since="2025-12-01T00:00:00Z")
        assert err is None
        assert [c.path for c in changes] == ["docs/a.md"]

    def test_parse_helpers_cover_events_renames_and_binary(self, tmp_path: Path) -> None:
        events = vtg_git._parse_name_status(
            "A\0docs\\new.md\0D\0docs/old.md\0R\0src/a.py\0src/b.py\0C\0src/x.py\0src/y.py\0M\0src/c.py\0"
        )
        assert events == {
            "docs/new.md": "file_added",
            "docs/old.md": "file_deleted",
            "src/b.py": "file_renamed",
            "src/y.py": "file_renamed",
            "src/c.py": "modified",
        }

        _write_lines(tmp_path / "src" / "c.py", [f"l{i}" for i in range(10)])
        ratios = vtg_git._parse_numstat(
            "-\t-\tassets/logo.png\n2\t1\tsrc/c.py\n3\t0\tsrc/old.py => src/new.py\nmalformed\n",
            tmp_path,
        )
        assert "assets/logo.png" not in ratios
        assert ratios["src/c.py"] == pytest.approx(0.3)
        assert "src/new.py" in ratios


# ── 2. verification_tier_gate 边界补齐 ───────────────────────────────


class TestGateProbeAndEdgeCases:
    def test_probe_config_path_upward_hit_dir_skip_and_root_miss(self, tmp_path: Path) -> None:
        cfg = tmp_path / "proj" / "config" / "verification-tier.yaml"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(_SAMPLE_CONFIG_YAML, encoding="utf-8")
        nested = tmp_path / "proj" / "a" / "b" / "c"
        nested.mkdir(parents=True)

        assert Path(vtg_gate.probe_config_path(tmp_path / "proj") or "") == cfg.resolve()
        assert Path(vtg_gate.probe_config_path(nested) or "") == cfg.resolve()

        # 同名目录非文件不得命中；到达根目录边界返回 None
        miss_root = tmp_path / "miss"
        (miss_root / "config" / "verification-tier.yaml").mkdir(parents=True)
        assert vtg_gate.probe_config_path(miss_root) is None
        assert vtg_gate.probe_config_path(Path(tmp_path.anchor)) is None

    def test_resolve_task_tier_non_git_invalid_config_clean_tree_and_t1(
        self, tmp_path: Path
    ) -> None:
        # 有配置但非 git 仓 → None
        plain = tmp_path / "plain"
        (plain / "config").mkdir(parents=True)
        (plain / "config" / "verification-tier.yaml").write_text(_SAMPLE_CONFIG_YAML, encoding="utf-8")
        assert vtg_gate.resolve_task_tier(plain) is None

        # 非法配置（defaults.category=content）→ None
        bad_repo = _init_git_repo(tmp_path / "bad_cfg", with_config=False)
        (bad_repo / "config").mkdir()
        (bad_repo / "config" / "verification-tier.yaml").write_text(
            "version: 1\nmapping: []\ndefaults:\n  category: content\n",
            encoding="utf-8",
        )
        _write_lines(bad_repo / "docs" / "a.md", ["x"])
        _git(bad_repo, "add", "-A")
        _git(bad_repo, "commit", "-qm", "init", commit_date="2026-01-01T00:00:00Z")
        _write_lines(bad_repo / "docs" / "a.md", ["y"])
        assert vtg_gate.resolve_task_tier(bad_repo) is None

        # 干净工作树 + 无窗口提交 → None；局部行为面修改 → T1
        repo = _init_git_repo(tmp_path / "t1_repo")
        _write_lines(repo / "src" / "app.py", [f"x_{i} = {i}" for i in range(20)])
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "base", commit_date="2026-01-01T00:00:00Z")
        assert vtg_gate.resolve_task_tier(repo, created_at="2026-05-01T00:00:00Z") is None

        _write_lines(repo / "src" / "app.py", ["x_0 = 99"] + [f"x_{i} = {i}" for i in range(1, 20)])
        r_t1 = vtg_gate.resolve_task_tier(repo, created_at="2026-05-01T00:00:00Z")
        assert r_t1 is not None
        assert r_t1.tier == "T1"
        assert r_t1.rule == "R4"

    @pytest.mark.parametrize(
        ("target_id", "expected"),
        [
            ("evaluator_agent", True),
            ("research_agent", True),
            ("  MODE_CODING/Evaluator_Agent  ", True),
            ("mode_research:research_agent", True),
            ("code_reviewer_agent_v2", False),
            ("main", False),
        ],
    )
    def test_is_review_verify_target_extended(self, target_id: str, expected: bool) -> None:
        assert vtg_gate.is_review_verify_target(target_id) is expected

    def test_gate_dispatch_t3_blocked_and_t1_allowed(self) -> None:
        blocked = vtg_gate.gate_dispatch("mode_research/research_agent", _tier("T3", rule="explore"))
        assert blocked == {"tier": "T3", "rule": "explore", "rationale": "test rationale"}
        assert vtg_gate.gate_dispatch("code_reviewer_agent", _tier("T1", rule="R4")) is None
        assert vtg_gate.gate_dispatch("code_writer_agent", _tier("T3", rule="explore")) is None

    def test_filter_metrics_agent_instance_key_and_empty_input(self) -> None:
        kept = vtg_gate.filter_metrics_by_tier(
            ["file_check::docs/a.md", "semantic_review::part1", "pytest_pass"],
            _tier("T0"),
            {"semantic_review"},
        )
        assert kept == ["file_check::docs/a.md", "pytest_pass"]
        assert vtg_gate.filter_metrics_by_tier([], _tier("T0"), {"semantic_review"}) == []


# ── 3. task_submit / task_evaluate 接线边界 ──────────────────────────

#: 三插件合并后的装载面：两工具并入 tasks 插件，提交面 = submit_tool.py、
#: 评估面 = tool.py（工具名与接线不变）。
_MERGED_TOOL_FILES = {"task_submit": "submit_tool.py", "task_evaluate": "tool.py"}


def _load_plugin_tool(mod_name: str, plugin_rel: str) -> Any:
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    plugin_dir = _SHARED_ROOT / "tasks"
    for d in (plugin_dir, _SHARED_ROOT, _SHARED_ROOT.parent, _SDK_ROOT):
        s = str(d)
        if s not in sys.path:
            sys.path.insert(0, s)
    spec = importlib.util.spec_from_file_location(mod_name, plugin_dir / _MERGED_TOOL_FILES[plugin_rel])
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(mod_name, None)
        raise
    return module


class TestWiringEdgeCases:
    def test_submit_gate_t1_allows_t3_blocks_and_missing_parent_row_allows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ts_mod = _load_plugin_tool("task_submit_tier_window_wiring_test", "task_submit")
        tool = ts_mod.TaskSubmitTool()

        repo = _init_git_repo(tmp_path / "submit_t1")
        _write_lines(repo / "src" / "mod.py", [f"m{i} = {i}" for i in range(20)])
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "base", commit_date="2026-01-01T00:00:00Z")
        _write_lines(repo / "src" / "mod.py", ["m0 = 42"] + [f"m{i} = {i}" for i in range(1, 20)])

        # 父行缺失 → 窗口锚 created_at 不可得 → fail-open 放行（不拿共享工作区
        # 无关脏文件误判档；created_at 读取已内联进闸，行为面在此级断言）
        monkeypatch.setattr(tool, "_read_state_rows", AsyncMock(return_value=[{"pipeline_id": "other"}]))
        assert _run(tool._gate_verification_tier("parent-1", str(repo), "code_reviewer_agent")) is None

        # T1 行为面修改 × 审查目标 → 放行
        monkeypatch.setattr(
            tool,
            "_read_state_rows",
            AsyncMock(return_value=[{"pipeline_id": "parent-1", "task.created_at": "2026-04-01T00:00:00Z"}]),
        )
        assert _run(tool._gate_verification_tier("parent-1", str(repo), "function_verifier_agent")) is None

        # T3 探索档 × 评估目标 → 拦截
        monkeypatch.setattr(
            ts_mod, "resolve_task_tier", lambda ws, created_at=None: _tier("T3", rule="explore")
        )
        blocked_t3 = _run(tool._gate_verification_tier("parent-1", str(repo), "evaluator_agent"))
        assert blocked_t3 is not None
        assert blocked_t3.success is False
        assert blocked_t3.error_code == "TIER_GATE_REVIEW_VERIFY_BLOCKED"
        assert blocked_t3.metadata["tier"] == "T3"

    def test_evaluate_metrics_by_tier_unresolvable_all_filtered_and_dotted_created_at(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        te_mod = _load_plugin_tool("task_evaluate_tier_window_wiring_test", "task_evaluate")
        monkeypatch.setattr(
            te_mod,
            "load_metric_definitions",
            lambda: {
                "file_check": {"evaluator_type": "tool"},
                "semantic_review": {"evaluator_type": "agent"},
            },
        )
        tool = te_mod.TaskEvaluateTool()

        # 非 git 目录（有 ws_meta 与 created_at 但 tier=None）→ fail-open 全量
        metrics = ["file_check::docs/a.md", "semantic_review"]
        task_non_git = types.SimpleNamespace(
            id="t-nongit",
            metadata={
                "evaluation_metric_ids": metrics,
                "ws_meta": {"path": str(tmp_path)},
                "created_at": "2026-04-01T00:00:00Z",
            },
        )
        assert tool._metrics_by_tier(task_non_git) == metrics

        # 真 git 仓 T0 + task.created_at 点号键形态 + 全 agent 指标全滤空保护
        repo = _init_git_repo(tmp_path / "eval_t0")
        _write_lines(repo / "docs" / "note.md", [f"n{i}" for i in range(20)])
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "base", commit_date="2026-01-01T00:00:00Z")
        _write_lines(repo / "docs" / "note.md", ["n0 edit"] + [f"n{i}" for i in range(1, 20)])
        _git(repo, "add", "docs/note.md")
        _git(repo, "commit", "-qm", "doc edit", commit_date="2026-04-01T10:00:00Z")

        task_dotted = types.SimpleNamespace(
            id="t-dotted",
            metadata={
                "evaluation_metric_ids": metrics,
                "ws_meta": {"path": str(repo)},
                "task.created_at": "2026-04-01T00:00:00Z",
            },
        )
        assert tool._metrics_by_tier(task_dotted) == ["file_check::docs/a.md"]

        task_only_agent = types.SimpleNamespace(
            id="t-agent-only",
            metadata={
                "evaluation_metric_ids": ["semantic_review"],
                "ws_meta": {"path": str(repo)},
                "task.created_at": "2026-04-01T00:00:00Z",
            },
        )
        assert tool._metrics_by_tier(task_only_agent) == ["semantic_review"]
