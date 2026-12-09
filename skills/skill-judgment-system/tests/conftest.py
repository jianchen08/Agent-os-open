"""skill-judgment-system 测试共享基建（conftest，pytest 自动加载）。

测试只依赖 pytest（测试基建）与被测包自身；被测的检查器与 init.py
面对的是「标准库 + git」契约，测试经 subprocess 以裸进程方式调用它们，
不 import 进测试进程——import 依赖面归 test_zero_dependency 静态审计。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
CHECKERS_DIR = PACKAGE_ROOT / "checkers"

#: 六个检查器脚本名（CLI 契约与裸 shell 实跑的被测面）。
CHECKER_SCRIPTS = (
    "check_doc_types.py",
    "check_feature_doc_structure.py",
    "check_record_layout.py",
    "check_file_belonging.py",
    "check_working_ttl.py",
    "gen_doc_index.py",
)

#: 播种骨架中功能点文档的标准位置（templates/_FEATURE_ 播种目标）。
FEATURE_DIR = "docs/req/_FEATURE"

#: init.py --new 生成的基线文件（--adopt 同名生成；棘轮状态在项目侧）。
BASELINE_FILES = (
    ".github/doc-types-baseline.txt",
    ".github/feature-doc-structure-baseline.txt",
    ".github/record-layout-baseline.txt",
    ".github/file-belonging-baseline.txt",
    ".github/working-ttl-baseline.txt",
)

#: init.py 写入 hook 的检查块标识（write_hook 幂等与前置插入的判定锚）。
HOOK_TAG = "# skill-judgment-system pre-commit"

SAMPLE_FEATURE = """---
doc_id: demo-fp
type: feature
status: active
---

# 演示功能点

## 说明

演示用功能点文档。

## AC

### AC-1 演示判据

| 维度 | 契约 | 执行者 | 载体 | 阻断 |
|---|---|---|---|---|
| 演示 | 恒真 | 代码 | tests/demo | block |
"""

SAMPLE_RECORD_FINAL = """---
doc_id: demo-record
type: record
status: final
---

# 演示记录

结论：一切正常。
"""


def git_env(date: str | None = None) -> dict[str, str]:
    """git 提交环境：固定身份；date 控制提交时间（TTL/final 漂移测试用）。"""
    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME="test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    if date:
        env["GIT_AUTHOR_DATE"] = date
        env["GIT_COMMITTER_DATE"] = date
    return env


def run_git(root: Path, *args: str, date: str | None = None) -> subprocess.CompletedProcess:
    """在隔离仓跑 git（quotepath 关闭防中文转义）。"""
    return subprocess.run(
        ["git", "-c", "core.quotepath=off", *args],
        cwd=str(root), capture_output=True, text=True, encoding="utf-8",
        errors="replace", env=git_env(date), check=False, timeout=60,
    )


def make_repo(tmp_path: Path, name: str = "repo") -> Path:
    """构造独立临时 git 仓（测试隔离：不碰宿主仓跟踪面）。"""
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    assert run_git(root, "init", "-q").returncode == 0
    assert run_git(root, "config", "user.email", "test@example.com").returncode == 0
    assert run_git(root, "config", "user.name", "test").returncode == 0
    return root


def commit(root: Path, message: str, date: str | None = None, no_verify: bool = False) -> None:
    """隔离仓全量提交（测试内断言成功，失败即测试错误）。

    no_verify=True 模拟「装 hook 前的历史提交」——供 upgrade 语义测试制造
    文档已变、索引未跟的真实老项目状态。"""
    assert run_git(root, "add", "-A").returncode == 0
    args = ["commit", "-q"]
    if no_verify:
        args.append("--no-verify")
    args += ["-m", message]
    proc = run_git(root, *args, date=date)
    assert proc.returncode == 0, proc.stderr


def run_py(script: str, *args: str, cwd: Path, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """裸进程跑包内检查器：cwd=隔离仓，脚本经绝对路径定位包，不依赖宿主环境。"""
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(CHECKERS_DIR / script), *args],
        cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
        errors="replace", env=env, check=False, timeout=120,
    )


def run_init(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    """裸进程跑 init.py（三模式入口的被测形态）。"""
    return subprocess.run(
        [sys.executable, str(PACKAGE_ROOT / "init.py"), *args],
        cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
        errors="replace", check=False, timeout=120,
    )


@pytest.fixture()
def repo_new(tmp_path):
    """--new --type coding 播种并已提交的全新项目仓（干净骨架基线全 0）。"""
    root = make_repo(tmp_path)
    proc = run_init("--new", "--type", "coding", cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    commit(root, "init: seed skeleton")
    return root


@pytest.fixture(scope="module")
def shell_repo(tmp_path_factory):
    """裸 shell 实跑仓（module 级共享）：播种 + 提交一次，供全检查器实跑。"""
    root = make_repo(tmp_path_factory.mktemp("shell"))
    proc = run_init("--new", "--type", "coding", cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    commit(root, "seed")
    return root


def run_seed_checker(root: Path, script: str, *args: str) -> subprocess.CompletedProcess:
    """跑项目内已播种的检查器副本（<root>/scripts/<script>）——验证播种后项目
    凭自己的副本即可运转（AC-10「新项目可播」的执行面）。"""
    return subprocess.run(
        [sys.executable, str(root / "scripts" / script), *args],
        cwd=str(root), capture_output=True, text=True, encoding="utf-8",
        errors="replace", check=False, timeout=120,
    )
