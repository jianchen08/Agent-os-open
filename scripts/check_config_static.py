#!/usr/bin/env python3
"""config/ 静态校验闸（执行方案批次 4-4，盲区审计产出）。

config/ 16 个子目录的 yaml 此前无 PR 级校验——配置写错最晚要到内核启动 /
夜间车道才炸。本闸静态前置三查（秒级，fail-closed）：

1. 可解析：config/**/*.yaml 全部 safe_load 成功（语法错即红）；
2. 引用存在：config/pipelines/*.yaml 引用的步骤插件（plugins 列表 +
   "- pipeline_*" 列表项形态）必须存在于已知插件面（GATES 外的独立源：
   git 跟踪的 plugin.json 清单 id 集 + 目录名集）；
3. 技能引用存在（2026-09-29，R300 装机悬空引用防回潮）：config/** 文本
   （yaml + md）里 ``skills/<名>/SKILL.md`` 形态的技能索引引用必须命中
   权威源并集（git 跟踪的仓根 skills/*/SKILL.md ∪ 出厂模式包
   plugins/shared/mode_*/skills/*/SKILL.md）。提示词把技能路径报给
   模型而不保证实体存在 = R300 事故链源头（模型按 {{user_root}} 拼绝对
   路径 File not found），悬空引用一律 PR 阶段消灭。整行注释与通配形态
   （skills/x-*/SKILL.md）不入扫。

不做（边界）：G2 运行时语义校验（schema 深校验）仍由内核装载期持有；
本闸只做"启动前可静态发现"的三类错。

两档执法面（ADR 2026-12-10-commit-channel-staged-scope）：提交通道（检查集旋钮
在位）判暂存面——config 文本、plugin.json、SKILL.md 清单全部取 git index（=
本次提交后将被存在的文件集），别人的未跟踪散件、未暂存改动不进判定；全量档
（CI / 手动）读磁盘。

用法：python scripts/check_config_static.py
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402 —— 执法面档（暂存面枚举 / 读 blob）

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
STEP_NAME_RE = re.compile(r"^\s*-\s*(?:name:\s*)?(pipeline_[a-z0-9_]+)\s*$")
#: 技能索引引用形态（具体名，不含通配；路径前缀任意——工作空间快照相对
#: 引用 skills/<名>/SKILL.md 与 dev 全路径 …/skills/<名>/SKILL.md 同判）。
SKILL_REF_RE = re.compile(r"skills/([A-Za-z0-9._-]+)/SKILL\.md")
#: 技能引用扫描的文本面（yaml 配置 + md 说明文档都会把路径报给模型）。
SKILL_REF_EXTS = {".yaml", ".yml", ".md"}
PLUGIN_MANIFEST_GLOBS = ("*plugin.json",)
SKILL_INDEX_GLOBS = ("skills/*/SKILL.md", "plugins/shared/mode_*/skills/*/SKILL.md")


def _tracked(*globs: str) -> list[str]:
    """git 跟踪面 ∩ globs（git pathspec 通配口径：``*`` 不跨 ``/``），取当前执法面。
    暂存面取 index（= 提交后将被存在的文件集）；全树档取 ``git ls-files``——
    工作区未跟踪散件同样不进已知面（不是可引用的权威源）。"""
    if jg.staged_scope():
        regs = [
            re.compile("^" + "/".join("[^/]*" if part == "*" else re.escape(part) for part in g.split("/")) + "$")
            for g in globs
        ]
        return [f for f in jg.index_files(ROOT) if any(r.match(f) for r in regs)]
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=off", "ls-files", "--", *globs],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    return [ln.strip().replace("\\", "/") for ln in proc.stdout.splitlines() if ln.strip()]


def _read(rel: str) -> str:
    """文件内容，取当前执法面（暂存面读暂存 blob）。"""
    if jg.staged_scope():
        return jg.read_index_doc(ROOT, rel)
    return (ROOT / rel).read_text(encoding="utf-8")


def _config_files(suffixes: set[str]) -> list[str]:
    """config/ 下指定扩展名的文件清单（相对路径），取当前执法面。"""
    if jg.staged_scope():
        return sorted(f for f in jg.index_files(ROOT, "config/") if Path(f).suffix in suffixes)
    return sorted(p.relative_to(ROOT).as_posix() for ext in suffixes for p in CONFIG_DIR.rglob(f"*{ext}"))


def _known_plugin_ids() -> set[str]:
    """已知插件面 = git 跟踪 plugin.json 的 id ∪ 目录名。"""
    import json

    ids: set[str] = set()
    for rel in _tracked(*PLUGIN_MANIFEST_GLOBS):
        if not rel.startswith("plugins/") or not rel.endswith("plugin.json"):
            continue
        try:
            manifest = json.loads(_read(rel))
        except (json.JSONDecodeError, OSError, RuntimeError):
            continue
        pid = manifest.get("id")
        if pid:
            ids.add(str(pid))
        ids.add(Path(rel).parent.name)
    return ids


def _known_skill_names() -> set[str]:
    """技能权威源并集 = git 跟踪的仓根 skills/*/SKILL.md ∪ 出厂模式包
    plugins/shared/mode_*/skills/*/SKILL.md（与 workspace_lifecycle
    _skill_sources 的 dev 侧源同口径；用户根 skills/ 是装机补种通道，不是
    PR 阶段可引用的新增源——包内没有的引用装到真用户机上必然悬空）。"""
    return {Path(rel).parent.name for rel in _tracked(*SKILL_INDEX_GLOBS)}


def _skill_ref_violations(text: str, rel: Path, known: set[str]) -> list[str]:
    """单文件技能引用悬空清单（整行注释与通配形态不入扫）。"""
    found: list[str] = []
    for i, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        for m in SKILL_REF_RE.finditer(line):
            name = m.group(1)
            if name not in known:
                found.append(f"技能索引引用悬空（权威源无实体）: {rel}:{i} :: {m.group(0)}")
    return found


def main() -> int:
    import yaml

    errors: list[str] = []
    yaml_files = _config_files({".yaml"})
    if not yaml_files:
        print("config-static: config/ 下无 yaml（异常，fail-closed）。")
        return 1
    known_skills: set[str] | None = None
    text_files = _config_files(SKILL_REF_EXTS)
    try:
        for tf in text_files:
            try:
                text = _read(tf)
            except (OSError, UnicodeDecodeError) as exc:
                errors.append(f"文本读取失败: {tf}: {exc}")
                continue
            if known_skills is None:
                known_skills = _known_skill_names()
            errors.extend(_skill_ref_violations(text, Path(tf), known_skills))
        for yf in yaml_files:
            try:
                text = _read(yf)
                data = yaml.safe_load(text)
            except (OSError, yaml.YAMLError) as exc:
                errors.append(f"yaml 解析失败: {yf}: {exc}")
                continue
            if Path(yf).parent.name == "pipelines" and isinstance(data, dict):
                known = _known_plugin_ids()
                for m in STEP_NAME_RE.finditer(text):
                    step = m.group(1)
                    # pipeline_xxx 形态：目录名带 pipeline_ 前缀的插件，或 id 即该名
                    if step not in known:
                        errors.append(f"管道步骤引用未知插件: {yf} :: {step}")
    except RuntimeError as exc:
        print(f"config-static: 环境不可判：{exc}", file=sys.stderr)
        return 2

    if errors:
        print(f"config-static: {len(errors)} 项违规：", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1
    face = "暂存面" if jg.staged_scope() else "磁盘"
    print(
        f"config-static: 通过（{len(yaml_files)} 个 yaml 可解析，管道步骤引用与"
        f"技能索引引用（{len(text_files)} 文件，判定源={face}）全部存在）。"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
