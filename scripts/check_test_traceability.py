#!/usr/bin/env python
"""测试追溯标记校验（阶段 5.1/5.2）：把 testing_rules §9 的"软约束"焊成 CI 硬门禁。

校验每个测试文件头部的 @feature / @vision / @audit 标记（去中心化载体），
与 docs/test_traceability.md（中心载体）交叉校验，防止追溯链脱节：
  - @feature（必填）：ID 必须存在于 test_traceability.md 表 A/B。
  - @vision（建议）：若填，必须是 V1~V6。
  - @audit（按需）：若填，T5#<n> 必须存在于 reports/audit_round3/T5_tests.md §⑨。

两类失败：
  - 非法标记（@feature 引用了不存在的 ID / @vision / @audit 非法）→ 硬失败，必须修。
  - 缺 @feature（未标记）→ 按"只减不增"基线锁管控（.github/traceability-baseline.txt），
    首次接入用基线锁避免一次性把全仓锁死，鼓励逐步补标记。

两种评估面：
  - 全量（缺省，CI / 手动）：遍历全仓测试文件，非法标记硬失败 + 未标记基线锁。
  - 检查集子集（提交通道）：``AGENTOS_GATE_CHECK_SET_FILE`` 指向检查集文件时，只看
    检查集里的测试文件（不遍历全仓——并行任务的在途文件不在集内，不再阻断他人提交）；
    非法标记照旧硬失败，未标记基线锁不在此执行（基线棘轮族归全量车道，
    ADR 2026-11-25-precommit-incremental-neighborhood）。

用法：
    python scripts/check_test_traceability.py            # 校验（CI 用）
    python scripts/check_test_traceability.py --init     # 用当前未标记数写入基线
    python scripts/check_test_traceability.py --report   # 额外打印未标记文件清单
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import gate_neighborhood as gn  # noqa: E402 —— 检查集读取（提交通道子集模式的唯一契约）

# 2026-08-26 目录归位(92248f07)后 test_traceability.md 移至 docs/working/
TRACEABILITY = ROOT / "docs" / "working" / "test_traceability.md"
T5_AUDIT = ROOT / "reports" / "audit_round3" / "T5_tests.md"
BASELINE_FILE = ROOT / ".github" / "traceability-baseline.txt"

# 测试文件发现范围（排除依赖/构建产物/缓存）
EXCLUDE_DIRS = {
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "build",
    "dist",
    ".mypy_cache",
    ".pytest_cache",
    "target",
    "site-packages",
    ".git",
    # 工具生成/同步的工作区副本（非产品测试，扫进会把未标记数虚高）
    ".ai_workspaces",
    # dev 用户空间根（ADR 2026-09-18-dev-local-user-root）：gitignored 运行时
    # 目录，播种自 %APPDATA%\agentos 的用户插件副本——CI 干净检出无此目录，
    # 其测试面不属仓库产品（同 .ai_workspaces 口径）。
    "user_root",
    ".zcode",
    ".zcode_e2e",
    ".covtmp",
    ".zctmp",
    ".packtest",
    ".bug28c3",
}

# 前缀型排除：仓内 scratch worktree（.wt-fix-* / .wt-fuse-* 等 git worktree
# 与 coverage/gate 临时目录）是整树副本，非产品测试面——CI 干净检出无此目录，
# 扫进会把未标记数虚高到基线之外（2026-09-17 实证 699 vs 289）。
# release/ 同理：electron 打包产物整树副本（含 plugins 快照），非源码测试面。
EXCLUDE_DIR_PREFIXES = (".wt-", "release")

# 标记解析（兼容 @feature: / @feature 、| 分隔、注释包裹等格式）
FEATURE_RE = re.compile(r"@feature:?\s+(FP-[^\s|]+)")
VISION_RE = re.compile(r"@vision:?\s+(V[1-6])")
AUDIT_RE = re.compile(r"@audit:?\s+T5#(\d+)")
VALID_VISIONS = {f"V{i}" for i in range(1, 7)}


# ── 加载合法引用集 ──────────────────────────────────────────────────────


def load_valid_features() -> set[str]:
    """从 test_traceability.md 抽取合法功能点 ID 集合。

    表 A/B 中出现的 FP-* 单体 ID（〇~八/CFG/DB/MIGR）及组合（二/六、四/五）。
    另接受 FP-T<NN>（task 级功能点，doc 以范围 FP-T01~T12 定义）。
    """
    text = TRACEABILITY.read_text(encoding="utf-8")
    raw = set(re.findall(r"FP-[^\s|，,)>]+", text))
    # 去掉范围记号本身（〇~八、T01~T12），它们是文档表述而非单体引用
    singles = {t for t in raw if "~" not in t}
    return singles


def load_valid_audits() -> set[int]:
    """从 T5_tests.md §⑨ 表抽取合法 T5# 编号。"""
    if not T5_AUDIT.exists():
        return set()
    text = T5_AUDIT.read_text(encoding="utf-8")
    nums = {int(m.group(1)) for m in re.finditer(r"^\|\s*(\d+)\s*\|", text, re.MULTILINE)}
    return nums


def is_feature_valid(token: str, valid: set[str]) -> bool:
    """功能点引用是否合法：单体命中、或斜杠组合的各部分均命中、或 task 级 FP-T<NN>。"""
    if token.startswith("FP-T") and re.fullmatch(r"FP-T\d+", token):
        return True
    if token in valid:
        return True
    if "/" in token:
        parts = token.split("/")
        return all(p in valid for p in parts)
    return False


# ── 测试文件发现 ────────────────────────────────────────────────────────


def find_test_files() -> list[Path]:
    """发现 Python / 前端 / Rust 测试文件（含 Rust src 内嵌 #[cfg(test)]）。

    枚举面（在哪里遍历、排除哪些目录）与本函数绑定；**分类判定单源**
    :func:`_is_test_rel`——检查集子集模式用同一谓词判集内路径，两模式不再各写一套（V-D-11）。
    """
    files: list[Path] = []
    seen: set[Path] = set()

    def excluded(p: Path) -> bool:
        return any(part in EXCLUDE_DIRS or part.startswith(EXCLUDE_DIR_PREFIXES) for part in p.parts)

    def iter_pruned(root: Path):
        """带剪枝的递归文件枚举——`rglob` 会钻进 dsh_adapter 的递归 node_modules
        无限卡死；此处遍历时即剪枝 EXCLUDE_DIRS。"""
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS and not d.startswith(EXCLUDE_DIR_PREFIXES)]
            for fn in filenames:
                yield Path(dirpath) / fn

    def consider(p: Path) -> None:
        """候选文件按单一谓词分类；.rs 须读内容判内嵌测试模块。"""
        text = ""
        if p.suffix == ".rs":
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return
        try:
            rel = p.relative_to(ROOT).as_posix()
        except ValueError:
            return
        if _is_test_rel(rel, text):
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                files.append(p)

    # Python test_*.py（仓库内）
    for p in iter_pruned(ROOT):
        if p.suffix == ".py" and not excluded(p):
            consider(p)

    # 前端 *.test.ts(x)（限定 frontend 下，避免扫到 node_modules）
    fe_root = ROOT / "frontend"
    if fe_root.exists():
        for p in iter_pruned(fe_root):
            if p.suffix in (".ts", ".tsx") and not excluded(p):
                consider(p)

    # Rust tests/*.rs 与 src 内嵌 #[cfg(test)]（kernel 下；按文件计，不展开每个 #[test]）
    kernel = ROOT / "kernel"
    if kernel.exists():
        for p in iter_pruned(kernel):
            if p.suffix == ".rs" and not excluded(p):
                consider(p)
    return files


# ── 标记解析 ────────────────────────────────────────────────────────────


def parse_markers(text: str) -> dict[str, str | None]:
    """解析文本头部（前 40 行）的 @feature/@vision/@audit（内容由提交面读取方供给）。"""
    head = "\n".join(text.splitlines()[:40])
    feat = FEATURE_RE.search(head)
    vis = VISION_RE.search(head)
    aud = AUDIT_RE.search(head)
    return {
        "feature": feat.group(1) if feat else None,
        "vision": vis.group(1) if vis else None,
        "audit": aud.group(1) if aud else None,
    }


# ── 提交面过滤（HEAD + git 索引）────────────────────────────────────────


def git_index_files() -> set[str] | None:
    """git 索引面（tracked + staged）相对路径集合；非 git 环境返回 None（全量扫描）。

    门禁评估面 = HEAD + 暂存：未跟踪且未暂存的文件不属任何提交，CI 干净检出
    也无此物——扫进会把未标记数虚高到基线之外（2026-11-07 实证：平行会话在飞
    内核拆分留下 5 个未标记 #[cfg(test)] 新文件，工作区 344 > 基线 339 误红）。
    文件一旦被暂存/提交即进入索引面，届时照样受非法标记与基线锁约束，无逃逸口。
    """
    try:
        r = subprocess.run(["git", "ls-files", "-z"], capture_output=True, cwd=ROOT, check=False)
    except OSError:
        return None
    if r.returncode != 0:
        return None
    return {s.decode("utf-8", "replace") for s in r.stdout.split(b"\0") if s}


def in_commit_face(p: Path, index: set[str] | None) -> bool:
    """文件是否属提交面：index 为 None（非 git 环境）或命中 tracked/staged 集合。"""
    if index is None:
        return True
    try:
        rel = p.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return True
    return rel in index


def rel_of(p: Path) -> str | None:
    """POSIX 相对路径；ROOT 之外（防御面）返回 None。"""
    try:
        return p.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return None


def git_face_changes() -> tuple[set[str], set[str]] | None:
    """暂存面与工作区脏面（POSIX 相对路径集合）；git 不可用返回 None。

    暂存 = `git diff --cached`（含新增与删除）；脏面 = `git diff`（tracked 文件
    未暂存改动）。内容评估面 = HEAD + 暂存：暂存文件读索引内容，脏面 tracked
    文件读 HEAD 内容，其余读盘（盘面 ≡ HEAD）。tracked 文件的未暂存改动因此
    不污染评估——2026-11-07 二次实证：平行会话对 7 个 tracked 测试文件的未暂存
    改动带入非法标记，盘面内容污染所有提交（b5dda064b 只收敛了文件集合面，
    本刀补齐内容面）。暂存/提交即入评估面，无逃逸口。
    """
    try:
        r_cached = subprocess.run(
            ["git", "diff", "--name-only", "--cached", "-z"], capture_output=True, cwd=ROOT, check=False
        )
        r_dirty = subprocess.run(["git", "diff", "--name-only", "-z"], capture_output=True, cwd=ROOT, check=False)
    except OSError:
        return None
    if r_cached.returncode != 0 or r_dirty.returncode != 0:
        return None
    staged = {s.decode("utf-8", "replace") for s in r_cached.stdout.split(b"\0") if s}
    dirty = {s.decode("utf-8", "replace") for s in r_dirty.stdout.split(b"\0") if s}
    return staged, dirty


def read_commit_face_text(p: Path, rel: str | None, changes: tuple[set[str], set[str]] | None) -> str:
    """按内容评估面读文件：暂存→索引内容；脏面 tracked→HEAD 内容；其余→盘面。

    git 故障兜底读盘——盘面是提交面的超集，宁可多扫不引入逃逸口。
    """
    if changes is not None and rel is not None:
        staged, dirty = changes
        if rel in staged or rel in dirty:
            rev = f":{rel}" if rel in staged else f"HEAD:{rel}"
            r = subprocess.run(["git", "show", rev], capture_output=True, cwd=ROOT, check=False)
            if r.returncode == 0:
                return r.stdout.decode("utf-8", "replace")
            if rel in staged and not p.exists():
                return ""  # 暂存删除：文件不贡献标记
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


# ── 主逻辑 ──────────────────────────────────────────────────────────────


def _load_check_set() -> frozenset[str] | None:
    """检查集（None = 全量模式）；设了旋钮却读不了 → 按无法判定退出，不退化成全量或空集。"""
    try:
        return gn.load_check_set()
    except gn.CheckSetError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


def _is_test_rel(rel: str, text: str) -> bool:
    """仓库相对路径是否测试文件——分类谓词单源：全量 ``find_test_files`` 与检查集子集共用（V-D-11）。

    规则：``test_*.py``（仓内任意位置，目录排除面归各模式的枚举）；frontend 下的
    ``*.test.ts(x)``；kernel 下的 .rs（tests/ 目录或 src 内嵌 ``#[cfg(test)]``）。
    """
    parts = rel.split("/")
    name = parts[-1]
    if name.startswith("test_") and name.endswith(".py"):
        return True
    if parts[0] == "frontend" and ".test." in name and name.endswith((".ts", ".tsx")):
        return True
    if parts[0] == "kernel" and name.endswith(".rs"):
        return "tests" in parts or "#[cfg(test)]" in text
    return False


def _index_text(rel: str) -> str | None:
    """索引内容（``git show :<rel>``）；不在索引面（未跟踪 / 已删除）返回 None。

    只读单个路径：检查集子集模式不调 git_face_changes()——那里的「工作树 vs 索引」
    全仓 diff 在钩子环境下要把上万个 tracked 文件逐个 stat（钩子的索引由 git 从 HEAD
    现建，没有 stat 缓存），实测约 10 秒，占掉提交时间的绝大部分。
    """
    r = subprocess.run(["git", "show", f":{rel}"], capture_output=True, cwd=ROOT, check=False)
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None


def _changed_vs_head(rel: str) -> bool:
    """该路径在索引里相对 HEAD 有无变化（= 本次提交新增/修改了它）；按路径限定，不全仓 diff。"""
    r = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "-z", "--", rel], capture_output=True, cwd=ROOT, check=False
    )
    return r.returncode == 0 and bool(r.stdout)


def main() -> int:
    parser = argparse.ArgumentParser(description="测试追溯标记校验")
    parser.add_argument("--init", action="store_true", help="用当前未标记数写入基线")
    parser.add_argument("--report", action="store_true", help="打印未标记/非法文件清单")
    args = parser.parse_args()

    valid_features = load_valid_features()
    valid_audits = load_valid_audits()
    baseline = read_baseline()

    check_set = _load_check_set()
    if args.init and check_set is not None:
        # 子集计数不是全仓未标记数：拿它写基线等于把基线悄悄收紧成假值。
        print("✗ --init 须在全量模式下运行（先取消 AGENTOS_GATE_CHECK_SET_FILE）", file=sys.stderr)
        return 2
    texts: dict[str, str] = {}
    if check_set is None:
        index = git_index_files()
        changes = git_face_changes() if index is not None else None
        files = [p for p in find_test_files() if in_commit_face(p, index)]
    else:
        # 检查集子集：只看集内、且在索引面上的测试文件（逐文件取索引内容，不做全仓 diff）
        changes = None
        for rel in sorted(check_set):
            text = _index_text(rel)
            if text is not None and _is_test_rel(rel, text):
                texts[rel] = text
        files = [ROOT / rel for rel in texts]
    unmarked: list[Path] = []
    invalid: list[tuple[Path, str]] = []

    for p in files:
        rel = rel_of(p) or ""
        text = texts[rel] if check_set is not None and rel in texts else read_commit_face_text(p, rel, changes)
        m = parse_markers(text)
        feat = m["feature"]
        if not feat:
            unmarked.append(p)
            continue
        # @feature 必须合法
        if not is_feature_valid(feat, valid_features):
            invalid.append((p, f"@feature 引用了未知功能点 '{feat}'"))
            continue
        # @vision 若填必须合法
        vis = m["vision"]
        if vis and vis not in VALID_VISIONS:
            invalid.append((p, f"@vision 非法 '{vis}'（须 V1~V6）"))
        # @audit 若填必须合法
        aud = m["audit"]
        if aud and int(aud) not in valid_audits:
            invalid.append((p, f"@audit T5#{aud} 不在 audit_round3 §⑨ 清单"))

    print("=" * 60)
    print("测试追溯标记校验（testing_rules §9）")
    print("=" * 60)
    print(f"扫描测试文件总数：{len(files)}")
    print(f"合法功能点 ID 集合：{len(valid_features)} 个；合法 T5# 编号：{sorted(valid_audits)}")
    print(f"已标记 @feature：{len(files) - len(unmarked)}；未标记：{len(unmarked)}")
    print(f"非法标记（硬失败）：{len(invalid)}")
    print(f"未标记基线（只减不增）：{baseline}")

    if args.report or invalid:
        if invalid:
            print("\n── 非法标记（必须修复）──")
            for p, msg in invalid:
                print(f"  ✗ {try_relpath(p)} — {msg}")
        if args.report and unmarked:
            print(f"\n── 未标记文件（前 50，共 {len(unmarked)}）──")
            for p in unmarked[:50]:
                print(f"  · {try_relpath(p)}")

    if args.init:
        write_baseline(len(unmarked))
        print(f"\n✅ 基线已写入：unmarked_files={len(unmarked)}")
        # --init 时非法标记仍要报，但不阻塞（用于首次建立基线）
        return 0

    # 硬失败：非法标记
    if invalid:
        print(f"\n❌ 存在 {len(invalid)} 处非法标记（引用了不存在的功能点/愿景/审查号）")
        print("   请修正标记，使其引用 test_traceability.md / T5_tests.md 中已定义的 ID。")
        return 1

    if check_set is not None:
        # 提交通道子集：本次提交新增/修改的测试文件必须带 @feature（触碰即清）；集内未动的
        # 存量未标记文件不在此判——全局未标记计数是基线棘轮族，归全量车道。
        touched = [p for p in unmarked if (touched_rel := rel_of(p)) is not None and _changed_vs_head(touched_rel)]
        if touched:
            print(f"\n❌ 本次提交新增/修改的测试文件缺 @feature（{len(touched)} 个，检查集子集）：")
            for p in touched:
                print(f"  · {try_relpath(p)}")
            print("   新增测试文件请补 @feature 标记（见 testing_rules §9）。")
            return 1
        print(
            f"\n✅ 校验通过（检查集子集）：测试文件 {len(files)} 个，非法标记 0，本次提交的测试文件均已标记；集内未动的存量未标记 {len(unmarked)} 个（基线锁归全量车道）。"
        )
        return 0
    # 基线锁：未标记数只减不增（全量模式）
    if len(unmarked) > baseline:
        print(f"\n❌ 未标记测试文件数 {len(unmarked)} > 基线 {baseline}（只减不增）")
        print("   新增测试文件请补 @feature 标记（见 testing_rules §9）；")
        print("   或治理后运行 `python scripts/check_test_traceability.py --init` 收紧基线。")
        return 1

    status = "持平" if len(unmarked) == baseline else f"减少 {baseline - len(unmarked)}"
    print(f"\n✅ 校验通过：未标记数 {len(unmarked)} ≤ 基线 {baseline}（{status}）")
    if len(unmarked) < baseline:
        print("   💡 未标记数已低于基线，可运行 --init 收紧门禁。")
    return 0


def read_baseline() -> int:
    if not BASELINE_FILE.exists():
        return 0
    m = re.search(r"unmarked_files=(\d+)", BASELINE_FILE.read_text(encoding="utf-8"))
    return int(m.group(1)) if m else 0


def write_baseline(n: int) -> None:
    BASELINE_FILE.write_text(
        f"# 测试追溯基线（未标记 @feature 的测试文件数上限，只减不增）\n"
        f"# 见 scripts/check_test_traceability.py（阶段 5.1/5.2）\n"
        f"# 治理一批未标记文件后，运行 --init 收紧该数值。\n"
        f"unmarked_files={n}\n",
        encoding="utf-8",
    )


def try_relpath(p: Path) -> str:
    try:
        return str(p.resolve().relative_to(ROOT))
    except ValueError:
        return str(p)


if __name__ == "__main__":
    sys.exit(main())
