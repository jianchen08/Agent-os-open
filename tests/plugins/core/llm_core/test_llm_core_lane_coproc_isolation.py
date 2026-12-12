# @feature: FP-T07 llm api | @ci: python-coverage
"""llm_core 基集文件与 llm 网关车道共跑的裸名隔离回归钉（子进程最小致毒对）。

病理（2026-12-11 插桩车道同形共跑实测，1 failed + 2 errors）：pytest 两段式
收集中 conftest 的 collect_file 逐出钩子全部先于任何测试模块导入发生，
llm 包测试模块级 import adapter 把 llm 版 adapter.py 缓存进 sys.modules
（模块 import 成功、名字绑定失败也缓存），llm_core 基集文件收集期装载
plugin.py 时 plugin.py:49 的 `from adapter import LLMResponse` 命中 llm 版
（批 4 后仅 llm_core 版定义 LLMResponse）→ ImportError；llm/test_server_gaps
调 enable_gateway_diagnostics（进程级单态、不走 monkeypatch、不还原）泄漏到
后续流式用例，DSH usage 帧（choices=[] 形态）进共享件 _log_chunk_flow_diag
的 getattr(chunk, "choices", [None])[0] → IndexError → status='error'。

每颗钉 = 一个子进程跑「最小致毒对」（llm 包文件在前、llm_core 文件在后，
同进程），断言 returncode 0——隔离缝回归（逐文件自持装载 + 诊断自持）被
拆掉时此钉当场红。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PYTHONPATH = os.pathsep.join([str(_REPO_ROOT / "plugins"), str(_REPO_ROOT / "plugins" / "sdk" / "src")])

# pytest 命令行路径（相对仓根，与插桩车道同形）
_PAIR_ADAPTER_CACHE = (
    "plugins/shared/llm/test_adapter_branches.py",
    "plugins/shared/llm_core/test_llm_core_model_binding.py",
    "plugins/shared/llm_core/test_llm_core_adapter_rewire.py",
)
_PAIR_GATEWAY_DIAG_LEAK = (
    "plugins/shared/llm/test_server_gaps.py",
    "plugins/shared/llm_core/test_llm_dsh_dialect.py::test_connectivity_smoke_through_adapter_face",
)


def _run_coproc(paths: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    """子进程跑最小致毒对（同进程共跑 = 车道真实形态）。"""
    env = dict(os.environ)
    env["PYTHONPATH"] = _PYTHONPATH
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["AGENTOS_SKIP_TEST_REPORT"] = "1"
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            *paths,
            "-q",
            "-p",
            "no:cacheprovider",
            "--continue-on-collection-errors",
        ],
        cwd=str(_REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )


def test_adapter_cache_poisoning_pair_collects_and_passes() -> None:
    """llm 版 adapter 缓存（test_adapter_branches 模块级 import）不得毒化
    llm_core 基集文件的收集期 plugin.py 装载（逐文件自持逐出缝）。"""
    proc = _run_coproc(_PAIR_ADAPTER_CACHE)
    assert proc.returncode == 0, f"共跑红（隔离缝回归）：\n{proc.stdout[-2000:]}\n{proc.stderr[-500:]}"


def test_gateway_diag_leak_poisoning_pair_passes() -> None:
    """网关诊断开关泄漏（test_server_gaps 的 enable 不还原）不得把后续
    llm_core 流式用例打进 error 信封（诊断自持 fixture 缝）。"""
    proc = _run_coproc(_PAIR_GATEWAY_DIAG_LEAK)
    assert proc.returncode == 0, f"共跑红（隔离缝回归）：\n{proc.stdout[-2000:]}\n{proc.stderr[-500:]}"
