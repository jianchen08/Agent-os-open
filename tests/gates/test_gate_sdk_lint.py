# @feature: FP-GATE pre-commit 车道感知 CI 触发器 | @ci: python-coverage
"""sdk-lint 执行壳的行为锁（ADR 2026-12-10-commit-channel-staged-scope）。

用户裁定 2026-12-10：提交时只跑与本次提交相关的检查，不扫整个目录。sdk-lint 原命令
``ruff check .``（cwd=plugins/sdk）整面扫工作区；执行壳在提交通道（检查集旋钮在位）
只把检查集内、索引面上的 SDK Python 文件按暂存内容喂 ruff，全量档仍是原命令。断行为：

- 别人的未跟踪 / 未暂存 SDK 改动不进判定；本次提交带入的违规照拦；判不了不放行；
- 全量档原命令原样（argv + cwd）；ruff 缺失 = 环境错 2，配置没被发现 = 红；
- 两档同一套 ruff 配置发现（真实 ruff：同一份违规探针，两条入口报出的规则码一致）。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import gate_neighborhood as gn  # noqa: E402
import gate_sdk_lint as gsl  # noqa: E402
import ruff_commit_face as rcf  # noqa: E402

_GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t.example"]
CLEAN = "x = 1\n"
_SDK = "plugins/sdk/src/a.py"


@pytest.fixture
def check_set(tmp_path, monkeypatch):
    """写一份检查集并设好旋钮；返回写入函数。"""

    def _write(paths: list[str]) -> None:
        path = gn.dump_check_set(paths, tmp_path)
        monkeypatch.setenv(gn.CHECK_SET_ENV, str(path))

    return _write


@pytest.fixture
def sdk_env(tmp_path, monkeypatch):
    """最小 git 仓 + 可用的假 ruff 环境：返回 (仓根, 喂给 ruff 的 stdin 记录)。

    HEAD 里有一个干净的 SDK 文件 ``plugins/sdk/src/a.py``；ruff 本体与配置发现校验
    是外部依赖，一并替掉（``fed`` 记录每个文件被喂进去的暂存内容）。
    """
    repo = tmp_path / "repo"
    (repo / "plugins" / "sdk" / "src").mkdir(parents=True)
    subprocess.run([*_GIT, "init", "-q"], cwd=repo, check=True, capture_output=True)
    (repo / _SDK).write_text(CLEAN, encoding="utf-8", newline="\n")
    subprocess.run([*_GIT, "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run([*_GIT, "commit", "-qm", "init"], cwd=repo, check=True, capture_output=True)
    fed: list[bytes | None] = []

    def fake_ruff(_args: list[str], stdin: bytes | None = None) -> tuple[str, int]:
        fed.append(stdin)
        return "", 0

    monkeypatch.setattr(gsl, "ROOT", repo)
    monkeypatch.setattr(rcf, "ROOT", repo)
    monkeypatch.setattr(rcf, "resolve_ruff", lambda: ["/native/ruff"])
    monkeypatch.setattr(rcf, "verify_environment", lambda: None)
    monkeypatch.setattr(rcf, "_ruff", fake_ruff)
    return repo, fed


def _stage(repo: Path, rel: str, text: str) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8", newline="\n")
    subprocess.run([*_GIT, "add", rel], cwd=repo, check=True, capture_output=True)


def _one_violation(_args: list[str], stdin: bytes | None = None) -> tuple[str, int]:
    """假 ruff：索引内容面报 1 处违规。"""
    return ("a.py:1:1: F401 unused\n", 1) if stdin is not None else ("", 0)


def _cannot_measure(_args: list[str], stdin: bytes | None = None) -> tuple[str, int | None]:
    """假 ruff：索引内容面起不来（计数 None = 判不了）。"""
    return ("ruff 启动失败\n", None) if stdin is not None else ("", 0)


def test_only_check_set_sdk_files_are_judged_by_index_content(sdk_env, check_set):
    """集外的 SDK 文件、集内的非 SDK 文件、已删除的路径都不扫；集内文件按暂存内容喂。"""
    repo, fed = sdk_env
    (repo / "plugins" / "sdk" / "src" / "untracked.py").write_text("import os\n", encoding="utf-8", newline="\n")
    (repo / _SDK).write_text("import os\n", encoding="utf-8", newline="\n")  # 未暂存改坏
    check_set([_SDK, "plugins/sdk/src/untracked.py", "scripts/c.py", "plugins/sdk/src/gone.py"])
    assert gsl.main() == 0
    assert fed == [CLEAN.encode()]


def test_staged_violation_is_red(sdk_env, check_set, monkeypatch, capsys):
    repo, _ = sdk_env
    _stage(repo, _SDK, "import os\n")
    monkeypatch.setattr(rcf, "_ruff", _one_violation)
    check_set([_SDK])
    assert gsl.main() == 1
    assert "1 处 ruff 违规" in capsys.readouterr().out


def test_unmeasurable_scan_is_red_not_zero(sdk_env, check_set, monkeypatch):
    """ruff 起不来 = 判不了：不得合成零违规放行。"""
    _repo, _ = sdk_env
    monkeypatch.setattr(rcf, "_ruff", _cannot_measure)
    check_set([_SDK])
    assert gsl.main() == 1


def test_unreadable_check_set_is_red(sdk_env, monkeypatch):
    _repo, _ = sdk_env
    monkeypatch.setenv(gn.CHECK_SET_ENV, str(_repo / "nope.txt"))
    assert gsl.main() == 1


def test_full_mode_runs_the_legacy_command(sdk_env, monkeypatch):
    """旋钮不在位（CI / 手动 / 全量档）：仍是 ``ruff check .``，cwd=plugins/sdk，退出码原样透传。"""
    repo, _ = sdk_env
    monkeypatch.delenv(gn.CHECK_SET_ENV, raising=False)
    seen: dict[str, object] = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen["argv"] = argv
        seen["cwd"] = kwargs["cwd"]
        return subprocess.CompletedProcess(argv, 7)

    monkeypatch.setattr(gsl.subprocess, "run", fake_run)
    assert gsl.main() == 7
    assert seen["argv"] == ["/native/ruff", "check", "."]
    assert Path(str(seen["cwd"])) == repo / "plugins" / "sdk"


@pytest.mark.parametrize("commit_channel", [True, False], ids=["commit-channel", "full"])
def test_missing_ruff_is_env_error(sdk_env, monkeypatch, commit_channel):
    """ruff 不在环境里 = 环境错 2（run_gates 记 skipped），两档同口径。"""
    _repo, _ = sdk_env
    if not commit_channel:
        monkeypatch.delenv(gn.CHECK_SET_ENV, raising=False)

    def _nowhere() -> list[str]:
        raise rcf.RuffUnavailable("解析不到同平台的 ruff 可执行文件")

    monkeypatch.setattr(rcf, "resolve_ruff", _nowhere)
    assert gsl.main() == 2


def test_config_not_discovered_is_red(sdk_env, check_set, monkeypatch):
    """ruff 在位但仓内 lint 配置没被发现 = 规则集会静默退化，判红不放行。"""
    _repo, _ = sdk_env
    check_set([_SDK])
    monkeypatch.setattr(rcf, "verify_environment", lambda: "ruff 没有发现仓内 lint 配置")
    assert gsl.main() == 1


_PROBE = "import sys\nimport os\n\n\ndef BadName(x=[]):\n    return os.path.dirname(sys.argv[0])\n"


@pytest.mark.skipif(shutil.which("ruff") is None, reason="环境无 ruff")
def test_both_entries_discover_the_same_ruff_config():
    """真实 ruff：同一段违规探针，原命令入口（cwd=plugins/sdk 的相对路径）与暂存面入口
    （cwd=仓根的绝对路径）报出的规则码一致——SDK 自己的 [tool.ruff] 在两条入口下都被发现。"""
    ruff = rcf.resolve_ruff()
    rel = "src/agentos_plugin_sdk/__probe__.py"
    legacy = subprocess.run(
        [*ruff, "check", "--output-format", "json", "--stdin-filename", rel, "-"],
        cwd=REPO_ROOT / "plugins" / "sdk",
        input=_PROBE.encode(),
        capture_output=True,
        check=False,
    )
    staged = subprocess.run(
        [*ruff, "check", "--output-format", "json", "--stdin-filename", str(REPO_ROOT / "plugins" / "sdk" / rel), "-"],
        cwd=REPO_ROOT,
        input=_PROBE.encode(),
        capture_output=True,
        check=False,
    )
    legacy_codes = {item["code"] for item in json.loads(legacy.stdout)}
    staged_codes = {item["code"] for item in json.loads(staged.stdout)}
    assert legacy_codes, "探针本身必须报违规，否则本例无区分度"
    assert "B006" in legacy_codes, "SDK 自己的 [tool.ruff]（select 含 B）没被发现"
    assert staged_codes == legacy_codes


@pytest.mark.skipif(shutil.which("ruff") is None, reason="环境无 ruff")
def test_real_repo_tracked_sdk_files_pass_in_commit_channel(tmp_path, monkeypatch):
    """真实依赖一例：真实仓全部已跟踪 SDK Python 文件（索引内容）在提交通道口径下零违规。"""
    tracked = subprocess.run(
        ["git", "ls-files", "-z", "--", "plugins/sdk/"], cwd=REPO_ROOT, capture_output=True, check=False
    ).stdout
    paths = [p for p in tracked.decode("utf-8").split("\0") if p.endswith(".py")]
    assert len(paths) > 10, "真实仓 SDK 文件面异常"
    monkeypatch.setenv(gn.CHECK_SET_ENV, str(gn.dump_check_set(paths, tmp_path)))
    proc = subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "gate_sdk_lint.py")], capture_output=True, text=True, encoding="utf-8", check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
