# @feature: FP-0.2.dev_toolkit 统一门禁入口 | @vision: V1 可进化 | @ci: python-coverage
"""档位执法集成层：任务工作空间 → 档位（task_submit 派发闸 / task_evaluate 指标过滤共用）。

纯引擎（verification_tier）与 git 适配（verification_tier_git）之间的唯一编排
点：配置探测 + 变更集收集 + 推导一次组装，两个消费面共享同一结论——同一任务
在派发闸与评估过滤两处必须同档（分叉即口径漂移）。

不可判定（无配置/非 git 仓/空变更集）返回 None——调用方按 T1+ 处理：
fail-open 方向安全，档位闸只在明确 T0/T3 时拦截，推导失败不被当作降档证据
（与引擎安全性质 1「未知不落 T0」互补：那条管推导内兜底，本条管推导不可达）。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # plugins/shared（_libs 包父目录）
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _libs.verification_tier import (  # noqa: E402 — sys.path 前置后导入
    TierResult,
    derive_tier,
    load_config,
    validate_config,
)
from _libs.verification_tier_git import collect_git_changes  # noqa: E402

_CONFIG_TAIL = ("config", "verification-tier.yaml")

#: 编排链审查/验证环节的目标 agent id 后缀（mode_coding 家族 + 评估/调研 agent）。
#: 派发到这些 agent 的子任务受档位闸约束——T0/T3 档机械拦截（编排链条件步骤
#: 的机械落点：步骤不在配置里就不可能被派发）。
REVIEW_VERIFY_AGENT_SUFFIXES = (
    "code_reviewer_agent",
    "function_verifier_agent",
    "evaluator_agent",
    "research_agent",
)


def probe_config_path(start: str | Path) -> str | None:
    """从给定目录逐级向上探测 config/verification-tier.yaml；miss 返回 None。

    探测锚 = 任务工作空间：plain 模式即仓库根、worktree 模式为完整检出副本，
    两者都携带项目配置面；用户空间/非项目目录自然 miss（调用方 fail-open）。
    """
    current = Path(start).resolve()
    while True:
        candidate = current.joinpath(*_CONFIG_TAIL)
        if candidate.is_file():
            return str(candidate)
        parent = current.parent
        if parent == current:
            return None
        current = parent


def resolve_task_tier(
    workspace: str | Path,
    *,
    created_at: str | None = None,
) -> TierResult | None:
    """任务工作空间 → 档位推导；不可判定返回 None（调用方按 T1+ fail-open）。

    created_at：任务创建 ISO 时间戳——给定时并入任务窗口提交的累计 diff
    （工作已 commit 后才派发审查/评估的场景，仅看工作树会漏掉已提交变更）。
    """
    ws = Path(workspace) if workspace else None
    if ws is None or not ws.is_dir():
        return None
    config_path = probe_config_path(ws)
    if config_path is None:
        return None
    try:
        config = load_config(config_path)
        validate_config(config)
    except (OSError, ValueError):
        return None
    changes, err = collect_git_changes(ws, since=created_at)
    if err or not changes:
        return None
    return derive_tier(changes, config)


def is_review_verify_target(target_id: str) -> bool:
    """目标 agent 是否属审查/验证环节（id 后缀匹配，含 mode 前缀形态）。"""
    tid = str(target_id or "").strip().lower()
    return any(tid.endswith(suffix) for suffix in REVIEW_VERIFY_AGENT_SUFFIXES)


def gate_dispatch(target_id: str, tier: TierResult | None) -> dict[str, str] | None:
    """派发闸纯函数：T0/T3 档派发审查/验证 agent → 返回拒绝依据；其余放行 None。

    tier=None（不可判定）放行——与指标过滤同一 fail-open 方向。
    """
    if not is_review_verify_target(target_id):
        return None
    if tier is None:
        return None
    if tier.tier in ("T0", "T3"):
        return {
            "tier": tier.tier,
            "rule": tier.rule,
            "rationale": tier.rationale,
        }
    return None


def filter_metrics_by_tier(
    metric_ids: list[str],
    tier: TierResult | None,
    agent_metrics: set[str] | None = None,
) -> list[str]:
    """声明指标集按档位过滤：agent 型指标只属 T2 强制，低档剔除。

    metric_ids 中的实例键（``file_check::<路径>`` 白话展开形态）按首段
    （``::`` 前）判定归属。tier=None（不可判定）→ 原样返回全量（fail-open，
    不降 T2 强度）；T2 → 原样返回全量。agent_metrics 为空/None → 原样返回
    （无 agent 型指标注册 = 无可剔项）。全滤空保护：若剔除后为空而原集非空
    → 原样返回（保守方向：宁多验不可零验，防「只声明语义指标的低档任务」
    被滤成零证据通过）。
    """
    if tier is None or tier.tier not in ("T0", "T1", "T3"):
        return list(metric_ids)
    if not agent_metrics:
        return list(metric_ids)
    kept = [mid for mid in metric_ids if mid.split("::", 1)[0] not in agent_metrics]
    if not kept and metric_ids:
        return list(metric_ids)
    return kept
