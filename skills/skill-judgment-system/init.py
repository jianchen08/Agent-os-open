#!/usr/bin/env python3
# @feature: FP-DOCS 文档体系
"""skill-judgment-system 三模式初始化器。

用法（在目标项目根目录执行）：
    python3 init.py --new --type coding     # 空目录播种完整骨架
    python3 init.py --adopt                 # 老项目收编：扫存量、生成基线棘轮、补 frontmatter、装 hook
    python3 init.py --upgrade               # 只更新检查器与模板，不动项目自己的 AC

契约（docs/req/M-ENGINE/FP-DOCS/FP-DOCS.md AC-10）：
- --new 不能假设目标目录已有文档结构：已存在 docs/ 时拒绝（不破坏既有内容）；
- --adopt 不得阻断既有提交：frontmatter 三字段补齐（无 fm / 缺 status / 缺
  type 均补）+ 非法 status 原地 legalization（改写 draft，block 级不可入
  基线棘轮），存量违例全进基线（只减不增）；
- --upgrade 不得改动项目自己的 AC：只刷检查器、播种模板与索引。
零依赖：只 import python3 标准库；git 仅经子进程调用。
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
TEMPLATES = PACKAGE_ROOT / "templates"
CHECKERS_SRC = PACKAGE_ROOT / "checkers"

#: 检查器脚本（播种到 <项目>/scripts/，含共享闸库 _doc_gate.py）。
CHECKER_SCRIPTS = (
    "_doc_gate.py",
    "check_doc_types.py",
    "check_feature_doc_structure.py",
    "check_record_layout.py",
    "check_file_belonging.py",
    "check_working_ttl.py",
    "gen_doc_index.py",
)

#: 检查器 → 基线文件（--init-baseline 的输出即基线文件内容）。
BASELINE_BY_CHECKER = {
    "check_doc_types.py": ".github/doc-types-baseline.txt",
    "check_feature_doc_structure.py": ".github/feature-doc-structure-baseline.txt",
    "check_record_layout.py": ".github/record-layout-baseline.txt",
    "check_file_belonging.py": ".github/file-belonging-baseline.txt",
    "check_working_ttl.py": ".github/working-ttl-baseline.txt",
}

#: --new 全零基线（存量违例面为空）。
ZERO_BASELINES = {
    ".github/doc-types-baseline.txt": "old_types: 0\n",
    ".github/feature-doc-structure-baseline.txt": "forbidden_sections: 0\nfolder_mismatches: 0\nmissing_main_docs: 0\n",
    ".github/record-layout-baseline.txt": "layout_violations: 0\n",
    ".github/file-belonging-baseline.txt": "unclassified: 0\n",
    ".github/working-ttl-baseline.txt": "overdue: 0\n",
}

MARKER = ".github/judgment-system.json"
HOOK_TAG = "# skill-judgment-system pre-commit"

_FM_FENCE_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)", re.S)
#: frontmatter 必备三字段（与 check_doc_types REQUIRED_FIELDS 同口径）。
REQUIRED_FIELDS = ("doc_id", "type", "status")
#: 合法 status 六枚举（与 check_doc_types 侧 DOC_STATUSES 同口径）。
LEGAL_STATUSES = frozenset({"draft", "active", "final", "superseded", "archived", "deprecated"})


def _python() -> str:
    return sys.executable or "python3"


def _run(script: Path, *args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [_python(), str(script), *args],
        cwd=str(cwd), capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False, timeout=120,
    )


def is_git_repo(root: Path) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=str(root), capture_output=True, text=True, check=False, timeout=30,
    )
    return proc.returncode == 0


def git_init(root: Path) -> int:
    proc = subprocess.run(
        ["git", "init", "-q"], cwd=str(root),
        capture_output=True, text=True, check=False, timeout=60,
    )
    return proc.returncode


def _hook_interpreter(existing: str) -> str:
    """既有 hook 的解释器名；无 shebang 视为 sh（git 默认以 sh 执行 hook）。"""
    if not existing.startswith("#!"):
        return "sh"
    tokens = existing.split("\n", 1)[0][2:].split()
    if tokens and tokens[0].endswith("env"):
        tokens = tokens[1:]
    return (tokens[-1].rpartition("/")[2] if tokens else "") or "sh"


def write_hook(root: Path) -> None:
    """安装 pre-commit：无既有 hook 写模板；有则把本包检查块**前置插入**——
    既有 hook 常以无条件 ``exit 0`` 结尾，追加在其后永不可达（静默失效）；
    前置保证本包闸先跑，不通过即阻断，通过才落到既有逻辑。
    既有 hook 非 sh 解释器（python/bash 等）时不改写（sh 语法块混入会损坏
    宿主脚本）——跳过安装并显式告知手动集成路径，不静默。"""
    hooks = root / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    target = hooks / "pre-commit"
    template = TEMPLATES.joinpath("hooks", "pre-commit").read_text(encoding="utf-8")
    if not target.is_file():
        target.write_text(template, encoding="utf-8")
    else:
        existing = target.read_text(encoding="utf-8", errors="replace")
        if HOOK_TAG in existing:
            return  # 已装过：幂等
        if _hook_interpreter(existing) != "sh":
            print(
                f"init: 警告: 既有 pre-commit 为 {_hook_interpreter(existing)} 脚本，未自动集成判断闸——"
                "请在该脚本中自行调用 scripts/hooks/pre-commit（见 SKILL.md）",
                file=sys.stderr,
            )
            return
        lines = template.splitlines()
        body = "\n".join(lines[1:]).strip("\n")  # 去掉模板 shebang，块随宿主脚本执行
        if existing.startswith("#!"):
            shebang, _, rest = existing.partition("\n")
            merged = f"{shebang}\n\n{body}\n\n{rest}"
        else:
            merged = f"{body}\n\n{existing}"
        target.write_text(merged, encoding="utf-8")
    try:
        target.chmod(0o755)
    except OSError as exc:
        # 非静默：chmod 失败 = hook 不可执行 = git 静默跳过闸；收编必须让用户知道。
        print(f"init: 警告: pre-commit 不可执行（chmod 失败: {exc}）——请手动 chmod +x", file=sys.stderr)


def write_marker(root: Path, project_type: str) -> None:
    marker_path = root / MARKER
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    data = {"tool": "skill-judgment-system", "version": 1, "project_type": project_type}
    marker_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_marker(root: Path) -> dict | None:
    marker_path = root / MARKER
    if not marker_path.is_file():
        return None
    try:
        return json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def seed_scripts(root: Path) -> None:
    """播种检查器到 <项目>/scripts/（字节级复制，项目凭自己的副本运转）。"""
    dest = root / "scripts"
    dest.mkdir(parents=True, exist_ok=True)
    for name in CHECKER_SCRIPTS:
        shutil.copy2(CHECKERS_SRC / name, dest / name)


def seed_docs_skeleton(root: Path, project_type: str) -> None:
    """播种 docs/ 骨架：功能点模板 + 记录模板 + 项目总纲 + working 临时区 + .gitignore。"""
    for src_rel, dst_rel in (
        ("docs/req/_FEATURE/_FEATURE.md", "docs/req/_FEATURE/_FEATURE.md"),
        ("docs/records/2000-01/sample-record.md", "docs/records/2000-01/sample-record.md"),
        ("docs/working/.gitkeep", "docs/working/.gitkeep"),
        ("docs/.gitignore", "docs/.gitignore"),
    ):
        dst = root / dst_rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(TEMPLATES / src_rel, dst)
    proj_dst = root / "docs" / "PROJECT" / project_type / f"{project_type}.md"
    proj_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(TEMPLATES / "project" / project_type / "PROJECT.md", proj_dst)


def write_baselines(root: Path, contents: dict[str, str]) -> None:
    for rel, text in contents.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def generate_index(root: Path) -> bool:
    """经播种副本重生成 docs/INDEX.md；播种副本缺失时用包内检查器兜底。"""
    script = root / "scripts" / "gen_doc_index.py"
    if not script.is_file():
        script = CHECKERS_SRC / "gen_doc_index.py"
    proc = _run(script, "--write", cwd=root)
    return proc.returncode == 0


def project_types() -> list[str]:
    base = TEMPLATES / "project"
    return sorted(p.name for p in base.iterdir() if p.is_dir()) if base.is_dir() else []


# ── frontmatter 补齐（--adopt）───────────────────────────────────────────


def _slug_doc_id(stem: str) -> str:
    keep = [c if (c.isalnum() and c.isascii()) or c in "-_" else "-" for c in stem.strip().lower()]
    slug = "".join(keep).strip("-") or "doc"
    return f"legacy-{slug}"


def _existing_fields(body: str) -> dict[str, str]:
    """fm 体内 ``key: value`` 行 → 扁平 dict（引号剥离）。"""
    fields: dict[str, str] = {}
    for raw in body.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip().strip('"').strip("'")
    return fields


def _missing_fields(fields: dict[str, str], stem: str) -> list[str]:
    """必备三字段缺什么补什么（含 fm 存在但缺 status/type 的遗留形态——
    收编后 check_doc_types 的 fm 完整性闸是 block，缺字段会阻断既有提交）。"""
    missing: list[str] = []
    if not fields.get("doc_id"):
        missing.append(f"doc_id: {_slug_doc_id(stem)}")
    if not fields.get("type"):
        missing.append("type: record")
    if not fields.get("status"):
        missing.append("status: draft")
    return missing


def _replace_illegal_status(body: str, eol: str) -> tuple[str, bool]:
    """fm 体内非法（或空值）status 原地 legalization 改写为 draft。返回 (新 body, 是否改写)。

    非法 status 是 block 级违例、不可入基线棘轮——放任即收编后阻断既有提交
    （违反 AC-10「老项目不阻」），故 adopt 统一 legalization 并计数报告。"""
    out: list[str] = []
    changed = False
    for line in body.splitlines():
        stripped = line.strip()
        if not changed and stripped.startswith("status:"):
            value = stripped.partition(":")[2].strip().strip('"').strip("'")
            if value not in LEGAL_STATUSES:
                out.append("status: draft")
                changed = True
                continue
        out.append(line)
    return eol.join(out), changed


def backfill_frontmatter(root: Path) -> tuple[int, int]:
    """docs/ 下补齐 frontmatter（working 与生成物除外）。返回 (补整份 fm 数, 补字段/纠 status 数)。

    - 无 fm → 补 ``doc_id/type/status`` 三字段，原正文原样保留（追加在 fm 后）；
    - 有 fm → 补缺失字段（插入到围栏末尾）；非法/空值 status 原地 legalization
      改写为 draft（block 级不可入基线，放任即收编后阻断既有提交，违反 AC-10）；
      其余已有字段字节不动。
    """
    docs = root / "docs"
    filled = patched = 0
    if not docs.is_dir():
        return filled, patched
    for p in sorted(docs.rglob("*.md")):
        rel = p.relative_to(root).as_posix()
        if rel.startswith("docs/working/") or rel == "docs/INDEX.md":
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        eol = "\r\n" if "\r\n" in text[:200] else "\n"
        m = _FM_FENCE_RE.match(text)
        if m is None:
            fm = eol.join(("---", f"doc_id: {_slug_doc_id(p.stem)}", "type: record", "status: draft", "---", ""))
            p.write_text(fm + eol + text, encoding="utf-8", newline="")
            filled += 1
            continue
        body = m.group(1)
        body, legalized = _replace_illegal_status(body, eol)
        missing = _missing_fields(_existing_fields(body), p.stem)
        if not missing and not legalized:
            continue
        new_body = body + "".join(f"{eol}{line}" for line in missing)
        new_text = f"---{eol}{new_body}{eol}---{eol}{text[m.end():]}"
        p.write_text(new_text, encoding="utf-8", newline="")
        patched += 1
    return filled, patched


# ── 三模式 ───────────────────────────────────────────────────────────────


def mode_new(root: Path, project_type: str) -> int:
    if project_type not in project_types():
        known = ", ".join(project_types())
        print(f"init: 未知项目类型 {project_type!r}（可选：{known}）", file=sys.stderr)
        return 1
    if (root / "docs").exists():
        print("init: 目标目录已存在 docs/——--new 只用于空目录播种（老项目请用 --adopt）", file=sys.stderr)
        return 1
    if not is_git_repo(root) and git_init(root) != 0:
        print("init: git init 失败（git 不可用？）", file=sys.stderr)
        return 2
    seed_docs_skeleton(root, project_type)
    seed_scripts(root)
    write_baselines(root, ZERO_BASELINES)
    if not generate_index(root):
        print("init: docs/INDEX.md 生成失败", file=sys.stderr)
        return 1
    write_hook(root)
    write_marker(root, project_type)
    print(f"init: 骨架已播种（type={project_type}）。下一步：python3 scripts/gen_doc_index.py 验证索引。")
    return 0


def mode_adopt(root: Path, project_type: str) -> int:
    if not is_git_repo(root):
        print("init: --adopt 需要 git 仓（基线 TTL 依赖提交时间）；先 git init 再收编", file=sys.stderr)
        return 2
    filled, patched = backfill_frontmatter(root)
    seed_scripts(root)
    write_hook(root)
    write_marker(root, project_type)
    gitignore = root / "docs" / ".gitignore"
    if not gitignore.is_file():
        gitignore.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(TEMPLATES / "docs" / ".gitignore", gitignore)
    baselines = {}
    for script, rel in BASELINE_BY_CHECKER.items():
        proc = _run(root / "scripts" / script, "--init-baseline", cwd=root)
        if proc.returncode != 0:
            print(f"init: 基线生成失败 {script}: {proc.stdout}{proc.stderr}", file=sys.stderr)
            return 2
        baselines[rel] = proc.stdout if proc.stdout.endswith("\n") else proc.stdout + "\n"
    write_baselines(root, baselines)
    generate_index(root)
    print(f"init: 收编完成（补 frontmatter {filled} 份、补缺失字段/纠非法 status {patched} 处；存量违例已入基线棘轮）。")
    return 0


def mode_upgrade(root: Path, project_type: str) -> int:
    marker = read_marker(root)
    if marker is None:
        print("init: 未检出播种标记（--upgrade 只用于已播种项目；新项目用 --new，老项目用 --adopt）", file=sys.stderr)
        return 1
    actual_type = marker.get("project_type") or project_type
    seed_scripts(root)  # 检查器刷回包内当前版本（项目 AC 与基线不碰）
    seed_docs_skeleton(root, actual_type)  # 播种模板刷回包内当前版本
    missing_baselines = {rel: text for rel, text in ZERO_BASELINES.items() if not (root / rel).is_file()}
    write_baselines(root, missing_baselines)
    generate_index(root)
    write_hook(root)
    write_marker(root, actual_type)
    print(f"init: 升级完成（检查器与模板已刷新；项目 AC 与基线进度未动，type={actual_type}）。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="skill-judgment-system 初始化器（--new / --adopt / --upgrade）")
    parser.add_argument("--new", action="store_true", help="空目录播种完整骨架")
    parser.add_argument("--adopt", action="store_true", help="老项目收编：基线棘轮 + 补 frontmatter + hook")
    parser.add_argument("--upgrade", action="store_true", help="只更新检查器与模板，不动项目 AC")
    parser.add_argument("--type", default="coding", help="项目类型（--new 用）：coding / godot / writing / research")
    ns = parser.parse_args(argv)
    modes = [name for name in ("new", "adopt", "upgrade") if getattr(ns, name)]
    if len(modes) != 1:
        parser.error("必须且只能选一个模式：--new / --adopt / --upgrade")
    root = Path.cwd()
    try:
        if ns.new:
            return mode_new(root, ns.type)
        if ns.adopt:
            return mode_adopt(root, ns.type)
        return mode_upgrade(root, ns.type)
    except RuntimeError as exc:
        print(f"init: 环境错: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
