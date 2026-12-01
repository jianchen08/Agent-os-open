#!/usr/bin/env python
"""验证流程分级档位推导 CLI（编排器/派发闸/CI 均可调用的机械入口）。

用法：
    python scripts/derive_tier.py --config config/verification-tier.yaml \\
        --changed docs/a.md scripts/b.py --json
    python scripts/derive_tier.py --config config/verification-tier.yaml \\
        --from-git --json                    # 变更集取 git（staged+unstaged+untracked）
    python scripts/derive_tier.py ... --task-floor T1 --floor-reason "人工审阅"
    python scripts/derive_tier.py ... --explore    # 任务书探索声明

退出码：0 推导成功（--json 输出档案）；2 参数/校验失败（floor 无理由、
配置非法、变更集为空）。

档位语义与四条安全性质见
docs/working/5468ab852d03_验证分级普适化_通用规则.md §3；
引擎本体 plugins/shared/_libs/verification_tier.py（零项目路径），
git 变更集收集单源 _libs/verification_tier_git.py（与 task_submit 派发闸
同一口径——两处推导必须同档，双实现必漂移）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "plugins" / "shared"))

from _libs import (  # noqa: E402 — sys.path 前置后导入
    verification_tier as vt,
    verification_tier_git as vtg,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="验证流程分级档位推导")
    parser.add_argument("--config", required=True, help="映射配置 YAML 路径")
    parser.add_argument("--changed", nargs="*", help="变更文件列表（与 --from-git 二选一）")
    parser.add_argument("--from-git", action="store_true", help="变更集取 git（cwd 为仓库根）")
    parser.add_argument("--task-floor", choices=("T1", "T2"), help="任务书显式升档声明（只升不降）")
    parser.add_argument("--floor-reason", help="升档理由（task_floor 必带）")
    parser.add_argument("--explore", action="store_true", help="任务书探索声明（不可越 T1/T2 面）")
    parser.add_argument("--json", action="store_true", help="JSON 档案输出（含逐文件推导依据）")
    args = parser.parse_args(argv)

    try:
        config = vt.load_config(args.config)
        vt.validate_config(config)
    except (OSError, ValueError) as exc:
        print(f"derive-tier: 配置不可用: {exc}", file=sys.stderr)
        return 2

    if args.from_git:
        changes, err = vtg.collect_git_changes(Path.cwd())
        if err:
            print(f"derive-tier: {err}", file=sys.stderr)
            return 2
    else:
        changes = [vt.FileChange(path=p) for p in (args.changed or [])]
    if not changes:
        print("derive-tier: 变更集为空（--changed / --from-git 至少其一）", file=sys.stderr)
        return 2

    try:
        result = vt.derive_tier(
            changes,
            config,
            task_floor=args.task_floor,
            floor_reason=args.floor_reason,
            explore_declared=args.explore,
        )
    except ValueError as exc:
        print(f"derive-tier: {exc}", file=sys.stderr)
        return 2

    payload = {
        "tier": result.tier,
        "rule": result.rule,
        "rationale": result.rationale,
        "floor_applied": result.floor_applied,
        "explore_declared": result.explore_declared,
        "per_file": [dict(e) for e in result.per_file],
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"tier={result.tier} rule={result.rule}")
        print(result.rationale)
    return 0


if __name__ == "__main__":
    sys.exit(main())
