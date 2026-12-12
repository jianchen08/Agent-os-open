"""判据降层提议检查器（FP-JUDGMENT AC-12 载体，P4 建）。

口径写死（AC-12 + design §8 策略 1）：
- **只有下降通道**：人类判据一致率 100% 且 ≥10 次 → 提议降为模型判据；
  模型判据一致率 ≥95% 且 ≥50 次 → 提议降为代码判据；
- **不自动生效**：降层属「改档位」，无决策记录的提议不得改变判据执行者档位；
  提议只是记录，生效须 docs/req 对应功能点文档更新执行者列（决策留痕面）；
- **只降不升**：无判据级回灌/升层路径——已判 pass 被现场否定走需求侧
  （建待办 → 派任务），本检查器对升层提议一律拒绝；
- 数据源 = AC-11 一致率统计输出（check_agreement_stats.py 的 JSON 结果），
  统计只读判定记录，本检查器只读统计输出、产出提议记录。

CLI 契约（judgment_gate 统一契约）：
    python scripts/check_demotion_proposal.py --stats <统计json> [--decisions <决策json>]
    python scripts/check_demotion_proposal.py --stats <f> --json
    python scripts/check_demotion_proposal.py --init-baseline

门禁语义：--stats 输入 + --decisions 输入时核对「已达阈值的提议是否都有决策
记录」——有提议无决策 → 红（提议悬置不是错误，但尝试直接改档位而无决策 = 红）。
仅 --stats 时输出提议清单（不阻断）。数据非法 = 环境错（2）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

ROOT = jg.ROOT

# 降层阈值（AC-12 写死）
HUMAN_MIN_SAMPLES = 10
HUMAN_MIN_RATE = 1.0  # 100%
MODEL_MIN_SAMPLES = 50
MODEL_MIN_RATE = 0.95

# 执行者档位降层链（只降不升）
TIER_ORDER = ("人类", "模型", "代码")
TIER_NEXT = {"人类": "模型", "模型": "代码", "代码": None}


def propose_demotion(ac_id: str, current_tier: str, rate: float, samples: int) -> dict | None:
    """按阈值判据产出降层提议记录；未达阈值 → None。

    提议只是记录（不生效）；生效须决策记录（见 check_proposals_against_decisions）。
    """
    nxt = TIER_NEXT.get(current_tier)
    if nxt is None:
        return None  # 代码档无下降空间
    if current_tier == "人类":
        threshold_met = samples >= HUMAN_MIN_SAMPLES and rate >= HUMAN_MIN_RATE
    else:  # 模型
        threshold_met = samples >= MODEL_MIN_SAMPLES and rate >= MODEL_MIN_RATE
    if not threshold_met:
        return None
    return {
        "ac_id": ac_id,
        "from_tier": current_tier,
        "to_tier": nxt,
        "rate": rate,
        "samples": samples,
        "kind": "demotion_proposal",
    }


def check_proposals_against_decisions(
    proposals: list[dict], decisions: list[dict]
) -> list[str]:
    """核对提议与决策记录的一致性（AC-12「不自动生效」的机械面）。

    返回违例清单：
    - proposal_without_decision：已达阈值的提议无任何决策记录（悬置，warn 级）；
    - demotion_without_decision_record：执行者档位已变更但无决策记录（block 级）——
      判据档位被改了而决策面没留痕，属「自动生效」违例；
    - promotion_attempt：升层/回灌尝试（只降不升，负向断言，block 级）。
    """
    violations: list[str] = []
    decided_ids = {d.get("ac_id") for d in decisions if isinstance(d, dict) and d.get("ac_id")}
    for p in proposals:
        if not isinstance(p, dict) or not p.get("ac_id"):
            continue
        if p.get("kind") == "promotion":
            violations.append(
                f"promotion_attempt: {p['ac_id']} 升层/回灌尝试被拒（只降不升）"
            )
        elif p.get("kind") == "tier_change":
            if p["ac_id"] not in decided_ids:
                violations.append(
                    f"demotion_without_decision_record: {p['ac_id']} "
                    f"档位已变更 {p.get('from_tier')}→{p.get('to_tier')} 但无决策记录（不得自动生效）"
                )
        elif p.get("kind") == "demotion_proposal":
            if p["ac_id"] not in decided_ids:
                violations.append(
                    f"proposal_without_decision: {p['ac_id']} "
                    f"{p.get('from_tier')}→{p.get('to_tier')}（rate={p.get('rate'):.2%} "
                    f"n={p.get('samples')}）提议悬置待决策"
                )
    return violations


def build_proposals_from_stats(stats: dict, tiers: dict[str, str]) -> list[dict]:
    """从 AC-11 统计输出构建提议清单。

    tiers = ``{ac_id: 当前执行者档位}``（人类/模型/代码）——判据档位的读面，
    统计面只读；未登记档位的判据跳过（不猜档位）。
    """
    proposals: list[dict] = []
    for key, s in stats.get("per_criterion", {}).items():
        if not isinstance(s, dict) or not s.get("calibration_ready"):
            continue
        ac_id = key.split("|", 1)[0]
        tier = tiers.get(ac_id)
        if tier is None:
            continue
        p = propose_demotion(ac_id, tier, s["rate"], s["total"])
        if p is not None:
            proposals.append(p)
    return proposals


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    root = root or ROOT
    parser = argparse.ArgumentParser(description="AC-12 判据降层提议检查（阈值触发/决策留痕/只降不升）")
    parser.add_argument("--stats", help="AC-11 一致率统计 JSON 文件（check_agreement_stats --json 输出）")
    parser.add_argument("--tiers", help="判据档位 JSON 文件（{ac_id: 人类|模型|代码}）")
    parser.add_argument("--decisions", help="决策记录 JSON 文件（[{ac_id, decided_by, at, snapshot}]）")
    parser.add_argument("--json", action="store_true", help="机器可读 JSON 输出")
    parser.add_argument("--init-baseline", action="store_true", help="打印当前基线值（恒 0，无棘轮）")
    args = parser.parse_args(argv)

    if args.init_baseline:
        print("promotion_attempts: 0\ndemotion_without_decision: 0")
        return 0

    if not args.stats or not args.tiers:
        print("错误：需要 --stats 与 --tiers", file=sys.stderr)
        return 2

    try:
        stats = json.loads(Path(args.stats).read_text(encoding="utf-8"))
        tiers = json.loads(Path(args.tiers).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"错误：输入不可解析: {exc}", file=sys.stderr)
        return 2
    if not isinstance(stats, dict) or not isinstance(tiers, dict):
        print("错误：stats 须为对象、tiers 须为对象", file=sys.stderr)
        return 2

    decisions: list[dict] = []
    if args.decisions:
        try:
            decisions = json.loads(Path(args.decisions).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"错误：决策记录不可解析: {exc}", file=sys.stderr)
            return 2
        if not isinstance(decisions, list):
            print("错误：决策记录须为 JSON 数组", file=sys.stderr)
            return 2

    proposals = build_proposals_from_stats(stats, tiers)
    violations = check_proposals_against_decisions(proposals, decisions)
    blocking = [v for v in violations if not v.startswith("proposal_without_decision")]

    if args.json:
        print(
            json.dumps(
                {
                    "checker": "demotion-proposal",
                    "proposals": proposals,
                    "violations": violations,
                    "blocking": blocking,
                    "ok": not blocking,
                    "note": "降层须决策记录生效（docs/req 档位更新留痕）；只降不升，无回灌路径",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        for p in proposals:
            print(f"提议: {p['ac_id']} {p['from_tier']}→{p['to_tier']}（rate={p['rate']:.2%} n={p['samples']}）")
        for v in violations:
            print(v)
        print(f"降层提议 {len(proposals)} 条，阻断违例 {len(blocking)} 条")
    return 0 if not blocking else 1


if __name__ == "__main__":
    sys.exit(main())
