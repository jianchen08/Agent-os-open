# @feature: FP-GATE pre-commit 车道感知 CI 触发器 | @ci: python-coverage
"""验收 V-D（独立验收方签发）：pre-commit 提交通道与邻域图的行为契约锁。

与实现方自测（``test_pre_commit_incremental.py`` / ``test_gate_neighborhood.py`` /
``test_check_pre_commit.py``）相互独立——本文件不复用其夹具，临时文档树与临时 git 仓
在此自建。断言分两类：

- **已独立验证的契约**（必须绿）：变更集只取暂存面、检查集 = 变更集 ∪ 两图各扩 N 跳
  （双向）、跳数旋钮、车道门禁总集不变且必须全量件只是移出提交通道、产物红闸看暂存区。
- **缺陷锁**（``xfail(strict=True)``）：断言的是**应当成立**而当前实现不成立的行为。
  实现修好后变 XPASS，strict 报错，届时摘掉标记。缺陷编号对应对应验收交回清单。
  V-D-08 / V-D-10 已于 2026-11-26 修复复核通过摘标记（9174c3cccd / 3975277374）。
  遗留缺陷锁：V-D-09（仅 POSIX 下运行）、V-D-11（实现收敛为「分类谓词单源、全量枚举面
  不变」，本用例首条断言要求全量行为改变，与调度方裁定冲突——维持 XFAIL，待验收复核
  后改写或摘除）。

本文件对实现方只读：修实现使其通过，不改断言。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SCRIPTS = str(Path(__file__).resolve().parents[2] / "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import check_pre_commit as pc  # noqa: E402
import check_test_traceability as ctt  # noqa: E402
import gate_neighborhood as gn  # noqa: E402
import graph_check  # noqa: E402
import graph_model as gm  # noqa: E402
import ruff_commit_face as rcf  # noqa: E402

#: 临时仓里的 git 调用：身份内联、禁用一切钩子与签名，提交不触碰调用方环境。
_GIT = ["git", "-c", "user.name=accept", "-c", "user.email=accept@example.invalid", "-c", "commit.gpgsign=false"]
_NO_HOOKS = ["-c", "core.hooksPath=no-hooks-directory"]

#: 改造前车道映射里的门禁总集（13 个）——「必须全量件移出提交通道且一条不删」的对照基线。
LANE_TOTAL_BEFORE = {
    "doc-baseline-sync",
    "doc-paths",
    "traceability-gate",
    "graph-check",
    "doc-frontmatter",
    "working-index-fresh",
    "kernel-fmt",
    "kernel-clippy",
    "plugins-lint",
    "sdk-lint",
    "scripts-lint",
    "config-static",
    "frontend-lint",
    "frontend-lint-type",  # 2026-11-30 两层化新增慢车道门禁（ADR frontend-lint-two-tier-fast-lane）
    # AC 判断体系 D 族四闸（FP-JUDGMENT，gate-change ADR
    # 2026-12-09-ac-judgment-coverage-gate）——docs/tests 车道增补，一条不删。
    "ac-completeness",
    "carrier-exists",
    "ac-dependencies",
    "ac-judgment-coverage",
}

ONE_FILE_PER_LANE = (
    "docs/working/x.md",
    "kernel/crates/api/src/x.rs",
    "plugins/shared/x/server.py",
    "plugins/sdk/src/x.py",
    "scripts/x.py",
    "config/x.yaml",
    "frontend/src/x.tsx",
    "tests/gates/test_x.py",
)


def _doc(root: Path, rel: str, doc_id: str, *links: str) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(f"- 见 [[{target}]]" for target in links)
    path.write_text(f"---\ndoc_id: {doc_id}\ntype: report\nstatus: active\n---\n\n# {doc_id}\n\n{body}\n", encoding="utf-8")
    return rel


def _chain(root: Path, count: int) -> list[str]:
    """c1 → c2 → … ：每篇只引用下一篇（doc_id 双链）。"""
    rels = [f"docs/working/c{i}.md" for i in range(1, count + 1)]
    ids = [f"20261126-c{i}" for i in range(1, count + 1)]
    for rel, doc_id, nxt in zip(rels, ids, [*ids[1:], ""], strict=True):
        _doc(root, rel, doc_id, *([nxt] if nxt else []))
    return rels


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitkeep").write_text("", encoding="utf-8")
    git = [*_GIT, *_NO_HOOKS, "-c", "core.autocrlf=false"]
    subprocess.run([*git, "init", "-q"], cwd=repo, check=True)
    subprocess.run([*git, "add", ".gitkeep"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-qm", "init"], cwd=repo, check=True)
    return repo


# ── 已验证的契约：检查集读写 ─────────────────────────────────────────


def test_check_set_round_trip_and_unreadable_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = gn.dump_check_set({"b.md", "a.py", "a.py"}, tmp_path)
    assert gn.load_check_set(str(path)) == frozenset({"a.py", "b.md"})
    with pytest.raises(gn.CheckSetError):
        gn.load_check_set(str(tmp_path / "missing.txt"))
    monkeypatch.delenv(gn.CHECK_SET_ENV, raising=False)
    assert gn.load_check_set() is None  # 未设旋钮 = 全量模式


# ── 已验证的契约：车道分流（一条不删）─────────────────────────────────


def test_lane_gate_universe_is_unchanged_and_full_only_is_moved_out_not_deleted() -> None:
    universe = {gate for _, _, gates in gn.LANE_GATES for gate in gates}
    assert universe == LANE_TOTAL_BEFORE
    assert gn.FULL_ONLY_GATES <= universe
    assert pc.LANE_GATES is gn.LANE_GATES and pc.FULL_ONLY_GATES is gn.FULL_ONLY_GATES  # re-export 单源
    assert set(pc.commit_lane_gates(list(ONE_FILE_PER_LANE))) == universe - gn.FULL_ONLY_GATES


def test_test_files_form_their_own_lane() -> None:
    for rel in ("tests/gates/test_a.py", "plugins/shared/p/tests/test_b.py", "frontend/src/a.test.tsx"):
        assert "traceability-gate" in pc.commit_lane_gates([rel]), rel
    assert "traceability-gate" not in pc.commit_lane_gates(["scripts/x.py"])


    def test_frontend_lane_runs_fast_lane_lint_in_commit_channel(self):
        """前端车道快检回归（2026-11-30 签发需求=任务书「提交只跑快车道」；
        ADR 2026-11-30-frontend-lint-two-tier-fast-lane 落地 2026-11-25 被否
        方案 5 的「后续」——原「必须全量」口径随两层化失效）：classify 完整
        映射含 frontend-lint，提交通道同样含（快车道检查集零容忍）。"""
        assert pc.classify_lanes(["frontend/e2e/specs/x.spec.ts"])["gates"] == ("frontend-lint", "frontend-lint-type")
        assert pc.commit_lane_gates(["frontend/src/x.tsx"]) == ("frontend-lint",)


# ── 已验证的契约：邻域双向扩展与跳数旋钮 ─────────────────────────────


def test_neighborhood_is_bidirectional_and_contains_the_change_set(tmp_path: Path) -> None:
    referrer = _doc(tmp_path, "docs/working/a.md", "20261126-a", "20261126-b")
    target = _doc(tmp_path, "docs/working/b.md", "20261126-b")
    other = _doc(tmp_path, "docs/working/c.md", "20261126-c")
    around_target = gn.neighborhood(tmp_path, [target], hops=1)
    assert around_target == {target, referrer}  # 改被引文档：引用者入集
    assert target in gn.neighborhood(tmp_path, [referrer], hops=1)
    assert other not in around_target
    assert {target, other} <= gn.neighborhood(tmp_path, [target, other], hops=1)


def test_hops_knob_cli_env_and_clamping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c1, c2, c3, c4 = _chain(tmp_path, 4)
    monkeypatch.delenv(gn.HOPS_ENV, raising=False)
    one = gn.neighborhood(tmp_path, [c1], hops=1)
    two = gn.neighborhood(tmp_path, [c1], hops=2)
    assert one == {c1, c2}
    assert two == {c1, c2, c3}
    assert one < two  # 跳数 2 的检查集严格变大
    monkeypatch.setenv(gn.HOPS_ENV, "3")
    assert gn.neighborhood(tmp_path, [c1]) == {c1, c2, c3, c4}
    assert gn.neighborhood(tmp_path, [c1], hops=2) == two  # CLI 显式值优先于 env
    assert gn.neighborhood(tmp_path, [c1], hops=0) == one  # 下限 1
    assert gn.neighborhood(tmp_path, [c1], hops=-3) == one
    monkeypatch.setenv(gn.HOPS_ENV, "abc")
    assert gn.resolve_hops(None) == gn.DEFAULT_HOPS


def test_code_dependency_graph_is_bidirectional_inside_the_domain(tmp_path: Path) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "a.py").write_text("import b\n", encoding="utf-8")
    (tmp_path / "scripts" / "b.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "d.py").write_text("import b\n", encoding="utf-8")  # 别的域：不进索引
    fwd, back = gn.build_code_dep_graph(tmp_path, ["scripts/a.py"])
    assert fwd == {"scripts/a.py": {"scripts/b.py"}}
    assert back == {"scripts/b.py": {"scripts/a.py"}}
    assert "scripts/b.py" in gn.neighborhood(tmp_path, ["scripts/a.py"])
    assert "scripts/a.py" in gn.neighborhood(tmp_path, ["scripts/b.py"])


# ── 已验证的契约：变更集 = 暂存面（真实 git 仓）────────────────────────


def test_changed_set_is_the_staged_face_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    (repo / "untracked.md").write_text("x\n", encoding="utf-8")
    (repo / "tracked.md").write_text("old\n", encoding="utf-8")
    subprocess.run([*_GIT, *_NO_HOOKS, "add", "tracked.md"], cwd=repo, check=True)
    subprocess.run([*_GIT, *_NO_HOOKS, "commit", "-qm", "tracked"], cwd=repo, check=True)
    (repo / "tracked.md").write_text("old + unstaged edit\n", encoding="utf-8")  # 未暂存改动
    (repo / "staged.md").write_text("staged\n", encoding="utf-8")
    subprocess.run([*_GIT, *_NO_HOOKS, "add", "staged.md"], cwd=repo, check=True)
    (repo / "staged.md").write_text("staged + later unstaged edit\n", encoding="utf-8")
    assert pc.staged_paths(repo) == ["staged.md"]
    monkeypatch.chdir(repo)
    assert gn.git_changed_files() == ["staged.md"]  # 两个入口同一口径：git diff --cached --name-only


def test_artifact_gate_looks_at_the_staged_face(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "app-mobile").mkdir()
    (repo / "app-mobile" / "probe.apk").write_bytes(b"\0" * 64)
    (repo / "notes.md").write_text("x\n", encoding="utf-8")
    subprocess.run([*_GIT, *_NO_HOOKS, "add", "app-mobile/probe.apk", "notes.md"], cwd=repo, check=True)
    reds = pc.check_staged_artifacts(repo, ["app-mobile/probe.apk", "notes.md"])
    assert len(reds) == 1 and "app-mobile/probe.apk" in reds[0]
    assert pc.check_staged_artifacts(repo, ["notes.md"]) == []


# ── 已验证的契约：子集模式的测试文件判定（与全量一致的部分）──────────


@pytest.mark.parametrize(
    "rel",
    ["tests/gates/test_x.py", "plugins/shared/p/tests/test_y.py", "frontend/src/a.test.tsx", "frontend/src/a.test.ts"],
)
def test_subset_test_file_rule_accepts_what_full_mode_accepts(rel: str) -> None:
    assert ctt._is_test_rel(rel, "") is True


@pytest.mark.parametrize("rel", ["scripts/x.py", "plugins/shared/p/util.py", "frontend/src/a.ts", "docs/x.md"])
def test_subset_test_file_rule_rejects_what_full_mode_rejects(rel: str) -> None:
    assert ctt._is_test_rel(rel, "") is False


# ── 缺陷锁：断言应当成立的行为（xfail strict，修好后须摘标记）──────────


# V-D-08 修复复核通过（9174c3cccd：is_dependency_dir 形态剪枝，.venv* / venv-* / target-* 前缀等），2026-11-26 摘标记。
def test_virtualenv_variants_are_not_scanned_by_the_code_graph(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``.venv-hindsight`` 里的上万个 .py 不应被逐个解析（实测使钩子多出 61.5 秒 / WSL 192 秒）。"""
    marker = "VD_VENV_MARKER = 1\nimport server\n"
    venv_file = tmp_path / "plugins/shared/hindsight_memory/.venv-hindsight/site-packages/pkg/mod.py"
    venv_file.parent.mkdir(parents=True)
    venv_file.write_text(marker, encoding="utf-8")
    (tmp_path / "plugins/shared/hindsight_memory/server.py").write_text("X = 1\n", encoding="utf-8")
    parsed: list[str] = []
    real_parse = gn.ast.parse

    def spy(source: str, *args: object, **kwargs: object) -> object:
        parsed.append(source)
        return real_parse(source, *args, **kwargs)

    monkeypatch.setattr(gn.ast, "parse", spy)
    gn.build_code_dep_graph(tmp_path, ["plugins/shared/hindsight_memory/server.py"])
    assert not any("VD_VENV_MARKER" in source for source in parsed)


# V-D-10 修复复核通过（3975277374：局部矩阵判定单源化，_check_matrix 只判依赖图边规则），2026-11-26 摘标记。
def test_full_mode_reports_each_matrix_finding_once() -> None:
    meta = gm.DocMeta(doc_id="20261126-plan-x", type="plan", status="active", path="docs/working/x.md")
    findings = graph_check.check_graph({"edges": []}, [meta], [])
    assert len([text for text in findings if "plan" in text]) == 1


@pytest.mark.xfail(
    strict=True,
    reason="V-D-11 子集模式 _is_test_rel 比全量 find_test_files 多认 src 内嵌 #[cfg(test)] 的 .rs",
)
def test_subset_test_file_rule_agrees_with_full_mode_for_embedded_rust_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "kernel/crates/api/src/thing.rs"
    src.parent.mkdir(parents=True)
    text = "pub fn f() {}\n\n#[cfg(test)]\nmod tests {}\n"
    src.write_text(text, encoding="utf-8")
    monkeypatch.setattr(ctt, "ROOT", tmp_path)
    assert ctt.find_test_files() == []  # 全量：src 内嵌测试模块的源文件不是测试文件
    assert ctt._is_test_rel("kernel/crates/api/src/thing.rs", text) is False


@pytest.mark.skipif(os.name == "nt", reason="该缺陷只在 POSIX 下成立：Windows 上选中 ruff.exe 是正确配对")
def test_ruff_resolver_never_selects_a_foreign_platform_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """WSL 访问 /mnt/* 时存在的文件一律报可执行：.venv/Scripts/ruff.exe 排在 Linux ruff 之前被选中。

    V-D-09 已修（解析序平台匹配优先）：曾 xfail(strict) 记录缺陷，CI 实测 XPASS
    后摘牌转正为防回潮守卫（基线只许收紧方向）。
    """
    (tmp_path / ".venv" / "Scripts").mkdir(parents=True)
    (tmp_path / ".venv" / "Scripts" / "ruff.exe").write_bytes(b"MZ\x90\x00fake")
    linux = tmp_path / ".task_runtime" / "pyuser" / "bin" / "ruff"
    linux.parent.mkdir(parents=True)
    linux.write_bytes(b"\x7fELFfake")
    monkeypatch.setattr(rcf, "ROOT", tmp_path)
    monkeypatch.setattr(rcf.shutil, "which", lambda _name: None)  # 钩子环境：ruff 不在 PATH
    monkeypatch.setattr(rcf.Path, "home", lambda: tmp_path / "home")  # 不受调用方真实 home 影响
    monkeypatch.setattr(rcf.os, "access", lambda path, _mode: Path(path).is_file())  # /mnt/* 语义：存在即可执行
    argv = rcf._ruff_argv()
    assert argv[0] == str(linux)  # 平台匹配的 Linux ruff 应先于异平台的 ruff.exe
    assert not argv[0].endswith(".exe")
