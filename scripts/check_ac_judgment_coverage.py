# @feature: FP-DOCS 文档体系
"""D17 check_ac_judgment_coverage：AC 判断点覆盖 + 测试质量机械判据闸。

执法面（docs/req/ 与 docs/PROJECT/ 下 type=feature 文档主文件的每行
执行者=代码 的判定条件）：行覆盖 100% 不等于 AC 被验过——测试只跑
happy path、断言弱、边界没碰，照样假绿。本闸把「覆盖度到判定条件粒度」
的机械可判部分落为门禁；判不了的部分（断言语义是否验契约本体、mock 泛化
形态、测试名与 AC 标题的真语义对应）如实留给模型/人类，不硬写成代码判据。

## 判断点 → 测试绑定（四形态任一命中即对上）

| 形态 | 判定 |
|---|---|
| 函数绑定 | ``path::func`` 的 func 在载体文件内可解析 |
| 标记绑定 | 载体文件内出现 ``@ac: AC-n``（n = 本行所属 AC 编号） |
| 名称绑定 | 载体为测试形态文件且函数名含 ``AC<n>`` / ``AC_<n>`` token（仅 Python ``def`` 形态；ts/tsx/rs 测试文件不走此形态，由函数绑定/标记绑定承接） |
| gate 载体 | 载体是 run_gates.py 引用的执法脚本（gate 本身即验证载体） |

全不中 → ``uncovered_judgment``（warn 棘轮）。载体路径不存在 →
``uncovered_judgment``（文件级缺位与 carrier-exists 的 block 分工：本闸
管「对没对上」，存在性执法真值在 [[scripts/check_carrier_exists.py]]）；
载体是路径但非测试形态（test_*/tests//.test.）且非 gate 脚本 →
``carrier_not_test``。

## 测试质量四维（绑定文件上机械判定，全 warn 棘轮）

| kind | 判定 |
|---|---|
| no_assert | 绑定文件全文无断言证据（assert / pytest.raises / expect( / assert_eq!） |
| boundary_untested | 契约含边界关键词（超时/边界/空/零/负/非法/越界/deny/拒绝/过期）而绑定文件无任一证据词（any-match 保守口径压假阳） |
| parametrize_missing | 契约写明参数化/多组输入而绑定文件无 parametrize/@ParameterizedTest/test.each/forEach 证据 |
| mocks_own_target | 绑定文件内 patch/spyOn 目标字符串尾段恰为绑定函数名（mock 掉被测逻辑本体） |

跳过面（不判）：``⏳待建`` 载体、散文形态载体、执行者 ∈ {模型,人类} 的行。

CLI 契约（FP-DOCS AC-9）：无参门禁（绿 0 / 红 1 / 环境错 2）、--json、
--init-baseline、--staged。零 AgentOS 依赖（标准库 + git）。

两档执法面：提交通道判暂存面（git index = 本次提交后将被存在的文件集，
棘轮计数只含已跟踪文档）——别人的未跟踪草稿、未暂存改动不进判定；
全树档（CI / 手动）判磁盘。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

BASELINE_FILE = ".github/ac-judgment-coverage-baseline.txt"
KEYS_BY_KIND = {
    "uncovered_judgment": "uncovered_judgments",
    "carrier_not_test": "carrier_not_tests",
    "no_assert": "no_asserts",
    "boundary_untested": "boundary_untesteds",
    "parametrize_missing": "parametrize_missings",
    "mocks_own_target": "mocks_own_targets",
}
FEATURE_ROOTS = ("docs/req/", "docs/PROJECT/")
_TEST_FILE_RE = re.compile(r"(?:^|/)(?:test_[^/]*\.py$|[^/]*_test\.py$|tests/)")
# 前端测试文件：默认不按测试形态计数（存量无标记 TS 载体保持基线），
# 显式带 @ac 标记才放行——标记即绑定，避免“路径像测试但没对上 AC”的假绑定。
_FRONTEND_TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:__tests__/|[^/]*\.(?:test|spec)\.(?:ts|tsx|js|jsx)$)"
)
_BOUNDARY_WORDS = ("超时", "边界", "空", "零", "负", "非法", "越界", "deny", "拒绝", "过期")
_PARAM_WORDS = ("参数化", "多组", "多输入", "多 case", "参数组合")
_PARAM_EVIDENCE_RE = re.compile(r"parametrize|@ParameterizedTest|test\.each|forEach|pytest_generate_tests")
_ASSERT_EVIDENCE_RE = re.compile(r"\bassert\b|pytest\.raises|self\.assert|expect\(|assert_eq!")
_MOCK_TARGET_RE = re.compile(r"""(?:patch|spyOn|patch\.object|spyOnProperty)\s*\(\s*['\"](?P<target>[^'\"]+)['\"]""")
_AC_TOKEN_RE = re.compile(r"@ac:\s*AC-(\d+)")
_NAME_TOKEN_RE = re.compile(r"AC[_-]?(\d+)")


def _read(root: Path, rel: str) -> str | None:
    """载体文件内容，取当前执法面（暂存面读暂存 blob）；不可读返回 None。"""
    try:
        return jg.read_doc(root, rel)
    except (OSError, RuntimeError):
        return None


def _is_gate_script(root: Path, seg_path: str) -> bool:
    return seg_path.replace("\\", "/").split("/")[-1] in jg.gate_script_paths(root)


def _is_test_file(seg_path: str) -> bool:
    return bool(_TEST_FILE_RE.search(seg_path.replace("\\", "/")))


def _is_frontend_test_file(seg_path: str) -> bool:
    return bool(_FRONTEND_TEST_FILE_RE.search(seg_path.replace("\\", "/")))


def _name_binds_ac(func: str, ac_no: str) -> bool:
    """测试名 token 绑定：函数名含该 AC 编号 token（AC1/AC_1/AC-1）。"""
    return any(m.group(1) == ac_no for m in _NAME_TOKEN_RE.finditer(func))


def _file_binds_ac(text: str, ac_no: str) -> bool:
    """标记绑定：文件内 ``@ac: AC-n`` 指向本行所属 AC。"""
    return any(m.group(1) == ac_no for m in _AC_TOKEN_RE.finditer(text))


def _bind_func(root: Path, seg_path: str, func: str, ac_no: str) -> str | None:
    """解析绑定函数名：显式 func > 名称 token > 标记文件（绑定面 = 全文件）。
    无绑定返回 None（uncovered 由调用方记）。"""
    text = _read(root, seg_path)
    if text is None:
        return None
    if func and jg.func_exists(root, seg_path, func):
        return func
    if _file_binds_ac(text, ac_no):
        return ""  # 标记绑定：质量检查作用域 = 全文件
    if _is_test_file(seg_path):
        for m in re.finditer(r"(?:async\s+)?def\s+(\w+)\s*\(", text):
            if _name_binds_ac(m.group(1), ac_no):
                return m.group(1)
    return None


def _quality_checks(root: Path, seg_path: str, func: str, contract: str, violations: list[jg.Violation], loc: str) -> None:
    """绑定文件上的四维质量机械判据（全 warn 棘轮，逐维独立记）。"""
    text = _read(root, seg_path)
    if text is None:
        return
    scope = text if not func else _func_block(text, func) or text
    if not _ASSERT_EVIDENCE_RE.search(scope):
        violations.append(jg.Violation(path=loc, kind="no_assert", severity="warn",
                                       message="绑定测试无断言证据（只跑不验）"))
    if any(w in contract for w in _BOUNDARY_WORDS) and not any(w in scope for w in _BOUNDARY_WORDS):
        violations.append(jg.Violation(path=loc, kind="boundary_untested", severity="warn",
                                       message=f"契约写明边界（{contract}）而测试无边界证据"))
    if any(w in contract for w in _PARAM_WORDS) and not _PARAM_EVIDENCE_RE.search(scope):
        violations.append(jg.Violation(path=loc, kind="parametrize_missing", severity="warn",
                                       message=f"契约写明参数化/多组输入而测试无参数化证据（{contract}）"))
    for m in _MOCK_TARGET_RE.finditer(scope):
        tail = m.group("target").rsplit(".", 1)[-1].rsplit(":", 1)[-1]
        if func and tail == func:
            violations.append(jg.Violation(path=loc, kind="mocks_own_target", severity="warn",
                                           message=f"mock 目标 {m.group('target')} 恰为被测函数 {func}（mock 掉被测逻辑本体）"))
            break


def _func_block(text: str, func: str) -> str | None:
    """粗粒度函数块提取（装饰器/注释行 + def 行起，到下一个顶层 def/class 止），
    供作用域收窄。向上吞并装饰器：@pytest.mark.parametrize 等证据在 def 行
    上方，从 def 切会漏掉参数化证据。下一函数搜索从 def 行结束（m.end()）
    之后起找——从块起点起找会先命中当前函数自身的 ``\\ndef`` 行导致块被
    自截断为只剩装饰器/注释行（D1，2026-12-10 功能验证实证）。"""
    pattern = re.compile(rf"(?:async\s+)?def\s+{re.escape(func)}\s*\(")
    m = pattern.search(text)
    if not m:
        return None
    # 向上吞并紧邻的装饰器/注释行（空行断开即止——跨空行的装饰器不属本函数）
    start = m.start()
    lines = text[:start].split("\n")
    i = len(lines) - 1
    while i > 0 and lines[i - 1].lstrip().startswith(("@", "#")):
        i -= 1
    start = len("\n".join(lines[:i]))
    body = text[m.end():]
    nxt = re.search(r"\n(?:async\s+)?def\s+\w+\s*\(|\nclass\s+\w+", body)
    end = m.end() + nxt.start() + 1 if nxt else len(text)
    return text[start:end]


def _check_entry(root: Path, rel: str, entry: jg.ACEntry, prev_path: str, violations: list[jg.Violation]) -> str:
    """逐判定条件行检查；返回更新后的 prev_path（::func 继承上一行路径）。"""
    ac_no = entry.ac_id.removeprefix("AC-")
    for row in entry.rows:
        if row.executor != "代码":
            continue
        for seg in jg.carrier_segments(row.carrier):
            parsed = jg.resolve_segment(seg, prev_path)
            if parsed is None:
                continue
            seg_path, func = parsed
            prev_path = seg_path
            if not seg_path or jg.is_pending(seg_path):
                continue
            if not jg.path_exists(root, seg_path):
                violations.append(jg.Violation(path=rel, line=entry.line_no, kind="uncovered_judgment",
                                               severity="warn",
                                               message=f"{entry.ac_id} 载体文件不存在: {seg_path}"))
                continue
            if _is_gate_script(root, seg_path):
                continue  # gate 载体：gate 本身即验证载体，无测试绑定语义
            if not _is_test_file(seg_path):
                text = _read(root, seg_path)
                if not (
                    _is_frontend_test_file(seg_path)
                    and text is not None
                    and _file_binds_ac(text, ac_no)
                ):
                    violations.append(jg.Violation(path=rel, line=entry.line_no, kind="carrier_not_test",
                                                   severity="warn",
                                                   message=f"{entry.ac_id} 载体非测试形态且非执法脚本: {seg_path}"))
                    continue  # 质量判据只对测试面有意义，非测试载体不再做绑定/质量判定
            bound = _bind_func(root, seg_path, func, ac_no)
            if bound is None:
                violations.append(jg.Violation(path=rel, line=entry.line_no, kind="uncovered_judgment",
                                               severity="warn",
                                               message=f"{entry.ac_id} 判断点未对上测试: {seg_path}::{func or '（无 func）'}（无函数/标记/名称绑定）"))
                continue
            _quality_checks(root, seg_path, bound, row.contract, violations, loc=rel)
    return prev_path


def scan(root: Path) -> jg.ScanResult:
    """扫描功能点主文件（同 check_carrier_exists 口径）的代码执行者判定条件行。"""
    result = jg.ScanResult(checker="ac-judgment-coverage")
    for rel in sorted(
        f
        for f in jg.doc_md_files(root)
        if f.startswith(FEATURE_ROOTS)
        and (jg.parse_frontmatter(jg.read_doc(root, f)) or {}).get("type") == "feature"
        and Path(f).stem == Path(f).parent.name
    ):
        entries = jg.parse_ac_entries(jg.read_doc(root, rel))
        result.scanned += len(entries)
        prev_path = ""
        for entry in entries:
            prev_path = _check_entry(root, rel, entry, prev_path, result.violations)
    return result


def print_baseline(root: Path) -> None:
    result = scan(root)
    for kind, key in KEYS_BY_KIND.items():
        print(f"{key}: {sum(1 for v in result.violations if v.kind == kind)}")


def run_gate(root: Path, *, json_flag: bool = False) -> int:
    result = scan(root)
    return jg.gate_exit(result, baseline_file=BASELINE_FILE, keys_by_kind=KEYS_BY_KIND, root=root, json_flag=json_flag)


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="AC 判断点覆盖 + 测试质量闸（FP-JUDGMENT 测试纪律机械面）")
    jg.add_standard_args(parser)
    ns = parser.parse_args(argv)
    jg.apply_staged_flag(ns)
    root = root if root is not None else jg.ROOT
    try:
        if ns.init_baseline:
            print_baseline(root)
            return 0
        return run_gate(root, json_flag=ns.json)
    except RuntimeError as exc:
        return jg.env_error("ac-judgment-coverage", exc)


if __name__ == "__main__":
    sys.exit(main())
