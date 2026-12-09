#!/usr/bin/env python3
"""引用闭包门禁：受管文件零引用孤儿（R1/R2）/ 决策点声明唯一（R3）/ 需求引用测试载体（R4）。

通用判据真值：docs/guides/引用闭包门禁通用规则.md（项目无关，判据抽象；目录结构/
文件形态全部经配置声明）。本仓配置 config/ref_closure.yaml 仅为示例。

执法模型（通用规则 §三）：
- 硬阻断：R4 需求缺真实存在的测试载体（豁免登记可放行）；
- 告警棘轮：R1/R2 孤儿数与 R3 重复声明组数走基线只减不增（基线缺位/非法 = fail-closed）；
- 豁免白名单：逐行 `path  # 归因` 登记，登记面从违例计数剔除（无归因的行不生效）。

引用解析口径（复用既有原语，不另立口径）：
- 双链/frontmatter 解析复用 scripts/graph_model.py（iter_wikilinks/parse_frontmatter）；
- 测试载体判定复用 scripts/gen_req_reverse_index.py（extract_carriers，含缺位跳过面）；
- 路径 token 抽取展开尾段（唯一尾段可作定位符，同名歧义尾段不引用任何一方）。

CLI 合同（tests/gates/test_ref_closure.py 锁定）：
    python scripts/check_ref_closure.py --scan [--json]   # 现状数据（不执法）
    python scripts/check_ref_closure.py                   # 门禁（红=1 绿=0 环境错=2）
    python scripts/check_ref_closure.py --init-baseline   # 打印当前基线值

本仓治理账本（gate-wiring V7 消费方证据）：.github/ref-closure-baseline.txt 与
.github/ref-closure-exemptions.txt 由本脚本经 config/ref_closure.yaml 的
baseline_file / exemptions_file 键间接读取——本脚本即其消费方。

纯标准库；配置解析用 mini YAML 子集（嵌套映射 + 块/行内列表，graph_model 家族口径）。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import gen_req_reverse_index as rri  # noqa: E402 —— 测试载体判定单源复用
import graph_model as gm  # noqa: E402 —— 双链/frontmatter 原语单源复用

#: 引用源文本扩展名（非文本文件只作引用目标，不当引用源）。
_TEXT_EXTS = frozenset(
    {
        ".md",
        ".py",
        ".rs",
        ".ts",
        ".tsx",
        ".js",
        ".mjs",
        ".jsx",
        ".cjs",
        ".yaml",
        ".yml",
        ".json",
        ".toml",
        ".txt",
        ".html",
        ".css",
        ".sh",
        ".bat",
        ".ps1",
    }
)

#: 路径 token（边界断定靠正则字符类：token 外字符即边界，防 `x.md` 撞 `xx.md` 子串误报；
#: 字符类含 CJK——中文命名文件是本仓一等内容，ASCII-only 会漏抽全部中文路径引用）。
_TOKEN_RE = re.compile(r"[A-Za-z0-9_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff\-./]*")

#: pathlike 判定：token 须含路径分隔符或带文件扩展名，纯中文/ASCII 散文词（如
#: 「见下文」）不进引用索引——CJK 入字符类后的噪音过滤面。
_PATHLIKE_EXT_RE = re.compile(r"\.(?:md|py|rs|ts|tsx|js|mjs|jsx|cjs|yaml|yml|json|toml|txt|html|css|sh|bat|ps1|svg)$")


def _is_pathlike(token: str) -> bool:
    return "/" in token or bool(_PATHLIKE_EXT_RE.search(token))


#: 回退枚举（git 不可用时）的硬排除前缀——与受管面 exclude 配置相互独立。
_FALLBACK_SKIP = (".git/", "node_modules/")

#: 锁文件 = 包管理器管辖面（通用规则 §1.1 排除判据「第三方依赖」），默认不受管。
_LOCK_BASENAMES = frozenset(
    {"uv.lock", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "Cargo.lock", "composer.lock", "poetry.lock"}
)

#: 归属枢纽目标类型（R3 豁免）：需求是「ADR 服务于项目需求」的常态扇入枢纽；
#: standard 是全仓「现在是什么」真值层——多份决策文档声明指向它们不是决策点重复。
# 枢纽豁免：目标是需求文档（模块级/功能点级）时，多份决策文档归属同一目标是
# 「ADR 服务于需求」的常态扇入，不算决策点重复。类型收敛后需求统一为 feature；
# record（含原 ADR/report/ledger）不豁免——多份 record 指向同一 record 才是真重复。
_HUB_TARGET_TYPES = frozenset({"feature"})

#: 别名解析候选扩展名（import 省略扩展名的常见形态；token+扩展名唯一命中才算引用）。
_ALIAS_EXTS = (".py", ".rs", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".md", ".yaml", ".yml", ".json")

#: Config 默认值单源（dataclass factory 与 schema 回落共用，禁直接实例化 Config() 取默认）。
DEFAULT_DECISION_TYPES = ("feature", "record")
DEFAULT_DECLARE_RELATIONS = ("归属", "真值", "验收")


@dataclass
class Config:
    """引用闭包配置（schema 见通用规则 §四；全部路径项目自定）。"""

    include: list[str]
    exclude: list[str] = field(default_factory=list)
    classes: dict[str, str] = field(default_factory=dict)
    decision_roots: list[str] = field(default_factory=list)
    decision_types: list[str] = field(default_factory=lambda: list(DEFAULT_DECISION_TYPES))
    declare_relations: list[str] = field(default_factory=lambda: list(DEFAULT_DECLARE_RELATIONS))
    req_root: str = ""
    req_skip_stems: list[str] = field(default_factory=list)
    req_skip_endswith: list[str] = field(default_factory=list)
    anchors: list[str] = field(default_factory=list)
    exemptions_file: str = ""
    baseline_file: str = ""


# ── 配置解析（mini YAML 子集）────────────────────────────────────────────


def _split_config_kv(stripped: str) -> tuple[str, str, bool]:
    """按 `key: value` 拆分（优先 `: ` 分隔，裸 `key:` 为空值键）；无冒号返回 has_kv=False。"""
    idx = stripped.find(": ")
    if idx >= 0:
        return stripped[:idx], stripped[idx + 2 :].strip(), True
    if stripped.endswith(":"):
        return stripped[:-1], "", True
    return stripped, "", False


def _parse_scalar(value: str) -> str | list[str]:
    """行内值解析：`[a, b]` 行内列表 / 引号包裹剥引号 / 其余原样字符串。"""
    if value.startswith("[") and value.endswith("]"):
        items = [p.strip().strip('"').strip("'") for p in value[1:-1].split(",")]
        return [p for p in items if p]
    return value.strip().strip('"').strip("'")


def parse_config_text(text: str) -> dict:
    """解析配置文本为嵌套 dict：块列表归属最近空值键；更深 k:v 把空值键转为映射。"""
    root: dict = {}
    stack: list[tuple[int, dict]] = [(-1, root)]
    pending: tuple[int, dict, str] | None = None
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        cut = stripped.find(" #")
        if cut != -1:
            stripped = stripped[:cut].strip()
            if not stripped:
                continue
        indent = len(raw) - len(raw.lstrip(" "))
        if pending is not None and indent > pending[0]:
            p_indent, p_owner, p_key = pending
            if stripped.startswith("- "):
                bucket = p_owner.setdefault(p_key, [])
                if not isinstance(bucket, list):
                    p_owner[p_key] = bucket = []
                bucket.append(_parse_scalar(stripped[2:].strip()))
                continue
            child = p_owner.setdefault(p_key, {})
            if not isinstance(child, dict):
                p_owner[p_key] = child = {}
            stack.append((p_indent, child))
            pending = None
        elif pending is not None:
            pending = None
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        owner = stack[-1][1]
        key, value, has_kv = _split_config_kv(stripped)
        if not has_kv:
            continue
        key = key.strip().strip('"').strip("'")
        if value == "":
            pending = (indent, owner, key)
            existing = owner.get(key)
            owner[key] = existing if isinstance(existing, (dict, list)) else []
        else:
            owner[key] = _parse_scalar(value)
            pending = None
    return root


def load_config(root: Path, rel: str) -> Config | None:
    """加载并校验配置；缺必需键返回 None（调用方 fail-closed 退出 2）。"""
    path = root / rel
    if not path.is_file():
        print(f"ref-closure: 配置不存在: {rel}", file=sys.stderr)
        return None
    raw = parse_config_text(path.read_text(encoding="utf-8", errors="replace"))
    managed = raw.get("managed") or {}
    include = [str(p) for p in (managed.get("include") or [])]
    req = raw.get("requirements") or {}
    if not include or not req.get("root") or not raw.get("baseline_file"):
        print("ref-closure: 配置缺必需键（managed.include / requirements.root / baseline_file）", file=sys.stderr)
        return None
    return Config(
        include=include,
        exclude=[str(p) for p in (managed.get("exclude") or [])],
        classes={str(k): str(v) for k, v in (raw.get("classes") or {}).items()},
        decision_roots=[str(p) for p in (raw.get("decision_doc_roots") or [])],
        decision_types=[str(v) for v in (raw.get("decision_types") or DEFAULT_DECISION_TYPES)],
        declare_relations=[str(v) for v in (raw.get("declare_relations") or DEFAULT_DECLARE_RELATIONS)],
        req_root=str(req["root"]),
        req_skip_stems=[str(v) for v in (req.get("skip_stems") or [])],
        req_skip_endswith=[str(v) for v in (req.get("skip_stem_endswith") or [])],
        anchors=[str(p) for p in (raw.get("anchors") or [])],
        exemptions_file=str(raw.get("exemptions_file") or ""),
        baseline_file=str(raw["baseline_file"]),
    )


# ── 受管面与引用图 ───────────────────────────────────────────────────────


def git_ls_files(root: Path) -> list[str]:
    """git 跟踪面（quotepath 关闭防中文路径八进制转义）；失败抛错由调用方回退。"""
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=off", "ls-files"],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "git ls-files failed")
    return [line.strip().replace("\\", "/") for line in proc.stdout.splitlines() if line.strip()]


def _managed(rel: str, cfg: Config) -> bool:
    """受管判定：include 前缀命中、未命中 exclude 前缀、非锁文件（包管理器管辖面）、
    文本格式（通用规则 §1.1「二进制资产默认不受管」判据——路径文本匹配对二进制不适用）。"""
    if not any(rel.startswith(p) for p in cfg.include):
        return False
    if any(rel.startswith(e) for e in cfg.exclude):
        return False
    name = rel.rsplit("/", 1)[-1]
    if name not in _LOCK_BASENAMES and not name.endswith(".lock") and not name.endswith(".lock.json"):
        return Path(rel).suffix in _TEXT_EXTS
    return False


def load_inventory(root: Path, cfg: Config) -> list[str]:
    """受管文件清单：git 跟踪面优先，git 不可用回退磁盘枚举（排除 .git/node_modules）。"""
    try:
        files = git_ls_files(root)
    except Exception:
        files = []
        for p in root.rglob("*"):
            rel = p.relative_to(root).as_posix()
            if rel.startswith(_FALLBACK_SKIP) or "/.git/" in f"/{rel}":
                continue
            if p.is_file():
                files.append(rel)
    return sorted(f for f in files if _managed(f, cfg))


def load_sources(root: Path, cfg: Config, config_rel: str) -> list[str]:
    """引用源清单 = 项目全部跟踪文本文件（不限受管面），治理账本三件除外。

    判据依据（通用规则 §1.3）：根 README / AGENTS / CHANGELOG 等未纳管面对文件的
    提及同样赋予「有位置」——受管面判定的是「谁必须有入边」，不是「谁能作引用出处」。
    排除前缀对引用源同样生效（素材池/部署副本的提及不算真实引用）；配置/豁免/基线
    三个治理账本自身不得作引用源——否则「摘除豁免行」后残留提及会构成假入边（防
    假绿：豁免登记给的是执法豁免，不是引用关系）。
    """
    skip = {p for p in (config_rel, cfg.exemptions_file, cfg.baseline_file) if p}
    try:
        files = git_ls_files(root)
    except Exception:
        files = []
        for p in root.rglob("*"):
            rel = p.relative_to(root).as_posix()
            if rel.startswith(_FALLBACK_SKIP) or "/.git/" in f"/{rel}":
                continue
            if p.is_file():
                files.append(rel)
    return sorted(
        f
        for f in files
        if f not in skip and Path(f).suffix in _TEXT_EXTS and not any(f.startswith(e) for e in cfg.exclude)
    )


def class_of(rel: str, cfg: Config) -> str:
    """归属类别：最长前缀命中 classes；未命中归 other。"""
    best = ""
    for prefix, cls in cfg.classes.items():
        if rel.startswith(prefix) and len(prefix) > len(best):
            best, best_cls = prefix, cls
    return best_cls if best else "other"


def tail_segments(rel: str) -> list[str]:
    """路径的全部连续尾段（含完整路径）：`a/b/c.py` → [a/b/c.py, b/c.py, c.py]。"""
    parts = rel.split("/")
    return ["/".join(parts[i:]) for i in range(len(parts))]


def load_exemptions(root: Path, cfg: Config) -> set[str]:
    """豁免账本：`path  # 归因` 逐行；无归因注释的行不生效（通用规则 §五.8）。"""
    if not cfg.exemptions_file:
        return set()
    path = root / cfg.exemptions_file
    if not path.is_file():
        return set()
    out: set[str] = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        path_part = stripped.split("#", 1)[0].strip()
        if "#" not in stripped:
            print(f"ref-closure: 豁免行缺归因注释（不生效）: {stripped}", file=sys.stderr)
            continue
        if path_part:
            out.add(path_part)
    return out


def _alias_hits(token: str, segment_map: dict[str, set[str]]) -> set[str]:
    """无扩展名 token 的别名解析（import 省略扩展名等形态）。

    token+候选扩展名逐个试配尾段；全部命中收敛到同一个文件才算引用，
    多文件命中（bell.tsx 与 bell.ts 并存）= 歧义不算——防假绿同口径。
    """
    if _PATHLIKE_EXT_RE.search(token):
        return set()
    hits: set[str] = set()
    for ext in _ALIAS_EXTS:
        for seg in tail_segments(token + ext):
            files = segment_map.get(seg)
            if files:
                hits |= files
    return hits if len(hits) == 1 else set()


def scan(root: Path, cfg: Config, config_rel: str = "") -> dict:
    """单遍扫描：受管面 → 引用图（源=全仓跟踪文本）→ 孤儿/重复声明组/需求缺载体。只读不改。"""
    managed = load_inventory(root, cfg)
    segment_map: dict[str, set[str]] = {}
    for rel in managed:
        for seg in tail_segments(rel):
            segment_map.setdefault(seg, set()).add(rel)

    texts: dict[str, str] = {}
    doc_id_map: dict[str, str] = {}
    fm_types: dict[str, str] = {}
    fm_status: dict[str, str] = {}
    for rel in load_sources(root, cfg, config_rel):
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        texts[rel] = text
        fields, _body = gm.parse_frontmatter(text)
        did = fields.get("doc_id", "")
        if did:
            doc_id_map[did] = rel
        if fields.get("type"):
            fm_types[rel] = fields["type"]
        if fields.get("status"):
            fm_status[rel] = fields["status"]

    # 引用抽取：路径尾段（含代码块内真实路径）+ 无扩展名 import 别名（唯一命中）
    # + 双链 doc_id 精确解析。
    referenced: dict[str, set[str]] = {}
    for src, text in texts.items():
        for tok in set(_TOKEN_RE.findall(text)):
            if not _is_pathlike(tok):
                continue
            for seg in tail_segments(tok):
                referenced.setdefault(seg, set()).add(src)
            for hit in _alias_hits(tok, segment_map):
                for seg in tail_segments(hit):
                    referenced.setdefault(seg, set()).add(src)
        for target, _relation, _note in gm.iter_wikilinks(text):
            resolved = doc_id_map.get(target.strip())
            if resolved:
                for seg in tail_segments(resolved):
                    referenced.setdefault(seg, set()).add(src)

    anchors = set(cfg.anchors)
    exempt = load_exemptions(root, cfg)
    orphans: list[dict[str, str]] = []
    for rel in managed:
        if rel in anchors or rel in exempt:
            continue
        inbound = any(
            segment_map.get(seg) == {rel} and referenced.get(seg, set()) - {rel} for seg in tail_segments(rel)
        )
        if not inbound:
            orphans.append({"path": rel, "class": class_of(rel, cfg)})
    orphans.sort(key=lambda o: o["path"])

    # R3：决策文档（roots ∩ frontmatter type）以声明类关系指向同一目标 ≥2 份 = 重复组。
    # 枢纽豁免：目标 type ∈ requirement/standard 时多份声明指向是「ADR 服务于需求」
    # 常态扇入（通用规则 §1.4），不算决策点重复。
    decl: dict[str, set[str]] = {}
    decision_roots = tuple(cfg.decision_roots)
    for rel, text in texts.items():
        if not rel.endswith(".md") or not rel.startswith(decision_roots):
            continue
        if fm_types.get(rel) not in cfg.decision_types:
            continue
        for target, relation, _note in gm.iter_wikilinks(text):
            if (relation or "").split("|")[0].strip() not in cfg.declare_relations:
                continue
            t = target.strip()
            hits = segment_map.get(t)
            resolved = doc_id_map.get(t) or (next(iter(hits)) if hits and len(hits) == 1 else None)
            if resolved and resolved != rel and fm_types.get(resolved) not in _HUB_TARGET_TYPES:
                decl.setdefault(resolved, set()).add(rel)
    dup_groups = [{"target": t, "docs": sorted(ds)} for t, ds in sorted(decl.items()) if len(ds) >= 2]

    # R4：需求主文档必须引用 ≥1 个真实存在的测试载体。
    #
    # 两类豁免（新文档体系下引入）：
    # 1. 补充说明（design.md 等）：功能点目录下存在同名主文件时，其余文件属
    #    「服务于该功能点的材料」，不承担 AC 清单职责，不适用 R4。
    req_violations: list[str] = []
    for rel in managed:
        if not rel.startswith(cfg.req_root) or not rel.endswith(".md"):
            continue
        stem = Path(rel).stem
        if stem in cfg.req_skip_stems or any(stem.endswith(s) for s in cfg.req_skip_endswith):
            continue
        parent_rel = Path(rel).parent
        main_rel = parent_rel / (parent_rel.name + ".md")
        if (root / main_rel).is_file() and main_rel != Path(rel):
            continue
        # 草稿（draft）是尚未实现的设计，不承诺载体存在；签发为 active
        # 才意味着「这些断言现在就能跑」，此时载体必须真实存在。
        if fm_status.get(rel) != "active":
            continue
        text = texts.get(rel, "")
        found, _missing = rri.extract_carriers(text, root)
        if found:
            continue
        if rel not in exempt:
            req_violations.append(rel)
    req_violations.sort()

    by_class: dict[str, int] = {}
    for o in orphans:
        by_class[o["class"]] = by_class.get(o["class"], 0) + 1
    return {
        "managed_count": len(managed),
        "orphans": orphans,
        "orphan_count_by_class": by_class,
        "duplicate_decl_groups": dup_groups,
        "req_missing_carriers": req_violations,
    }


def load_baseline(root: Path, cfg: Config) -> dict[str, int] | None:
    """基线账本：`orphans: N` / `duplicate_decl_groups: N`；缺位/非法返回 None（fail-closed）。"""
    path = root / cfg.baseline_file
    if not path.is_file():
        return None
    out: dict[str, int] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = stripped.partition(":")
        if not sep:
            return None
        try:
            out[key.strip()] = int(value.strip())
        except ValueError:
            return None
    if "orphans" not in out or "duplicate_decl_groups" not in out:
        return None
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="引用闭包门禁（判据见 docs/guides/引用闭包门禁通用规则.md）")
    parser.add_argument("--root", help="仓库根（缺省 = 脚本所在仓；测试注入用）")
    parser.add_argument("--config", default="config/ref_closure.yaml", help="配置路径（相对 root）")
    parser.add_argument("--scan", action="store_true", help="扫描模式：只出现状数据，不执法")
    parser.add_argument("--json", action="store_true", help="扫描输出 JSON（配合 --scan）")
    parser.add_argument("--init-baseline", action="store_true", help="打印当前基线值（供首次冻结/收紧）")
    ns = parser.parse_args(argv)

    root = Path(ns.root).resolve() if ns.root else Path(__file__).resolve().parent.parent
    cfg = load_config(root, ns.config)
    if cfg is None:
        return 2
    data = scan(root, cfg, ns.config)

    if ns.scan:
        if ns.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(f"受管文件 {data['managed_count']} 个")
            print(f"零引用孤儿 {len(data['orphans'])} 个（{data['orphan_count_by_class']}）")
            for o in data["orphans"]:
                print(f"  - [{o['class']}] {o['path']}")
            print(f"决策点重复声明组 {len(data['duplicate_decl_groups'])} 组")
            for g in data["duplicate_decl_groups"]:
                print(f"  - {g['target']} <- {', '.join(g['docs'])}")
            print(f"需求缺测试载体 {len(data['req_missing_carriers'])} 份")
            for r in data["req_missing_carriers"]:
                print(f"  - {r}")
        return 0

    if ns.init_baseline:
        print(f"orphans: {len(data['orphans'])}")
        print(f"duplicate_decl_groups: {len(data['duplicate_decl_groups'])}")
        return 0

    baseline = load_baseline(root, cfg)
    if baseline is None:
        print(
            f"ref-closure: 基线缺位或非法: {cfg.baseline_file}（fail-closed，--init-baseline 取当前值）",
            file=sys.stderr,
        )
        return 2

    errors: list[str] = []
    hard = data["req_missing_carriers"]
    if hard:
        listed = ", ".join(hard[:10]) + ("…" if len(hard) > 10 else "")
        errors.append(f"R4 硬阻断：{len(hard)} 份需求无真实测试载体（豁免后）: {listed}")
    n_orphan, n_dup = len(data["orphans"]), len(data["duplicate_decl_groups"])
    if n_orphan > baseline["orphans"]:
        errors.append(f"R1/R2 棘轮：孤儿 {n_orphan} > 基线 {baseline['orphans']}（只减不增）")
    if n_dup > baseline["duplicate_decl_groups"]:
        errors.append(f"R3 棘轮：重复声明组 {n_dup} > 基线 {baseline['duplicate_decl_groups']}（只减不增）")
    if errors:
        print(f"ref-closure: {len(errors)} 项违例：", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1
    print(
        f"ref-closure: 通过（受管 {data['managed_count']}，孤儿 {n_orphan}/{baseline['orphans']}，"
        f"重复声明组 {n_dup}/{baseline['duplicate_decl_groups']}，R4 缺载体 0）"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
