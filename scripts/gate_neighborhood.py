"""提交增量检查：邻域图 + 检查集查询 + 提交车道分流（真源模块）。

设计真值：docs/working/c966daacaf83_需求实现gap防护方法论方案.md §十一
CI 门禁增量检查；ADR：docs/decisions/2026-11-25-precommit-incremental-neighborhood.md。

pre-commit 从全仓扫描改为增量检查：
- 检查集 = 变更集 ∪ 文档双链图 / 代码依赖图扩 N 跳（双向，默认 1，
  ``AGENTOS_GATE_HOPS`` env / ``--hops`` CLI 可配）；
- 双向扩展：改动文档的**引用者**也入集（防引用悬空——改被引文档先红的
  是引用它的文档）；
- 必须全量车道（:data:`FULL_ONLY_GATES`）移出提交通道，由 CI 车道 + nightly 全量
  兜底（提交快、合并严）；全量车道一条不删。

代码依赖图域受限语义：反向扫描只覆盖变更文件所在目录域（scripts/、
plugins/shared/ 等）——跨域隐式耦合（如 frontend 硬编码引用 scripts 路径）
图覆盖不到，由全量车道兜底（方案 §十一「漏检风险与兜底」）。

单一方向依赖：check_pre_commit → 本模块（车道映射真源移入本模块，
check_pre_commit re-export 保持既有接口）；本模块不反向 import。支持子集模式的
检查器（check_doc_paths / check_test_traceability / ruff_commit_face）只读
:func:`load_check_set`，不反向依赖钩子。
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import os
import subprocess
import sys
import warnings
from collections import defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path

import graph_model as gm

ROOT = Path(__file__).resolve().parent.parent

#: 跳数 env 旋钮（默认 1；理由见方案 §十一：直接邻域是契约破坏最直接面，
#: 2 跳起扇形膨胀——docs/working 高互链面 2 跳常覆盖半仓，成本回升快收益递减）。
HOPS_ENV = "AGENTOS_GATE_HOPS"
DEFAULT_HOPS = 1

#: 增量检查集下传旋钮：check_pre_commit 把检查集落盘后经 run_gates 子进程环境
#: 下传（env 自动透传，run_gates 零改动）；支持子集模式的检查器与执行壳
#: （check_doc_paths / check_test_traceability / check_doc_frontmatter / ruff_commit_face /
#: eslint_commit_face / gate_kernel_fmt / gate_sdk_lint）读取并把执法面收敛到检查集。
#: 未设 = 全量模式（CI 车道 / nightly / 手动）。旋钮在位即提交通道：D 族文档闸据此
#: 切到暂存面（judgment_gate.staged_scope），判 git index 而非工作区。
CHECK_SET_ENV = "AGENTOS_GATE_CHECK_SET_FILE"


class CheckSetError(RuntimeError):
    """检查集文件不可读：调用方须按「无法判定」处理，不得退化为全量或空集。"""


def load_check_set(path: str | None = None) -> frozenset[str] | None:
    """读检查集（posix 相对路径，换行分隔）；未设旋钮 = 全量模式，返回 None。"""
    raw = path or os.environ.get(CHECK_SET_ENV, "")
    if not raw:
        return None
    try:
        text = Path(raw).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CheckSetError(f"检查集文件不可读（{raw}）：{exc}") from exc
    return frozenset(line.strip() for line in text.splitlines() if line.strip())


def dump_check_set(check_set: Iterable[str], directory: Path) -> Path:
    """检查集落盘（排序去重），返回文件路径（供 :data:`CHECK_SET_ENV` 下传）。"""
    path = directory / "gate_check_set.txt"
    path.write_text("\n".join(sorted(set(check_set))) + "\n", encoding="utf-8")
    return path


#: 必须全量车道（移出提交通道，方案 §十一 分流表「必须全量」格）：
#: - doc-baseline-sync   生成物 vs .github 基线真值逐字节比对（基线棘轮族）
#: - working-index-fresh docs/working INDEX 快照新鲜度（索引新鲜度族）
#: - graph-check         全景图聚合+校验（聚合面 = 全仓提取源，非检查集可裁）
#: - kernel-clippy       全 crate 编译型检查，无法按文件裁（分钟级）；CI rust-lint 车道承载
#: - frontend-lint-type  type-aware 升档（recommendedTypeChecked，TS Program 全量构建
#:                       分钟级）；CI frontend-test 车道 + nightly 承载
#:
#: frontend-lint 已回到提交通道（2026-11-30 用户裁定，落地 ADR
#: 2026-11-25 被否方案 5 的「后续」）：配置两层化后子集模式走快车道变更集
#: （无 parserOptions.project，秒级，零容忍），全量模式原样保留——分流实现在
#: run_gates frontend-lint 门禁 shell + scripts/eslint_commit_face.py。
FULL_ONLY_GATES = frozenset(
    {
        "doc-baseline-sync",
        "working-index-fresh",
        "graph-check",
        "kernel-clippy",
        "frontend-lint-type",
    }
)

#: docs 车道提交通道保留的门禁（可增量格：只跑检查集命中的面）。
_DOC_COMMIT_GATES: tuple[str, ...] = ("doc-paths", "traceability-gate", "doc-frontmatter")

#: 提交通道门禁的提交面形态登记（ADR 2026-12-10-commit-channel-staged-scope；
#: 元门禁 V9 核对真值）。提交通道 = :data:`LANE_GATES` − :data:`FULL_ONLY_GATES`，
#: 其中每个门禁都必须在此登记，否则不得进提交通道。
#:
#: 用户裁定（2026-12-10）：提交时只跑与本次提交相关的检查，不扫整个目录。提交通道里
#: 内容一律取提交后的现实（git index = 暂存 blob；磁盘与索引一致时等价读盘）——别人
#: 的未跟踪草稿、未暂存改动不进判定。整面扫工作区的门禁一律不进提交通道：判不了
#: 暂存面就移 :data:`FULL_ONLY_GATES`，由 CI 车道承载。两种形态只差文件集：
#: - ``staged``：文件集 = git index 全面（提交后将被存在的文件全集）——跨文档判定
#:   （路径存在性、AC 依赖、配置引用）要读没被本次改动的好文档，不能按检查集裁；
#: - ``subset``：文件集 = 检查集（暂存 ∪ 邻域）∩ 索引面——逐文件判定
#:   （lint / 格式 / frontmatter）。
COMMIT_FACE: dict[str, str] = {
    "doc-paths": "staged",
    "traceability-gate": "staged",  # 暂存 blob / HEAD blob 面（tracked + staged），不读工作区
    "doc-frontmatter": "subset",  # 候选 = 暂存 diff ∩ 检查集；正文取暂存 blob
    "ac-completeness": "staged",
    "carrier-exists": "staged",
    "ac-dependencies": "staged",
    "ac-judgment-coverage": "staged",
    "plugins-lint": "subset",  # ruff_commit_face：检查集内 .py 按索引内容
    "scripts-lint": "subset",
    "config-static": "staged",
    "frontend-lint": "subset",  # eslint_commit_face：未暂存改动按索引内容喂 stdin
    "kernel-fmt": "subset",  # gate_kernel_fmt：检查集内 .rs 取暂存 blob 喂 rustfmt
    "sdk-lint": "subset",  # gate_sdk_lint：检查集内 .py 按索引内容
}

#: 提交通道形态取值域（整面扫工作区的门禁不进提交通道）。
COMMIT_FACE_KINDS = frozenset({"staged", "subset"})


def commit_channel_gate_ids() -> frozenset[str]:
    """提交通道门禁全集（LANE_GATES − FULL_ONLY_GATES 的现算值，供 V9 与测试核对）。"""
    out: set[str] = set()
    for _name, _rules, gate_ids in LANE_GATES:
        out.update(g for g in gate_ids if g not in FULL_ONLY_GATES)
    return frozenset(out)

# 车道映射真源（唯一一份；check_pre_commit re-export 保持 pc.classify_lanes 既有接口与
# 测试不变）。每条 = (车道名, 触发匹配器, 门禁 id)。匹配器三种形态：
#   含 `*`  fnmatch 通配；`.x` 后缀；其余 = 前缀。触发面对齐各门禁的扫描面——
#   traceability-gate 扫全仓测试文件，所以测试文件本身是一条车道（纯新增测试文件的
#   提交同样触发，债不等人人的下一次文档提交才暴露）；frontend-lint 扫整个 frontend/。
LANE_GATES: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "docs",
        (".md",),
        (
            "doc-baseline-sync",
            "doc-paths",
            "traceability-gate",
            "graph-check",
            "doc-frontmatter",
            "working-index-fresh",
            # AC 判断体系 D 族四闸（FP-JUDGMENT，gate-change ADR
            # docs/decisions/2026-12-09-ac-judgment-coverage-gate.md）：
            # docs/req 判定条件改动必须重验完整性/载体存在/依赖/测试绑定。
            "ac-completeness",
            "carrier-exists",
            "ac-dependencies",
            "ac-judgment-coverage",
        ),
    ),
    (
        "tests",
        ("tests/*", "test_*.py", "*/test_*.py", "*.test.ts", "*.test.tsx", "*/tests/*"),
        (
            "traceability-gate",
            # 测试文件改动重验 AC 判断点绑定与质量判据（载体指向 tests/ 的
            # 功能点判定条件随测试面演化——删函数/改名即翻红，逼同步回改文档）。
            "ac-judgment-coverage",
        ),
    ),
    ("kernel", ("kernel/",), ("kernel-fmt", "kernel-clippy")),
    ("plugins", ("plugins/shared/",), ("plugins-lint",)),
    ("sdk", ("plugins/sdk/",), ("sdk-lint",)),
    ("scripts", ("scripts/",), ("scripts-lint",)),
    ("config", ("config/",), ("config-static",)),
    ("frontend", ("frontend/",), ("frontend-lint", "frontend-lint-type")),
)

_DOC_SUFFIX = ".md"

#: 文档图内容排除段（rp_prompt_material 是语料，不是文档图节点）。
_DOC_CONTENT_EXCLUDE = "rp_prompt_material"

#: 依赖/虚拟环境/构建缓存目录的精确名单（其余形态见 :func:`is_dependency_dir` 前缀/后缀规则）。
_DEP_DIR_EXACT = frozenset(
    {
        "venv",
        "virtualenv",
        "site-packages",
        "dist-packages",
        "__pypackages__",
        "__pycache__",
        "node_modules",
        "bower_components",
        ".task_runtime",
        ".tox",
        ".nox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".hypothesis",
        ".git",
        ".eggs",
        "build",
        "dist",
        "target",
        "prereqs",
        "user_root",
        ".ai_workspaces",
        ".zcode",
    }
)


def is_dependency_dir(name: str) -> bool:
    """目录名是否为虚拟环境 / 依赖树 / 构建缓存（扫描前剪枝，防依赖树被当源码逐文件解析）。

    形态盘点（2026-11-26，仓内 os.walk 实测；共享工作树里插件可自带第二 venv）：
    ``.venv``、``.venv-<name>``（如 hindsight_memory/.venv-hindsight，2.1 万个未跟踪
    .py）、``venv``、``venv-<name>``、``node_modules``、``__pycache__``、
    ``.task_runtime``、``site-packages``、``dist-packages``、``build``、``dist``、
    ``target``、``target-<name>``、``*.egg-info``、``prereqs``（打包随附运行时整树）。
    只做排除法：识别不出的目录名一律当源码扫，不猜。
    """
    lowered = name.lower()
    if lowered in _DEP_DIR_EXACT:
        return True
    if lowered.startswith((".venv", "venv-", "target-")):
        return True
    return lowered.endswith((".egg-info", ".dist-info"))


# ── 跳数解析 ─────────────────────────────────────────────────────────


def resolve_hops(explicit: int | None = None) -> int:
    """跳数：CLI 显式值 > env ``AGENTOS_GATE_HOPS`` > 默认 1；下限 1。"""
    if explicit is not None:
        return max(1, explicit)
    raw = os.environ.get(HOPS_ENV, "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            print(f"gate-neighborhood: {HOPS_ENV}={raw!r} 非整数，回落默认 {DEFAULT_HOPS}", file=sys.stderr)
    return DEFAULT_HOPS


# ── 文档双链图 ───────────────────────────────────────────────────────


def _iter_doc_files(root: Path) -> Iterator[Path]:
    """docs/**/*.md + 根级 *.md（LIVE_DOCS 面也在引用网里）。"""
    docs = root / "docs"
    if docs.is_dir():
        for dirpath, dirnames, filenames in os.walk(docs):
            dirnames[:] = [d for d in dirnames if d != _DOC_CONTENT_EXCLUDE and not is_dependency_dir(d)]
            for fn in filenames:
                if fn.endswith(_DOC_SUFFIX):
                    yield Path(dirpath) / fn
    yield from sorted(root.glob("*.md"))


def _safe_rel(target: str) -> str | None:
    """双链目标 → 仓库相对路径；越界（.. 穿越 / 绝对路径）返回 None。"""
    if target.startswith(("/", "\\")) or ":" in target.split("/", maxsplit=1)[0]:
        return None
    parts = target.replace("\\", "/").split("/")
    if any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def build_doc_link_graph(root: Path) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """文档双链图（正反向）：``fwd[src]`` = src 引用的文件集，``back[t]`` = 引用 t 的文件集。

    边语义与 graph_aggregate 双链解析一致（doc_id → 已知路径 → 仓库文件存在），
    但不落任何状态文件、不聚合全仓节点——只读文本抓 ``[[...]]``，提交路径毫秒级。
    解析不到的目标（悬空链）不建边——悬空执法归 graph-check 全量车道。
    """
    rels: list[str] = []
    texts: dict[str, str] = {}
    doc_ids: dict[str, str] = {}
    for path in _iter_doc_files(root):
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        rels.append(rel)
        texts[rel] = text
        fields, _ = gm.parse_frontmatter(text)
        doc_id = fields.get("doc_id", "")
        if doc_id:
            doc_ids.setdefault(doc_id, rel)

    fwd: dict[str, set[str]] = {rel: set() for rel in rels}
    back: dict[str, set[str]] = {}
    for rel in rels:
        for target, _relation, _note in gm.iter_wikilinks(texts[rel]):
            safe = _safe_rel(target)
            if safe is None:
                continue
            resolved = doc_ids.get(target) or (safe if (root / safe).is_file() else None)
            if resolved is None or resolved == rel:
                continue
            fwd[rel].add(resolved)
            back.setdefault(resolved, set()).add(rel)
    return fwd, back


# ── 代码依赖图（Python import，域受限）───────────────────────────────


def _domains_of(changed: list[str]) -> tuple[str, ...]:
    """变更 .py 文件所在扫描域：plugins 收敛到 plugins/shared/，其余取顶层目录。"""
    domains: set[str] = set()
    for p in changed:
        if not p.endswith(".py"):
            continue
        parts = p.split("/")
        if parts[0] == "plugins" and len(parts) >= 2:
            domains.add("plugins/shared/" if parts[1] == "shared" else f"plugins/{parts[1]}/")
        else:
            domains.add(parts[0] + "/")
    return tuple(sorted(domains))


def build_code_dep_graph(root: Path, changed: list[str]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """代码依赖图（Python import 正反向），扫描面 = 变更文件所在域（快路径契约）。

    域内全部 .py 建 stem → 路径索引；import 顶层名命中 stem 即建边
    （粗粒度顶层名匹配：域内同名文件唯一性由 Python 模块语义保证）。
    跨域引用者不在索引（nightly 全量兜底，见模块 docstring）。
    """
    fwd: dict[str, set[str]] = {}
    back: dict[str, set[str]] = {}
    domains = _domains_of(changed)
    if not domains:
        return fwd, back

    rels: list[str] = []
    stems: dict[str, str] = {}
    for domain in domains:
        base = root / domain.rstrip("/")
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if not is_dependency_dir(d)]
            for fn in filenames:
                if not fn.endswith(".py"):
                    continue
                rel = (Path(dirpath) / fn).relative_to(root).as_posix()
                rels.append(rel)
                stems.setdefault(fn[: -len(".py")], rel)

    for rel in rels:
        try:
            # SyntaxWarning 静默（源里历史遗留的非法转义序列等）：这是邻域图的面扫描，
            # 不是语法审计——告警不进提交通道 stderr（V-D-18）；真正的解析错误仍按
            # SyntaxError/ValueError 传播（跳过该文件，不吞）。
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                tree = ast.parse((root / rel).read_text(encoding="utf-8", errors="replace"), filename=rel)
        except (OSError, SyntaxError, ValueError):
            continue
        top_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                top_names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                top_names.add(node.module.split(".")[0])
        for name in top_names:
            target = stems.get(name)
            if target and target != rel:
                fwd.setdefault(rel, set()).add(target)
                back.setdefault(target, set()).add(rel)
    return fwd, back


# ── 检查集查询 ───────────────────────────────────────────────────────


def neighborhood(root: Path, changed: list[str], hops: int | None = None) -> set[str]:
    """变更集 → 检查集：两图各扩 N 跳（双向），含变更集本身。"""
    hops_n = resolve_hops(hops)
    check: set[str] = set(changed)

    adj: dict[str, set[str]] = defaultdict(set)
    fwd_doc, back_doc = build_doc_link_graph(root)
    for s, ts in fwd_doc.items():
        for t in ts:
            adj[s].add(t)
            adj[t].add(s)
    for t, ss in back_doc.items():
        for s in ss:
            adj[t].add(s)
            adj[s].add(t)
    fwd_code, back_code = build_code_dep_graph(root, changed)
    for s, ts in fwd_code.items():
        for t in ts:
            adj[s].add(t)
            adj[t].add(s)
    for t, ss in back_code.items():
        for s in ss:
            adj[t].add(s)
            adj[s].add(t)

    frontier = set(changed)
    for _ in range(hops_n):
        nxt: set[str] = set()
        for f in frontier:
            nxt |= adj.get(f, set())
        nxt -= check
        if not nxt:
            break
        check |= nxt
        frontier = nxt
    return check


# ── 车道分流 ─────────────────────────────────────────────────────────


def classify_lanes(paths: list[str]) -> dict[str, tuple[str, ...]]:
    """按路径分车道 → 去重后的门禁 id 集（保序；完整车道映射，含必须全量）。"""
    selected: list[str] = []
    for _name, rules, gate_ids in LANE_GATES:
        hit = any(_rule_hit(rule, p) for rule in rules for p in paths)
        if hit:
            for g in gate_ids:
                if g not in selected:
                    selected.append(g)
    return {"gates": tuple(selected)}


def _rule_hit(rule: str, path: str) -> bool:
    """车道匹配器：含 ``*`` = fnmatch 通配 / ``.x`` 后缀 / 其余前缀。"""
    if "*" in rule:
        return fnmatch.fnmatchcase(path, rule)
    if rule.startswith("."):
        return path.endswith(rule)
    return path.startswith(rule)


def commit_lane_gates(paths: list[str]) -> tuple[str, ...]:
    """提交通道门禁 = 车道映射剔除必须全量车道（分流，方案 §十一）。"""
    return tuple(g for g in classify_lanes(paths)["gates"] if g not in FULL_ONLY_GATES)


# ── CLI ──────────────────────────────────────────────────────────────


def git_changed_files() -> list[str]:
    """变更集 = 暂存面（``git diff --cached --name-only``，与提交内容同集）。

    不用 ``git diff HEAD``：那会把所有会话的未暂存改动都算进来——共享工作树里，
    别人的在途文件不是「本次提交涉及的文件」。
    """
    proc = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "-z"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        print(f"gate-neighborhood: git diff --cached 失败: {proc.stderr.strip()}", file=sys.stderr)
        raise SystemExit(2)
    return [p for p in proc.stdout.split("\0") if p]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="提交增量检查：变更集 → 邻域检查集 → 提交通道门禁")
    parser.add_argument("--changed", nargs="*", help="显式变更文件列表（缺省 git diff --cached --name-only）")
    parser.add_argument("--hops", type=int, default=None, help=f"邻域扩展跳数（默认 {DEFAULT_HOPS}；env {HOPS_ENV}）")
    parser.add_argument("--gates", action="store_true", help="额外输出提交通道门禁集")
    parser.add_argument("--json", action="store_true", help="机器可读输出（pre-commit 消费）")
    ns = parser.parse_args(argv)

    changed = list(ns.changed) if ns.changed is not None else git_changed_files()
    if not changed:
        if ns.json:
            print(json.dumps({"changed": [], "check_set": [], "gates": []}, ensure_ascii=False))
        else:
            print("gate-neighborhood: 无变更（空检查集）")
        return 0

    check_set = sorted(neighborhood(ROOT, changed, hops=ns.hops))
    gates = list(commit_lane_gates(changed))
    if ns.json:
        print(
            json.dumps(
                {
                    "changed": sorted(changed),
                    "check_set": check_set,
                    "gates": gates,
                    "hops": resolve_hops(ns.hops),
                },
                ensure_ascii=False,
            )
        )
    else:
        print(f"gate-neighborhood: 变更 {len(changed)} 件 → 检查集 {len(check_set)} 件（hops={resolve_hops(ns.hops)}）")
        for rel in check_set:
            print(f"  - {rel}")
        if ns.gates:
            print(f"提交通道门禁: {','.join(gates) if gates else '（无）'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
