#!/usr/bin/env python3
# @feature: FP-DOCS 文档体系
"""统一判断体系检查器 · 共享基础设施（零 AgentOS 依赖）。

设计真值：docs/req/M-ENGINE/FP-DOCS/FP-DOCS.md AC-9（检查器 CLI 契约统一）。
本模块是 D 区 P0 十个检查器的公共底座——frontmatter 解析、git 跟踪面枚举、
AC 判定条件表解析、基线棘轮、三态退出码与 JSON 输出全部单源在此，
检查器本体只写各自的判定逻辑。**只依赖 python3 标准库 + git**，
不 import 内核/插件/共享库任何模块（可移植性前提：检查器可搬去别的项目、
被别的 agent 直接调用）。

CLI 契约（每个 check_*.py 必须遵守，check_cli_contract.py 审计）：
    python scripts/check_<name>.py                # 门禁：绿=0 红=1 环境错=2
    python scripts/check_<name>.py --json         # 机器可读结果（违例列表+路径）
    python scripts/check_<name>.py --init-baseline  # 打印当前基线值（棘轮初始化）
    python scripts/check_<name>.py --staged       # 暂存面档（提交通道场景）

两档执法面（FP-DOCS AC-9；技能包 ``checkers/_doc_gate.py`` 是本节的自包含内联版）：
- 全树档（默认）：磁盘枚举工作区文件——CI（干净检出）、手动巡检、``--init-baseline``
  摸底；
- 暂存面档：git index = 本次提交后将被存在的文件集，内容读暂存 blob——提交通道。
  未跟踪散件与未暂存改动不进判定：共享工作树里别人的在途文件不阻断本次提交。
档位解析：显式 ``--staged`` > env ``AGENTOS_GATE_STAGED`` > 提交通道检查集旋钮
（``AGENTOS_GATE_CHECK_SET_FILE``）在位。枚举 / 读文件 / 载体存在性 / 函数可解析
全部经同一档位（:func:`staged_scope`），检查器本体不各写一套。

棘轮模型（存量违例不阻断、只减不增）：
- 计数棘轮：基线文件含 ``<key>: <count>`` 行，当前计数 > 基线 → 红；
- 豁免行：基线文件含裸路径行（可带 ``# 归因`` 注释）→ 该路径上的 block 级
  违例从执法面剔除（存量 final 漂移等历史遗留的登记位）；
- 基线缺位/非法 = fail-closed（退出码 2），不留「无基线即放行」的口子。
"""

from __future__ import annotations

import argparse
import atexit
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: 新体系文档类型枚举（FP-DOCS AC-1：type ∈ {feature, record}）。
DOC_TYPES_NEW = frozenset({"feature", "record"})
#: 记录状态枚举（FP-DOCS AC-4：六态，含新体系引入的 final）。
DOC_STATUSES = frozenset({"draft", "active", "final", "superseded", "archived", "deprecated"})
#: AC 判定条件执行者枚举（FP-JUDGMENT AC-2）。
AC_EXECUTORS = frozenset({"代码", "模型", "人类"})
#: AC 判定条件阻断级别枚举（FP-JUDGMENT AC-2）。
AC_SEVERITIES = frozenset({"block", "warn", "ratchet"})
#: 功能点文档必备二级节（FP-DOCS AC-2）。
FEATURE_REQUIRED_SECTIONS = ("说明", "AC")
#: 功能点文档禁设二级节（FP-DOCS AC-2：范围/约束/决策/真值指针）。
FEATURE_FORBIDDEN_SECTIONS = ("范围", "约束", "决策", "真值指针")

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?\r?\n)?---[ \t]*(?:\r?\n|$)", re.S)
_H2_RE = re.compile(r"^##\s+(.+?)\s*#*\s*$", re.M)
_AC_HEADING_RE = re.compile(r"^###\s+(AC-\d+)\s*(.*)$", re.M)
_WIKILINK_AC_RE = re.compile(r"\[\[([^\]]+)\]\]\s*[（(]?\s*AC-(\d+)")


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


# ── git 跟踪面 ───────────────────────────────────────────────────────────


def git_tracked(root: Path = ROOT) -> list[str]:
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


def tracked_docs(root: Path = ROOT) -> list[str]:
    """docs/ 管理范围跟踪清单：``docs/**``（含子目录全部文件，working 不在此排除——
    归属/TTL 检查各自按需过滤）。"""
    return sorted(f for f in git_tracked(root) if f.startswith("docs/"))


# ── 执法面档（全树 / 暂存）───────────────────────────────────────────────

#: 显式暂存面档旋钮（未设 = 按环境解析）。
STAGED_ENV = "AGENTOS_GATE_STAGED"
#: 提交通道检查集旋钮（与 gate_neighborhood.CHECK_SET_ENV 同名）：在位即提交通道，
#: 执法面随之为暂存面——「只查检查集」与「只判暂存内容」是同一裁定的两面。
CHECK_SET_ENV = "AGENTOS_GATE_CHECK_SET_FILE"

_staged_override: bool | None = None
#: root → (index 戳, 文件集, 目录集)。index 戳 = (mtime_ns, size)，index 一变即失效。
_INDEX_CACHE: dict[str, tuple[tuple[int, ...], frozenset[str], frozenset[str]]] = {}
#: (root, rel) → (index 戳, 暂存 blob 文本)。
_TEXT_CACHE: dict[tuple[str, str], tuple[tuple[int, ...], str]] = {}
#: root → 常驻 ``git cat-file --batch`` 进程（逐文件起子进程在百文件面上不可接受）
#: 及其启动时的 index 戳——该进程启动后即缓存 index，index 一变必须重起，
#: 否则新暂存的文件在它眼里仍是 missing。
_BATCH: dict[str, tuple[tuple[int, ...], subprocess.Popen[bytes]]] = {}
_INDEX_PATH: dict[str, Path | None] = {}


def set_staged(flag: bool | None) -> None:
    """显式选定执法面档：True=暂存面 / False=全树 / None=按环境解析（默认）。"""
    global _staged_override
    _staged_override = flag


def staged_scope() -> bool:
    """当前执法面是否为暂存面（解析序见模块头）。"""
    if _staged_override is not None:
        return _staged_override
    if os.environ.get(STAGED_ENV, "").strip().lower() in ("1", "true", "yes"):
        return True
    return bool(os.environ.get(CHECK_SET_ENV, "").strip())


def reset_index_cache() -> None:
    """清空暂存面缓存并结束常驻 cat-file 进程（测试隔离用；生产路径单进程单次运行）。"""
    for _stamp, proc in _BATCH.values():
        if proc.poll() is None:
            proc.kill()
    _BATCH.clear()
    _INDEX_CACHE.clear()
    _TEXT_CACHE.clear()
    _INDEX_PATH.clear()


def _index_stamp(root: Path) -> tuple[int, ...]:
    """git index 文件的 (mtime_ns, size)；取不到返回空戳（= 不缓存，每次重读）。"""
    key = str(root)
    if key not in _INDEX_PATH:
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "--git-path", "index"],
                cwd=str(root), capture_output=True, text=True,
                encoding="utf-8", errors="replace", check=False, timeout=30,
            )
            out = proc.stdout.strip() if proc.returncode == 0 else ""
            if not out:
                _INDEX_PATH[key] = None
            else:
                found = Path(out)
                _INDEX_PATH[key] = found if found.is_absolute() else root / found
        except (OSError, subprocess.TimeoutExpired):
            _INDEX_PATH[key] = None
    path = _INDEX_PATH[key]
    if path is None:
        return ()
    try:
        st = path.stat()
    except OSError:
        return ()
    return (st.st_mtime_ns, st.st_size)


def _ensure_listing(root: Path) -> tuple[frozenset[str], frozenset[str]]:
    """取与当前 index 戳一致的 (文件集, 目录集)；戳变即重读。"""
    stamp = _index_stamp(root)
    key = str(root)
    cached = _INDEX_CACHE.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1], cached[2]
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=off", "ls-files", "--cached", "-z"],
            cwd=str(root), capture_output=True, check=False, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"git ls-files --cached 不可用: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", "replace").strip() or "git ls-files --cached failed")
    names = sorted(ln.replace("\\", "/") for ln in proc.stdout.decode("utf-8", "replace").split("\0") if ln)
    dirs: set[str] = set()
    for name in names:
        parts = name.split("/")
        dirs.update("/".join(parts[:i]) for i in range(1, len(parts)))
    _INDEX_CACHE[key] = (stamp, frozenset(names), frozenset(dirs))
    return _INDEX_CACHE[key][1], _INDEX_CACHE[key][2]


def index_files(root: Path, prefix: str = "") -> list[str]:
    """git index（暂存面）文件清单 ∩ prefix = 本次提交后将被存在的文件集。
    未跟踪散件不进面，已暂存删除的文件随之离面。git 不可用抛 RuntimeError
    （调用方翻译为环境错 2，fail-closed）。"""
    files, _ = _ensure_listing(root)
    if not prefix:
        return sorted(files)
    return sorted(name for name in files if name.startswith(prefix))


def _batch(root: Path, stamp: tuple[int, ...]) -> subprocess.Popen[bytes]:
    """取（或起）root 的常驻 ``git cat-file --batch``。

    该进程启动后即缓存 index：index 戳一变必须重起（否则新暂存的文件在它眼里
    仍是 missing）；进程已退出同重起。定位不到 index（空戳）时不做常驻——每次
    新起，由调用方用完即杀，避免拿着过期 index 一直答 missing。"""
    key = str(root)
    held = _BATCH.get(key)
    if held is not None and held[0] == stamp and stamp and held[1].poll() is None:
        return held[1]
    if held is not None and held[1].poll() is None:
        held[1].kill()
    try:
        proc = subprocess.Popen(
            ["git", "cat-file", "--batch"],
            cwd=str(root), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise RuntimeError(f"git cat-file 不可用: {exc}") from exc
    if proc.stdin is None or proc.stdout is None:
        raise RuntimeError("git cat-file --batch 管道不可用")
    if stamp:
        _BATCH[key] = (stamp, proc)
        atexit.register(proc.kill)
    return proc


def read_index_doc(root: Path, rel: str) -> str:
    """读 git index 中某文件的暂存 blob——与本次提交内容精确一致，未暂存的工作区
    改动不进判定。暂存面无此路径 / git 不可读抛 RuntimeError（fail-closed → 环境错 2）。"""
    key = str(root)
    stamp = _index_stamp(root)
    hit = _TEXT_CACHE.get((key, rel))
    if hit is not None and hit[0] == stamp:
        return hit[1]
    for attempt in (0, 1):
        proc = _batch(root, stamp)
        try:
            stdin, stdout = proc.stdin, proc.stdout
            if stdin is None or stdout is None:
                raise RuntimeError("git cat-file --batch 管道不可用")
            stdin.write(f":{rel}\n".encode())
            stdin.flush()
            header = stdout.readline()
            if not header:
                raise OSError("git cat-file --batch 提前结束")
            parts = header.split()
            if len(parts) == 2 and parts[1] == b"missing":
                raise RuntimeError(f"暂存面无此文件: {rel}")
            if len(parts) < 3:
                raise OSError(f"git cat-file --batch 响应不可解析: {header!r}")
            size = int(parts[2])
            body = stdout.read(size)
            stdout.read(1)  # blob 后的换行
            if len(body) != size:
                raise OSError("git cat-file --batch 短读")
        except (OSError, ValueError) as exc:
            proc.kill()
            if attempt:
                raise RuntimeError(f"暂存 blob 不可读: {rel}: {exc}") from exc
            continue  # 进程坏掉（管道断裂等）：重起一次再试
        finally:
            if not stamp:
                proc.kill()
        text = body.decode("utf-8", errors="replace")
        if stamp:
            _TEXT_CACHE[(key, rel)] = (stamp, text)
        return text
    raise RuntimeError(f"暂存 blob 不可读: {rel}")


def path_exists(root: Path, rel: str) -> bool:
    """路径在当前执法面是否存在。暂存面 = git index 有该文件，或有文件以其为目录前缀
    （尾 ``/`` 的目录载体同此判）；全树档 = 磁盘存在。"""
    if not staged_scope():
        return (root / rel).exists()
    files, dirs = _ensure_listing(root)
    return rel in files or rel.rstrip("/") in dirs


def path_is_file(root: Path, rel: str) -> bool:
    """路径在当前执法面是否为文件（区别于目录载体）。"""
    if not staged_scope():
        return (root / rel).is_file()
    files, _ = _ensure_listing(root)
    return rel in files


def doc_md_files(root: Path = ROOT) -> list[str]:
    """docs/ 下全部 .md，排除 docs/working/（临时区不在文档体系内，FP-DOCS §1.5）。
    暂存面档取 git index；全树档磁盘枚举（含未提交新件——全树巡检要抓得住）。"""
    if staged_scope():
        return [
            f for f in index_files(root, "docs/")
            if f.endswith(".md") and not f.startswith("docs/working/")
        ]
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


def now_epoch() -> int:
    """当前 epoch 秒。测试经 ``setattr(jg, "now_epoch", ...)`` 注入 fake clock
    （时序打桩走模块命名空间，不改全局 time.monotonic/time.time）。"""
    return int(time.time())


def read_doc(root: Path, rel: str) -> str:
    """读文件内容。暂存面档读暂存 blob（未暂存改动不进判定）；全树档读磁盘。"""
    if staged_scope():
        return read_index_doc(root, rel)
    return (root / rel).read_text(encoding="utf-8", errors="replace")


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


def git_file_times(root: Path, pathspecs: list[str]) -> dict[str, int]:
    """路径集内每个文件的最后一次提交时间（epoch 秒）。

    单次 ``git log --format=%ct --name-only`` 批量收集（逐文件起子进程在千文件
    面上不可接受）。输出形态（实测）：时间戳行、空行、文件名行……——空行是
    commit 边界噪音，**不重置**当前时间戳（重置会把全部文件名丢掉）。
    文件无提交史时不入返回 dict。
    """
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=off", "log", "--format=%ct", "--name-only", "--no-renames", "--", *pathspecs],
        cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False, timeout=120,
    )
    if proc.returncode != 0:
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
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=off", "log", "--format=%x00%ct", "--raw", "--abbrev=40", "--no-renames", "--", *pathspecs],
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


# ── AC 判定条件表解析 ────────────────────────────────────────────────────


@dataclass
class ACRow:
    """AC 判定条件表的一行（维度/契约/执行者/载体/阻断）。"""

    executor: str
    carrier: str
    severity: str
    dimension: str = ""
    contract: str = ""


@dataclass
class ACEntry:
    """一条 AC：标题行 + 其判定条件表（表缺失/缺列记在 missing）。"""

    ac_id: str
    title: str
    line_no: int
    rows: list[ACRow] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


def _split_row(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _is_separator(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c)


def parse_ac_entries(text: str) -> list[ACEntry]:
    """解析文档全部 ``### AC-*`` 小节及其判定条件表。

    结构性问题不抛异常，记入 ACEntry.missing（无表 / 缺执行者列 / 缺载体列 /
    缺阻断列 / 无数据行）——由 check_ac_completeness 统一执法。
    """
    entries: list[ACEntry] = []
    heading_spans = [(m.group(1), m.group(2).strip(), m.start(), m.end()) for m in _AC_HEADING_RE.finditer(text)]
    for idx, (ac_id, title, start, end) in enumerate(heading_spans):
        section_end = heading_spans[idx + 1][2] if idx + 1 < len(heading_spans) else len(text)
        section = text[end:section_end]
        line_no = text.count("\n", 0, start) + 1
        entry = ACEntry(ac_id=ac_id, title=title, line_no=line_no)
        table_rows = _extract_judgment_table(section)
        if table_rows is None:
            entry.missing.append("无判定条件表")
        else:
            header, data_rows = table_rows
            col = {name: i for i, name in enumerate(header)}
            for need, label in (("执行者", "缺执行者列"), ("载体", "缺载体列"), ("阻断", "缺阻断列")):
                if need not in col:
                    entry.missing.append(label)
            for _off, cells in data_rows:
                def _cell(name: str, _col: dict[str, int] = col, _cells: list[str] = cells) -> str:
                    i = _col.get(name)
                    return _cells[i] if i is not None and i < len(_cells) else ""
                entry.rows.append(
                    ACRow(
                        executor=_cell("执行者"),
                        carrier=_cell("载体"),
                        severity=_cell("阻断"),
                        dimension=_cell("维度"),
                        contract=_cell("契约"),
                    )
                )
            if not data_rows:
                entry.missing.append("判定条件表无数据行")
        entries.append(entry)
    return entries


def _extract_judgment_table(section: str) -> tuple[list[str], list[tuple[int, list[str]]]] | None:
    """找判定条件表：AC 小节内第一张含「执行者/载体/阻断」任一列的管道表。

    含任一列即认表（缺哪列由调用方记结构问题）——否则缺载体列的表会被
    误报成「无判定条件表」，结构性缺口不可见。围栏内表格跳过（写法示例）。
    返回 (表头, [(行偏移, 单元格)])；无表返回 None。
    """
    lines = section.splitlines()
    in_code_fence = False
    for i, line in enumerate(lines):
        if line.strip().startswith("```"):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence or not line.lstrip().startswith("|"):
            continue
        cells = _split_row(line)
        if any(name in cells for name in ("执行者", "载体", "阻断")):
            data: list[tuple[int, list[str]]] = []
            for j in range(i + 1, len(lines)):
                row_line = lines[j]
                if not row_line.lstrip().startswith("|"):
                    break
                row_cells = _split_row(row_line)
                if _is_separator(row_cells):
                    continue
                data.append((j, row_cells))
            return cells, data
    return None


# ── 依赖引用（FP-JUDGMENT AC-11）────────────────────────────────────────


# ── 载体解析原语（单源：check_carrier_exists 与 check_ac_judgment_coverage 共用）──

PENDING_MARKERS = ("⏳待建", "待建")
_PATHLIKE_RE = re.compile(
    r"::|/|\.(?:py|rs|ts|tsx|js|mjs|jsx|cjs|md|yaml|yml|json|toml|txt|html|sh|bat|ps1)\b"
)


def clean_carrier(cell: str) -> str:
    """载体单元格清洗：剥反引号、剥 CJK/英文括注。"""
    out = cell.strip().strip("`").strip()
    out = re.sub(r"[（(][^）)]*[）)]", "", out)
    return out.strip().strip("`").strip()


def carrier_segments(cell: str) -> list[str]:
    """拆分段落：`` + `` 分隔的多载体；返回清洗后的非空段。"""
    cleaned = clean_carrier(cell)
    if not cleaned:
        return []
    segs = [s.strip() for s in re.split(r"\s*\+\s*", cleaned)]
    return [s for s in segs if s]


def is_pending(seg: str) -> bool:
    return any(m in seg for m in PENDING_MARKERS)


def is_pathlike(seg: str) -> bool:
    return bool(_PATHLIKE_RE.search(seg))


def func_exists(root: Path, rel: str, func: str) -> bool:
    """func 在文件内可解析（按扩展名分支，保守宽判）；内容取当前执法面。"""
    path = root / rel
    if staged_scope():
        try:
            text = read_index_doc(root, rel)
        except RuntimeError:
            return False
    else:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
    ext = path.suffix
    if ext == ".py":
        return bool(re.search(rf"(?:async\s+)?def\s+{re.escape(func)}\s*\(", text))
    if ext == ".rs":
        return bool(re.search(rf"fn\s+{re.escape(func)}\s*\(", text))
    # ts/tsx/js 及其他：<name>( 出现即认（it('name') / const name = / name( 调用形态）
    return bool(re.search(rf"{re.escape(func)}\s*\(", text))


def resolve_segment(seg: str, prev_path: str) -> tuple[str, str] | None:
    """解析单段载体为 ``(path, func)``；跳过面（待建/无前置路径/描述性载体）返回 None。"""
    if is_pending(seg):
        return None
    if seg.startswith("::"):
        return (prev_path, seg[2:].strip()) if prev_path else None
    if not is_pathlike(seg):
        return None  # 描述性载体（截图/判断卡等）不判
    seg_path, _, func = seg.partition("::")
    return seg_path.strip(), func.strip()


def gate_script_paths(root: Path) -> set[str]:
    """run_gates.py 引用的执法脚本 basename 集合（含 run_gates.py 自身）。

    载体指向执法脚本 = gate 本身即验证载体（脚本红绿就是判定结果），不按
    「测试文件缺失」判假绿。文本扫描 ``scripts/check_*.py`` 引用形态提取；
    run_gates.py 缺位返回空集（调用方按无 gate 载体处理，不抛异常）。
    """
    rel = "scripts/run_gates.py"
    if staged_scope():
        try:
            text = read_index_doc(root, rel)
        except RuntimeError:
            return set()
    else:
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return set()
    hits = set(re.findall(r"scripts/([A-Za-z0-9_\-]+\.py)", text))
    hits.add("run_gates.py")
    return hits


@dataclass
class DepRef:
    """一条 ``[[路径]] AC-n`` 依赖引用。"""

    src: str
    dst: str
    ac_id: str
    line_no: int


def iter_dep_refs(text: str, src: str) -> list[DepRef]:
    """抽取正文中的 ``[[路径]] AC-n`` 引用；反引号行内代码与 ``` 围栏内不算
    （记法示例不是依赖声明）。路径 ``...`` 开头的缩写形态照抽——解析失败
    由调用方报「引用不可解析」。"""
    refs: list[DepRef] = []
    in_fence = False
    base_line = 0
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
        base_line += 1
        if in_fence:
            continue
        # 行内代码段内（反引号包裹）的引用是写法示例，不是依赖边
        outside = re.sub(r"`[^`]*`", "", line)
        for m in _WIKILINK_AC_RE.finditer(outside):
            refs.append(DepRef(src=src, dst=m.group(1).strip(), ac_id=m.group(2), line_no=base_line))
    return refs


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
        help="暂存面档：只判 git index（本次提交后将被存在的文件集，内容读暂存 blob）",
    )


def apply_staged_flag(ns: argparse.Namespace) -> None:
    """检查器 ``main`` 在 ``parse_args`` 后调用：显式 ``--staged`` 即选暂存面档；
    未带该旗标时保持按环境解析（提交通道由检查集旋钮下传）。"""
    if getattr(ns, "staged", False):
        set_staged(True)


def env_error(checker: str, exc: RuntimeError) -> int:
    """暂存面不可读（git 不可用 / index 不可判）的统一收尾：环境错 2，fail-closed。"""
    print(f"{checker}: 环境不可判：{exc}", file=sys.stderr)
    return 2


def emit_json(result: ScanResult) -> None:
    print(json.dumps(result.to_json_dict(), ensure_ascii=False, indent=2))


def gate_exit(
    result: ScanResult,
    *,
    baseline_file: str,
    count_key: str | None = None,
    keys_by_kind: dict[str, str] | None = None,
    root: Path = ROOT,
    json_flag: bool = False,
    count_exempted_blocks: bool = True,
) -> int:
    """统一门禁收尾：豁免剔除 → 基线比对 → 三态退出码。

    - block 级违例：豁免路径上的剔除；剩余 > 0 → 红（1）；
    - 计数棘轮：剩余违例总数 > 基线 ``<count_key>`` → 红（1）；
    - 基线缺位/非法 → 环境错（2），fail-closed；
    - ``count_exempted_blocks=False`` 时豁免路径不计入棘轮计数
      （豁免是历史遗留登记，清理基线与清理代码同刀）。
    """
    baseline = load_baseline(root, baseline_file)
    if baseline is None:
        print(f"{result.checker}: 基线缺位或非法: {baseline_file}（fail-closed，--init-baseline 取当前值）", file=sys.stderr)
        return 2
    counts, exempt = baseline
    base_val: int | None = None
    if count_key is not None:
        base_val = counts.get(count_key)
        if base_val is None:
            print(f"{result.checker}: 基线缺计数键 {count_key}（fail-closed）", file=sys.stderr)
            return 2

    enforced = [v for v in result.violations if v.path not in exempt]
    # kind 被 keys_by_kind 覆盖的违例由计数棘轮管辖（block 存量可经基线吸收），
    # 不进硬阻断面；硬阻断只抓 keys_by_kind 之外的 block（如非法 status、缺必备节）。
    ratchet_kinds = set(keys_by_kind or {})
    blocks = [v for v in enforced if v.severity == "block" and v.kind not in ratchet_kinds]
    ratchet_count = sum(1 for v in enforced if count_exempted_blocks or v.severity != "block")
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
    ratchet_over = (base_val is not None and ratchet_count > base_val) or bool(kind_over)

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
    if base_val is not None and ratchet_count > base_val:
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


# ── 测试基建（judgment_testkit 的服务端，零外部依赖的临时仓构造）────────


def run_git(root: Path, *args: str, env_date: str | None = None) -> tuple[int, str]:
    """测试用 git 执行助手；env_date 控制 GIT_COMMITTER_DATE/GIT_AUTHOR_DATE。"""
    env = dict(os.environ)
    if env_date:
        env["GIT_COMMITTER_DATE"] = env_date
        env["GIT_AUTHOR_DATE"] = env_date
    proc = subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False, env=env, timeout=60,
    )
    return proc.returncode, (proc.stdout + proc.stderr)


def init_temp_repo(base: Path) -> Path:
    """构造独立临时 git 仓（测试隔离：不碰本仓跟踪面）。"""
    root = base / "repo"
    root.mkdir(parents=True, exist_ok=True)
    run_git(root, "init", "-q")
    run_git(root, "config", "user.email", "test@example.com")
    run_git(root, "config", "user.name", "test")
    return root


def commit_all(root: Path, message: str, date: str | None = None) -> int:
    run_git(root, "add", "-A")
    code, _ = run_git(root, "commit", "-q", "-m", message, env_date=date)
    return code
