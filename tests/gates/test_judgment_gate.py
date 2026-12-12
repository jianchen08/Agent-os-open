# -*- coding: utf-8 -*-
# @feature: FP-DOCS 文档体系
"""judgment_gate 共享基础设施回归：frontmatter / AC 表 / 依赖引用 / 基线棘轮 / 门禁三态。

防拟合口径：关键行为 ≥2 组有区分度输入；三态退出码在真实临时 git 仓上断言；
边界相等（违例数==基线）必须绿、基线缺位必须 2（fail-closed）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (str(_REPO_ROOT / "scripts"), str(_REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import judgment_gate as jg  # noqa: E402
from tests.gates.judgment_testkit import (  # noqa: E402
    make_feature_doc,
    make_old_type_doc,
    make_record_doc,
    write_base_baseline,
)


class TestParseFrontmatter:
    def test_present_and_quoted_values(self):
        fields = jg.parse_frontmatter(make_feature_doc())
        assert fields is not None
        assert fields["type"] == "feature"
        assert fields["status"] == "active"

    def test_absent_returns_none(self):
        assert jg.parse_frontmatter("# 无 frontmatter\n正文\n") is None

    def test_empty_fence_returns_empty_dict_not_none(self):
        # 有围栏无字段 ≠ 无围栏——前者归枚举检查管，后者归归属检查管
        assert jg.parse_frontmatter("---\n---\n正文\n") == {}


class TestACEntryParsing:
    def test_full_table_single_row(self):
        entries = jg.parse_ac_entries(make_feature_doc())
        assert len(entries) == 1
        e = entries[0]
        assert e.ac_id == "AC-1"
        assert not e.missing
        assert len(e.rows) == 1
        assert e.rows[0].executor == "代码"
        assert e.rows[0].carrier == "tests/test_x.py::test_y"
        assert e.rows[0].severity == "block"

    def test_multi_entry_multi_row(self):
        text = make_feature_doc().replace(
            "### AC-1 示例",
            "### AC-1 示例",
        ) + """
### AC-2 第二条
**需求描述**
另一条。
**判定条件**
| 维度 | 契约 | 执行者 | 载体 | 阻断 |
|---|---|---|---|---|
| 渲染 | A 正确 | 代码 | a.test.py::t1 | block |
| 视觉 | 一眼能找到最急项 | 人类 | 截图 + 判断卡 | warn |
"""
        entries = jg.parse_ac_entries(text)
        assert [e.ac_id for e in entries] == ["AC-1", "AC-2"]
        assert len(entries[1].rows) == 2
        assert entries[1].rows[1].executor == "人类"
        assert entries[1].rows[1].severity == "warn"

    def test_multi_digit_ac_id_not_truncated(self):
        # 两位数编号整段是编号：AC-13 不能被截成 AC-1，标题不能带上余下的数字
        text = make_feature_doc() + """
### AC-9 第九条
**判定条件**
| 维度 | 契约 | 执行者 | 载体 | 阻断 |
|---|---|---|---|---|
| 渲染 | A 正确 | 代码 | a.test.py::t9 | block |
### AC-12 第十二条
**判定条件**
| 维度 | 契约 | 执行者 | 载体 | 阻断 |
|---|---|---|---|---|
| 渲染 | A 正确 | 代码 | a.test.py::t12 | block |
### AC-13 第十三条
**判定条件**
| 维度 | 契约 | 执行者 | 载体 | 阻断 |
|---|---|---|---|---|
| 渲染 | A 正确 | 代码 | a.test.py::t13 | block |
"""
        entries = jg.parse_ac_entries(text)
        assert [(e.ac_id, e.title) for e in entries] == [
            ("AC-1", "示例"),
            ("AC-9", "第九条"),
            ("AC-12", "第十二条"),
            ("AC-13", "第十三条"),
        ]

    def test_missing_table_recorded(self):
        text = make_feature_doc().split("**判定条件**")[0] + "### AC-1 无表\n正文而已。\n"
        entries = jg.parse_ac_entries(text)
        assert entries and "无判定条件表" in entries[0].missing

    def test_missing_columns_recorded(self):
        text = make_feature_doc().replace("| 载体 | 阻断 |", "").replace(
            "| 渲染 | 行数=数据行数 | 代码 | tests/test_x.py::test_y | block |", ""
        )
        entries = jg.parse_ac_entries(text)
        assert any("缺载体列" in m or "缺阻断列" in m for m in entries[0].missing)

    def test_no_data_rows_recorded(self):
        text = make_feature_doc().replace(
            "| 渲染 | 行数=数据行数 | 代码 | tests/test_x.py::test_y | block |", ""
        )
        entries = jg.parse_ac_entries(text)
        assert "判定条件表无数据行" in entries[0].missing

    def test_fenced_table_not_matched(self):
        # 围栏内的示例表不是判定条件表（写法示例豁免）：整表入围栏后，正文无表
        text = make_feature_doc().replace(
            "**判定条件**\n| 维度 | 契约 | 执行者 | 载体 | 阻断 |\n|---|---|---|---|---|\n"
            "| 渲染 | 行数=数据行数 | 代码 | tests/test_x.py::test_y | block |",
            "**判定条件**\n```\n| 维度 | 契约 | 执行者 | 载体 | 阻断 |\n|---|---|---|---|---|\n"
            "| 渲染 | 行数=数据行数 | 代码 | tests/test_x.py::test_y | block |\n```",
        )
        entries = jg.parse_ac_entries(text)
        assert "无判定条件表" in entries[0].missing


class TestDepRefs:
    def test_full_path_ref(self):
        refs = jg.iter_dep_refs("见 [[docs/req/M-ENGINE/FP-TASK/FP-TASK.md]] AC-9 说明。", "src.md")
        assert len(refs) == 1
        assert refs[0].dst == "docs/req/M-ENGINE/FP-TASK/FP-TASK.md"
        assert refs[0].ac_id == "9"

    def test_ellipsis_and_cjk_paren_ref(self):
        # 缩写形态（[[...]] 开头）照抽；中文括注不吞 AC 编号
        refs = jg.iter_dep_refs("依赖 [[...FP-TASK/FP-TASK.md]] AC-18（9 个 service）", "s.md")
        assert len(refs) == 1
        assert refs[0].dst == "...FP-TASK/FP-TASK.md"
        assert refs[0].ac_id == "18"

    def test_inline_code_is_not_edge(self):
        # 反引号内是记法示例，不是依赖声明
        refs = jg.iter_dep_refs("写法：`[[docs/req/A.md]] AC-1` 仅供参考", "s.md")
        assert refs == []

    def test_code_fence_is_not_edge(self):
        text = "正文\n```\n[[docs/req/A.md]] AC-1\n```\n再正文 [[docs/req/B.md]] AC-2\n"
        refs = jg.iter_dep_refs(text, "s.md")
        assert len(refs) == 1
        assert refs[0].dst == "docs/req/B.md"

    def test_line_number_reported(self):
        refs = jg.iter_dep_refs("l1\nl2\n[[docs/req/A.md]] AC-3\n", "s.md")
        assert refs[0].line_no == 3


class TestBaselineParsing:
    def test_counts_exempt_and_comments(self):
        counts, exempt = jg.parse_baseline("old_types: 37\n# 注释\nlegacy/final-drift.md  # 存量漂移\n")
        assert counts == {"old_types": 37}
        assert exempt == {"legacy/final-drift.md"}

    def test_bad_count_line_ignored_not_crash(self):
        counts, exempt = jg.parse_baseline("not-a-count: abc\n: 5\nkey: 2\n")
        assert counts == {"key": 2}
        assert ": 5" .split()[0] not in exempt


class TestGateExit:
    def _result(self, checker="t", violations=(), scanned=3):
        r = jg.ScanResult(checker=checker, scanned=scanned)
        r.violations = list(violations)
        return r

    def test_green_when_zero_violations(self, repo):
        rel = write_base_baseline(repo, "t-baseline.txt", {"v": 0})
        assert jg.gate_exit(self._result(), baseline_file=rel, count_key="v", root=repo) == 0

    def test_block_violation_red(self, repo):
        rel = write_base_baseline(repo, "t-baseline.txt", {"v": 0})
        v = jg.Violation(path="docs/a.md", kind="k", message="m", severity="block")
        assert jg.gate_exit(self._result(violations=[v]), baseline_file=rel, count_key="v", root=repo) == 1

    def test_exempt_path_neutralizes_block(self, repo):
        rel = write_base_baseline(repo, "t-baseline.txt", {"v": 0}, exempt={"docs/a.md"})
        v = jg.Violation(path="docs/a.md", kind="k", message="m", severity="block")
        assert jg.gate_exit(self._result(violations=[v]), baseline_file=rel, count_key="v", root=repo) == 0

    def test_ratchet_over_baseline_red(self, repo):
        rel = write_base_baseline(repo, "t-baseline.txt", {"v": 2})
        vs = [jg.Violation(path=f"docs/{i}.md", kind="k", message="m", severity="warn") for i in range(3)]
        assert jg.gate_exit(self._result(violations=vs), baseline_file=rel, count_key="v", root=repo) == 1

    def test_ratchet_equal_baseline_green(self, repo):
        # 边界相等：只罚超出
        rel = write_base_baseline(repo, "t-baseline.txt", {"v": 3})
        vs = [jg.Violation(path=f"docs/{i}.md", kind="k", message="m", severity="warn") for i in range(3)]
        assert jg.gate_exit(self._result(violations=vs), baseline_file=rel, count_key="v", root=repo) == 0

    def test_baseline_missing_is_env_error(self, repo):
        assert jg.gate_exit(self._result(), baseline_file=".github/absent.txt", count_key="v", root=repo) == 2

    def test_count_key_missing_is_env_error(self, repo):
        rel = write_base_baseline(repo, "t-baseline.txt", {"other": 1})
        assert jg.gate_exit(self._result(), baseline_file=rel, count_key="v", root=repo) == 2

    def test_json_output_parseable_with_cjk(self, repo, capsys):
        rel = write_base_baseline(repo, "t-baseline.txt", {"v": 1})
        v = jg.Violation(path="docs/a.md", kind="k", message="中文违例", severity="warn")
        code = jg.gate_exit(self._result(violations=[v]), baseline_file=rel, count_key="v", root=repo, json_flag=True)
        assert code == 0
        data = json.loads(capsys.readouterr().out)
        assert data["schema"] == "judgment-gate/1"
        assert data["violations"][0]["message"] == "中文违例"
        assert data["violations"][0]["path"] == "docs/a.md"


class TestGitHistories:
    def test_times_and_blob_history_ascending(self, repo):
        target = "docs/req/FP-X/FP-X.md"
        (repo / target).write_text(make_feature_doc(carrier="tests/test_x.py::test_z"), encoding="utf-8")
        assert jg.commit_all(repo, "second", date="2027-01-01T00:00:00 +0000") == 0
        times = jg.git_file_times(repo, ["docs/"])
        assert times[target] == 1798761600  # 2027-01-01T00:00:00 UTC（实测 git %ct 输出）
        history = jg.git_commit_blobs(repo, ["docs/"])
        entries = history[target]
        assert len(entries) == 2
        assert entries[0][0] < entries[1][0]
        sha = jg.blob_sha_of_worktree(repo, target)
        assert sha == entries[-1][1]

    def test_git_failure_raises_runtime_error(self, tmp_path):
        with pytest.raises(RuntimeError):
            jg.git_tracked(tmp_path / "not-a-repo")


class TestDocEnumeration:
    def test_tracked_docs_scope_and_working_excluded(self, repo):
        (repo / "docs" / "working").mkdir()
        (repo / "docs" / "working" / "scratch.md").write_text("x", encoding="utf-8")
        (repo / "docs" / "notes.txt").write_text("x", encoding="utf-8")
        jg.commit_all(repo, "add scratch")
        rels = jg.doc_md_files(repo)
        assert "docs/req/FP-X/FP-X.md" in rels
        assert not any(r.startswith("docs/working/") for r in rels)
        assert "docs/notes.txt" not in rels

    def test_uncommitted_files_also_listed(self, repo):
        # 磁盘枚举：未提交的新文件也在扫描面（门禁要抓住即将提交的文件）
        (repo / "docs" / "draft_only.md").write_text("x", encoding="utf-8")
        assert "docs/draft_only.md" in jg.doc_md_files(repo)

    def test_no_docs_dir_returns_empty(self, tmp_path):
        assert jg.doc_md_files(tmp_path) == []
