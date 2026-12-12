# @feature: FP-0.2.二 内部模块统一 manifest 化 | @vision: V3 可观测 | @ci: python-coverage
"""OpenBLAS 线程预分配治理：numpy 首次导入前 ``OPENBLAS_NUM_THREADS`` 必须已定为 1。

行为契约（断输入→输出，不钉实现）：
- 经 llm 网关真实导入入口（``plugins/shared/llm/server.py``）完成导入后
  ``OPENBLAS_NUM_THREADS == "1"``，且 numpy 开始导入那一刻它已经是 "1"
  （修复点先于 numpy 导入）
- numpy 导入造成的私有提交增量远低于对照组（绕过入口直接 ``import numpy``）
- 用户已显式设置 ``OPENBLAS_NUM_THREADS`` 时不覆盖

量测全部在本测试自己拉起的独立子进程里做：子进程包住 ``__import__``，在 numpy
首次导入前后各取一次进程私有提交与线程数。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

_LLM_DIR = Path(__file__).resolve().parent
_ENTRY = _LLM_DIR / "server.py"
_ENV_KEY = "OPENBLAS_NUM_THREADS"
_MIB = 1024 * 1024
# AC-1：修复组 numpy 导入私有提交增量上限（MB）
_NUMPY_COMMIT_CEILING_MB = 50.0
# 对照组（绕过修复点）至少是修复组的倍数：4 核机器下 OpenBLAS 也起 3 个工作线程
# （3×32MB），修复组只剩 numpy 本体，两者不在一个量级
_CONTROL_DOMINANCE_FACTOR = 4.0
# 逻辑核低于此值的机器 OpenBLAS 工作线程少，提交浪费不显著，量级断言无区分度
_MIN_LOGICAL_CORES = 4

# 独立子进程：包住 __import__，在 numpy 首次导入前后取进程私有提交与线程数。
# mode=entry 经 llm 网关真实导入入口；mode=bare 绕过入口直接 import numpy（对照组）。
_CHILD = textwrap.dedent(
    r"""
    import builtins, json, os, sys
    import psutil

    mode, entry = sys.argv[1], sys.argv[2]
    proc = psutil.Process()
    state = {}
    real_import = builtins.__import__


    def snapshot():
        info = proc.memory_info()
        return {"private": getattr(info, "private", None), "threads": proc.num_threads()}


    def spy(name, globals=None, locals=None, fromlist=(), level=0):
        entering = name.split(".", 1)[0] == "numpy" and "numpy" not in sys.modules
        if entering:
            state["env_at_numpy"] = os.environ.get("OPENBLAS_NUM_THREADS")
            state["before"] = snapshot()
        try:
            return real_import(name, globals, locals, fromlist, level)
        finally:
            if entering and "numpy" in sys.modules:
                state["after"] = snapshot()


    builtins.__import__ = spy
    if mode == "entry":
        import importlib.util

        spec = importlib.util.spec_from_file_location("llm_service_entry_under_test", entry)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    else:
        import numpy  # noqa: F401

    before, after = state.get("before", {}), state.get("after", {})
    print(
        json.dumps(
            {
                "mode": mode,
                "numpy_imported": "numpy" in sys.modules,
                "env_at_numpy": state.get("env_at_numpy"),
                "env_final": os.environ.get("OPENBLAS_NUM_THREADS"),
                "private_before": before.get("private"),
                "private_after": after.get("private"),
                "threads_before": before.get("threads"),
                "threads_after": after.get("threads"),
            }
        )
    )
    """
)


def _spawn(workdir: Path, mode: str, env_value: str | None) -> dict[str, Any]:
    """在未预设（或显式预设）OPENBLAS_NUM_THREADS 的独立子进程里跑一次导入并取回量测。"""
    env = {key: value for key, value in os.environ.items() if key != _ENV_KEY}
    if env_value is not None:
        env[_ENV_KEY] = env_value
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD, mode, str(_ENTRY)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=workdir,
        check=False,
        timeout=300,
    )
    assert proc.returncode == 0, f"子进程导入失败（mode={mode}）:\n{proc.stderr[-2000:]}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def imports(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict[str, Any]]:
    """三组独立子进程的导入量测：入口(未预设) / 裸 import numpy(未预设) / 入口(预设 2)。"""
    workdir = tmp_path_factory.mktemp("openblas_import")
    return {
        "entry": _spawn(workdir, "entry", None),
        "bare": _spawn(workdir, "bare", None),
        "entry_preset": _spawn(workdir, "entry", "2"),
    }


def _numpy_commit_mb(result: dict[str, Any]) -> float:
    """numpy 首次导入的私有提交增量（MB）；本平台或本机不具备该口径时跳过。"""
    if result["private_before"] is None:
        pytest.skip("私有提交增量只在 Windows 可测（psutil pmem.private），本平台无此口径")
    cores = os.cpu_count() or 0
    if cores < _MIN_LOGICAL_CORES:
        pytest.skip(f"逻辑核 {cores} < {_MIN_LOGICAL_CORES}：OpenBLAS 工作线程少，提交浪费不显著，量级断言无区分度")
    assert result["numpy_imported"] is True, "必须真的导入 numpy 才有增量可量"
    return (result["private_after"] - result["private_before"]) / _MIB


def test_gateway_entry_sets_openblas_threads_before_numpy_import(imports: dict[str, dict[str, Any]]) -> None:
    """入口导入后 env 为 1，且 numpy 开始导入那一刻已经是 1（修复点先于 numpy 导入）。"""
    result = imports["entry"]
    assert result["numpy_imported"] is True, "入口必须真的走到 numpy，否则下面的断言是空绿"
    assert result["env_at_numpy"] == "1"
    assert result["env_final"] == "1"


def test_gateway_numpy_import_commit_stays_small(imports: dict[str, dict[str, Any]]) -> None:
    """AC-1②：经入口导入时，numpy 导入造成的私有提交增量低于上限。"""
    commit_mb = _numpy_commit_mb(imports["entry"])
    assert commit_mb < _NUMPY_COMMIT_CEILING_MB


def test_bare_numpy_import_control_commits_far_more(imports: dict[str, dict[str, Any]]) -> None:
    """AC-1③：对照组（绕过修复点直接 import numpy）的增量显著大于修复组。"""
    fixed_mb = _numpy_commit_mb(imports["entry"])
    control_mb = _numpy_commit_mb(imports["bare"])
    assert imports["bare"]["env_at_numpy"] is None, "对照组必须在 env 未设状态下导入 numpy"
    assert control_mb > fixed_mb * _CONTROL_DOMINANCE_FACTOR


def test_explicit_openblas_threads_setting_is_not_overridden(imports: dict[str, dict[str, Any]]) -> None:
    """用户显式设置 OPENBLAS_NUM_THREADS 时不覆盖（setdefault 语义）。"""
    result = imports["entry_preset"]
    assert result["numpy_imported"] is True
    assert result["env_at_numpy"] == "2"
    assert result["env_final"] == "2"
