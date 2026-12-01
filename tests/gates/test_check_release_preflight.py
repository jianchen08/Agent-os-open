# @feature: FP-0.2.PACK 发布链首 preflight（D6） | @ci: python-test
"""check_release_preflight.py 单测（检查函数正反两面 + 注入依赖不触真网/真 git）。

行为契约（断输入→输出）：
- node_modules：junction 目标在位=过、悬空=红、实目录非空=过、空实目录=红、
  单处缺失=注记放行、worktree 未创建=放行（prep 段自建）；
- kernel-exe：mtime 晚于内核侧末提交=过、早于=红（附修复动作）、exe 缺失=红、
  git 取不到提交=红（runner 注入）；
- cargo-target-dir：未设/空串=过、非空=红；
- mobile-cache：11 件齐（真 tar 构造）=过、缺件逐项列名=红、坏 tar=红、
  根不存在=红；
- win32-jdk：java.exe 在位=过、缺=红；
- mirrors：≥1 可达=过、全倒=红（probe 注入，不触真网）；
- main：--only 单跑/未知名退出 2/JSON 面/退出码映射。
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
pytestmark = pytest.mark.unit


def _load():
    spec = importlib.util.spec_from_file_location("check_release_preflight", SCRIPTS / "check_release_preflight.py")
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


mod = _load()


def _make_tar(path: Path) -> None:
    with tarfile.open(path, "w:gz") as tf:
        tf.addfile(tarfile.TarInfo("payload.txt"))


class TestCheckNodeModules:
    def test_missing_worktree_passes(self, tmp_path: Path):
        r = mod.check_node_modules(tmp_path / "no_such_wt")
        assert r.ok is True
        assert "未创建" in r.lines[0]

    def test_missing_entries_pass_with_note(self, tmp_path: Path):
        (tmp_path / "frontend").mkdir()
        r = mod.check_node_modules(tmp_path)
        assert r.ok is True
        assert sum("缺失" in ln for ln in r.lines) == 4

    def test_healthy_real_dir_passes(self, tmp_path: Path):
        nm = tmp_path / "node_modules"
        nm.mkdir()
        (nm / "some-pkg").mkdir()
        r = mod.check_node_modules(tmp_path)
        assert r.ok is True
        assert any("实目录健康" in ln for ln in r.lines)

    def test_empty_real_dir_fails(self, tmp_path: Path):
        (tmp_path / "node_modules").mkdir()
        r = mod.check_node_modules(tmp_path)
        assert r.ok is False
        assert any("空实目录" in ln for ln in r.lines)

    def test_junction_with_target_passes_and_dangling_fails(self, tmp_path: Path):
        """junction 注入：目标在位=过；悬空（lstat 可见）=红——不得误报「缺失」放行。"""
        real_target = tmp_path / "main-tree"
        real_target.mkdir()
        dangling = tmp_path / "wt"
        dangling.mkdir()

        targets: dict[Path, Path | None] = {
            dangling / "node_modules": tmp_path / "gone",  # 悬空
        }
        nm = dangling / "frontend" / "node_modules"
        nm.mkdir(parents=True)
        (nm / "pkg").mkdir()
        targets[nm] = real_target

        def fake_link(p: Path) -> Path | None:
            return targets.get(p)

        r = mod.check_node_modules(dangling, link_target_fn=fake_link)
        assert r.ok is False
        assert any("悬空" in ln for ln in r.lines)
        assert any("junction →" in ln for ln in r.lines)

    def test_non_directory_entry_fails(self, tmp_path: Path):
        (tmp_path / "node_modules").write_text("not a dir", encoding="utf-8")
        r = mod.check_node_modules(tmp_path)
        assert r.ok is False
        assert any("非目录形态" in ln for ln in r.lines)


class TestCheckKernelExeFresh:
    @staticmethod
    def _git_ok(ts: int):
        return lambda _repo: (0, ts)

    def _make_exe(self, tmp_path: Path, mtime: int) -> Path:
        exe = tmp_path / "kernel" / "target" / "release" / "agentos-kernel.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"MZ")
        import os

        os.utime(exe, (mtime, mtime))
        return exe

    def test_fresh_exe_passes(self, tmp_path: Path):
        self._make_exe(tmp_path, 1_000_000_000 + 600)
        r = mod.check_kernel_exe_fresh(tmp_path, git_runner=self._git_ok(1_000_000_000))
        assert r.ok is True
        assert "因果序成立" in r.lines[0]

    def test_stale_exe_fails_with_fix_hint(self, tmp_path: Path):
        self._make_exe(tmp_path, 1_000_000_000 - 600)
        r = mod.check_kernel_exe_fresh(tmp_path, git_runner=self._git_ok(1_000_000_000))
        assert r.ok is False
        assert any("早于内核侧最后提交" in ln for ln in r.lines)
        assert any("cargo build --release" in ln for ln in r.lines)

    def test_missing_exe_fails(self, tmp_path: Path):
        r = mod.check_kernel_exe_fresh(tmp_path, git_runner=self._git_ok(1_000_000_000))
        assert r.ok is False
        assert any("不存在" in ln for ln in r.lines)

    def test_git_failure_fails(self, tmp_path: Path):
        self._make_exe(tmp_path, 1_000_000_000 + 600)
        r = mod.check_kernel_exe_fresh(tmp_path, git_runner=lambda _repo: (128, None))
        assert r.ok is False
        assert any("取不到内核侧最后提交" in ln for ln in r.lines)


class TestCheckCargoTargetDir:
    def test_unset_and_empty_pass(self):
        assert mod.check_cargo_target_dir({}).ok is True
        assert mod.check_cargo_target_dir({"CARGO_TARGET_DIR": "  "}).ok is True

    def test_redirect_fails_with_fix_hint(self):
        r = mod.check_cargo_target_dir({"CARGO_TARGET_DIR": "E:\\cargo-target"})
        assert r.ok is False
        assert any("E:\\cargo-target" in ln for ln in r.lines)
        assert any("unset CARGO_TARGET_DIR" in ln for ln in r.lines)


class TestCheckMobileCache:
    REQUIRED = mod.MOBILE_CACHE_REQUIRED

    def _full_cache(self, tmp_path: Path) -> Path:
        root = tmp_path / "mobile-cache"
        root.mkdir()
        for name in self.REQUIRED:
            p = root / name
            if name.endswith(".tar.gz"):
                _make_tar(p)
            else:
                p.write_bytes(b"\x7fELF binary stub")
        return root

    def test_full_cache_passes(self, tmp_path: Path):
        r = mod.check_mobile_cache(self._full_cache(tmp_path))
        assert r.ok is True
        assert any(f"{len(self.REQUIRED)}/{len(self.REQUIRED)} 齐全" in ln for ln in r.lines)

    def test_missing_items_listed_by_name(self, tmp_path: Path):
        root = self._full_cache(tmp_path)
        (root / "ubuntu-base-amd64.tar.gz").unlink()
        (root / "proot-loader-arm64").unlink()
        r = mod.check_mobile_cache(root)
        assert r.ok is False
        assert any("ubuntu-base-amd64.tar.gz" in ln and "缺件" in ln for ln in r.lines)
        assert any("proot-loader-arm64" in ln and "缺件" in ln for ln in r.lines)
        assert not any("uv-amd64.tar.gz" in ln for ln in r.lines), "在位件不得误列"

    def test_corrupt_tar_fails(self, tmp_path: Path):
        root = self._full_cache(tmp_path)
        (root / "uv-arm64.tar.gz").write_bytes(b"\x00\x01not a gzip stream")
        r = mod.check_mobile_cache(root)
        assert r.ok is False
        assert any("uv-arm64.tar.gz" in ln and "不可解" in ln for ln in r.lines)

    def test_missing_root_fails(self, tmp_path: Path):
        r = mod.check_mobile_cache(tmp_path / "nope")
        assert r.ok is False
        assert any("根不存在" in ln for ln in r.lines)


class TestCheckWin32Jdk:
    def test_java_exe_present_passes(self, tmp_path: Path):
        java = tmp_path / "jdk21" / "jdk-win32" / "bin" / "java.exe"
        java.parent.mkdir(parents=True)
        java.write_bytes(b"")
        r = mod.check_win32_jdk(tmp_path)
        assert r.ok is True

    def test_dir_without_exe_fails(self, tmp_path: Path):
        (tmp_path / "jdk21" / "jdk-win32" / "bin").mkdir(parents=True)
        r = mod.check_win32_jdk(tmp_path)
        assert r.ok is False
        assert any("java.exe" in ln for ln in r.lines)


class TestCheckMirrors:
    @staticmethod
    def _probe(ok_set: set[str]) -> Callable[[str, int], bool]:
        def probe(url: str, _timeout: int) -> bool:
            return url in ok_set

        return probe

    def test_one_reachable_passes(self):
        r = mod.check_mirrors(probe_fn=self._probe({mod.MIRROR_URLS[1]}))
        assert r.ok is True
        assert any("不可达" in ln for ln in r.lines), "单镜像倒下仍须如实报告"

    def test_all_down_fails(self):
        r = mod.check_mirrors(probe_fn=self._probe(set()))
        assert r.ok is False
        assert any("全部镜像不可达" in ln for ln in r.lines)

    def test_all_up_passes(self):
        r = mod.check_mirrors(probe_fn=self._probe(set(mod.MIRROR_URLS)))
        assert r.ok is True


class TestMain:
    def test_only_single_check_and_json(self, tmp_path: Path, capsys, monkeypatch):
        monkeypatch.setenv("CARGO_TARGET_DIR", "")
        rc = mod.main(
            [
                "--repo",
                str(tmp_path),
                "--worktree",
                str(tmp_path / "wt"),
                "--cache-root",
                str(tmp_path / "cache"),
                "--tools-root",
                str(tmp_path / "tools"),
                "--only",
                "cargo-target-dir",
                "--json",
            ]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert [c["name"] for c in payload["checks"]] == ["cargo-target-dir"]

    def test_failing_check_exits_nonzero(self, tmp_path: Path):
        rc = mod.main(["--repo", str(tmp_path), "--only", "kernel-exe"])
        assert rc == 1

    def test_unknown_only_name_exits_2(self, tmp_path: Path):
        with pytest.raises(SystemExit) as exc:
            mod.main(["--repo", str(tmp_path), "--only", "no-such-check"])
        assert exc.value.code == 2

    def test_full_run_exit_code_maps_all_results(self, tmp_path: Path, capsys, monkeypatch):
        """全检查退出码 = 各检查结果的 AND（此处 exe 缺 → 1，输出含红点名）。"""
        monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
        monkeypatch.delenv("BUILD_MOBILE_CACHE", raising=False)
        monkeypatch.delenv("BUILD_MOBILE_TOOLS", raising=False)
        monkeypatch.delenv("RELEASE_WT_ROOT", raising=False)
        rc = mod.main(["--repo", str(tmp_path), "--worktree", str(tmp_path / "wt")])
        assert rc == 1
        out = capsys.readouterr().out
        assert "kernel-exe=RED" in out
        assert "node_modules=OK" in out
