# @feature: FP-DOCS 文档体系 | @ci: python-coverage
"""init.py --upgrade 升级模式测试（AC-10「升级不动 AC」）。

契约：--upgrade 只更新检查器与模板，不改动项目自己的 AC（含项目自有
功能点文档、基线进度）；已播种项目才能升级。
"""

from __future__ import annotations

from conftest import CHECKER_SCRIPTS, CHECKERS_DIR, commit, make_repo, run_init


def seeded(root) -> object:
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    commit(root, "seed")
    return root


def test_upgrade_preserves_project_ac(tmp_path):
    """AC-10 核心：项目自有 AC 文件升级后逐字节不变。"""
    root = seeded(make_repo(tmp_path, "keep-ac"))
    ac_file = root / "docs" / "req" / "MYFP" / "MYFP.md"
    ac_file.parent.mkdir(parents=True)
    custom = (
        "---\ndoc_id: my-fp\ntype: feature\nstatus: active\n---\n\n"
        "# 我的定制功能点\n\n## 说明\n\n项目自己的 AC，升级不许动。\n\n"
        "## AC\n\n### AC-1 自有判据\n\n| 维度 | 契约 | 执行者 | 载体 | 阻断 |\n"
        "|---|---|---|---|---|\n| 定制 | 项目私有 | 代码 | tests/own | block |\n"
    )
    ac_file.write_text(custom, encoding="utf-8")
    commit(root, "custom ac", no_verify=True)
    assert run_init("--upgrade", cwd=root).returncode == 0
    assert ac_file.read_text(encoding="utf-8") == custom, "项目 AC 被升级改动"


def test_upgrade_restores_checkers_to_package_version(tmp_path):
    """升级把项目检查器副本刷回包内当前版本（含被删/被改脏的）。"""
    root = seeded(make_repo(tmp_path, "restore"))
    victim = root / "scripts" / "check_doc_types.py"
    victim.write_text("# 被改脏的副本\n", encoding="utf-8")
    (root / "scripts" / "check_record_layout.py").unlink()
    assert run_init("--upgrade", cwd=root).returncode == 0
    for script in CHECKER_SCRIPTS:
        assert (root / "scripts" / script).read_bytes() == (
            CHECKERS_DIR / script
        ).read_bytes(), f"{script} 未同步到包内版本"
    assert (root / "scripts" / "_doc_gate.py").read_bytes() == (
        CHECKERS_DIR / "_doc_gate.py"
    ).read_bytes()


def test_upgrade_preserves_baseline_progress(tmp_path):
    """项目基线进度（棘轮只减不增的账本）升级不覆盖。"""
    root = seeded(make_repo(tmp_path, "baseline"))
    baseline = root / ".github" / "doc-types-baseline.txt"
    baseline.write_text("old_types: 3\n", encoding="utf-8")
    commit(root, "baseline progress")
    assert run_init("--upgrade", cwd=root).returncode == 0
    assert "old_types: 3" in baseline.read_text(encoding="utf-8"), "基线进度被清"


def test_upgrade_regenerates_index(tmp_path):
    """升级后索引新鲜：改了 frontmatter 再 upgrade，INDEX 自动重生成。"""
    root = seeded(make_repo(tmp_path, "index"))
    rec = root / "docs" / "records" / "2026-03"
    rec.mkdir(parents=True)
    (rec / "late.md").write_text(
        "---\ndoc_id: late\ntype: record\nstatus: draft\n---\n\n# 迟到记录\n",
        encoding="utf-8",
    )
    commit(root, "add record without regen", no_verify=True)
    assert run_init("--upgrade", cwd=root).returncode == 0
    index = (root / "docs" / "INDEX.md").read_text(encoding="utf-8")
    assert "late.md" in index, "升级应重生成索引纳入新文档"


def test_upgrade_updates_templates_but_not_project_docs(tmp_path):
    """模板目录更新（PROJECT.md 刷回包内版本），项目 docs/ 其余文件不动。"""
    root = seeded(make_repo(tmp_path, "tmpl"))
    proj = root / "docs" / "PROJECT" / "coding" / "coding.md"
    stale_template = "# 过期模板占位\n"
    proj.write_text(stale_template, encoding="utf-8")
    commit(root, "stale template", no_verify=True)
    assert run_init("--upgrade", cwd=root).returncode == 0
    assert proj.read_text(encoding="utf-8") != stale_template, "播种模板应刷回包内版本"


def test_upgrade_rejects_unseeded_dir(tmp_path):
    """从未播种的目录拒绝 --upgrade（提示先 --new）。"""
    root = make_repo(tmp_path, "raw")
    proc = run_init("--upgrade", cwd=root)
    assert proc.returncode != 0, "未播种目录不应允许 upgrade"
