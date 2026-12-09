# -*- coding: utf-8 -*-
# @feature: FP-DOCS 文档体系
"""D2 check_feature_doc_structure 回归（FP-DOCS AC-2 必备/禁设节、AC-3 零补充说明、AC-5 目录一致）。

防拟合：临时仓构造 ≥2 组区分输入（缺说明/缺 AC/两节全缺/围栏示例/根级散件/
缺主件/多补充说明），分类棘轮键各对各（禁设节超线不牵连目录命名键）。
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (str(_REPO_ROOT / "scripts"), str(_REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import check_feature_doc_structure as fs  # noqa: E402
from tests.gates.judgment_testkit import (  # noqa: E402
    make_feature_doc,
    make_record_doc,
    write_base_baseline,
)

MAIN = "docs/req/FP-X/FP-X.md"


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _strip_sections(*sections: str) -> str:
    """从夹具模板去掉指定二级节正文。"""
    text = make_feature_doc()
    for sec in sections:
        marker = f"## {sec}"
        idx = text.find(marker)
        if idx >= 0:
            end = text.find("\n## ", idx + 1)
            text = text[:idx] + (text[end + 1:] if end >= 0 else "")
    return text


class TestAC2_RequiredSections:
    def test_AC4_both_sections_pass(self, repo):
        result = fs.scan(repo)
        missing = [v for v in result.violations if v.kind == "missing_section"]
        assert missing == []

    def test_AC4_missing_description_is_block(self, repo):
        _write(repo, MAIN, _strip_sections("说明"))
        result = fs.scan(repo)
        missing = [v for v in result.violations if v.kind == "missing_section"]
        assert len(missing) == 1
        assert missing[0].severity == "block"
        assert "说明" in missing[0].message

    def test_AC4_missing_ac_is_block(self, repo):
        _write(repo, MAIN, _strip_sections("AC"))
        missing = [v for v in fs.scan(repo).violations if v.kind == "missing_section"]
        assert len(missing) == 1 and "AC" in missing[0].message

    def test_AC4_both_missing_two_findings(self, repo):
        _write(repo, MAIN, _strip_sections("说明", "AC"))
        missing = [v for v in fs.scan(repo).violations if v.kind == "missing_section"]
        assert {v.message for v in missing} >= {"缺必备节 ## 说明（FP-DOCS AC-2：功能点文档只有 说明+AC）",
                                                 "缺必备节 ## AC（FP-DOCS AC-2：功能点文档只有 说明+AC）"}


class TestAC2_ForbiddenSections:
    def test_AC4_forbidden_is_warn(self, repo):
        _write(repo, MAIN, make_feature_doc() + "\n## 范围\n不该有。\n")
        result = fs.scan(repo)
        bad = [v for v in result.violations if v.kind == "forbidden_section"]
        assert len(bad) == 1 and bad[0].severity == "warn" and "范围" in bad[0].message

    def test_AC4_fence_example_not_section(self, repo):
        # 围栏内的 ## 范围 是写法示例，不报
        _write(repo, MAIN, make_feature_doc() + "\n```\n## 范围\n示例而已\n```\n")
        assert [v for v in fs.scan(repo).violations if v.kind == "forbidden_section"] == []

    def test_AC4_frontmatter_text_not_section(self, repo):
        # frontmatter 区出现「范围」字样不报（只查正文二级标题）
        _write(repo, MAIN, make_feature_doc().replace("status: active", "status: active  # 范围注释"))
        assert [v for v in fs.scan(repo).violations if v.kind == "forbidden_section"] == []


class TestAC3_Supplements:
    def test_AC4_zero_supplement_legal(self, repo):
        # 只有主文件也算完整（AC-3 不强制）——夹具 repo 即此形态
        assert fs.scan(repo).violations == []

    def test_AC4_any_names_not_reported(self, repo):
        # 名字自由 + 数量自由：三个任意名补充说明零违例、结构不检查
        _write(repo, "docs/req/FP-X/design.md", make_feature_doc())  # 无 AC 表但非主件，不查结构
        _write(repo, "docs/req/FP-X/notes.md", "任意内容")
        _write(repo, "docs/req/FP-X/20261208-source.md", make_feature_doc().replace("## 说明", "## 其他"))
        assert fs.scan(repo).violations == []


class TestAC5_FolderLayout:
    def test_AC4_root_scatter_is_warn(self, repo):
        _write(repo, "docs/req/LOOSE.md", make_feature_doc())
        bad = [v for v in fs.scan(repo).violations if v.kind == "folder_mismatch"]
        assert len(bad) == 1 and bad[0].severity == "warn"

    def test_AC4_folder_without_main_is_warn(self, repo):
        # 文件夹名与文件 stem 不一致（req/FP-Y/other.md）→ 缺主件
        _write(repo, "docs/req/FP-Y/other.md", make_feature_doc())
        bad = [v for v in fs.scan(repo).violations if v.kind == "missing_main_doc"]
        assert len(bad) == 1 and "FP-Y" in bad[0].message

    def test_AC4_project_root_supplements_not_scatter(self, repo):
        # PROJECT 根级补充说明（type=feature 之外的记录）不算游离
        _write(repo, "docs/PROJECT/architecture.md", make_record_doc("active"))
        assert fs.scan(repo).violations == []


class TestRatchetByKind:
    def test_kind_keys_ratchet_independently(self, repo):
        # 分类棘轮：禁设节超线红，目录命名键为 0 不牵连
        _write(repo, MAIN, make_feature_doc() + "\n## 决策\nx\n")
        write_base_baseline(repo, "feature-doc-structure-baseline.txt",
                            {"forbidden_sections": 0, "folder_mismatches": 0, "missing_main_docs": 0})
        assert fs.run_gate(repo) == 1

    def test_within_baseline_green(self, repo):
        _write(repo, MAIN, make_feature_doc() + "\n## 真值指针\nx\n")
        _write(repo, "docs/req/LOOSE.md", make_feature_doc())
        write_base_baseline(repo, "feature-doc-structure-baseline.txt",
                            {"forbidden_sections": 1, "folder_mismatches": 1, "missing_main_docs": 0})
        assert fs.run_gate(repo) == 0

    def test_missing_baseline_key_env_error(self, repo):
        write_base_baseline(repo, "feature-doc-structure-baseline.txt", {"forbidden_sections": 0})
        assert fs.run_gate(repo) == 2  # 缺 folder_mismatches 键 → fail-closed

    def test_baseline_file_missing_env_error(self, repo):
        assert fs.run_gate(repo) == 2


class TestCli:
    def test_init_baseline_prints_three_keys(self, repo, capsys):
        _write(repo, MAIN, make_feature_doc() + "\n## 约束\nx\n")
        fs.print_baseline(repo)
        out = capsys.readouterr().out
        assert "forbidden_sections: 1" in out
        assert "folder_mismatches: 0" in out
        assert "missing_main_docs: 0" in out

    def test_gate_three_states(self, repo, capsys):
        write_base_baseline(repo, "feature-doc-structure-baseline.txt",
                            {"forbidden_sections": 0, "folder_mismatches": 0, "missing_main_docs": 0})
        assert fs.main([], root=repo) == 0
        capsys.readouterr()  # 清掉人类摘要输出，保证下一步读到纯 JSON
        _write(repo, MAIN, _strip_sections("AC"))
        assert fs.main([], root=repo) == 1  # block 红
        capsys.readouterr()
        assert fs.main(["--json"], root=repo) == 1
        import json
        data = json.loads(capsys.readouterr().out)
        assert data["checker"] == "feature-doc-structure"
        assert any(v["kind"] == "missing_section" for v in data["violations"])
