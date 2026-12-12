#!/usr/bin/env python3
"""sdk-lint 执行壳：提交通道只判暂存面，CI / 手动 / 全量档跑原命令。

ADR 2026-12-10-commit-channel-staged-scope（用户裁定 2026-12-10：提交时只跑与本次
提交相关的检查，不扫整个目录）——原命令 ``ruff check .``（cwd=plugins/sdk）整面扫
工作区：别人的在途 SDK 改动会把本次提交拦下。

- 提交通道（检查集旋钮 ``AGENTOS_GATE_CHECK_SET_FILE`` 在位）：只查检查集内、
  ``plugins/sdk/`` 下、在索引面上的 Python 文件，内容取暂存 blob（ruff_commit_face
  单源）；任一违规即红，判不了（检查集不可读 / 配置没被发现 / 索引内容读不到）同样红。
- 全量档（旋钮不在位）：原命令原样，行为不变。

两档同一套 ruff 配置发现：逐文件按路径向上找最近的 pyproject.toml → SDK 自己的
``[tool.ruff]``（line-length / 规则集 / per-file-ignores），与 cwd=plugins/sdk 下的
``ruff check .`` 同配置。ruff 可执行文件缺失 = 环境错 2（run_gates 记 skipped，与原
命令口径一致）。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gate_neighborhood as gn  # noqa: E402 —— 检查集读取（提交通道子集模式的唯一契约）
import ruff_commit_face as rcf  # noqa: E402 —— 暂存面逐文件扫描与 ruff 解析单源

ROOT = Path(__file__).resolve().parent.parent
SDK_REL = "plugins/sdk"
SCOPE = "plugins/sdk/"


def run_full() -> int:
    """全量档：原命令 ``ruff check .``（cwd=plugins/sdk）。"""
    exe = rcf.resolve_ruff()
    return subprocess.run([*exe, "check", "."], cwd=str(ROOT / SDK_REL), check=False).returncode


def run_staged() -> int:
    """提交通道：检查集内 SDK Python 文件逐个按暂存内容过 ruff；判不了即红。"""
    body, total = rcf.measure([SCOPE])
    sys.stdout.write(body)
    if total is None:
        return 1
    if total:
        sys.stdout.write(f"sdk-lint: 暂存面 {total} 处 ruff 违规（plugins/sdk）\n")
        return 1
    return 0


def main() -> int:
    try:
        check_set = gn.load_check_set()
    except gn.CheckSetError as exc:
        print(f"sdk-lint: {exc}", file=sys.stderr)
        return 1
    try:
        rcf.resolve_ruff()
    except rcf.RuffUnavailable as exc:
        sys.stdout.write(f"sdk-lint: 环境缺失：{exc}\n")
        return 2
    if (failure := rcf.verify_environment()) is not None:  # ruff 在位时只剩配置发现校验
        sys.stdout.write(f"sdk-lint: {failure}\n")
        return 1
    if check_set is None:
        return run_full()
    return run_staged()


if __name__ == "__main__":
    sys.exit(main())
