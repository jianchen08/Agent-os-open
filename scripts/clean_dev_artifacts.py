"""开发产物清理脚本：dry-run 出清单 → 人工核 → --execute 落刀。

扫描区（磁盘面，mtime 为年龄真值）：
- tmp/      保鲜 7 天（--tmp-days 覆盖）
- logs/     保鲜 14 天（--logs-days 覆盖）
- docs/working 顶层散落非 md 产物 90 天；git tracked 文件一律跳过（归 CI 面管）
- private/  域内 .task_runtime/cache 缓存树整树清（其余不动）
- 根级      .bak / .backup / {{...}} 字面名兜底

默认 dry-run（只打印 DELETE/KEEP 清单不动文件）；--execute 才真删。
规则单源 scripts/dev_artifacts_rules.py。

用法：
    python scripts/clean_dev_artifacts.py                 # dry-run
    python scripts/clean_dev_artifacts.py --execute       # 实删
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dev_artifacts_rules import EXPIRE, JUNK, classify_disk, is_private_cache_dir

_SCAN_TOPS = ("tmp", "logs", "docs/working")


def _human(n: float) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}TB"


def tracked_set(root: Path) -> set[str]:
    """git tracked 相对路径集合；非 git 目录（临时工作区）返回空集。"""
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return set()
    return {f for f in proc.stdout.decode("utf-8").split("\0") if f}


def _dir_size(path: Path) -> tuple[int, int]:
    total, count = 0, 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.lstat().st_size
                count += 1
            except OSError:
                continue
    return total, count


def scan(root: Path, tracked: set[str], tmp_days: int, logs_days: int) -> tuple[list[tuple[str, int]], list[str]]:
    """扫描四区 → (DELETE[(相对路径, 字节数)], KEEP[相对路径])。

    private cache 目录命中即整目录入 DELETE 并剪枝（不下钻逐文件）。
    """
    delete: list[tuple[str, int]] = []
    keep: list[str] = []
    now = time.time()

    def rel_of(p: Path) -> str:
        return p.relative_to(root).as_posix()

    for top in _SCAN_TOPS:
        base = root / top
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base, topdown=True):
            here = Path(dirpath)
            rel_here = rel_of(here)
            # private cache 目录整树入 DELETE，剪枝不下钻
            hit_cache = None
            for d in dirnames:
                drel = f"{rel_here}/{d}"
                if is_private_cache_dir(drel):
                    hit_cache = d
                    break
            if hit_cache is not None:
                cache_dir = here / hit_cache
                size, _count = _dir_size(cache_dir)
                delete.append((rel_of(cache_dir), size))
                dirnames.remove(hit_cache)
                filenames.clear()
                continue
            for f in filenames:
                fp = here / f
                rel = rel_of(fp)
                if rel in tracked:
                    keep.append(rel)  # tracked 归 CI 面管，清理脚本不碰
                    continue
                try:
                    age = (now - fp.lstat().st_mtime) / 86400.0
                    size = fp.lstat().st_size
                except OSError:
                    continue
                verdict = classify_disk(rel, age, tmp_days=tmp_days, logs_days=logs_days)
                if verdict in (JUNK, EXPIRE):
                    delete.append((rel, int(size)))
                else:
                    keep.append(rel)

    # 根级散垃圾（maxdepth=1，只挑 junk 名）
    for p in root.iterdir():
        if p.is_file():
            rel = rel_of(p)
            if classify_disk(rel, 0.0) == JUNK:
                try:
                    delete.append((rel, p.lstat().st_size))
                except OSError:
                    continue
    delete.sort(key=lambda x: -x[1])
    return delete, keep


def _remove(root: Path, rel: str) -> bool:
    p = root / rel
    try:
        if p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink()
            # 收尾清空父目录（到区根为止，不碰区根本身）
            zone_roots = {root / t for t in _SCAN_TOPS}
            parent = p.parent
            while parent != root and parent not in zone_roots:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
        return True
    except OSError as exc:
        print(f"  删除失败 {rel}: {exc}", file=sys.stderr)
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="开发产物清理（默认 dry-run）")
    parser.add_argument("--root", default=".", help="目标根（默认当前目录）")
    parser.add_argument("--execute", action="store_true", help="真删（缺省 dry-run）")
    parser.add_argument("--tmp-days", type=int, default=7, help="tmp/ 保鲜天数（默认 7）")
    parser.add_argument("--logs-days", type=int, default=14, help="logs/ 保鲜天数（默认 14）")
    args = parser.parse_args()
    root = Path(args.root).resolve()

    tracked = tracked_set(root)
    delete, keep = scan(root, tracked, args.tmp_days, args.logs_days)
    total_bytes = sum(size for _, size in delete)

    mode = "EXECUTE" if args.execute else "DRY-RUN"
    print(f"== 开发产物清理 [{mode}] root={root} ==")
    print(f"DELETE {len(delete)} 项 / {keep.__len__()} KEEP（含 tracked 跳过）/ 释放 {_human(total_bytes)}")
    print("-- DELETE --")
    for rel, size in delete:
        print(f"  {_human(size):>10s}  {rel}")
    print("-- KEEP --")
    print(f"  {len(keep)} 项保留（md 报告/保鲜期内/tracked/子目录现场，不逐项列出）")

    if not args.execute:
        print("dry-run 结束：以上为将删清单，确认后加 --execute 执行")
        return 0

    removed, failed = 0, 0
    for rel, _size in delete:
        if _remove(root, rel):
            removed += 1
        else:
            failed += 1
    print(f"execute 完成：删除 {removed} 项，失败 {failed} 项，释放约 {_human(total_bytes)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
