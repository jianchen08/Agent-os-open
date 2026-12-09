# -*- coding: utf-8 -*-
# @feature: FP-DOCS 文档体系
"""D3 check_record_layout 回归（FP-DOCS AC-4 记录三态流转：一层年月分组 + final 不可改）。

防拟合：临时仓构造 ≥2 组区分输入（年月分组合规/根级散件/状态子目录/深嵌套/
final 干净/final 漂移含未提交工作区改动/final 新件无历史），漂移断言走真实
git 提交历史（GIT_COMMITTER_DATE 控制时间序）。
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (str(_REPO_ROOT / "scripts"), str(_REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import check_record_layout as rl  # noqa: E402
import judgment_gate as jg  # noqa: E402
from tests.gates.judgment_testkit import (  # noqa: E402
    make_feature_doc,
    make_record_doc,
    write_base_baseline,
)


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(root: Path, msg: str, date: str) -> None:
    assert jg.commit_all(root, msg, date=date) == 0


class TestAC5_YearMonthLayout:
    def test_AC5_ym_groups_legal(self, repo):
        _write(repo, "docs/records/2026-12/a.md", make_record_doc("active"))
        _write(repo, "docs/records/2099-01/b.md", make_record_doc("draft"))
        result = rl.scan(repo)
        assert [v for v in result.violations if v.kind == "layout"] == []

    def test_AC5_records_root_file_violates(self, repo):
        _write(repo, "docs/records/loose.md", make_record_doc("active"))
        bad = [v for v in rl.scan(repo).violations if v.kind == "layout"]
        assert len(bad) == 1 and "一层分组" in bad[0].message

    def test_AC5_status_subdir_violates(self, repo):
        # 按状态分目录 = 违例（状态写 frontmatter，不另开目录）
        _write(repo, "docs/records/draft/x.md", make_record_doc("draft"))
        _write(repo, "docs/records/final/y.md", make_record_doc("final"))
        bad = [v for v in rl.scan(repo).violations if v.kind == "layout"]
        assert {v.path for v in bad} == {"docs/records/draft/x.md", "docs/records/final/y.md"}

    def test_AC5_deep_nesting_violates(self, repo):
        _write(repo, "docs/records/2026-12/sub/z.md", make_record_doc("active"))
        bad = [v for v in rl.scan(repo).violations if v.kind == "layout"]
        assert len(bad) == 1 and bad[0].path.endswith("sub/z.md")

    def test_non_md_files_also_checked(self, repo):
        # 记录布局管的是全部文件（数据/图片同样须按年月分组）
        (repo / "docs/records/2026-12").mkdir(parents=True, exist_ok=True)
        (repo / "docs/records/2026-12" / "data.json").write_text("{}", encoding="utf-8")
        (repo / "docs/records/stray.bin").write_bytes(b"\x00")
        bad = [v for v in rl.scan(repo).violations if v.kind == "layout"]
        assert [v.path for v in bad] == ["docs/records/stray.bin"]

    def test_empty_records_green(self, repo):
        assert rl.scan(repo).violations == []


class TestAC5_FinalImmutable:
    def _final_flow(self, repo: Path) -> str:
        """构造 draft→final 两笔提交，返回记录路径。"""
        rel = "docs/records/2026-12/rec.md"
        _write(repo, rel, make_record_doc("draft"))
        _commit(repo, "draft", "2027-01-01T00:00:00 +0000")
        _write(repo, rel, make_record_doc("final"))
        _commit(repo, "final", "2027-01-02T00:00:00 +0000")
        return rel

    def test_AC5_final_clean_green(self, repo):
        self._final_flow(repo)
        assert [v for v in rl.scan(repo).violations if v.kind == "final_drift"] == []

    def test_AC5_final_committed_drift_is_block(self, repo):
        rel = self._final_flow(repo)
        _write(repo, rel, make_record_doc("final").replace("记录 X", "记录 X 改"))
        _commit(repo, "drift", "2027-01-03T00:00:00 +0000")
        bad = [v for v in rl.scan(repo).violations if v.kind == "final_drift"]
        assert len(bad) == 1
        assert bad[0].severity == "block"

    def test_AC5_final_uncommitted_drift_is_block(self, repo):
        rel = self._final_flow(repo)
        (repo / rel).write_text(make_record_doc("final").replace("记录 X", "记录 X 补"), encoding="utf-8")
        bad = [v for v in rl.scan(repo).violations if v.kind == "final_drift"]
        assert len(bad) == 1  # 工作区改动同样算漂移

    def test_AC5_final_first_commit_no_history_green(self, repo):
        # 新件首次提交即 final：无更早历史，无从漂移
        rel = "docs/records/2026-12/new.md"
        _write(repo, rel, make_record_doc("final"))
        _commit(repo, "new final", "2027-01-01T00:00:00 +0000")
        assert [v for v in rl.scan(repo).violations if v.kind == "final_drift"] == []

    def test_AC5_draft_mutations_free(self, repo):
        # draft/active 随便改（三态流转），不进 final 检查
        rel = "docs/records/2026-12/wip.md"
        _write(repo, rel, make_record_doc("draft"))
        _commit(repo, "d1", "2027-01-01T00:00:00 +0000")
        _write(repo, rel, make_record_doc("draft").replace("X", "Y"))
        _commit(repo, "d2", "2027-01-02T00:00:00 +0000")
        (repo / rel).write_text(make_record_doc("active"), encoding="utf-8")
        assert rl.scan(repo).violations == []

    def test_AC5_final_then_supersede_by_new_file(self, repo):
        # 正规重出路径：旧件留 final 不动，新文件 superseded 旧件 → 零违例
        rel = self._final_flow(repo)
        successor = "docs/records/2026-12/rec-v2.md"
        text = make_record_doc("final").replace("记录 X", "记录 X v2")
        _write(repo, successor, text.replace("status: final", "status: superseded"))
        _commit(repo, "supersede", "2027-01-03T00:00:00 +0000")
        bad = [v for v in rl.scan(repo).violations if v.kind == "final_drift"]
        assert bad == [] or all(v.path != rel for v in bad)


class TestGateAndCli:
    def test_layout_ratchet(self, repo):
        _write(repo, "docs/records/loose.md", make_record_doc("active"))
        write_base_baseline(repo, "record-layout-baseline.txt", {"layout_violations": 0}, exempt=set())
        assert rl.run_gate(repo) == 1
        write_base_baseline(repo, "record-layout-baseline.txt", {"layout_violations": 1}, exempt=set())
        assert rl.run_gate(repo) == 0

    def test_final_drift_exempt_via_baseline(self, repo):
        rel = "docs/records/2026-12/rec.md"
        _write(repo, rel, make_record_doc("draft"))
        _commit(repo, "draft", "2027-01-01T00:00:00 +0000")
        _write(repo, rel, make_record_doc("final"))
        _commit(repo, "final", "2027-01-02T00:00:00 +0000")
        (repo / rel).write_text(make_record_doc("final").replace("X", "Y"), encoding="utf-8")
        # 存量漂移走豁免行（block 剔除）
        write_base_baseline(repo, "record-layout-baseline.txt", {"layout_violations": 0}, exempt={rel})
        assert rl.run_gate(repo) == 0

    def test_baseline_missing_env_error(self, repo):
        assert rl.run_gate(repo) == 2

    def test_init_baseline_prints(self, repo, capsys):
        _write(repo, "docs/records/loose.md", make_record_doc("active"))
        rl.print_baseline(repo)
        assert "layout_violations: 1" in capsys.readouterr().out

    def test_git_unavailable_env_error(self, tmp_path, monkeypatch):
        # git 不可用（无提交的目录树）→ 环境错 2，不炸
        monkeypatch.setattr(rl.jg, "git_commit_blobs", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("no git")))
        _write(tmp_path, "docs/records/2026-12/a.md", make_record_doc("final"))
        code = rl.main([], root=tmp_path)
        assert code == 2

    def test_json_output_parseable(self, repo, capsys):
        _write(repo, "docs/records/loose.md", make_record_doc("active"))
        write_base_baseline(repo, "record-layout-baseline.txt", {"layout_violations": 1}, exempt=set())
        assert rl.main(["--json"], root=repo) == 0
        import json
        data = json.loads(capsys.readouterr().out)
        assert data["checker"] == "record-layout"
        assert any(v["kind"] == "layout" for v in data["violations"])
