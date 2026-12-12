"""人机一致率统计检查器（FP-JUDGMENT AC-11 载体，P4 建）。

口径写死（AC-11 判定条件「口径写死」）：
- 一致率 = 同判据下人类与影子判定一致的样本数 / 总样本，**逐判据独立统计**；
- 样本量起步 ≥30 才出校准结论，<30 只累计样本（不输出档位建议）；
- 置信度阈值 0.9（高）/ 0.6（中）**只用于复核分流**（>0.9 直接过 /
  0.6~0.9 找人复核 / <0.6 找人），不直接改判据档位；
- **只读统计**：统计面不写判定记录、不派发。

数据源 = 判定记录（现有评估记录位 ``evaluation.ac_verdicts`` 落点导出的
影子判定快照文件，形态见 --help；判定记录本体只在 verdict 落点写面写入，
统计面零写入）。影子判定记录形态：同判据（ac_id+dimension）下人类结论与
影子（模型预判）结论成对出现::

    [
      {"ac_id": "AC-5", "dimension": "全绿才完成", "human": "pass", "shadow": "pass"},
      ...
    ]

CLI 契约（judgment_gate 统一契约）：
    python scripts/check_agreement_stats.py --records <json文件>   # 统计面
    python scripts/check_agreement_stats.py --records <f> --json   # 机器可读
    python scripts/check_agreement_stats.py --init-baseline        # 基线契约（恒 0）

门禁语义：本检查器是**统计与分流面**（warn 级）——「只读统计」与「口径写死」
是行为契约（载体测试锁定）；门禁内跑 = 读 records 文件统计并输出分流建议，
无 records 输入时为环境错（2），不阻断常规提交。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

ROOT = jg.ROOT

# 口径常量（AC-11 写死，不得调整）
MIN_SAMPLES = 30
THRESHOLD_HIGH = 0.9
THRESHOLD_LOW = 0.6
# 复核分流三档（只影响复核，不改档位）
ROUTE_PASS = "auto_pass"
ROUTE_REVIEW = "human_review"
ROUTE_HUMAN = "human_judge"

VALID_VERDICTS = ("pass", "fail", "needs_human")


def compute_agreement(records: list[dict]) -> dict[str, dict]:
    """逐判据独立统计一致率：一致样本数 / 总样本。

    判据键 = ``ac_id + dimension``（同 AC 不同维度是不同判据）。
    非法结论对（域外值/缺人类或影子结论）不计入样本（fail-closed，不毒化统计）。
    """
    stats: dict[str, dict] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        ac_id = rec.get("ac_id")
        dim = rec.get("dimension", "")
        human = rec.get("human")
        shadow = rec.get("shadow")
        if not ac_id or human not in VALID_VERDICTS or shadow not in VALID_VERDICTS:
            continue
        key = f"{ac_id}|{dim}"
        s = stats.setdefault(key, {"total": 0, "agree": 0})
        s["total"] += 1
        if human == shadow:
            s["agree"] += 1
    return {
        key: {
            **s,
            "rate": s["agree"] / s["total"] if s["total"] else 0.0,
            "calibration_ready": s["total"] >= MIN_SAMPLES,
        }
        for key, s in stats.items()
    }


def route_by_rate(rate: float) -> str:
    """置信度分流（AC-11「阈值分流」）：只影响复核分流，不改判据档位。"""
    if rate > THRESHOLD_HIGH:
        return ROUTE_PASS
    if rate >= THRESHOLD_LOW:
        return ROUTE_REVIEW
    return ROUTE_HUMAN


def aggregate(records: list[dict]) -> dict:
    """统计汇总：逐判据一致率 + 达标判据的分流建议。"""
    per = compute_agreement(records)
    routed = {
        key: {"rate": s["rate"], "route": route_by_rate(s["rate"])}
        for key, s in per.items()
        if s["calibration_ready"]
    }
    return {
        "checker": "agreement-stats",
        "per_criterion": per,
        "calibration_ready_criteria": routed,
        "note": (
            f"口径：一致率=一致样本/总样本，逐判据独立；样本<{MIN_SAMPLES} 只累计不出结论；"
            f"阈值 {THRESHOLD_HIGH}/{THRESHOLD_LOW} 只做复核分流，不改判据档位"
        ),
    }


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    root = root or ROOT
    parser = argparse.ArgumentParser(description="AC-11 人机一致率统计（只读，不写判定记录）")
    parser.add_argument("--records", help="影子判定记录 JSON 文件路径")
    parser.add_argument("--json", action="store_true", help="机器可读 JSON 输出")
    parser.add_argument(
        "--init-baseline", action="store_true", help="打印当前基线值（统计面无违例计数，恒 0）"
    )
    args = parser.parse_args(argv)

    if args.init_baseline:
        print("readonly_violations: 0\nbad_records: 0")
        return 0

    if not args.records:
        print("错误：需要 --records（影子判定记录文件）", file=sys.stderr)
        return 2
    rec_path = Path(args.records)
    if not rec_path.is_file():
        print(f"错误：记录文件不存在: {args.records}", file=sys.stderr)
        return 2

    try:
        records = json.loads(rec_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"错误：记录不可解析: {exc}", file=sys.stderr)
        return 2
    if not isinstance(records, list):
        print("错误：记录须为 JSON 数组", file=sys.stderr)
        return 2

    result = aggregate(records)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for key, s in sorted(result["per_criterion"].items()):
            state = "可出校准结论" if s["calibration_ready"] else f"样本<{MIN_SAMPLES} 仅累计"
            print(f"{key}: {s['agree']}/{s['total']} = {s['rate']:.2%}（{state}）")
        for key, r in sorted(result["calibration_ready_criteria"].items()):
            print(f"分流建议 {key}: {r['route']}（rate={r['rate']:.2%}）")
        print(result["note"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
