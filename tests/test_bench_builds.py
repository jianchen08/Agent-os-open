# @feature: FP-0.2.内核内存治理 同负载基准测量脚手架（三构建计划） | @ci: timing
"""bench_builds 行为测试：分账清单解析、fail-closed 校验、去 Bug 后基线的挑选计划。

清单文件格式：每行 `哈希 分账 [键=值…]`，分账 ∈ {bug, opt}；`paths=a,b` 表示混合
提交按文件清单挑；`baseline=include` 表示这笔优化因依赖关系带进基线构建。哈希
一律来自清单文件（权威来源 = 台账「分账表」），脚本不写死任何哈希。git 面用
假 runner 驱动，不触碰真实仓库。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_BENCH_DIR = Path(__file__).resolve().parents[1] / "scripts" / "perf_baseline"
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

import bench_builds as bld  # noqa: E402
from bench_sampler import RunResult  # noqa: E402

pytestmark = [pytest.mark.unit]

BASELINE = "2bd1df330"

# 假仓库：哈希 → 提交触及的文件；ancestor_bad 不在基线之后。
FAKE_FILES: dict[str, list[str]] = {
    "a6490ee5": [
        "frontend/src/utils/userScopedStorage.ts",
        "frontend/src/utils/__tests__/userScopedStorage.legacyCleanup.test.ts",
    ],
    "e60240db3": [
        "frontend/src/services/api/session.ts",
        "frontend/src/services/api/__tests__/pipelinesStatesRetry.test.ts",
    ],
    "9d3875cf3": ["kernel/crates/invoker/src/invoker/host_job.rs"],
    "feed1234": ["kernel/crates/engine/src/store.rs", "kernel/crates/engine/Cargo.toml", "docs/notes.md"],
    "cafe0001": ["frontend/src/stores/fileEditorRegistry.ts"],
    "beef0002": ["frontend/src/stores/pipelineMessagePersistence.ts"],
    "aaa000111": ["kernel/crates/engine/src/store.rs"],
}


def fake_git(cmd: list[str]) -> RunResult:
    if cmd[:3] == ["git", "rev-parse", "--verify"]:
        token = cmd[3].removesuffix("^{commit}")
        return RunResult(0 if token in FAKE_FILES else 1, token + "\n" if token in FAKE_FILES else "", "")
    if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
        return RunResult(0 if cmd[4] != "aaa000111" else 1, "", "")
    if cmd[:4] == ["git", "show", "--name-only", "--format="]:
        files = FAKE_FILES.get(cmd[4])
        return RunResult(0, "".join(f + "\n" for f in files) if files else "", "fatal: bad object")
    raise AssertionError(f"假 git 不认识：{cmd}")


def make_rows() -> list[bld.BuildRow]:
    return [
        bld.BuildRow("a6490ee5", "bug", ()),
        bld.BuildRow("e60240db3", "bug", ()),
        bld.BuildRow("beef0002", "opt", ()),
        bld.BuildRow("feed1234", "bug", ("kernel/crates/engine/src/store.rs",)),
        bld.BuildRow("cafe0001", "opt", (), include_in_baseline=True),
    ]


class TestParse:
    def test_parse_accepts_comments_kwargs_and_paths(self) -> None:
        text = "\n".join(
            [
                "# 注释行",
                "a6490ee5 bug",
                "e60240db3 bug   # 行尾注释也放行",
                "beef0002 opt",
                "feed1234 bug paths=kernel/crates/engine/src/store.rs,kernel/crates/engine/Cargo.toml",
                "cafe0001 opt baseline=include",
            ]
        )
        rows = bld.parse_build_list(text)
        assert [r.hash for r in rows] == ["a6490ee5", "e60240db3", "beef0002", "feed1234", "cafe0001"]
        assert [r.account for r in rows] == ["bug", "bug", "opt", "bug", "opt"]
        assert rows[3].paths == ("kernel/crates/engine/src/store.rs", "kernel/crates/engine/Cargo.toml")
        assert rows[4].include_in_baseline is True
        assert rows[0].include_in_baseline is False
        assert rows[0].paths == ()

    def test_parse_rejects_bad_account_duplicate_and_garbage(self) -> None:
        with pytest.raises(ValueError, match="分账"):
            bld.parse_build_list("a6490ee5 fix")
        with pytest.raises(ValueError, match="重复"):
            bld.parse_build_list("a6490ee5 bug\na6490ee5 opt")
        with pytest.raises(ValueError, match="无法解析"):
            bld.parse_build_list("只是一个孤零零的词")
        with pytest.raises(ValueError, match="paths"):
            bld.parse_build_list("a6490ee5 bug paths=")
        with pytest.raises(ValueError, match="baseline"):
            bld.parse_build_list("a6490ee5 bug baseline=include")

    def test_parse_empty_list_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="为空"):
            bld.parse_build_list("# 只有注释\n\n")


class TestValidate:
    def test_validate_passes_on_well_formed_rows(self) -> None:
        rows = [
            bld.BuildRow("a6490ee5", "bug", ()),
            bld.BuildRow("feed1234", "bug", ("kernel/crates/engine/src/store.rs",)),
            bld.BuildRow("cafe0001", "opt", (), include_in_baseline=True),
        ]
        problems = bld.validate_rows(rows, fake_git, BASELINE)
        assert problems == []

    def test_validate_reports_every_problem_fail_closed(self) -> None:
        rows = [
            bld.BuildRow("0bad000", "bug", ()),
            bld.BuildRow("aaa000111", "bug", ()),
            bld.BuildRow("feed1234", "bug", ("kernel/crates/engine/Cargo.toml", "不在提交里的路径.txt")),
        ]
        problems = bld.validate_rows(rows, fake_git, BASELINE)
        assert len(problems) == 3
        assert any("不存在" in p and "0bad000" in p for p in problems)
        assert any("修复前提交" in p and "aaa000111" in p for p in problems)
        assert any("不在该提交" in p and "feed1234" in p for p in problems)

    def test_validate_empty_selection_is_rejected(self) -> None:
        rows = [bld.BuildRow("beef0002", "opt", ())]
        with pytest.raises(ValueError, match="没有任何 bug"):
            bld.validate_rows(rows, fake_git, BASELINE)


class TestPlan:
    def test_plan_whole_and_paths_and_carried_opts(self) -> None:
        rows = make_rows()
        plan = bld.plan_de_bug(rows, fake_git, BASELINE)
        assert [step.hash for step in plan.picks] == ["a6490ee5", "e60240db3", "feed1234", "cafe0001"]
        assert plan.picks[0].mode == "whole"
        assert plan.picks[0].commands == ("git cherry-pick a6490ee5",)
        paths_step = plan.picks[2]
        assert paths_step.mode == "paths"
        assert paths_step.included == ("kernel/crates/engine/src/store.rs",)
        assert paths_step.excluded == ("docs/notes.md", "kernel/crates/engine/Cargo.toml")
        assert paths_step.commands[0] == "git cherry-pick -n feed1234"
        assert paths_step.commands[1] == (
            "git restore --source=HEAD --staged --worktree -- docs/notes.md kernel/crates/engine/Cargo.toml"
        )
        assert paths_step.commands[2] == 'git commit -m "partial(feed1234): 只挑分账清单内路径"'
        assert plan.carried_opts == ("cafe0001",)
        # 顺序保持清单给定的时间序，不重排
        assert [s.hash for s in plan.picks] == [
            r.hash for r in make_rows() if r.account == "bug" or r.include_in_baseline
        ]

    def test_plan_without_carried_opts(self) -> None:
        rows = [bld.BuildRow("a6490ee5", "bug", ()), bld.BuildRow("beef0002", "opt", ())]
        plan = bld.plan_de_bug(rows, fake_git, BASELINE)
        assert [s.hash for s in plan.picks] == ["a6490ee5"]
        assert plan.carried_opts == ()


class TestPlanSet:
    def test_plan_set_and_render(self) -> None:
        rows = make_rows()
        plan_set = bld.plan_builds(rows, fake_git, BASELINE, final_ref="9f1c6e7cb")
        assert plan_set.pre == BASELINE
        assert plan_set.final == "9f1c6e7cb"
        assert plan_set.de_bug.pick_count == 4
        assert plan_set.de_bug.carried_opts == ("cafe0001",)
        text = bld.render_plan(plan_set)
        assert "2bd1df330" in text
        assert "9f1c6e7cb" in text
        assert "去 Bug 后" in text
        assert "带进基线的优化项" in text
        assert "git cherry-pick a6490ee5" in text
        assert "git cherry-pick -n feed1234" in text


class TestMain:
    def test_main_renders_plan_from_list_file(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        list_file = tmp_path / "ledger.tsv"
        list_file.write_text("a6490ee5 bug\nfeed1234 bug paths=kernel/crates/engine/src/store.rs\n", encoding="utf-8")
        argv = ["--list", str(list_file), "--baseline", BASELINE, "--final", "9f1c6e7cb"]
        assert bld.main(argv, git=fake_git) == 0
        out = capsys.readouterr().out
        assert "去 Bug 后" in out
        assert "git cherry-pick a6490ee5" in out

    def test_main_check_mode_fails_on_bad_hash(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        list_file = tmp_path / "ledger.tsv"
        list_file.write_text("0bad000 bug\n", encoding="utf-8")
        argv = ["--list", str(list_file), "--baseline", BASELINE, "--final", "9f1c6e7cb", "--check"]
        assert bld.main(argv, git=fake_git) == 1
        assert "不存在" in capsys.readouterr().err
