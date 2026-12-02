#!/usr/bin/env python3
"""无意义回退链机械闸（no-fallback-chain，种子 CI 首例）。

规则真值（单源）：docs/working/统一判断与验证体系_设计草案_20261201.md §3.5。
纪律依据：编码纪律「兼容性一刀切——内部代码直接改不留兼容层；仅外部依赖渐进降级」。

判定口径（§3.5 verdict，二元 or / || 表达式）：
- 操作数为数据路径（属性访问/下标）者 ≥2 且根域不同 → 违规
  （新数据永远命中第一分支，后续分支是死代码；掩盖数据契约不唯一的真问题）
- 操作数含字面量/常量（8080、-1、'x'、`tpl`、[]、{}）→ 放行（默认值不是回退）
- 操作数涉及外部域（os.environ / process.env / import.meta.env / http / client /
  resp / request）→ 放行（外部依赖降级是规则允许的）

覆盖面：
- 声明面：plugins/**/plugin.json（render/bindings/chat_card 等字符串表达式，按 || 切分）
- Python 代码面：ast.BoolOp(op=Or) 精确分析（含多行链、下标链、最内层语句首行锚定）
- TS/TSX 与 Rust 代码面：行级链提取近似法（多行链/三目混排不识别，演进路径 = ESLint
  自定义规则 / dylint）

豁免标记（写在代码注释里，就近可见；不进棘轮）：
    v = resp.data or {}  # no-fallback-exempt: 外部响应防御，非内部数据回退
- 必须带理由文本；空理由 / 缺冒号 = 标记语法错误，fail-closed 报错（exit 2）
- 绑定所在行：豁免写在违规报告行（语句首行）的注释段上才生效
- 声明面（JSON 无注释载体）无豁免通道，命中即须改单源

基线：.github/check_fallback_chain_baseline.txt 棘轮只减不增；基线外新增 → exit 1；
基线键必须为仓库相对 posix 路径，绝对路径键拒判（exit 2）。

用法：
    python scripts/check_fallback_chain.py           # 门禁判定
    python scripts/check_fallback_chain.py --init    # 以当前实测重建基线（单独 commit 留归因）
"""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE_PATH = ROOT / ".github" / "check_fallback_chain_baseline.txt"

# ── 判定口径（§3.5 verdict 单源实现） ─────────────────────────────────

# 外部域关键词（子串匹配，保守方向=少误报；漏网由审查兜底）
EXTERNAL_KEYWORDS = (
    "os.environ",
    "process.env",
    "import.meta.env",
    "http",
    "client",
    "resp",
    "request",
)

# 字面量/常量（整词锚定）：引号串、模板字面量、正负数字、容器字面量、语言常量
LITERAL_RE = re.compile(
    r"""^(?:'[^']*'|"[^"]*"|`[^`]*`|-?\d[\d_.]*|\[[^\]]*\]|\{[^}]*\}|\(\)|None|null|true|false|True|False|undefined|NaN)$"""
)

# 数据路径：标识符链，至少一个属性访问（.）或下标（[...]）
DATA_PATH_RE = re.compile(r"^[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*|\[[^\]]+\])+$")

# 豁免标记：no-fallback-exempt: <理由>（理由必填，非空）
MARKER_RE = re.compile(r"no-fallback-exempt\s*:?\s*(.*)")

# 根域：操作数首段标识符
ROOT_RE = re.compile(r"^[A-Za-z_$][\w$]*")


def is_data_path(token: str) -> bool:
    """操作数是否为数据路径（含属性访问或下标的标识符链）。"""
    return bool(DATA_PATH_RE.match(token.strip()))


def root_domain(token: str) -> str:
    """数据路径的根域（首段标识符），非路径返回原文。"""
    m = ROOT_RE.match(token.strip())
    return m.group(0) if m else token.strip()


def is_literal(token: str) -> bool:
    """操作数是否为字面量/常量（默认值兜底，不是回退）。"""
    return bool(LITERAL_RE.match(token.strip()))


def is_external(token: str) -> bool:
    """操作数是否涉及外部域（外部依赖降级是规则允许的）。"""
    t = token.strip()
    return any(k in t for k in EXTERNAL_KEYWORDS)


def is_violation(operands: list[str]) -> bool:
    """判定一组二元 or/|| 操作数是否构成跨数据域多源回退链。

    - 含字面量 → 整链放行（默认值不是回退）
    - 涉及外部域 → 整链放行（外部依赖降级合法）
    - 数据路径操作数 ≥2 且根域不同 → 违规；同根域（同域内取舍）放行
    """
    if any(is_literal(o) for o in operands):
        return False
    if any(is_external(o) for o in operands):
        return False
    data_paths = [o for o in operands if is_data_path(o)]
    if len(data_paths) < 2:
        return False
    return len({root_domain(o) for o in data_paths}) >= 2


def is_violation_typed(kinds: list[tuple[str, str]]) -> bool:
    """Python AST 类型化操作数判定：直接消费 (kind, text)，消除 AST/正则口径分裂。"""
    if any(kind == "literal" for kind, _ in kinds):
        return False
    if any(is_external(text) for _, text in kinds):
        return False
    data_texts = [text for kind, text in kinds if kind == "data"]
    if len(data_texts) < 2:
        return False
    return len({root_domain(t) for t in data_texts}) >= 2


# ── 行级链提取（TS/Rust/声明面近似法） ────────────────────────────────

# 标识符链（属性访问或下标），用于首段段尾与后续段段首提取
_TAIL_LITERAL_RE = re.compile(
    r"""(?:'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`|-?\d[\d_.]*|\[[^\]]*\]|\{[^}]*\}|\b(?:None|null|true|false|True|False|undefined|NaN)\b)\s*$"""
)
_TAIL_PATH_RE = re.compile(r"([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*|\[[^\]]*\])*)\s*$")
_HEAD_LITERAL_RE = re.compile(
    r"""^(?:'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`|-?\d[\d_.]*|\[[^\]]*\]|\{[^}]*\}|(?:None|null|true|false|True|False|undefined|NaN)(?![\w$]))"""
)
_HEAD_PATH_RE = re.compile(r"^([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*|\[[^\]]*\])*)")


def _split_code_and_comment(line: str) -> tuple[str, str]:
    """按单/双/反引号状态机剥离行尾 ``//`` 注释，保留引号内 ``//``（如 URL）。"""
    quote: str | None = None
    escaped = False
    n = len(line)
    i = 0
    while i < n:
        ch = line[i]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            continue
        if ch == "/" and i + 1 < n and line[i + 1] == "/":
            return line[:i], line[i + 2 :]
        i += 1
    return line, ""


def _split_pipes_outside_quotes(code: str) -> list[str] | None:
    """在单/双/反引号之外按 ``||`` 切分；无引号外 ``||`` 返回 None。"""
    parts: list[str] = []
    start = 0
    quote: str | None = None
    escaped = False
    n = len(code)
    i = 0
    while i < n:
        ch = code[i]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            continue
        if ch == "|" and i + 1 < n and code[i + 1] == "|":
            parts.append(code[start:i])
            i += 2
            start = i
            continue
        i += 1
    if not parts:
        return None
    parts.append(code[start:])
    return parts


def _strip_outer_call_or_parens_tail(s: str) -> tuple[str, bool]:
    """检查以 ``)`` 结尾的段尾是函数调用还是括号表达式。

    返回 ``(处理后串, 是否为调用)``：调用返回 ``("", True)``（调用是计算非数据路径）；
    纯括号表达式剥去最外层括号继续提取内部尾操作数。
    """
    depth = 0
    quote: str | None = None
    i = len(s) - 1
    while i >= 0:
        ch = s[i]
        if quote is not None:
            if ch == quote and (i == 0 or s[i - 1] != "\\"):
                quote = None
            i -= 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        elif ch == ")":
            depth += 1
        elif ch == "(":
            depth -= 1
            if depth == 0:
                prefix = s[:i].rstrip()
                if prefix and (prefix[-1].isalnum() or prefix[-1] in "_$]"):
                    return "", True
                return s[i + 1 : -1].strip(), False
        i -= 1
    return s, False


_CMP_OR_AND_BEFORE_RE = re.compile(r"(?:===|!==|==|!=|<=|>=|<|>|&&)\s*$")
_CMP_OR_AND_AFTER_RE = re.compile(r"^\s*(?:===|!==|==|!=|<=|>=|<|>|&&)")


def _extract_left_operand(segment: str) -> str:
    """提取 ``||`` 左侧段尾的操作数（与 ``||`` 紧邻；比较/合取表达式归布尔守卫）。"""
    s = segment.strip()
    while s.endswith(")"):
        inner, is_call = _strip_outer_call_or_parens_tail(s)
        if is_call:
            return "<call>"
        if inner == s:
            break
        s = inner
    if not s:
        return ""
    m_lit = _TAIL_LITERAL_RE.search(s)
    if m_lit:
        before = s[: m_lit.start()]
        if _CMP_OR_AND_BEFORE_RE.search(before):
            return "<bool>"
        return m_lit.group(0).strip()
    m_path = _TAIL_PATH_RE.search(s)
    if m_path:
        before = s[: m_path.start()]
        if _CMP_OR_AND_BEFORE_RE.search(before):
            return "<bool>"
        return m_path.group(1)
    return s


def _extract_right_operand(segment: str) -> str:
    """提取 ``||`` 右侧段首的操作数（遇 ``as``/标点即止；比较/合取归布尔守卫）。"""
    s = segment.lstrip()
    while s and s[0] in ("(", "!"):
        s = s[1:].lstrip()
    if not s:
        return ""
    m_lit = _HEAD_LITERAL_RE.match(s)
    if m_lit:
        after = s[m_lit.end() :]
        if _CMP_OR_AND_AFTER_RE.match(after):
            return "<bool>"
        return m_lit.group(0).strip()
    m_path = _HEAD_PATH_RE.match(s)
    if m_path:
        rest = s[m_path.end() :]
        if _CMP_OR_AND_AFTER_RE.match(rest):
            return "<bool>"
        if rest.lstrip().startswith("("):
            return "<call>"
        return m_path.group(1)
    return s


def split_chain(line: str) -> list[str] | None:
    """行内含引号外 ``||`` 链时返回清洗后的操作数列表；无链返回 None。"""
    segments = _split_pipes_outside_quotes(line)
    if segments is None:
        return None
    out: list[str] = []
    for idx, seg in enumerate(segments):
        if not seg.strip():
            continue
        out.append(_extract_left_operand(seg) if idx == 0 else _extract_right_operand(seg))
    return out


@dataclass
class Finding:
    """一处回退链命中。"""

    file: str
    line: int
    expr: str
    roots: list[str] = field(default_factory=list)


def _has_reasoned_marker(comment_text: str) -> bool:
    """注释文本是否带有效豁免标记（有冒号且理由非空）。"""
    m = MARKER_RE.search(comment_text)
    if not m:
        return False
    return ":" in m.group(0) and bool(m.group(1).strip())


def _python_comment_map(source: str) -> dict[int, str]:
    """用 tokenize 提取 Python 源码每行注释文本（排除字符串字面量）。"""
    comments: dict[int, str] = {}
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            line_no = tok.start[0]
            comments[line_no] = tok.string
    return comments


def marker_errors(text: str, *, mode: str = "line") -> list[int]:
    """豁免标记语法错误行号集合（1-based，只扫注释段）：空理由 / 缺冒号，fail-closed。"""
    errors: list[int] = []
    if mode == "py":
        try:
            comment_map = _python_comment_map(text)
        except (tokenize.TokenError, IndentationError):
            return errors
        for line_no, comment in sorted(comment_map.items()):
            if MARKER_RE.search(comment) and not _has_reasoned_marker(comment):
                errors.append(line_no)
        return errors

    for line_no, line in enumerate(text.splitlines(), 1):
        st = line.strip()
        if st.startswith("#"):
            comment = st[1:]
        else:
            _, comment = _split_code_and_comment(line)
        if comment and MARKER_RE.search(comment) and not _has_reasoned_marker(comment):
            errors.append(line_no)
    return errors


def _strip_json_string_wrapper(raw_value: str) -> str:
    """声明面行扫描时剥离 JSON 键值壳，只留含 ``||`` 的字符串字面量本体。"""
    # 若该行是 JSON 键值对如 `"diffOldSource": "args.x || result.y",`，
    # 直接在引号内找含 || 的字符串本体，避免键名与外层引号干扰切分。
    for m in re.finditer(r'"((?:\\.|[^"\\])*)"', raw_value):
        if "||" in m.group(1):
            return m.group(1)
    return raw_value


def scan_line_text(
    text: str,
    filename: str,
    allow_exempt: bool = True,
    *,
    is_json_decl: bool = False,
) -> list[Finding]:
    """行级链扫描（TS/TSX/Rust/声明面通用近似法）。

    跳过整行注释与已豁免行；豁免绑定所在行注释段。声明面传 allow_exempt=False：
    JSON 无注释载体，豁免通道不存在，标记串不产生豁免。
    """
    findings: list[Finding] = []
    for line_no, line in enumerate(text.splitlines(), 1):
        st = line.strip()
        if st.startswith("#") or st.startswith("//") or st.startswith("*"):
            continue
        if is_json_decl:
            code, comment = _strip_json_string_wrapper(line), ""
        else:
            code, comment = _split_code_and_comment(line)
        if allow_exempt and comment and MARKER_RE.search(comment):
            if _has_reasoned_marker(comment):
                continue
            continue
        operands = split_chain(code)
        if operands and is_violation(operands):
            roots = sorted({root_domain(o) for o in operands if is_data_path(o)})
            findings.append(Finding(file=filename, line=line_no, expr=st[:120], roots=roots))
    return findings


def scan_declaration_value(text: str) -> list[Finding]:
    """声明面字符串表达式扫描（plugin.json 等，按 || 切分判定）。

    声明面无豁免通道（JSON 无注释载体），标记串不豁免。
    """
    return scan_line_text(text, "declaration", allow_exempt=False)


def scan_ts_text(text: str, filename: str) -> list[Finding]:
    """TS/TSX 面扫描：行级链提取近似法（多行链/三目混排不识别，局限见模块 docstring）。"""
    return scan_line_text(text, filename)


def scan_rust_text(text: str, filename: str) -> list[Finding]:
    """Rust 面扫描：行级链提取近似法（演进路径 = dylint，局限见模块 docstring）。"""
    return scan_line_text(text, filename)


# ── Python 面：AST 精确分析 ──────────────────────────────────────────


def _py_operand_kind(node: ast.expr) -> tuple[str, str]:
    """Python 操作数分类 → (类别, 文本)。类别：literal/data/bare。

    文本供外部域关键词匹配与根域提取。
    """
    if isinstance(node, ast.Constant):
        return "literal", ast.unparse(node)
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, (ast.USub, ast.UAdd))
        and isinstance(node.operand, ast.Constant)
    ):
        return "literal", ast.unparse(node)
    if isinstance(node, (ast.List, ast.Dict, ast.Tuple, ast.Set, ast.JoinedStr)):
        return "literal", ast.unparse(node)
    if isinstance(node, (ast.Attribute, ast.Subscript)):
        return "data", ast.unparse(node)
    if isinstance(node, ast.Call):
        return "bare", ast.unparse(node)
    if isinstance(node, ast.NamedExpr):
        return _py_operand_kind(node.value)
    return "bare", ast.unparse(node)


def _py_stmt_line(node: ast.BoolOp, tree: ast.AST) -> int:
    """违规报告行 = 直接所属最内层语句首行（多行链锚定到语句起点，不爬升至外层 class/def）。"""
    best_line = node.lineno
    best_span: int | None = None
    for n in ast.walk(tree):
        if not (isinstance(n, ast.stmt) and n.end_lineno is not None):
            continue
        if not (n.lineno <= node.lineno <= n.end_lineno):
            continue
        span = n.end_lineno - n.lineno
        if best_span is None or span < best_span or (span == best_span and n.lineno > best_line):
            best_span = span
            best_line = n.lineno
    return best_line


def scan_python_source(
    source: str,
    filename: str,
    *,
    scan_errors: list[str] | None = None,
) -> list[Finding]:
    """Python 源码扫描：ast.BoolOp(op=Or) 跨数据域判定（AST 精确）。"""
    try:
        tree = ast.parse(source)
        comment_map = _python_comment_map(source)
    except (SyntaxError, tokenize.TokenError, IndentationError) as exc:
        if scan_errors is not None:
            scan_errors.append(f"{filename}: Python 解析失败 ({type(exc).__name__}: {exc})")
        else:
            raise
        return []
    findings: list[Finding] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or)):
            continue
        kinds = [_py_operand_kind(v) for v in node.values]
        if not is_violation_typed(kinds):
            continue
        line = _py_stmt_line(node, tree)
        if _has_reasoned_marker(comment_map.get(line, "")):
            continue  # 豁免绑定报告行注释段
        roots = sorted({root_domain(t) for kind, t in kinds if kind == "data"})
        findings.append(Finding(file=filename, line=line, expr=ast.unparse(node)[:120], roots=roots))
    return findings


# ── 树扫描 ───────────────────────────────────────────────────────────

SKIP_DIR_NAMES = {
    "__pycache__", "node_modules", "runtime", "target", ".venv", "venv",
    ".venv-hindsight", ".ai_workspaces", "tests", "__tests__", "dist", "coverage",
}
PY_SUFFIX = ".py"
TS_SUFFIX = (".ts", ".tsx")
RS_SUFFIX = ".rs"
SCAN_SCOPES = ("plugins", "scripts", "frontend/src", "electron", "kernel/crates")


def is_test_file(name: str) -> bool:
    """判断文件名是否属于测试文件（非生产码，树扫描跳过）。"""
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or name.endswith(".test.ts")
        or name.endswith(".test.tsx")
    )


def _dir_in_scope(rel: str) -> bool:
    """目录相对路径是否落在五扫描域或其祖先路径上。"""
    if rel == "":
        return True
    return any(rel == s or rel.startswith(s + "/") or s.startswith(rel + "/") for s in SCAN_SCOPES)


def _iter_candidate_files(
    root: Path,
    scan_errors: list[str] | None = None,
) -> Iterator[tuple[Path, str]]:
    """按五扫描域剪枝遍历，产出 (Path, 仓库相对 posix 路径) 候选生产码文件。

    测试文件与 tests/ 目录不属生产码，跳过；目录级范围剪枝（只下钻 plugins /
    scripts / frontend/src / electron / kernel/crates 及其祖先）防无关目录进入遍历。
    """
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            entries = list(cur.iterdir())
        except OSError as exc:
            if scan_errors is not None:
                scan_errors.append(f"{cur}: 目录读取失败 ({exc})")
            continue
        for p in entries:
            rel = str(p.relative_to(root)).replace("\\", "/")
            if p.is_dir():
                if p.name not in SKIP_DIR_NAMES and _dir_in_scope(rel):
                    stack.append(p)
                continue
            if not is_test_file(p.name):
                yield p, rel


def _file_mode(p: Path, rel: str) -> str | None:
    """文件 → 扫描模式（decl/py/line）；不在扫描面的返回 None。"""
    if p.name == "plugin.json" and rel.startswith("plugins/"):
        return "decl"
    if p.suffix == PY_SUFFIX and rel.startswith(("plugins/", "scripts/")):
        return "py"
    if p.suffix in TS_SUFFIX and rel.startswith(("frontend/src/", "electron/")):
        return "line"
    if p.suffix == RS_SUFFIX and rel.startswith("kernel/crates/"):
        return "line"
    return None


def scan_repo(
    root: Path,
) -> tuple[dict[str, list[Finding]], list[tuple[str, int]], list[str]]:
    """单遍 IO 全仓扫描 → (findings, 豁免标记语法错误, 读取/解析错误)。

    豁免标记语法检查只对代码文件（py/ts/tsx/rs）——声明面（JSON）无豁免通道，
    标记串在那里没有语义，不参与语法报错。
    """
    found: dict[str, list[Finding]] = {}
    marker_errs: list[tuple[str, int]] = []
    scan_errors: list[str] = []
    for p, rel in _iter_candidate_files(root, scan_errors):
        mode = _file_mode(p, rel)
        if mode is None:
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            scan_errors.append(f"{rel}: 读取失败 ({type(exc).__name__}: {exc})")
            continue
        if mode != "decl":
            for ln in marker_errors(text, mode="py" if mode == "py" else "line"):
                marker_errs.append((rel, ln))
        if mode == "py":
            findings = scan_python_source(text, rel, scan_errors=scan_errors)
        elif mode == "decl":
            findings = scan_line_text(text, rel, allow_exempt=False, is_json_decl=True)
        else:
            findings = scan_line_text(text, rel)
        if findings:
            found[rel] = findings
    return found, marker_errs, scan_errors


def scan_tree(root: Path) -> dict[str, list[Finding]]:
    """扫描全仓生产码：声明面 plugin.json + Python + TS/TSX + Rust。

    返回 仓库相对 posix 路径 → findings。
    """
    return scan_repo(root)[0]


# ── 基线棘轮 ─────────────────────────────────────────────────────────


def diff_baseline(found: dict[str, int], baseline: dict[str, int]) -> tuple[dict[str, int], list[str]]:
    """双向棘轮比对 → (基线外新增 {路径: 处数}, 可收缩路径列表)。

    found 为 路径 → 实测处数 计数字典。
    """
    new = {p: c for p, c in found.items() if baseline.get(p, 0) < c}
    shrink = sorted(p for p, c in baseline.items() if found.get(p, 0) < c)
    return new, shrink


def load_baseline(baseline_path: Path) -> dict[str, int]:
    """加载基线（path: 处数）；非相对路径键或格式错误 fail-closed 拒判。"""
    baseline: dict[str, int] = {}
    if not baseline_path.exists():
        return baseline
    for line_no, raw in enumerate(baseline_path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        path, sep, cnt = line.rpartition(":")
        path = path.strip()
        if not sep or not path:
            raise ValueError(f"基线第 {line_no} 行格式非法（须为 '相对路径: 处数'）：{raw!r}")
        if (len(path) >= 2 and path[1] == ":") or path.startswith("/") or path.startswith("\\"):
            raise ValueError(f"基线含非相对路径键：{path!r}；请以 --init 重建基线")
        baseline[path] = int(cnt.strip())
    return baseline


def init_baseline() -> int:
    """以当前实测重建基线（仓库相对 posix 键；--init 须单独 commit 留归因）。"""
    found, marker_errs, scan_errors = scan_repo(ROOT)
    if scan_errors or marker_errs:
        for err in scan_errors:
            print(f"无意义回退链机械闸[扫描错误]: {err}", file=sys.stderr)
        for rel, ln in marker_errs:
            print(f"无意义回退链机械闸[标记语法错]: {rel}:{ln}", file=sys.stderr)
        return 2
    lines = [
        "# 无意义回退链在途基线（棘轮只减不增）；格式 文件相对路径: 处数",
        "# 口径真值 = docs/working/统一判断与验证体系_设计草案_20261201.md §3.5",
        "# （no-fallback-chain：跨数据域多源回退违规；字面量/外部域放行）；",
        "# 豁免标记写代码注释（no-fallback-exempt: 理由），不进本基线；",
        "# 声明面（JSON 无注释载体）无豁免通道，命中即须改单源。",
        "# 键必须是仓库相对 posix 路径（绝对路径键由检查器 fail-closed 拒判）",
        *sorted(f"{path}: {len(items)}" for path, items in found.items()),
    ]
    BASELINE_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"无意义回退链机械闸：基线已重建（{len(found)} 文件 / {sum(len(v) for v in found.values())} 处）。")
    return 0


def main(root: Path = ROOT, baseline_path: Path = BASELINE_PATH) -> int:
    """执行无意义回退链门禁检查并返回退出码（0 通过 / 1 新增违规 / 2 语法或扫描错误）。"""
    try:
        baseline = load_baseline(baseline_path)
    except ValueError as exc:
        print(f"无意义回退链机械闸：{exc}", file=sys.stderr)
        return 2
    found, all_marker_errors, scan_errors = scan_repo(root)
    if scan_errors:
        print("无意义回退链机械闸：源码读取或解析失败（fail-closed）：", file=sys.stderr)
        for err in scan_errors:
            print(f"  {err}", file=sys.stderr)
        return 2
    if all_marker_errors:
        print(
            "无意义回退链机械闸：豁免标记语法错误（必须写 no-fallback-exempt: <非空理由>）：",
            file=sys.stderr,
        )
        for rel, ln in all_marker_errors:
            print(f"  {rel}:{ln}", file=sys.stderr)
        return 2

    found_counts = {p: len(v) for p, v in found.items()}
    new, shrink = diff_baseline(found_counts, baseline)
    if new:
        print(
            "无意义回退链机械闸：发现基线外新增回退链（内部代码不留兼容层，"
            "外部依赖降级须写豁免标记 no-fallback-exempt: <理由>）："
        )
        for path, cnt in sorted(new.items()):
            print(f"  {path}: 基线 {baseline.get(path, 0)} → 实测 {cnt}")
            for f in found[path]:
                roots_txt = "/".join(f.roots)
                print(f"    {path}:{f.line} 根域[{roots_txt}] {f.expr}")
        print("修复 = 改单源（对齐唯一数据契约）；确属外部降级就地在报告行写豁免标记带理由。")
        return 1

    if shrink:
        print("提示：以下基线条目可收缩（棘轮只减不增）：")
        for path in shrink:
            print(f"  {path}: 基线 {baseline[path]} → 实测 {len(found.get(path, []))}")

    total = sum(len(v) for v in found.values())
    print(
        f"无意义回退链机械闸通过（在途回退链 {total} 处在基线内，"
        f"违规文件 {len(found)} 个）。"
    )
    return 0


if __name__ == "__main__":
    if "--init" in sys.argv:
        sys.exit(init_baseline())
    sys.exit(main())
