#!/usr/bin/env python3
# @feature: FP-EXEC 命令执行面 | @ci: python-coverage
"""Rust crate 内的模块依赖闭包与截断（FP-EXEC AC-8 搬运清单的取全工具）。

给一个 crate 源码树、若干入口模块、若干截断模块，算出「从入口出发、在截断处停下」
的文件闭包，并列出每一条被截断的边（谁引用了被裁掉的模块）、每个保留模块被谁拉进来。
工作区模式下再顺着保留文件对别的 crate 的引用（含根上 re-export）算出每个被引用 crate
的入口模块，得到整个工作区的搬运闭包。写在字符串里的路径（`#[serde(with = "crate::x::y")]`）同样算引用；
清单自注「没有字面引用却要用」的依赖（[package.metadata.cargo-shear] 的 ignored）照留；
独立二进制目标（[[bin]]）点名才随 crate 搬（`--bin`），不点名的目标连同清单条目一起不搬。

图：模块 = 文件（同名的 .rs、同名的 mod.rs、#[path] 指定；按平台用 cfg_attr 指向
多份文件时全部算同一模块），行内模块块里声明的文件模块也按 rustc 的目录规则找到；
边 = 父模块声明的子模块，以及代码里 crate:: / super:: / self:: 路径命中的内部模块。
#[cfg(test)] 的模块与行内测试块不进闭包。搬运范围靠本工具从源码算，不手工圈定。

用法：
  单 crate：python scripts/derive_exec_closure.py --crate <dir> --root <模块路径> [--root …] \\
      [--cut <模块路径> …] [--json OUT]
  工作区：  python scripts/derive_exec_closure.py --workspace <codex-rs> \\
      --entry <包名>=<入口模块>[,…] [--entry …] [--wcut <包名>=<模块路径>[,…]] \\
      [--bin <包名>=<目标名>[,…]] [--json OUT]
只依赖标准库。退出码：0 成功；2 用法或环境错（crate 缺源码、入口或截断模块不存在）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tomllib
import zlib
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

#: 入口里的 crate 根：根文件另行派生，只跟它代码里的引用，不因它声明的子模块而拉入。
ROOT_PSEUDO = "$root"
#: 独立二进制目标（[[bin]]）的根在模块表里的首段：其后是目标名，再往后的模块路径照常。
BIN_PSEUDO = "$bin"
_ROOTLIKE_FILES = ("lib.rs", "main.rs", "mod.rs")
_REF_HEAD_RE = re.compile(r"\b(crate|super|self)::")
_SEGMENTS_RE = re.compile(r"[A-Za-z_]\w*((?:::[A-Za-z_]\w*)*)")
_DEP_PATH_RE = re.compile(r"(?<![\w$])([A-Za-z_]\w*)((?:::[A-Za-z_]\w*)+)")
_DEP_TREE_RE = re.compile(r"(?<![\w$])([A-Za-z_]\w*)::\{")
_PATH_ATTR_RE = re.compile(r"\bpath\s*=\s*\"([^\"]+)\"")
_QUOTED_INNER_RE = re.compile(r"\"((?:crate|self)::[A-Za-z_]\w*(?:::[A-Za-z_]\w*)*)\"")  # 写在字符串里的 crate 内路径
_QUOTED_DEP_RE = re.compile(r"(?<![\w$\"])\"([a-z_][a-z0-9_]*(?:::[A-Za-z_]\w*)+)\"")  # 写在字符串里的依赖路径
_BIN_NAME_RE = re.compile(r"(?m)^\s*name\s*=\s*\"([^\"]+)\"")
_CFG_ATTR_RE = re.compile(r"#\[\s*cfg\s*\((.*)\)\s*\]$", re.S)
_CFG_TOKEN_RE = re.compile(r'\s*(?:"[^"]*"|[A-Za-z_]\w*|\d[\d.]*|[(),=])')
_TOKEN_RE = re.compile(r"#(?=!?\[)|[{}]|(?<![\w$.])mod(?![\w$])")
_MOD_RE = re.compile(r"(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_]\w*)\s*(;|\{)")
_PUB_TAIL_RE = re.compile(r"pub(?:\([^)]*\))?\s*$")
_INTERESTING_RE = re.compile(r"(?<![\w])(?:[bc]?r(#*)\"|[bc]\")|[\"'/]")  # 带前缀的字符串起点，或单独的引号、斜杠
_LIT_START_RE = re.compile(r"(?<![\w])(?:(?:bc|b|c)?r(#*)\"|[bc]?\")")
_CHAR_LIT_RE = re.compile(r"'(?:[^'\\\n]|\\u\{[^}\n]*\}|\\[\s\S])'")
_USE_RE = re.compile(r"^(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+);", re.M)
_INCLUDE_RE = re.compile(r"\b(include(?:_str|_bytes)?|include_dir)!\s*\(\s*\"([^\"]+)\"")
_MANIFEST_DIR_VAR = "$CARGO_MANIFEST_DIR"
_AS_ALIAS_RE = re.compile(r"\s+as\s+([A-Za-z_]\w*)$")
_BRACE_RE = re.compile(r"[{}]")
_MOD_BLOCK_RE = re.compile(r"(?<![\w$])mod\s+[A-Za-z_]\w*\s*(?:#\[[^\]]*\]\s*)*$")  # 行内 mod 块的头（到左花括号之前）
_MOD_WINDOW = 400  # 判左花括号是不是 mod 块时往前看这么多字符
_IMPL_RE = re.compile(r"(?<![\w$])impl(?![\w$!])")
_DEF_RE = re.compile(r"(?<![\w$])(?:struct|enum|union|trait|type)\s+([A-Za-z_]\w*)")
_IMPL_TOKEN_RE = re.compile(r"[<>]|(?<![\w$])for(?![\w$])(<?)")
_PATH_TAIL_RE = re.compile(r"(?<![\w'])[A-Za-z_]\w*(?:::[A-Za-z_]\w*)*")  # 路径整条是一条，生命周期不算
_ARROW_RE = re.compile(r"->")
_IMPL_HEAD_KEYWORDS = {"where", "for", "dyn"}

ModuleKey = tuple[str, ...]


class ClosureError(Exception):
    """用法或环境错：源码树不完整、入口或截断模块不存在。"""


@dataclass(frozen=True)
class ModDecl:
    """一条文件模块声明。path 是它在本文件所属模块之下的模块路径段（含外层行内块的名字）。"""

    path: tuple[str, ...]
    attrs: tuple[str, ...]
    test_only: bool
    paths: tuple[str, ...]  # #[path] 候选（含 cfg_attr 的按平台变体）
    dirs: tuple[tuple[str, ...], ...]  # 解析目录（相对本文件所在目录）

    @property
    def name(self) -> str:
        return self.path[-1]


@dataclass(frozen=True)
class Module:
    """crate 内的一个文件模块。path 是模块路径，() 表示 crate 根。"""

    path: ModuleKey
    files: tuple[Path, ...]
    parent: ModuleKey | None
    test_only: bool

    @property
    def file(self) -> Path:
        """主文件（按平台多变体时取第一份）。"""
        return self.files[0]


UseIndex = dict[ModuleKey, dict[str, list[tuple[str, ...]]]]  # 模块里顶层 use 引入的名字 → 引入的路径
IndexCache = dict[str, tuple[dict[ModuleKey, Module], UseIndex]]


@dataclass
class _Scope:
    """解析途中的一个行内模块块。"""

    name: str
    dirs: tuple[tuple[str, ...], ...]
    test_only: bool
    base_depth: int  # 块之前的花括号深度，回到这个深度即块结束
    start: int  # 块起点（mod 关键字的位置），用于抹掉行内测试块


@dataclass
class Closure:
    crate: Path
    roots: tuple[str, ...]
    cuts: tuple[str, ...]
    kept_modules: list[str]
    kept_files: list[str]
    test_files: list[str]
    pruned: list[str]
    cut_edges: list[dict[str, str]]
    reasons: dict[str, str]
    externs_used: list[str]
    externs_unused: list[str]
    extern_names: list[str] = field(
        default_factory=list
    )  # 别的 crate 经这个 crate 的根引用到的名字，或 bin 目标经包自己的 lib 标识名引到的根级名字（都靠根上 re-export）
    bins: list[str] = field(default_factory=list)  # 随 crate 搬走的独立二进制目标（[[bin]] 的名字）

    def to_dict(self) -> dict[str, object]:
        return {
            "roots": list(self.roots),
            "cuts": list(self.cuts),
            "kept_modules": self.kept_modules,
            "kept_files": self.kept_files,
            "kept_count": len(self.kept_files),
            "test_files": self.test_files,
            "pruned": self.pruned,
            "cut_edges": self.cut_edges,
            "reasons": self.reasons,
            "externs_used": self.externs_used,
            "externs_unused": self.externs_unused,
            "extern_names": self.extern_names,
            "bins": self.bins,
        }


@dataclass
class Workspace:
    """工作区级的搬运闭包：每个被引用到的 crate 各一份模块闭包。"""

    ws: Path
    crates: dict[str, Closure]
    workspace_keys: set[str] = field(default_factory=set)  # Cargo 依赖键里指向工作区内 crate 的那些
    refs: dict[str, dict[str, set[str]]] = field(default_factory=dict)  # 被引用 crate → 引用方 → 引用路径
    cross_cuts: set[tuple[str, str, str, str]] = field(default_factory=set)  # (crate, 被截断模块, 引用方, 引用路径)

    def third_party(self) -> list[str]:
        """保留文件直接引用到的第三方依赖（工作区内 crate 除外）。"""
        return sorted({key for c in self.crates.values() for key in c.externs_used if key not in self.workspace_keys})

    def to_dict(self) -> dict[str, object]:
        third_party = self.third_party()
        return {
            "workspace": str(self.ws),
            "crates": {
                name: {
                    **closure.to_dict(),
                    "pulled_by": {k: sorted(v) for k, v in sorted(self.refs.get(name, {}).items())},
                }
                for name, closure in sorted(self.crates.items())
            },
            "third_party": sorted(third_party),
            "cross_cuts": [
                {"crate": crate, "module": module, "from": source, "via": via}
                for crate, module, source, via in sorted(self.cross_cuts)
            ],
            "totals": {
                "crates": len(self.crates),
                "files": sum(len(c.kept_files) for c in self.crates.values()),
                "third_party": len(third_party),
            },
        }


def code_text(text: str) -> tuple[str, str]:
    """返回 (scan, source)，两者与原文等长：source 去掉注释，scan 再去掉字符串与字符字面量的内容。

    注释与字面量一次从左到右同时识别：字符串里的 // 不是注释，注释与字面量里的引号、花括号不算数。
    """
    source: list[str] = []
    scan: list[str] = []
    plain_from = 0
    pos = 0
    while match := _INTERESTING_RE.search(text, pos):
        start = match.start()
        end = _comment_or_literal_end(text, start)
        if end == -1:  # 普通字符（路径分隔符、生命周期等）
            pos = start + 1
            continue
        plain = text[plain_from:start]
        source.append(plain)
        scan.append(plain)
        chunk = text[start:end]
        if text[start] == "/":
            blank = re.sub(r"[^\n]", " ", chunk)
            source.append(blank)
            scan.append(blank)
        else:
            source.append(chunk)
            scan.append(re.sub(r"[^\n]", " ", chunk))
        plain_from = end
        pos = end
    tail = text[plain_from:]
    source.append(tail)
    scan.append(tail)
    return "".join(scan), "".join(source)


def _comment_or_literal_end(text: str, start: int) -> int:
    """text[start] 是 / " ' 之一：返回注释或字面量的结束位置，不是注释也不是字面量时返回 -1。"""
    char = text[start]
    if char == "/":
        if text.startswith("//", start):
            eol = text.find("\n", start)
            return eol if eol != -1 else len(text)
        if text.startswith("/*", start):
            return _block_comment_end(text, start)
        return -1
    if char == "'":
        literal = _CHAR_LIT_RE.match(text, start)
        return -1 if literal is None else literal.end()
    literal = _LIT_START_RE.match(text, start)
    if literal is None:
        return -1
    hashes = literal.group(1)
    if hashes is not None:  # 原始字符串：到同数 # 的结束引号
        closer = '"' + hashes
        found = text.find(closer, literal.end())
        return found + len(closer) if found != -1 else len(text)
    pos = literal.end()  # 普通字符串：到未转义的结束引号
    while pos < len(text):
        if text[pos] == "\\":
            pos += 2
        elif text[pos] == '"':
            return pos + 1
        else:
            pos += 1
    return len(text)


def _block_comment_end(text: str, start: int) -> int:
    depth = 0
    pos = start
    while pos < len(text) - 1:
        pair = text[pos : pos + 2]
        if pair == "/*":
            depth += 1
            pos += 2
        elif pair == "*/":
            depth -= 1
            if depth == 0:
                return pos + 2
            pos += 2
        else:
            pos += 1
    return len(text)


def implies_test(attr: str) -> bool:
    """属性是不是恒含 test 的 cfg：test = false 时表达式不可能成立才算。

    `cfg(test)`、`cfg(all(test, unix))` 算；`cfg(any(windows, test))` 在 Windows 上不靠 test 也成立，
    不算——那种模块在正式构建里存在，不能当测试模块裁掉。
    """
    match = _CFG_ATTR_RE.fullmatch(attr)
    if match is None:
        return False
    return cfg_implies_test(match.group(1))


def cfg_implies_test(expr: str) -> bool:
    """cfg(...) 括号里的表达式是否恒含 test（含义同 implies_test）。"""
    tokens = _cfg_tokens(expr)
    value, end = _cfg_value(tokens, 0)
    if end != len(tokens):
        raise ClosureError(f"认不出的 cfg 表达式: {expr.strip()}")
    return value == "F"


def _cfg_tokens(text: str) -> list[str]:
    """cfg 表达式切词：标识符、字符串、数字、括号与逗号等号。"""
    tokens: list[str] = []
    pos = 0
    while text[pos:].strip():
        match = _CFG_TOKEN_RE.match(text, pos)
        if match is None:
            raise ClosureError(f"认不出的 cfg 表达式: {text.strip()}")
        tokens.append(match.group().strip())
        pos = match.end()
    return tokens


def _cfg_value(tokens: list[str], pos: int) -> tuple[str, int]:
    """cfg 表达式求值：T 成立、F 不成立、U 取决于未知开关（平台、特性）；test 一律记 F。

    返回 (值, 下一个 token 的位置)。
    """
    kind, pos = tokens[pos], pos + 1
    if kind not in ("all", "any", "not"):
        if kind in ("(", ")", ",", "="):
            raise ClosureError(f"认不出的 cfg 表达式: {' '.join(tokens)}")
        if tokens[pos : pos + 1] == ["="]:
            pos += 2
        return ("F" if kind == "test" else "U"), pos
    if tokens[pos : pos + 1] != ["("]:
        raise ClosureError(f"认不出的 cfg 表达式: {' '.join(tokens)}")
    pos += 1
    values: list[str] = []
    while True:
        if tokens[pos : pos + 1] == [")"]:  # 空参数表，或尾随逗号之后收尾
            return _combine(kind, values, tokens), pos + 1
        value, pos = _cfg_value(tokens, pos)
        values.append(value)
        if tokens[pos : pos + 1] == [")"]:
            return _combine(kind, values, tokens), pos + 1
        if tokens[pos : pos + 1] != [","]:
            raise ClosureError(f"认不出的 cfg 表达式: {' '.join(tokens)}")
        pos += 1


def _combine(kind: str, values: list[str], tokens: list[str]) -> str:
    if kind == "not":
        if len(values) != 1:
            raise ClosureError(f"认不出的 cfg 表达式: {' '.join(tokens)}")
        return {"T": "F", "F": "T"}.get(values[0], "U")
    if kind == "all":
        return "F" if "F" in values else ("T" if all(value == "T" for value in values) else "U")
    return "T" if "T" in values else ("F" if all(value == "F" for value in values) else "U")


def parse_mod_decls(
    text: str, source: str, default_dirs: tuple[tuple[str, ...], ...]
) -> tuple[list[ModDecl], list[tuple[int, int]]]:
    """解析文件里的模块声明：text 是扫描视图，source 是只去注释的原文（取属性里的 #[path] 值）。

    default_dirs 是本文件自己的目录（相对本文件所在目录）：mod.rs 系取文件目录，其余补文件名。
    返回 (文件模块声明, 只在测试构建里存在的行内块在文本里的区间)。行内块给块内声明定目录，
    规则实测自 rustc 1.99：文件模块里的声明按 default_dirs 解析，#[path] 的值相对文件目录；
    行内块 = 当前目录 /（#[path] 或块名），进了块就不再补文件名那一层。
    """
    decls: list[ModDecl] = []
    test_spans: list[tuple[int, int]] = []
    pending: list[str] = []
    scopes: list[_Scope] = []
    depth = 0
    end = 0
    for token in _TOKEN_RE.finditer(text):
        pos = token.start()
        if pos < end:
            continue
        kind = token.group()
        if kind == "{":
            depth += 1
            continue
        if kind == "}":
            depth -= 1
            while scopes and depth <= scopes[-1].base_depth:
                scope = scopes.pop()
                if scope.test_only:
                    test_spans.append((scope.start, pos + 1))
            continue
        if _PUB_TAIL_RE.sub("", text[end:pos]).strip():
            pending = []
        if kind == "#":
            close = _attr_end(text, pos)
            pending.append(" ".join(source[pos:close].split()))
            end = close
            continue
        match = _MOD_RE.match(text, pos)
        if match is None:
            pending = []
            continue
        name, sep = match.groups()
        paths = tuple(p.replace("\\", "/") for p in _PATH_ATTR_RE.findall("\n".join(pending)))
        test_only = any(scope.test_only for scope in scopes) or any(implies_test(a) for a in pending)
        if sep == ";":
            # 带 #[path] 的声明相对文件目录（不补文件名那一层）；不带的按所在目录（文件自己的或行内块的）。
            dirs = scopes[-1].dirs if scopes else (((),) if paths else default_dirs)
            decls.append(
                ModDecl(
                    tuple(scope.name for scope in scopes) + (name,),
                    tuple(pending),
                    test_only,
                    paths,
                    dirs,
                )
            )
        else:
            scopes.append(_Scope(name, _block_dirs(scopes, name, paths, default_dirs), test_only, depth, pos))
            depth += 1
        end = match.end()
        pending = []
    return decls, test_spans


def _block_dirs(
    scopes: list[_Scope], name: str, paths: tuple[str, ...], default_dirs: tuple[tuple[str, ...], ...]
) -> tuple[tuple[str, ...], ...]:
    """行内块给块内声明定的目录：当前目录 /（#[path] 的各段或块名）。

    最外层的块：带 #[path] 时相对文件目录（不补文件名那一层），不带时在本文件自己的目录上加块名。
    """
    if paths:
        current = scopes[-1].dirs if scopes else ((),)
        return tuple(cur + tuple(part.split("/")) for cur in current for part in paths)
    current = scopes[-1].dirs if scopes else default_dirs
    return tuple(cur + (name,) for cur in current)


def _attr_end(text: str, start: int) -> int:
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "[":
            depth += 1
        elif text[i] == "]":
            depth -= 1
            if depth == 0:
                return i + 1
    return len(text)


def is_test_only(module: Module) -> bool:
    """模块（或它所在的行内块）声明带 #[cfg(test)]，只在测试构建里存在。"""
    return module.test_only


def _file_dirs(file: Path) -> tuple[tuple[str, ...], ...]:
    """文件模块自己的目录（相对文件所在目录）：mod.rs 系取文件目录，其余补文件名。"""
    return ((),) if file.name in _ROOTLIKE_FILES else ((file.stem,),)


def _read(path: Path) -> str:
    return path.read_bytes().decode("utf-8", errors="replace")


def _code(path: Path) -> tuple[str, str]:
    return code_text(_read(path))


def _live_text(file: Path) -> tuple[str, str]:
    """文件的扫描视图与原文，行内测试块抹掉（测试块里的引用、include 不算）。"""
    scan, source = _code(file)
    for start, end in parse_mod_decls(scan, source, _file_dirs(file))[1]:
        blank = " " * (end - start)
        scan = scan[:start] + blank + scan[end:]
        source = source[:start] + blank + source[end:]
    return scan, source


def _relpath(file: Path, crate: Path) -> str:
    """文件相对 crate 根的位置；#[path] 指到 crate 外（别的 crate 的源码）时是 ../ 开头的相对路径。"""
    try:
        return file.relative_to(crate).as_posix()
    except ValueError:
        return Path(os.path.relpath(file, crate)).as_posix()


def _module_name(path: Sequence[str]) -> str:
    return ROOT_PSEUDO if not path else "::".join(path)


def bin_roots(crate: Path) -> dict[str, Path]:
    """crate 的独立二进制目标（[[bin]]）：名字 → 根文件。

    没写 path 的按 cargo 自动发现规则找（src/bin/<名字>.rs、src/bin/<名字>/main.rs）；清单里一条 [[bin]]
    都没写时，与 lib 并存的 src/main.rs 和 src/bin/ 下的全部算。根文件不存在的目标不列。
    """
    manifest = tomllib.loads(_read(crate / "Cargo.toml"))
    declared = [
        (str(target["name"]), target.get("path"))
        for target in manifest.get("bin", [])
        if isinstance(target, dict) and target.get("name")
    ]
    if not declared:
        folder = crate / "src" / "bin"
        files = sorted(folder.glob("*.rs")) + sorted(folder.glob("*/main.rs")) if folder.is_dir() else []
        declared = [(file.parent.name if file.name == "main.rs" else file.stem, None) for file in files]
        if (crate / "src" / "lib.rs").is_file() and manifest.get("package", {}).get("name"):
            declared.append((str(manifest["package"]["name"]), "src/main.rs"))
    out: dict[str, Path] = {}
    for name, path in declared:
        candidates = (
            [crate / str(path)]
            if path
            else [crate / "src" / "bin" / f"{name}.rs", crate / "src" / "bin" / name / "main.rs"]
        )
        found = next((file.resolve() for file in candidates if file.is_file()), None)
        if found is not None:
            out[name] = found
    return out


def _module_key(root: str) -> ModuleKey:
    """入口名 → 模块路径：crate 根、独立目标根（`$bin:名字`），或普通的 a::b 路径。"""
    if root == ROOT_PSEUDO:
        return ()
    if root.startswith(BIN_PSEUDO + ":"):
        return (BIN_PSEUDO, root[len(BIN_PSEUDO) + 1 :])
    return tuple(root.split("::"))


def discover(crate: Path) -> dict[ModuleKey, Module]:
    """从 crate 根出发沿模块声明取全全部文件模块；独立二进制目标的根也各成一棵树（$bin 开头）。"""
    src = crate / "src"
    root_file = next((f for f in (src / "lib.rs", src / "main.rs") if f.is_file()), None)
    if root_file is None:
        raise ClosureError(f"crate 没有 src/lib.rs 或 src/main.rs: {crate}")
    roots: dict[ModuleKey, Module] = {(): Module((), (root_file.resolve(),), None, False)}
    roots.update(
        {
            (BIN_PSEUDO, name): Module((BIN_PSEUDO, name), (file,), None, False)
            for name, file in bin_roots(crate).items()
        }
    )
    modules = dict(roots)
    target_roots = {module.files[0] for module in roots.values()}
    stack: list[ModuleKey] = list(modules)
    while stack:
        mod = modules[stack.pop()]
        for parent_file in mod.files:
            scan, source = _code(parent_file)
            # 目标根文件的子模块相对它自己的目录（src/bin/x/main.rs 的 mod a; 是 src/bin/x/a.rs）
            dirs = ((),) if parent_file in target_roots else _file_dirs(parent_file)
            for decl in parse_mod_decls(scan, source, dirs)[0]:
                child = mod.path + decl.path
                if decl.paths:
                    targets = [
                        parent_file.parent.joinpath(*base, *p.split("/")) for base in decl.dirs for p in decl.paths
                    ]
                    targets += [
                        parent_file.parent.joinpath(*base, *p.split("/"), "mod.rs")
                        for base in decl.dirs
                        for p in decl.paths
                    ]
                else:
                    targets = [parent_file.parent.joinpath(*base, f"{decl.name}.rs") for base in decl.dirs]
                    targets += [parent_file.parent.joinpath(*base, decl.name, "mod.rs") for base in decl.dirs]
                files = tuple(t.resolve() for t in targets if t.is_file())
                if child in modules:
                    # 父模块的另一份平台文件也声明了这个子模块：文件并进同一模块，多出的文件还要再走一遍声明。
                    known = modules[child]
                    fresh = tuple(f for f in files if f not in known.files)
                    if fresh or (decl.test_only and not known.test_only):
                        # 任一声明方标 test_only 即 test_only（布尔或，非数据回退）
                        test_only = any((mod.test_only, known.test_only, decl.test_only))
                        modules[child] = Module(child, known.files + fresh, known.parent, test_only)
                        if fresh:
                            stack.append(child)
                    continue
                if not files:
                    raise ClosureError(f"模块 {'::'.join(child)} 的源文件不存在（声明于 {parent_file}）")
                modules[child] = Module(
                    child, files, mod.path, any((mod.test_only, decl.test_only)),
                )
                stack.append(child)
    return modules


def _matching_brace(text: str, start: int) -> int:
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return i
    return len(text) - 1


def _split_top(text: str) -> list[str]:
    """按顶层逗号切分，花括号内的逗号不切。"""
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for ch in text:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return [p for p in (part.strip() for part in parts) if p]


def expand(prefix: str, tree: str) -> list[str]:
    """展开 use 树：前缀加路径段或花括号分组，得到一组完整路径。"""
    tree = tree.strip()
    brace = tree.find("{")
    if brace == -1:
        tree = re.sub(r"\s+as\s+\w+$", "", tree).strip()
        return [prefix] if tree in ("", "self") else [prefix + tree]
    head, group = tree[:brace], tree[brace:]
    out: list[str] = []
    for part in _split_top(group[1 : group.rfind("}")]):
        out.extend(expand(prefix + head, part))
    return out


def use_items(tree: str) -> list[tuple[tuple[str, ...], str | None]]:
    """展开 use 树，得到 (路径段, 别名)。"""
    tree = tree.strip()
    brace = tree.find("{")
    if brace == -1:
        alias = _AS_ALIAS_RE.search(tree)
        if alias:
            tree = tree[: alias.start()]
        return [(_split_path(tree), alias.group(1) if alias else None)]
    head, group = tree[:brace], tree[brace:]
    return [
        (_split_path(head) + path, alias)
        for part in _split_top(group[1 : group.rfind("}")])
        for path, alias in use_items(part)
    ]


def _split_path(path: str) -> tuple[str, ...]:
    return tuple(seg for seg in path.strip().split("::") if seg)


def iter_ref_paths(text: str) -> Iterator[str]:
    """产出文本里每一条 crate:: / super:: / self:: 路径（分组已展开）。"""
    for match in _REF_HEAD_RE.finditer(text):
        head = match.group(1)
        pos = match.end()
        if text.startswith("{", pos):
            end = _matching_brace(text, pos)
            for path in expand("", text[pos : end + 1]):
                yield head + "::" + path
            continue
        segments = _SEGMENTS_RE.match(text, pos)
        if segments:
            yield head + "::" + segments.group(0)


def head_ref_paths(text: str, head: str) -> Iterator[str]:
    """产出文本里每一条以 head 开头的裸路径（`head::a::b`，分组已展开）。

    独立二进制目标引用自己包的 lib 时，crate 标识名就是这样一个头部；它不走 crate::/super::
    /self:: 那套，也不在依赖表里，常规路径扫描看不见。
    """
    for match in re.finditer(rf"(?<![\w$:.]){re.escape(head)}::", text):
        pos = match.end()
        if text.startswith("{", pos):
            end = _matching_brace(text, pos)
            for path in expand("", text[pos : end + 1]):
                yield f"{head}::{path}"
            continue
        segments = _SEGMENTS_RE.match(text, pos)
        if segments:
            yield f"{head}::{segments.group(0)}"


def resolve(current: ModuleKey, ref: str, modules: dict[ModuleKey, Module]) -> ModuleKey | None:
    """把一条引用路径解析成模块：取能对上模块表的最长前缀。crate 根本身不算目标。"""
    segs = ref.split("::")
    base = list(current)
    while segs and segs[0] == "super":
        base = base[:-1]
        segs = segs[1:]
    if segs and segs[0] == "crate":
        base = []
    if segs and segs[0] in ("crate", "self"):
        segs = segs[1:]
    segs = [s for s in segs if s != "self"]
    joined = base + segs
    floor = len(base) + 1 if base else 1  # 不落到 crate 根，也不只停在基座自身
    for size in range(len(joined), floor - 1, -1):
        candidate = tuple(joined[:size])
        if candidate in modules:
            return candidate
    return None


def root_relative_refs(
    scan: str, source: str, modules: dict[ModuleKey, Module], default_dirs: tuple[tuple[str, ...], ...]
) -> set[tuple[ModuleKey, str]]:
    """crate 根文件里直接指名它声明的顶层子模块的引用：`child::item(...)` 这样的裸路径。

    根上的 mod 声明边不跟（否则根声明的每个顶层模块都会被拉进来，根文件就起不到裁剪作用），
    所以根文件自己用到的子模块要靠这类引用成边。不带 crate:: 前缀的路径只可能指本模块的
    子模块或外部 crate，所以只认首段是根上声明的模块名的。
    """
    declared = {
        decl.path[0]
        for decl in parse_mod_decls(scan, source, default_dirs)[0]
        if not decl.test_only and len(decl.path) == 1 and decl.path in modules
    }
    out: set[tuple[ModuleKey, str]] = set()
    for name in sorted(declared):
        for match in re.finditer(rf"(?<![\w$:.]){re.escape(name)}::", scan):
            segments = _SEGMENTS_RE.match(scan, match.start())
            if segments:
                out.add(((name,), segments.group(0)))
    return out


_ANY_USE_RE = re.compile(r"(?m)^[ \t]*(?:pub(?:\([^)]*\))?[ \t]+)?use[ \t]+[^;]+;")


def name_used(name: str, text: str) -> bool:
    return re.search(rf"(?<![\w$]){re.escape(name)}(?![\w$])", text) is not None


def root_defines(source: str, name: str) -> bool:
    """根文件自己有没有定义这个名字（常量、函数、类型、宏）；只认条目头的字面形态。"""
    return (
        re.search(
            rf"(?<![\w$])(?:macro_rules!\s*|\b(?:const|static(?:\s+mut)?|fn|struct|enum|union|trait|type)\s+"
            rf"(?:[A-Za-z_]\w*\s*:\s*)?){re.escape(name)}(?![\w$])",
            source,
        )
        is not None
    )


def strip_use_statements(scan: str) -> str:
    """扫描文本里所有 use 语句（任意缩进）抹成等长空白，剩下的才是代码。"""
    return _ANY_USE_RE.sub(lambda match: " " * len(match.group(0)), scan)


def imported_names(leaves: Iterable[tuple[tuple[str, ...], str | None]]) -> list[str]:
    """use 语句展开后的叶子 → 它引入的名字：别名优先；`a::self` 引入的是 a；glob 记作 *。"""
    names: list[str] = []
    for path, alias in leaves:
        leaf = path[-1] if path else ""
        if alias:
            names.append(alias)
        elif leaf == "self":
            names.extend(path[-2:-1])
        elif leaf:
            names.append(leaf)
    return names


def _root_live_scan(scan: str) -> str:
    """根文件的扫描文本，抹掉没人用的 re-export：顶层 pub use 引入的名字根文件代码没用到，就不算引用。

    留下的才是硬依赖（目标模块要么保留、要么截断后垫片）；use 行本身由落副本脚本按名字去留。
    非 pub 的 use 一律算引用：看着没用的导入可能在给方法调用提供 trait。
    glob 引入（`pub use module::*;`）看不出用到哪些名字，一律算引用。
    """
    code = strip_use_statements(scan)
    out = list(scan)
    for match in _USE_RE.finditer(scan):  # 顶格写的才是顶层
        statement = match.group(0)
        if not statement.startswith("pub"):
            continue
        names = imported_names(use_items(match.group(1)))
        if "*" in names or any(name_used(name, code) for name in names):
            continue
        out[match.start() : match.end()] = " " * len(statement)
    return "".join(out)


_ATTR_START_RE = re.compile(r"#\!?\[")
_ATTR_PATH_KEYS = (
    "with",
    "serialize_with",
    "deserialize_with",
    "skip_serializing_if",
    "skip_deserializing_if",
    "default",
    "from",
    "into",
    "try_from",
    "try_into",
    "remote",
    "crate",
    "as",
    "oneof",
    "enumeration",
    "enumeration_ref",
)  # serde / serde_with / prost 这些派生宏里取路径的参数
_ATTR_PATH_RE = re.compile(rf'(?<![\w$])({"|".join(_ATTR_PATH_KEYS)})\s*=\s*"([A-Za-z_]\w*(?:::[A-Za-z_]\w*)*)"')


def attr_path_refs(current: ModuleKey, source: str, modules: dict[ModuleKey, Module]) -> list[tuple[ModuleKey, str]]:
    """属性里取路径的参数（`#[serde(with = "模块")]`、`#[prost(oneof = "模块::变体")]`）的裸路径指名的模块。

    这些路径不经 use，按路径扫引用看不见它们。裸路径相对当前模块解析；`crate::`/`self::` 开头的、
    依赖 crate 开头的另算；`rename = "…"` 这类不是路径的参数不在列。
    """
    out: list[tuple[ModuleKey, str]] = []
    for start in _ATTR_START_RE.finditer(source):
        attr = source[start.start() : _attr_end(source, start.start())]
        for arg in _ATTR_PATH_RE.finditer(attr):
            path = arg.group(2)
            if path.startswith(("crate::", "self::", "super::")):
                continue
            joined = (*current, *path.split("::"))
            target = next(
                (joined[:size] for size in range(len(joined), len(current), -1) if joined[:size] in modules), None
            )
            if target is not None and target != current:
                out.append((target, f'"{path}"'))
    return out


def build_edges(
    modules: dict[ModuleKey, Module], include_tests: bool = False, self_lib: str | None = None
) -> dict[ModuleKey, set[tuple[ModuleKey, str]]]:
    """模块图：测试模块不出边，行内测试块里的引用不算（它们不代表运行路径）。

    include_tests=True 时测试模块也按它代码里的引用出边，用来判断哪些上游测试搬过来还编得了。
    self_lib 是这个 crate 的 lib 标识名：独立二进制目标引用自己包的 lib（`use crate_name::Item`）
    时按 lib 根解析，走的路径和别的 crate 引用它一样（根上 re-export 的名字顺 use 链找模块）。
    """
    index = use_index(modules)
    edges: dict[ModuleKey, set[tuple[ModuleKey, str]]] = {}
    for path, module in modules.items():
        if is_test_only(module) and not include_tests:
            continue
        targets: set[tuple[ModuleKey, str]] = set()
        for file in module.files:
            scan, source = _live_text(file)
            dirs = _file_dirs(file)
            if not path:
                scan = _root_live_scan(scan)
            for decl in parse_mod_decls(scan, source, dirs)[0]:
                if not decl.test_only and path + decl.path in modules:
                    targets.add((path + decl.path, f"mod {decl.path[-1]};"))
            for ref in iter_ref_paths(scan):
                target = resolve(path, ref, modules)
                if target is None:
                    target = root_reexport_target(ref, modules, index)
                if target is not None and target != path:
                    targets.add((target, ref))
            if self_lib is not None and path[:1] == (BIN_PSEUDO,):
                for ref in head_ref_paths(scan, self_lib):
                    landing, foreign = module_roots(ref.split("::")[1:], modules, index)
                    if foreign is not None:
                        continue
                    for name in landing:
                        target = _module_key(name)
                        if target and target != path:
                            targets.add((target, ref))
            for ref in _QUOTED_INNER_RE.findall(source):  # serde(with = "crate::x::y") 这类写在字符串里的路径
                target = resolve(path, ref, modules)
                if target is None:
                    target = root_reexport_target(ref, modules, index)
                if target is not None and target != path:
                    targets.add((target, f'"{ref}"'))
            targets.update(attr_path_refs(path, source, modules))
            if not path:
                targets.update(root_relative_refs(scan, source, modules, dirs))
        edges[path] = targets
    return edges


def root_reexport_target(ref: str, modules: dict[ModuleKey, Module], index: UseIndex) -> ModuleKey | None:
    """`crate::名字…` 的首段不是模块时，根上哪条 use 引入了这个名字，它直接指名的模块就是目标。

    取 use 语句字面指名的那一级，不追到定义处：副本的根上这条 use 留着，它指名的模块就得在
    （要么保留、要么垫片）。名字定义在根上、或根上没引入这个名字，则没有目标。
    """
    if not ref.startswith("crate::"):
        return None
    name = ref.split("::")[1]
    imported = index[()]
    for path in (*imported.get(name, ()), *imported.get("*", ())):
        if path[0] == "crate":
            module = _longest_module(path[1:], modules, ())
            if module:
                return module
    return None


def _dep_tables(manifest: dict[str, object], kind: str = "dependencies") -> list[dict[str, object]]:
    """某一类依赖表：[dependencies] 这一类（或 dev / build），连同各平台子表（[target.'cfg(windows)'.dependencies]）。"""
    tables: list[object] = [manifest.get(kind, {})]
    targets = manifest.get("target", {})
    if isinstance(targets, dict):
        tables += [spec.get(kind, {}) for spec in targets.values() if isinstance(spec, dict)]
    return [table for table in tables if isinstance(table, dict)]


def shear_ignored(crate: Path) -> set[str]:
    """清单自己标注的「源码里没有字面引用、却要用」的依赖（[package.metadata.cargo-shear] 的 ignored）：
    派生宏生成的代码会引用（strum_macros 生成的代码引用 strum），或只为特性统一而声明（icu_provider）。"""
    manifest = tomllib.loads(_read(crate / "Cargo.toml"))
    shear = manifest.get("package", {}).get("metadata", {}).get("cargo-shear", {})
    ignored = shear.get("ignored", []) if isinstance(shear, dict) else []
    declared = {
        key
        for kind in ("dependencies", "dev-dependencies", "build-dependencies")
        for table in _dep_tables(manifest, kind)
        for key in table
    }
    return {str(key) for key in ignored if key in declared}


def dependency_idents(crate: Path, kind: str = "dependencies") -> dict[str, str]:
    """某一类依赖（dependencies / dev-dependencies / build-dependencies）在源码里的标识名 → Cargo.toml 里的依赖键。"""
    manifest = tomllib.loads(_read(crate / "Cargo.toml"))
    out: dict[str, str] = {}
    for table in _dep_tables(manifest, kind):
        for key, spec in table.items():
            ident = key.replace("-", "_")
            if not isinstance(spec, dict):
                out.setdefault(ident, key)
            elif "lib" in spec:
                out[spec["lib"]] = key
            elif "path" in spec and (crate / spec["path"] / "Cargo.toml").is_file():
                dep = tomllib.loads(_read(crate / spec["path"] / "Cargo.toml"))
                out[dep.get("lib", {}).get("name") or ident] = key
            else:
                out.setdefault(ident, key)
    return out


def crate_refs(
    crate: Path, files: Sequence[str], idents: dict[str, str], root: str | None = None, whole: bool = False
) -> set[tuple[str, tuple[str, ...]]]:
    """保留文件的非测试部分里对声明依赖的引用：(依赖键, crate 之后的路径段)。

    whole=True 时连行内测试块一起看（算测试要的 dev 依赖用），根文件的豁免也不适用。
    根文件（root）里没人用的 re-export 不算：落副本时会删掉。保留文件写 `crate::名字`、名字是根上
    从依赖 re-export 出来的，顺过去算到那个依赖头上。
    """
    out: set[tuple[str, tuple[str, ...]]] = set()
    via_root: dict[str, set[tuple[str, ...]]] = {}
    for file in files:
        scan, source = _code(crate.joinpath(file)) if whole else _live_text(crate.joinpath(file))
        if file == root and not whole:
            scan = _root_live_scan(scan)
        for match in _QUOTED_DEP_RE.finditer(source):  # serde(with = "serde_with::…") 这类写在字符串里的路径
            head = match.group(1).split("::")[0]
            if head in idents:
                out.add((idents[head], tuple(match.group(1).split("::")[1:])))
        for match in _DEP_PATH_RE.finditer(scan):
            if match.group(1) in idents:
                out.add((idents[match.group(1)], tuple(match.group(2).split("::")[1:])))
        for match in _DEP_TREE_RE.finditer(scan):
            if match.group(1) not in idents:
                continue
            end = _matching_brace(scan, match.end() - 1)
            for path in expand("", scan[match.end() - 1 : end + 1]):  # 连同开头的 { 一起交给展开
                out.add((idents[match.group(1)], tuple(seg for seg in path.split("::") if seg)))
        for ref in iter_ref_paths(scan):
            segs = ref.split("::")
            if segs[0] == "crate" and len(segs) > 1:
                via_root.setdefault(segs[1], set()).add(tuple(seg for seg in segs[2:] if seg != "self"))
    if via_root:
        modules = discover(crate)
        index = use_index(modules)
        for name, rests in sorted(via_root.items()):
            if (name,) in modules:
                continue
            _roots, foreign = module_roots((name,), modules, index)
            if foreign is not None and foreign[0] in idents:
                for rest in rests:
                    out.add((idents[foreign[0]], (*foreign[1:], *rest)))
    return out


def _included_files(crate: Path, files: Sequence[str]) -> set[str]:
    """文件的非测试部分里 include_str! / include_bytes! / include! 带进来的文件；include_dir! 带进整个目录。

    路径以 $CARGO_MANIFEST_DIR 开头的相对 crate 根，其余相对所在文件。
    """
    out: set[str] = set()
    for file in files:
        for _kind, raw in _INCLUDE_RE.findall(_live_text(crate.joinpath(file))[1]):
            rel = raw.replace("\\", "/")
            base = crate if rel.startswith(_MANIFEST_DIR_VAR) else crate.joinpath(file).parent
            target = (base / rel.removeprefix(_MANIFEST_DIR_VAR).lstrip("/")).resolve()
            if target.is_file():
                out.add(_relpath(target, crate))
            elif target.is_dir():
                out.update(_relpath(entry, crate) for entry in sorted(target.rglob("*")) if entry.is_file())
    return out


def _test_files(crate: Path, carried: Iterable[ModuleKey], modules: dict[ModuleKey, Module]) -> list[str]:
    """随测试带走的文件，连同它们 include 的夹具资产。"""
    files = [_relpath(file, crate) for module in carried for file in modules[module].files]
    return sorted(set(files) | _included_files(crate, files))


def _is_cut(module: str, cuts: Iterable[tuple[str, ...]]) -> bool:
    """模块（或它的子模块）在截断清单里。"""
    key = tuple(module.split("::"))
    return any(key[: len(cut)] == cut for cut in cuts)


def _item_level(scan: str) -> list[tuple[int, int]]:
    """扫描视图里处在模块条目层的区段：往外数花括号只隔着行内 mod 块（impl / trait / fn 体里的不算）。"""
    mod_blocks: list[bool] = []  # 未闭合的花括号，行内 mod 块记 True
    spans: list[tuple[int, int]] = []
    start = 0
    for match in _BRACE_RE.finditer(scan):
        index = match.start()
        if match.group() == "{":
            if all(mod_blocks):
                spans.append((start, index))
            mod_blocks.append(bool(_MOD_BLOCK_RE.search(scan[max(0, index - _MOD_WINDOW) : index])))
        elif mod_blocks:
            mod_blocks.pop()
        start = index + 1
    if all(mod_blocks):
        spans.append((start, len(scan)))
    return spans


def _after_generics(text: str) -> str:
    """跳过开头的泛型声明 `<...>`；没闭合（头在泛型里就被截断）当它什么都没点名。"""
    depth = 0
    for index, char in enumerate(text):
        if char == "<":
            depth += 1
        elif char == ">" and (depth := depth - 1) == 0:
            return text[index + 1 :]
    return ""


def _split_for(text: str) -> tuple[str | None, str]:
    """`Trait for Type` 在尖括号深度为 0 的 for 处分开；固有 impl 没有 trait 一栏。"""
    depth = 0
    for match in _IMPL_TOKEN_RE.finditer(text):
        token = match.group()
        if token == "<":
            depth += 1
        elif token == ">":
            depth -= 1
        elif match.group(1):
            depth += 1  # for<'a> 是约束，它带的 < 照样计深
        elif depth == 0:
            return text[: match.start()], text[match.end() :]
    return None, text


def impl_names(header: str) -> set[str]:
    """impl 块头（impl 起到左花括号之前）点名的类型名，路径取末段。

    算的是自类型、trait 的泛型参数、where 约束；泛型声明与被实现的 trait 自己不算。
    """
    rest = _ARROW_RE.sub("  ", header[len("impl") :].lstrip())
    if rest.startswith("<"):
        rest = _after_generics(rest)
    trait, self_type = _split_for(rest)
    names = {path.rsplit("::", 1)[-1] for path in _PATH_TAIL_RE.findall(self_type)}
    if trait is not None:
        names.update(path.rsplit("::", 1)[-1] for path in _PATH_TAIL_RE.findall(trait)[1:])
    return names - _IMPL_HEAD_KEYWORDS


def _impl_view(scan: str) -> tuple[set[str], set[str]]:
    """(文件里定义的类型名, 条目层 impl 块头点名的类型名)。"""
    defined: set[str] = set()
    named: set[str] = set()
    for start, end in _item_level(scan):
        defined.update(match.group(1) for match in _DEF_RE.finditer(scan, start, end))
        pos = start
        while (match := _IMPL_RE.search(scan, pos, end)) is not None:
            pos = match.end()
            before = scan[: match.start()].rstrip()
            if not before or before[-1] not in "(:,>&=[":  # 参数与返回位置上的 `impl Trait` 不是 impl 块
                named |= impl_names(scan[match.start() : end])
    return defined, named


_IMPL_VIEWS: dict[Path, tuple[tuple[int, int], tuple[set[str], set[str]]]] = {}


def _impl_view_of(file: Path) -> tuple[set[str], set[str]]:
    """文件的 impl 视图，按内容戳缓存：工作区模式对同一个 crate 反复算闭包，同一份文件不重扫。"""
    data = file.read_bytes()
    stamp = (len(data), zlib.crc32(data))
    hit = _IMPL_VIEWS.get(file)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    view = _impl_view(_live_text(file)[0])
    _IMPL_VIEWS[file] = (stamp, view)
    return view


def _tree(path: ModuleKey) -> ModuleKey:
    """模块所属的 crate 树：独立二进制目标各是一棵（它是另一个 crate），其余都是库这一棵。"""
    return path[:2] if path[:1] == (BIN_PSEUDO,) else ()


def impl_attachments(modules: dict[ModuleKey, Module]) -> dict[ModuleKey, list[tuple[ModuleKey, str]]]:
    """定义类型的模块 → 给这个类型写了 impl 的 (模块, 类型名)。

    impl 块跟着类型走、不经路径引用：别的模块里的 `impl Thing { … }`、`impl Trait for Thing`
    只有在调用点才看得见，闭包得按「给谁写的」把那个模块带上。只认同一棵 crate 树里的：
    别的 crate 写不了它的固有 impl，同名的类型各自算各自的。
    """
    owners: dict[str, set[ModuleKey]] = {}
    written: list[tuple[ModuleKey, set[str]]] = []
    for path, module in modules.items():
        if is_test_only(module):
            continue
        for file in module.files:
            defined, named = _impl_view_of(file)
            for name in defined:
                owners.setdefault(name, set()).add(path)
            if named:
                written.append((path, named))
    attached: dict[ModuleKey, list[tuple[ModuleKey, str]]] = {}
    for path, named in written:
        for name in sorted(named & owners.keys()):
            for owner in owners[name]:
                if _tree(owner) == _tree(path):
                    attached.setdefault(owner, []).append((path, name))
    return attached


def carried_tests(
    modules: dict[ModuleKey, Module],
    kept: set[ModuleKey],
    beyond: Callable[[ModuleKey], bool] | None = None,
) -> set[ModuleKey]:
    """随保留模块走、且引用面不超出保留集的上游测试模块：带过来还编得了的那些。

    嵌在保留模块里的测试默认随父带走，引用到已裁模块的去掉；根上的测试看它引用谁。
    测试模块之间互相引用（公共夹具）按不动点收敛：夹具被去掉，引用它的测试跟着去掉。
    声明子测试模块的 `mod x;` 边不算引用：子模块没带走时这条声明落副本时删掉。
    beyond(module) 为真的也带不过来（工作区模式下：引用了闭包之外的工作区 crate）。
    """
    tests = {path for path, module in modules.items() if is_test_only(module)}
    edges = build_edges(modules, include_tests=True)
    carried = {
        path
        for path in tests
        if (len(path) == 1 or path[:-1] in kept or path[:-1] in tests) and not (beyond and beyond(path))
    }
    changed = True
    while changed:
        changed = False
        for path in sorted(carried):
            nested = len(path) == 1 or path[:-1] in kept or path[:-1] in carried
            outside = any(
                target not in kept and target not in carried
                for target, via in edges[path]
                if not via.startswith("mod ")
            )
            if not nested or outside:
                carried.discard(path)
                changed = True
    return carried


def compute(crate: Path, roots: Sequence[str], cuts: Sequence[str] = ()) -> Closure:
    """入口出发的闭包；截断模块不进闭包，指向它的边逐条记下。

    入口写 ROOT_PSEUDO 表示 crate 根文件：只跟它代码里的引用，不因它声明的子模块而拉入（根文件另行派生）；
    写 `$bin:名字` 表示一个独立二进制目标的根，它声明的子模块照常跟。
    保留模块里定义的类型，别的模块给它写的 impl 也跟着进来（截断的模块除外——截断优先）。
    """
    modules = discover(crate)
    root_keys = [_module_key(root) for root in roots]
    cut_keys = [tuple(cut.split("::")) for cut in cuts]
    for key in root_keys:
        if key not in modules:
            raise ClosureError(f"入口模块不存在: {'::'.join(key)}")
    for key in cut_keys:
        if key not in modules:
            raise ClosureError(f"截断模块不存在: {'::'.join(key)}")
    if any(_is_cut(root, cut_keys) for root in roots):
        raise ClosureError(f"入口模块同时被截断: {', '.join(roots)}")
    edges = build_edges(modules, self_lib=_lib_name(crate))
    attached = impl_attachments(modules)
    kept: set[ModuleKey] = set()
    cut_edges: dict[tuple[ModuleKey, ModuleKey], str] = {}
    reasons: dict[ModuleKey, str] = dict.fromkeys(root_keys, "入口")
    queue = deque(root_keys)
    while queue:
        current = queue.popleft()
        if current in kept:
            continue
        kept.add(current)
        if (
            len(current) > 1 and current[:-1] in modules and current[:-1] not in kept
        ):  # 子模块在，声明它的父模块文件就得在
            reasons.setdefault(current[:-1], f"{'::'.join(current)} 的父模块")
            queue.append(current[:-1])
        for target, via in sorted(edges.get(current, ())):
            if current == () and via.startswith("mod "):
                continue
            if any(target[: len(cut)] == cut for cut in cut_keys):
                cut_edges.setdefault((current, target), via)
            elif not is_test_only(modules[target]):
                reasons.setdefault(target, f"{_module_name(current)} ← {via}")
                queue.append(target)
        for host, name in sorted(attached.get(current, ())):
            if _is_cut(_module_name(host), cut_keys):
                continue
            reasons.setdefault(host, f"{_module_name(current)} 里定义的 {name} 的 impl")
            queue.append(host)
    kept_files = sorted({_relpath(file, crate) for path in kept for file in modules[path].files})
    kept_files = sorted(set(kept_files) | _included_files(crate, kept_files))
    test_files = _test_files(crate, carried_tests(modules, kept), modules)
    pruned = sorted(
        "::".join(path)
        for path, module in modules.items()
        if path and path[0] != BIN_PSEUDO and path not in kept and not is_test_only(module)
    )  # 没点名的独立目标不算「没搬的模块」：它们是另起的目标，不在这个 crate 的模块树里
    idents = dependency_idents(crate)
    used = {key for key, _ref in crate_refs(crate, kept_files, idents, _relpath(modules[()].files[0], crate))}
    self_names: set[str] = set()  # bin 目标经包自己的 lib 标识名引到根上的名字
    lib_name = _lib_name(crate)
    for path in kept:
        if path[:1] != (BIN_PSEUDO,):
            continue
        for file in modules[path].files:
            scan, _source = _live_text(file)
            self_names.update(
                name
                for ref in head_ref_paths(scan, lib_name)
                if (name := ref.split("::")[1]) not in ("self", "super", "crate")
            )
    return Closure(
        crate=crate,
        roots=tuple(roots),
        cuts=tuple(cuts),
        kept_modules=sorted(_module_name(path) for path in kept),
        kept_files=kept_files,
        test_files=test_files,
        pruned=pruned,
        cut_edges=[
            {"from": _module_name(src), "to": _module_name(dst), "via": via}
            for (src, dst), via in sorted(cut_edges.items())
        ],
        reasons={_module_name(path): text for path, text in sorted(reasons.items())},
        externs_used=sorted(used | shear_ignored(crate)),
        externs_unused=sorted(set(idents.values()) - used - shear_ignored(crate)),
        extern_names=sorted(self_names),
        bins=sorted({path[1] for path in kept if path[:1] == (BIN_PSEUDO,)}),
    )


def use_index(modules: dict[ModuleKey, Module]) -> UseIndex:
    """每个模块里顶层 use 引入的名字 → 引入的路径。

    crate 内路径以 "crate" 开头，其余是外部 crate；"*" 记 glob 引入。
    """
    index: UseIndex = {}
    for path, module in modules.items():
        names: dict[str, list[tuple[str, ...]]] = {}
        for file in module.files:
            for match in _USE_RE.finditer(_code(file)[0]):
                for used, alias in use_items(match.group(1)):
                    segs = list(used)
                    if segs and segs[-1] == "self":
                        segs = segs[:-1]
                    if not segs:
                        continue
                    if alias is None and segs[-1] == "*":
                        segs = segs[:-1]
                        name = "*"
                    else:
                        name = alias or segs[-1]
                    names.setdefault(name, []).append(_absolute_use(segs, path, modules))
        index[path] = names
    return index


def _absolute_use(segs: list[str], module: ModuleKey, modules: dict[ModuleKey, Module]) -> tuple[str, ...]:
    """use 路径规整成绝对路径：crate:: / self:: / super:: 换成 crate 前缀。

    裸首段是本模块声明的子模块时按 crate 内算（2018 起的统一路径），否则按外部 crate 算。
    """
    if segs and segs[0] == "crate":
        return ("crate", *segs[1:])
    base = list(module)
    prefixed = False
    while segs and segs[0] in ("super", "self"):
        if segs[0] == "super":
            base = base[:-1]
        segs = segs[1:]
        prefixed = True
    if prefixed or tuple(base + segs[:1]) in modules:
        return ("crate", *base, *segs)
    return tuple(segs)


def _longest_module(segs: tuple[str, ...], modules: dict[ModuleKey, Module], default: ModuleKey) -> ModuleKey:
    for size in range(len(segs), 0, -1):
        if segs[:size] in modules:
            return segs[:size]
    return default


def _through(
    path: tuple[str, ...],
    modules: dict[ModuleKey, Module],
    index: UseIndex,
    depth: int,
    module: ModuleKey | None = None,
) -> tuple[str, ...]:
    """一条 use 路径落到哪个模块；转给别的 crate 时返回 ("foreign", crate 标识, *其余段)。

    首段不是 crate:: 的路径也可能是本模块 use 进来的名字（`pub(crate) use elevated::ipc;`
    之后 `pub use ipc::Thing;`）：那条 use 指向 crate 内部时，换成它再接上其余段。
    """
    if path[0] != "crate":
        joined = None
        if module is not None and len(path) > 1:
            imported = index.get(module, {}).get(path[0])
            if imported:
                candidate = (*imported[0], *path[1:])
                if candidate != path and candidate[0] == "crate":
                    joined = candidate
        if joined is None:
            return ("foreign", *path)
        return _through(joined, modules, index, depth + 1, module)
    inner = path[1:]
    for size in range(len(inner), 0, -1):
        if inner[:size] in modules:
            if size == len(inner) or depth > 8:
                return inner[:size]
            return _follow(inner[:size], inner[size], modules, index, depth + 1)
    return ()


def _follow(
    module: ModuleKey,
    name: str,
    modules: dict[ModuleKey, Module],
    index: UseIndex,
    depth: int = 0,
) -> tuple[str, ...]:
    """名字 name 在模块 module 里可见时，它定义在（或最后一次转出在）哪个模块。"""
    if depth > 8:
        return module
    names = index.get(module, {})
    if name in names:
        return _through(names[name][0], modules, index, depth, module)
    for path in names.get("*", ()):
        if path[0] == "crate":
            found = _longest_module(path[1:], modules, ())
            if found:
                return _follow(found, name, modules, index, depth + 1)
    return module


def module_roots(
    ref: Sequence[str], modules: dict[ModuleKey, Module], index: UseIndex
) -> tuple[list[str], tuple[str, ...] | None]:
    """别的 crate 对本 crate 的一条引用路径 → 入口模块。

    路径直接经过模块时取最长模块前缀；根上 re-export 的名字顺 use 链找到定义它的模块；
    re-export 自别的 crate 时返回转出去的引用 (crate 标识, *其余段)。
    """
    direct = _longest_module(tuple(ref), modules, ())
    if direct:
        return [_module_name(direct)], None
    found = _follow((), ref[0], modules, index)
    if found and found[0] == "foreign":
        return [], (*found[1:], *ref[1:])
    return [_module_name(_longest_module(found + tuple(ref[1:]), modules, found))], None


def workspace_packages(ws: Path) -> tuple[dict[str, Path], dict[str, object]]:
    """工作区里全部 crate（包名 → 目录）与根清单的 [workspace.dependencies]。"""
    packages: dict[str, Path] = {}
    for manifest in sorted(ws.rglob("Cargo.toml")):
        if "target" in manifest.relative_to(ws).parts:
            continue
        try:
            data = tomllib.loads(_read(manifest))
        except tomllib.TOMLDecodeError:
            continue
        name = data.get("package", {}).get("name")
        if name:
            packages[name] = manifest.parent.resolve()
    root: dict[str, object] = tomllib.loads(_read(ws / "Cargo.toml")) if (ws / "Cargo.toml").is_file() else {}
    return packages, root.get("workspace", {}).get("dependencies", {})


def _package_at(folder: Path) -> str | None:
    manifest = folder / "Cargo.toml"
    if not manifest.is_file():
        return None
    return tomllib.loads(_read(manifest)).get("package", {}).get("name")


def _lib_name(folder: Path) -> str:
    """crate 在源码里的标识名（[lib] 改过名时用改后的）。"""
    manifest = tomllib.loads(_read(folder / "Cargo.toml"))
    return manifest.get("lib", {}).get("name") or manifest["package"]["name"].replace("-", "_")


def workspace_idents(crate: Path, ws: Path, packages: dict[str, Path], root_deps: dict[str, object]) -> dict[str, str]:
    """工作区内的依赖在源码里的标识名 → 依赖键（工作区依赖改过 lib 名的也对上）。"""
    out = dependency_idents(crate)
    for key, package in workspace_deps(crate, ws, packages, root_deps).items():
        out[_lib_name(packages[package])] = key
    return out


def workspace_deps(
    crate: Path, ws: Path, packages: dict[str, Path], root_deps: dict[str, object], kind: str = "dependencies"
) -> dict[str, str]:
    """crate 某一类依赖（默认 dependencies）里指向工作区内 crate 的那些：Cargo 依赖键 → 包名。"""

    def package(spec: object, base: Path) -> str | None:
        if not isinstance(spec, dict):
            return None
        if "package" in spec:
            return spec["package"]
        if "path" in spec:
            return _package_at((base / spec["path"]).resolve())
        return None

    manifest = tomllib.loads(_read(crate / "Cargo.toml"))
    specs = {key: spec for table in _dep_tables(manifest, kind) for key, spec in table.items()}
    out: dict[str, str] = {}
    for key, spec in specs.items():
        name = package(spec, crate)
        if name is None and isinstance(spec, dict) and spec.get("workspace"):
            name = package(root_deps.get(key), ws)
        if name in packages:
            out[key] = name
    return out


def _reach(
    name: str,
    ref: tuple[str, ...],
    ws: Path,
    packages: dict[str, Path],
    root_deps: dict[str, object],
    cache: IndexCache,
) -> tuple[str | None, list[str], list[tuple[str, tuple[str, ...]]]]:
    """引用路径落到 crate name 上：算出入口模块；根上 re-export 自别的 crate 时跟过去（第三方则放弃）。

    返回 (落到的 crate, 入口模块, 途经的 (crate, 引用路径))，第一跳就是 name。
    """
    hops: list[tuple[str, tuple[str, ...]]] = []
    while len(hops) < 16:
        if name not in cache:
            modules = discover(packages[name])
            cache[name] = (modules, use_index(modules))
        roots, foreign = module_roots(ref, *cache[name])
        hops.append((name, ref))
        if foreign is None:
            return name, roots, hops
        ident, rest = foreign[0], foreign[1:]
        idents = workspace_idents(packages[name], ws, packages, root_deps)
        nxt = workspace_deps(packages[name], ws, packages, root_deps).get(idents.get(ident, ""))
        if nxt is None:
            return None, [], hops
        name, ref = nxt, rest
    raise ClosureError(f"re-export 链过深: {'::'.join(hops[0][1])}")


def reaches_outside(
    crate: Path,
    modules: dict[ModuleKey, Module],
    ws: Path,
    packages: dict[str, Path],
    root_deps: dict[str, object],
    inside: set[str],
) -> Callable[[ModuleKey], bool]:
    """判测试模块是否引用了闭包之外的工作区 crate（多是指定为 dev 依赖的测试辅助 crate）。"""
    local = {
        **workspace_deps(crate, ws, packages, root_deps, "dev-dependencies"),
        **workspace_deps(crate, ws, packages, root_deps),
    }
    idents = {**dependency_idents(crate, "dev-dependencies"), **workspace_idents(crate, ws, packages, root_deps)}

    def reaches(path: ModuleKey) -> bool:
        files = [_relpath(file, crate) for file in modules[path].files]
        return any(
            package not in inside
            for package in (local.get(key) for key, _ref in crate_refs(crate, files, idents, whole=True))
            if package is not None
        )

    return reaches


def workspace(
    ws: Path,
    entries: Mapping[str, tuple[Sequence[str], Sequence[str]]],
    bins: Mapping[str, Sequence[str]] | None = None,
) -> Workspace:
    """entries：crate 包名 → (入口模块, 截断模块)；bins：crate 包名 → 随它搬走的独立二进制目标（[[bin]] 的名字）。

    只列入口 crate 也行：被引用到的 crate 按别的 crate 保留文件里的引用定入口，用得上同一张表里的截断。
    引用直接落在被截断模块上时记成跨 crate 的截断边（cross_cuts）。
    """
    packages, root_deps = workspace_packages(ws)
    missing = [name for name in entries if name not in packages]
    if missing:
        raise ClosureError(f"工作区里没有这些 crate: {', '.join(missing)}")
    result = Workspace(ws=ws, crates={})
    for name, (entry_roots, entry_cuts) in entries.items():
        clashing = [root for root in entry_roots if _is_cut(root, [tuple(cut.split("::")) for cut in entry_cuts])]
        if clashing:
            raise ClosureError(f"{name} 的入口模块同时被截断: {', '.join(clashing)}")
    roots_seen: dict[str, set[str]] = {name: set(roots) for name, (roots, _cuts) in entries.items()}
    for name, wanted in (bins or {}).items():
        unknown = (
            sorted(set(wanted) - set(bin_roots(packages[name]))) if name in packages else ["（工作区里没有这个 crate）"]
        )
        if unknown:
            raise ClosureError(f"{name} 没有这些二进制目标: {', '.join(unknown)}")
        roots_seen.setdefault(name, set()).update(f"{BIN_PSEUDO}:{target}" for target in wanted)
    computed: dict[str, frozenset[str]] = {}
    cache: IndexCache = {}
    queue = deque(roots_seen)
    followed: set[tuple[str, str, str]] = set()  # 已经跟过的 (引用方, glob 指向的 crate, 名字)
    while True:
        while queue:
            name = queue.popleft()
            cut_names = tuple(entries.get(name, ((), ()))[1])
            cut_keys = tuple(tuple(cut.split("::")) for cut in cut_names)
            roots = {root for root in roots_seen.get(name, set()) if not _is_cut(root, cut_keys)}
            if not roots or computed.get(name) == frozenset(roots):
                continue
            crate = packages[name]
            # 根文件总是落盘，它代码里的引用都要有着落：根始终算入口（根上的模块声明边照旧不跟）。
            closure = compute(crate, sorted({ROOT_PSEUDO, *roots}), cut_names)
            computed[name] = frozenset(roots)
            local = workspace_deps(crate, ws, packages, root_deps)
            idents = workspace_idents(crate, ws, packages, root_deps)
            refs_here = crate_refs(crate, closure.kept_files, idents, _relpath(discover(crate)[()].files[0], crate))
            # 清单自注「没有字面引用却要用」的第三方依赖照留；指向工作区 crate 的没有入口可循，不追
            used = {key for key, _ref in refs_here} | {key for key in shear_ignored(crate) if key not in local}
            result.crates[name] = replace(
                closure, externs_used=sorted(used), externs_unused=sorted(set(idents.values()) - used)
            )
            result.workspace_keys.update(local)
            by_key = {idents[ident]: pkg for ident, pkg in ((i, local.get(k)) for i, k in idents.items()) if pkg}
            for key, ref in sorted(refs_here):
                target = by_key.get(key)
                if target is None:
                    continue
                final, new_roots, hops = _reach(target, ref, ws, packages, root_deps, cache)
                source = name
                for hop_crate, hop_ref in hops:  # 引用链逐跳记：谁引用了哪个 crate 的哪个路径
                    result.refs.setdefault(hop_crate, {}).setdefault(source, set()).add("::".join(hop_ref))
                    source, referencer = hop_crate, source  # referencer：最后一跳的引用方
                if final is None:
                    continue
                for module in new_roots:
                    if _is_cut(module, tuple(tuple(c.split("::")) for c in entries.get(final, ((), ()))[1])):
                        result.cross_cuts.add((final, module, referencer, "::".join(hops[-1][1])))
                        continue
                    if module not in roots_seen.setdefault(final, set()):
                        roots_seen[final].add(module)
                        queue.append(final)
        # 别的 crate 经根上 re-export 引用到的名字：被引用 crate 的根清单要留这些 re-export，
        # 它们转出去的依赖也算进那个 crate 的清单。本 crate 解析不到的名字，可能是根上
        # `pub use other_crate::*;` 从别的工作区 crate 转出来的：跟过去，它落到的模块记成那边的入口。
        grew = False
        for name, _by_source in sorted(result.refs.items()):
            current = result.crates.get(name)
            if current is None:
                continue
            modules, index = cache[name]  # 被引用过的 crate 在 _reach 里都进过缓存
            root_names = sorted(
                {ref.split("::")[0] for refs in result.refs[name].values() for ref in refs}
                - {module[0] for module in modules if module}
            )
            if not root_names:
                continue
            idents = workspace_idents(packages[name], ws, packages, root_deps)
            local = workspace_deps(packages[name], ws, packages, root_deps)
            # 根上 glob 转出的工作区 crate：包名 → 依赖键（转出第三方 crate 的没有可跟的，不算）
            glob_crates = {
                local[idents[ident]]: idents[ident]
                for ident in {path[0] for path in index[()].get("*", ())}
                if ident != "crate" and ident in idents and idents[ident] in local
            }
            extra: set[str] = set()
            for root_name in root_names:
                landing, foreign = module_roots((root_name,), modules, index)
                if foreign is not None and foreign[0] in idents:
                    extra.add(idents[foreign[0]])
                    continue
                if (
                    landing != [ROOT_PSEUDO]
                    or not glob_crates
                    or root_defines(_code(modules[()].files[0])[1], root_name)
                ):
                    continue
                for destination, dep_key in sorted(glob_crates.items()):
                    grew |= (name, destination, root_name) not in followed
                    followed.add((name, destination, root_name))
                    extra.add(dep_key)
                    final, new_roots, hops = _reach(destination, (root_name,), ws, packages, root_deps, cache)
                    source, referencer = name, name
                    for hop_crate, hop_ref in hops:
                        result.refs.setdefault(hop_crate, {}).setdefault(source, set()).add("::".join(hop_ref))
                        source, referencer = hop_crate, source  # referencer：最后一跳的引用方
                    if final is None:
                        continue
                    for module in new_roots:
                        if _is_cut(module, tuple(tuple(c.split("::")) for c in entries.get(final, ((), ()))[1])):
                            result.cross_cuts.add((final, module, referencer, root_name))
                            continue
                        roots_seen.setdefault(final, set()).add(module)
                        queue.append(final)
            result.crates[name] = replace(
                current,
                externs_used=sorted(set(current.externs_used) | extra),
                externs_unused=sorted(set(current.externs_unused) - extra),
                extern_names=sorted(set(current.extern_names) | set(root_names)),
            )
        if not grew:
            break
    # 随测试带走的上游测试里，引用到闭包之外工作区 crate 的也带不过来
    inside = set(result.crates)
    for name, crate_closure in list(result.crates.items()):
        if not crate_closure.test_files:
            continue
        crate = packages[name]
        modules = discover(crate)
        kept = {() if module == ROOT_PSEUDO else tuple(module.split("::")) for module in crate_closure.kept_modules}
        carried = carried_tests(modules, kept, reaches_outside(crate, modules, ws, packages, root_deps, inside))
        test_files = _test_files(crate, carried, modules)
        if test_files != crate_closure.test_files:
            result.crates[name] = replace(crate_closure, test_files=test_files)
    return result


def _parse_assignment(value: str) -> tuple[str, list[str]]:
    name, sep, rest = value.partition("=")
    if not sep or not name.strip():
        raise argparse.ArgumentTypeError(f"要写成 包名=模块,… 的形式: {value}")
    return name.strip(), [part.strip() for part in rest.split(",") if part.strip()]


def _write_json(path: str, data: dict[str, object]) -> None:
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Rust crate 内的模块依赖闭包与截断")
    parser.add_argument("--crate", help="单 crate 模式：crate 根目录（含 Cargo.toml 与 src/）")
    parser.add_argument("--workspace", help="工作区模式：工作区根目录")
    parser.add_argument("--root", action="append", default=[], help="单 crate 模式的入口模块路径，可重复")
    parser.add_argument("--cut", action="append", default=[], help="单 crate 模式的截断模块路径，可重复")
    parser.add_argument(
        "--entry", action="append", default=[], type=_parse_assignment, help="工作区模式：包名=入口模块,…，可重复"
    )
    parser.add_argument(
        "--wcut", action="append", default=[], type=_parse_assignment, help="工作区模式：包名=截断模块,…，可重复"
    )
    parser.add_argument(
        "--bin",
        action="append",
        default=[],
        type=_parse_assignment,
        help="工作区模式：包名=随它搬走的 [[bin]] 名字,…，可重复",
    )
    parser.add_argument("--json", dest="json_out", help="把完整结果写到这个文件")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """退出码：0 成功；2 用法或环境错（argparse 的用法错它自己会 SystemExit，这里也归到 2）。"""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
        if not args.workspace and not args.crate:
            parser.error("给 --crate（单 crate）或 --workspace（工作区）")
        if args.crate and not args.root:
            parser.error("至少给一个 --root")
        if args.workspace and not args.entry:
            parser.error("工作区模式至少给一个 --entry")
    except SystemExit as exit:
        return exit.code if isinstance(exit.code, int) else 2
    try:
        if args.workspace:
            entry_roots: dict[str, list[str]] = dict(args.entry)
            cut_modules: dict[str, list[str]] = {}
            for name, modules in args.wcut:
                cut_modules.setdefault(name, []).extend(modules)
            carried_bins: dict[str, list[str]] = {}
            for name, targets in args.bin:
                carried_bins.setdefault(name, []).extend(targets)
            names = entry_roots.keys() | cut_modules.keys() | carried_bins.keys()
            result = workspace(
                Path(args.workspace).resolve(),
                {name: (entry_roots.get(name, []), cut_modules.get(name, [])) for name in names},
                carried_bins,
            )
            crates = result.crates
            files = sum(len(c.kept_files) for c in crates.values())
            third_party = result.third_party()
            print(
                f"derive-exec-closure: 工作区闭包 {len(crates)} 个 crate，保留 {files} 个文件，"
                f"第三方依赖直接引用 {len(third_party)} 个，跨 crate 截断边 {len(result.cross_cuts)} 处"
            )
            for name, closure in sorted(crates.items(), key=lambda kv: -len(kv[1].kept_files)):
                print(f"  {name:36s} {len(closure.kept_files):4d} 个文件")
            if args.json_out:
                _write_json(args.json_out, result.to_dict())
            return 0
        closure = compute(Path(args.crate).resolve(), args.root, args.cut)
    except (ClosureError, OSError, tomllib.TOMLDecodeError) as error:
        print(f"derive-exec-closure: {error}", file=sys.stderr)
        return 2
    print(
        f"derive-exec-closure: 保留 {len(closure.kept_files)} 个文件，"
        f"裁掉 {len(closure.pruned)} 个模块，截断 {len(closure.cut_edges)} 处"
    )
    if args.json_out:
        _write_json(args.json_out, closure.to_dict())
    return 0


if __name__ == "__main__":
    sys.exit(main())
