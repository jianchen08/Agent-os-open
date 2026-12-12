# @feature: FP-JUDGMENT 统一判断与验证体系 | @vision: V2 全能闭环 | @ci: python-coverage
"""check_single_write_surface 回归（FP-JUDGMENT AC-10「单一写面」载体，P4 建）。

锁定行为：判定结论键位字面量在白名单外源码出现 = bypass_write 违例；
白名单内（写面本体 + 载体测试 + 只读统计面）不报。防拟合：临时 git 仓内
≥2 组区分输入（白名单文件含键位 → 绿 / 旁路文件含键位 → 红 / 无键位 → 绿 /
同文件多行只报一次），性质断言（违规文件级去重）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import check_single_write_surface as sw  # noqa: E402
import judgment_gate as jg  # noqa: E402

KEY = sw.STATE_KEY_LITERAL


@pytest.fixture
def scan_root(tmp_path: Path) -> Path:
    """独立临时 git 仓，跟踪面结构镜像扫描根前缀。"""
    root = jg.init_temp_repo(tmp_path)
    return root


def _tracked_py(root: Path, rel: str, text: str) -> None:
    full = root / rel
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(text, encoding="utf-8")
    jg.commit_all(root, f"add {rel}")


def test_whitelist_files_not_flagged(scan_root: Path) -> None:
    """写面本体/载体测试/只读统计面出现键位 → 不报（白名单命中）。"""
    for rel in sorted(sw.WHITELIST):
        _tracked_py(scan_root, rel, f'KEY = "{KEY}"\n')
    result = sw.scan(scan_root)
    assert result.violations == []


def test_bypass_file_flagged(scan_root: Path) -> None:
    """非白名单源码出现键位 → bypass_write 违例（block）。"""
    _tracked_py(scan_root, "plugins/other/rogue.py", f'state = {{"{KEY}": []}}\n')
    result = sw.scan(scan_root)
    assert len(result.violations) == 1
    v = result.violations[0]
    assert v.kind == "bypass_write"
    assert v.path == "plugins/other/rogue.py"


def test_multiple_occurrences_deduped(scan_root: Path) -> None:
    """同一文件多处出现 → 文件级一报（去重，不刷屏）。"""
    _tracked_py(scan_root, "scripts/rogue2.py", f'a = "{KEY}"\nb = "{KEY}"\n')
    result = sw.scan(scan_root)
    assert len(result.violations) == 1


def test_clean_repo_green(scan_root: Path) -> None:
    """无键位出现 → 零违例（闸不是恒红）。"""
    _tracked_py(scan_root, "scripts/innocent.py", "x = 1\n")
    result = sw.scan(scan_root)
    assert result.violations == []


def test_cli_contract(scan_root: Path) -> None:
    """CLI 契约：门禁绿 0；--init-baseline 打印计数键。"""
    assert sw.main(["--init-baseline"], root=scan_root) == 0
