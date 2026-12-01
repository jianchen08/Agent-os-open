# @feature: FP-0.2.一 | @ci: python-coverage
"""shell_route pipefail 包装的 SIGPIPE 流控豁免契约（2026-11-22 装机实证回归）。

背景实证（装机 kernel.log 2026-11-22，4+ 次）：复合命令经 ``set -o pipefail``
包装后，``grep ... | head -50`` 这类流控写法——上游被下游 head 正常关闭 →
SIGPIPE → 退出码 141——被整条判为失败，产生失败信封并喂养「工具连续失败」
熔断。pipefail 冒泡真失败是对的，但 SIGPIPE 是管道流控语义，不是失败。

契约三条：
1. 包装结构：pipefail + EXIT trap 前缀装配，命令本体原样置后（heredoc 收尾
   的复合命令，追加式后缀会被吞进定界行——前缀装配天然规避）；
2. 真实 bash 语义：``yes | head`` 流控管道退出 0；真失败（子 shell exit 5）
   经 pipefail 原样保留 5；
3. 简单命令不包装（既有 is_compound_command 门控不变）。

测试桩纪律：契约 2 用真实 bash 子进程（关键路径真实依赖），无 bash 环境跳过。
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from agentos_plugin_sdk.process_runtime.shell_route import (
    is_compound_command,
    pipefail_effective_cmd,
)

pytestmark = pytest.mark.unit

_BASH = shutil.which("bash")
_requires_bash = pytest.mark.skipif(_BASH is None, reason="无 bash 可执行（真实依赖缺失）")


# ─────────────────────── 契约 1：包装结构 ───────────────────────


def test_wrapper_keeps_command_body_intact_and_prefixes_trap() -> None:
    """命令本体原样置后，pipefail 与 EXIT trap 只出现在前缀。"""
    cmd = "grep -n 'CREATE TABLE' schema.rs | head -50"
    effective = pipefail_effective_cmd(cmd)
    assert effective.startswith("set -o pipefail; ")
    assert effective.endswith(cmd)  # 本体置后：heredoc 收尾安全的前提
    assert "trap" in effective and "EXIT" in effective
    assert "141" in effective  # SIGPIPE 豁免码在位


def test_simple_command_gate_unchanged() -> None:
    """既有门控回归：无管道/复合操作符的命令不进包装（语义归 spawn 侧）。"""
    assert not is_compound_command("echo hello")
    assert is_compound_command("grep a file | head -1")


# ─────────────────────── 契约 2：真实 bash 语义 ───────────────────────


def _run_bash(command: str) -> subprocess.CompletedProcess[str]:
    assert _BASH is not None  # skipif 已保证
    return subprocess.run(  # noqa: S603 — 固定 bash 路径，命令为本仓自产包装串
        [_BASH, "-c", command],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@_requires_bash
def test_sigpipe_flow_control_pipeline_exits_zero() -> None:
    """流控管道（yes 被 head 正常关闭）经包装退出 0——2026-11-22 误报根修。"""
    proc = _run_bash(pipefail_effective_cmd("yes | head -c 4"))
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert proc.stdout == "y\ny\n"  # yes 输出 "y\n" 流，4 字节即两行


@_requires_bash
def test_genuine_pipeline_failure_exit_code_preserved() -> None:
    """pipefail 的本义不丢：子 shell 真失败（exit 5）原样冒泡为退出码 5。"""
    proc = _run_bash(pipefail_effective_cmd("( exit 5 ) | cat"))
    assert proc.returncode == 5


@_requires_bash
def test_heredoc_ending_compound_command_still_works() -> None:
    """heredoc 收尾的复合命令：前缀装配不污染定界行（追加式后缀会打断 heredoc）。"""
    cmd = "cat <<'EOF'\nhi\nEOF"
    proc = _run_bash(pipefail_effective_cmd(cmd))
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    assert proc.stdout == "hi\n"
