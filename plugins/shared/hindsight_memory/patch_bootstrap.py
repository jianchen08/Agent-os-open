"""上游最小入口 patch 的启动前自愈（FP-EMB 向量模型按需化）。

背景：预烤 aux venv（随包分发/用户空间镜像）不经过「重建 venv」的供给流，
`patches/apply_upstream_patch.py` 的卫生步不会执行；上游按 eager 语义运行，
按需化静默退化（装机 2026-12-12 实证：管理端点 404、bge-m3 开机加载 2 GB）。
本模块把 patch 应用从「供给流卫生步」扩展为**每次 spawn 前幂等检查**：
已应用（config.py 含标记）直接跳；未应用就地应用；失败只降级不阻断启动。

纯标准库、零 AgentOS 依赖；子进程入口可注入（测试不 spawn 外部进程）。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

#: 上游 patch 新增的配置键；它出现在 config.py 即判 patch 已应用。
PATCH_MARKER = "HINDSIGHT_API_EMBEDDINGS_LAZY_LOAD"

#: 子进程执行器签名（subprocess.run 子集）；测试注入假实现。
Runner = Callable[..., subprocess.CompletedProcess[str]]


def venv_root_of(python_path: str) -> str:
    """由 venv 解释器路径还原 venv 根（Windows Scripts/、POSIX bin/ 同一深度）。"""
    return str(Path(python_path).resolve().parent.parent)


def site_packages_dir(venv_root: str) -> str | None:
    """按平台布局找 site-packages；找不到返回 None。"""
    for rel in ("Lib/site-packages", "lib/python3.12/site-packages"):
        candidate = os.path.join(venv_root, *rel.split("/"))
        if os.path.isdir(candidate):
            return candidate
    return None


def is_patch_applied(venv_root: str) -> bool:
    """上游 config.py 是否已含按需化标记（文件缺失/不可读按未应用处理）。"""
    site_packages = site_packages_dir(venv_root)
    if site_packages is None:
        return False
    config_path = os.path.join(site_packages, "hindsight_api", "config.py")
    try:
        with open(config_path, encoding="utf-8", errors="replace") as fh:
            return PATCH_MARKER in fh.read()
    except OSError:
        return False


def ensure_upstream_patch(
    venv_root: str,
    applier_path: str,
    *,
    timeout_s: float = 30.0,
    runner: Runner = subprocess.run,
) -> tuple[bool, str]:
    """幂等确保 patch 已应用；返回 (成功, 说明)。

    已应用 → (True, "already applied")；未应用 → 调 applier（纯文件编辑，
    毫秒级）；失败返回 (False, 末段输出)，调用方按降级处理（eager 语义）。
    """
    if is_patch_applied(venv_root):
        return True, "already applied"
    if not os.path.isfile(applier_path):
        return False, f"patch applier 缺失: {applier_path}"
    try:
        proc = runner(
            [sys.executable, applier_path, "--aux-venv-root", venv_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if proc.returncode == 0:
        detail = (proc.stdout or "").strip() or "applied"
        return True, detail[-500:]
    detail = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
    return False, detail[-800:]


def ensure_upstream_patch_for(
    venv_python: str,
    plugin_dir: str,
    logger: logging.Logger,
    *,
    runner: Runner = subprocess.run,
) -> bool:
    """spawn 前入口：解析 venv 根 + applier 路径，结果写日志并返回是否就绪。

    只服务 ``_start_api_server`` 一行调用；失败不抛（调用方继续 eager 语义启动）。
    """
    ok, detail = ensure_upstream_patch(
        venv_root_of(venv_python),
        os.path.join(plugin_dir, "patches", "apply_upstream_patch.py"),
        runner=runner,
    )
    if ok:
        logger.info("[hindsight] 上游按需化 patch 就绪 | detail=%s", detail)
    else:
        logger.warning("[hindsight] 上游按需化 patch 应用失败（按现状 eager 语义运行） | detail=%s", detail)
    return ok
