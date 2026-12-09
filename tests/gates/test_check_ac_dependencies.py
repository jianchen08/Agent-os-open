# -*- coding: utf-8 -*-
# @feature: FP-DOCS 文档体系
"""D15 check_ac_dependencies 回归（FP-JUDGMENT AC-11：引用可解析/无环/有向/双向可见）。

防拟合：≥2 组区分输入（完整路径/缩写唯一尾段/缩写歧义/AC 编号缺/环/自引用/
反向依赖/代码段内示例不算边），环检测用真实文档图（A→B→A 与 A→B→C→A 两种
形态），block 存量走基线豁免行断言。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (str(_REPO_ROOT / "scripts"), str(_REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import check_ac_dependencies as ad  # noqa: E402
from tests.gates.judgment_testkit import write_base_baseline  # noqa: E402


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _ref_line(dst: str, ac: str = "1") -> str:
    return f"\n依赖见 [[{dst}]] AC-{ac}。\n"


class TestAC11_RefResolution:
    def test_AC11_full_path_ref_resolves(self, repo):
        _write(repo, "docs/req/FP-A/FP-A.md", make_doc("FP-A") + _ref_line("docs/req/FP-B/FP-B.md", "1"))
        _write(repo, "docs/req/FP-B/FP-B.md", make_doc("FP-B"))
        assert ad.scan(repo).violations == []

    def test_AC11_missing_target_file_is_block(self, repo):
        _write(repo, "docs/req/FP-A/FP-A.md", make_doc("FP-A") + _ref_line("docs/req/FP-GHOST/FP-GHOST.md", "1"))
        bad = [v for v in ad.scan(repo).violations if v.kind == "unresolved_ref"]
        assert len(bad) == 1 and bad[0].severity == "block" and "不可解析" in bad[0].message

    def test_AC11_missing_ac_number_is_block(self, repo):
        _write(repo, "docs/req/FP-B/FP-B.md", make_doc("FP-B"))  # 只有 AC-1
        _write(repo, "docs/req/FP-A/FP-A.md", make_doc("FP-A") + _ref_line("docs/req/FP-B/FP-B.md", "9"))
        bad = [v for v in ad.scan(repo).violations if v.kind == "unresolved_ref"]
        assert len(bad) == 1 and "AC 编号不存在" in bad[0].message

    def test_AC11_ellipsis_unique_tail_resolves(self, repo):
        _write(repo, "docs/req/FP-B/FP-B.md", make_doc("FP-B"))
        _write(repo, "docs/req/FP-A/FP-A.md", make_doc("FP-A") + _ref_line("...FP-B/FP-B.md", "1"))
        assert ad.scan(repo).violations == []

    def test_AC11_ambiguous_tail_is_unresolved(self, repo):
        _write(repo, "docs/req/FP-B/FP-B.md", make_doc("FP-B"))
        _write(repo, "docs/PROJECT/FP-B/FP-B.md", make_doc("FP-B"))  # 同尾段第二份 → 歧义
        _write(repo, "docs/req/FP-A/FP-A.md", make_doc("FP-A") + _ref_line("...FP-B/FP-B.md", "1"))
        bad = [v for v in ad.scan(repo).violations if v.kind == "unresolved_ref"]
        assert len(bad) == 1 and "歧义" in bad[0].message

    def test_AC11_ellipsis_similar_tail_not_confused(self, repo):
        # 尾段精确匹配：FP-B2/FP-B.md 与 FP-B/FP-B.md 不混淆（FP-B2 是不同尾段）
        _write(repo, "docs/req/FP-B/FP-B.md", make_doc("FP-B"))
        _write(repo, "docs/req/FP-B2/FP-B.md", make_doc("FP-B"))
        _write(repo, "docs/req/FP-A/FP-A.md", make_doc("FP-A") + _ref_line("...FP-B/FP-B.md", "1"))
        assert ad.scan(repo).violations == []

    def test_AC11_inline_code_example_not_edge(self, repo):
        # 反引号内的引用是写法示例，不算依赖边
        _write(repo, "docs/req/FP-A/FP-A.md", make_doc("FP-A") + "\n写法：`[[docs/req/GHOST.md]] AC-1` 仅供参考。\n")
        assert ad.scan(repo).violations == []


class TestAC11_Cycles:
    def test_AC11_two_node_cycle_is_block(self, repo):
        _write(repo, "docs/req/FP-A/FP-A.md", make_doc("FP-A") + _ref_line("docs/req/FP-B/FP-B.md"))
        _write(repo, "docs/req/FP-B/FP-B.md", make_doc("FP-B") + _ref_line("docs/req/FP-A/FP-A.md"))
        bad = [v for v in ad.scan(repo).violations if v.kind == "cycle"]
        assert len(bad) == 1 and bad[0].severity == "block" and "FP-A" in bad[0].message and "FP-B" in bad[0].message

    def test_AC11_three_node_cycle_detected(self, repo):
        _write(repo, "docs/req/FP-A/FP-A.md", make_doc("FP-A") + _ref_line("docs/req/FP-B/FP-B.md"))
        _write(repo, "docs/req/FP-B/FP-B.md", make_doc("FP-B") + _ref_line("docs/req/FP-C/FP-C.md"))
        _write(repo, "docs/req/FP-C/FP-C.md", make_doc("FP-C") + _ref_line("docs/req/FP-A/FP-A.md"))
        assert [v for v in ad.scan(repo).violations if v.kind == "cycle"]

    def test_AC11_dag_no_cycle(self, repo):
        _write(repo, "docs/req/FP-A/FP-A.md", make_doc("FP-A") + _ref_line("docs/req/FP-B/FP-B.md"))
        _write(repo, "docs/req/FP-B/FP-B.md", make_doc("FP-B") + _ref_line("docs/req/FP-C/FP-C.md"))
        _write(repo, "docs/req/FP-C/FP-C.md", make_doc("FP-C"))
        assert [v for v in ad.scan(repo).violations if v.kind == "cycle"] == []

    def test_AC11_self_reference_not_edge(self, repo):
        # 文件自引用（引自己 AC 说明文字形态）不算依赖边、不成环
        _write(repo, "docs/req/FP-A/FP-A.md", make_doc("FP-A") + _ref_line("docs/req/FP-A/FP-A.md"))
        assert ad.scan(repo).violations == []


class TestAC11_Direction:
    def test_AC11_lower_to_upper_is_warn(self, repo):
        # 下层（设计文档/design.md 在 FP-A 子文件夹内）引用上层聚合（模块文件）
        _write(repo, "docs/req/FP-A/design.md", make_doc("FP-A-design") + _ref_line("docs/req/M-GATES.md", "1"))
        _write(repo, "docs/req/M-GATES.md", make_doc("M-GATES"))
        bad = [v for v in ad.scan(repo).violations if v.kind == "reverse_dep"]
        assert len(bad) == 1 and bad[0].severity == "warn"

    def test_AC11_upper_to_lower_legal(self, repo):
        _write(repo, "docs/req/M-GATES.md", make_doc("M-GATES") + _ref_line("docs/req/FP-A/design.md", "1"))
        _write(repo, "docs/req/FP-A/design.md", make_doc("FP-A-design"))
        assert [v for v in ad.scan(repo).violations if v.kind == "reverse_dep"] == []


class TestAC11_ReverseIndex:
    def test_AC11_reverse_index_in_json(self, repo, capsys):
        _write(repo, "docs/req/FP-B/FP-B.md", make_doc("FP-B"))
        _write(repo, "docs/req/FP-A/FP-A.md", make_doc("FP-A") + _ref_line("docs/req/FP-B/FP-B.md"))
        _write(repo, "docs/req/FP-C/FP-C.md", make_doc("FP-C") + _ref_line("docs/req/FP-B/FP-B.md"))
        write_base_baseline(repo, "ac-dependencies-baseline.txt",
                            {"unresolved_refs": 0, "cycles": 0, "reverse_deps": 0})
        assert ad.main(["--json"], root=repo) == 0
        data = json.loads(capsys.readouterr().out)
        ri = data["extra"]["reverse_index"]
        assert ri["docs/req/FP-B/FP-B.md"] == ["docs/req/FP-A/FP-A.md", "docs/req/FP-C/FP-C.md"]
        assert data["extra"]["ref_count"] == 2


def make_doc(name: str) -> str:
    """最小功能点文档（含 AC-1 判定条件表）。"""
    return (
        f"---\ndoc_id: 20990101-{name.lower()}\ntype: feature\nstatus: active\n---\n\n"
        f"# {name}\n\n## 说明\n\n测试。\n\n## AC\n\n### AC-1 示例\n**需求描述**\nx。\n"
        "**判定条件**\n| 维度 | 契约 | 执行者 | 载体 | 阻断 |\n|---|---|---|---|---|\n"
        f"| 渲染 | x | 代码 | tests/{name.lower()}.py::t | block |\n"
    )


class TestAC11_Gate:
    def test_unresolved_red_then_exempt_green(self, repo):
        _write(repo, "docs/req/FP-A/FP-A.md", make_doc("FP-A") + _ref_line("docs/req/GHOST.md"))
        write_base_baseline(repo, "ac-dependencies-baseline.txt",
                            {"unresolved_refs": 0, "cycles": 0, "reverse_deps": 0})
        assert ad.run_gate(repo) == 1
        write_base_baseline(repo, "ac-dependencies-baseline.txt",
                            {"unresolved_refs": 0, "cycles": 0, "reverse_deps": 0},
                            exempt={"docs/req/FP-A/FP-A.md"})
        assert ad.run_gate(repo) == 0  # block 存量走豁免行

    def test_cycle_counted_separately(self, repo):
        _write(repo, "docs/req/FP-A/FP-A.md", make_doc("FP-A") + _ref_line("docs/req/FP-B/FP-B.md"))
        _write(repo, "docs/req/FP-B/FP-B.md", make_doc("FP-B") + _ref_line("docs/req/FP-A/FP-A.md"))
        write_base_baseline(repo, "ac-dependencies-baseline.txt",
                            {"unresolved_refs": 0, "cycles": 0, "reverse_deps": 0})
        assert ad.run_gate(repo) == 1
        write_base_baseline(repo, "ac-dependencies-baseline.txt",
                            {"unresolved_refs": 0, "cycles": 1, "reverse_deps": 0})
        assert ad.run_gate(repo) == 0  # 环存量=1（相棘轮绿），反向=0

    def test_baseline_missing_env_error(self, repo):
        assert ad.run_gate(repo) == 2


class TestAC11_Cli:
    def test_init_baseline_prints(self, repo, capsys):
        ad.print_baseline(repo)
        out = capsys.readouterr().out
        assert "unresolved_refs: 0" in out
        assert "cycles: 0" in out
        assert "reverse_deps: 0" in out
