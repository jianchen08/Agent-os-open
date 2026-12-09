# @feature: FP-DOCS 文档体系 | @ci: python-coverage
"""Lint 车道入包自带测试（审查改进建议 #3）：ruff 默认规则与 mypy 恒零。

经 ``python -m`` 调用；工具缺席用 ``--version`` 探测性预检（不存在的模块
退出码非 0 且无版本输出，与「检查发现违例」不可混淆——S3 回归）。
ruff 用 ``--isolated`` 隔离宿主配置（包自带车道在任何宿主项目里结果确定）。
工具缺席自动跳过（裸环境不强求开发工具）；裸环境的零依赖面由
test_zero_dependency 的 import 图审计承载。"""

from __future__ import annotations

import subprocess
import sys

import pytest

from conftest import PACKAGE_ROOT


def _run_tool(module: str, *args: str, timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", module, *args],
        cwd=str(PACKAGE_ROOT), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )


def _tool_available(module: str) -> bool:
    """探测性预检：``python -m <mod> --version`` 成功才算可用。"""
    proc = _run_tool(module, "--version", timeout=60)
    return proc.returncode == 0


def test_ruff_default_rules_zero():
    """ruff 默认规则集（E4/E7/E9/F，error 级执法口径）恒零——未用导入等硬阻断。"""
    if not _tool_available("ruff"):
        pytest.skip("ruff 不可用（裸环境跳过）")
    proc = _run_tool("ruff", "check", "--isolated", ".")
    assert proc.returncode == 0, f"ruff 发现违例：\n{proc.stdout}{proc.stderr}"


def test_mypy_zero_errors():
    """mypy 恒零（init.py + checkers/）——审查 Must Fix #4（窄化失效类）回归闸。"""
    if not _tool_available("mypy"):
        pytest.skip("mypy 不可用（裸环境跳过）")
    proc = _run_tool("mypy", "init.py", "checkers/")
    assert proc.returncode == 0, f"mypy 发现类型错误：\n{proc.stdout}{proc.stderr}"
