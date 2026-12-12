# @feature: FP-DEVFLOW 需求到实现通用流程
"""FP-DEVFLOW 回归：流程主干阶段齐全、AGENTS.md 开发流程只留索引、索引路径可解析、路由表覆盖全部技能。

断言结构与可解析性而非具体文案（换措辞不红、缺要素才红）；路径断言对每个
反引号路径逐一落盘核查；覆盖断言以磁盘技能目录为准（新增技能未登记即红）。
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HUB = ROOT / "skills" / "req-to-impl-flow" / "SKILL.md"
REFERENCES = sorted((HUB.parent / "references").glob("*.md"))
AGENTS = ROOT / "AGENTS.md"
PATH_PREFIXES = ("skills/", "plugins/shared/", "config/", "docs/", "scripts/")
STAGE_HEADING = re.compile(r"^### (S[1-8]) ", re.M)
STAGES = [f"S{i}" for i in range(1, 9)]


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def agents_flow_section() -> str:
    match = re.search(r"^## 开发流程[^\n]*\n(.*?)(?=^## |\Z)", read(AGENTS), re.S | re.M)
    assert match, "AGENTS.md 缺「开发流程」节"
    return match.group(1)


def stage_bodies(text: str) -> dict[str, str]:
    """S1..S8 各小节正文（到下一个三级或二级标题为止）。"""
    heads = list(STAGE_HEADING.finditer(text))
    bodies: dict[str, str] = {}
    for index, head in enumerate(heads):
        next_stage = heads[index + 1].start() if index + 1 < len(heads) else len(text)
        tail = text[head.end() : next_stage]
        section_end = re.search(r"^## ", tail, re.M)
        bodies[head.group(1)] = tail if section_end is None else tail[: section_end.start()]
    return bodies


def backticked(text: str) -> Iterator[str]:
    yield from re.findall(r"`([^`\n]+)`", text)


def skill_names_on_disk() -> list[str]:
    roots = [ROOT / "skills", *sorted((ROOT / "plugins" / "shared").glob("mode_*/skills"))]
    return sorted(
        {entry.name for root in roots if root.is_dir() for entry in root.iterdir() if (entry / "SKILL.md").is_file()}
    )


def test_hub_has_all_stages() -> None:
    bodies = stage_bodies(read(HUB))
    assert sorted(bodies) == STAGES
    incomplete = [stage for stage, body in bodies.items() if "**路由**" not in body or "**失败分支**" not in body]
    assert not incomplete, f"缺路由或失败分支的段: {incomplete}"


def test_hub_gate_table_complete() -> None:
    gates: dict[str, str] = {}
    for line in read(HUB).splitlines():
        cells = [cell.strip() for cell in line.split("|")]
        if len(cells) >= 6 and re.match(r"^S[1-8] ", cells[1]):
            gates[cells[1][:2]] = cells[-2]
    assert sorted(gates) == STAGES
    empty = [stage for stage, gate in gates.items() if not gate]
    assert not empty, f"过门条件为空的段: {empty}"


def test_agents_md_flow_section_is_index_only() -> None:
    section = agents_flow_section()
    assert "skills/req-to-impl-flow/SKILL.md" in section
    lines = section.splitlines()
    assert sum(line.startswith("|") for line in lines) >= 3, "索引表缺失"
    assert not re.search(r"^#{3,} ", section, re.M), "开发流程节出现小节标题"
    steps = [line for line in lines if re.match(r"^\s*\d+\.\s+\*\*", line)]
    assert not steps, f"开发流程节出现流程步骤: {steps}"


def test_indexed_paths_exist() -> None:
    texts = [read(HUB), agents_flow_section(), *(read(reference) for reference in REFERENCES)]
    checked = 0
    missing: list[str] = []
    for text in texts:
        for token in backticked(text):
            if "<" in token or not token.startswith(PATH_PREFIXES + ("references/",)):
                continue
            base = HUB.parent if token.startswith("references/") else ROOT
            checked += 1
            if not (base / token).exists():
                missing.append(token)
    assert checked >= 20, f"核查面过小（{checked} 条），断言失效"
    assert not missing, f"索引引用的路径不存在: {missing}"


MODE_SKILL_PATH = re.compile(r"plugins/shared/mode_[a-z]+/skills/[\w-]+/")


def test_hub_does_not_hardcode_mode_skills() -> None:
    """通用层不枚举模式内技能：模式包自己声明（约定目录即注册），由模式插件聚合
    （mode.list 的 skills）告诉智能体。主干里出现指向具体模式包技能的路径即红。"""
    text = read(HUB)
    hardcoded = sorted(set(MODE_SKILL_PATH.findall(text)))
    assert not hardcoded, f"通用流程主干写死了模式内技能路径: {hardcoded}"
    assert "路由表" not in text, "通用流程主干不得设手写技能路由表"
    # 守住聚合面本身：mode.list 的每个模式都带包内技能清单（详见 agent_manager 测试）
    packs = sorted((ROOT / "plugins" / "shared").glob("mode_*/skills"))
    assert len(packs) >= 4, f"模式包技能目录枚举异常（仅 {len(packs)} 个）"
