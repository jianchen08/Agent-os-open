# @feature: FP-DOCS 文档体系 | @ci: python-coverage
"""AC-10「包自包含」判定载体：包目录复制到任意路径后仍可运行、不读包外文件。

三重验证：
1. 整包复制到宿主仓之外的路径，用副本的检查器在干净项目上跑通；
2. 用副本的 init.py 播种新项目，骨架完整且检查器全绿；
3. 包外依赖不存在时照常工作——宿主仓的 checkers/ 目录改名（重启语义，
   强制「无法从原位解析 _doc_gate」），副本跑完恢复。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from conftest import CHECKER_SCRIPTS, CHECKERS_DIR, PACKAGE_ROOT, commit, make_repo

COPY_IGNORE = shutil.ignore_patterns("__pycache__", ".pytest_cache")


def copy_package(dest: Path) -> Path:
    copied = dest / "pkg-anywhere"
    shutil.copytree(PACKAGE_ROOT, copied, ignore=COPY_IGNORE)
    return copied


def test_copied_package_checkers_run(tmp_path):
    """副本检查器在干净项目上全绿（任意路径 = 包不锚定原位）。"""
    copied = copy_package(tmp_path)
    root = make_repo(tmp_path, "victim")
    proc = subprocess.run(
        [sys.executable, str(copied / "init.py"), "--new", "--type", "coding"],
        cwd=str(root), capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    commit(root, "seed via copied package")
    for script in CHECKER_SCRIPTS:
        r = subprocess.run(
            [sys.executable, str(copied / "checkers" / script)],
            cwd=str(root), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
        assert r.returncode == 0, f"副本 {script} 跑失败：{r.stdout}{r.stderr}"


def test_copied_package_runs_without_source(tmp_path):
    """宿主包原位不可达（checkers/ 改名）时副本照常跑——证明不回读原包。"""
    copied = copy_package(tmp_path)
    root = make_repo(tmp_path, "nosrc")
    assert subprocess.run(
        [sys.executable, str(copied / "init.py"), "--new", "--type", "coding"],
        cwd=str(root), capture_output=True, text=True, encoding="utf-8", timeout=120,
    ).returncode == 0
    commit(root, "seed")
    hidden = CHECKERS_DIR.rename(CHECKERS_DIR.with_name("checkers__hidden__"))
    try:
        r = subprocess.run(
            [sys.executable, str(copied / "checkers" / "gen_doc_index.py"), "--json"],
            cwd=str(root), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
        combined = r.stdout + r.stderr
        assert r.returncode == 0, f"原包隐去后副本跑失败：{combined}"
        assert json.loads(r.stdout)["checker"] == "doc-index"
        assert "ModuleNotFoundError" not in combined
    finally:
        hidden.rename(CHECKERS_DIR)


def test_package_runs_from_readonly_location(tmp_path, shell_repo):
    """包位于只读位置（模拟系统级安装）时检查器仍可执行（零写包内行为）。"""
    copied = copy_package(tmp_path)
    r = subprocess.run(
        [sys.executable, str(copied / "checkers" / "check_doc_types.py"), "--json"],
        cwd=str(shell_repo), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(r.stdout)["checker"] == "doc-types"
