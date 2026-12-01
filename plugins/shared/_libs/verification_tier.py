# @feature: FP-0.2.dev_toolkit 统一门禁入口 | @vision: V1 可进化 | @ci: python-coverage
"""验证流程分级档位推导引擎（通用规则的机械实现，零项目路径）。

设计真值：docs/working/5468ab852d03_验证分级普适化_通用规则.md
- §3.2 推导算法：声明优先 → 逐文件归维（D1~D4）→ 集合聚合（就高不就低）
  → 规则表 R1~R6（首中即止）→ 钉子与升档声明（单调向上）。
- §3.3 四条安全性质：未知不落 T0 / 只能升不能降 / 可机械复算 / 映射顺序纪律。
- §4 映射格式 v1：路径知识全部住项目映射配置；本模块不含任何具体项目路径。

本模块供三处消费：scripts/verification_tier.py（CLI）、task_submit 派发闸
（T0/T3 任务机械拦截审查/验证 agent 派发）、task_evaluate 指标集按档过滤。
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# ── 值域（§2.1 维度定义 + §4.2 类别缺省）─────────────────────────────

CATEGORY_DEFAULTS: dict[str, dict[str, str]] = {
    "content": {"radius": "module", "cost": "L1"},
    "behavior": {"radius": "module", "cost": "L1"},
    "contract": {"radius": "cross", "cost": "L2"},
    "data_safety": {"radius": "module", "cost": "L3"},
}
VALID_CATEGORIES = frozenset(CATEGORY_DEFAULTS)
VALID_RADIUS = frozenset({"point", "module", "cross"})
VALID_COST = frozenset({"L1", "L2", "L3"})
VALID_STRUCTURAL_EVENTS = frozenset({"file_added", "file_deleted", "file_renamed"})
VALID_FILE_EVENTS = frozenset({"modified", *VALID_STRUCTURAL_EVENTS})
#: 升档钉子合法值：T3 是降档形态（探索声明专用），不是钉子。
VALID_FLOORS = frozenset({"T1", "T2"})

#: 档位严格度（合成「就高不就低」用；T3 探索 < T0 表层 < T1 常规 < T2 高危）。
TIER_SEVERITY: dict[str, int] = {"T3": 0, "T0": 1, "T1": 2, "T2": 3}
CATEGORY_RANK: dict[str, int] = {"content": 0, "behavior": 1, "contract": 2, "data_safety": 2}
RADIUS_RANK: dict[str, int] = {"point": 0, "module": 1, "cross": 2}
COST_RANK: dict[str, int] = {"L1": 0, "L2": 1, "L3": 2}


@dataclass(frozen=True)
class FileChange:
    """一个变更文件：路径 + 事件 + 改写比例（D3 的机械输入）。

    rewrite_ratio：单文件改写比例（0~1），由调用方 diff 统计得出；无数据
    时 0.0（结构事件独立判定，不依赖比例）。
    """

    path: str
    event: str = "modified"
    rewrite_ratio: float = 0.0


@dataclass(frozen=True)
class TierResult:
    """推导结果：档位 + 推导依据（每维取值来源、命中规则，可审计）。"""

    tier: str
    rule: str
    rationale: str
    per_file: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    floor_applied: str | None = None
    explore_declared: bool = False


# ── 匹配与归维 ───────────────────────────────────────────────────────


def _norm(path: str) -> str:
    """路径归一（反斜杠→正斜杠），保证跨平台可机械复算。"""
    return path.replace("\\", "/")


def _match_rule(path: str, pattern: str) -> bool:
    """glob 逗号分隔多条；fnmatchcase 恒敏感（跨平台同结果=性质 3 前提）。"""
    normalized = _norm(path)
    return any(fnmatch.fnmatchcase(normalized, p.strip()) for p in pattern.split(",") if p.strip())


def _first_module(path: str, modules: list[dict[str, Any]]) -> str | None:
    normalized = _norm(path)
    for mod in modules:
        for pat in mod.get("paths") or []:
            if fnmatch.fnmatchcase(normalized, str(pat)):
                return str(mod.get("name") or "")
    return None


def _structural(fc: FileChange, magnitude_cfg: dict[str, Any]) -> str:
    """D3 由 diff 信号机械计算：结构事件 或 改写比例 ≥ 阈值 → structural。"""
    events = set(magnitude_cfg.get("structural_events") or VALID_STRUCTURAL_EVENTS)
    if fc.event in events:
        return "structural"
    threshold = float(magnitude_cfg.get("ratio_threshold") or 0.30)
    if fc.rewrite_ratio >= threshold:
        return "structural"
    return "local"


def _classify(fc: FileChange, config: dict[str, Any], cross_paths: frozenset[str]) -> dict[str, Any]:
    """逐文件归维：D1 类别 / D2 半径 / D3 幅度 / D4 代价 + 来源标记。

    未命中任何映射规则 → defaults 兜底 behavior（安全性质 1：未知不落 T0，
    source=default-fallback 显式留痕）。
    """
    matched: dict[str, Any] | None = None
    for rule in config.get("mapping") or []:
        if _match_rule(fc.path, str(rule.get("match") or "")):
            matched = rule
            break
    if matched is not None:
        category = str(matched["category"])
        explicit_radius = matched.get("radius")
        explicit_cost = matched.get("cost")
        source = "mapping"
    else:
        category = str((config.get("defaults") or {}).get("category") or "behavior")
        explicit_radius = None
        explicit_cost = None
        source = "default-fallback"
    defaults = CATEGORY_DEFAULTS[category]
    if explicit_radius:
        radius = str(explicit_radius)
    elif fc.path in cross_paths:
        radius = "cross"  # declared 模块边界判定：变更集触碰 ≥2 模块
    else:
        radius = defaults["radius"]
    cost = str(explicit_cost or defaults["cost"])
    magnitude = _structural(fc, dict(config.get("magnitude") or {}))
    return {
        "path": fc.path,
        "category": category,
        "radius": radius,
        "magnitude": magnitude,
        "cost": cost,
        "source": source,
    }


def _cross_paths(changes: list[FileChange], config: dict[str, Any]) -> frozenset[str]:
    """radius_rules.mode=declared 时：无显式 radius 且跨 ≥2 模块的文件路径集。

    mapping 显式 radius 优先（设计 §2.1：显式标注 > 模块边界自动判定 > 类别
    缺省），故只对 mapping 未写 radius 的文件做 declared 判定——按「该文件
    命中的 mapping 条目是否有 radius 键」区分。
    """
    rules = config.get("radius_rules") or {}
    modules = rules.get("modules") or []
    if str(rules.get("mode") or "manual") != "declared" or not modules:
        return frozenset()
    touched: set[str] = set()
    no_explicit: list[str] = []
    for fc in changes:
        matched: dict[str, Any] | None = None
        for rule in config.get("mapping") or []:
            if _match_rule(fc.path, str(rule.get("match") or "")):
                matched = rule
                break
        if matched is not None and matched.get("radius"):
            continue  # 显式标注，不走 declared
        mod = _first_module(fc.path, modules)
        if mod:
            touched.add(mod)
            no_explicit.append(fc.path)
    if len(touched) >= 2:
        return frozenset(no_explicit)
    return frozenset()


# ── 规则表（§3.2，首中即止）─────────────────────────────────────────


def _apply_rules(d1: str, d2: str, d3: str, d4: str) -> tuple[str, str]:
    """R1~R6 自上而下首中即止，返回 (档位, 规则编号)。"""
    if d1 in ("contract", "data_safety"):
        return "T2", "R1"
    if d4 == "L3":
        return "T2", "R2"
    if d1 == "behavior" and d3 == "structural":
        return "T2", "R3"
    if d1 == "behavior":
        return "T1", "R4"
    if d1 == "content" and (d2 == "cross" or d3 == "structural" or COST_RANK[d4] >= COST_RANK["L2"]):
        return "T1", "R5"
    return "T0", "R6"


# ── 配置校验（fail-closed）──────────────────────────────────────────


def validate_config(config: dict[str, Any]) -> list[str]:
    """映射配置校验；非法项 raise ValueError（消息含定位词），合法返回 []。"""

    def fail(msg: str) -> None:
        raise ValueError(msg)

    mapping = config.get("mapping") or []
    if not isinstance(mapping, list):
        fail("mapping 须为规则列表")
    for i, rule in enumerate(mapping):
        if not isinstance(rule, dict) or not str(rule.get("match") or "").strip():
            fail(f"mapping[{i}] 缺 match（glob，逗号分隔可多条）")
        category = rule.get("category")
        if not category:
            fail(f"mapping[{i}]（{rule.get('match')}）缺 category")
        if str(category) not in VALID_CATEGORIES:
            fail(f"mapping[{i}]（{rule.get('match')}）category 非法: {category}（合法值 {sorted(VALID_CATEGORIES)}）")
        radius = rule.get("radius")
        if radius is not None and str(radius) not in VALID_RADIUS:
            fail(f"mapping[{i}]（{rule.get('match')}）radius 非法: {radius}")
        cost = rule.get("cost")
        if cost is not None and str(cost) not in VALID_COST:
            fail(f"mapping[{i}]（{rule.get('match')}）cost 非法: {cost}")

    defaults = config.get("defaults") or {}
    default_category = str(defaults.get("category") or "behavior")
    if default_category not in VALID_CATEGORIES:
        fail(f"defaults.category 非法: {default_category}")
    if default_category == "content":
        fail("defaults.category 禁止配成 content（保守兜底须 ≥behavior，安全性质 1）")

    for i, pin in enumerate(config.get("tier_floor") or []):
        if not isinstance(pin, dict) or not str(pin.get("match") or "").strip():
            fail(f"tier_floor[{i}] 缺 match")
        floor = str(pin.get("floor") or "")
        if floor not in VALID_FLOORS:
            fail(f"tier_floor[{i}] floor 非法: {floor or '缺失'}（合法值 {sorted(VALID_FLOORS)}，钉子只能升档）")

    magnitude = config.get("magnitude") or {}
    if magnitude:
        threshold = magnitude.get("ratio_threshold")
        if threshold is not None:
            try:
                value = float(threshold)
            except (TypeError, ValueError) as exc:
                fail(f"magnitude.ratio_threshold 须为数值: {threshold}（{exc}）")
            if not 0 < value <= 1:
                fail(f"magnitude.ratio_threshold 须在 (0,1]: {threshold}")
        events = magnitude.get("structural_events")
        if events is not None:
            unknown = set(map(str, events)) - VALID_FILE_EVENTS
            if unknown:
                fail(f"magnitude.structural_events 未知事件: {sorted(unknown)}")

    rules = config.get("radius_rules") or {}
    mode = str(rules.get("mode") or "manual")
    if mode not in ("manual", "declared"):
        fail(f"radius_rules.mode 非法: {mode}（manual|declared）")
    if mode == "declared":
        modules = rules.get("modules") or []
        if not modules:
            fail("radius_rules.mode=declared 须填 modules（模块表）")
        for i, mod in enumerate(modules):
            if not isinstance(mod, dict) or not str(mod.get("name") or "").strip():
                fail(f"radius_rules.modules[{i}] 缺 name")
            if not mod.get("paths"):
                fail(f"radius_rules.modules[{i}]（{mod.get('name')}）缺 paths")

    return []


def load_config(path: str | Path) -> dict[str, Any]:
    """从 YAML 文件加载映射配置（§4 格式 v1）。"""
    import yaml  # noqa: PLC0415 — 引擎零三方依赖面只此一处，CLI/宿主均有 yaml

    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValueError(f"映射配置须为映射（dict）: {path}")
    return data


# ── 推导入口 ─────────────────────────────────────────────────────────


def _max_tier(*tiers: str) -> str:
    return max(tiers, key=lambda t: TIER_SEVERITY[t])


def derive_tier(
    changes: list[FileChange],
    config: dict[str, Any],
    *,
    task_floor: str | None = None,
    floor_reason: str | None = None,
    explore_declared: bool = False,
) -> TierResult:
    """§3.2 推导算法：变更集 + 项目配置 → 档位 + 推导依据。

    task_floor：任务书显式升档声明（只接受 T1/T2，必须带 floor_reason——
    人为覆盖只能升不能降，安全性质 2）。explore_declared：任务书探索声明
    （唯一允许的降档形态，但不可越过 T1/T2 面：只在自动推导 ≤T0 时生效，
    防「声明探索」成为逃逸通道）。
    """
    if task_floor is not None:
        if task_floor not in VALID_FLOORS:
            raise ValueError(f"task_floor 非法: {task_floor}（升档声明只接受 {sorted(VALID_FLOORS)}）")
        if not (floor_reason or "").strip():
            raise ValueError("task_floor 升档声明必须带 floor_reason 理由（单调向上可审计）")

    cross = _cross_paths(changes, config)
    per_file = tuple(_classify(fc, config, cross) for fc in changes)

    # 集合聚合：就高不就低
    d1 = max((str(e["category"]) for e in per_file), key=lambda c: CATEGORY_RANK[c], default="content")
    d2 = max((str(e["radius"]) for e in per_file), key=lambda r: RADIUS_RANK[r], default="point")
    d3 = max((str(e["magnitude"]) for e in per_file), key=lambda m: {"local": 0, "structural": 1}[m], default="local")
    d4 = max((str(e["cost"]) for e in per_file), key=lambda c: COST_RANK[c], default="L1")

    tier, rule = _apply_rules(d1, d2, d3, d4)
    rationale = (
        f"D1={d1} D2={d2} D3={d3} D4={d4} → {rule} 命中 {tier}；"
        f"文件数={len(per_file)}（mapping 命中 {sum(1 for e in per_file if e['source'] == 'mapping')}，"
        f"兜底 {sum(1 for e in per_file if e['source'] == 'default-fallback')}）"
    )

    floor_applied: str | None = None
    # 探索声明：唯一降档形态，但只在推导 ≤T0 时生效（T1/T2 面不可越）
    if explore_declared and TIER_SEVERITY[tier] <= TIER_SEVERITY["T0"]:
        tier = "T3"
        rationale += "；探索声明生效（产物不入生产路径，入抽样池）"
    # 钉子与升档声明：单调向上（安全性质 2）
    floors: list[str] = []
    for pin in config.get("tier_floor") or []:
        if any(_match_rule(_norm(fc.path), str(pin.get("match") or "")) for fc in changes):
            floors.append(str(pin["floor"]))
    if task_floor:
        floors.append(task_floor)
    if floors:
        floor = _max_tier(*floors)
        if TIER_SEVERITY[floor] > TIER_SEVERITY[tier]:
            tier = floor
            floor_applied = floor
            rationale += f"；钉子/升档声明生效 → {floor}"
        elif floor == tier and floor != "T3":
            floor_applied = None

    return TierResult(
        tier=tier,
        rule=rule,
        rationale=rationale,
        per_file=per_file,
        floor_applied=floor_applied,
        explore_declared=explore_declared,
    )
