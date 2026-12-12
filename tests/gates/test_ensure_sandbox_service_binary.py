# @feature: FP-EXEC 沙箱服务插件 | @ci: python-coverage
"""ensure_sandbox_service_binary 配方回归：构建落位、--check、分平台产物名。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import ensure_sandbox_service_binary as essb  # noqa: E402


def test_cargo_binary_name_matches_platform() -> None:
    expected = "sandbox_service.exe" if essb.os.name == "nt" else "sandbox_service"
    assert essb.cargo_binary_name() == expected


def test_check_reports_missing_and_present(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(essb, "BIN_DIR", tmp_path / "bin")
    assert not essb.check()
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / essb.ENTRY_NAME).write_bytes(b"stub")
    assert essb.check()


def test_build_invokes_cargo_and_lands_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rust_dir = tmp_path / "rust"
    target_dir = rust_dir / "target"
    bin_dir = tmp_path / "bin"
    monkeypatch.setattr(essb, "RUST_DIR", rust_dir)
    monkeypatch.setattr(essb, "TARGET_DIR", target_dir)
    monkeypatch.setattr(essb, "BIN_DIR", bin_dir)
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        assert kwargs["check"] is True
        produced = target_dir / "release" / essb.cargo_binary_name()
        produced.parent.mkdir(parents=True)
        produced.write_bytes(b"binary")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(essb.subprocess, "run", fake_run)
    entry = essb.build()
    assert entry == bin_dir / essb.ENTRY_NAME
    assert entry.read_bytes() == b"binary"
    assert calls and calls[0][:2] == ["cargo", "build"]
    if essb.os.name == "nt":
        assert (bin_dir / essb.cargo_binary_name()).read_bytes() == b"binary"


def test_build_fails_when_cargo_did_not_produce_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(essb, "RUST_DIR", tmp_path / "rust")
    monkeypatch.setattr(essb, "TARGET_DIR", tmp_path / "rust" / "target")
    monkeypatch.setattr(essb, "BIN_DIR", tmp_path / "bin")
    monkeypatch.setattr(essb.subprocess, "run", lambda *args, **kwargs: None)
    with pytest.raises(SystemExit, match="未找到产物"):
        essb.build()


def test_main_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(essb, "BIN_DIR", tmp_path / "bin")
    assert essb.main(["--check"]) == 1
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / essb.ENTRY_NAME).write_bytes(b"stub")
    assert essb.main(["--check"]) == 0
    called: list[bool] = []
    monkeypatch.setattr(essb, "build", lambda: called.append(True))
    assert essb.main([]) == 0
    assert called == [True]
