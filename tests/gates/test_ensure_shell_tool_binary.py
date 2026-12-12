# @feature: FP-EXEC 命令执行面 | @ci: python-coverage
"""ensure_shell_tool_binary 配方回归：构建落位、--check 判定、产物名分平台。

防拟合：构建路径用假 cargo（记录 argv + 写假产物），--check 分别覆盖
产物在场/缺席两种情形。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import ensure_shell_tool_binary as estb  # noqa: E402


def test_cargo_binary_name_matches_platform() -> None:
    expected = "shell_tool.exe" if estb.os.name == "nt" else "shell_tool"
    assert estb.cargo_binary_name() == expected


def test_check_reports_missing_and_present(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    monkeypatch.setattr(estb, "BIN_DIR", bin_dir)
    assert not estb.check()
    bin_dir.mkdir()
    entry = bin_dir / estb.ENTRY_NAME
    entry.write_bytes(b"stub")
    assert estb.check()


def test_build_invokes_cargo_and_lands_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rust_dir = tmp_path / "rust"
    target_dir = rust_dir / "target"
    bin_dir = tmp_path / "bin"
    monkeypatch.setattr(estb, "REPO", tmp_path)
    monkeypatch.setattr(estb, "RUST_DIR", rust_dir)
    monkeypatch.setattr(estb, "TARGET_DIR", target_dir)
    monkeypatch.setattr(estb, "BIN_DIR", bin_dir)
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        assert kwargs["check"] is True
        produced = target_dir / "release" / estb.cargo_binary_name()
        produced.parent.mkdir(parents=True)
        produced.write_bytes(b"binary")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(estb.subprocess, "run", fake_run)
    entry = estb.build()
    assert entry == bin_dir / estb.ENTRY_NAME
    assert entry.read_bytes() == b"binary"
    assert calls and calls[0][:2] == ["cargo", "build"]
    assert "--target-dir" in calls[0]
    if estb.os.name == "nt":
        assert (bin_dir / estb.cargo_binary_name()).read_bytes() == b"binary"


def test_build_fails_when_cargo_did_not_produce_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(estb, "REPO", tmp_path)
    monkeypatch.setattr(estb, "RUST_DIR", tmp_path / "rust")
    monkeypatch.setattr(estb, "TARGET_DIR", tmp_path / "rust" / "target")
    monkeypatch.setattr(estb, "BIN_DIR", tmp_path / "bin")
    monkeypatch.setattr(estb.subprocess, "run", lambda *args, **kwargs: None)
    with pytest.raises(SystemExit, match="未找到产物"):
        estb.build()


def test_main_check_mode_exit_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(estb, "BIN_DIR", tmp_path / "bin")
    assert estb.main(["--check"]) == 1
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / estb.ENTRY_NAME).write_bytes(b"stub")
    assert estb.main(["--check"]) == 0


def test_main_build_mode_calls_build(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[bool] = []
    monkeypatch.setattr(estb, "build", lambda: called.append(True))
    assert estb.main([]) == 0
    assert called == [True]
