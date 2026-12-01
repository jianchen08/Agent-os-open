#!/usr/bin/env python3
"""eslint 提交面入口：frontend-lint 快车道（提交通道）+ 全量模式分流。

ADR：docs/decisions/2026-11-30-frontend-lint-two-tier-fast-lane.md
（frontend-lint 两层化：type-aware 与语法规则分两层，提交只跑快车道）。

两档语义由 :data:`gate_neighborhood.CHECK_SET_ENV` 分流（run_gates 的
frontend-lint 门禁 shell 消费，执行口径单源在门禁定义处）：

- **子集模式**（提交通道）：环境变量指向检查集文件 → 只 lint 检查集内
  frontend/ 面、索引面上的 ``ts/tsx/js/jsx/mjs/cjs`` 文件，用快车道配置
  ``frontend/eslint.config.fast.js``（无 ``parserOptions.project`` →
  不构建 TS Program，秒级），**零容忍**——变更集内任何 error 即红（不设基线）。
- **全量模式**（CI / nightly / ``check_pre_commit.py --full``）：旋钮未设 →
  退出码 3 交回门禁 shell 走原样全量车道（``npm run lint`` + 基线锁）。
  本脚本不代跑全量——两档执行口径单源在 run_gates 门禁定义处。

评估面（与 ``ruff_commit_face.py`` 同款，ADR 2026-11-07-gate-evaluation-face-
commit-scope）：未跟踪文件（``??``）不属任何提交 → 不扫；已暂存且磁盘与索引
一致的文件按磁盘内容扫；未暂存改动（Y=M/D）按索引内容（``git show :<path>``
经 ``--stdin`` 喂 eslint）。暂存区已删除的文件（无 blob）跳过。

为什么快车道敢零容忍：规则面与主配置同源（``eslint-rules/rule-sets.mjs``，
结构测试锁死），存量基线 error 全部落在未变更文件上——变更集内出现 error
必是本次引入，拦下即修（存量豁免机制 = ``eslint-disable`` + HACK 登记，
与主配置同口径）。

退出码：0 = 检查集干净；1 = 快车道发现违规（零容忍红）；2 = eslint 崩溃/
配置错（fail-loud，与 ESLINT_EXIT 协议同口径，不静默放行）；3 = 全量模式
（不应到脚本——门禁 shell 未分流 = 接线错误）。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import gate_neighborhood as gn  # noqa: E402 —— 检查集读取（子集模式唯一契约）
from ruff_commit_face import split_faces  # noqa: E402 —— 评估面切分单源复用

ROOT = gn.ROOT
FRONTEND = ROOT / "frontend"
FRONTEND_PREFIX = "frontend/"
#: 快车道执法的扩展名面（与 eslint 主配置可 lint 面一致）
LINT_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
FAST_CONFIG = "eslint.config.fast.js"

#: 全量模式误入标记（门禁 shell 分流失败的信号，fail-loud 不代跑）
FULL_MODE_EXIT = 3

EXIT_CLEAN = 0
EXIT_VIOLATIONS = 1
EXIT_FATAL = 2


def _git_bytes(*args: str) -> bytes | None:
    proc = subprocess.run(
        ["git", *args], capture_output=True, check=False
    )
    return proc.stdout if proc.returncode == 0 else None


def _git_status_faces() -> tuple[set[str], set[str]]:
    """当前 git 面 → (未跟踪集, 脏文件集)；porcelain -z 解析复用 ruff_commit_face。"""
    raw = _git_bytes("status", "--porcelain", "-z")
    if raw is None:
        # 非 git 环境（独立运行）：按全干净处理（全部走磁盘面），与
        # ruff_commit_face 非 git 退化语义一致
        return set(), set()
    return split_faces(raw)


def select_targets(
    check_set: frozenset[str], excluded: set[str], dirty: set[str]
) -> tuple[list[str], list[str], list[str]]:
    """检查集 → (磁盘面目标, stdin 面目标, 跳过说明)，路径均为 frontend 相对。

    - 未跟踪：不属任何提交 → 跳过；
    - 非 lint 扩展名：跳过（eslint 面外）；
    - 暂存区已删除（无 blob）：跳过（无内容可 lint）；
    - 未暂存改动（Y=M/D）：按索引内容经 stdin 喂 eslint（``--stdin-filename``
      保配置块匹配）；
    - 其余（暂存=磁盘）：磁盘面批量跑。
    """
    clean: list[str] = []
    stdin_face: list[str] = []
    skipped: list[str] = []
    for repo_rel in sorted(check_set):
        if not repo_rel.startswith(FRONTEND_PREFIX):
            continue
        if not repo_rel.endswith(LINT_SUFFIXES):
            continue
        rel = repo_rel[len(FRONTEND_PREFIX):]
        if repo_rel in excluded:
            skipped.append(f"{repo_rel}（未跟踪，不属任何提交）")
            continue
        if _git_bytes("cat-file", "-e", f":{repo_rel}") is None:
            skipped.append(f"{repo_rel}（暂存区已删除，无内容可 lint）")
            continue
        if repo_rel in dirty:
            stdin_face.append(rel)
        else:
            clean.append(rel)
    return clean, stdin_face, skipped


def _eslint_argv() -> list[str] | None:
    """eslint 运行 argv：直接 node + bin 入口（绕开 .bin shim 的平台差异）。"""
    node = shutil.which("node")
    if node is None:
        return None
    entry = FRONTEND / "node_modules" / "eslint" / "bin" / "eslint.js"
    if not entry.is_file():
        return None
    return [node, str(entry)]


def _run_batch(argv_base: list[str], files: list[str]) -> int:
    """磁盘面批量 lint（一次 eslint 进程），返回 eslint 退出码。"""
    proc = subprocess.run(
        [*argv_base, "--config", FAST_CONFIG, "--", *files],
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.stdout:
        print(proc.stdout, end="" if proc.stdout.endswith("\n") else "\n")
    if proc.stderr:
        print(proc.stderr, file=sys.stderr, end="" if proc.stderr.endswith("\n") else "\n")
    return proc.returncode


def _run_stdin_face(argv_base: list[str], rel: str) -> int:
    """脏文件按索引内容 lint：``git show :<path>`` 经 stdin 喂 eslint。"""
    content = _git_bytes("show", f":{FRONTEND_PREFIX}{rel}")
    if content is None:
        # 竞态：select 之后索引内容消失（并发暂存区变更）——显式失败不静默
        print(f"eslint-commit-face: {rel} 索引内容读取失败（并发变更？）", file=sys.stderr)
        return EXIT_FATAL
    proc = subprocess.run(
        [
            *argv_base,
            "--config",
            FAST_CONFIG,
            "--stdin",
            f"--stdin-filename={rel}",
        ],
        cwd=FRONTEND,
        input=content,
        capture_output=True,
        check=False,
    )
    out = (proc.stdout or b"").decode("utf-8", errors="replace")
    err = (proc.stderr or b"").decode("utf-8", errors="replace")
    if out:
        print(out, end="" if out.endswith("\n") else "\n")
    if err:
        print(err, file=sys.stderr, end="" if err.endswith("\n") else "\n")
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    check_set = gn.load_check_set()
    if check_set is None:
        print(
            "eslint-commit-face: 未设检查集旋钮（全量模式）——全量车道由门禁 shell 承载，"
            "本脚本不代跑（执行口径单源）",
            file=sys.stderr,
        )
        return FULL_MODE_EXIT

    argv_base = _eslint_argv()
    if argv_base is None:
        print("eslint-commit-face: 解析不到 node/eslint 运行入口（node PATH / node_modules）", file=sys.stderr)
        return EXIT_FATAL

    excluded, dirty = _git_status_faces()
    clean, stdin_face, skipped = select_targets(check_set, excluded, dirty)
    for note in skipped:
        print(f"eslint-commit-face: 跳过 {note}")

    if not clean and not stdin_face:
        print("eslint-commit-face: 检查集内无 frontend lint 面（通过）")
        return EXIT_CLEAN

    print(
        f"eslint-commit-face: 快车道 lint {len(clean)} 个磁盘面文件"
        + (f" + {len(stdin_face)} 个索引面文件（stdin）" if stdin_face else "")
        + f"（配置 {FAST_CONFIG}，无 project 秒级）"
    )
    worst = EXIT_CLEAN
    if clean:
        worst = max(worst, _run_batch(argv_base, clean))
    for rel in stdin_face:
        worst = max(worst, _run_stdin_face(argv_base, rel))

    if worst == EXIT_VIOLATIONS:
        print(
            "eslint-commit-face: ❌ 快车道发现违规（零容忍）——变更集内 error 必为本次引入，"
            "修掉或按主配置同口径 eslint-disable + HACK 登记后再提交",
            file=sys.stderr,
        )
    elif worst >= EXIT_FATAL:
        print("eslint-commit-face: ❌ eslint 崩溃/配置错（fail-loud，不放行）", file=sys.stderr)
    else:
        print("eslint-commit-face: ✅ 检查集快车道全绿")
    return worst


if __name__ == "__main__":
    sys.exit(main())
