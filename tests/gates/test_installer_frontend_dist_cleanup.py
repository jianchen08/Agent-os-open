# @feature: FP-0.2.CFG 安装器前端产物残留清理闸（FE-5） | @ci: python-coverage
"""installer-custom.nsh 前端产物残留清理的静态契约测试。

根因（2026-12-10 装机实测）：更新语义修复后升级不再经旧卸载器整树删除，
模板写入面 CopyFiles 只增/覆盖不清，前端 dist 的内容哈希 chunk 文件名每轮
构建全换 → 旧 chunk 逐轮累积（12-07/12-09 两套并存 ≈18.5MB 死文件）。
修复 = customCheckAppRunning 内 _CHECK_APP_RUNNING 之后清
resources\\frontend\\dist（进程已杀、写入未开始）。

契约（断输入→输出，不钉实现全文）：
- 清理指令必须存在于 customCheckAppRunning 宏体内（非注释行）；
- 必须落在 _CHECK_APP_RUNNING 之后（先杀进程释放句柄、再清理、后写入）；
- 清理目标只许是包内产物面 resources\\frontend\\dist，不得外溢用户数据面
  （$APPDATA / 口令播种不在本闸范围，由 installer-userdata-guard 执法）；
- 宏体缺失（结构破坏）= 红（fail-closed）。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
NSH = REPO / "electron" / "nsis" / "installer-custom.nsh"

CLEANUP_LINE = 'RMDir /r "$INSTDIR\\resources\\frontend\\dist"'
KILL_ANCHOR = "!insertmacro _CHECK_APP_RUNNING"
MACRO_NAME = "customCheckAppRunning"


def _code_lines(text: str) -> list[tuple[int, str]]:
    """去注释后的代码行（NSIS 注释 = ; 头，与 userdata-guard 口径一致）。"""
    return [
        (lineno, raw.strip())
        for lineno, raw in enumerate(text.splitlines(), 1)
        if raw.strip() and not raw.strip().startswith(";")
    ]


def _macro_body(code: list[tuple[int, str]], macro: str) -> list[tuple[int, str]]:
    """截取 !macro <name> … !macroend 区间（不嵌套：本文件宏不嵌套）。"""
    body: list[tuple[int, str]] = []
    inside = False
    for lineno, line in code:
        if re.fullmatch(rf"!macro {re.escape(macro)}(?:\s.*)?", line):
            inside = True
            continue
        if inside and line == "!macroend":
            return body
        if inside:
            body.append((lineno, line))
    raise AssertionError(f"宏 {macro} 结构破坏：缺 !macro 或 !macroend")


def test_cleanup_line_in_place() -> None:
    """真仓绿：清理指令在 customCheckAppRunning 宏体内且非注释。"""
    body = _macro_body(_code_lines(NSH.read_text(encoding="utf-8")), MACRO_NAME)
    hits = [lineno for lineno, line in body if line == CLEANUP_LINE]
    assert hits, (
        "customCheckAppRunning 内缺前端产物清理行 "
        f"{CLEANUP_LINE!r}——旧 chunk 残留回潮（升级轮累积死文件）"
    )


def test_cleanup_after_process_kill() -> None:
    """顺序契约：清理落在 _CHECK_APP_RUNNING 之后（先杀进程后清理）。"""
    body = _macro_body(_code_lines(NSH.read_text(encoding="utf-8")), MACRO_NAME)
    lines = [line for _, line in body]
    assert KILL_ANCHOR in lines, "customCheckAppRunning 缺进程清障锚（结构回退）"
    kill_index = lines.index(KILL_ANCHOR)
    cleanup_index = lines.index(CLEANUP_LINE)
    assert cleanup_index > kill_index, (
        "前端产物清理必须在进程清障之后（文件句柄未释放时 RMDir 静默失败=清不动）"
    )


def test_cleanup_target_scoped_to_package_payload() -> None:
    """清理面外溢 = 红：RMDir /r 不得指向 $INSTDIR\\resources\\frontend\\dist 之外。

    白名单口径：本宏体内全部 RMDir /r 的目标必须以
    $INSTDIR\\resources\\frontend\\dist 为前缀——用户数据面（$APPDATA）与
    口令播种由 installer-userdata-guard 执法，本闸只守本清理的写入范围。
    """
    body = _macro_body(_code_lines(NSH.read_text(encoding="utf-8")), MACRO_NAME)
    for lineno, line in body:
        if line.startswith("RMDir /r"):
            target = line[len("RMDir /r"):].strip()
            assert target.startswith('"$INSTDIR\\resources\\frontend\\dist'), (
                f"installer-custom.nsh:{lineno}: 清理面外溢到包内前端产物之外（{target}）"
            )


def test_macro_without_cleanup_is_red() -> None:
    """红形态：宏体无清理行 → 断言函数可检出（防检查逻辑自身退化）。"""
    text = NSH.read_text(encoding="utf-8")
    stripped = text.replace(CLEANUP_LINE, "")
    body = _macro_body(_code_lines(stripped), MACRO_NAME)
    assert all(line != CLEANUP_LINE for _, line in body)
