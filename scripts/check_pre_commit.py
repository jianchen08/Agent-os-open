#!/usr/bin/env python3
"""pre-commit 提交通道（用户裁定 2026-10-30：所有提交都能触发 CI；执行面按
ADR 2026-11-25-precommit-incremental-neighborhood 改为「提交时增量、CI 全量」）。

原则「CI 跟随执行空间」的提交面执法：每个 git commit 都触发与其改动车道对应的
本地检查——文档提交触发文档检查，kernel 提交触发 kernel 快检；构建产物 / 超限
大文件**爆红不让提交**（阻断式，非事后 CI 才发现）。分层（提交快、合并严）：

- 本钩子（pre-commit，阻断式）：产物红闸 + 索引一致性闸（每次提交必跑，只看暂存面）
  + 提交通道快检——**只检查检查集**：本次提交涉及的文件 ∪ 文档双链图 / 代码依赖图各扩 N 跳
  （双向，默认 1，``AGENTOS_GATE_HOPS`` / ``--hops`` 可配）；
- 必须全量件不占提交时间：索引新鲜度、全景图聚合、基线棘轮族、kernel-clippy、
  frontend-lint-type 由 CI 车道 + nightly 全量承载，一条不删；本地一键 ``--full``；
  frontend-lint 回归提交通道（快车道检查集零容忍，
  ADR 2026-11-30-frontend-lint-two-tier-fast-lane）；
- 打包链链首：run_gates --mode ci 全量（check_ci_gate --local）；
- 推远端：远端 Actions（push 触发，车道判定 changes job）。

为什么只查检查集：共享工作树里多个任务并行，全仓扫描会把别人的在途文件算进来——
他任务的草稿（frontmatter 非法字段、未标 @feature）就能阻断任何人的提交。

车道映射与分流真源 = :mod:`gate_neighborhood`（本文件只 re-export，保持既有接口）：
  docs 面(.md)                  → 提交通道 doc-paths / traceability-gate / doc-frontmatter
                                  （必须全量：doc-baseline-sync / graph-check / working-index-fresh）
  测试文件(tests/、test_*.py、*.test.ts) → traceability-gate
  kernel/                       → 提交通道 kernel-fmt（必须全量：kernel-clippy）
  plugins/shared/               → plugins-lint
  plugins/sdk/                  → sdk-lint
  scripts/                      → scripts-lint
  config/                       → config-static
  frontend/                     → frontend-lint（快车道：检查集零容忍）
                                  （必须全量：frontend-lint-type）

产物红闸单源 = check_no_build_artifacts（ADR 2026-10-29-build-artifact-
commit-guard 的 PATH_DENY_PATTERNS + MAX_TRACKED_BYTES），扫描对象从 HEAD
树换成**暂存区 blob**——入库前一刻拦，比 CI 事后发现早一步。

索引一致性闸单源 = check_index_coherence（ADR 2026-12-11-index-coherence-commit-gate）：
暂存条目与工作树的存在性矛盾（过期删除 / 幽灵条目）在入库前拦——多会话共用工作树时，
别的会话的脏条目会混进整索引提交。

退出码：0 = 放行；1 = 产物红闸、索引一致性闸或车道快检红；2 = 环境不可判。
绕过：`git commit --no-verify`（真例外专用，绕过即自留无证记录）。

用法：
    python scripts/check_pre_commit.py [--repo <仓库根>] [--dry-run] [--hops N]
    python scripts/check_pre_commit.py --full        # 本地跑完整车道（含必须全量件，不裁检查集）
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_scripts = str(ROOT / "scripts")
if _scripts not in sys.path:
    sys.path.insert(0, _scripts)

import check_index_coherence as coherence  # noqa: E402
import check_no_build_artifacts as guard  # noqa: E402
import gate_neighborhood as gn  # noqa: E402 —— 车道映射 / 检查集 / 分流真源（单一来源）

#: 车道 → 门禁 id（完整车道映射，含必须全量件）。re-export 保既有接口；真源在 gate_neighborhood。
LANE_GATES = gn.LANE_GATES
#: 必须全量车道（不占提交时间）：同 gate_neighborhood.FULL_ONLY_GATES。
FULL_ONLY_GATES = gn.FULL_ONLY_GATES

_DOC_SUFFIX = ".md"


def _git(*args: str, repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", check=False
    )


def staged_paths(repo: Path) -> list[str]:
    """暂存区文件清单（相对仓根，含新增/修改/删除；删除项 blob 为空）。"""
    proc = _git("diff", "--cached", "--name-only", "-z", repo=repo)
    if proc.returncode != 0:
        raise RuntimeError(f"git diff --cached 失败：{proc.stderr.strip()}")
    return [p for p in proc.stdout.split("\0") if p]


def staged_blob_size(repo: Path, path: str) -> int | None:
    """暂存 blob 字节数；路径在暂存区被删除（无 blob）返回 None。"""
    rev = _git("rev-parse", f":{path}", repo=repo)
    if rev.returncode != 0:
        return None  # 删除：暂存区无该 blob
    size = _git("cat-file", "-s", rev.stdout.strip(), repo=repo)
    if size.returncode != 0:
        return None
    return int(size.stdout.strip())


def classify_lanes(paths: list[str]) -> dict[str, tuple[str, ...]]:
    """按路径分车道 → 去重后的门禁 id 集（保序；完整车道映射，含必须全量件）。"""
    return gn.classify_lanes(paths)


def commit_lane_gates(paths: list[str]) -> tuple[str, ...]:
    """提交通道门禁 = 车道映射剔除必须全量件。"""
    return gn.commit_lane_gates(paths)


def check_staged_artifacts(repo: Path, paths: list[str]) -> list[str]:
    """产物红闸（暂存区面）：路径命中禁入清单或 blob 超限 → 返回红项列表。"""
    reds: list[str] = []
    for path in paths:
        denied = guard.match_denied(path)
        if denied:
            reds.append(f"{path}（产物路径命中禁入清单：{denied}）")
            continue
        size = staged_blob_size(repo, path)
        if size is not None and size > guard.MAX_TRACKED_BYTES:
            reds.append(
                f"{path}（暂存 blob {size / (1024 * 1024):.1f}MB > 硬限 "
                f"{guard.MAX_TRACKED_BYTES / (1024 * 1024):.0f}MB）"
            )
    return reds


def run_lane_gates(gate_ids: tuple[str, ...], repo: Path, check_set_file: Path | None = None) -> int:
    """跑车道快检（run_gates --filter，同一注册表单源）。

    ``check_set_file`` 非空 = 检查集子集模式：经环境变量下传给支持子集的检查器
    （run_gates 与子进程环境自动透传，零改动）；为空时显式清掉该旋钮——``--full``
    不得继承外界残留的子集设置。
    """
    if not gate_ids:
        return 0
    env = dict(os.environ)
    if check_set_file is not None:
        env[gn.CHECK_SET_ENV] = str(check_set_file)
    else:
        env.pop(gn.CHECK_SET_ENV, None)
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "run_gates.py"), "--filter", ",".join(gate_ids)],
        cwd=repo,
        env=env,
        check=False,
    )
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="pre-commit 提交通道（产物红闸 + 按检查集的增量快检）")
    parser.add_argument("--repo", help="仓库根（缺省脚本所在仓）")
    parser.add_argument("--dry-run", action="store_true", help="只打印将执行的检查，不实际执行")
    parser.add_argument(
        "--hops", type=int, default=None, help=f"检查集邻域扩展跳数（默认 {gn.DEFAULT_HOPS}；env {gn.HOPS_ENV}）"
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="本地跑完整车道（含必须全量件，不裁检查集）——被移出提交通道的门禁的本地执行入口",
    )
    ns = parser.parse_args(argv)
    repo = Path(ns.repo).resolve() if ns.repo else ROOT

    try:
        paths = staged_paths(repo)
    except RuntimeError as exc:
        print(f"[pre-commit] FAIL 环境不可判：{exc}")
        return 2
    if not paths:
        print("[pre-commit] PASS 暂存区为空（无事可查）")
        return 0

    # ① 产物红闸（每次提交必跑，阻断式）
    reds = check_staged_artifacts(repo, paths)
    if reds:
        print("[pre-commit] ❌ 构建产物/超限大文件禁入提交（爆红）：")
        for r in reds:
            print(f"  - {r}")
        print("[pre-commit] 处置：产物不入库（gitignore/删出暂存区）；真例外走 --no-verify 自留无证记录")
        return 1
    print(f"[pre-commit] 产物红闸 PASS（{len(paths)} 个暂存路径）")

    # ② 索引一致性闸（每次提交必跑，阻断式）：暂存条目与工作树的存在性矛盾
    # （过期删除 / 幽灵条目）= 别的会话的脏条目混进了本次提交面
    try:
        stale = coherence.incoherent_entries(repo)
    except RuntimeError as exc:
        print(f"[pre-commit] FAIL 环境不可判：{exc}")
        return 2
    if stale:
        print(f"[pre-commit] ❌ 暂存区有 {len(stale)} 个与工作树矛盾的条目（爆红）：")
        for s in stale:
            print(f"  - {s}")
        print(f"[pre-commit] {coherence.REMEDY}")
        return 1
    print("[pre-commit] 索引一致性闸 PASS")

    # ③ 车道快检：提交通道 = 车道映射 − 必须全量件；检查集 = 暂存 ∪ 邻域
    lanes = classify_lanes(paths)["gates"]
    moved: tuple[str, ...]
    if ns.full:
        gates, moved = list(lanes), ()
        check_set: set[str] | None = None
    else:
        moved = tuple(g for g in lanes if g in FULL_ONLY_GATES)
        gates = [g for g in lanes if g not in FULL_ONLY_GATES]
        # 纯文档提交不做邻域扩展：文档检查器（frontmatter / 路径 / @feature / 索引）
        # 均为单文件独立判定，改 a.md 不影响 b.md 的检查结论；文档间引用完整性
        # 由 graph-check 全量车道承载（本就不在提交时跑）。邻域扩展的意义在代码
        # import 依赖，而 build_doc_link_graph 要读全仓 1660 份 md 全文（挂载盘 7s+）。
        if all(p.endswith(".md") for p in paths):
            check_set = set(paths)
        else:
            check_set = gn.neighborhood(repo, paths, hops=ns.hops)
    if moved:
        print(f"[pre-commit] 必须全量件不占提交时间（CI 车道 / --full / nightly 承载）: {','.join(moved)}")
    if ns.dry_run:
        detail = "" if check_set is None else f"；检查集 {len(check_set)} 件（hops={gn.resolve_hops(ns.hops)}）"
        print(f"[pre-commit] DRY-RUN 将执行车道快检: {','.join(gates) if gates else '（无匹配车道）'}{detail}")
        return 0
    if not gates:
        print("[pre-commit] PASS 无匹配车道快检（产物红闸已覆盖）")
        return 0
    if check_set is None:
        rc = run_lane_gates(tuple(gates), repo)
    else:
        print(f"[pre-commit] 检查集 {len(check_set)} 件（暂存 {len(paths)} ∪ 邻域 {gn.resolve_hops(ns.hops)} 跳）")
        with tempfile.TemporaryDirectory(prefix="precommit_check_set_") as tmp:
            check_set_file = gn.dump_check_set(check_set, Path(tmp))
            rc = run_lane_gates(tuple(gates), repo, check_set_file)
    if rc != 0:
        print("[pre-commit] ❌ 车道快检红——按上面车道输出逐项清后再提交")
        return 1
    print("[pre-commit] PASS 车道快检全绿")
    return 0


if __name__ == "__main__":
    sys.exit(main())
