# @feature: FP-0.2.dev_toolkit 开发工具箱技能包 | @vision: V1 可进化 | @ci: python-coverage
"""开发产物治理门禁回归：分类判定注入必红/合规必绿 + 清理脚本 dry-run 安全性。

规则单源 scripts/dev_artifacts_rules.py（真值 docs/working/开发产物治理规则.md），
消费方 scripts/check_dev_artifacts.py（CI 面 tracked 文件）与
scripts/clean_dev_artifacts.py（磁盘面清理+归档）。

断行为口径：
- 分类判定：junk（.bak/字面名兜底）/ expire（超期过程产物）/ 豁免（md 报告、
  archive/ 归档位、任务现场子目录、private/ 个人域）多组输入 + 性质断言
  （age 单调、豁免不随 age 变化）。
- check CLI：注入违例真实仓必红（退出 1 + 清单含目标）、合规样本必绿。
- clean CLI：--dry-run 不删任何文件（执行前后文件集合不变）；--execute 真删
  超期文件、保留期内文件原样。

外部依赖（git 子进程、真实仓库）走真实链路；分类判定为纯函数直测。
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, mod)
    spec.loader.exec_module(mod)
    return mod


_rules = _load("dev_artifacts_rules")
_check = _load("check_dev_artifacts")
_clean = _load("clean_dev_artifacts")

classify_tracked = _rules.classify_tracked
classify_disk = _rules.classify_disk


# ── 分类判定：junk（无用-立即清）─────────────────────────────────────


class TestClassifyTrackedJunk:
    """junk 类多组输入：.bak 与字面名兜底一律红，不随 age 变化。"""

    @pytest.mark.parametrize(
        "rel",
        [
            "docs/working/{{task_id}}_review_report.md",
            "docs/working/{{task_id}}_功能验证报告.md",
            "docs/working/sub/{{task_id}}_双链P1_验证脚本.mjs",
        ],
    )
    def test_literal_template_name_is_junk(self, rel: str) -> None:
        assert classify_tracked(rel, age_days=0.0) == _rules.JUNK

    @pytest.mark.parametrize(
        "rel",
        [
            "docs/working/foo.py.bak",
            "docs/working/tree.bak",
            "docs/working/deep/nest/x.bak_20261101",
        ],
    )
    def test_bak_suffix_is_junk(self, rel: str) -> None:
        assert classify_tracked(rel, age_days=0.0) == _rules.JUNK


# ── 分类判定：expire（超期过程产物，docs/working 顶层散落）──────────


class TestClassifyTrackedExpire:
    """顶层散落过程产物按 age 分档：超线 expire、线内 keep、边界单调。"""

    def test_old_top_level_screenshot_is_expire(self) -> None:
        rel = "docs/working/0adb2ee37f97_A2_灯箱大图.png"
        assert classify_tracked(rel, age_days=_rules.EXPIRE_DAYS_SCREENSHOT + 1) == _rules.EXPIRE

    def test_fresh_top_level_screenshot_is_keep(self) -> None:
        rel = "docs/working/0adb2ee37f97_A2_灯箱大图.png"
        assert classify_tracked(rel, age_days=1.0) == _rules.KEEP

    def test_age_boundary_monotonic(self) -> None:
        """性质断言：age 越大分类越严（keep → expire 单向恶化，不回跳）。"""
        rel = "docs/working/probe_dom.py"
        verdicts = [
            classify_tracked(rel, age_days=a)
            for a in (0, 30, 60, 89, 90, 91, 200)
        ]
        strictness = {_rules.KEEP: 0, _rules.EXPIRE: 1, _rules.JUNK: 2}
        levels = [strictness[v] for v in verdicts]
        assert levels == sorted(levels)
        assert verdicts[3] == _rules.KEEP
        assert verdicts[5] == _rules.EXPIRE

    @pytest.mark.parametrize(
        "rel",
        [
            "docs/working/报告.md",
            "docs/working/xxx_review_report.md",
            "docs/working/INDEX.md",
        ],
    )
    def test_md_reports_never_expire(self, rel: str) -> None:
        assert classify_tracked(rel, age_days=9999) == _rules.KEEP


# ── 分类判定：豁免面 ────────────────────────────────────────────────


class TestClassifyTrackedExempt:
    """archive/ 归档位与任务现场子目录不随 age 违例（豁免不随 age 变化）。"""

    @pytest.mark.parametrize(
        "rel",
        [
            "docs/working/archive/旧方案.md",
            "docs/working/archive/dev_artifacts_20261130/old_shot.png",
            "docs/working/mcp_bridge_shots/navigate_snapshot.txt",
            "docs/working/scene_overlap_shots/red_evidence_gate_run2.txt",
            "docs/working/1cd9c8e6a546_e2e_evidence/verify_run.txt",
            "docs/working/private/resume/resume_zh.html",
            "docs/working/private/resume/.task_runtime/cache/whatever.bin",
        ],
    )
    def test_exempt_paths_stay_keep_regardless_of_age(self, rel: str) -> None:
        for age in (0.0, 1.0, 365.0):
            assert classify_tracked(rel, age_days=age) == _rules.KEEP

    def test_archive_png_never_expire(self) -> None:
        """归档位截图 200 天仍是 keep——归档即终态。"""
        rel = "docs/working/archive/dev_artifacts_20261130/old.png"
        assert classify_tracked(rel, age_days=200) == _rules.KEEP


# ── 磁盘面分类（clean 消费）────────────────────────────────────────


class TestClassifyDisk:
    """tmp/logs/docs/working 三区保留期判定 + private 缓存特例。"""

    def test_tmp_old_file_expire(self) -> None:
        assert classify_disk("tmp/probe.py", age_days=8.0) == _rules.EXPIRE

    def test_tmp_fresh_file_keep(self) -> None:
        assert classify_disk("tmp/probe.py", age_days=2.0) == _rules.KEEP

    def test_logs_old_kernel_log_expire(self) -> None:
        assert classify_disk("logs/kernel.log.2026-11-14", age_days=20.0) == _rules.EXPIRE

    def test_logs_fresh_keep(self) -> None:
        assert classify_disk("logs/kernel.log.2026-11-29", age_days=1.0) == _rules.KEEP

    def test_bak_always_junk_on_disk(self) -> None:
        assert classify_disk("tmp/x.py.bak", age_days=0.0) == _rules.JUNK
        assert classify_disk("docs/working/y.bak", age_days=0.0) == _rules.JUNK

    def test_working_top_level_old_artifact_expire(self) -> None:
        rel = "docs/working/untracked_shot.png"
        assert classify_disk(rel, age_days=120) == _rules.EXPIRE

    def test_working_md_never_expire(self) -> None:
        assert classify_disk("docs/working/any_report.md", age_days=9999) == _rules.KEEP

    def test_private_cache_dir_is_junk_target(self) -> None:
        assert _rules.is_private_cache_dir("docs/working/private/resume/.task_runtime/cache") is True
        assert _rules.is_private_cache_dir("docs/working/private/resume") is False

    def test_private_domain_exempt(self) -> None:
        assert classify_disk("docs/working/private/resume/resume_zh.html", age_days=999) == _rules.KEEP


# ── check CLI：注入必红 / 合规必绿 ──────────────────────────────────
# tracked 文件年龄真值 = git 最后触碰时间（干净检出下 mtime 不可靠，commit
# 日期才是 CI 可判定的机械信号）→ 超期样本用回溯的 GIT_*_DATE 注入。


def _git(repo: Path, *args: str, date: str | None = None) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    if date:
        env["GIT_AUTHOR_DATE"] = date
        env["GIT_COMMITTER_DATE"] = date
    subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, env=env,
    )


def _backdated_iso(days_ago: float) -> str:
    import time
    return time.strftime(
        "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - days_ago * 86400)
    )


@pytest.fixture
def fake_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "docs" / "working").mkdir(parents=True)
    (repo / "docs" / "working" / "keep.md").write_text("ok", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    return repo


def _run_check(repo: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_SCRIPTS / "check_dev_artifacts.py"), "--root", str(repo), *extra],
        capture_output=True, text=True, check=False,
    )


class TestCheckCli:
    def test_clean_repo_passes(self, fake_repo: Path) -> None:
        proc = _run_check(fake_repo)
        assert proc.returncode == 0, proc.stdout + proc.stderr

    def test_literal_template_violation_detected(self, fake_repo: Path) -> None:
        bad = fake_repo / "docs" / "working" / "{{task_id}}_review_report.md"
        bad.write_text("x", encoding="utf-8")
        _git(fake_repo, "add", "-A")
        _git(fake_repo, "commit", "-qm", "bad")
        proc = _run_check(fake_repo)
        assert proc.returncode == 1
        assert "{{task_id}}_review_report.md" in proc.stdout

    def test_bak_violation_detected(self, fake_repo: Path) -> None:
        (fake_repo / "docs" / "working" / "probe.py.bak").write_text("x", encoding="utf-8")
        _git(fake_repo, "add", "-A")
        _git(fake_repo, "commit", "-qm", "bak")
        proc = _run_check(fake_repo)
        assert proc.returncode == 1
        assert "probe.py.bak" in proc.stdout

    def test_expired_top_level_artifact_detected(self, fake_repo: Path) -> None:
        old = fake_repo / "docs" / "working" / "old_shot.png"
        old.write_text("x", encoding="utf-8")
        _git(fake_repo, "add", "-A")
        _git(fake_repo, "commit", "-qm", "old",
             date=_backdated_iso(_rules.EXPIRE_DAYS_SCREENSHOT + 5))
        proc = _run_check(fake_repo)
        assert proc.returncode == 1
        assert "old_shot.png" in proc.stdout

    def test_fresh_top_level_artifact_passes(self, fake_repo: Path) -> None:
        fresh = fake_repo / "docs" / "working" / "new_shot.png"
        fresh.write_text("x", encoding="utf-8")
        _git(fake_repo, "add", "-A")
        _git(fake_repo, "commit", "-qm", "fresh")
        proc = _run_check(fake_repo)
        assert proc.returncode == 0, proc.stdout + proc.stderr

    def test_archive_dir_exempt(self, fake_repo: Path) -> None:
        arch = fake_repo / "docs" / "working" / "archive" / "dev_artifacts_x"
        arch.mkdir(parents=True)
        old = arch / "old.png"
        old.write_text("x", encoding="utf-8")
        stale = __import__("time").time() - 400 * 86400
        os.utime(old, (stale, stale))
        _git(fake_repo, "add", "-A")
        _git(fake_repo, "commit", "-qm", "arch")
        proc = _run_check(fake_repo)
        assert proc.returncode == 0, proc.stdout + proc.stderr


# ── clean CLI：dry-run 不动文件；execute 真删超期、留保鲜期 ─────────


class TestCleanCli:
    def _run_clean(self, repo: Path, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(_SCRIPTS / "clean_dev_artifacts.py"), "--root", str(repo), *extra],
            capture_output=True, text=True, check=False, cwd=repo,
        )

    def _snapshot(self, root: Path) -> set[str]:
        return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}

    def test_dry_run_deletes_nothing_and_lists_targets(self, tmp_path: Path) -> None:
        root = tmp_path / "ws"
        (root / "tmp").mkdir(parents=True)
        (root / "logs").mkdir()
        old = root / "tmp" / "old_probe.py"
        old.write_text("x", encoding="utf-8")
        fresh = root / "tmp" / "fresh_probe.py"
        fresh.write_text("x", encoding="utf-8")
        stale = __import__("time").time() - 30 * 86400
        os.utime(old, (stale, stale))
        before = self._snapshot(root)
        proc = self._run_clean(root, "--tmp-days", "7", "--logs-days", "14")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert self._snapshot(root) == before
        assert "old_probe.py" in proc.stdout
        assert "fresh_probe.py" not in proc.stdout.split("KEEP")[0].split("DELETE")[-1]

    def test_execute_deletes_only_expired(self, tmp_path: Path) -> None:
        root = tmp_path / "ws"
        (root / "tmp").mkdir(parents=True)
        (root / "logs").mkdir()
        old = root / "tmp" / "old_probe.py"
        old.write_text("x", encoding="utf-8")
        stale = __import__("time").time() - 30 * 86400
        os.utime(old, (stale, stale))
        fresh = root / "tmp" / "fresh_probe.py"
        fresh.write_text("x", encoding="utf-8")
        old_log = root / "logs" / "kernel.log.2026-01-01"
        old_log.write_text("x", encoding="utf-8")
        os.utime(old_log, (stale, stale))
        proc = self._run_clean(root, "--execute", "--tmp-days", "7", "--logs-days", "14")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert not old.exists()
        assert not old_log.exists()
        assert fresh.exists()

    def test_execute_removes_bak(self, tmp_path: Path) -> None:
        root = tmp_path / "ws"
        (root / "tmp").mkdir(parents=True)
        bak = root / "tmp" / "probe.py.bak"
        bak.write_text("x", encoding="utf-8")
        proc = self._run_clean(root, "--execute")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert not bak.exists()

    def test_dry_run_reports_size(self, tmp_path: Path) -> None:
        root = tmp_path / "ws"
        (root / "tmp").mkdir(parents=True)
        big = root / "tmp" / "big.bin"
        big.write_bytes(b"x" * 2048)
        stale = __import__("time").time() - 30 * 86400
        os.utime(big, (stale, stale))
        proc = self._run_clean(root, "--execute")
        assert proc.returncode == 0
        assert "2048" in proc.stdout or "2.0KB" in proc.stdout


class TestBranchCoverage:
    """补分支覆盖：非执法域 / private 缓存树分类 / 密钥面 / 根级 fallback /
    检查器 git 故障分支（diff-coverage 门禁要求改动行全绿）。"""

    def test_tracked_outside_working_is_keep(self) -> None:
        assert classify_tracked("docs/guides/x.md", age_days=9999) == _rules.KEEP

    def test_disk_private_cache_tree_is_junk(self) -> None:
        rel = "docs/working/private/resume/.task_runtime/cache/ms-playwright/chrome"
        assert classify_disk(rel, age_days=1.0) == _rules.JUNK

    def test_disk_env_secret_never_deleted(self) -> None:
        """密钥面恒 KEEP：.env/.env.* 磁盘清理永不删（唯一副本不可再生）。"""
        for name in (".env", ".env.backup", ".env.local"):
            assert _rules.is_env_secret(name) is True
            assert classify_disk(name, age_days=9999) == _rules.KEEP

    def test_disk_root_junk_fallback(self) -> None:
        """根级 fallback：非四区路径只按 junk 名判定。"""
        assert classify_disk("somefile.backup", age_days=0.0) == _rules.JUNK
        assert classify_disk("normal.txt", age_days=0.0) == _rules.KEEP

    def test_last_touch_days_fail_closed_on_non_git(self, tmp_path: Path) -> None:
        """非 git 目录 → git log 失败 → SystemExit(1)（fail-closed 不误放行）。"""
        with pytest.raises(SystemExit) as ei:
            _check.last_touch_days(tmp_path)
        assert ei.value.code == 1

    def test_check_non_git_root_fails_closed(self, tmp_path: Path) -> None:
        proc = _run_check(tmp_path)
        assert proc.returncode == 1

    def test_clean_execute_purges_cache_tree_keeps_siblings(self, tmp_path: Path) -> None:
        """private cache 整树删 + 同级个人文件保留（剪枝不下钻误伤）。"""
        root = tmp_path / "ws"
        cache = root / "docs" / "working" / "private" / "resume" / ".task_runtime" / "cache"
        cache.mkdir(parents=True)
        (cache / "blob.bin").write_bytes(b"x" * 4096)
        keep_html = root / "docs" / "working" / "private" / "resume" / "resume.html"
        keep_html.write_text("x", encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(_SCRIPTS / "clean_dev_artifacts.py"),
             "--root", str(root), "--execute"],
            capture_output=True, text=True, check=False, cwd=root,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert not cache.exists()
        assert keep_html.exists()
        assert "task_runtime/cache" in proc.stdout
