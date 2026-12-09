# @feature: FP-DOCS 文档体系 | @ci: python-coverage
"""init.py --new 播种模式测试（AC-10「新项目可播」）。

空目录（含非 git 目录）播种完整骨架：文档结构 + 检查器副本 + 全零基线 +
索引 + pre-commit hook；四类型（coding/godot/writing/research）各一套初始
模板；已存在 docs/ 的目录拒绝播种（不破坏既有内容）。
"""

from __future__ import annotations

import pytest

from conftest import (
    BASELINE_FILES,
    CHECKER_SCRIPTS,
    commit,
    make_repo,
    run_init,
    run_py,
    run_seed_checker,
)

PROJECT_TYPES = ("coding", "godot", "writing", "research")


def test_new_seeds_complete_skeleton_in_empty_dir(tmp_path):
    """空目录（非 git）播种：骨架 + 检查器 + 基线 + 索引 + hook + 自动 git init。"""
    root = tmp_path / "fresh"
    root.mkdir()
    proc = run_init("--new", "--type", "coding", cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (root / ".git").is_dir(), "--new 应自动 git init"
    for rel in (
        "docs/req/_FEATURE/_FEATURE.md",
        "docs/PROJECT/coding/coding.md",
        "docs/working/.gitkeep",
        "docs/.gitignore",
        "docs/INDEX.md",
    ):
        assert (root / rel).is_file(), f"骨架缺 {rel}"
    for script in CHECKER_SCRIPTS:
        assert (root / "scripts" / script).is_file(), f"检查器副本缺 {script}"
    assert (root / "scripts" / "_doc_gate.py").is_file(), "共享闸库未播种"
    for base in BASELINE_FILES:
        assert (root / base).is_file(), f"基线缺 {base}"
    assert (root / ".git" / "hooks" / "pre-commit").is_file(), "pre-commit hook 未装"


def test_new_skeleton_all_checkers_green(tmp_path):
    """播种骨架上六个检查器全绿（用项目自己的播种副本跑）。"""
    root = tmp_path / "green"
    root.mkdir()
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    commit(root, "init seed")
    for script in CHECKER_SCRIPTS:
        proc = run_seed_checker(root, script)
        assert proc.returncode == 0, f"{script} 在骨架上应绿：{proc.stdout}{proc.stderr}"


def test_new_baselines_all_zero(tmp_path):
    """全新骨架基线全 0（存量违例面为空）。"""
    root = tmp_path / "zero"
    root.mkdir()
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    for base in BASELINE_FILES:
        text = (root / base).read_text(encoding="utf-8")
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            assert line.endswith(": 0"), f"{base} 应全零基线，见 {line}"


def test_new_index_fresh(tmp_path):
    """播种后 INDEX 即刻新鲜（init 内部经播种检查器生成）。"""
    root = tmp_path / "idx"
    root.mkdir()
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    assert run_py("gen_doc_index.py", cwd=root).returncode == 0


@pytest.mark.parametrize("ptype", PROJECT_TYPES)
def test_new_four_project_types(tmp_path, ptype):
    """四类型各一套初始模板（PROJECT.md 含 说明+AC，路径随类型）。"""
    root = tmp_path / f"t-{ptype}"
    root.mkdir()
    proc = run_init("--new", "--type", ptype, cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    proj = root / "docs" / "PROJECT" / ptype / f"{ptype}.md"
    assert proj.is_file(), f"类型 {ptype} 缺 PROJECT.md"
    text = proj.read_text(encoding="utf-8")
    assert "## 说明" in text and "## AC" in text, f"{ptype} 模板缺必备节"


def test_new_refuses_existing_docs_dir(tmp_path):
    """已存在 docs/ 的目录拒绝 --new（不破坏既有内容）。"""
    root = make_repo(tmp_path)
    legacy = root / "docs" / "keep.md"
    legacy.parent.mkdir(exist_ok=True)
    legacy.write_text("存量内容不许动", encoding="utf-8")
    before = legacy.read_bytes()
    proc = run_init("--new", "--type", "coding", cwd=root)
    assert proc.returncode != 0, "--new 应拒绝已有 docs/ 的目录"
    assert legacy.read_bytes() == before, "既有文件被改动"


def test_new_unknown_type_rejected(tmp_path):
    """未登记的类型名拒绝（枚举外无播种物）。"""
    root = tmp_path / "bad"
    root.mkdir()
    proc = run_init("--new", "--type", "video-game", cwd=root)
    assert proc.returncode != 0
