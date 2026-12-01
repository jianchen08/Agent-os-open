# @feature: FP-0.2.PACK 打包/部署 CI 门 | @ci: python-test
"""check_plugin_uv_lock.py 单测（2026-11-22 装机首启 uv.lock 交付缺口实证）。

行为契约（断输入→输出，不钉实现）：
- 含 pyproject.toml 的目录缺 uv.lock → 违规；带 lock → 绿；
- .venv 别名族（.venv-hindsight 等，venv 内第三方包元数据 pandas 实证）修剪不进面；
- 无 pyproject 的目录（Rust 原生/宿主 venv 合宿型插件）不进 scope；
- WAIVED 豁免集命中 → 不违规；
- 插件根不存在 → fail-closed 违规（无法取证 ≠ 通过）。
判定为纯函数（路径注入），不触网不触 git。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
pytestmark = pytest.mark.unit


def _load():
    spec = importlib.util.spec_from_file_location(
        "check_plugin_uv_lock", SCRIPTS / "check_plugin_uv_lock.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def mod():
    return _load()


def _make_plugin(root: Path, rel: str, *, lock: bool) -> Path:
    plugin_dir = root / rel
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    if lock:
        (plugin_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    return plugin_dir


def test_pyproject_without_lock_is_violation(mod, tmp_path):
    _make_plugin(tmp_path, "shared/demo", lock=False)
    assert mod.find_missing_locks(tmp_path) == ["shared/demo"]


def test_with_lock_all_green(mod, tmp_path):
    _make_plugin(tmp_path, "shared/demo", lock=True)
    _make_plugin(tmp_path, "shared/other", lock=True)
    assert mod.find_missing_locks(tmp_path) == []


def test_venv_alias_dirs_pruned(mod, tmp_path):
    # pandas 实证形态：.venv-hindsight/Lib/site-packages/pandas/pyproject.toml
    venv_pkg = tmp_path / "shared/hindsight" / ".venv-hindsight" / "Lib" / "site-packages" / "pandas"
    venv_pkg.mkdir(parents=True)
    (venv_pkg / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    assert mod.find_missing_locks(tmp_path) == []


def test_dirs_without_pyproject_out_of_scope(mod, tmp_path):
    # Rust 原生插件（Cargo.toml）/纯声明插件：无 pyproject 即不在交付契约面
    native = tmp_path / "shared/tool_core"
    native.mkdir(parents=True)
    (native / "Cargo.toml").write_text("[package]\n", encoding="utf-8")
    assert mod.find_missing_locks(tmp_path) == []


def test_waived_dir_not_violation(mod, tmp_path, monkeypatch):
    _make_plugin(tmp_path, "shared/declared_no_selfheal", lock=False)
    monkeypatch.setattr(mod, "WAIVED", frozenset({"shared/declared_no_selfheal"}))
    assert mod.find_missing_locks(tmp_path) == []


def test_missing_root_fail_closed(mod, tmp_path):
    assert mod.find_missing_locks(tmp_path / "plugins") != []
    assert "fail-closed" in mod.find_missing_locks(tmp_path / "plugins")[0]


def test_main_exit_codes_red_green(mod, tmp_path, monkeypatch, capsys):
    missing_root = tmp_path / "plugins"
    monkeypatch.setattr(
        sys, "argv", ["check_plugin_uv_lock.py", "--plugins-root", str(missing_root)]
    )
    assert mod.main() == 1  # 根不存在 fail-closed
    _make_plugin(missing_root, "shared/demo", lock=True)
    assert mod.main() == 0
    out = capsys.readouterr().out
    assert "全绿" in out
