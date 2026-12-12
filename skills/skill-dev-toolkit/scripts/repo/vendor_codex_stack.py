#!/usr/bin/env python3
# @feature: FP-EXEC 命令执行面 | @ci: python-coverage
"""把 derive_exec_closure 算出的闭包落成上游副本。

文件分四种形态：
- verbatim：保留文件逐字拷贝，字节一致；
- derived：根文件、声明了被裁子模块的父文件、依赖清单——只做删法（删被裁模块的声明、删没被
  保留文件用到的依赖条目、删指向已裁模块的根上 re-export、删因裁剪而悬空的根上代码项），根文件与
  父文件末尾接垫片；
- shim：垫片占位，承接保留文件对被裁模块的引用，上游没有这些文件；
- test：随父模块保留的上游测试文件，逐字拷贝。

每个文件的上游 SHA-256 与形态记进 UPSTREAM.toml，搬运清单 INVENTORY.md 由同一份计划生成。
上游目录只当数据读；产物写到 --out，不要求在仓内。

往落过的目录里重跑（上游更新后）：垫片与垫片 crate 是适配层的地盘，落过就不再覆盖，不再引用
也不删（报出来交人工处置）；上一轮登记的其余产物，这一轮不产出的删掉。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tomllib
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import derive_exec_closure as dec

VERBATIM = "verbatim"
DERIVED = "derived"
SHIM = "shim"
TEST = "test"

WIRE_HEAD = "// ---- 垫片接线：本仓生成，上游无此段（vendor_codex_stack.py 维护）----"
SHIM_DIR = "shim"
ROOT_NOTE = "删悬空代码项与没用的 re-export；"

_HEADER_RE = re.compile(r"^\s*\[{1,2}([^\]]+?)\]{1,2}\s*(?:#.*)?$")
_ENTRY_RE = re.compile(r"""^\s*([A-Za-z0-9_.-]+|"[^"]+"|'[^']+')\s*=""")
_MEMBERS_RE = re.compile(r"(?m)^members\s*=\s*\[[^\]]*\]")
_WORKSPACE_DEP_RE = re.compile(r"\bworkspace\s*=\s*true\b")
_MOD_DECL_RE = re.compile(r"(?m)^([ \t]*)(pub(?:\([^)]*\))?[ \t]+)?mod[ \t]+([A-Za-z_]\w*)[ \t]*;")
_USE_RE = re.compile(r"(?m)^[ \t]*((?:pub(?:\([^)]*\))?[ \t]+)?use[ \t]+)")
_ROOT_NAME_RE = re.compile(r"crate::(\{[^}]*\}|[A-Za-z_]\w*)")
_TARGET_SECTIONS = ("bin", "test", "bench", "example")
_STD_ROOTS = frozenset({"std", "core", "alloc", "proc"})


class VendorError(Exception):
    """计划或上游源码与预期对不上。"""


# ---------------------------------------------------------------- TOML


def _code(line: str) -> str:
    """去掉注释与字符串内容（引号保留），用来认条目与数括号。"""
    out: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(line):
        char = line[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = None
                out.append(char)
            else:
                out.append(" ")
        elif char in "\"'":
            quote = char
            out.append(char)
        elif char == "#":
            break
        else:
            out.append(char)
        index += 1
    return "".join(out)


@dataclass(frozen=True)
class Section:
    """TOML 的一个表。header 是表头原文，首段（第一个表头之前）为 None；行号左闭右开。"""

    header: str | None
    head_line: int | None
    body: int
    end: int


def toml_sections(text: str) -> list[Section]:
    lines = text.split("\n")
    marks: list[tuple[int, str | None]] = [
        (index, match.group(1).strip()) for index, line in enumerate(lines) if (match := _HEADER_RE.match(line))
    ]
    if not marks or marks[0][0] > 0:
        marks.insert(0, (0, None))
    sections: list[Section] = []
    for position, (start, header) in enumerate(marks):
        end = marks[position + 1][0] if position + 1 < len(marks) else len(lines)
        head_line = start if header is not None else None
        sections.append(Section(header, head_line, start + 1 if header is not None else start, end))
    return sections


def _dep_key(raw: str) -> str:
    """条目键去掉点分后缀：`tokio-util.workspace = true` 是依赖 tokio-util 的点分写法（带引号的键原样）。"""
    return raw if raw[0] in "\"'" else raw.split(".", 1)[0]


def entry_spans(lines: Sequence[str], start: int, end: int) -> list[tuple[str, int, int]]:
    """表内的顶层条目 (键, 起始行, 末行之后)；数组与行内表跨行时按括号深度归到同一条目。"""
    spans: list[tuple[str, int, int]] = []
    key: str | None = None
    depth = 0
    begin = 0
    for index in range(start, end):
        code = _code(lines[index])
        if key is None:
            match = _ENTRY_RE.match(code)
            if match is None:
                continue
            key, begin = _dep_key(match.group(1)), index
        depth += code.count("[") + code.count("{") - code.count("]") - code.count("}")
        if depth <= 0:
            spans.append((key, begin, index + 1))
            key = None
            depth = 0
    return spans


def _take_comments(lines: Sequence[str], removed: set[int], start: int) -> None:
    """把 start 之上紧贴的注释行（空行之前的连续 `#` 行）一并标记删除：它们说的是被删的那条。"""
    while start > 0 and lines[start - 1].strip().startswith("#"):
        start -= 1
        removed.add(start)


def _drop_tail_comments(lines: Sequence[str], removed: set[int], floor: int, end: int) -> None:
    """表尾最后一条被删后，跟在它后面的注释一并删（如「取消注释可本地调试」）；紧贴下一个表头的归下一个表。"""
    index = end - 1
    while index >= floor:
        text = lines[index].strip()
        if not text:
            index -= 1
            continue
        if not text.startswith("#") or (index + 1 < len(lines) and _HEADER_RE.match(lines[index + 1])):
            break
        removed.add(index)
        index -= 1


_BIN_NAME_RE = re.compile(r"(?m)^\s*name\s*=\s*\"([^\"]+)\"")


def _section_text(manifest_text: str, section: Section) -> str:
    return "\n".join(manifest_text.split("\n")[section.body : section.end])


def _section_keys(text: str, section: Section) -> set[str]:
    lines = text.split("\n")
    return {key for key, _begin, _end in entry_spans(lines, section.body, section.end)}


def _drop_key(text: str, section: Section) -> str:
    """条目删除表的键：表头；[[bin]] 这类同名多段的表带上段里的目标名，好逐段处置。"""
    if section.header not in _TARGET_SECTIONS:
        return section.header or ""
    names = _BIN_NAME_RE.findall(_section_text(text, section))
    return f"{section.header}@{names[0]}" if names else section.header


def drop_entries(text: str, drop: Mapping[str, set[str]]) -> tuple[str, list[str]]:
    """按删除表删条目；条目紧贴上方的注释、整表删空时的表头连同其上方注释一起删。

    返回 (新文本, 被删条目的「表头.键」)。
    """
    lines = text.split("\n")
    removed: set[int] = set()
    dropped: list[str] = []
    for section in toml_sections(text):
        keys = drop.get(_drop_key(text, section), set())
        if not keys:
            continue
        spans = entry_spans(lines, section.body, section.end)
        hit = [(key, begin, end) for key, begin, end in spans if key in keys]
        if not hit:
            continue
        dropped.extend(f"{section.header}.{key}" for key, _begin, _end in hit)
        for _key, begin, end in hit:
            removed.update(range(begin, end))
            _take_comments(lines, removed, begin)
        if len(hit) == len(spans) and section.head_line is not None:
            removed.add(section.head_line)
            _take_comments(lines, removed, section.head_line)
        if spans and spans[-1] in hit:  # 表尾条目被删，后面的注释跟着它走
            kept_end = max((span[2] for span in spans if span not in hit), default=section.body)
            _drop_tail_comments(lines, removed, kept_end, section.end)
    return "\n".join(line for index, line in enumerate(lines) if index not in removed), dropped


def _table_kind(header: str) -> str | None:
    """依赖表的类别；带 target 前缀的（[target.'cfg(windows)'.dev-dependencies]）同样认。"""
    for name, kind in (("dependencies", "normal"), ("dev-dependencies", "dev"), ("build-dependencies", "build")):
        if header == name or (header.startswith("target.") and header.endswith(f".{name}")):
            return kind
    return None


def _dep_owner(header: str) -> str | None:
    """表头归属的依赖表：`dependencies` 这类本表，或 `[dependencies.名字]` 子表写法里的那个父表。"""
    kind = _table_kind(header)
    if kind is not None:
        return header
    for tail in ("dependencies.", "dev-dependencies.", "build-dependencies."):
        cut = header.rfind(tail)
        owner = header[: cut + len(tail) - 1]
        if cut != -1 and (cut == 0 or header[cut - 1] in ".`'\"") and _table_kind(owner) is not None:
            return owner
    return None


def _keys(text: str, header: str) -> set[str]:
    return {key for section in toml_sections(text) if section.header == header for key in _section_keys(text, section)}


def build_script(manifest_text: str, crate: Path) -> Path | None:
    """清单声明的构建脚本；声明了但文件不在（或没声明且没有 build.rs）返回 None。"""
    declared = tomllib.loads(manifest_text).get("package", {}).get("build")
    if declared is None:
        return (crate / "build.rs") if (crate / "build.rs").is_file() else None
    path = declared if isinstance(declared, str) else None
    return (crate / path) if path and (crate / path).is_file() else None


_BUILD_ASSET_LITERAL_RE = re.compile(r'"([^"\\\n]+)"')


def build_script_assets(build: Path, crate: Path) -> list[Path]:
    """构建脚本按文件名引用的同 crate 资产（如 MSVC 的 `.manifest`）。

    构建脚本常把文件名写成字面量再 `join` 到 `CARGO_MANIFEST_DIR`；源码扫描看不见这层引用，
    资产会漏落。只认不带路径分隔与通配的纯文件名，且必须真是 crate 根下的文件。
    """
    assets: list[Path] = []
    text = build.read_text(encoding="utf-8", errors="replace")
    for match in _BUILD_ASSET_LITERAL_RE.finditer(text):
        name = match.group(1)
        if any(ch in name for ch in "/\\:$={}*?"):
            continue
        candidate = crate / name
        if candidate.is_file() and candidate != build and candidate not in assets:
            assets.append(candidate)
    return assets


def crate_manifest_plan(
    manifest_text: str,
    keep_normal: Iterable[str],
    keep_dev: Iterable[str],
    keep_build: Iterable[str],
    keep_bins: Iterable[str] = (),
) -> dict[str, set[str]]:
    """crate 清单里要删的条目：没被保留文件用到的依赖、包元数据、独立目标（没随 crate 搬走的）。

    依赖子表（`[dependencies.名字]`）整个表算一个依赖：没用就整表删。[[bin]] 只留 keep_bins 点名的。
    """
    keep = {"normal": set(keep_normal), "dev": set(keep_dev), "build": set(keep_build)}
    drop: dict[str, set[str]] = {}
    for section in toml_sections(manifest_text):
        header = section.header or ""
        owner = _dep_owner(header)
        if owner is not None:
            wanted = keep[_table_kind(owner) or "normal"]
            if header == owner:
                drop[header] = _keys(manifest_text, header) - wanted
            elif header[len(owner) + 1 :] not in wanted:
                drop[header] = _keys(manifest_text, header)
        elif header == "package.metadata" or header.startswith("package.metadata.") or header in _TARGET_SECTIONS:
            if header == "bin" and any(
                name in keep_bins for name in _BIN_NAME_RE.findall(_section_text(manifest_text, section))
            ):
                continue
            drop.setdefault(_drop_key(manifest_text, section), set()).update(_section_keys(manifest_text, section))
    return drop


def _inherited(body: str) -> bool:
    """依赖条目是否从工作区继承：写了 workspace = true，或者是没给 version / path / git 的子表。"""
    if _WORKSPACE_DEP_RE.search(body):
        return True
    return not re.search(r"(?m)^\s*(version|path|git)\s*=", body)


def workspace_keys_used(manifest_text: str, drop: Mapping[str, set[str]]) -> set[str]:
    """留得住、且从工作区继承的依赖键——工作区根清单要留它们。"""
    lines = manifest_text.split("\n")
    used: set[str] = set()
    for section in toml_sections(manifest_text):
        header = section.header or ""
        owner = _dep_owner(header)
        if owner is None:
            continue
        spans = entry_spans(lines, section.body, section.end)
        if header != owner:
            # 子表写法：整个表是一个依赖
            if spans and not drop.get(header) and _inherited("\n".join(lines[spans[0][1] : spans[-1][2]])):
                used.add(header[len(owner) + 1 :])
            continue
        for key, begin, end in spans:
            if key not in drop.get(header, set()) and _inherited("\n".join(lines[begin:end])):
                used.add(key)
    return used


def workspace_manifest_plan(root_text: str, used_keys: Iterable[str], patched: Iterable[str]) -> dict[str, set[str]]:
    """工作区根清单里要删的条目：没用到的 [workspace.dependencies]、裁后用不上的补丁、元数据。

    补丁只留 [patch.crates-io] 里点名的那些；别的补丁段（钉在某个 git 源 URL 上的）整段删。
    """
    used = set(used_keys)
    keep_patch = {name.replace("_", "-") for name in patched}
    drop: dict[str, set[str]] = {}
    for section in toml_sections(root_text):
        header = section.header or ""
        keys = _keys(root_text, header)
        if header == "workspace.dependencies":
            drop[header] = keys - used
        elif header.startswith("patch."):
            drop[header] = (
                keys
                if header != "patch.crates-io"
                else {key for key in keys if key.replace("_", "-") not in keep_patch}
            )
        elif header == "workspace":
            drop[header] = keys - {"resolver", "members"}
        elif header == "workspace.package" or header.startswith("workspace.lints") or header.startswith("profile."):
            continue
        else:
            drop[header] = keys
    return drop


def with_members(text: str, members: Sequence[str]) -> str:
    """把 [workspace] 的 members 换成给定成员目录（排序后写入，输出与调用方顺序无关）。"""
    if not _MEMBERS_RE.search(text):
        raise VendorError("工作区根清单里没有 members 数组")
    block = "members = [\n" + "".join(f'    "{name}",\n' for name in sorted(members)) + "]"
    return _MEMBERS_RE.sub(lambda _match: block, text, count=1)


# ---------------------------------------------------------------- Rust 源文件


def _top_level(scan: str) -> list[int]:
    """scan 每个位置之前的花括号深度；深度为 0 的位置在文件顶层。"""
    depth = 0
    out = [0]
    for char in scan:
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        out.append(depth)
    return out


@dataclass(frozen=True)
class ModDeclSpan:
    """顶层的一条 `mod name;` 声明：行号左闭右开，start 含紧贴上方的属性与注释。"""

    name: str
    visibility: str
    start: int
    end: int


def _attached_start(scan_lines: Sequence[str], raw_lines: Sequence[str], decl: int) -> int:
    """语句上方紧贴的属性（可跨行）与注释的起始行；遇到空行或其它内容停。

    从语句往上走：注释整行带走；`#[` 开头的行起一个属性，按括号差一直收到配平为止
    （先遇到收尾行时同理往上找它的 `#[`）。收到 `#!` 开头的行就整段不算：那是属于
    整个文件的内部属性，不能跟着某条语句走。
    """
    return _attached(scan_lines, raw_lines, decl)[0]


def _attached(scan_lines: Sequence[str], raw_lines: Sequence[str], decl: int) -> tuple[int, list[str]]:
    """同 _attached_start；一并返回这些属性各自的文本（压成一行）。

    从语句往上走：注释整行带走；`#[` 开头的行起一个属性，行内方括号没收平就还在它的头部，
    由上面的行来收；先遇到属性的中段/收尾行时按方括号差往上找到它的 `#[` 行——没找到就不算属性
    （上一条语句以 `];` 收尾时别把它吃进来）。
    """
    start = decl
    pending = 0  # 已收到的行里还没配上 `[` 的 `]` 个数
    lines: list[str] = []  # 跨行属性已收到的行（自下而上）
    attrs: list[str] = []
    while start > 0:
        raw = raw_lines[start - 1].strip()
        if not raw:
            break
        if raw.startswith("#!"):
            return (start, attrs) if not lines else (decl, [])
        opens, closes = scan_lines[start - 1].count("["), scan_lines[start - 1].count("]")
        if lines:
            lines.append(raw)
            pending = max(pending - (opens - closes), 0)
            if not pending:
                if not raw.startswith("#["):
                    return decl, []
                attrs.append(" ".join(" ".join(reversed(lines)).split()))
                lines = []
        elif raw.startswith("//"):
            pass
        elif raw.startswith("#["):  # 先遇到的一定是单行属性：跨行的，它的收尾行紧贴在语句上方，先被遇到
            attrs.append(" ".join(raw.split()))
        elif closes > opens:
            pending, lines = closes - opens, [raw]
        else:
            break
        start -= 1
    return (start, attrs) if not lines else (decl, [])


def mod_decl_spans(text: str) -> list[ModDeclSpan]:
    """文件顶层的 `mod name;` 声明（行内块与函数体内的不算）。"""
    scan, _source = dec.code_text(text)
    depths = _top_level(scan)
    scan_lines = scan.split("\n")
    raw_lines = text.split("\n")
    out: list[ModDeclSpan] = []
    for match in _MOD_DECL_RE.finditer(scan):
        if depths[match.start()]:
            continue
        decl = scan.count("\n", 0, match.start())
        out.append(
            ModDeclSpan(
                name=match.group(3),
                visibility=f"{match.group(2).strip()} mod" if match.group(2) else "mod",
                start=_attached_start(scan_lines, raw_lines, decl),
                end=decl + 1,
            )
        )
    return out


@dataclass(frozen=True)
class Wiring:
    """在某个父模块文件里声明一个垫片模块：path 是 #[path] 值（相对本文件目录）。"""

    name: str
    visibility: str
    path: str

    def render(self) -> str:
        return f'#[path = "{self.path}"]\n{self.visibility} {self.name};'


def derive_module_file(text: str, pruned: Iterable[str], wiring: Sequence[Wiring] = ()) -> tuple[str, list[str]]:
    """删掉被裁子模块的声明，末尾接垫片声明。返回 (新文本, 删掉的声明名)。"""
    pruned = set(pruned)
    remove: set[int] = set()
    removed: list[str] = []
    for span in mod_decl_spans(text):
        if span.name in pruned:
            removed.append(span.name)
            remove.update(range(span.start, span.end))
    text = "\n".join(line for index, line in enumerate(text.split("\n")) if index not in remove)
    if wiring:
        text = text.rstrip("\n") + "\n\n" + WIRE_HEAD + "\n" + "\n".join(item.render() for item in wiring) + "\n"
    return text, removed


@dataclass(frozen=True)
class UseSpan:
    """顶层的一条 use 语句（字符区间含分号）、它展开后的叶子，以及它是否只在测试构建里存在。"""

    start: int
    end: int
    visibility: str
    leaves: tuple[tuple[tuple[str, ...], str | None], ...]
    test_only: bool


def _test_attr(attr: str) -> bool:
    body = attr[len("#[cfg(") : -2] if attr.startswith("#[cfg(") and attr.endswith(")]") else ""
    return bool(body) and dec.cfg_implies_test(body)


def leaf_name(path: tuple[str, ...], alias: str | None) -> str:
    """use 叶子引入的名字：别名优先。"""
    return alias or (path[-1] if path else "")


def use_spans(text: str) -> list[UseSpan]:
    scan, source = dec.code_text(text)
    depths = _top_level(scan)
    scan_lines, raw_lines = scan.split("\n"), text.split("\n")
    out: list[UseSpan] = []
    for match in _USE_RE.finditer(scan):
        if depths[match.start()]:
            continue
        end = scan.index(";", match.end())
        _first, attrs = _attached(scan_lines, raw_lines, scan.count("\n", 0, match.start()))
        out.append(
            UseSpan(
                match.start(),
                end + 1,
                (match.group(1) or "").strip(),
                tuple(dec.use_items(source[match.end() : end])),
                any(_test_attr(attr) for attr in attrs),
            )
        )
    return out


def root_names_used(scans: Iterable[str]) -> set[str]:
    """保留文件经 `crate::名字` 直接用到的 crate 根上的名字（根 re-export 不能删）。"""
    names: set[str] = set()
    for scan in scans:
        for match in _ROOT_NAME_RE.finditer(scan):
            token = match.group(1)
            if token.startswith("{"):
                names.update(
                    part.strip().split("::")[-1].split(" as ")[0] for part in token[1:-1].split(",") if part.strip()
                )
            else:
                names.add(token)
    return names


@dataclass
class RootUsePlan:
    """根文件里 use 语句的处置：整条删掉的区间、要改写的语句、为了根 re-export 要垫的模块。

    missing 是处置之后根文件里不再存在的名字（被删的 use 引入的）。
    """

    dropped: list[tuple[int, int]] = field(default_factory=list)
    rewrite: dict[int, tuple[int, str]] = field(default_factory=dict)
    shim_modules: set[tuple[str, ...]] = field(default_factory=set)
    missing: set[str] = field(default_factory=set)

    @property
    def empty(self) -> bool:
        return not self.dropped and not self.rewrite


def root_self_names(text: str) -> set[str]:
    """根文件代码（use 语句之外）用到的名字里，由顶层 pub use 引入的那些：这些 re-export 删不得。

    名字出现在别的 use 路径首段也算用到（`pub(crate) use elevated::ipc;` 之后的
    `pub use ipc::Payload;` 拿它当模块名）。
    """
    code = dec.strip_use_statements(dec.code_text(text)[0])
    spans = use_spans(text)
    heads = {path[0] for span in spans for path, _alias in span.leaves if len(path) > 1}
    names: set[str] = set()
    for span in spans:
        if span.visibility.startswith("pub"):
            names.update(
                name
                for name in dec.imported_names(span.leaves)
                if name != "*" and (dec.name_used(name, code) or name in heads)
            )
    return names


def use_module(path: tuple[str, ...], declared_top: Iterable[str]) -> tuple[str, ...] | None:
    """use 叶子指向的本 crate 模块；指向别的 crate 或 std 的返回 None。"""
    if not path:
        return None
    if path[0] in ("crate", "self"):
        return tuple(path[1:-1])
    return tuple(path[:-1]) if path[0] in declared_top else None


def plan_root_uses(
    text: str,
    kept: set[tuple[str, ...]],
    externs: Iterable[str],
    referenced: Iterable[str],
    modules: Iterable[tuple[str, ...]],
    carried: Iterable[tuple[str, ...]] = (),
) -> RootUsePlan:
    """根上的 use 语句怎么处置。

    非 pub 的 use 一律留：看着没用的导入可能在给方法调用提供 trait。只在测试构建里存在的 use 例外
    （`#[cfg(test)] use tests::helper;`）：目标模块没保留、也没随测试带走（carried）的删掉，不为它垫模块。
    pub use 是 re-export，名字有人用才留——保留文件写了 `crate::名字`、别的 crate 引用了（都在 referenced 里），
    或根文件代码用到了；glob 看不出用到谁，照留。目标模块已裁就垫模块。
    不带前缀、直接指名根上声明的子模块的路径（`use child::thing;`）按 self:: 同样处理；根上的内联模块
    （`mod m { … }`、`pub use m::X;`）同样算本 crate 的模块。
    目标是不是模块、有没有被裁，以 modules（本 crate 的模块表）为准：路径穿过枚举
    （`parser::ParseError::*`）时谈不上垫模块。
    """
    extern_idents = set(externs)
    referenced_names = set(referenced)
    self_names = root_self_names(text)
    module_paths = set(modules)
    declared_top = {module[0] for module in module_paths if len(module) == 1}
    declared_top |= {item.names[0] for item in root_items(text) if item.kind == "mod"}
    local_alias: dict[str, tuple[str, ...]] = {}
    dep_alias: dict[str, str] = {}
    for span in use_spans(text):
        for path, alias in span.leaves:
            if alias and len(path) == 1 and path[0] in extern_idents:
                dep_alias[alias] = path[0]
            target = use_module(path, declared_top)
            if target is None:
                continue
            candidate = (*target, path[-1])
            local_alias[leaf_name(path, alias)] = candidate if candidate in module_paths else target
    test_available = set(kept) | set(carried)
    plan = RootUsePlan()
    for span in use_spans(text):
        is_pub = span.visibility.startswith("pub")
        names_used = referenced_names | self_names if is_pub else set()
        available = test_available if span.test_only else kept
        keep: list[tuple[tuple[str, ...], str | None]] = []
        for path, alias in span.leaves:
            name = leaf_name(path, alias)
            wanted = not is_pub or name == "*" or name in names_used
            module = use_module(path, declared_top)
            if module is None and len(path) > 1 and path[0] in local_alias:
                module = local_alias[path[0]]
            if module is not None:
                if wanted and (not span.test_only or module in available or module not in module_paths):
                    keep.append((path, alias))
                    if module in module_paths and module not in available:
                        plan.shim_modules.add(module)
            elif (
                path
                and wanted
                and (path[0] in extern_idents or path[0] in _STD_ROOTS or dep_alias.get(path[0]) in extern_idents)
            ):
                keep.append((path, alias))
        if len(keep) == len(span.leaves):
            continue
        kept_names = {leaf_name(path, alias) for path, alias in keep}
        plan.missing.update(
            name for path, alias in span.leaves if (name := leaf_name(path, alias)) != "*" and name not in kept_names
        )
        if not keep:
            plan.dropped.append((span.start, span.end))
            continue
        head = f"{span.visibility} "  # 形如 "pub use " 或 "use "
        statements = [head + "::".join(path) + (f" as {alias}" if alias else "") + ";" for path, alias in keep]
        plan.rewrite[span.start] = (span.end, chr(10).join(statements))
    return plan


def apply_root_plan(text: str, plan: RootUsePlan) -> str:
    """从后往前删或改写 use 语句；整条删掉的，所在行与紧贴上方的注释、属性一起删。

    属性必须跟着走：留下悬空的 `#[cfg(...)]` 会粘到下一条语句上，悄悄改变它的编译条件。
    """
    newline = chr(10)
    starts = [0] + [match.end() for match in re.finditer(newline, text)]
    raw_lines = text.split(newline)
    scan_lines = dec.code_text(text)[0].split(newline)
    edits: list[tuple[int, int, str]] = []
    for start, end in plan.dropped:
        first = _attached_start(scan_lines, raw_lines, text.count(newline, 0, start))
        last = text.count(newline, 0, end)
        finish = end
        if last + 1 < len(starts) and not text[end : starts[last + 1]].strip():
            finish = starts[last + 1]
        edits.append((starts[first], finish, ""))
    edits.extend((start, end, replacement) for start, (end, replacement) in plan.rewrite.items())
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


# ---------------------------------------------------------------- 根上的代码项


_ITEM_HEAD_RE = re.compile(
    r"\s*(?:pub(?:\([^)]*\))?\s+)?(?:default\s+|unsafe\s+|async\s+|extern\s+(?:\"[^\"]*\"\s*)?|const\s+)*"
    r"(?:(?P<kind>struct|enum|union|trait|type|mod|const|static|fn)\s+(?P<name>[A-Za-z_]\w*)|macro_rules!\s*(?P<macro>[A-Za-z_]\w*))"
)
_NON_SPACE_RE = re.compile(r"\S")


@dataclass(frozen=True)
class RootItem:
    """根文件顶层的一条代码项：区间含紧贴上方的属性与注释；kind 与 names 是它的种类和定义的名字，认不出的为空。"""

    start: int
    end: int
    names: tuple[str, ...] = ()
    kind: str = ""


def _item_head(statement: str) -> tuple[str, str] | None:
    """项的种类与名字（`pub type X`、内联 `mod x {`、函数、常量……）；开头的属性跳过之后仍认不出（impl 块等）为空。"""
    pos = 0
    while (match := _NON_SPACE_RE.match(statement, pos)) and match.group() == "#":
        pos = statement.find("]", match.start()) + 1
    head = _ITEM_HEAD_RE.match(statement, pos)
    if head is None:
        return None
    return ("macro_rules", head.group("macro")) if head.group("macro") else (head.group("kind"), head.group("name"))


def root_items(text: str) -> list[RootItem]:
    """根文件顶层的代码项（use 语句、mod 声明、文件内部属性另有处置，不在内）：每项到它的 `;` 或收尾 `}` 为止。"""
    scan = dec.code_text(text)[0]
    depths = _top_level(scan)
    line_offsets = [0] + [match.end() for match in re.finditer(chr(10), text)]
    taken = [span.start for span in use_spans(text)]
    taken += [line_offsets[span.start] for span in mod_decl_spans(text)]
    scan_lines, raw_lines = scan.split("\n"), text.split("\n")
    out: list[RootItem] = []
    index = 0
    while match := _NON_SPACE_RE.search(scan, index):
        start = match.start()
        if scan.startswith("#!", start):  # 文件内部属性：不属于后面任何一项
            index = scan.find("]", start) + 1
            continue
        end = start
        while end < len(scan) and not (scan[end] == ";" and depths[end] == 0 or scan[end] == "}" and depths[end] == 1):
            end += 1
        index = end + 1
        if any(start <= begin < index for begin in taken):
            continue
        line = scan.count(chr(10), 0, start)
        head = _item_head(scan[start:index])
        out.append(
            RootItem(
                line_offsets[_attached_start(scan_lines, raw_lines, line)],
                index,
                (head[1],) if head else (),
                head[0] if head else "",
            )
        )
    return out


def drop_dead_items(
    text: str,
    plan: RootUsePlan,
    kept: set[tuple[str, ...]],
    modules: dict[tuple[str, ...], dec.Module],
    referenced: Iterable[str],
) -> tuple[str, tuple[str, ...]]:
    """删因裁剪而悬空的根代码项，返回 (新文本, 删掉的项名)。

    悬空 = 引用了已裁模块的路径，或用到了落副本后只能靠垫片提供的名字（use 指向已裁模块）；用到悬空项
    定义的名字的项跟着悬空。悬空项定义的名字还有人在用——留下的 use 语句、留下的项、保留文件、别的
    crate——就留着，交垫片承接。
    """
    module_paths = set(modules)
    pruned = {module[0] for module in module_paths if len(module) == 1 and module not in kept}
    missing = set(plan.missing)
    for span in use_spans(text):
        for path, alias in span.leaves:
            module = use_module(path, pruned)
            if module in module_paths and module not in kept:
                missing.add(leaf_name(path, alias))
    scan = dec.code_text(text)[0]
    used = set(referenced)
    items = [item for item in root_items(text) if item.names]
    bodies = [scan[item.start : item.end] for item in items]
    bare = (
        re.compile(r"(?<![\w$:.])(?:" + "|".join(re.escape(name) for name in sorted(pruned)) + r")::")
        if pruned
        else None
    )

    def unsettled(body: str) -> bool:
        """直接悬空：用到缺了的名字，或路径指进已裁模块。"""
        if any(dec.name_used(name, body) for name in missing):
            return True
        if bare is not None and bare.search(body):
            return True
        return any(
            target not in kept
            for ref in dec.iter_ref_paths(body)
            for target in [dec.resolve((), ref, modules)]
            if target is not None
        )

    # 每个项的正文里出现的、根上别的项定义的名字
    defines = {name for item in items for name in item.names}
    mentions = [{name for name in defines if dec.name_used(name, body)} for body in bodies]
    dangling = {index for index, body in enumerate(bodies) if unsettled(body)}
    changed = True
    while changed:  # 用到悬空项的名字的项也悬空
        changed = False
        gone = {name for index in dangling for name in items[index].names}
        for index, names in enumerate(mentions):
            if index not in dangling and names & gone:
                dangling.add(index)
                changed = True
    # 留下的 use 语句指名的模块、引入的名字都还有人用：根上的内联模块多半这样被引用（`pub use m::X;`）
    final = apply_root_plan(text, plan)
    final_scan = dec.code_text(final)[0]
    kept_uses = " ".join(final_scan[span.start : span.end] for span in use_spans(final))
    stay = {
        index
        for index in range(len(items))
        if index not in dangling or any(name in used or dec.name_used(name, kept_uses) for name in items[index].names)
    }
    changed = True
    while changed:  # 留下的项还在用它的名字：也留下
        changed = False
        for index in sorted(dangling - stay):
            if any(name in names for names in (mentions[other] for other in stay) for name in items[index].names):
                stay.add(index)
                changed = True
    dead = [item for index, item in enumerate(items) if index not in stay]
    for item in reversed(dead):
        end = item.end + 1 if text[item.end : item.end + 1] == chr(10) else item.end
        blank = 2 * chr(10)  # 上方有空行的，连空行一起收，免得留下一串空行
        start = item.start - 1 if end > item.end and text[item.start - 2 : item.start] == blank else item.start
        text = text[:start] + text[end:]
    return text, tuple(name for item in dead for name in item.names)


def derive_root(
    text: str,
    kept: set[tuple[str, ...]],
    carried: Iterable[tuple[str, ...]],
    externs: Iterable[str],
    referenced: Iterable[str],
    modules: dict[tuple[str, ...], dec.Module],
) -> tuple[str, RootUsePlan, list[str]]:
    """根文件的派生：删悬空的代码项，删完重新规划 use，直到不再有新的悬空项。

    返回 (文本, 在这份文本上施用的 use 处置, 删掉的项名)。mod 声明的删除与垫片接线由调用方照常接在后面。
    """
    dropped: list[str] = []
    while True:
        plan = plan_root_uses(text, kept, externs, referenced, modules, carried)
        text, names = drop_dead_items(text, plan, kept, modules, referenced)
        if not names:
            return text, plan, dropped
        dropped += names


# ---------------------------------------------------------------- 垫片计划


@dataclass(frozen=True)
class ShimTarget:
    """一个被裁、却仍被保留文件引用的模块：module 是它的路径，parent 是最长的保留前缀。"""

    module: tuple[str, ...]
    parent: tuple[str, ...]
    users: tuple[str, ...] = ()


def kept_prefix(module: tuple[str, ...], kept: set[tuple[str, ...]]) -> tuple[str, ...]:
    """module 的最长保留前缀（保留模块的祖先都在闭包里，所以取到最深的那个保留祖先）。"""
    for size in range(len(module) - 1, 0, -1):
        if module[:size] in kept:
            return module[:size]
    return ()


def plan_shims(edges: Iterable[Mapping[str, str]], kept: set[tuple[str, ...]]) -> list[ShimTarget]:
    """截断边里真正被引用的已裁模块（声明边不算：声明删掉即可，不需要垫片）。"""
    merged: dict[tuple[tuple[str, ...], tuple[str, ...]], list[str]] = defaultdict(list)
    for edge in edges:
        if edge["via"].startswith("mod "):
            continue
        module = tuple(edge["to"].split("::"))
        merged[(kept_prefix(module, kept), module)].append(f"{edge['from']} 经 {edge['via']}")
    return [
        ShimTarget(module, parent, tuple(sorted(users)))
        for (parent, module), users in sorted(merged.items(), key=lambda item: item[0][1])
    ]


def shim_files(targets: Iterable[ShimTarget]) -> dict[str, set[str]]:
    """垫片文件：文件相对路径 → 文件里要声明的子模块名。

    文件按模块全路径放在 src/shim/ 下；保留前缀之下每一级各一个文件，中间级只声明下一级，
    末级是承接引用的占位。
    """
    files: dict[str, set[str]] = {}
    for target in targets:
        for size in range(len(target.parent) + 1, len(target.module) + 1):
            path = f"src/{SHIM_DIR}/" + "/".join(target.module[:size]) + ".rs"
            files.setdefault(path, set())
            if size > len(target.parent) + 1:
                files[f"src/{SHIM_DIR}/" + "/".join(target.module[: size - 1]) + ".rs"].add(target.module[size - 1])
    return files


def shim_text(module: str, kids: Iterable[str], users: Iterable[str] = ()) -> str:
    """垫片文件正文：链文件只声明子模块，占位文件写明谁在引用。

    链文件经 `#[path]` 挂在保留前缀的父文件上；`#[path]` 模块的子模块按声明文件的目录解析
    （不是按模块名的目录），所以子声明也带 `#[path]`，值相对链文件所在目录。
    """
    notes = [f"//! 垫片：上游的 `{module}` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。"]
    notes.extend(f"//! - {user}" for user in users)
    last = module.rsplit("::", 1)[-1]
    body = [f'#[path = "{last}/{kid}.rs"]\npub mod {kid};' for kid in sorted(kids)]
    return "\n".join([*notes, "", *body]) + "\n"


def relative_path(from_dir: Path, to_file: Path) -> str:
    """#[path] 值：相对声明所在文件的目录，斜杠分隔。"""
    return os.path.relpath(to_file, from_dir).replace("\\", "/")


# ---------------------------------------------------------------- 登记


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class FileRecord:
    path: str
    form: str
    sha256: str
    upstream: str | None = None
    note: str = ""


def registry_text(
    repo: str, rev: str, fetched: str, crates: Mapping[str, Sequence[FileRecord]], dirs: Mapping[str, str]
) -> str:
    """UPSTREAM.toml 正文：仓库、版本、拉取日期，逐 crate 逐文件的形态与哈希。"""
    lines = [
        "# 由 scripts/vendor_codex_stack.py 生成，手改无效。",
        f'repo = "{repo}"',
        f'rev = "{rev}"',
        f'fetched = "{fetched}"',
        "",
    ]
    for package in sorted(crates):
        lines += ["[[crates]]", f'package = "{package}"', f'dir = "{dirs[package]}"', ""]
        for record in crates[package]:
            lines.append("[[crates.files]]")
            lines.append(f'path = "{record.path}"')
            lines.append(f'form = "{record.form}"')
            lines.append(f'sha256 = "{record.sha256}"')
            if record.upstream:
                lines.append(f'upstream = "{record.upstream}"')
            if record.note:
                lines.append(f'note = "{record.note}"')
            lines.append("")
    return "\n".join(lines)


def inventory_text(
    crates: Mapping[str, CrateInfo], dirs: Mapping[str, str], stubs: Mapping[str, Mapping[str, set[str]]]
) -> str:
    """INVENTORY.md 正文：逐 crate 的保留文件（按形态）、垫片、删掉的依赖、没搬的模块，以及垫片 crate。"""
    lines = [
        "# 搬运清单",
        "",
        "由 `scripts/vendor_codex_stack.py` 生成，手改无效。裁掉项的理由见功能点设计 §2.2。",
        "",
        "| crate | 目录 | verbatim | derived | shim | test | 没搬的模块 |",
        "|---|---|---|---|---|---|---|",
    ]
    for package in sorted(crates):
        info = crates[package]
        lines.append(
            f"| {package} | {dirs[package]} | {info.forms.get(VERBATIM, 0)} | {info.forms.get(DERIVED, 0)} | "
            f"{info.forms.get(SHIM, 0)} | {info.forms.get(TEST, 0)} | {len(info.pruned)} |"
        )
    for package in sorted(crates):
        info = crates[package]
        lines += ["", f"## {package}", ""]
        if info.pruned:
            lines.append("没搬的模块：" + "、".join(f"`{name}`" for name in info.pruned))
            lines.append("")
        if info.dropped:
            lines.append("删掉的清单条目：" + "、".join(f"`{name}`" for name in info.dropped))
            lines.append("")
        if info.dead:
            lines.append("根上删掉的悬空代码项：" + "、".join(f"`{name}`" for name in info.dead))
            lines.append("")
        for target in info.shims:
            host = "::".join(target.parent) or "根"
            lines.append(f"- 垫片 `{'::'.join(target.module)}`（挂在 `{host}`）：{'；'.join(target.users)}")
        if info.shims:
            lines.append("")
    if stubs:
        lines += ["## 垫片 crate（被整个裁掉、仍被引用）", ""]
        for package, users in sorted(stubs.items()):
            who = "；".join(f"{who} 引 {'、'.join(sorted(used))}" for who, used in sorted(users.items()))
            lines.append(f"- `{STUB_DIR}/{package}`：{who}")
        lines.append("")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- 驱动


@dataclass
class CrateInfo:
    forms: dict[str, int] = field(default_factory=dict)
    dropped: list[str] = field(default_factory=list)
    pruned: list[str] = field(default_factory=list)
    shims: list[ShimTarget] = field(default_factory=list)
    manifest_drop: dict[str, set[str]] = field(default_factory=dict)
    dead: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Closure:
    """闭包清单里一个 crate 的那一块（derive_exec_closure 工作区模式 to_dict 的形状）。"""

    kept_modules: list[str]
    kept_files: list[str]
    test_files: list[str]
    cut_edges: list[dict[str, str]]
    externs_used: list[str]
    pruned: list[str]
    extern_names: list[str]  # 别的 crate 经这个 crate 的根引用到的名字
    bins: list[str]  # 随 crate 搬走的独立二进制目标（[[bin]] 的名字）

    @classmethod
    def of(cls, data: Mapping[str, object]) -> Closure:
        """从 JSON 读出来的一块；形状不对就报错，不猜。"""
        out: dict[str, object] = {}
        for name in ("kept_modules", "kept_files", "test_files", "externs_used", "pruned", "extern_names"):
            value = data.get(name)
            if not isinstance(value, list):
                raise VendorError(f"闭包清单缺 {name} 数组")
            out[name] = [str(item) for item in value]
        bins = data.get("bins", [])  # 旧清单没有这一项：等于没点名
        if not isinstance(bins, list):
            raise VendorError("闭包清单的 bins 不是数组")
        out["bins"] = [str(item) for item in bins]
        edges = data.get("cut_edges")
        if not isinstance(edges, list) or not all(
            isinstance(edge, dict)
            and {"from", "to", "via"} <= set(edge)
            and all(isinstance(item, str) for item in edge.values())
            for edge in edges
        ):
            raise VendorError("闭包清单的 cut_edges 不是 {from, to, via} 数组")
        return cls(**out, cut_edges=edges)  # type: ignore[arg-type]


def _rel(file: Path, crate: Path) -> str:
    """文件相对 crate 目录的路径；经 #[path] 挂进来的文件可能落在 crate 之外（带 ../）。"""
    return os.path.relpath(file, crate).replace("\\", "/")


def _origin(crate: Path, rel: str, ws: Path) -> str:
    """登记用的上游路径：相对上游工作区根（ext/ 下的经 #[path] 挂进来的文件也落在工作区根下）。"""
    return os.path.relpath((crate / rel).resolve(), ws.resolve()).replace("\\", "/")


def _pruned_decls(
    text: str, module: tuple[str, ...], kept: set[tuple[str, ...]], kept_tests: set[tuple[str, ...]]
) -> set[str]:
    """文件顶层声明里，指向既没保留、也不是随父保留的测试模块的那些名字。"""
    live = kept | kept_tests | {()}
    return {span.name for span in mod_decl_spans(text) if (*module, span.name) not in live}


def module_referenced(scan: str, module: tuple[str, ...]) -> bool:
    """扫描文本里有没有指进这个模块的路径：`crate::模块…`，或直接指名它的 `模块…`。"""
    if re.search(rf"(?<![\w$:.]){re.escape(module[0])}::", scan):
        return True
    return any(
        tuple(ref.split("::")[1:])[: len(module)] == module
        for ref in dec.iter_ref_paths(scan)
        if ref.startswith("crate::")
    )


def drop_unreferenced_root_shims(targets: list[ShimTarget], root_scan: str) -> list[ShimTarget]:
    """只有根文件引用的垫片：根文件派生之后不再引用它（引用它的悬空代码项删了）就撤。"""
    return [
        target
        for target in targets
        if not all(user.startswith(f"{dec.ROOT_PSEUDO} ") for user in target.users)
        or module_referenced(root_scan, target.module)
    ]


def local_crates_kept(manifest_text: str, drop: Mapping[str, set[str]], local: Mapping[str, str]) -> set[str]:
    """清单处置之后还留着的、指向工作区内 crate 的依赖（包名）。"""
    lines = manifest_text.split("\n")
    out: set[str] = set()
    for section in toml_sections(manifest_text):
        header = section.header or ""
        owner = _dep_owner(header)
        if owner is None:
            continue
        if header == owner:
            out.update(
                local[key]
                for key, _begin, _end in entry_spans(lines, section.body, section.end)
                if key not in drop.get(header, set()) and key in local
            )
        elif header not in drop:
            out.update(local[name] for name in [header[len(owner) + 1 :]] if name in local)
    return out


def vendor_crate(
    crate: Path,
    out: Path,
    closure: Closure,
    ws: Path,
    local_crates: Mapping[str, str],
    vendored: set[str],
) -> tuple[list[FileRecord], CrateInfo]:
    """落一个 crate：保留文件、派生的根文件与父文件、垫片、派生清单。

    local_crates 是它各类依赖里指向工作区内 crate 的（依赖键 → 包名），vendored 是落副本与垫片 crate 的包名。
    """
    modules = dec.discover(crate)
    kept = {() if name == dec.ROOT_PSEUDO else tuple(name.split("::")) for name in closure.kept_modules}
    module_of = {_rel(file, crate): path for path, info in modules.items() for file in info.files}
    kept_tests = {module_of[rel] for rel in closure.test_files if rel in module_of}  # 随保留模块走的测试
    kept_files = closure.kept_files
    externs = closure.externs_used
    root_rel = _rel(modules[()].files[0], crate)
    root_text = dec._read(crate / root_rel)
    idents = dec.dependency_idents(crate)
    test_idents = dec.dependency_idents(crate, "dev-dependencies") | idents
    kept_rs = [rel for rel in kept_files if rel.endswith(".rs")]
    # 测试要的 dev 依赖：随测试带走的文件，加上保留文件里的行内测试块
    test_externs = {key for key, _ref in dec.crate_refs(crate, closure.test_files, test_idents)}
    test_externs |= {key for key, _ref in dec.crate_refs(crate, kept_rs, test_idents, whole=True)}
    build = build_script(dec._read(crate / "Cargo.toml"), crate)
    manifest_text = dec._read(crate / "Cargo.toml")
    build_keep = _keys(manifest_text, "build-dependencies") if build else set()

    # 被引用的已裁模块：垫片文件，声明挂到「最长保留前缀」那个模块的文件里。
    targets = plan_shims(closure.cut_edges, kept)
    scans = [dec.code_text(dec._read(crate / rel))[0] for rel in kept_rs if rel != root_rel]
    # 根上 use 语句指向的依赖：正式的与测试用的都算留得住
    extern_idents = [ident for ident, key in test_idents.items() if key in set(externs) | test_externs]
    # 名字有人用 = 保留文件写了 crate::名字，或别的 crate 经根引用到了（闭包记下的 extern_names）
    referenced = root_names_used(scans) | set(closure.extern_names)
    root_text, use_plan, dead = derive_root(root_text, kept, kept_tests, extern_idents, referenced, modules)
    root_scan = dec.code_text(apply_root_plan(root_text, use_plan))[0]
    targets = drop_unreferenced_root_shims(targets, root_scan)
    known = {target.module for target in targets}
    targets += [
        ShimTarget(module, kept_prefix(module, kept), ("根 re-export",))
        for module in sorted(use_plan.shim_modules)
        if module not in known
    ]
    files = shim_files(targets)
    # 接线：声明挂在「保留前缀」那个模块的文件里，只声明下一级；再往下由链文件逐级声明。
    # 同一级下有多个被引用模块时只出一条声明（按首段去重）。
    wiring_by_file: dict[str, dict[str, Wiring]] = defaultdict(dict)
    for target in targets:
        first = target.module[len(target.parent)]
        parent_files = [root_rel] if not target.parent else [_rel(file, crate) for file in modules[target.parent].files]
        shim_file = crate / "src" / (f"{SHIM_DIR}/" + "/".join(target.module[: len(target.parent) + 1]) + ".rs")
        for rel in parent_files:
            visibility = next(
                (span.visibility for span in mod_decl_spans(dec._read(crate / rel)) if span.name == first),
                "pub(crate) mod",
            )
            wiring_by_file[rel].setdefault(
                first, Wiring(first, visibility, relative_path((crate / rel).parent, shim_file))
            )

    records: list[FileRecord] = []
    # 根文件排头落：它是派生件（悬空代码项与没用的 use 已删），垫片接线与保留下来的 re-export 都挂在它上面。
    for rel in [root_rel, *(rel for rel in kept_files if rel != root_rel)]:
        data = (crate / rel).read_bytes()
        if not rel.endswith(".rs"):  # include 进来的资产（清单、图片等）逐字落，不当文本解
            _write(out / rel, data)
            records.append(FileRecord(rel, VERBATIM, sha256(data), _origin(crate, rel, ws)))
            continue
        text = data.decode("utf-8")
        pruned = _pruned_decls(text, module_of[rel], kept, kept_tests)
        wires = sorted(wiring_by_file.get(rel, {}).values(), key=lambda item: item.name)
        if rel == root_rel:
            text = apply_root_plan(root_text, use_plan)
            pruned = _pruned_decls(text, (), kept, kept_tests)
        if pruned or wires or (rel == root_rel and (dead or not use_plan.empty)):
            text, _removed = derive_module_file(text, pruned, wires)
            data = text.encode("utf-8")
            note = ROOT_NOTE if rel == root_rel else ""
            _write(out / rel, data)
            records.append(
                FileRecord(rel, DERIVED, sha256(data), _origin(crate, rel, ws), f"{note}删被裁模块声明，接垫片")
            )
            continue
        _write(out / rel, data)
        records.append(FileRecord(rel, VERBATIM, sha256(data), _origin(crate, rel, ws)))
    for rel in sorted(files):
        name = "::".join(Path(rel).with_suffix("").parts[2:])
        users = tuple(user for target in targets if _covers(target, rel) for user in target.users)
        shim_path = out / rel
        if shim_path.is_file():  # 垫片是适配层的地盘：落过就不再覆盖
            data = shim_path.read_bytes()
        else:
            data = shim_text(name, sorted(files[rel]), users).encode("utf-8")
            _write(shim_path, data)
        records.append(FileRecord(rel, SHIM, sha256(data)))
    for rel in closure.test_files:
        if (crate / rel).is_file():
            data = (crate / rel).read_bytes()
            _write(out / rel, data)
            records.append(FileRecord(rel, TEST, sha256(data), _origin(crate, rel, ws)))
    if build is not None:
        data = build.read_bytes()
        _write(out / "build.rs", data)
        records.append(FileRecord("build.rs", VERBATIM, sha256(data), _origin(crate, _rel(build, crate), ws)))
        placed = {record.path for record in records}
        for asset in build_script_assets(build, crate):
            rel = _rel(asset, crate)
            if rel in placed:  # 已在保留文件或测试里落过
                continue
            data = asset.read_bytes()
            _write(out / rel, data)
            records.append(FileRecord(rel, VERBATIM, sha256(data), _origin(crate, rel, ws)))
            placed.add(rel)
    drop = crate_manifest_plan(manifest_text, externs, test_externs, build_keep, closure.bins)
    if build is None:
        drop.setdefault("package", set()).add("build")
    absent = sorted(local_crates_kept(manifest_text, drop, local_crates) - vendored)
    if absent:  # 指向不存在目录的路径依赖：cargo 连清单都加载不了
        raise VendorError(
            f"{tomllib.loads(manifest_text)['package']['name']} 的清单留着指向没搬运 crate 的依赖："
            f"{'、'.join(absent)}；闭包漏了它们，或引用它们的测试不该带"
        )
    manifest, dropped = drop_entries(manifest_text, drop)
    _write(out / "Cargo.toml", manifest.encode("utf-8"))
    records.append(
        FileRecord(
            "Cargo.toml", DERIVED, sha256(manifest.encode("utf-8")), _origin(crate, "Cargo.toml", ws), "只留用到的依赖"
        )
    )
    forms: dict[str, int] = defaultdict(int)
    for record in records:
        forms[record.form] += 1
    info = CrateInfo(
        forms=dict(forms),
        dropped=dropped,
        pruned=closure.pruned,
        shims=targets,
        manifest_drop=drop,
        dead=dead,
    )
    return records, info


def _covers(target: ShimTarget, rel: str) -> bool:
    """垫片文件 rel 是否就在 target 这条链上（从保留前缀之下那一级起）。"""
    stem = rel[len(f"src/{SHIM_DIR}/") : -len(".rs")]
    return "/".join(target.module).startswith(stem) and len(stem.split("/")) > len(target.parent)


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


STUB_DIR = "shim-crates"


def stub_decl(name: str) -> str:
    """被引用项的占位：带下划线的全大写当常量，首字母大写当单元结构体，其余当空函数（真身由适配层填）。"""
    if "_" in name and name.upper() == name:
        return f'pub const {name}: &str = "";'
    if name[0].isupper():
        return f"pub struct {name};"
    return f"pub fn {name}() {{}}"


def stub_text(package: str, users: Mapping[str, Iterable[str]]) -> str:
    """垫片 crate 的 lib.rs 正文：头注释写明替的是谁、哪些保留文件引用了哪些项。"""
    items = sorted({item for used in users.values() for item in used})
    lines = [
        f"//! 垫片 crate：上游的 `{package}` 已整个裁掉，这里承接保留文件对它的引用。上游没有此文件。",
        "//! 下面的占位只保证路径存在，真身由适配层按引用点的用法填。",
    ]
    lines += [f"//! - {who}: {'、'.join(sorted(used))}" for who, used in sorted(users.items())]
    nested: dict[str, list[str]] = defaultdict(list)
    for item in items:
        segments = item.split("::")
        if len(segments) > 1:
            nested[segments[0]].append(stub_decl(segments[-1]))
        else:
            lines += ["", stub_decl(segments[0])]
    for module, decls in sorted(nested.items()):
        lines += ["", f"pub mod {module} {{", *(f"    {decl}" for decl in sorted(set(decls))), "}"]
    return "\n".join(lines) + "\n"


def stub_plan(
    plan: Mapping[str, object], packages: Mapping[str, Path], root_deps: Mapping[str, object]
) -> dict[str, dict[str, set[str]]]:
    """被裁掉、却仍被保留文件引用的 crate → 引用方 crate → 引用项。

    这些 crate 的依赖条目要留（引用写在逐字文件里），指向本仓生成的垫片 crate。
    """
    forbidden = {str(name) for name in plan.get("forbidden", []) or []}
    crates = plan.get("crates")
    if not isinstance(crates, dict):
        return {}
    out: dict[str, dict[str, set[str]]] = {}
    for package, closure_data in crates.items():
        if package not in packages:
            continue
        crate = packages[package]
        idents = dec.dependency_idents(crate)
        local = dec.workspace_deps(crate, Path(plan["workspace"]), packages, root_deps)  # type: ignore[arg-type]
        by_key = {idents[ident]: pkg for ident, pkg in ((i, local.get(k)) for i, k in idents.items()) if pkg}
        closure = Closure.of(closure_data)
        for key, ref in dec.crate_refs(crate, closure.kept_files, idents):
            target = by_key.get(key)
            if target in forbidden and target not in crates:
                out.setdefault(str(target), {}).setdefault(package, set()).add("::".join(ref))
    return out


def point_dependency(root_text: str, key: str, path: str) -> str:
    """把工作区根清单 [workspace.dependencies] 里的一个条目改成指向给定路径；没有就在表头后插一条。"""
    value = f'{key} = {{ path = "{path}" }}'
    lines = root_text.split("\n")
    for section in toml_sections(root_text):
        if section.header != "workspace.dependencies" or section.head_line is None:
            continue
        head = section.head_line
        for name, begin, end in entry_spans(lines, section.body, section.end):
            if name == key:
                return "\n".join([*lines[:begin], value, *lines[end:]])
        return "\n".join([*lines[: head + 1], value, *lines[head + 1 :]])
    raise VendorError("工作区根清单里没有 [workspace.dependencies]")


def previous_records(out: Path) -> dict[str, str]:
    """产物目录里上一轮的登记：文件位置（相对产物目录）→ 形态。没登记过就是空的。"""
    registry = out / "UPSTREAM.toml"
    if not registry.is_file():
        return {}
    data = tomllib.loads(registry.read_text(encoding="utf-8"))
    return {_at(crate["dir"], record["path"]): record["form"] for crate in data["crates"] for record in crate["files"]}


def _at(folder: str, rel: str) -> str:
    return os.path.normpath(f"{folder}/{rel}").replace("\\", "/")


def vendor(
    plan_path: Path, upstream: Path, out: Path, rev: str, repo: str, fetched: str, patched: set[str]
) -> tuple[dict[str, int], list[str]]:
    """按闭包清单把上游工作区的保留部分落到 out（一个独立 Cargo 工作区）。

    返回 (逐 crate 文件数, 不再被引用的垫片)。往落过的目录里重跑时：垫片是适配层的地盘，
    落过就不再覆盖、不再引用也不删；上一轮登记的其余产物，这一轮不产出的删掉。
    """
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    ws = Path(plan["workspace"])
    if upstream.resolve() != ws.resolve():
        raise VendorError("闭包清单记的工作区与 --upstream 不是同一个目录")
    previous = previous_records(out)
    packages, root_deps = dec.workspace_packages(ws)
    stubs = stub_plan(plan, packages, root_deps)
    vendored = set(plan["crates"]) | set(stubs)  # 落副本与垫片 crate 的包名
    records: dict[str, list[FileRecord]] = {}
    infos: dict[str, CrateInfo] = {}
    dirs: dict[str, str] = {}
    used_workspace: set[str] = set()
    for package in sorted(plan["crates"]):
        crate = packages[package]
        # 目录沿用上游相对工作区根的位置：[workspace.dependencies] 里的 path 与它对得上。
        crate_dir = Path(os.path.relpath(crate, ws))
        local_crates: dict[str, str] = {}
        for kind in ("dependencies", "dev-dependencies", "build-dependencies"):
            local_crates |= dec.workspace_deps(crate, ws, packages, root_deps, kind)
        crate_records, info = vendor_crate(
            crate, out / crate_dir, Closure.of(plan["crates"][package]), ws, local_crates, vendored
        )
        records[package] = crate_records
        infos[package] = info
        dirs[package] = crate_dir.as_posix()
        used_workspace |= workspace_keys_used(dec._read(crate / "Cargo.toml"), info.manifest_drop)
    # 锁文件从上游的起步：版本钉住上游用过的，首次构建时 cargo 把用不到的条目裁掉。
    _write(out / "Cargo.lock", (ws / "Cargo.lock").read_bytes())
    root_text = dec._read(ws / "Cargo.toml")
    manifest, _dropped = drop_entries(root_text, workspace_manifest_plan(root_text, used_workspace, patched))
    manifest = with_members(manifest, sorted([*dirs.values(), *(f"{STUB_DIR}/{name}" for name in stubs)]))
    for package, users in sorted(stubs.items()):
        manifest = point_dependency(manifest, package, f"{STUB_DIR}/{package}")
        stub_dir = out / STUB_DIR / package
        records[package] = []
        for rel, generated, note in (
            ("Cargo.toml", stub_manifest(package), "垫片 crate 的清单"),
            ("src/lib.rs", stub_text(package, users), ""),
        ):
            target = stub_dir / rel
            if target.is_file():  # 垫片 crate 同样是适配层的地盘：落过就不再覆盖
                data = target.read_bytes()
            else:
                data = generated.encode("utf-8")
                _write(target, data)
            records[package].append(FileRecord(rel, SHIM, sha256(data), note=note))
        dirs[package] = f"{STUB_DIR}/{package}"
    orphans: list[str] = []
    produced = {_at(dirs[package], record.path) for package, items in records.items() for record in items}
    for rel in sorted(set(previous) - produced):
        target = out / rel
        if previous[rel] == SHIM:
            orphans.append(rel)  # 不再被引用的垫片留在原处，交人工处置
        elif target.is_file():
            target.unlink()
    _write(out / "Cargo.toml", manifest.encode("utf-8"))
    _write(out / "UPSTREAM.toml", registry_text(repo, rev, fetched, records, dirs).encode("utf-8"))
    _write(out / "INVENTORY.md", inventory_text(infos, dirs, stubs).encode("utf-8"))
    return {package: len(items) for package, items in records.items()}, orphans


def stub_manifest(package: str) -> str:
    lines = [
        "# 由 scripts/vendor_codex_stack.py 生成：垫片 crate 的清单。",
        "[package]",
        f'name = "{package}"',
        'version = "0.0.0"',
        "edition.workspace = true",
        "publish = false",
        "",
        "[lib]",
        "doctest = false",
        "",
    ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把闭包清单落成上游副本")
    parser.add_argument("--plan", required=True, help="derive_exec_closure 工作区模式的 JSON 输出")
    parser.add_argument("--upstream", required=True, help="上游工作区目录（只读）")
    parser.add_argument("--out", required=True, help="产物目录")
    parser.add_argument("--rev", required=True, help="上游提交号，记进 UPSTREAM.toml")
    parser.add_argument("--repo", default="https://github.com/openai/codex")
    parser.add_argument("--fetched", default="", help="拉取日期（YYYY-MM-DD）")
    parser.add_argument("--patched", default="", help="裁后仍要靠 [patch] 换成 fork 的包，逗号分隔")
    args = parser.parse_args(argv)
    patched = {name.strip() for name in args.patched.split(",") if name.strip()}
    try:
        result, orphans = vendor(
            Path(args.plan), Path(args.upstream).resolve(), Path(args.out), args.rev, args.repo, args.fetched, patched
        )
    except (VendorError, OSError, KeyError, ValueError, tomllib.TOMLDecodeError, dec.ClosureError) as error:
        print(f"vendor_codex_stack: {error}", file=sys.stderr)
        return 2
    print(f"vendor_codex_stack: 落了 {len(result)} 个 crate，{sum(result.values())} 个文件")
    for package, count in sorted(result.items()):
        print(f"  {package:34s} {count:4d} 个文件")
    for rel in orphans:
        print(f"  不再被引用的垫片（留在原处，人工处置）: {rel}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
