# @feature: FP-GATE pre-commit 车道感知 CI 触发器 | @ci: python-coverage
"""pre-commit 提交通道增量检查：检查集子集模式的行为锁（方案 c966daacaf83 §十一）。

意图（用户裁定 2026-11-25，ADR 2026-11-25-precommit-incremental-neighborhood）：
提交钩子只检查「本次提交涉及的文件 + 邻域」，必须全量件移出提交通道——共享工作树里
别人的在途文件不再阻断任何人的提交；「提交快、合并严」：增量放行 ≠ 全量绿，漏检由
全量车道兜住且可复现。断行为：

- 检查集子集模式下，三个检查器只看集内文件（集外的违规不影响结论）；
- 自己提交的违规（缺 @feature 的新测试文件、frontmatter 多出白名单外字段）照拦；
- 子集模式下不可写全局基线、检查集读不了按无法判定退出（不退化成空集假绿）；
- 钩子把检查集落盘下传、提交通道剔除必须全量件、``--full`` 不裁检查集；
- 「增量放行但全量红」可复现：集外的未标记测试文件提交期放行，全量模式判红。
"""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = str(REPO_ROOT / "scripts")
for _p in (_SCRIPTS,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import check_doc_frontmatter as cdf  # noqa: E402
import check_doc_paths as cdp  # noqa: E402
import check_pre_commit as pc  # noqa: E402
import check_test_traceability as ctt  # noqa: E402
import gate_neighborhood as gn  # noqa: E402
import ruff_commit_face as rcf  # noqa: E402

_GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t.example"]
_MARKED = "# @feature: FP-GATE 守卫 | @ci: python-coverage\n"
_CLEAN_FRONTMATTER = "---\ndoc_id: 20261125-probe-clean\ntype: record\nstatus: active\n---\n\n# probe\n"


def _git(repo: Path, *args: str) -> None:
    subprocess.run([*_GIT, *args], cwd=repo, check=True, capture_output=True)


def _repo(tmp_path: Path, files: dict[str, str], commit: bool = True) -> Path:
    """最小 git 仓：files 先落盘；commit=True 时全部入库并提交一次。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    if commit:
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "init")
    return repo


@pytest.fixture
def check_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """写一份检查集并设好旋钮；返回写入函数（可多次调用改写）。"""

    def _write(paths: list[str]) -> Path:
        path = gn.dump_check_set(paths, tmp_path)
        monkeypatch.setenv(gn.CHECK_SET_ENV, str(path))
        return path

    return _write


def _traceability(repo: Path, monkeypatch: pytest.MonkeyPatch, baseline: int = 0) -> None:
    monkeypatch.setattr(ctt, "ROOT", repo)
    monkeypatch.setattr(ctt, "TRACEABILITY", repo / "docs" / "working" / "test_traceability.md")
    monkeypatch.setattr(ctt, "BASELINE_FILE", repo / ".github" / "traceability-baseline.txt")
    (repo / ".github").mkdir(exist_ok=True)
    ctt.write_baseline(baseline)
    monkeypatch.setattr(ctt, "load_valid_audits", set)


def _run_traceability(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    """main() 不收参数，走 sys.argv。"""
    monkeypatch.setattr(sys, "argv", ["check_test_traceability.py", *argv])
    return ctt.main()


class TestTraceabilityCheckSetMode:
    def test_untracked_files_outside_the_set_do_not_block(self, tmp_path, monkeypatch, check_set):
        repo = _repo(tmp_path, {"docs/working/test_traceability.md": "| FP-GATE 守卫 | x |\n"})
        _traceability(repo, monkeypatch)
        # 别人的在途文件：未跟踪、未标记、不在检查集内
        (repo / "docs").mkdir(exist_ok=True)
        foreign = repo / "tests" / "test_foreign_wip.py"
        foreign.parent.mkdir(parents=True)
        foreign.write_text("def test_x():\n    assert True\n", encoding="utf-8")
        check_set(["docs/working/a.md"])
        assert _run_traceability(monkeypatch) == 0

    def test_staged_unmarked_test_file_is_blocked(self, tmp_path, monkeypatch, check_set):
        repo = _repo(tmp_path, {"docs/working/test_traceability.md": "| FP-GATE 守卫 | x |\n"})
        _traceability(repo, monkeypatch)
        new_test = repo / "tests" / "test_new.py"
        new_test.parent.mkdir(parents=True)
        new_test.write_text("def test_x():\n    assert True\n", encoding="utf-8")
        _git(repo, "add", "tests/test_new.py")
        check_set(["tests/test_new.py"])
        assert _run_traceability(monkeypatch) == 1

    def test_staged_marked_test_file_passes(self, tmp_path, monkeypatch, check_set):
        repo = _repo(tmp_path, {"docs/working/test_traceability.md": "| FP-GATE 守卫 | x |\n"})
        _traceability(repo, monkeypatch)
        new_test = repo / "tests" / "test_new.py"
        new_test.parent.mkdir(parents=True)
        new_test.write_text(_MARKED + "def test_x():\n    assert True\n", encoding="utf-8")
        _git(repo, "add", "tests/test_new.py")
        check_set(["tests/test_new.py"])
        assert _run_traceability(monkeypatch) == 0

    def test_illegal_marker_inside_the_set_is_blocked(self, tmp_path, monkeypatch, check_set):
        repo = _repo(tmp_path, {"docs/working/test_traceability.md": "| FP-GATE 守卫 | x |\n"})
        _traceability(repo, monkeypatch)
        bad = repo / "tests" / "test_bad.py"
        bad.parent.mkdir(parents=True)
        bad.write_text("# @feature: FP-NOPE-不存在\n", encoding="utf-8")
        _git(repo, "add", "tests/test_bad.py")
        check_set(["tests/test_bad.py"])
        assert _run_traceability(monkeypatch) == 1

    def test_init_refuses_to_write_a_subset_count_into_the_baseline(self, tmp_path, monkeypatch, check_set):
        repo = _repo(tmp_path, {"docs/working/test_traceability.md": "| FP-GATE 守卫 | x |\n"})
        _traceability(repo, monkeypatch, baseline=7)
        check_set(["docs/working/a.md"])
        assert _run_traceability(monkeypatch, "--init") == 2
        assert ctt.read_baseline() == 7

    def test_unreadable_check_set_cannot_be_judged(self, tmp_path, monkeypatch):
        repo = _repo(tmp_path, {"docs/working/test_traceability.md": "| FP-GATE 守卫 | x |\n"})
        _traceability(repo, monkeypatch)
        monkeypatch.setenv(gn.CHECK_SET_ENV, str(tmp_path / "nope.txt"))
        with pytest.raises(SystemExit) as exc:
            _run_traceability(monkeypatch)
        assert exc.value.code == 2


class TestDocPathsCheckSetMode:
    def test_broken_reference_outside_the_set_does_not_block(self, tmp_path, monkeypatch, check_set):
        repo = _repo(tmp_path, {}, commit=False)
        live = repo / "docs" / "README.md"
        live.parent.mkdir(parents=True)
        live.write_text("见 `plugins/shared/missing/plugin.json`\n", encoding="utf-8")  # 引用悬空
        monkeypatch.setattr(cdp, "ROOT", repo)
        monkeypatch.setattr(cdp, "LIVE_DOCS", [live])
        check_set(["docs/working/a.md"])
        assert cdp.main() == 0

    def test_broken_reference_inside_the_set_is_blocked(self, tmp_path, monkeypatch, check_set):
        repo = _repo(tmp_path, {}, commit=False)
        live = repo / "docs" / "README.md"
        live.parent.mkdir(parents=True)
        live.write_text("见 `plugins/shared/missing/plugin.json`\n", encoding="utf-8")
        monkeypatch.setattr(cdp, "ROOT", repo)
        monkeypatch.setattr(cdp, "LIVE_DOCS", [live])
        check_set(["docs/README.md"])
        assert cdp.main() == 1


class TestRuffCommitFaceCheckSetMode:
    def test_only_check_set_files_are_fed_to_ruff(self, tmp_path, monkeypatch, check_set):
        repo = _repo(tmp_path, {"scripts/a.py": "x=1\n", "scripts/b.py": "y=2\n"})
        monkeypatch.setattr(rcf, "ROOT", repo)
        fed: list[bytes | None] = []

        def fake_ruff(args: list[str], stdin: bytes | None = None) -> tuple[str, int | None]:
            fed.append(stdin)
            return "", 0

        monkeypatch.setattr(rcf, "_ruff", fake_ruff)
        check_set(["scripts/a.py", "docs/x.md", "scripts/gone.py"])  # 集内非 py / 已删除的都不扫
        assert rcf.run(["scripts/"]) == 0
        assert fed == [b"x=1\n"]

    def test_empty_check_set_scans_nothing(self, tmp_path, monkeypatch, check_set):
        monkeypatch.setattr(rcf, "ROOT", tmp_path)
        calls: list[list[str]] = []
        monkeypatch.setattr(rcf, "_ruff", lambda args, stdin=None: (calls.append(args), ("", 0))[1])
        check_set(["docs/x.md"])
        assert rcf.run(["scripts/"]) == 0
        assert calls == []

    def test_unreadable_check_set_emits_no_summary_line(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(rcf, "ROOT", tmp_path)
        monkeypatch.setattr(rcf, "_ruff", lambda args, stdin=None: ("", 0))
        monkeypatch.setenv(gn.CHECK_SET_ENV, str(tmp_path / "nope.txt"))
        assert rcf.run(["scripts/"]) == 1
        assert "Found " not in capsys.readouterr().out  # 下游 check_ruff_baseline 见无汇总行即判红

    def test_ruff_found_in_a_known_location_is_used(self, monkeypatch, tmp_path):
        # 钩子环境（WSL 侧）不继承调用方 PATH：.venv 是 Windows 版时 bin/ 不存在，
        # 任务运行时的 user base 才是 ruff 的实际安装位。
        # V-D-09 收紧后解析器要求同平台可执行（os.access X_OK）：种的可执行文件
        # 须带执行位，POSIX 上裸 write_text 不可执行会被正确跳过（防回潮语义）。
        ruff = tmp_path / ".venv" / "bin" / "ruff"
        ruff.parent.mkdir(parents=True)
        ruff.write_text("", encoding="utf-8")
        ruff.chmod(0o755)
        monkeypatch.setattr(rcf.shutil, "which", lambda _n: None)
        monkeypatch.setattr(rcf, "ROOT", tmp_path)
        monkeypatch.setattr(rcf.Path, "home", lambda: tmp_path / "home")  # 不受调用方真实 home 影响
        assert rcf._ruff_argv() == [str(ruff)]

    def test_ruff_nowhere_to_be_found_falls_back_to_python_dash_m(self, monkeypatch):
        # 钩子环境（WSL 侧）不继承调用方 PATH：裸名找不到时不能让车道恒红
        monkeypatch.setattr(rcf.shutil, "which", lambda _n: None)
        monkeypatch.setattr(rcf.os, "access", lambda _p, _m: False)
        monkeypatch.setattr(rcf.Path, "home", lambda: Path("nowhere-known-location") / "home")
        assert rcf._ruff_argv() == [sys.executable, "-m", "ruff"]


class TestRuffResolverPlatformMatch:
    """V-D-09：解析结果必须与当前平台匹配；解析不到同平台可执行文件即显式失败。

    真实环境（WSL 非登录 shell）：ruff 不在 PATH，/mnt/* 上的文件一律「可执行」，
    旧解析选中 Windows 二进制 ``.venv/Scripts/ruff.exe``，Linux 路径喂给它后找不到
    仓内 pyproject——仓内启用的 I/B/N 等规则静默失效。
    """

    PE = b"MZ\x90\x00" + b"\0" * 8
    ELF = b"\x7fELF" + b"\0" * 8

    @staticmethod
    def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, is_windows: bool) -> None:
        """隔离掉调用方环境：PATH、用户目录、当前解释器都不可用，只认临时目录里的候选项。"""
        monkeypatch.setattr(rcf, "ROOT", tmp_path)
        monkeypatch.setattr(rcf, "_IS_WINDOWS", is_windows)
        monkeypatch.setattr(rcf.shutil, "which", lambda _name: None)
        monkeypatch.setattr(rcf.Path, "home", lambda: tmp_path / "home")
        monkeypatch.setattr(rcf, "_ruff_module_available", lambda: False)

    @staticmethod
    def _fake(path: Path, payload: bytes) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        path.chmod(0o755)
        return path

    @pytest.mark.parametrize(("is_windows", "native_rel"), [(False, ".venv/bin/ruff"), (True, ".venv/Scripts/ruff.exe")], ids=["posix", "windows"])
    def test_only_the_binary_of_the_running_platform_is_selected(self, tmp_path, monkeypatch, is_windows, native_rel):
        """两种布局并存（同一棵树在 Windows 与 WSL 两侧各建过 venv）时，各平台只认自己的。"""
        self._isolate(monkeypatch, tmp_path, is_windows=is_windows)
        self._fake(tmp_path / ".venv" / "bin" / "ruff", self.ELF)
        self._fake(tmp_path / ".venv" / "Scripts" / "ruff.exe", self.PE)
        assert rcf.resolve_ruff() == [str(tmp_path / native_rel)]

    @pytest.mark.parametrize("name", ["ruff.exe", "ruff.cmd", "ruff.bat", "ruff.com"])
    def test_windows_executable_names_are_foreign_on_posix(self, tmp_path, monkeypatch, name):
        monkeypatch.setattr(rcf, "_IS_WINDOWS", False)
        assert rcf._same_platform(str(self._fake(tmp_path / name, self.ELF))) is False

    def test_pe_binary_renamed_without_suffix_is_foreign_on_posix(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rcf, "_IS_WINDOWS", False)
        assert rcf._same_platform(str(self._fake(tmp_path / "ruff", self.PE))) is False

    def test_elf_binary_is_foreign_on_windows(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rcf, "_IS_WINDOWS", True)
        assert rcf._same_platform(str(self._fake(tmp_path / "ruff", self.ELF))) is False

    @pytest.mark.parametrize("is_windows", [False, True], ids=["posix", "windows"])
    def test_wrapper_scripts_and_unrecognized_content_are_not_rejected(self, tmp_path, monkeypatch, is_windows):
        """平台判定是排除法：只拒认得出的异平台二进制，shell 包装脚本 / 空文件照旧可用。"""
        monkeypatch.setattr(rcf, "_IS_WINDOWS", is_windows)
        wrapper = self._fake(tmp_path / "bin" / "ruff", b"#!/bin/sh\nexec /opt/ruff \"$@\"\n")
        empty = self._fake(tmp_path / "venv" / "ruff", b"")
        assert rcf._same_platform(str(wrapper)) is True
        assert rcf._same_platform(str(empty)) is True

    def test_missing_candidate_is_not_same_platform(self, tmp_path, monkeypatch):
        assert rcf._same_platform(str(tmp_path / "nope" / "ruff")) is False

    @pytest.mark.parametrize(("is_windows", "venv_rel"), [(False, "bin/ruff"), (True, "Scripts/ruff.exe")], ids=["posix", "windows"])
    def test_candidate_priority_path_then_runtime_then_home_then_venv(self, tmp_path, monkeypatch, is_windows, venv_rel):
        """候选依次：同平台 PATH → .task_runtime/pyuser/bin → ~/.local/bin → .venv。"""
        self._isolate(monkeypatch, tmp_path, is_windows=is_windows)
        native = self.PE if is_windows else self.ELF
        venv = self._fake(tmp_path / ".venv" / venv_rel, native)
        assert rcf.resolve_ruff() == [str(venv)]
        home = self._fake(tmp_path / "home" / ".local" / "bin" / "ruff", native)
        assert rcf.resolve_ruff() == [str(home)]
        runtime = self._fake(tmp_path / ".task_runtime" / "pyuser" / "bin" / "ruff", native)
        assert rcf.resolve_ruff() == [str(runtime)]
        on_path = self._fake(tmp_path / "on-path" / "ruff", native)
        monkeypatch.setattr(rcf.shutil, "which", lambda _name: str(on_path))
        assert rcf.resolve_ruff() == [str(on_path)]

    def test_no_same_platform_ruff_is_an_explicit_failure(self, tmp_path, monkeypatch, capsys):
        """解析不到同平台可执行文件：非 0 退出 + 可读原因 + 不输出汇总行（下游 check_ruff_baseline 判红）。"""
        self._isolate(monkeypatch, tmp_path, is_windows=False)
        self._fake(tmp_path / ".venv" / "Scripts" / "ruff.exe", self.PE)  # 只有异平台二进制
        with pytest.raises(rcf.RuffUnavailable, match="同平台"):
            rcf.resolve_ruff()
        monkeypatch.setattr(sys, "argv", ["ruff_commit_face.py", "scripts/"])
        assert rcf.main() == 2
        out = capsys.readouterr().out
        assert "Found " not in out
        assert "python -m ruff" in out
        assert ".venv/Scripts/ruff.exe" in out  # 被拒的异平台件在原因里点名

    def test_current_interpreter_module_is_the_last_resort_only_when_importable(self, tmp_path, monkeypatch):
        self._isolate(monkeypatch, tmp_path, is_windows=False)
        with pytest.raises(rcf.RuffUnavailable):
            rcf.resolve_ruff()  # 原生可执行文件没有、当前解释器也没装 ruff 模块
        monkeypatch.setattr(rcf, "_ruff_module_available", lambda: True)
        assert rcf.resolve_ruff() == [sys.executable, "-m", "ruff"]
        self._fake(tmp_path / ".venv" / "bin" / "ruff", self.ELF)
        assert rcf.resolve_ruff() == [str(tmp_path / ".venv" / "bin" / "ruff")]  # 原生可执行文件在前

    def test_lenient_lookup_keeps_the_module_form_for_library_callers(self, tmp_path, monkeypatch):
        """库层 ``_ruff_argv`` 不抛（供逐文件扫描原语使用）；显式失败由 CLI 入口的严格解析承担。"""
        self._isolate(monkeypatch, tmp_path, is_windows=False)
        assert rcf._ruff_argv() == [sys.executable, "-m", "ruff"]


class TestRuffConfigVerification:
    """V-D-09 ③：启动后校验仓内 lint 配置确实被发现——用与真实扫描同款的入口（stdin + ``--stdin-filename``）
    喂一份含已知违规的探针，非 E/F 规则不报即配置没生效，显式失败。"""

    @staticmethod
    def _main_with(
        monkeypatch: pytest.MonkeyPatch, stdout: bytes, *, stderr: bytes = b""
    ) -> tuple[int, dict[str, object]]:
        """以假 ruff 跑 ``main()``：返回 (退出码, 探针调用实参记录)。"""
        seen: dict[str, object] = {}

        def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            seen["argv"] = argv
            seen["stdin"] = kwargs["input"]
            return subprocess.CompletedProcess(argv, 1, stdout=stdout, stderr=stderr)

        monkeypatch.setattr(rcf, "resolve_ruff", lambda: ["/native/ruff"])
        monkeypatch.setattr(rcf.subprocess, "run", fake_run)
        monkeypatch.setattr(sys, "argv", ["ruff_commit_face.py", "scripts/"])
        return rcf.main(), seen

    def test_probe_goes_through_the_same_entry_as_real_scans(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rcf, "ROOT", tmp_path)
        monkeypatch.setattr(rcf, "run", lambda _scopes: 0)
        code, seen = self._main_with(monkeypatch, b'[{"code": "I001"}, {"code": "N802"}, {"code": "B006"}]')
        assert code == 0
        argv = list(seen["argv"])
        assert argv[:2] == ["/native/ruff", "check"]
        assert argv[2:] == ["--output-format", "json", "--stdin-filename", str(tmp_path / rcf.PROBE_REL), "-"]
        assert seen["stdin"] == rcf.PROBE_SOURCE

    def test_config_not_discovered_is_an_explicit_failure(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(rcf, "ROOT", tmp_path)
        code, _seen = self._main_with(monkeypatch, b'[{"code": "F401"}, {"code": "F401"}]')
        assert code == 2
        out = capsys.readouterr().out
        assert "Found " not in out
        for token in ("I001", "N802", "B006", "F401", "pyproject.toml"):
            assert token in out

    def test_verified_config_proceeds_to_the_scan(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rcf, "ROOT", tmp_path)
        scanned: list[list[str]] = []
        monkeypatch.setattr(rcf, "run", lambda scopes: scanned.append(scopes) or 0)
        code, _seen = self._main_with(
            monkeypatch, b'[{"code": "I001"}, {"code": "N802"}, {"code": "B006"}, {"code": "F401"}]'
        )
        assert code == 0
        assert scanned == [["scripts/"]]

    @pytest.mark.parametrize(("stdout", "stderr"), [(b"", b"error: unexpected argument"), (b"not json", b""), (b"[{}]", b"")], ids=["empty", "not-json", "no-codes"])
    def test_probe_that_cannot_be_read_cannot_be_judged(self, tmp_path, monkeypatch, stdout, stderr):
        monkeypatch.setattr(rcf, "ROOT", tmp_path)
        ran: list[list[str]] = []
        monkeypatch.setattr(rcf, "run", lambda scopes: ran.append(scopes) or 0)
        code, _seen = self._main_with(monkeypatch, stdout, stderr=stderr)
        assert code == 2
        assert ran == []  # 校验不过不进入扫描

    def test_probe_cannot_be_spawned_is_an_explicit_failure(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(rcf, "ROOT", tmp_path)
        monkeypatch.setattr(rcf, "resolve_ruff", lambda: ["/native/ruff"])

        def refuse(*_args, **_kwargs):
            raise OSError("No such file or directory: '/native/ruff'")

        monkeypatch.setattr(rcf.subprocess, "run", refuse)
        monkeypatch.setattr(sys, "argv", ["ruff_commit_face.py", "scripts/"])
        assert rcf.main() == 2
        out = capsys.readouterr().out
        assert "Found " not in out
        assert "No such file" in out

    def test_probe_rules_come_from_the_repo_lint_config(self):
        """探针期望的规则族必须仍在 pyproject 的 select 里且未被 ignore——配置改了探针就得跟着改。"""
        config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["ruff"]["lint"]
        ignored = set(config["ignore"])
        for rule in rcf.PROBE_RULES:
            family = rule.rstrip("0123456789")
            assert family in config["select"], rule
            assert rule not in ignored, rule
            assert family not in ignored, rule


class TestDocFrontmatterStructure:
    """自己新增/修改的文档 frontmatter 结构非法，提交那一刻就拦（与全景图全量校验同一份判定）。"""

    def test_unknown_field_is_rejected(self, tmp_path, monkeypatch):
        repo = _repo(tmp_path, {}, commit=False)
        doc = repo / "docs" / "working" / "a.md"
        doc.parent.mkdir(parents=True)
        doc.write_text(_CLEAN_FRONTMATTER.replace("---\n\n", "truth_for: x\n---\n\n"), encoding="utf-8")
        monkeypatch.setattr(cdf, "ROOT", repo)
        assert "未知字段 ['truth_for']" in cdf.check("docs/working/a.md")

    def test_clean_frontmatter_passes(self, tmp_path, monkeypatch):
        repo = _repo(tmp_path, {}, commit=False)
        doc = repo / "docs" / "working" / "a.md"
        doc.parent.mkdir(parents=True)
        doc.write_text(_CLEAN_FRONTMATTER, encoding="utf-8")
        monkeypatch.setattr(cdf, "ROOT", repo)
        assert cdf.check("docs/working/a.md") is None

    def test_retired_type_and_decisions_type_enforced_at_commit(self, tmp_path, monkeypatch):
        """文档类型收敛为 {feature, record} 后，退役类型（如 report）及 docs/decisions/ 非 record 均在提交期拦截。"""
        repo = _repo(tmp_path, {}, commit=False)
        working_doc = repo / "docs" / "working" / "a.md"
        working_doc.parent.mkdir(parents=True)
        working_doc.write_text(_CLEAN_FRONTMATTER.replace("type: record", "type: report"), encoding="utf-8")
        decision_doc = repo / "docs" / "decisions" / "20261209-d.md"
        decision_doc.parent.mkdir(parents=True)
        decision_doc.write_text(_CLEAN_FRONTMATTER.replace("type: record", "type: feature"), encoding="utf-8")
        monkeypatch.setattr(cdf, "ROOT", repo)
        assert "type 非法或缺失" in (cdf.check("docs/working/a.md") or "")
        assert "type 必为 record" in (cdf.check("docs/decisions/20261209-d.md") or "")

    def test_modified_doc_without_frontmatter_is_progressive_not_red(self, tmp_path, monkeypatch):
        """V-D-12 口径边界：改存量无 fm 文档 = 渐进补齐中间态，不拦（与全量 graph-check 同一跳法）。"""
        repo = _repo(tmp_path, {}, commit=False)
        doc = repo / "docs" / "working" / "legacy.md"
        doc.parent.mkdir(parents=True)
        doc.write_text("# 只有正文，没有 frontmatter\n", encoding="utf-8")
        monkeypatch.setattr(cdf, "ROOT", repo)
        assert cdf.check("docs/working/legacy.md", new=False) is None
        assert "缺 frontmatter" in cdf.check("docs/working/legacy.md")  # 新增件缺 fm 仍红

    def test_modified_doc_with_broken_frontmatter_is_red(self, tmp_path, monkeypatch):
        """V-D-12 样本：给已跟踪文档写进 truth_for 之类的未知字段，提交期即拦。"""
        repo = _repo(tmp_path, {}, commit=False)
        doc = repo / "docs" / "working" / "tracked.md"
        doc.parent.mkdir(parents=True)
        doc.write_text(_CLEAN_FRONTMATTER.replace("---\n\n", "truth_for: broke-it\n---\n\n"), encoding="utf-8")
        monkeypatch.setattr(cdf, "ROOT", repo)
        assert "未知字段 ['truth_for']" in cdf.check("docs/working/tracked.md", new=False)

    @staticmethod
    def _repo_with_staged(tmp_path, monkeypatch, files_staged: dict[str, str], files_head: dict[str, str]):
        """git 仓：files_head 先入库一次，再把 files_staged 的内容写盘并暂存（V-D-12 修改面）。"""
        repo = _repo(tmp_path, files_head, commit=True)
        for rel, text in files_staged.items():
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
            _git(repo, "add", rel)
        monkeypatch.setattr(cdf, "ROOT", repo)
        return repo

    def test_modified_tracked_doc_breaking_frontmatter_blocks_at_commit(self, tmp_path, monkeypatch, check_set):
        """端到端（真实 git 仓）：修改已跟踪文档写坏 frontmatter，检查集模式下退出码 1。"""
        broken = _CLEAN_FRONTMATTER.replace("---\n\n", "truth_for: broke-it\n---\n\n")
        self._repo_with_staged(
            tmp_path, monkeypatch, {"docs/working/t.md": broken}, {"docs/working/keep.md": _CLEAN_FRONTMATTER}
        )
        check_set(["docs/working/t.md"])
        monkeypatch.setattr(sys, "argv", ["check_doc_frontmatter.py"])
        assert cdf.main() == 1

    def test_modified_doc_outside_the_check_set_does_not_block(self, tmp_path, monkeypatch, check_set):
        """别人的在途修改不在检查集内：不拦任何人的提交。"""
        broken = _CLEAN_FRONTMATTER.replace("---\n\n", "truth_for: broke-it\n---\n\n")
        self._repo_with_staged(
            tmp_path, monkeypatch, {"docs/working/t.md": broken}, {"docs/working/keep.md": _CLEAN_FRONTMATTER}
        )
        check_set(["docs/working/other.md"])
        monkeypatch.setattr(sys, "argv", ["check_doc_frontmatter.py"])
        assert cdf.main() == 0

    def test_new_doc_lane_unchanged_in_subset_mode(self, tmp_path, monkeypatch, check_set):
        """新增件三字段强制在子集模式不变：集内新增无 fm 文档仍红。"""
        self._repo_with_staged(tmp_path, monkeypatch, {"docs/working/new.md": "# no fm\n"}, {"docs/working/keep.md": _CLEAN_FRONTMATTER})
        check_set(["docs/working/new.md"])
        monkeypatch.setattr(sys, "argv", ["check_doc_frontmatter.py"])
        assert cdf.main() == 1

    def test_modified_legacy_doc_without_frontmatter_passes(self, tmp_path, monkeypatch, check_set):
        """改存量无 fm 文档（渐进补齐中间态）在检查集模式下放行。"""
        self._repo_with_staged(
            tmp_path,
            monkeypatch,
            {"docs/working/legacy.md": "# 改后的存量正文，仍无 fm\n"},
            {"docs/working/keep.md": _CLEAN_FRONTMATTER, "docs/working/legacy.md": "# 原始正文，无 fm\n"},
        )
        check_set(["docs/working/legacy.md"])
        monkeypatch.setattr(sys, "argv", ["check_doc_frontmatter.py"])
        assert cdf.main() == 0

    def test_body_is_judged_by_staged_blob_not_worktree(self, tmp_path, monkeypatch, check_set):
        """暂存内容写坏、工作区已改回（未重新暂存）：判定源 = 暂存 blob，照红；
        全量档读磁盘则绿——两档判定源确实不同。"""
        broken = _CLEAN_FRONTMATTER.replace("---\n\n", "truth_for: broke-it\n---\n\n")
        repo = self._repo_with_staged(
            tmp_path, monkeypatch, {"docs/working/t.md": broken}, {"docs/working/keep.md": _CLEAN_FRONTMATTER}
        )
        (repo / "docs" / "working" / "t.md").write_text(_CLEAN_FRONTMATTER, encoding="utf-8", newline="\n")
        check_set(["docs/working/t.md"])
        monkeypatch.setattr(sys, "argv", ["check_doc_frontmatter.py"])
        assert cdf.main() == 1
        monkeypatch.delenv(gn.CHECK_SET_ENV)
        assert cdf.main() == 0

    def test_staged_good_worktree_breakage_is_not_judged(self, tmp_path, monkeypatch, check_set):
        """暂存内容合规、工作区又被改坏（未暂存）：别人的半成品改动不进判定；全量档读磁盘则红。"""
        repo = self._repo_with_staged(
            tmp_path,
            monkeypatch,
            {"docs/working/t.md": _CLEAN_FRONTMATTER.replace("# probe", "# probe v2")},
            {"docs/working/keep.md": _CLEAN_FRONTMATTER},
        )
        (repo / "docs" / "working" / "t.md").write_text(
            _CLEAN_FRONTMATTER.replace("---\n\n", "truth_for: wip\n---\n\n"), encoding="utf-8", newline="\n"
        )
        check_set(["docs/working/t.md"])
        monkeypatch.setattr(sys, "argv", ["check_doc_frontmatter.py"])
        assert cdf.main() == 0
        monkeypatch.delenv(gn.CHECK_SET_ENV)
        assert cdf.main() == 1


class TestHookWiring:
    """钩子：提交通道剔除必须全量件、检查集落盘下传、--full 不裁检查集。"""

    def test_commit_channel_drops_full_only_gates_and_passes_check_set(self, tmp_path, monkeypatch):
        repo = _repo(tmp_path, {"docs/keep.md": _CLEAN_FRONTMATTER})
        doc = repo / "docs" / "working" / "new.md"
        doc.parent.mkdir(parents=True)
        doc.write_text(_CLEAN_FRONTMATTER, encoding="utf-8")
        _git(repo, "add", "docs/working/new.md")
        # 别人的在途草稿：未跟踪、frontmatter 非法（活样本同形）
        (repo / "docs" / "working" / "foreign_wip.md").write_text(
            _CLEAN_FRONTMATTER.replace("---\n\n", "truth_for: x\n---\n\n"), encoding="utf-8"
        )
        seen: dict[str, object] = {}

        def fake_run(gates: tuple[str, ...], _repo: Path, check_set_file: Path | None = None) -> int:
            seen["gates"] = gates
            seen["text"] = check_set_file.read_text(encoding="utf-8") if check_set_file else None
            return 0

        monkeypatch.setattr(pc, "run_lane_gates", fake_run)
        assert pc.main(["--repo", str(repo)]) == 0
        assert seen["gates"] == (
            "doc-paths",
            "traceability-gate",
            "doc-frontmatter",
            "ac-completeness",
            "carrier-exists",
            "ac-dependencies",
            "ac-judgment-coverage",
        )
        assert "docs/working/new.md" in str(seen["text"])  # 检查集落盘并下传
        assert "docs/working/foreign_wip.md" not in str(seen["text"])  # 别人的在途文件不在集内

    def test_full_mode_runs_every_lane_gate_without_check_set(self, tmp_path, monkeypatch):
        repo = _repo(tmp_path, {"docs/keep.md": _CLEAN_FRONTMATTER})
        doc = repo / "docs" / "working" / "new.md"
        doc.parent.mkdir(parents=True)
        doc.write_text(_CLEAN_FRONTMATTER, encoding="utf-8")
        _git(repo, "add", "docs/working/new.md")
        seen: dict[str, object] = {}
        monkeypatch.setattr(pc, "run_lane_gates", lambda gates, _r, check_set_file=None: seen.update(gates=gates, file=check_set_file) or 0)
        assert pc.main(["--repo", str(repo), "--full"]) == 0
        assert set(seen["gates"]) >= {"graph-check", "working-index-fresh", "doc-baseline-sync"}  # type: ignore[arg-type]
        assert seen["file"] is None


class TestIncrementalPassButFullRed:
    """漏检可测（门禁自指）：改追溯目录让已入库测试的标记失效——两图都没有这条边。

    提交通道只看检查集（目录文档 ∪ 双链邻域，测试文件不在集内）→ 放行；
    全量模式（CI 恒跑 job / nightly / --full）→ 红。证明这类漏检会被全量车道兜住。
    """

    CATALOG = "docs/working/test_traceability.md"
    WITH_FEATURE = "| FP-GATE 守卫 | x |\n"
    WITHOUT_FEATURE = "| FP-OTHER | x |\n"

    @pytest.fixture
    def repo_with_catalog(self, tmp_path, monkeypatch):
        repo = _repo(
            tmp_path,
            {
                self.CATALOG: self.WITH_FEATURE,
                "tests/test_mod_a.py": _MARKED + "def test_x():\n    assert True\n",
            },
        )
        _traceability(repo, monkeypatch, baseline=0)
        return repo

    def test_incremental_passes_and_full_run_goes_red(self, repo_with_catalog, monkeypatch, check_set):
        # 改动：目录里删掉该功能点（测试文件的标记随即引用未知 ID）
        (repo_with_catalog / self.CATALOG).write_text(self.WITHOUT_FEATURE, encoding="utf-8")
        _git(repo_with_catalog, "add", self.CATALOG)

        check_set([self.CATALOG])
        assert _run_traceability(monkeypatch) == 0  # 提交通道：集内无测试文件 → 放行

        monkeypatch.delenv(gn.CHECK_SET_ENV)
        assert _run_traceability(monkeypatch) == 1  # 全量：非法标记硬失败 → 红

    def test_the_same_change_caught_by_hook_full_mode(self, repo_with_catalog):
        (repo_with_catalog / self.CATALOG).write_text(self.WITHOUT_FEATURE, encoding="utf-8")
        _git(repo_with_catalog, "add", self.CATALOG)
        gates = pc.classify_lanes([self.CATALOG])["gates"]
        assert "traceability-gate" in gates  # --full 跑的就是这套完整车道（不裁检查集）
