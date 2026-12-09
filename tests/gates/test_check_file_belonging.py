# -*- coding: utf-8 -*-
# @feature: FP-DOCS 文档体系
"""D4 check_file_belonging 回归（FP-DOCS AC-7「归属可判」）。

防拟合：≥2 组区分输入（五类各造样本 + 根级散件/遗留目录/生成物豁免），
棘轮边界与 fail-closed 均断言。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (str(_REPO_ROOT / "scripts"), str(_REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import check_file_belonging as fb  # noqa: E402
import judgment_gate as jg  # noqa: E402
from tests.gates.judgment_testkit import (  # noqa: E402
    make_feature_doc,
    make_record_doc,
    write_base_baseline,
)


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    # AC-7 管的是「被跟踪文件」；add 模拟 pre-commit 已暂存场景（ls-files 即含）
    jg.run_git(repo, "add", rel)


class TestAC6_Classification:
    def test_AC6_feature_docs_classified(self, repo):
        # req/<DIR>/<file> 与 PROJECT/<DIR>/<file> 均归功能点类
        _write(repo, "docs/PROJECT/FP-Z/FP-Z.md", make_feature_doc())
        assert fb.scan(repo).violations == []

    def test_AC6_guides_classified(self, repo):
        _write(repo, "docs/guides/manual.md", "用户手册")
        assert fb.scan(repo).violations == []

    def test_AC6_record_ym_classified(self, repo):
        _write(repo, "docs/records/2026-12/a.md", make_record_doc("active"))
        assert fb.scan(repo).violations == []

    def test_AC6_legacy_req_subdir_classified(self, repo):
        # req 下遗留子目录（modules/ 等）内的文档仍属功能点类（迁移债归 D1 类型棘轮管）
        _write(repo, "docs/req/modules/M-OLD.md", make_feature_doc())
        assert fb.scan(repo).violations == []

    def test_AC6_unclassified_roots(self, repo):
        # ≥2 组区分输入：docs 根级、req 根级、PROJECT 根级散件各报一条
        _write(repo, "docs/loose.md", "散件")
        _write(repo, "docs/req/README.md", "索引")
        _write(repo, "docs/PROJECT/ARCH.md", "散件")
        uncls = {v.path for v in fb.scan(repo).violations if v.kind == "unclassified"}
        assert uncls == {"docs/loose.md", "docs/req/README.md", "docs/PROJECT/ARCH.md"}
        assert all(v.severity == "warn" for v in fb.scan(repo).violations)

    def test_AC6_index_exempt(self, repo):
        _write(repo, "docs/INDEX.md", "生成物")
        assert fb.scan(repo).violations == []

    def test_AC6_working_excluded(self, repo):
        _write(repo, "docs/working/scratch.md", "临时")
        assert fb.scan(repo).violations == []
        result = fb.scan(repo)
        assert result.scanned >= 1  # 夹具主文件仍被扫描


class TestAC6_Ratchet:
    def test_over_baseline_red(self, repo):
        _write(repo, "docs/loose.md", "散件")
        write_base_baseline(repo, "file-belonging-baseline.txt", {"unclassified": 0})
        assert fb.run_gate(repo) == 1

    def test_equal_baseline_green(self, repo):
        _write(repo, "docs/loose.md", "散件")
        write_base_baseline(repo, "file-belonging-baseline.txt", {"unclassified": 1})
        assert fb.run_gate(repo) == 0

    def test_baseline_missing_env_error(self, repo):
        assert fb.run_gate(repo) == 2


class TestAC6_Cli:
    def test_init_baseline_prints_count(self, repo, capsys):
        _write(repo, "docs/loose.md", "散件")
        fb.main(["--init-baseline"], root=repo)
        assert capsys.readouterr().out.strip() == "unclassified: 1"

    def test_gate_and_json(self, repo, capsys):
        write_base_baseline(repo, "file-belonging-baseline.txt", {"unclassified": 0})
        assert fb.main([], root=repo) == 0
        capsys.readouterr()
        _write(repo, "docs/loose2.md", "散件二")
        assert fb.main(["--json"], root=repo) == 1
        data = json.loads(capsys.readouterr().out)
        assert data["checker"] == "file-belonging"
        assert any(v["path"] == "docs/loose2.md" for v in data["violations"])
