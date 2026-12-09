# -*- coding: utf-8 -*-
# @feature: FP-DOCS 文档体系
"""D6 gen_doc_index 回归（FP-DOCS AC-6：索引由脚本生成、改文档没重跑即红）。

防拟合：≥2 组区分输入（三类文档并存/无文档仓/无标题文档），幂等性断言
（同输入两次生成字节级一致）、stale 检测真实改源触发、--write 后回绿。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (str(_REPO_ROOT / "scripts"), str(_REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import gen_doc_index as gi  # noqa: E402
import judgment_gate as jg  # noqa: E402
from tests.gates.judgment_testkit import (  # noqa: E402
    make_feature_doc,
    make_old_type_doc,
    make_record_doc,
)


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class TestAC8_Generation:
    def test_AC8_collects_three_sections(self, repo):
        _write(repo, "docs/records/2026-12/a.md", make_record_doc("final"))
        _write(repo, "docs/req/OLD/LEGACY.md", make_old_type_doc("report"))
        entries = gi.collect(repo)
        assert len(entries) == 3  # 夹具 FP-X + 记录 + 旧类型
        types = {e["type"] for e in entries}
        assert types == {"feature", "record", "report"}

    def test_AC8_render_deterministic_and_sorted(self, repo):
        _write(repo, "docs/records/2026-12/z.md", make_record_doc("draft"))
        _write(repo, "docs/records/2026-12/a.md", make_record_doc("final"))
        first = gi.expected_index(repo)
        second = gi.expected_index(repo)
        assert first == second  # 同输入字节级一致（幂等）
        assert first.find("docs/records/2026-12/a.md") < first.find("docs/records/2026-12/z.md")

    def test_AC8_write_then_gate_green(self, repo):
        _write(repo, "docs/records/2026-12/a.md", make_record_doc("active"))
        assert gi.run_gate(repo) == 1  # 尚无 INDEX → stale 红
        assert gi.write_index(repo) == 0
        assert gi.run_gate(repo) == 0  # 生成后绿

    def test_AC8_source_change_makes_stale_red(self, repo):
        assert gi.write_index(repo) == 0
        assert gi.run_gate(repo) == 0
        # 改源不重生成 → 门禁红（AC-6「索引新鲜」）
        _write(repo, "docs/records/2026-12/new.md", make_record_doc("draft"))
        assert gi.run_gate(repo) == 1
        assert gi.write_index(repo) == 0
        assert gi.run_gate(repo) == 0

    def test_AC8_excludes_working_and_self(self, repo):
        _write(repo, "docs/working/scratch.md", "临时")
        assert gi.write_index(repo) == 0
        text = (repo / "docs/INDEX.md").read_text(encoding="utf-8")
        assert "scratch" not in text
        assert gi.run_gate(repo) == 0  # INDEX 自身不进扫描面（不会自我 stale）

    def test_AC8_empty_docs_renders_minimal(self, tmp_path):
        (tmp_path / "repo").mkdir()
        root = tmp_path / "repo"
        text = gi.expected_index(root)
        assert "功能点文档（0）" in text

    def test_AC8_cjk_title_in_table(self, repo):
        _write(repo, "docs/records/2026-12/中文名.md", make_record_doc("active").replace("记录 X", "中文标题记录"))
        text = gi.expected_index(repo)
        assert "中文标题记录" in text


class TestAC8_Cli:
    def test_gate_json_and_baseline(self, repo, capsys):
        _write(repo, "docs/records/2026-12/a.md", make_record_doc("active"))
        assert gi.main(["--json"], root=repo) == 1
        data = json.loads(capsys.readouterr().out)
        assert data["checker"] == "doc-index"
        assert data["extra"]["stale"] is True
        assert gi.main(["--init-baseline"], root=repo) == 0
        out = capsys.readouterr().out
        assert "docs: 2" in out
        assert "type_feature: 1" in out
        assert "type_record: 1" in out

    def test_write_flag_via_main(self, repo, capsys):
        assert gi.main(["--write"], root=repo) == 0
        capsys.readouterr()
        assert gi.main([], root=repo) == 0

    def test_real_repo_smoke(self):
        # 真仓子进程冒烟：生成器可独立执行（零 AgentOS 依赖证据）
        import subprocess

        proc = subprocess.run(
            [sys.executable, str(_REPO_ROOT / "scripts" / "gen_doc_index.py"), "--init-baseline"],
            capture_output=True, text=True, timeout=120,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.startswith("docs: ")
