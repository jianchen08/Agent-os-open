# @feature: FP-DOCS 文档体系
"""提交通道暂存面契约（FP-DOCS AC-9「判定源 = 暂存面」、FP-JUDGMENT AC-13 V9；
ADR 2026-12-10-commit-channel-staged-scope）。

修复的缺陷：D 族四闸 / doc-paths / config-static 接入提交通道后仍扫工作目录——
别人的未跟踪草稿（载体未建的功能点文档）能让任何人的任何提交被拦（2026-12-10
实证：台账提交被 FP-PSLIST 草稿卡红，棘轮 93 > 91）。修复后：提交通道判 git index
（本次提交后将被存在的文件集），内容读暂存 blob。

防拟合：每组都是「暂存面 vs 全树档」双输入对照——同一仓、同一门禁，只换判定源，
结论必须随源翻转；另配「暂存坏件必红」，证明换的是判定源而不是放水。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(_REPO_ROOT / "scripts"), str(_REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import check_ac_completeness as cac  # noqa: E402
import check_ac_dependencies as cad  # noqa: E402
import check_ac_judgment_coverage as ajc  # noqa: E402
import check_carrier_exists as cce  # noqa: E402
import check_config_static as ccs  # noqa: E402
import check_doc_paths as cdp  # noqa: E402
import gate_neighborhood as gn  # noqa: E402
import judgment_gate as jg  # noqa: E402

from tests.gates.judgment_testkit import make_feature_doc, write_base_baseline  # noqa: E402

MAIN = "docs/req/FP-X/FP-X.md"
GOOD_CARRIER = "tests/test_x.py::test_y"

#: 别人的在途草稿：载体未建 + 缺判定条件 + 悬空依赖——四闸在它身上各有一条违例。
DRAFT = """---
doc_id: 20990101-fp-draft
type: feature
status: draft
---

# FP-DRAFT

## 说明

别人的在途草稿。

## AC

### AC-1 载体未建
**判定条件**
| 维度 | 契约 | 执行者 | 载体 | 阻断 |
|---|---|---|---|---|
| 存在 | 载体在 | 代码 | tests/test_missing.py::test_a | block |

### AC-2 缺判定条件
依赖 [[.../FP-NOPE/FP-NOPE.md]] AC-1。
"""

GATES = [cac, cce, cad, ajc]
GATE_IDS = ["ac-completeness", "carrier-exists", "ac-dependencies", "ac-judgment-coverage"]


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _arm(repo: Path) -> None:
    """载体到位 + 四闸基线归零并提交——此后任何一条违例都会让对应门禁翻红。"""
    _write(repo, "tests/test_x.py", "def test_y():\n    assert True\n")
    write_base_baseline(repo, "ac-completeness-baseline.txt", {cac.COUNT_KEY: 0})
    write_base_baseline(
        repo, "carrier-exists-baseline.txt", {"missing_files": 0, "missing_funcs": 0, "missing_record_dirs": 0}
    )
    write_base_baseline(repo, "ac-dependencies-baseline.txt", {"unresolved_refs": 0, "cycles": 0, "reverse_deps": 0})
    write_base_baseline(repo, "ac-judgment-coverage-baseline.txt", dict.fromkeys(ajc.KEYS_BY_KIND.values(), 0))
    jg.commit_all(repo, "arm")


def _untracked_draft(repo: Path) -> None:
    """别人的草稿：只在工作区，既没暂存也不属于本次提交。"""
    _write(repo, "docs/req/FP-DRAFT/FP-DRAFT.md", DRAFT)


@pytest.fixture(autouse=True)
def _isolated_scope():
    """档位与暂存面缓存是进程态：每个用例前后都复位，不外溢到别的测试模块。"""
    jg.set_staged(None)
    jg.reset_index_cache()
    yield
    jg.set_staged(None)
    jg.reset_index_cache()


@pytest.fixture
def commit_channel(monkeypatch, tmp_path):
    """模拟提交通道：检查集旋钮在位（check_pre_commit 下传的正是这个环境）。"""
    path = gn.dump_check_set({"docs/working/x.md"}, tmp_path)
    monkeypatch.setenv(gn.CHECK_SET_ENV, str(path))


# ── 事故回归：别人的未跟踪草稿不卡本次提交 ────────────────────────────────


@pytest.mark.parametrize("mod", GATES, ids=GATE_IDS)
def test_untracked_draft_does_not_block_commit_channel(repo, commit_channel, mod):
    _arm(repo)
    _untracked_draft(repo)
    assert mod.main([], root=repo) == 0
    jg.set_staged(False)  # 对照：同一仓换成全树档即红——红因确是那份未跟踪草稿
    assert mod.main([], root=repo) == 1


@pytest.mark.parametrize("mod", GATES, ids=GATE_IDS)
def test_explicit_staged_flag_selects_index_face(repo, monkeypatch, mod):
    _arm(repo)
    _untracked_draft(repo)
    monkeypatch.delenv(gn.CHECK_SET_ENV, raising=False)
    assert mod.main([], root=repo) == 1  # 全树档：磁盘上的草稿进判定
    assert mod.main(["--staged"], root=repo) == 0


# ── 换的是判定源不是放水：暂存坏件照红 ──────────────────────────────────


def test_staged_missing_carrier_is_blocked(repo, commit_channel):
    _arm(repo)
    _write(repo, MAIN, make_feature_doc(carrier="tests/test_missing.py::test_a"))
    jg.run_git(repo, "add", "-A")
    assert cce.main([], root=repo) == 1
    assert ajc.main([], root=repo) == 1


def test_staged_doc_without_judgment_table_is_blocked(repo, commit_channel):
    _arm(repo)
    _write(repo, MAIN, make_feature_doc().split("## AC")[0] + "## AC\n\n### AC-1 示例\n")
    jg.run_git(repo, "add", "-A")
    assert cac.main([], root=repo) == 1


def test_staged_unresolved_dependency_is_blocked(repo, commit_channel):
    _arm(repo)
    _write(repo, MAIN, make_feature_doc() + "\n依赖 [[.../FP-NOPE/FP-NOPE.md]] AC-1。\n")
    jg.run_git(repo, "add", "-A")
    assert cad.main([], root=repo) == 1


def test_unstaged_worktree_breakage_is_not_judged(repo, commit_channel):
    """判定源 = 暂存内容：工作区改坏但没暂存，提交里并不存在这份坏。"""
    _arm(repo)
    (repo / MAIN).write_text(make_feature_doc(carrier="tests/test_missing.py::test_a"), encoding="utf-8")
    assert cce.main([], root=repo) == 0
    assert ajc.main([], root=repo) == 0
    jg.set_staged(False)
    assert cce.main([], root=repo) == 1


def test_carrier_existing_only_untracked_is_missing_after_commit(repo, commit_channel):
    """反向漏检同修：磁盘上有、没暂存的「载体」不能替本次提交证明存在。"""
    _arm(repo)
    _write(repo, MAIN, make_feature_doc(carrier="tests/test_new.py::test_a"))
    jg.run_git(repo, "add", MAIN)
    _write(repo, "tests/test_new.py", "def test_a():\n    assert True\n")  # 只在工作区
    assert cce.main([], root=repo) == 1
    jg.set_staged(False)
    assert cce.main([], root=repo) == 0  # 全树档看得见磁盘文件——判定源确实换了
    jg.set_staged(None)
    jg.run_git(repo, "add", "-A")
    assert cce.main([], root=repo) == 0  # 暂存后即存在：index 一变，缓存随之失效


def test_func_resolution_follows_staged_blob(repo, commit_channel):
    _arm(repo)
    (repo / "tests" / "test_x.py").write_text("def test_z():\n    assert True\n", encoding="utf-8")
    assert cce.main([], root=repo) == 0  # 未暂存改名：提交里的测试函数仍是 test_y
    jg.run_git(repo, "add", "-A")
    assert cce.main([], root=repo) == 1  # 暂存改名后载体函数不可解析


# ── 活文档路径闸 / config 静态闸：同一契约 ────────────────────────────────


def _doc_paths_on(repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: str) -> None:
    monkeypatch.setattr(cdp, "ROOT", repo)
    monkeypatch.setattr(cdp, "LIVE_DOCS", [repo / live])
    monkeypatch.setenv(gn.CHECK_SET_ENV, str(gn.dump_check_set({live}, tmp_path)))


def test_doc_paths_judges_staged_blob_and_index(repo, monkeypatch, tmp_path):
    guide = "docs/guides/a.md"
    _write(repo, "docs/target.md", "# t\n")
    _write(repo, guide, "见 `docs/target.md`。\n")
    jg.commit_all(repo, "guide")
    _doc_paths_on(repo, monkeypatch, tmp_path, guide)

    _write(repo, "docs/new_target.md", "# n\n")  # 只在工作区、未暂存
    _write(repo, guide, "见 `docs/new_target.md`。\n")
    jg.run_git(repo, "add", guide)
    assert cdp.main() == 1  # 提交后该路径不存在
    jg.run_git(repo, "add", "-A")
    assert cdp.main() == 0

    (repo / guide).write_text("见 `docs/nowhere.md`。\n", encoding="utf-8")  # 未暂存改坏
    assert cdp.main() == 0  # 判暂存 blob
    jg.set_staged(False)
    assert cdp.main() == 1


def test_config_static_judges_staged_face(monkeypatch, repo, commit_channel):
    monkeypatch.setattr(ccs, "ROOT", repo)
    monkeypatch.setattr(ccs, "CONFIG_DIR", repo / "config")
    _write(repo, "config/a.yaml", "k: 1\n")
    jg.commit_all(repo, "cfg")

    _write(repo, "config/broken.yaml", "k: [unclosed\n")  # 别人的未跟踪坏 yaml
    (repo / "config" / "a.yaml").write_text("k: [also\n", encoding="utf-8")  # 未暂存改坏
    assert ccs.main() == 0
    jg.set_staged(False)
    assert ccs.main() == 1
    jg.set_staged(None)
    jg.run_git(repo, "add", "config/broken.yaml")
    assert ccs.main() == 1  # 暂存的坏 yaml 照红


# ── 共享底座：档位解析与暂存面原语 ──────────────────────────────────────


class TestStagedScopeResolution:
    def test_check_set_knob_implies_staged(self, monkeypatch, tmp_path):
        monkeypatch.delenv(jg.STAGED_ENV, raising=False)
        monkeypatch.setenv(gn.CHECK_SET_ENV, str(gn.dump_check_set({"a"}, tmp_path)))
        assert jg.staged_scope() is True

    def test_staged_env_knob_selects_staged(self, monkeypatch):
        monkeypatch.delenv(gn.CHECK_SET_ENV, raising=False)
        monkeypatch.setenv(jg.STAGED_ENV, "1")
        assert jg.staged_scope() is True

    def test_default_is_worktree(self, monkeypatch):
        monkeypatch.delenv(jg.STAGED_ENV, raising=False)
        monkeypatch.delenv(gn.CHECK_SET_ENV, raising=False)
        assert jg.staged_scope() is False

    def test_explicit_override_beats_env(self, monkeypatch, tmp_path):
        monkeypatch.setenv(gn.CHECK_SET_ENV, str(gn.dump_check_set({"a"}, tmp_path)))
        jg.set_staged(False)
        assert jg.staged_scope() is False
        monkeypatch.delenv(gn.CHECK_SET_ENV, raising=False)
        jg.set_staged(True)
        assert jg.staged_scope() is True


@pytest.fixture
def staged():
    """显式选暂存面档（不经环境旋钮）。"""
    jg.set_staged(True)


class TestIndexFace:
    def test_index_files_exclude_untracked_and_staged_deletion(self, repo, staged):
        _write(repo, "docs/b.md", "# b\n")
        jg.run_git(repo, "add", "-A")
        _write(repo, "docs/untracked.md", "# u\n")
        jg.run_git(repo, "rm", "-q", "--cached", MAIN)
        files = jg.index_files(repo, "docs/")
        assert "docs/b.md" in files
        assert "docs/untracked.md" not in files
        assert MAIN not in files  # 暂存删除 = 提交后不存在

    def test_read_index_doc_reads_staged_not_worktree(self, repo, staged):
        (repo / MAIN).write_text("工作区版本\n", encoding="utf-8")
        jg.run_git(repo, "add", MAIN)
        (repo / MAIN).write_text("未暂存版本\n", encoding="utf-8")
        assert jg.read_index_doc(repo, MAIN) == "工作区版本\n"

    def test_read_missing_index_path_raises(self, repo, staged):
        _write(repo, "docs/untracked.md", "# u\n")
        with pytest.raises(RuntimeError):
            jg.read_index_doc(repo, "docs/untracked.md")

    def test_path_exists_covers_file_and_dir_prefix(self, repo, staged):
        assert jg.path_exists(repo, MAIN) is True
        assert jg.path_exists(repo, "docs/req/FP-X/") is True
        assert jg.path_exists(repo, "docs/req/") is True
        assert jg.path_exists(repo, "docs/nowhere/") is False
        assert jg.path_is_file(repo, MAIN) is True
        assert jg.path_is_file(repo, "docs/req/") is False

    def test_cache_refreshes_after_index_change(self, repo, staged):
        assert jg.path_exists(repo, "docs/later.md") is False
        _write(repo, "docs/later.md", "# l\n")
        assert jg.path_exists(repo, "docs/later.md") is False  # 仍未跟踪
        jg.run_git(repo, "add", "docs/later.md")
        assert jg.path_exists(repo, "docs/later.md") is True  # 同进程内 index 一变即重读


def test_env_error_is_fail_closed(repo, monkeypatch, capsys):
    """git 不可用 = 环境错 2（不是绿、也不是带栈崩溃；run_gates 把 2 记 skipped，不判绿）。"""

    def _broken(*_args, **_kwargs):
        raise RuntimeError("git 不可用")

    monkeypatch.setattr(jg, "read_index_doc", _broken)
    assert cac.main(["--staged"], root=repo) == 2
    assert "环境不可判" in capsys.readouterr().err


def test_registry_covers_every_commit_channel_gate():
    """V9 真值自洽：提交通道每个门禁都登记了提交面，且没有任何整面扫工作区的形态
    （用户裁定 2026-12-10：提交时只跑相关的）。"""
    assert gn.commit_channel_gate_ids() == frozenset(gn.COMMIT_FACE)
    assert sorted(gn.COMMIT_FACE_KINDS) == ["staged", "subset"]
    assert set(gn.COMMIT_FACE.values()) <= gn.COMMIT_FACE_KINDS
