# -*- coding: utf-8 -*-
# @feature: FP-DOCS 文档体系
"""D7 check_ac_completeness 回归（FP-JUDGMENT AC-2「每条 AC 可验」）。

防拟合：≥2 组区分输入（四要素齐全/缺表/缺各列/空载体/非法执行者/非法阻断/
无数据行/待建载体放行），全部违例 block 且无存量豁免（基线哨兵形态）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (str(_REPO_ROOT / "scripts"), str(_REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import check_ac_completeness as ac  # noqa: E402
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


class TestAC9_Completeness:
    def test_AC9_valid_doc_zero_violations(self, repo):
        result = ac.scan(repo)
        assert result.violations == []
        assert result.scanned >= 1  # 夹具 AC-1 被扫描

    def test_AC9_missing_table_is_block(self, repo):
        # split 构造把 AC-1 的表也剥掉了：AC-1 与 AC-2 均无表 → 2 条 block 违例
        _write(repo, MAIN, make_feature_doc().split("**判定条件**")[0] + "### AC-2 无表\n正文。\n")
        bad = [v for v in ac.scan(repo).violations if "无判定条件表" in v.message]
        assert len(bad) == 2
        assert all(v.severity == "block" for v in bad)
        assert any("AC-2" in m for m in (v.message for v in bad))

    def test_AC9_missing_executor_column(self, repo):
        # 表头去掉执行者列、数据行去掉执行者单元格 → 恰报「缺执行者列」
        text = make_feature_doc().replace("契约 | 执行者 | 载体", "契约 | 载体").replace(
            "行数=数据行数 | 代码 | tests", "行数=数据行数 | tests")
        _write(repo, MAIN, text)
        msgs = [v.message for v in ac.scan(repo).violations]
        assert any("缺执行者列" in m for m in msgs)

    def test_AC9_empty_carrier_is_block(self, repo):
        text = make_feature_doc().replace("tests/test_x.py::test_y", " ")
        _write(repo, MAIN, text)
        msgs = [v.message for v in ac.scan(repo).violations]
        assert any("载体为空" in m for m in msgs)

    def test_AC9_bad_executor_is_block(self, repo):
        text = make_feature_doc().replace("| 代码 |", "| AI |")
        _write(repo, MAIN, text)
        msgs = [v.message for v in ac.scan(repo).violations]
        assert any("执行者「AI」" in m for m in msgs)

    def test_AC9_bad_severity_is_block(self, repo):
        text = make_feature_doc().replace("| block |", "| warning |")
        _write(repo, MAIN, text)
        msgs = [v.message for v in ac.scan(repo).violations]
        assert any("阻断「warning」" in m for m in msgs)

    def test_AC9_no_data_rows(self, repo):
        text = make_feature_doc().replace(
            "| 渲染 | 行数=数据行数 | 代码 | tests/test_x.py::test_y | block |", "")
        _write(repo, MAIN, text)
        msgs = [v.message for v in ac.scan(repo).violations]
        assert any("判定条件表无数据行" in m for m in msgs)

    def test_AC9_pending_carrier_not_empty(self, repo):
        # ⏳待建 载体是合法声明（完整性闸只抓「没写」不抓「还没实现」）
        text = make_feature_doc(carrier="scripts/check_future.py ⏳待建")
        _write(repo, MAIN, text)
        assert [v for v in ac.scan(repo).violations if "载体为空" in v.message] == []

    def test_AC9_record_docs_not_scanned(self, repo):
        # 记录/补充说明不进 AC 完整性扫描面
        _write(repo, "docs/records/2026-12/a.md", make_record_doc("active"))
        result = ac.scan(repo)
        assert all(v.path.startswith("docs/req/") or v.path.startswith("docs/PROJECT/") for v in result.violations)

    def test_AC9_multiple_entries_each_checked(self, repo):
        text = make_feature_doc() + """
### AC-2 缺表条目
**需求描述**
另一条。
"""
        _write(repo, MAIN, text)
        msgs = [v.message for v in ac.scan(repo).violations]
        assert any("AC-2 无判定条件表" in m for m in msgs)


class TestAC9_Gate:
    def test_block_violation_red(self, repo):
        _write(repo, MAIN, make_feature_doc().replace("tests/test_x.py::test_y", "  "))
        write_base_baseline(repo, "ac-completeness-baseline.txt", {"incomplete": 0})
        assert ac.run_gate(repo) == 1

    def test_clean_green(self, repo):
        write_base_baseline(repo, "ac-completeness-baseline.txt", {"incomplete": 0})
        assert ac.run_gate(repo) == 0

    def test_baseline_missing_env_error(self, repo):
        assert ac.run_gate(repo) == 2


class TestAC9_Cli:
    def test_json_and_baseline(self, repo, capsys):
        write_base_baseline(repo, "ac-completeness-baseline.txt", {"incomplete": 0})
        _write(repo, MAIN, make_feature_doc().replace("| block |", "| hard |"))
        assert ac.main(["--json"], root=repo) == 1
        data = json.loads(capsys.readouterr().out)
        assert data["checker"] == "ac-completeness"
        assert all(v["severity"] == "block" for v in data["violations"])
        assert ac.main(["--init-baseline"], root=repo) == 0
        assert capsys.readouterr().out.strip() == "incomplete: 1"
