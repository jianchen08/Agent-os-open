#!/usr/bin/env python3
# @feature: FP-0.2.内核内存治理 同负载基准测量脚手架（三构建计划） | @ci: scripts-lint
"""同负载基准：三个构建（修复前 / 去 Bug 后 / 最终）的计划生成器。

设计真值 = docs/working/perf_20261209/基准场景与测量规程.md「三个构建与去 Bug 后
基线」一节。口径（2026-12-10 调度方裁定）：去 Bug 后基线 = 只带 Bug 修复、不带
任何优化的构建在标准场景下的直测值，不是在修复前直测值上逐项相减；Bug 贡献与
优化贡献分账单列。

输入 = 一份「提交 + 分账」清单文件（权威来源 = 台账「已修清单」后的「分账表」，
调度方维护并持续回填；本脚本不写死任何哈希）。格式：每行 `哈希 分账 [键=值…]`，
分账 ∈ {bug, opt}；`paths=a,b` 表示混合提交只按清单内路径挑入（如被别的任务线
连带提交过的哈希）；`baseline=include`（仅 opt 行）表示该笔优化因 Bug 修复依赖
它才能应用而带进基线构建——报告列为「带进基线的优化项，收益不计入 50%」。

本模块只产出计划与逐条命令，不执行 cherry-pick、不构建、不拉起任何实例——
造构建是阶段 B 的环境动作，动手前须用户同意。校验 fail-closed：全部问题一次
报出，不带病出计划。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Protocol

from bench_sampler import RunResult

#: 基线构建的 cherry-pick 顺序 = 清单给定顺序（台账分账表按时间序维护）。
_ACCOUNTS = frozenset({"bug", "opt"})
_HASH_RE = re.compile(r"^[0-9a-f]{7,40}$")


class GitRunner(Protocol):
    """git 命令执行面：注入假 runner 即可离线测计划生成。"""

    def __call__(self, cmd: list[str]) -> RunResult: ...


@dataclass(frozen=True)
class BuildRow:
    """清单里的一行。"""

    hash: str
    account: str
    paths: tuple[str, ...] = ()
    include_in_baseline: bool = False


@dataclass(frozen=True)
class PickStep:
    """基线构建里的一笔 cherry-pick。"""

    hash: str
    mode: str  # "whole" | "paths"
    commands: tuple[str, ...]
    included: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeBugPlan:
    """去 Bug 后基线构建的挑选计划。"""

    picks: tuple[PickStep, ...]
    carried_opts: tuple[str, ...]  # 带进基线的优化项（收益不计入 50%）

    @property
    def pick_count(self) -> int:
        return len(self.picks)


@dataclass(frozen=True)
class BuildPlanSet:
    """三个构建的总计划。"""

    pre: str
    de_bug: DeBugPlan
    final: str
    note: str = field(default="")


def parse_build_list(text: str) -> list[BuildRow]:
    """解析清单文本；任何一行不合法即报 ValueError（带行号）。"""
    rows: list[BuildRow] = []
    seen: set[str] = set()
    for line_no, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        tokens = line.split()
        if len(tokens) < 2:
            raise ValueError(f"清单第 {line_no} 行无法解析（至少需要 哈希 分账 两列）：{raw!r}")
        hash_token, account = tokens[0], tokens[1]
        if not _HASH_RE.match(hash_token):
            raise ValueError(f"清单第 {line_no} 行哈希形态非法：{hash_token!r}")
        if account not in _ACCOUNTS:
            raise ValueError(f"清单第 {line_no} 行分账非法（只认 bug / opt）：{account!r}")
        if hash_token in seen:
            raise ValueError(f"清单第 {line_no} 行哈希重复：{hash_token}")
        paths: list[str] = []
        include = False
        for token in tokens[2:]:
            if token.startswith("paths="):
                value = token[len("paths=") :]
                if not value:
                    raise ValueError(f"清单第 {line_no} 行 paths= 为空")
                paths = [p for p in (part.strip() for part in value.split(",")) if p]
                if not paths:
                    raise ValueError(f"清单第 {line_no} 行 paths= 为空")
            elif token.startswith("baseline="):
                if token != "baseline=include":
                    raise ValueError(f"清单第 {line_no} 行 baseline 只认 include：{token!r}")
                if account != "opt":
                    raise ValueError(f"清单第 {line_no} 行 baseline=include 只允许出现在 opt 行")
                include = True
            else:
                raise ValueError(f"清单第 {line_no} 行无法解析的记号：{token!r}")
        seen.add(hash_token)
        rows.append(BuildRow(hash_token, account, tuple(paths), include))
    if not rows:
        raise ValueError("分账清单为空（只有注释或空白）")
    return rows


def validate_rows(rows: list[BuildRow], git: GitRunner, baseline_hash: str) -> list[str]:
    """fail-closed 校验：哈希可解析、在基线之后、按文件挑的路径确在该提交里。

    返回全部问题（空 = 通过）；挑选面里没有任何 bug 行即抛 ValueError。
    """
    selection = [r for r in rows if r.account == "bug" or r.include_in_baseline]
    if not selection:
        raise ValueError("分账清单里没有任何 bug 行（也没有带 baseline=include 的优化行），基线构建无从挑起")
    problems: list[str] = []
    for row in rows:
        rc = git(["git", "rev-parse", "--verify", row.hash + "^{commit}"])
        if rc.returncode != 0:
            problems.append(f"{row.hash}：哈希在仓库中不存在（rev-parse 失败）")
            continue
        ancestor = git(["git", "merge-base", "--is-ancestor", baseline_hash, row.hash])
        if ancestor.returncode != 0:
            problems.append(f"{row.hash}：不在修复前提交 {baseline_hash} 之后（不是其后代），不能挑进基线构建")
        if row.paths:
            shown = git(["git", "show", "--name-only", "--format=", row.hash])
            files = set(shown.stdout.split())
            for path in row.paths:
                if path not in files:
                    problems.append(f"{row.hash}：清单路径不在该提交的文件清单里：{path}")
    return problems


def _pick_steps(selection: list[BuildRow], git: GitRunner) -> tuple[PickStep, ...]:
    steps: list[PickStep] = []
    for row in selection:
        if not row.paths:
            steps.append(PickStep(row.hash, "whole", (f"git cherry-pick {row.hash}",)))
            continue
        shown = git(["git", "show", "--name-only", "--format=", row.hash])
        files = tuple(sorted(dict.fromkeys(shown.stdout.split())))
        excluded = tuple(p for p in files if p not in set(row.paths))
        commands = (
            f"git cherry-pick -n {row.hash}",
            f"git restore --source=HEAD --staged --worktree -- {' '.join(excluded)}".rstrip(),
            f'git commit -m "partial({row.hash}): 只挑分账清单内路径"',
        )
        steps.append(PickStep(row.hash, "paths", commands, row.paths, excluded))
    return tuple(steps)


def plan_de_bug(rows: list[BuildRow], git: GitRunner, baseline_hash: str) -> DeBugPlan:
    """由分账行排出基线构建的挑选计划（顺序 = 清单时间序；不校验哈希，校验另跑）。"""
    selection = [r for r in rows if r.account == "bug" or r.include_in_baseline]
    carried = tuple(r.hash for r in rows if r.account == "opt" and r.include_in_baseline)
    return DeBugPlan(_pick_steps(selection, git), carried)


def plan_builds(rows: list[BuildRow], git: GitRunner, baseline_hash: str, final_ref: str) -> BuildPlanSet:
    """三个构建的总计划：修复前（基线哈希直测）、去 Bug 后（基线 + Bug 挑选）、最终。"""
    return BuildPlanSet(
        pre=baseline_hash,
        de_bug=plan_de_bug(rows, git, baseline_hash),
        final=final_ref,
        note="三构建同场景同法各测一轮；Bug 贡献 = 去Bug后 − 修复前（单列）；优化贡献 = 最终 − 去Bug后（计入 50%）",
    )


def render_plan(plan_set: BuildPlanSet) -> str:
    """把计划渲染成可照着执行的人类可读文本。"""
    lines: list[str] = [
        "## 三个构建",
        f"- 修复前（判定分母的来源）：{plan_set.pre}",
        f"- 最终（优化侧）：{plan_set.final}",
        f"- 去 Bug 后：{plan_set.pre} + 下列挑选（{plan_set.de_bug.pick_count} 笔）",
    ]
    if plan_set.de_bug.carried_opts:
        lines.append("- 带进基线的优化项（收益不计入 50%）：" + "、".join(plan_set.de_bug.carried_opts))
    lines.append("")
    lines.append("## 去 Bug 后基线构建的 cherry-pick 序列（按清单时间序，每笔须干净应用）")
    for step in plan_set.de_bug.picks:
        suffix = f"（按文件挑：{'、'.join(step.included)}）" if step.mode == "paths" else ""
        lines.append(f"### {step.hash}{suffix}")
        lines.extend(f"    {cmd}" for cmd in step.commands)
    lines.append("")
    lines.append(plan_set.note)
    return "\n".join(lines)


def _subprocess_git(cmd: list[str]) -> RunResult:
    import subprocess

    proc = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
    return RunResult(
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


def main(argv: list[str] | None = None, *, git: GitRunner | None = None) -> int:
    """CLI：读分账清单，校验并渲染三构建计划（只出计划，不执行 cherry-pick）。"""
    import argparse
    import sys
    from pathlib import Path

    parser = argparse.ArgumentParser(description="去 Bug 后基线构建的挑选计划生成器")
    parser.add_argument("--list", required=True, type=Path, help="「提交 + 分账」清单文件（权威来源 = 台账分账表）")
    parser.add_argument("--baseline", required=True, help="修复前构建的提交哈希")
    parser.add_argument("--final", required=True, help="最终构建的提交哈希或引用")
    parser.add_argument("--check", action="store_true", help="只校验清单，不出计划")
    args = parser.parse_args(argv)
    runner = git or _subprocess_git
    rows = parse_build_list(args.list.read_text(encoding="utf-8"))
    problems = validate_rows(rows, runner, args.baseline)
    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1
    if args.check:
        print(f"清单校验通过（{len(rows)} 行）")
        return 0
    print(render_plan(plan_builds(rows, runner, args.baseline, args.final)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
