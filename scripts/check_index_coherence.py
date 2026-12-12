#!/usr/bin/env python3
"""索引一致性闸（多会话共用工作树）：可证明过期 / 脏的暂存条目拒绝提交。

设计真值：ADR 2026-12-11-index-coherence-commit-gate。

多个会话共用一个工作树和一个索引时，暂存区会混进别的会话的在途条目。其中一类从
索引状态本身就能证明是脏的——**索引与工作树的存在性互相矛盾**（2026-12-10 实录：
刚落库 4 分钟的交付说明被并行线暂存为删除，文件在盘、在 HEAD，混在另一条线的正当
暂存件里；整索引提交一旦带上它，就撤销了别的会话刚落下的文件）。本闸只拦这两类：

- **过期删除**：暂存为删除，文件却在盘上——提交 = 删掉一个还在用的文件。
  ``git rm --cached`` 的正当用途（文件已被 ignore 规则覆盖）不算；
- **幽灵条目**：暂存为新增 / 修改，文件却不在盘上——提交 = 入库一个已不在盘上的
  快照，之后的会话会把它当成待删文件，来回拉锯。

只判存在性、不判内容的理由：暂存内容与盘上内容不同是正常状态（分块暂存、暂存后
继续改），证明不了是脏的。带路径提交（``git commit -- <路径>``）的提交面 = HEAD +
点名路径的盘上内容，构造上不会出现矛盾；本闸读的是钩子拿到的提交面索引
（``GIT_INDEX_FILE``），别的会话留在真实索引里的过期条目不会被误伤。

退出码：0 = 放行；1 = 存在矛盾条目；2 = 环境不可判。
绕过：`git commit --no-verify`（真例外专用，绕过即自留无证记录）。

用法：
    python scripts/check_index_coherence.py [--repo <仓库根>]
"""

from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: 判词后的处置提示（三种输出面共用一份）。
REMEDY = "处置：git restore --staged <路径> 清掉过期条目后按需重新暂存；真例外走 --no-verify 自留无证记录"


def _git(*args: str, repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", check=False
    )


def staged_status(repo: Path) -> list[tuple[str, str]]:
    """暂存面相对 HEAD 的差异 [(状态字母, 路径)]；重命名拆成删除 + 新增。"""
    proc = _git("diff", "--cached", "--name-status", "--no-renames", "-z", repo=repo)
    if proc.returncode != 0:
        raise RuntimeError(f"git diff --cached 失败：{proc.stderr.strip()}")
    fields = proc.stdout.split("\0")
    return [(status, path) for status, path in zip(fields[0::2], fields[1::2], strict=False) if path]


def _ignored(repo: Path, path: str) -> bool:
    """路径是否被 ignore 规则覆盖（``git check-ignore`` 退出 0 = 命中）。"""
    return _git("check-ignore", "-q", "--", path, repo=repo).returncode == 0


def incoherent_entries(repo: Path) -> list[str]:
    """暂存面与工作树的存在性矛盾清单（空 = 一致）；每条带路径与判词。"""
    out: list[str] = []
    for status, path in staged_status(repo):
        on_disk = os.path.lexists(repo / path)
        if status == "D":
            if on_disk and not _ignored(repo, path):
                out.append(f"{path}（暂存为删除，文件却在盘上——过期删除条目）")
        elif not on_disk:
            kind = "新增" if status == "A" else "修改"
            out.append(f"{path}（暂存为{kind}，文件却不在盘上——幽灵条目）")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="索引一致性闸（多会话共用工作树：过期 / 脏暂存条目拒绝提交）")
    parser.add_argument("--repo", help="仓库根（缺省脚本所在仓）")
    ns = parser.parse_args(argv)
    repo = Path(ns.repo).resolve() if ns.repo else ROOT

    try:
        entries = incoherent_entries(repo)
    except RuntimeError as exc:
        print(f"index-coherence: FAIL 环境不可判：{exc}")
        return 2
    if entries:
        print(f"index-coherence: ❌ 暂存区有 {len(entries)} 个与工作树矛盾的条目（爆红）：")
        for entry in entries:
            print(f"  - {entry}")
        print(f"index-coherence: {REMEDY}")
        return 1
    print("index-coherence: 暂存区与工作树一致（通过）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
