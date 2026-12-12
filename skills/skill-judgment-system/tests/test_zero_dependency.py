# @feature: FP-DOCS 文档体系 | @ci: python-coverage
"""AC-9 检查器 CLI 契约 + AC-10 零外部依赖审计。

AC-10 的两个判定载体落在本文件（真值 docs/req/M-ENGINE/FP-DOCS/FP-DOCS.md）：
- 零外部依赖 → 静态扫描 import 图（标准库 + 包内模块，禁止宿主项目模块）；
- 包自包含 → 整包复制到任意路径后检查器仍可运行。
裸 shell 实跑与三态退出码（绿 0 / 红 1 / 环境错 2）、--json、--init-baseline
经 subprocess 以独立进程验证，不 import 被测脚本进测试进程。
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import (
    CHECKER_SCRIPTS,
    CHECKERS_DIR,
    PACKAGE_ROOT,
    commit,
    make_repo,
    run_init,
    run_py,
)

STDLIB = set(sys.stdlib_module_names)
#: 包内模块（checkers/ 目录内按裸名 import，非第三方）。
PACKAGE_INTERNAL = {"_doc_gate"}
#: 运行面必备文件（包自包含最小集：总纲 + init + 模板 + 检查器）。
RUNTIME_FILES = (
    "SKILL.md",
    "init.py",
    "pytest.ini",
    "templates/docs/req/_FEATURE/_FEATURE.md",
    "templates/docs/records/2000-01/sample-record.md",
    "templates/docs/working/.gitkeep",
    "templates/docs/.gitignore",
    "templates/hooks/pre-commit",
    "templates/project/coding/PROJECT.md",
    "templates/project/godot/PROJECT.md",
    "templates/project/writing/PROJECT.md",
    "templates/project/research/PROJECT.md",
)


def _import_names(path: Path) -> set[str]:
    """AST 解析一个 .py 的顶层 import 模块名（相对导入不计）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
    return names


def test_package_runtime_files_exist():
    for rel in RUNTIME_FILES:
        assert (PACKAGE_ROOT / rel).is_file(), f"缺运行面文件 {rel}"
    for script in CHECKER_SCRIPTS:
        assert (PACKAGE_ROOT / "checkers" / script).is_file(), script
    assert (PACKAGE_ROOT / "checkers" / "_doc_gate.py").is_file()


@pytest.mark.parametrize("script", [*CHECKER_SCRIPTS, "_doc_gate.py"])
def test_checker_imports_stdlib_only(script):
    """AC-10 零外部依赖：import 图只含标准库 + 包内模块。"""
    names = _import_names(CHECKERS_DIR / script)
    bad = sorted(names - STDLIB - PACKAGE_INTERNAL)
    assert not bad, f"{script} 非标准库 import：{bad}"


def test_init_imports_stdlib_only():
    bad = sorted(_import_names(PACKAGE_ROOT / "init.py") - STDLIB)
    assert not bad, f"init.py 非标准库 import：{bad}"


def test_no_host_repo_modules_imported():
    """底线：不许 import 宿主仓模块（scripts/judgment_gate、kernel、plugins…）。"""
    host_modules = {"judgment_gate", "kernel", "plugins", "agentos"}
    for py in [PACKAGE_ROOT / "init.py", *CHECKERS_DIR.glob("*.py")]:
        for name in _import_names(py):
            assert name not in host_modules, f"{py.name} import 了宿主模块 {name}"


@pytest.mark.parametrize("script", CHECKER_SCRIPTS)
def test_cli_contract_green_json_baseline(shell_repo, script):
    """AC-9：绿=0；--json 输出纯 JSON（违例列表与路径）；--init-baseline 有输出。"""
    proc = run_py(script, cwd=shell_repo)
    assert proc.returncode == 0, f"{script} 绿基线应退出 0：{proc.stdout}{proc.stderr}"
    assert "Traceback" not in proc.stderr

    jproc = run_py(script, "--json", cwd=shell_repo)
    assert jproc.returncode == 0, f"{script} --json 应退出 0：{jproc.stderr}"
    payload = json.loads(jproc.stdout)
    assert payload["checker"], "JSON 缺 checker 标识"
    assert isinstance(payload["violations"], list), "JSON 缺违例列表"

    bproc = run_py(script, "--init-baseline", cwd=shell_repo)
    assert bproc.returncode == 0, f"{script} --init-baseline 应退出 0：{bproc.stderr}"
    assert bproc.stdout.strip(), f"{script} --init-baseline 输出为空"


def test_cli_contract_red_exit_1(tmp_path):
    """AC-9 红=1：引入旧类型文档超基线 → 退出 1，且 --json 仍可解析、违例带路径。"""
    root = make_repo(tmp_path)
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    commit(root, "seed")
    (root / "docs" / "notes.md").write_text(
        "---\ndoc_id: legacy-note\ntype: ledger\nstatus: draft\n---\n\n# 旧类型笔记\n",
        encoding="utf-8",
    )
    proc = run_py("check_doc_types.py", "--json", cwd=root)
    assert proc.returncode == 1, f"超基线应退出 1：{proc.stdout}{proc.stderr}"
    payload = json.loads(proc.stdout)
    kinds = {v["kind"] for v in payload["violations"]}
    assert "old_type" in kinds, f"违例缺 old_type：{payload['violations']}"
    assert any(v["path"] == "docs/notes.md" for v in payload["violations"]), "违例缺路径"


def test_cli_contract_env_error_exit_2(tmp_path):
    """AC-9 环境错=2：基线缺位 fail-closed 退出 2，不留「无基线即放行」。"""
    root = make_repo(tmp_path)
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    commit(root, "seed")
    (root / ".github" / "doc-types-baseline.txt").unlink()
    proc = run_py("check_doc_types.py", cwd=root)
    assert proc.returncode == 2, f"基线缺位应退出 2：{proc.stdout}{proc.stderr}"


def _bare_python() -> str:
    """裸解释器：PATH 上的 python3；起不来（Windows 商店占位别名，退出码非 0）则回落
    venv 的基座解释器（等价系统 python3，不挂 venv site-packages）。"""
    for exe in (shutil.which("python3"), getattr(sys, "_base_executable", None)):
        if not exe:
            continue
        probe = subprocess.run([exe, "-c", "import sys"], capture_output=True, check=False)
        if probe.returncode == 0:
            return exe
    return sys.executable


@pytest.mark.parametrize("script", CHECKER_SCRIPTS)
def test_bare_shell_no_venv(shell_repo, script):
    """AC-10 裸 shell 可跑：洗掉 venv/PYTHONPATH 环境后直接执行，零 ImportError。"""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP")
    }
    proc = subprocess.run(
        [_bare_python(), str(CHECKERS_DIR / script)],
        cwd=str(shell_repo), env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 0, f"{script} 裸环境跑失败：{combined}"
    assert "ImportError" not in combined
    assert "ModuleNotFoundError" not in combined
