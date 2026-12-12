# @feature: FP-EMB 记忆向量模型按需化 | @vision: V1 可进化 | @ci: none-local
"""patch_bootstrap 纯逻辑测试：标记探测、幂等跳过、应用器调用与失败降级。

不 import server.py、不启动进程、不碰任何实例；applier 子进程用假 runner 注入。
真实 patch 应用面的副本验证由交付记录单独留痕（不进本测试）。
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins" / "shared" / "hindsight_memory"
_MODULE_PATH = _PLUGIN_DIR / "patch_bootstrap.py"


def _load():
    spec = importlib.util.spec_from_file_location("patch_bootstrap_under_test", _MODULE_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


pb = _load()
pytestmark = pytest.mark.unit


def _make_venv(root: Path, config_text: str, layout: str = "Lib/site-packages") -> Path:
    config = root.joinpath(*layout.split("/"), "hindsight_api", "config.py")
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(config_text, encoding="utf-8")
    return root


def test_marker_detected_only_when_present(tmp_path: Path) -> None:
    applied = _make_venv(tmp_path / "applied", f"{pb.PATCH_MARKER} = 'x'\n")
    pending = _make_venv(tmp_path / "pending", "OTHER = 1\n")
    assert pb.is_patch_applied(str(applied))
    assert not pb.is_patch_applied(str(pending))
    assert not pb.is_patch_applied(str(tmp_path / "missing"))


def test_posix_layout_is_supported(tmp_path: Path) -> None:
    root = _make_venv(tmp_path / "posix", f"{pb.PATCH_MARKER}=1\n", layout="lib/python3.12/site-packages")
    assert pb.is_patch_applied(str(root))


def test_already_applied_skips_runner(tmp_path: Path) -> None:
    root = _make_venv(tmp_path / "venv", f"{pb.PATCH_MARKER}=1\n")
    calls: list[list[str]] = []

    def runner(cmd, **kwargs):  # noqa: ANN001, ANN003
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    ok, detail = pb.ensure_upstream_patch(str(root), "unused.py", runner=runner)
    assert ok
    assert detail == "already applied"
    assert calls == []


def test_pending_invokes_applier_and_reports(tmp_path: Path) -> None:
    root = _make_venv(tmp_path / "venv", "OTHER = 1\n")
    applier = tmp_path / "apply.py"
    applier.write_text("# fake\n", encoding="utf-8")
    calls: list[list[str]] = []

    def runner(cmd, **kwargs):  # noqa: ANN001, ANN003
        calls.append(cmd)
        assert kwargs["check"] is False
        return SimpleNamespace(returncode=0, stdout="mod.py: applied\n", stderr="")

    ok, detail = pb.ensure_upstream_patch(str(root), str(applier), runner=runner)
    assert ok
    assert "applied" in detail
    assert calls == [[sys.executable, str(applier), "--aux-venv-root", str(root)]]


def test_applier_failure_is_reported_not_raised(tmp_path: Path) -> None:
    root = _make_venv(tmp_path / "venv", "OTHER = 1\n")
    applier = tmp_path / "apply.py"
    applier.write_text("# fake\n", encoding="utf-8")

    def runner(cmd, **kwargs):  # noqa: ANN001, ANN003
        return SimpleNamespace(returncode=1, stdout="", stderr="context mismatch\n")

    ok, detail = pb.ensure_upstream_patch(str(root), str(applier), runner=runner)
    assert not ok
    assert "context mismatch" in detail


def test_missing_applier_is_reported_without_runner(tmp_path: Path) -> None:
    root = _make_venv(tmp_path / "venv", "OTHER = 1\n")
    called = False

    def runner(cmd, **kwargs):  # noqa: ANN001, ANN003
        nonlocal called
        called = True
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    ok, detail = pb.ensure_upstream_patch(str(root), str(tmp_path / "nope.py"), runner=runner)
    assert not ok
    assert "缺失" in detail
    assert not called


def test_timeout_is_reported_not_raised(tmp_path: Path) -> None:
    root = _make_venv(tmp_path / "venv", "OTHER = 1\n")
    applier = tmp_path / "apply.py"
    applier.write_text("# fake\n", encoding="utf-8")

    def runner(cmd, **kwargs):  # noqa: ANN001, ANN003
        raise subprocess.TimeoutExpired(cmd="x", timeout=1)

    ok, detail = pb.ensure_upstream_patch(str(root), str(applier), runner=runner)
    assert not ok
    assert "TimeoutExpired" in detail


class _FakeLogger:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.warnings: list[str] = []

    def info(self, fmt: str, *args) -> None:  # noqa: ANN002
        self.infos.append(fmt % args)

    def warning(self, fmt: str, *args) -> None:  # noqa: ANN002
        self.warnings.append(fmt % args)


def test_wrapper_logs_info_when_patch_ready(tmp_path: Path) -> None:
    root = _make_venv(tmp_path / "venv", f"{pb.PATCH_MARKER}=1" + chr(10))
    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    logger = _FakeLogger()
    called = False

    def runner(cmd, **kwargs):  # noqa: ANN001, ANN003
        nonlocal called
        called = True
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    ok = pb.ensure_upstream_patch_for(str(root / "Scripts" / "python.exe"), str(plugin_dir), logger, runner=runner)
    assert ok
    assert logger.infos
    assert "就绪" in logger.infos[-1]
    assert logger.warnings == []
    assert not called


def test_wrapper_logs_warning_when_patch_fails(tmp_path: Path) -> None:
    root = _make_venv(tmp_path / "venv", "OTHER = 1" + chr(10))
    plugin_dir = tmp_path / "plugin"
    applier = plugin_dir / "patches" / "apply_upstream_patch.py"
    applier.parent.mkdir(parents=True)
    applier.write_text("# fake" + chr(10), encoding="utf-8")
    logger = _FakeLogger()

    def runner(cmd, **kwargs):  # noqa: ANN001, ANN003
        return SimpleNamespace(returncode=1, stdout="", stderr="boom" + chr(10))

    ok = pb.ensure_upstream_patch_for(str(root / "Scripts" / "python.exe"), str(plugin_dir), logger, runner=runner)
    assert not ok
    assert logger.warnings
    assert "失败" in logger.warnings[-1]
    assert logger.infos == []
