#!/usr/bin/env python3
"""hindsight-api 上游最小入口 patch 的幂等应用器（WP-K / FP-EMB）。

为什么不用 ``patch -p1``：插件辅助 venv 供给链（装机 electron 语境）无 patch.exe
依赖可假设；本脚本以纯标准库实现统一 diff 的最小应用（上下文精确匹配 + 有界
漂移搜索），幂等——已应用的树直接跳过（所有 hunk 的旧侧块不在位而新侧块都在
位即判已应用；新文件在位即跳过）。

用法（供给流在 ``uv pip install -r requirements.txt`` 之后调用）::

    python apply_upstream_patch.py --site-packages <site-packages 目录>
    python apply_upstream_patch.py --aux-venv-root <venv 根>   # 自动找 site-packages

配对文件：同目录 ``hindsight_api_on_demand.patch``（审查/手工应用两用；升版随行）。
应用对象：hindsight-api-slim==0.9.1（requirements.txt 锁版本；升版时 patch 与本
脚本随行维护——FP-EMB design.md §五）。上下文不匹配即拒绝写入（升版错位不盲写）。
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

PATCH_NAME = "hindsight_api_on_demand.patch"
# 漂移搜索窗（行）：hunk 头的行号在本 patch 的应用对象上恒精确，搜索窗只为防御
# 上游微调版的无关增删行。
_FUZZ_LINES = 30


@dataclass
class Hunk:
    src_start: int
    old_block: list[str]  # 旧侧块（上下文 + 删除，保序）
    new_block: list[str]  # 新侧块（上下文 + 新增，保序）——应用时整体替换 old_block


@dataclass
class FileDiff:
    rel_path: str
    is_new: bool
    hunks: list[Hunk] = field(default_factory=list)


def parse_patch(text: str) -> list[FileDiff]:
    """解析统一 diff（本 patch 只含「本仓生成」的规整形态）。"""
    diffs: list[FileDiff] = []
    current: FileDiff | None = None
    hunk: Hunk | None = None
    for line in text.splitlines(keepends=True):
        if line.startswith("diff --git"):
            m = re.search(r"a/(\S+) b/(\S+)$", line.rstrip("\n"))
            assert m, f"unparsable diff --git line: {line!r}"
            rel = m.group(2).removeprefix("hindsight_api/")
            current = FileDiff(rel_path=rel, is_new=False)
            diffs.append(current)
            hunk = None
            continue
        if line.startswith("--- "):
            if current is not None:
                current.is_new = line.rstrip("\n") == "--- /dev/null"
            continue
        if line.startswith(("+++ ", "index ", "new file mode", "old file mode", "similarity ")):
            continue
        if line.startswith("@@"):
            m = re.match(r"@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@", line)
            assert m, f"unparsable hunk header: {line!r}"
            hunk = Hunk(src_start=int(m.group(1)), old_block=[], new_block=[])
            assert current is not None
            current.hunks.append(hunk)
            continue
        if hunk is None or current is None:
            continue
        if line.startswith("+"):
            hunk.new_block.append(line[1:])
        elif line.startswith("-"):
            hunk.old_block.append(line[1:])
        elif line[:1] == " ":
            body = line[1:]
            hunk.old_block.append(body)
            hunk.new_block.append(body)
        # 其余（空行形态的上下文、\ No newline 等）忽略——本 patch 上下文行恒带前导空格
    return diffs


def _find_block(lines: list[str], block: list[str], prefer: int) -> int:
    """在 lines 中找 block（逐行相等）的位置；prefer 附近优先，找不到返回 -1。"""
    if not block:
        return prefer
    n, m = len(lines), len(block)
    for radius in range(_FUZZ_LINES + 1):
        for delta in (0, radius, -radius):
            start = prefer + delta
            if 0 <= start <= n - m and lines[start : start + m] == block:
                return start
    return -1


def _contains_block(lines: list[str], block: list[str]) -> bool:
    if not block:
        return False
    m = len(block)
    return any(lines[i : i + m] == block for i in range(len(lines) - m + 1))


def apply_to_tree(site_packages: Path, patch_path: Path) -> dict[str, str]:
    """把 patch 应用到 site-packages/hindsight_api；返回逐文件状态。

    状态：applied（本次应用）/ already（先前已应用，跳过）/ error（逐文件失败，
    不中断其他文件，最终 exit 1）。
    """
    text = patch_path.read_text(encoding="utf-8")
    base = site_packages / "hindsight_api"
    report: dict[str, str] = {}
    for fd in parse_patch(text):
        target = base / fd.rel_path
        try:
            if fd.is_new:
                if target.is_file():
                    report[fd.rel_path] = "already"
                    continue
                new_content = "".join(fd.hunks[0].new_block) if fd.hunks else ""
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(new_content, encoding="utf-8", newline="")
                report[fd.rel_path] = "applied"
                continue
            if not target.is_file():
                report[fd.rel_path] = "error: 目标文件缺失（上游版本不匹配？）"
                continue
            lines = target.read_text(encoding="utf-8").splitlines(keepends=True)
            # 幂等判定：所有 hunk 的旧侧块都不在位而新侧块都在位 = 已应用。
            old_all_missing = all(_find_block(lines, hk.old_block, hk.src_start - 1) == -1 for hk in fd.hunks)
            new_all_present = all(_contains_block(lines, hk.new_block) for hk in fd.hunks)
            if old_all_missing and new_all_present:
                report[fd.rel_path] = "already"
                continue
            # 逐 hunk 倒序应用（行号不因前面的插入漂移）
            for hk in sorted(fd.hunks, key=lambda h: h.src_start, reverse=True):
                pos = _find_block(lines, hk.old_block, hk.src_start - 1)
                if pos == -1:
                    raise RuntimeError(
                        f"hunk @{hk.src_start} 上下文不匹配——上游版本与本 patch 不符，升版需随行维护（拒绝盲写）"
                    )
                lines[pos : pos + len(hk.old_block)] = hk.new_block
            target.write_text("".join(lines), encoding="utf-8", newline="")
            report[fd.rel_path] = "applied"
        except RuntimeError as exc:
            report[fd.rel_path] = f"error: {exc}"
    return report


def _find_site_packages(aux_venv_root: Path) -> Path:
    for rel in ("Lib/site-packages", "lib/python3.12/site-packages"):
        candidate = aux_venv_root / rel
        if candidate.is_dir():
            return candidate
    raise SystemExit(f"site-packages not found under {aux_venv_root}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="apply the WP-K upstream entry patch to hindsight_api")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--site-packages", type=Path)
    group.add_argument("--aux-venv-root", type=Path)
    parser.add_argument("--patch", type=Path, default=Path(__file__).resolve().parent / PATCH_NAME)
    args = parser.parse_args(argv)
    site_packages = args.site_packages or _find_site_packages(args.aux_venv_root)
    report = apply_to_tree(site_packages, args.patch)
    for rel, status in report.items():
        print(f"[apply_upstream_patch] {rel}: {status}")
    if any(status.startswith("error") for status in report.values()):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
