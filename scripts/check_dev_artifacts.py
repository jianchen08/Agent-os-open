"""开发产物 CI 门禁：docs/working tracked 面违例扫描（非零退出）。

执法域 = git tracked 的 docs/working 文件（CI 干净检出可判定，untracked 面
归 scripts/clean_dev_artifacts.py 磁盘清理管）：
- JUNK：.bak 变体 / {{task_id}} 字面名兜底 / .backup —— 立即清
- EXPIRE：顶层散落非 md 产物 git 最后触碰 > 90 天 —— 归档到 docs/working/archive/

年龄真值 = git 最后触碰时间（core.quotepath=false 内联，CJK 文件名免转义，
与 check_gate_protected 的 -z 口径同动机）。

用法：
    python scripts/check_dev_artifacts.py             # 真仓执法（CI/本地）
    python scripts/check_dev_artifacts.py --root <repo>
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dev_artifacts_rules import EXPIRE, JUNK, KEEP, classify_tracked

_LABEL = {JUNK: "JUNK(立即清)", EXPIRE: "EXPIRE(归档/删)", KEEP: "KEEP"}


def tracked_working_files(root: Path) -> list[str]:
    """docs/working 下全部 tracked 相对路径（-z 免 CJK 转义）。"""
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "docs/working"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        print(
            f"dev-artifacts: git ls-files 失败: {proc.stderr.decode(errors='replace')}",
            file=sys.stderr,
        )
        raise SystemExit(1)
    return [f for f in proc.stdout.decode("utf-8").split("\0") if f]


def last_touch_days(root: Path) -> dict[str, float]:
    """docs/working 各 tracked 文件的最后触碰距今天数。

    git log 逆序流（最新 commit 在前）+ first-wins = 最新触碰；
    文件名不经 quotepath 转义（内联 -c，不污染全局配置）。
    """
    proc = subprocess.run(
        [
            "git",
            "-c",
            "core.quotepath=false",
            "-C",
            str(root),
            "log",
            "--pretty=tformat:%ct",
            "--name-only",
            "--",
            "docs/working",
        ],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        print(
            f"dev-artifacts: git log 失败: {proc.stderr.decode(errors='replace')}",
            file=sys.stderr,
        )
        raise SystemExit(1)
    now = time.time()
    out: dict[str, float] = {}
    ts: int | None = None
    for raw in proc.stdout.decode("utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.isdigit():
            ts = int(line)  # 每个数字行 = 新 commit 时间戳（最新在前）
            continue
        if ts is not None and line not in out:
            out[line] = (now - ts) / 86400.0
    return out


def collect_violations(root: Path) -> tuple[list[tuple[str, str, float]], int]:
    """返回 (违例清单[路径, 类别, 天数], 扫描总数)。"""
    ages = last_touch_days(root)
    violations: list[tuple[str, str, float]] = []
    for rel in tracked_working_files(root):
        age = ages.get(rel)
        if age is None:
            continue  # 暂存未提交窗口等索引缺失——不误报
        verdict = classify_tracked(rel, age)
        if verdict in (JUNK, EXPIRE):
            violations.append((rel, verdict, age))
    return violations, len(ages)


def main() -> int:
    parser = argparse.ArgumentParser(description="开发产物 CI 门禁（docs/working tracked 面）")
    parser.add_argument("--root", default=".", help="仓库根（默认当前目录）")
    args = parser.parse_args()
    root = Path(args.root).resolve()

    violations, scanned = collect_violations(root)
    violations.sort(key=lambda v: (-v[2], v[0]))
    print(f"== dev-artifacts 门禁：扫描 docs/working tracked {scanned} 项 ==")
    if not violations:
        print("PASS：无 .bak/字面名兜底/超期顶层散落产物")
        return 0
    junk = sum(1 for _, v, _ in violations if v == JUNK)
    expire = len(violations) - junk
    print(f"FAIL：{len(violations)} 项违例（JUNK {junk} / EXPIRE {expire}）")
    for rel, verdict, age in violations:
        print(f"  [{_LABEL[verdict]:>12s}] {age:7.1f}天  {rel}")
    print("处置：JUNK 直接 git rm；EXPIRE 归档到 docs/working/archive/ 或 git rm")
    print("规则真值：docs/working/开发产物治理规则.md")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
