#!/usr/bin/env python3
# @feature: FP-0.2.〇 文档 frontmatter 强制闸
"""新增文档 frontmatter 强制闸（提案 P-01 / E2-1 / E0-29、30）。

执法面：变更集中**新增**的 docs/**.md 必带三字段 frontmatter——doc_id/type/status，
枚举真值单源 = graph_model（DOC_ID_RE/DOC_TYPES/DOC_STATUSES），解析复用
parse_frontmatter（零 PyYAML）。存量不回填（方案已裁）：新增件缺 fm 即红；**被修改**
的存量文档按全景图全量校验同一口径——有 frontmatter 的做完整结构校验（未知字段 /
枚举 / 类型-状态矩阵），无 fm 的属渐进补齐中间态不拦（V-D-12：增量改造把 graph-check
移出提交通道后，「改坏存量文档结构」必须在提交那一刻被拦回来，判定仍单源
graph_check.frontmatter_findings，不另写第二套）。

``docs/decisions/`` 自 2026-11-14（文档治理方案 D3 部分解除）起**不再豁免**：
新增决策件必带三字段且 ``type`` 必须为 ``record``——否则 supersede 链与 status 无从
机械审计。存量 479 件无 fm 按季度窗口收敛（每年 ≥30%），不设硬期限、不批量回填，
故缺 fm 红面仍只对新增件，存量红面恒为 0。

变更集口径：暂存区新增（git diff --cached --diff-filter=A）∪ 暂存区修改（
--diff-filter=M，V-D-12）∪ 基线范围新增（--base 或 GITHUB_BASE_REF 的
merge-base..HEAD，PR CI 复核）。提交通道子集模式（``AGENTOS_GATE_CHECK_SET_FILE``）
下，新增与修改都再交检查集过滤——集外的他人在途文档不拦任何人的提交；正文同样
取暂存 blob（``git show :<path>``）——文件集换了 index、正文却读磁盘，别人未暂存的
半成品改动照样进判定（ADR 2026-12-10-commit-channel-staged-scope）。刻意
**不做 HEAD^..HEAD 兜底**：多会话并行仓里会把他人上一笔提交的无 fm 文档
false red 到当前提交者头上。退出码 0=绿 / 1=红。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gate_neighborhood as gn  # noqa: E402 —— 检查集读取（提交通道子集模式的唯一契约）
import graph_check  # noqa: E402 —— frontmatter 结构校验单源（未知字段 / 类型-状态矩阵）
import graph_model as gm  # noqa: E402 —— 枚举真值单源

ROOT = Path(__file__).resolve().parent.parent
SCOPE_PREFIX = "docs/"
#: 决策层目录：不豁免，但要求 type 恒为 record（ADR 在新体系下归记录类）。
DECISIONS_PREFIX = "docs/decisions/"
#: 模板件不是文档实例（它自身演示三字段），不参与 type 归属执法。
TEMPLATE_FILES = frozenset({"docs/decisions/_TEMPLATE.md"})


def _git_new_files(args: list[str]) -> set[str]:
    try:
        out = subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return set()
    if out.returncode != 0:
        return set()
    return {p for p in out.stdout.decode("utf-8", "replace").split("\0") if p}


def staged_new() -> set[str]:
    return _git_new_files(["diff", "--cached", "--diff-filter=A", "--name-only", "-z"])


def staged_modified() -> set[str]:
    """暂存区被**修改**的已跟踪文件（diff-filter=M）：V-D-12 补位——改动前这道结构
    校验由提交通道里的 graph-check 承担，增量改造把它移出提交通道后此处接管。"""
    return _git_new_files(["diff", "--cached", "--diff-filter=M", "--name-only", "-z"])


def range_new(base: str) -> set[str]:
    if not base:
        return set()
    tip = base
    if not base.startswith(".."):
        mb = subprocess.run(
            ["git", "merge-base", base, "HEAD"],
            cwd=str(ROOT),
            capture_output=True,
            timeout=60,
            check=False,
        )
        if mb.returncode == 0:
            tip = mb.stdout.decode().strip()
    return _git_new_files(["diff", f"{tip}..HEAD", "--diff-filter=A", "--name-only", "-z"])


def in_scope(rel: str) -> bool:
    posix = rel.replace("\\", "/")
    return posix.startswith(SCOPE_PREFIX) and posix.endswith(".md")


def _read_doc(rel: str, *, staged_face: bool) -> str:
    """文档内容，取当前执法面：提交通道（检查集在位）读暂存 blob；CI / 手动读磁盘。"""
    if staged_face:
        proc = subprocess.run(
            ["git", "show", f":{rel}"], cwd=str(ROOT), capture_output=True, timeout=60, check=False
        )
        if proc.returncode != 0:
            raise OSError(f"暂存内容读取失败（git show 退出码 {proc.returncode}）")
        return proc.stdout.decode("utf-8", "replace")
    return (ROOT / rel).read_text(encoding="utf-8", errors="replace")


def check(rel: str, *, new: bool = True, staged_face: bool = False) -> str | None:
    """单文件校验：新增件三字段必带；被修改件按全景图同一口径（无 fm = 渐进补齐不拦）。

    ``staged_face``：正文取暂存 blob（提交通道）。返回错误描述（None=合法/豁免）。
    """
    try:
        text = _read_doc(rel, staged_face=staged_face)
    except OSError as exc:
        return f"{rel}: 不可读: {exc}"
    fields, _ = gm.parse_frontmatter(text)
    if not fields:
        if not new:
            return None  # 修改存量无 fm 文档 = 渐进补齐中间态（与全量 graph-check 同一跳法）
        return f"{rel}: 新增 docs 文档缺 frontmatter 三字段（doc_id/type/status，规范 §一）"
    doc_id = fields.get("doc_id", "")
    problems: list[str] = []
    if not doc_id:
        problems.append("缺 doc_id")
    elif not gm.DOC_ID_RE.match(doc_id):
        problems.append(f"doc_id 形态非法: {doc_id}（应为 YYYYMMDD-小写连字符串）")
    if fields.get("type", "") not in gm.DOC_TYPES:
        problems.append(f"type 非法或缺失: {fields.get('type', '')!r}（允许 {sorted(gm.DOC_TYPES)}）")
    if fields.get("status", "") not in gm.DOC_STATUSES:
        problems.append(f"status 非法或缺失: {fields.get('status', '')!r}（允许 {sorted(gm.DOC_STATUSES)}）")
    posix = rel.replace("\\", "/")
    if posix.startswith(DECISIONS_PREFIX) and posix not in TEMPLATE_FILES and fields.get("type") != "record":
        problems.append(f"docs/decisions/ 下新增件 type 必为 record，现 {fields.get('type', '')!r}（ADR 归记录类）")
    problems.extend(_structural(rel, fields))
    return f"{rel}: {'；'.join(problems)}" if problems else None


def _structural(rel: str, fields: dict[str, str]) -> list[str]:
    """未知字段 / 类型-状态矩阵——与全景图全量校验同一份判定（graph_check 单源）。

    全景图聚合是不占提交时间的必须全量件；自己新增的文档若 frontmatter 结构非法
    （如多出白名单外的字段），必须在提交那一刻被拦，不能等别人的下一次全量。
    """
    extra = sorted(set(fields) - gm.FRONTMATTER_FIELDS)
    meta = gm.DocMeta(
        doc_id=fields.get("doc_id", ""),
        type=fields.get("type", ""),
        status=fields.get("status", ""),
        path=rel,
        extra_fields=tuple(extra),
    )
    return graph_check.frontmatter_findings(meta, rel)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="新增/修改文档 frontmatter 强制闸")
    parser.add_argument(
        "--base", default=os.environ.get("GITHUB_BASE_REF", ""), help="基线分支（PR CI 复核用；缺省只查暂存区新增）"
    )
    args = parser.parse_args(argv)

    try:
        check_set = gn.load_check_set()
    except gn.CheckSetError as exc:
        print(f"doc-frontmatter: {exc}", file=sys.stderr)
        return 2
    staged_face = check_set is not None
    new_files = staged_new() if check_set is None else staged_new() & check_set
    modified_files = staged_modified() if check_set is None else staged_modified() & check_set
    range_files = range_new(args.base) if check_set is None else set()
    candidates = {rel for rel in (*new_files, *modified_files, *range_files) if in_scope(rel)}
    if not candidates:
        print("doc-frontmatter: 变更集无新增/修改的 docs 文档，绿")
        return 0
    errors = [
        e
        for rel in sorted(candidates)
        if (e := check(rel, new=rel not in modified_files, staged_face=staged_face))
    ]
    for line in errors:
        print(line)
    print(
        f"doc-frontmatter: 新增/修改 {len(candidates)} 件，{'全部合规' if not errors else f'{len(errors)} 件违规'}"
        "（新增三字段必带；修改件有 fm 即全结构校验，枚举见 docs/schemas/文档类型规范.md）"
    )
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
