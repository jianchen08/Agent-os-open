# -*- coding: utf-8 -*-
# @feature: FP-DOCS 文档体系
"""D5 check_working_ttl 回归（FP-DOCS AC-8：TTL 期限 + 待归位清单）。

时序测试铁律：时间断言全部基于 fake clock（``setattr(jg, "now_epoch", ...)``
模块命名空间打桩）与受控 git 提交时间（GIT_COMMITTER_DATE），不依赖真实墙钟。
边界：恰好 TTL 整不列（严格大于才列）；无提交史跳过；存量走基线豁免行。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (str(_REPO_ROOT / "scripts"), str(_REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import check_working_ttl as wt  # noqa: E402
import judgment_gate as jg  # noqa: E402
import pytest  # noqa: E402
from tests.gates.judgment_testkit import make_feature_doc, write_base_baseline  # noqa: E402

NOW = 1_800_000_000  # 固定「当前时间」


@pytest.fixture(autouse=True)
def _fake_clock(monkeypatch):
    """全文件 fake clock：now_epoch 恒为 NOW（时序断言不碰真实墙钟）。"""
    monkeypatch.setattr(jg, "now_epoch", lambda: NOW)


def _write(repo: Path, rel: str, text: str = "内容") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit_old(repo: Path, msg: str, days_ago: int) -> None:
    ts = NOW - days_ago * 86400
    # GIT_*_DATE 接受 epoch 秒（@<seconds> 形态）
    jg.run_git(repo, "add", "-A")
    code, _ = jg.run_git(repo, "commit", "-q", "-m", msg, env_date=f"@{ts}")
    assert code == 0


class TestAC7_TtlScan:
    def test_AC7_overdue_listed(self, repo):
        _write(repo, "docs/working/old.md", "旧文件")
        _commit_old(repo, "old", days_ago=30)
        result = wt.scan(repo)
        over = [v for v in result.violations if v.kind == "overdue"]
        assert [v.path for v in over] == ["docs/working/old.md"]
        assert over[0].severity == "warn"

    def test_AC7_recent_file_clean(self, repo):
        _write(repo, "docs/working/new.md", "新文件")
        _commit_old(repo, "new", days_ago=1)
        assert wt.scan(repo).violations == []

    def test_AC7_boundary_exactly_ttl_not_listed(self, repo):
        # 恰好 7 天整：不列（严格大于才列，见结构化边界清单）
        _write(repo, "docs/working/edge.md", "边界")
        _commit_old(repo, "edge", days_ago=7)
        assert wt.scan(repo).violations == []

    def test_AC7_just_over_ttl_listed(self, repo):
        _write(repo, "docs/working/edge2.md", "边界外")
        _commit_old(repo, "edge2", days_ago=8)
        assert [v.path for v in wt.scan(repo).violations] == ["docs/working/edge2.md"]

    def test_AC7_uncommitted_skipped(self, repo):
        # 无提交史：不判龄（刚创建未提交不红）
        _write(repo, "docs/working/uncommitted.md", "未提交")
        assert wt.scan(repo).violations == []

    def test_AC7_ttl_env_override(self, repo, monkeypatch):
        _write(repo, "docs/working/t3.md", "三天")
        _commit_old(repo, "t3", days_ago=3)
        monkeypatch.setenv("AGENTOS_WORKING_TTL_DAYS", "2")
        assert [v.path for v in wt.scan(repo).violations] == ["docs/working/t3.md"]
        monkeypatch.setenv("AGENTOS_WORKING_TTL_DAYS", "not-a-number")
        assert wt.scan(repo).violations == []  # 坏值回默认 7 天

    def test_AC7_non_working_excluded(self, repo):
        # working 之外的文件再老也不进 TTL 清单
        _write(repo, "docs/req/FP-OLD/FP-OLD.md", make_feature_doc())
        _commit_old(repo, "old docs", days_ago=100)
        assert wt.scan(repo).violations == []


class TestAC7_Gate:
    def test_new_overdue_red_without_baseline_entry(self, repo):
        _write(repo, "docs/working/fresh-overdue.md", "新超期")
        _commit_old(repo, "fresh", days_ago=10)
        write_base_baseline(repo, "working-ttl-baseline.txt", {"overdue": 0}, exempt=set())
        assert wt.run_gate(repo) == 1

    def test_stock_overdue_exempt_by_baseline(self, repo):
        _write(repo, "docs/working/stock.md", "存量超期")
        _commit_old(repo, "stock", days_ago=90)
        write_base_baseline(repo, "working-ttl-baseline.txt", {"overdue": 1}, exempt={"docs/working/stock.md"})
        assert wt.run_gate(repo) == 0

    def test_baseline_missing_env_error(self, repo):
        _write(repo, "docs/working/x.md", "x")
        _commit_old(repo, "x", days_ago=10)
        assert wt.run_gate(repo) == 2

    def test_empty_working_green(self, repo):
        write_base_baseline(repo, "working-ttl-baseline.txt", {"overdue": 0}, exempt=set())
        assert wt.run_gate(repo) == 0


class TestAC7_Cli:
    def test_init_baseline_prints_exemption_list(self, repo, capsys):
        _write(repo, "docs/working/a.md", "a")
        _commit_old(repo, "a", days_ago=20)
        wt.print_baseline(repo)
        out = capsys.readouterr().out
        assert "overdue: 1" in out
        assert "docs/working/a.md" in out

    def test_json_parseable(self, repo, capsys):
        _write(repo, "docs/working/j.md", "j")
        _commit_old(repo, "j", days_ago=20)
        write_base_baseline(repo, "working-ttl-baseline.txt", {"overdue": 1}, exempt={"docs/working/j.md"})
        assert wt.main(["--json"], root=repo) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["checker"] == "working-ttl"
        assert data["violations"][0]["path"] == "docs/working/j.md"
