#!/usr/bin/env python3
# @feature: FP-DOCS 文档体系
"""skill-judgment-system 共享闸库（内联自包含版）。

本模块内联自统一判断体系的共享闸库原版（本仓 scripts/judgment_gate.py），
裁剪为六个 P0 检查器的用面子集并做一处移植语义改动：**根目录 = 运行时
工作目录（cwd）**，不再从文件位置反推——检查器复制到目标项目后，在项目
根目录执行即以该项目为扫描对象（可移植性的锚点改动）。

只依赖 python3 标准库 + git，不 import 任何宿主项目模块。

CLI 契约（包内每个 check_*.py 必须遵守）：
    python3 check_<name>.py                 # 门禁：绿=0 红=1 环境错=2
    python3 check_<name>.py --json          # 机器可读结果（违例列表+路径）
    python3 check_<name>.py --init-baseline # 打印当前基线值（棘轮初始化）

棘轮模型（存量违例不阻断、只减不增）：
- 计数棘轮：基线文件含 ``<key>: <count>`` 行，当前计数 > 基线 → 红；
- 豁免行：基线文件含裸路径行（可带 ``# 归因`` 注释）→ 该路径上的违例从
  执法面剔除（存量 final 漂移等历史遗留的登记位）；
- 基线缺位/非法 = fail-closed（退出码 2），不留「无基线即放行」的口子。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

#: 新体系文档类型枚举（FP-DOCS AC-1：type ∈ {feature, record}）。
DOC_TYPES_NEW = frozenset({"feature", "record"})
#: 记录状态枚举（FP-DOCS AC-4：六态，含新体系引入的 final）。
DOC_STATUSES = frozenset({"draft", "active", "final", "superseded", "archived", "deprecated"})
#: 功能点文档必备二级节（FP-DOCS AC-2）。
FEATURE_REQUIRED_SECTIONS = ("说明", "AC")
#: 功能点文档禁设二级节（FP-DOCS AC-2：范围/约束/决策/真值指针）。
FEATURE_FORBIDDEN_SECTIONS = ("范围", "约束", "决策", "真值指针")

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?\r?\n)?---[ \t]*(?:\r?\n|$)", re.S)
_H2_RE = re.compile(r"^##\s+(.+?)\s*#*\s*$", re.M)


# ── frontmatter ──────────────────────────────────────────────────────────


def parse_frontmatter(text: str) -> dict[str, str] | None:
    """解析 ``---`` 围栏 frontmatter 为扁平 dict（行式 ``key: value``）。

    无围栏返回 None（与「有 fm 但字段缺失」区分开——前者归归属检查管，
    后者归类型/状态枚举检查管）；空围栏（``---\\n---``）返回空 dict。
    """
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return None
    fields: dict[str, str] = {}
    body = m.group(1) or ""
    for raw in body.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip().strip('"').strip("'")
    return fields


def split_frontmatter(text: str) -> tuple[dict[str, str] | None, str]:
    """拆分 frontmatter 与正文：返回 (fields|None, body)。fields 判定与正文
    提取同源一次完成（必备节/禁设节检查只看正文，不看 frontmatter 区）。"""
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return None, text
    fields: dict[str, str] = {}
    for raw in (m.group(1) or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip().strip('"').strip("'")
    return fields, text[m.end():]


def h2_titles(text: str) -> list[str]:
    """提取全部二级标题文本（``## 标题`` → ``标题``），供节存在性检查。"""
    return [m.group(1) for m in _H2_RE.finditer(text)]


def strip_code_fences(text: str) -> str:
    """剥离 ``` 围栏块（写法示例里的 ``## 范围`` 不是节标题）。"""
    out: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return "\n".join(out)


# ── git 跟踪面 ───────────────────────────────────────────────────────────


def git_tracked(root: Path) -> list[str]:
    """git 跟踪文件清单（相对路径，POSIX 化；quotepath 关闭防中文转义）。

    git 不可用抛 RuntimeError——调用方决定回退（磁盘枚举）还是报环境错。
    """
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=off", "ls-files"],
            cwd=str(root), capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"git ls-files 不可用: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "git ls-files failed")
    return [ln.strip().replace("\\", "/") for ln in proc.stdout.splitlines() if ln.strip()]


def tracked_docs(root: Path) -> list[str]:
    """docs/ 管理范围跟踪清单：``docs/**``（working 不在此排除——归属/TTL
    检查各自按需过滤）。"""
    return sorted(f for f in git_tracked(root) if f.startswith("docs/"))


def doc_md_files(root: Path) -> list[str]:
    """docs/ 下全部 .md（磁盘枚举，含未提交新件——CI/手动上下文的全树执法面），
    排除 docs/working/（临时区不在文档体系内）。"""
    docs = root / "docs"
    if not docs.is_dir():
        return []
    out: list[str] = []
    for p in docs.rglob("*.md"):
        rel = p.relative_to(root).as_posix()
        if rel.startswith("docs/working/"):
            continue
        out.append(rel)
    return sorted(out)


def index_files(root: Path, prefix: str = "docs/") -> list[str]:
    """git index（暂存面）跟踪文件清单 ∩ prefix（= 本次提交后将被存在的文件集）。

    pre-commit hook 场景的执法面：只看提交后状态——未跟踪散件不进面
    （不阻断与 docs 无关的提交），已暂存删除的文件随之离面。检查器
    ``--staged`` 模式统一经此取面。prefix 为空 = 不限前缀（全 index）。
    git 不可用抛 RuntimeError（调用方翻译为环境错 2，fail-closed）。
    """
    cmd = ["git", "-c", "core.quotepath=off", "ls-files", "--cached"]
    if prefix:
        cmd += ["--", prefix]
    proc = subprocess.run(
        cmd,
        cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False, timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "git ls-files --cached failed")
    return sorted(ln.strip().replace("\\", "/") for ln in proc.stdout.splitlines() if ln.strip())


def read_index_doc(root: Path, rel: str) -> str:
    """读 git index（stage 0）中某文件的内容——与暂存内容精确一致，未暂存的
    工作区改动不进判定。不可读抛 RuntimeError（fail-closed → 环境错 2）。"""
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=off", "show", f":{rel}"],
        cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False, timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"index blob 不可读: {rel}: {proc.stderr.strip()}")
    return proc.stdout


def index_has(root: Path, rel: str) -> bool:
    """路径是否在 git index（暂存面）内——「首次生成、尚未入库」与「读失败」的
    分界：前者是合法的空面，后者由 read_index_doc 抛 RuntimeError。"""
    return rel in set(index_files(root, ""))


def now_epoch() -> int:
    """当前 epoch 秒。测试可经 ``setattr(mod, "now_epoch", ...)`` 注入 fake clock
    （时序打桩走模块命名空间，不改全局 time.monotonic/time.time）。"""
    return int(time.time())


def read_doc(root: Path, rel: str) -> str:
    return (root / rel).read_text(encoding="utf-8", errors="replace")


def git_file_times(root: Path, pathspecs: list[str]) -> dict[str, int]:
    """路径集内每个文件的最后一次提交时间（epoch 秒）。

    单次 ``git log --format=%ct --name-only`` 批量收集（逐文件起子进程在千文件
    面上不可接受）。输出形态：时间戳行、空行、文件名行……——空行是
    commit 边界噪音，**不重置**当前时间戳（重置会把全部文件名丢掉）。
    文件无提交史时不入返回 dict。
    """
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=off", "log", "--format=%ct", "--name-only", "--no-renames", "--", *pathspecs],
        cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False, timeout=120,
    )
    if proc.returncode != 0:
        # 未生分支（还没有任何提交）：无历史可言，返回空（不判龄、不报环境错）——
        # pre-commit hook 在首次提交时运行，这里若报错会把种子提交永久锁死。
        if "does not have any commits yet" in (proc.stderr or ""):
            return {}
        raise RuntimeError(proc.stderr.strip() or "git log failed")
    times: dict[str, int] = {}
    current: int | None = None
    for line in proc.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue  # commit 边界空行，不是重置信号
        if stripped.isdigit():
            current = int(stripped)
            continue
        if current is not None:
            rel = stripped.replace("\\", "/")
            if rel not in times or current > times[rel]:
                times[rel] = current
    return times


def git_commit_blobs(root: Path, pathspecs: list[str]) -> dict[str, list[tuple[int, str]]]:
    """路径集内每个文件的 blob 历史 ``path -> [(commit_ts, blob_sha), ...]``（时间升序）。

    供 final 不可变检查（FP-DOCS AC-4）：找到文件第一次变 final 的提交，
    其后任何 blob 变化即漂移。单次 ``git log --raw`` 批量收集。
    """
    cmd = [
        "git", "-c", "core.quotepath=off", "log", "--format=%x00%ct",
        "--raw", "--abbrev=40", "--no-renames", "--", *pathspecs,
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False, timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "git log --raw failed")
    history: dict[str, list[tuple[int, str]]] = {}
    current: int | None = None
    for line in proc.stdout.splitlines():
        if line.startswith("\x00"):
            current = int(line[1:].strip() or 0)
            continue
        if current is None or "\t" not in line:
            continue
        meta, _, path = line.rpartition("\t")
        cols = meta.split()
        if len(cols) < 4 or not cols[0].startswith(":"):
            continue
        sha = cols[3]
        rel = path.strip().replace("\\", "/")
        history.setdefault(rel, []).append((current, sha))
    for entries in history.values():
        entries.sort()
    return history


def blob_sha_of_worktree(root: Path, rel: str) -> str | None:
    """工作区文件内容的 git blob sha（``git hash-object``），供与历史 blob 比对。"""
    proc = subprocess.run(
        ["git", "hash-object", "--", rel],
        cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False, timeout=30,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


# ── 违例与扫描结果 ───────────────────────────────────────────────────────


@dataclass
class Violation:
    """一条违例：路径、行号（0=文件级）、类别、描述、执法级别。"""

    path: str
    kind: str
    message: str
    severity: str = "block"
    line: int = 0

    def format(self) -> str:
        loc = self.path if not self.line else f"{self.path}:{self.line}"
        return f"[{self.severity}] {loc} {self.kind}: {self.message}"


@dataclass
class ScanResult:
    """一次扫描的完整结果（JSON 输出与门禁判定共用同一份）。"""

    checker: str
    scanned: int = 0
    violations: list[Violation] = field(default_factory=list)
    extra: dict = field(default_factory=dict)

    def to_json_dict(self) -> dict:
        by_sev: dict[str, int] = {}
        for v in self.violations:
            by_sev[v.severity] = by_sev.get(v.severity, 0) + 1
        return {
            "schema": "judgment-gate/1",
            "checker": self.checker,
            "scanned": self.scanned,
            "counts": by_sev,
            "violations": [
                {"path": v.path, "line": v.line, "kind": v.kind, "severity": v.severity, "message": v.message}
                for v in self.violations
            ],
            "extra": self.extra,
        }


# ── 基线棘轮 ─────────────────────────────────────────────────────────────


def parse_baseline(text: str) -> tuple[dict[str, int], set[str]]:
    """基线文本 → (计数表, 豁免路径集)。

    ``key: count`` 行入计数表；裸路径行（可带 ``# 归因``）入豁免集。
    """
    counts: dict[str, int] = {}
    exempt: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.fullmatch(r"([A-Za-z0-9_\-]+):\s*(\d+)", line)
        if m:
            counts[m.group(1)] = int(m.group(2))
            continue
        path_part = line.split("#", 1)[0].strip()
        if path_part:
            exempt.add(path_part)
    return counts, exempt


def load_baseline(root: Path, baseline_file: str) -> tuple[dict[str, int], set[str]] | None:
    """读基线文件；缺位/不可读返回 None（调用方 fail-closed 退出 2）。"""
    path = root / baseline_file
    if not path.is_file():
        return None
    try:
        return parse_baseline(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None


# ── CLI 框架 ─────────────────────────────────────────────────────────────


def add_standard_args(parser: argparse.ArgumentParser) -> None:
    """挂 CLI 契约标准参数：--json / --init-baseline / --staged。"""
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON 结果")
    parser.add_argument("--init-baseline", action="store_true", help="打印当前基线值（棘轮初始化）")
    parser.add_argument(
        "--staged", action="store_true",
        help="暂存面档：只判 git index（提交后将被存在的文件集，内容读暂存 blob）；pre-commit hook 场景用",
    )


def emit_json(result: ScanResult) -> None:
    print(json.dumps(result.to_json_dict(), ensure_ascii=False, indent=2))


def gate_exit(
    result: ScanResult,
    *,
    baseline_file: str,
    count_key: str | None = None,
    keys_by_kind: dict[str, str] | None = None,
    root: Path | None = None,
    json_flag: bool = False,
) -> int:
    """统一门禁收尾：豁免剔除 → 基线比对 → 三态退出码。

    - block 级违例：豁免路径上的剔除；剩余 > 0 → 红（1）；
    - 计数棘轮：非 block 违例总数 > 基线计数键 → 红（1）（豁免路径已剔除；
      keys_by_kind 覆盖的 kind 按类比对，其 block 存量可经基线吸收）；
    - 基线缺位/非法 → 环境错（2），fail-closed。
    """
    root = root if root is not None else Path.cwd()
    baseline = load_baseline(root, baseline_file)
    if baseline is None:
        print(f"{result.checker}: 基线缺位或非法: {baseline_file}（fail-closed，--init-baseline 取当前值）", file=sys.stderr)
        return 2
    counts, exempt = baseline
    base_val = 0
    if count_key is not None:
        got = counts.get(count_key)
        if got is None:
            print(f"{result.checker}: 基线缺计数键 {count_key}（fail-closed）", file=sys.stderr)
            return 2
        base_val = got

    enforced = [v for v in result.violations if v.path not in exempt]
    # kind 被 keys_by_kind 覆盖的违例由计数棘轮管辖（block 存量可经基线吸收），
    # 不进硬阻断面；硬阻断只抓 keys_by_kind 之外的 block（如非法 status、缺必备节）。
    ratchet_kinds = set(keys_by_kind or {})
    blocks = [v for v in enforced if v.severity == "block" and v.kind not in ratchet_kinds]
    ratchet_count = sum(1 for v in enforced if v.severity != "block")
    by_kind: dict[str, int] = {}
    if keys_by_kind:
        for v in enforced:
            by_kind[v.kind] = by_kind.get(v.kind, 0) + 1
    kind_over: dict[str, tuple[int, int]] = {}
    for kind, key in (keys_by_kind or {}).items():
        kbase = counts.get(key)
        if kbase is None:
            print(f"{result.checker}: 基线缺计数键 {key}（fail-closed）", file=sys.stderr)
            return 2
        if by_kind.get(kind, 0) > kbase:
            kind_over[kind] = (by_kind[kind], kbase)
    ratchet_over = (count_key is not None and ratchet_count > base_val) or bool(kind_over)

    if json_flag:
        # CLI 契约：--json 时 stdout 必须是纯 JSON（人类摘要不上 stdout，红绿由退出码表达）
        if count_key is not None:
            result.extra["baseline"] = {count_key: base_val}
        elif keys_by_kind:
            result.extra["baseline"] = {key: counts.get(key) for key in keys_by_kind.values()}
        else:
            result.extra["baseline"] = {"exempt": len(exempt)}
        result.extra["ratchet_count"] = ratchet_count
        emit_json(result)
        return 1 if (blocks or ratchet_over) else 0
    if blocks:
        print(f"{result.checker}: {len(blocks)} 项 block 违例：")
        for v in blocks[:20]:
            print(f"  {v.format()}")
        if len(blocks) > 20:
            print(f"  … 其余 {len(blocks) - 20} 项见 --json")
        return 1
    if kind_over:
        for kind, (now, kbase) in kind_over.items():
            print(f"{result.checker}: 棘轮超线 [{kind}] {now} > 基线 {kbase}（只减不增）")
        return 1
    if count_key is not None and ratchet_count > base_val:
        print(f"{result.checker}: 棘轮超线 {ratchet_count} > 基线 {base_val}（只减不增）")
        for v in enforced[:20]:
            if v.severity != "block":
                print(f"  {v.format()}")
        return 1
    if count_key is not None:
        tail = f"，违例 {ratchet_count}/{base_val}"
    elif keys_by_kind:
        tail = "，" + "；".join(f"{k} {by_kind.get(k, 0)}/{counts.get(key)}" for k, key in keys_by_kind.items())
    else:
        tail = f"，豁免存量 {len(exempt)}"
    print(f"{result.checker}: 通过（扫描 {result.scanned}{tail}，block 0）")
    return 0
