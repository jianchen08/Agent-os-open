# @feature: FP-0.2.dev_toolkit | @vision: V3 可嵌入
"""gate_neighborhood 判定面：提交增量检查的邻域图与检查集查询。

意图（方案 c966daacaf83 §十一）：pre-commit 从全仓扫描改为增量检查——
检查集 = 变更集 ∪ 经文档双链图/代码依赖图扩 N 跳（默认 1，双向）的邻域；
可增量车道只跑命中检查集的面，必须全量车道（索引新鲜度/基线棘轮族）移出
提交通道。断行为：改 a 时引用者（反向边）必须入集——防引用悬空。

防拟合：引用对称性做性质断言（改引用者或被引者，双方互入集）；
≥2 组有区分度输入（doc_id 形态 / 路径形态双链；import 正向 / 反向）。
"""

from __future__ import annotations

import subprocess
import sys
import unittest.mock
import warnings
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_scripts = str(ROOT / "scripts")
if _scripts not in sys.path:
    sys.path.insert(0, _scripts)

import gate_neighborhood as gn  # noqa: E402


class TestDocLinkGraph:
    """文档双链图：doc_id 形态与路径形态两类边都要建出来。"""

    def _seed_repo(self, tmp_path: Path) -> Path:
        root = tmp_path / "repo"
        (root / "docs" / "working").mkdir(parents=True)
        (root / "docs" / "decisions").mkdir(parents=True)
        (root / "docs" / "working" / "a.md").write_text(
            "---\ndoc_id: 20261125-aaa\ntype: ledger\nstatus: draft\n---\n\n"
            "# A\n\n依据 [[20261125-bbb|取代]]。\n",
            encoding="utf-8",
        )
        (root / "docs" / "working" / "b.md").write_text(
            "---\ndoc_id: 20261125-bbb\ntype: ledger\nstatus: draft\n---\n\n# B\n",
            encoding="utf-8",
        )
        (root / "docs" / "guides").mkdir(parents=True)
        (root / "docs" / "guides" / "g.md").write_text(
            "# G\n\n配置见 `docs/working/b.md`，参考 [[scripts/tool.py]]。\n",
            encoding="utf-8",
        )
        (root / "scripts").mkdir()
        (root / "scripts" / "tool.py").write_text("print('x')\n", encoding="utf-8")
        return root

    def test_docid_wikilink_builds_both_directions(self, tmp_path):
        root = self._seed_repo(tmp_path)
        fwd, back = gn.build_doc_link_graph(root)
        # 正向：a.md 引用 b.md（doc_id 解析到文件路径）
        assert fwd["docs/working/a.md"] >= {"docs/working/b.md"}
        # 反向：b.md 被引用 → 引用者 a.md 在集
        assert "docs/working/a.md" in back["docs/working/b.md"]

    def test_path_and_file_wikilinks_resolve(self, tmp_path):
        root = self._seed_repo(tmp_path)
        fwd, back = gn.build_doc_link_graph(root)
        # 路径形态双链（文中路径引用，非 [[...]] 语法不建边——双链图只认 [[]]）
        assert fwd["docs/working/b.md"] == set() or "docs/guides/g.md" in back["docs/working/b.md"]
        assert fwd["docs/guides/g.md"] >= {"scripts/tool.py"}
        assert "docs/guides/g.md" in back["scripts/tool.py"]

    def test_unresolvable_target_no_edge(self, tmp_path):
        root = self._seed_repo(tmp_path)
        (root / "docs" / "working" / "d.md").write_text(
            "# D\n\n悬空 [[99999999-ghost]]。\n", encoding="utf-8"
        )
        fwd, _ = gn.build_doc_link_graph(root)
        assert fwd["docs/working/d.md"] == set()


class TestCodeDepGraph:
    """代码依赖图：Python import 正反向（按目录域受限扫描，快路径）。"""

    def _seed_code(self, tmp_path: Path) -> Path:
        root = tmp_path / "repo"
        (root / "scripts").mkdir(parents=True)
        (root / "scripts" / "runner.py").write_text(
            "import check_foo\nimport os\n", encoding="utf-8"
        )
        (root / "scripts" / "check_foo.py").write_text("X = 1\n", encoding="utf-8")
        return root

    def test_import_forward_and_reverse(self, tmp_path):
        root = self._seed_code(tmp_path)
        fwd, back = gn.build_code_dep_graph(root, changed=["scripts/runner.py"])
        assert fwd["scripts/runner.py"] >= {"scripts/check_foo.py"}
        assert "scripts/runner.py" in back["scripts/check_foo.py"]

    def test_reverse_only_scans_domain_of_changed(self, tmp_path):
        """域受限：变更 scripts/ 下文件时，plugins 面不进反向扫描（快路径契约）。"""
        root = self._seed_code(tmp_path)
        (root / "plugins" / "shared" / "zz").mkdir(parents=True)
        (root / "plugins" / "shared" / "zz" / "server.py").write_text(
            "import check_foo\n", encoding="utf-8"
        )
        _fwd, back = gn.build_code_dep_graph(root, changed=["scripts/check_foo.py"])
        # 反向索引只建 scripts 域 → plugins 引用者不在（跨域隐式耦合由 nightly 兜底）
        assert "plugins/shared/zz/server.py" not in back.get("scripts/check_foo.py", set())


class TestDependencyDirPruning:
    """虚拟环境 / 依赖树形态剪枝（V-D-08）：依赖目录里的 .py 不进图，也不被 ast 解析。

    形态清单 = 仓内 os.walk 盘点（2026-11-26）：``.venv``、``.venv-<name>``（hindsight
    第二 venv 2.1 万文件）、``venv``、``venv-<name>``、``node_modules``、
    ``__pycache__``、``.task_runtime``、``site-packages``、``dist-packages``、
    ``build``、``dist``、``target``、``target-<name>``、``*.egg-info``、``prereqs``。
    断言扫描计数而非墙钟——机器快慢无关。
    """

    #: 每个形态一个目录，各塞一个带独立标记的 .py 与一个普通模块。
    FORMS = (
        ".venv",
        ".venv-hindsight",
        "venv",
        "venv-tools",
        "node_modules",
        "__pycache__",
        ".task_runtime",
        "site-packages",
        "dist-packages",
        "build",
        "dist",
        "target",
        "target-abi-fix",
        "some.egg-info",
        "prereqs",
    )

    def _seed(self, tmp_path: Path) -> Path:
        root = tmp_path / "repo"
        (root / "plugins" / "shared" / "p").mkdir(parents=True)
        (root / "plugins" / "shared" / "p" / "server.py").write_text("import helper\nX = 1\n", encoding="utf-8")
        (root / "plugins" / "shared" / "p" / "helper.py").write_text("Y = 2\n", encoding="utf-8")
        return root

    @staticmethod
    def _parsed_sources(tmp_path: Path, changed: list[str]) -> list[str]:
        """跑一次建图，经 ast.parse 间谍收集真正被解析的源码文本。"""
        parsed: list[str] = []
        real_parse = gn.ast.parse

        def spy(source: str, *args: object, **kwargs: object) -> object:
            parsed.append(source)
            return real_parse(source, *args, **kwargs)

        with unittest.mock.patch.object(gn.ast, "parse", spy):
            gn.build_code_dep_graph(tmp_path, changed)
        return parsed

    @pytest.mark.parametrize("form", FORMS)
    def test_dependency_form_is_not_scanned(self, tmp_path, form):
        root = self._seed(tmp_path)
        marker = f"VD_DEP_MARKER_{form.replace('.', '_').replace('-', '_')} = 1\n"
        (root / "plugins" / "shared" / "p" / form).mkdir()
        (root / "plugins" / "shared" / "p" / form / "dep.py").write_text(marker, encoding="utf-8")
        assert marker not in "".join(self._parsed_sources(root, ["plugins/shared/p/server.py"]))
        fwd, _back = gn.build_code_dep_graph(root, ["plugins/shared/p/server.py"])
        assert fwd == {"plugins/shared/p/server.py": {"plugins/shared/p/helper.py"}}
        assert not any(form in rel for rel in fwd.get("plugins/shared/p/server.py", set()))

    def test_case_insensitive_and_literal_source_names_are_still_scanned(self, tmp_path):
        """判定按小写归一；识别不出的目录名（如 env2、libs、third_party）一律当源码扫——不猜。"""
        root = self._seed(tmp_path)
        for name in ("VENV-UPPER", "Libs", "env2", "third_party"):
            (root / "plugins" / "shared" / "p" / name).mkdir()
            (root / "plugins" / "shared" / "p" / name / "keep.py").write_text(
                f"VD_KEEP_{name.replace('-', '_')} = 1\n", encoding="utf-8"
            )
        parsed = "".join(self._parsed_sources(root, ["plugins/shared/p/server.py"]))
        assert "VD_KEEP_VENV_UPPER" not in parsed  # venv 形态判定不区分大小写：大写名同样剪枝
        for name in ("Libs", "env2", "third_party"):
            assert f"VD_KEEP_{name.replace('-', '_')}" in parsed  # 识别不出的名字当源码扫，不猜

    def test_hindsight_layout_end_to_end(self, tmp_path):
        """hindsight 实形：.venv-hindsight/Lib/site-packages/<pkg>/mod.py 整段剪枝，邻域不含它。"""
        root = self._seed(tmp_path)
        deep = root / "plugins/shared/p/.venv-hindsight/Lib/site-packages/anyio"
        deep.mkdir(parents=True)
        (deep / "functools.py").write_text("VD_DEEP_MARKER = 1\n", encoding="utf-8")
        parsed = self._parsed_sources(root, ["plugins/shared/p/server.py"])
        assert not any("VD_DEEP_MARKER" in source for source in parsed)
        around = gn.neighborhood(root, ["plugins/shared/p/server.py"])
        assert not any(".venv-hindsight" in rel for rel in around)

    def test_doc_graph_prunes_dependency_dirs_too(self, tmp_path):
        """文档双链图同款剪枝：docs 下出现的依赖目录不进文件枚举。"""
        root = tmp_path / "repo"
        (root / "docs" / "working").mkdir(parents=True)
        (root / "docs" / "working" / "a.md").write_text(
            "---\ndoc_id: 20261126-a\ntype: report\nstatus: active\n---\n\n# A\n", encoding="utf-8"
        )
        big = root / "docs" / "working" / ".venv-x"
        big.mkdir()
        (big / "x.md").write_text("---\ndoc_id: 20261126-x\ntype: report\nstatus: active\n---\n", encoding="utf-8")
        fwd, _back = gn.build_doc_link_graph(root)
        rels = {*fwd.keys(), *(rel for targets in _back.values() for rel in targets)}
        assert "docs/working/.venv-x/x.md" not in rels
        assert "docs/working/a.md" in rels


class TestParseWarningsStayOffTheCommitChannel:
    """V-D-18：面扫描的历史遗留非法转义不进提交期 stderr；真正的解析错误照常被跳过。"""

    def test_syntax_warnings_are_silenced_but_syntax_errors_still_skip(self, tmp_path):
        root = tmp_path / "repo"
        (root / "scripts").mkdir(parents=True)
        (root / "scripts" / "legacy.py").write_text(r'S = "\m"' + "\n", encoding="utf-8")  # 非法转义 → SyntaxWarning
        (root / "scripts" / "broken.py").write_text("def broken(:\n", encoding="utf-8")  # 真语法错误
        (root / "scripts" / "ok.py").write_text("OK = 1\n", encoding="utf-8")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            fwd, _back = gn.build_code_dep_graph(root, ["scripts/ok.py"])
        assert not [w for w in caught if issubclass(w.category, SyntaxWarning)]
        assert fwd == {}  # 两个坏文件都被跳过，好的没有可建边目标


class TestCheckSet:
    """变更集 → 检查集：1 跳默认、双向、跳数可配。"""

    def test_single_changed_file_pulls_referers(self, tmp_path):
        root = tmp_path / "repo"
        (root / "docs" / "working").mkdir(parents=True)
        (root / "docs" / "working" / "a.md").write_text(
            "---\ndoc_id: 20261125-aaa\ntype: ledger\nstatus: draft\n---\n\n引 [[20261125-bbb]]。\n",
            encoding="utf-8",
        )
        (root / "docs" / "working" / "b.md").write_text(
            "---\ndoc_id: 20261125-bbb\ntype: ledger\nstatus: draft\n---\n\n# B\n",
            encoding="utf-8",
        )
        # 改 b（被引者）→ 引用者 a 必须入集（AC3：防引用悬空）
        got = gn.neighborhood(root, changed=["docs/working/b.md"])
        assert {"docs/working/b.md", "docs/working/a.md"} <= got

    def test_symmetry_property(self, tmp_path):
        """性质断言：引用关系与改动方向无关——改 a 或改 b，双方都入集。"""
        root = tmp_path / "repo"
        (root / "docs" / "working").mkdir(parents=True)
        (root / "docs" / "working" / "a.md").write_text(
            "---\ndoc_id: 20261125-aaa\ntype: ledger\nstatus: draft\n---\n\n引 [[20261125-bbb]]。\n",
            encoding="utf-8",
        )
        (root / "docs" / "working" / "b.md").write_text(
            "---\ndoc_id: 20261125-bbb\ntype: ledger\nstatus: draft\n---\n\n# B\n",
            encoding="utf-8",
        )
        assert gn.neighborhood(root, changed=["docs/working/a.md"]) == gn.neighborhood(
            root, changed=["docs/working/b.md"]
        )

    def test_default_one_hop_not_two(self, tmp_path):
        root = tmp_path / "repo"
        (root / "docs" / "working").mkdir(parents=True)
        (root / "docs" / "working" / "a.md").write_text(
            "---\ndoc_id: 20261125-aaa\ntype: ledger\nstatus: draft\n---\n\n引 [[20261125-bbb]]。\n",
            encoding="utf-8",
        )
        (root / "docs" / "working" / "b.md").write_text(
            "---\ndoc_id: 20261125-bbb\ntype: ledger\nstatus: draft\n---\n\n引 [[20261125-ccc]]。\n",
            encoding="utf-8",
        )
        (root / "docs" / "working" / "c.md").write_text(
            "---\ndoc_id: 20261125-ccc\ntype: ledger\nstatus: draft\n---\n\n# C\n",
            encoding="utf-8",
        )
        one = gn.neighborhood(root, changed=["docs/working/a.md"])
        two = gn.neighborhood(root, changed=["docs/working/a.md"], hops=2)
        assert "docs/working/c.md" not in one
        assert "docs/working/c.md" in two

    def test_hops_env_configurable(self, tmp_path, monkeypatch):
        root = tmp_path / "repo"
        (root / "docs" / "working").mkdir(parents=True)
        link_map = {"aaa": "20261125-bbb", "bbb": "20261125-ccc", "ccc": ""}
        for did, link in link_map.items():
            body = (
                f"---\ndoc_id: 20261125-{did}\ntype: ledger\nstatus: draft\n---\n\n"
                + (f"引 [[{link}]]。\n" if link else "# leaf\n")
            )
            (root / "docs" / "working" / f"{did}.md").write_text(body, encoding="utf-8")
        monkeypatch.setenv("AGENTOS_GATE_HOPS", "2")
        got = gn.neighborhood(root, changed=["docs/working/aaa.md"])
        assert "docs/working/ccc.md" in got
        monkeypatch.setenv("AGENTOS_GATE_HOPS", "1")
        got = gn.neighborhood(root, changed=["docs/working/aaa.md"])
        assert "docs/working/ccc.md" not in got


class TestCommitLaneSplit:
    """分流：可增量 vs 必须全量——提交通道门禁集合的契约。"""

    def test_full_only_gates_excluded_from_commit_lane(self):
        # 索引新鲜度/graph 聚合/基线棘轮族属必须全量：不在提交通道（方案 §十一 分流表）
        assert {"working-index-fresh", "doc-baseline-sync", "graph-check"} <= gn.FULL_ONLY_GATES
        commit_gates = gn.commit_lane_gates(["docs/working/x.md"])
        assert "working-index-fresh" not in commit_gates
        assert "doc-baseline-sync" not in commit_gates
        assert "graph-check" not in commit_gates

    def test_incremental_doc_lane_keeps_check_gates(self):
        commit_gates = gn.commit_lane_gates(["docs/working/x.md"])
        assert {"doc-paths", "traceability-gate", "doc-frontmatter"} <= set(commit_gates)

    def test_kernel_lane_keeps_only_the_cheap_check(self):
        # kernel-clippy 是全 crate 编译型检查（分钟级）：不占提交时间
        assert gn.commit_lane_gates(["kernel/crates/api/src/a.rs"]) == ("kernel-fmt",)

    def test_frontend_lint_back_in_commit_channel_as_fast_lane(self):
        # 2026-11-30 用户裁定配置两层化（ADR 2026-11-30-frontend-lint-two-tier-
        # fast-lane，落地 2026-11-25 ADR 被否方案 5 的「后续」）：快车道（无
        # parserOptions.project，单文件 ~20s 实测）回归提交通道，子集模式零容忍；
        # type-aware 升档独立成 frontend-lint-type 全量门禁
        assert gn.commit_lane_gates(["frontend/src/App.tsx"]) == ("frontend-lint",)
        assert "frontend-lint" not in gn.FULL_ONLY_GATES
        assert "frontend-lint-type" in gn.FULL_ONLY_GATES
        assert "frontend-lint-type" not in gn.commit_lane_gates(["frontend/src/App.tsx"])

    def test_full_lane_mapping_still_lists_moved_gates(self):
        # 全量车道一条不删：--full / CI 仍按完整车道映射执行
        full = gn.classify_lanes(["frontend/src/App.tsx", "kernel/crates/api/src/a.rs", "docs/working/x.md"])["gates"]
        assert {"frontend-lint", "frontend-lint-type", "kernel-clippy", "graph-check", "working-index-fresh", "doc-baseline-sync"} <= set(full)


class TestLaneTriggerFaces:
    """触发面对齐门禁的扫描面：测试文件本身就是一条车道（纯新增测试文件的提交同样触发）。"""

    @pytest.mark.parametrize(
        "path",
        [
            "tests/gates/test_x.py",
            "plugins/shared/llm/test_adapter.py",
            "frontend/src/utils/a.test.tsx",
            "kernel/crates/api/tests/a.rs",
        ],
    )
    def test_test_files_trigger_traceability(self, path: str):
        assert "traceability-gate" in gn.commit_lane_gates([path])

    @pytest.mark.parametrize("path", ["scripts/check_test_traceability.py", "plugins/shared/llm/adapter.py"])
    def test_non_test_paths_do_not_trigger(self, path: str):
        assert "traceability-gate" not in gn.commit_lane_gates([path])


class TestCheckSetFile:
    def test_dump_then_load_round_trip(self, tmp_path):
        path = gn.dump_check_set(["b.md", "a.md", "a.md"], tmp_path)
        assert path.read_text(encoding="utf-8") == "a.md\nb.md\n"
        assert gn.load_check_set(str(path)) == frozenset({"a.md", "b.md"})

    def test_unset_knob_means_full_mode(self, monkeypatch):
        monkeypatch.delenv(gn.CHECK_SET_ENV, raising=False)
        assert gn.load_check_set() is None

    def test_unreadable_check_set_is_an_error_not_an_empty_set(self, tmp_path):
        with pytest.raises(gn.CheckSetError):
            gn.load_check_set(str(tmp_path / "missing.txt"))


def test_changed_set_is_the_staged_face(monkeypatch):
    """变更集 = 暂存面：共享工作树里别人的未暂存改动不是「本次提交涉及的文件」。"""
    seen: list[list[str]] = []

    def fake_run(args, **_kwargs):
        seen.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(gn.subprocess, "run", fake_run)
    assert gn.git_changed_files() == []
    assert seen[0][:4] == ["git", "diff", "--cached", "--name-only"]
