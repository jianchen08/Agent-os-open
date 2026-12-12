#!/usr/bin/env python3
"""ruff 提交面扫描器——ruff 车道（scripts-lint / plugins-lint）的评估面收敛。

裁定（ADR 2026-11-07-gate-evaluation-face-commit-scope，与 check_test_traceability
提交面过滤同款）：门禁评估面 = HEAD + git 索引——
  - 未跟踪文件（`??`）不属任何提交、CI 干净检出也无此物 → 不扫；
  - 已暂存/干净的文件按磁盘内容扫（磁盘 = 索引内容）；
  - 未暂存改动（Y=M/D，磁盘内容超前索引）按索引内容（`git show :<path>`）扫。
文件一旦 `git add` 即入索引面，届时照样计入基线，无逃逸口。

输出与 `ruff check <scopes>` 兼容：违规明细 + 末尾单条 `Found N errors.`
（check_ruff_baseline.py 的 FOUND_RE/SYNTAX_RE 原样消费，不需要改比对器）。
非 git 环境（独立运行）退化为全量扫描，与旧行为等价。

检查集子集（提交通道，ADR 2026-11-25-precommit-incremental-neighborhood）：
``AGENTOS_GATE_CHECK_SET_FILE`` 指向检查集文件时，只扫检查集内、落在本次 scopes 下、
且在索引面上的 Python 文件（按索引内容），不再做整目录批量扫描。旋钮设了却读不了
→ 不输出汇总行（下游判红，不退化成全量或空集）。

ruff 可执行文件由本脚本自解析，且必须与当前平台匹配。WSL 钩子环境里 ``ruff`` 不在 PATH、
``/mnt/*`` 上的文件一律「可执行」：若选中 Windows 二进制 ``.venv/Scripts/ruff.exe``，Linux
路径经 ``--stdin-filename`` 喂给它后找不到仓内 ``pyproject.toml``，只剩 ruff 默认规则集
（E/F）——仓内启用的 I / B / N 等规则静默失效。候选依次：同平台 PATH 上的 ``ruff`` →
``.task_runtime/pyuser/bin/ruff`` → ``~/.local/bin/ruff`` → ``.venv``（POSIX 布局
``bin/ruff``、Windows 布局 ``Scripts/ruff.exe``）→ 当前解释器 ``python -m ruff``（须可导入）。

CLI 入口在扫描前做两道校验，任一不过即非 0 退出且不输出汇总行（下游
check_ruff_baseline 判红），不退化成更少的规则继续扫：

1. **解析校验**：解析不到与当前平台匹配的可执行文件 → 显式失败；
2. **配置发现校验**：用与真实扫描同款的入口（stdin + ``--stdin-filename``）喂一份含已知违规
   的探针，仓内 ``pyproject.toml`` 生效时非 E/F 规则必报；一条不报 = 配置没被发现 → 显式失败。

用法（run_gates.py 车道 shell）：
    python scripts/ruff_commit_face.py plugins/ mcp-servers/
    python scripts/ruff_commit_face.py scripts/

要退出码语义的门禁（sdk-lint 执行壳 scripts/gate_sdk_lint.py）不读汇总行，直接调
:func:`measure` 取计数（None = 判不了，按失败处理），同一份扫描与配置发现单源。
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import gate_neighborhood as gn  # noqa: E402 —— 检查集读取（提交通道子集模式的唯一契约）

FOUND_LINE_PREFIX = "Found "
# porcelain v1：X=索引 vs HEAD，Y=索引 vs 工作区；Y 非 ' ' 即磁盘内容超前索引
FACE_DIRTY_Y = {"M", "D"}
_PY_SUFFIXES = (".py", ".pyi")

_IS_WINDOWS = os.name == "nt"
_WIN_EXEC_SUFFIXES = (".exe", ".cmd", ".bat", ".com")
_PE_MAGIC = b"MZ"
_ELF_MAGIC = b"\x7fELF"

#: 配置发现探针的落点：``scripts/`` 下没有更近的 ruff 配置，向上找到的就是仓根 ``pyproject.toml``。
PROBE_REL = "scripts/__ruff_config_probe__.py"
#: 探针源码与它在仓内配置下必报的非 E/F 规则：可变默认实参（B006）、未排序的 import（I001）、
#: 非 snake_case 函数名（N802）。ruff 没发现仓内配置时只剩默认规则集（E/F），这三条一条都不报。
PROBE_SOURCE = b"import sys\nimport os\n\n\ndef BadName(x=[]):\n    return x\n"
PROBE_RULES = ("B006", "I001", "N802")


class RuffUnavailable(RuntimeError):
    """ruff 环境无法判定：解析不到与当前平台匹配的可执行文件，或仓内 lint 配置没有被 ruff 发现。

    调用方须按失败处理（不输出汇总行），不得退化成更少的规则继续扫——那等于假绿。
    """


def _git(*args: str) -> bytes | None:
    """git 子执行；非仓/失败返回 None（调用方退化为全量扫描）。"""
    try:
        r = subprocess.run(("git", *args), capture_output=True, cwd=ROOT, check=False)
    except OSError:
        return None
    return r.stdout if r.returncode == 0 else None


def split_faces(status_z: bytes) -> tuple[set[str], set[str]]:
    """解析 `git status --porcelain -z --no-renames -uall` 输出。

    返回 (excluded, dirty)：excluded=未跟踪（不扫）；dirty=未暂存改动
    （按索引内容扫）。其余路径由批量目录扫描自然覆盖。
    """
    excluded: set[str] = set()
    dirty: set[str] = set()
    for entry in status_z.decode("utf-8", "replace").split("\0"):
        if len(entry) < 4:
            continue
        xy, path = entry[:2], entry[3:]
        if xy == "??":
            excluded.add(path.replace("\\", "/"))
        elif xy[1] in FACE_DIRTY_Y:
            dirty.add(path.replace("\\", "/"))
    return excluded, dirty


def _strip_and_count(out: str) -> tuple[str, int]:
    """剥掉 ruff 的 `Found N errors.` 汇总行，返回 (明细体, 计数)。

    汇总行只允许在 run() 末尾出现一条（check_ruff_baseline 的 FOUND_RE 取首个
    匹配，漏剥会导致部分计数被吞）。
    """
    count = 0
    lines: list[str] = []
    for line in out.splitlines(keepends=True):
        if line.startswith(FOUND_LINE_PREFIX) and " error" in line:
            count = int(line.split(FOUND_LINE_PREFIX, 1)[1].split(" ", 1)[0])
            continue
        lines.append(line)
    return "".join(lines), count


def _same_platform(candidate: str) -> bool:
    """候选可执行文件是否与当前平台匹配（排除法：只拒认得出的异平台件）。

    POSIX 上的 Windows 可执行名（.exe/.cmd/.bat/.com）与 PE 魔数二进制、Windows 上的
    ELF 魔数二进制一律不认；shell 包装脚本与识别不出的内容照旧可用，读不了的路径不认。
    """
    if not _IS_WINDOWS and candidate.lower().endswith(_WIN_EXEC_SUFFIXES):
        return False
    try:
        with open(candidate, "rb") as handle:
            magic = handle.read(len(_ELF_MAGIC))
    except OSError:
        return False
    if magic.startswith(_PE_MAGIC):
        return _IS_WINDOWS
    return magic != _ELF_MAGIC or not _IS_WINDOWS


def _fixed_candidates() -> tuple[Path, ...]:
    """PATH 之外的固定安装位，优先级即此处的顺序（异平台件由 _same_platform 排除）。"""
    return (
        ROOT / ".task_runtime" / "pyuser" / "bin" / "ruff",
        Path.home() / ".local" / "bin" / "ruff",
        ROOT / ".venv" / "bin" / "ruff",
        ROOT / ".venv" / "Scripts" / "ruff.exe",
    )


def _native_ruff() -> str | None:
    """同平台的原生 ruff 可执行文件（PATH → 任务运行时 user base → ~/.local → .venv）；没有返回 None。"""
    for candidate in (shutil.which("ruff"), *(str(path) for path in _fixed_candidates())):
        if candidate and os.access(candidate, os.X_OK) and _same_platform(candidate):
            return candidate
    return None


def _ruff_module_available() -> bool:
    """当前解释器能否 ``python -m ruff``：只查 ruff 是否可导入，不起子进程。"""
    return importlib.util.find_spec("ruff") is not None


def resolve_ruff() -> list[str]:
    """严格解析 ruff 启动命令；解析不到与当前平台匹配的可执行文件即拒判，不回落、不退化。"""
    native = _native_ruff()
    if native is not None:
        return [native]
    if _ruff_module_available():
        return [sys.executable, "-m", "ruff"]
    raise RuffUnavailable(
        "解析不到同平台的 ruff 可执行文件（当前平台 "
        f"{'windows' if _IS_WINDOWS else 'posix'}；已查：PATH 上的 ruff、"
        + "、".join(path.as_posix() for path in _fixed_candidates())
        + "、当前解释器 python -m ruff（未安装 ruff 模块））"
    )


def _ruff_argv() -> list[str]:
    """逐文件扫描原语用的启动命令：尽力解析，解析不到时回落 ``python -m ruff``。

    回落不等于放行——起不来就不输出汇总行，车道照样红；显式失败由 CLI 入口的
    :func:`resolve_ruff` 承担（见 :func:`main`）。
    """
    try:
        return resolve_ruff()
    except RuffUnavailable:
        return [sys.executable, "-m", "ruff"]


def _verify_config(argv: list[str]) -> None:
    """仓内 lint 配置发现校验：探针经真实扫描同款入口喂给 ruff，非 E/F 规则不报即拒判。"""
    try:
        proc = subprocess.run(
            (*argv, "check", "--output-format", "json", "--stdin-filename", str(ROOT / PROBE_REL), "-"),
            capture_output=True,
            cwd=ROOT,
            input=PROBE_SOURCE,
            check=False,
        )
    except OSError as exc:
        raise RuffUnavailable(f"ruff 启动失败（{' '.join(argv)}）：{exc}") from exc
    output = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    try:
        reported = {item["code"] for item in json.loads(proc.stdout)}
    except (ValueError, KeyError, TypeError) as exc:
        raise RuffUnavailable(
            f"ruff 配置发现校验读不出结果（退出码 {proc.returncode}，ruff = {' '.join(argv)}）：{output.strip()[:300]!r}"
        ) from exc
    if missing := [rule for rule in PROBE_RULES if rule not in reported]:
        raise RuffUnavailable(
            f"ruff 没有发现仓内 lint 配置（pyproject.toml）：探针应报 {list(PROBE_RULES)}，实报 {sorted(reported)}，"
            f"缺 {missing}——规则集已静默退化成 ruff 默认集（仅 E/F），拒绝继续。"
            f"ruff = {' '.join(argv)}；探针路径 = {ROOT / PROBE_REL}"
        )


def _ruff(args: list[str], stdin: bytes | None = None) -> tuple[str, int | None]:
    """跑一次 ruff，返回 (剥离汇总行后的明细体, Found 计数)。

    ruff 启动失败（未安装/不可执行）→ 计数 None：调用方不得合成 `Found 0`，
    否则"跑不起来"会被下游 check_ruff_baseline 读成"零违规"（假绿）。
    """
    try:
        r = subprocess.run((*_ruff_argv(), "check", *args), capture_output=True, cwd=ROOT, input=stdin, check=False)
    except OSError as e:
        return f"ruff_commit_face: ruff 启动失败 {e}\n", None
    out = (r.stdout + r.stderr).decode("utf-8", "replace")
    if not out.strip():
        return f"ruff_commit_face: ruff 无输出（退出码 {r.returncode}）\n", None
    body, count = _strip_and_count(out)
    # 汇总行存在性复核（防内部错误/截断冒充零违规）。ruff 三种收尾形态：
    # - 多数：`Found N errors.`
    # - 单数：`Found 1 error.`（N=1 不加 s——stdin 单违规面实测触发的解析洞）
    # - 零违规：`All checks passed!`（退出码 0，无 Found 行——清洁扫描是
    #   确定语义，按退出码记 0，不是"没数到"）
    has_summary = (
        f"{FOUND_LINE_PREFIX}{count} errors" in out
        or (count == 1 and f"{FOUND_LINE_PREFIX}1 error." in out)
        or (r.returncode == 0 and "All checks passed!" in out)
    )
    if not has_summary:
        return body + f"ruff_commit_face: ruff 输出缺 `Found N errors.` 汇总行（退出码 {r.returncode}）\n", None
    return body, count


def _in_scope(rel: str, scopes: list[str]) -> bool:
    return any(rel.startswith(s if s.endswith("/") else f"{s}/") for s in scopes)


def _scoped_files(scopes: list[str]) -> list[str] | None:
    """检查集子集模式下要扫的文件（scopes 下的 Python 文件）；全量模式返回 None。

    旋钮设了却读不了 → 抛 :class:`_CheckSetUnavailable`：调用方不输出汇总行
    （下游判红），不退化成全量、更不退化成空集（空集会合成 `Found 0` 假绿）。
    """
    try:
        check_set = gn.load_check_set()
    except gn.CheckSetError as exc:
        raise _CheckSetUnavailable(str(exc)) from exc
    if check_set is None:
        return None
    return sorted(rel for rel in check_set if rel.endswith(_PY_SUFFIXES) and _in_scope(rel, scopes))


class _CheckSetUnavailable(RuntimeError):
    """检查集文件不可读：无法判定。"""


_UNMEASURED_NOTE = "ruff_commit_face: 扫描未完成（见上），未输出汇总行——车道应按失败处理。\n"


def run(scopes: list[str]) -> int:
    """门禁形态：输出明细 + 末尾恰一条 `Found N errors.`（check_ruff_baseline 消费）。"""
    body, total = measure(scopes)
    sys.stdout.write(body)
    if total is None:
        return 1
    sys.stdout.write(f"{FOUND_LINE_PREFIX}{total} errors.\n")
    return 0


def measure(scopes: list[str]) -> tuple[str, int | None]:
    """扫描并返回（明细输出, 违规计数），供要退出码语义的调用方（sdk-lint 执行壳）复用。

    计数 None = 有环节没测成（检查集不可读 / ruff 起不来 / 索引内容读不到）：
    调用方须按失败处理，不得把「没数到」当「零违规」。
    """
    try:
        scoped = _scoped_files(scopes)
    except _CheckSetUnavailable as exc:
        return f"ruff_commit_face: {exc}——未输出汇总行，车道应按失败处理。\n", None
    if scoped is not None:
        return _measure_scoped(scoped)
    status_z = _git("status", "--porcelain", "-z", "--no-renames", "-uall", "--", *scopes)
    parts: list[str] = []
    total = 0
    measured = True
    if status_z is None:
        body, count = _ruff(scopes)
        parts.append(body)
        measured = measured and count is not None
        total += count or 0
    else:
        excluded, dirty = split_faces(status_z)
        bulk_args = list(scopes)
        # 未跟踪 + 未暂存改动都从批量扫描剔除（后者单独按索引内容扫）；
        # ruff --exclude 单值语义：逐路径重复旗标（逗号拼接对含逗号路径不安全）
        for rel in sorted(excluded | dirty):
            bulk_args.extend(("--exclude", rel))
        body, count = _ruff(bulk_args)
        parts.append(body)
        measured = measured and count is not None
        total += count or 0
        for rel in sorted(dirty):
            if not rel.lower().endswith((".py", ".pyi")):
                # 非 Python 文件（uv.lock 等数据文件）不进 lint：文件发现口径下
                # ruff 本就不扫它们，stdin 显式喂入反而破坏等价性（实测 uv.lock
                # 被当 Python 解析出 2000+ 假错，基线计数彻底失真）。
                continue
            blob = _git("show", f":{rel}")
            if blob is None:
                parts.append(f"ruff_commit_face: 索引内容读取失败 {rel}\n")
                measured = False
                continue
            body, count = _ruff(["--stdin-filename", str(ROOT / rel), "-"], stdin=blob)
            parts.append(f"── 提交面（索引内容）{rel} ──\n{body}")
            measured = measured and count is not None
            total += count or 0
    if not measured:
        # 有环节没测成 → 不合成汇总行：下游 check_ruff_baseline 见无汇总行即判红，
        # 不把"没数到"当"零违规"。
        parts.append(_UNMEASURED_NOTE)
        return "".join(parts), None
    return "".join(parts), total


def _measure_scoped(files: list[str]) -> tuple[str, int | None]:
    """检查集子集扫描：逐文件按索引内容（``git show :<path>``）喂 ruff，输出形态同全量。"""
    parts: list[str] = []
    total = 0
    measured = True
    for rel in files:
        blob = _git("show", f":{rel}")
        if blob is None:  # 不在索引面（未跟踪 / 已删除）= 不属任何提交
            continue
        body, count = _ruff(["--stdin-filename", str(ROOT / rel), "-"], stdin=blob)
        parts.append(f"── 检查集（索引内容）{rel} ──\n{body}")
        measured = measured and count is not None
        total += count or 0
    if not measured:
        parts.append(_UNMEASURED_NOTE)
        return "".join(parts), None
    if not parts:
        parts.append("ruff_commit_face: 检查集内无索引面上的 Python 文件，零扫描。\n")
    return "".join(parts), total


def verify_environment() -> str | None:
    """两道环境校验（ruff 可执行 + 仓内配置发现）；通过返回 None，否则返回失败说明。"""
    try:
        _verify_config(resolve_ruff())
    except RuffUnavailable as exc:
        return str(exc)
    return None


def main() -> int:
    scopes = [a for a in sys.argv[1:] if not a.startswith("-")]
    if not scopes:
        print("usage: ruff_commit_face.py <scope>...", file=sys.stderr)
        return 2
    if (failure := verify_environment()) is not None:
        sys.stdout.write(f"ruff_commit_face: {failure}——未输出汇总行，车道应按失败处理。\n")
        return 2
    return run(scopes)


if __name__ == "__main__":
    sys.exit(main())
