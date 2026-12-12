# @feature: FP-0.2.一 插件协议 venv 供给归层 uv 插件（刀1） | @ci: python-coverage
"""uv_provision 插件行为契约测试（刀1）。

设计真值：docs/working/插件venv供给归层uv插件方案_20261128.md（D1/D3/D4 + 合宿语义）。
验证口径：装机版维护轮配方 §4⑥（pyvenv.cfg home=包内 prereqs/python、SDK editable=
安装仓 resources/plugins/sdk/src、junction 归零、venv 内零主仓路径引用）。

fixture 插件全部临时目录自造，不依赖真实 105 插件面。构建执行体经 runner 注入
（真实 uv 仅在 test_real_uv_chain 使用，uv 缺席环境显式跳过）；时序用 fake clock。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_DIR = Path(__file__).resolve().parent

if str(_DIR) not in sys.path:
    sys.path.insert(0, str(_DIR))

from uv_provision_core import (  # noqa: E402
    ACTIVE_VENV_NAME,
    FINGERPRINT_MARKER_NAME,
    HOST_DIR_NAME,
    PROVISION_FIELD,
    REGISTRY_DIR_NAME,
    ProvisionService,
    RetryBackoff,
    UvBuildError,
    build_sync_args,
    containment_report,
    containment_violation,
    derive_provision_decl,
    enumerate_provision_targets,
    find_host_dir,
    interpreter_layout,
    lock_sha256,
    make_fake_interpreter,
    provision_fingerprint,
    registry_root_from_env,
)
from uv_provision_batch import main as cli_main  # noqa: E402
from uv_provision_batch import run_batch  # noqa: E402

# ── fixture 基建 ──────────────────────────────────────────────────────

LOCK_V1 = """version = 1
requires-python = ">=3.11"

[[package]]
name = "example-dep-a"
version = "1.0.0"
"""

LOCK_V2 = """version = 1
requires-python = ">=3.11"

[[package]]
name = "example-dep-b"
version = "2.0.0"
"""


class FakeClock:
    """受控时钟（时序测试铁律：禁真实墙钟绝对值）。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeRunner:
    """构建执行体替身：记录 BuildRequest，并在目标 venv 落点造出解释器布局
    （与真实 uv 产物同构——真实 uv 在 Windows 写 Scripts/python.exe）。
    可对指定 project_dir 注入失败。"""

    def __init__(self, fail_projects: set[str] | None = None) -> None:
        self.requests: list = []
        self.fail_projects = fail_projects or set()

    def __call__(self, request) -> None:
        self.requests.append(request)
        if str(request.project_dir) in self.fail_projects:
            raise UvBuildError("uv sync 失败（exit 1）: 模拟构建失败")
        make_fake_interpreter(Path(request.target_dir))


@pytest.fixture
def workspace(tmp_path: Path):
    """(插件根, 用户根, 服务注入件) 三件套；env 只含测试自造键，不漏机器环境。"""
    plugins_root = tmp_path / "plugins" / "shared"
    plugins_root.mkdir(parents=True)
    user_root = tmp_path / "user_root"
    user_root.mkdir()
    clock = FakeClock()
    runner = FakeRunner()
    backoff = RetryBackoff(base_seconds=30.0, factor=2.0, max_seconds=600.0, clock=clock)
    env = {"AGENTOS_USER_ROOT": str(user_root)}
    service = ProvisionService(env=env, runner=runner, backoff=backoff, clock=clock, timeout_secs=60)
    return {
        "plugins_root": plugins_root,
        "user_root": user_root,
        "clock": clock,
        "runner": runner,
        "backoff": backoff,
        "env": env,
        "service": service,
    }


def make_plugin(
    root: Path,
    plugin_id: str,
    *,
    provision: str | None,
    lock_content: str | None = None,
) -> Path:
    """自造 fixture 插件目录：plugin.json（可选 provision 字段）+ 可选 uv.lock。"""
    pdir = root / plugin_id
    pdir.mkdir(parents=True, exist_ok=True)
    manifest: dict = {
        "id": plugin_id,
        "name": plugin_id,
        "version": "0.1.0",
        "plugin_type": "system",
        "language": "python",
        "host_type": "sidecar",
        "entry": "python server.py",
    }
    if provision is not None:
        manifest[PROVISION_FIELD] = provision
    (pdir / "plugin.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    if lock_content is not None:
        # newline=""：禁平台换行平移——缓存键=文件字节 sha256，测试与服务端
        # 必须看到同一字节面（write_text 缺省 \n→\r\n 会让 hash 错位）。
        (pdir / "uv.lock").write_text(lock_content, encoding="utf-8", newline="")
    return pdir


def key_dir_of(user_root: Path, plugin_id: str, lock_text: str) -> Path:
    digest = lock_sha256(lock_text.encode("utf-8"))
    return user_root / REGISTRY_DIR_NAME / plugin_id / digest


def active_venv_of(user_root: Path, plugin_id: str) -> Path:
    """active venv 落位（刀3 迁移后）= `<registry>/<id>/.venv`（用户空间，
    旧卸载器只删安装目录 → venv 本体免删除税）。"""
    return user_root / REGISTRY_DIR_NAME / plugin_id / ACTIVE_VENV_NAME


# ── 契约1：manifest 声明面 ────────────────────────────────────────────


class TestManifestContract:
    def test_plugin_json_declares_provision_service_face(self) -> None:
        """plugin.json 存在且声明 provision 能力面（服务形态）：id 对齐平铺惯例、
        服务名带命名空间、形态假设标注在 description。"""
        raw = json.loads((_DIR / "plugin.json").read_text(encoding="utf-8"))
        assert raw["id"] == "uv_provision"
        assert raw["plugin_type"] == "system", "服务形态（非管道步骤）：供给是基础设施动作"
        services = {s["name"] for s in raw["capabilities"]["services"]}
        assert "uv_provision.provision" in services
        assert "uv_provision.status" in services
        # 形态假设显式标注（任务书要求注释标注假设）
        assert "服务形态" in raw["description"]

    def test_pure_service_no_llm_tools(self) -> None:
        """纯服务形态：capabilities.tools 为空 → 无 tool_ids 登记需求。"""
        raw = json.loads((_DIR / "plugin.json").read_text(encoding="utf-8"))
        assert raw["capabilities"]["tools"] == []


# ── 契约1消费面：provision 字段语义 ──────────────────────────────────


class TestProvisionFieldSemantics:
    def test_missing_field_is_noop(self, workspace) -> None:
        """缺省=无 venv 需求（stdlib-only 零动作）。"""
        pdir = make_plugin(workspace["plugins_root"], "stdlib_only", provision=None)
        result = workspace["service"].provision("stdlib_only", pdir)
        assert result["outcome"] == "noop"
        assert workspace["runner"].requests == []
        assert not list((workspace["user_root"] / REGISTRY_DIR_NAME).glob("*"))

    def test_unknown_field_value_fails_loudly(self, workspace) -> None:
        """未知声明值=明确错误（禁静默吞）。与缺省输入有区分度。"""
        pdir = make_plugin(workspace["plugins_root"], "weird", provision="cargo")
        result = workspace["service"].provision("weird", pdir)
        assert result["outcome"] == "failed"
        assert "cargo" in result["error"]
        assert workspace["runner"].requests == []


# ── 契约2：uv.lock 唯一依赖契约 ──────────────────────────────────────


class TestLockContract:
    def test_missing_lock_refuses_build(self, workspace) -> None:
        pdir = make_plugin(workspace["plugins_root"], "no_lock", provision="uv", lock_content=None)
        result = workspace["service"].provision("no_lock", pdir)
        assert result["outcome"] == "failed"
        assert "uv.lock" in result["error"], "错误须指明锁文件缺口"
        assert workspace["runner"].requests == [], "拒构建=零构建动作"
        assert not (workspace["user_root"] / REGISTRY_DIR_NAME / "no_lock").exists()

    def test_build_argv_is_frozen_only(self, workspace) -> None:
        """构建契约：--frozen 恒带（锁真值+离线必 frozen，venv_provision.rs 同源）；
        wheelhouse 在位时离线双旗 --no-index --find-links。"""
        args_plain = build_sync_args(Path("/proj"), wheelhouse=None)
        assert "--frozen" in args_plain
        assert "--no-index" not in args_plain
        args_wh = build_sync_args(Path("/proj"), wheelhouse=Path("/wh"))
        assert "--frozen" in args_wh
        pos = args_wh.index("--no-index")
        assert args_wh[pos + 1] == "--find-links"
        assert args_wh[pos + 2] == str(Path("/wh"))


# ── 契约4：缓存键化（D3）────────────────────────────────────────────


class TestCacheKeying:
    def test_first_build_creates_registry_key_and_copies_out(self, workspace) -> None:
        pdir = make_plugin(workspace["plugins_root"], "fresh_a", provision="uv", lock_content=LOCK_V1)
        result = workspace["service"].provision("fresh_a", pdir)
        assert result["outcome"] == "built"
        kdir = key_dir_of(workspace["user_root"], "fresh_a", LOCK_V1)
        assert interpreter_layout(kdir).is_file(), "构建产物入登记处（缓存回写）"
        active = active_venv_of(workspace["user_root"], "fresh_a")
        assert interpreter_layout(active).is_file(), "venv 本体落用户空间登记处 active 位"
        assert not (pdir / ".venv").exists(), "安装目录零 venv 残留（升级删除税退役）"
        # 构建契约性质：重定向登记处 + frozen + uv 可执行注入点（包内 uv.exe）
        req = workspace["runner"].requests[0]
        assert req.program == "uv", "缺省从 PATH 取 uv（electron 前置包内副本）"
        assert "--frozen" in req.argv
        assert Path(req.env["UV_PROJECT_ENVIRONMENT"]) == kdir
        assert Path(req.target_dir) == kdir

    def test_same_lock_second_call_hits_cache_zero_build(self, workspace) -> None:
        pdir = make_plugin(workspace["plugins_root"], "cache_a", provision="uv", lock_content=LOCK_V1)
        assert workspace["service"].provision("cache_a", pdir)["outcome"] == "built"
        # 摧毁 active 位副本，模拟重装后首启（用户空间 venv 缺失形态）
        shutil.rmtree(active_venv_of(workspace["user_root"], "cache_a"))
        kdir = key_dir_of(workspace["user_root"], "cache_a", LOCK_V1)
        result = workspace["service"].provision("cache_a", pdir)
        assert result["outcome"] == "hit"
        assert len(workspace["runner"].requests) == 1, "命中=零 uv sync 调用"
        assert interpreter_layout(active_venv_of(workspace["user_root"], "cache_a")).is_file(), "命中后实体在位"
        assert not kdir.exists(), "整树物理搬入：缓存键目录迁移出清（非拷贝残留）"
        assert "hit" in workspace["service"].status("cache_a")["states"]

    def test_cache_consumed_by_hit_then_rebuild_restores_cache(self, workspace) -> None:
        """搬入出清缓存后 venv 再损 → 重建回写缓存（缓存键复位）。"""
        pdir = make_plugin(workspace["plugins_root"], "rebuy_a", provision="uv", lock_content=LOCK_V1)
        assert workspace["service"].provision("rebuy_a", pdir)["outcome"] == "built"
        shutil.rmtree(active_venv_of(workspace["user_root"], "rebuy_a"))
        assert workspace["service"].provision("rebuy_a", pdir)["outcome"] == "hit", "命中搬入"
        kdir = key_dir_of(workspace["user_root"], "rebuy_a", LOCK_V1)
        assert not kdir.exists(), "搬入即缓存出清"
        shutil.rmtree(active_venv_of(workspace["user_root"], "rebuy_a"))
        result = workspace["service"].provision("rebuy_a", pdir)
        assert result["outcome"] == "built"
        assert len(workspace["runner"].requests) == 2, "缓存空 → 重建"
        assert interpreter_layout(kdir).is_file(), "重建成功回写缓存"

    def test_broken_local_venv_self_heals_from_cache(self, workspace) -> None:
        """残缺 active venv（目录在解释器缺）≠可用：走缓存复愈（装机半供给实证形态）。"""
        pdir = make_plugin(workspace["plugins_root"], "half_a", provision="uv", lock_content=LOCK_V1)
        assert workspace["service"].provision("half_a", pdir)["outcome"] == "built"
        interpreter_layout(active_venv_of(workspace["user_root"], "half_a")).unlink()
        result = workspace["service"].provision("half_a", pdir)
        assert result["outcome"] == "hit"
        assert interpreter_layout(active_venv_of(workspace["user_root"], "half_a")).is_file()

    def test_stale_venv_without_marker_never_skips(self, workspace) -> None:
        """外来/陈旧 venv（解释器在位但无指纹 marker）≠可信任对账面：绝不判
        skip，走重建路径（增量判定的防假阳对照面——装机目录级安装后 venv 全缺
        或半残的实证形态，presence-only 短路正是被否的旧病）。"""
        pdir = make_plugin(workspace["plugins_root"], "stale_a", provision="uv", lock_content=LOCK_V1)
        make_fake_interpreter(active_venv_of(workspace["user_root"], "stale_a"))
        result = workspace["service"].provision("stale_a", pdir)
        assert result["outcome"] != "skip"
        assert result["outcome"] == "built"
        assert len(workspace["runner"].requests) == 1, "漂移/外来 venv 必走构建"


class TestIncrementalSkip:
    """刀1 增量判定：健康 .venv + 指纹（pyproject+uv.lock 内容 hash）一致 →
    skip 零动作；指纹变/不健康/缺失 → 重建（2026-12-08 用户裁定）。"""

    def test_healthy_venv_matching_fingerprint_skips_zero_build(self, workspace) -> None:
        pdir = make_plugin(workspace["plugins_root"], "skip_a", provision="uv", lock_content=LOCK_V1)
        assert workspace["service"].provision("skip_a", pdir)["outcome"] == "built"
        built_count = len(workspace["runner"].requests)
        result = workspace["service"].provision("skip_a", pdir)
        assert result["outcome"] == "skip"
        assert len(workspace["runner"].requests) == built_count, "skip=零 uv sync 调用"
        assert workspace["service"].status("skip_a")["states"][-1] == "skip"
        assert result["venv_dir"] == str(active_venv_of(workspace["user_root"], "skip_a"))

    def test_pyproject_change_with_same_lock_rehits_cache_and_restamps(self, workspace) -> None:
        """指纹覆盖 pyproject：lock 不变而 pyproject 变 → 指纹漂移不 skip，
        但缓存键（lock hash）未变 → 命中复用零构建 + marker 换新指纹（下一轮
        恢复 skip）。"""
        pdir = make_plugin(workspace["plugins_root"], "ppdrift_a", provision="uv", lock_content=LOCK_V1)
        assert workspace["service"].provision("ppdrift_a", pdir)["outcome"] == "built"
        (pdir / "pyproject.toml").write_text('[project]\nname = "ppdrift-a-x"\n', encoding="utf-8", newline="")
        result = workspace["service"].provision("ppdrift_a", pdir)
        assert result["outcome"] != "skip"
        assert result["outcome"] == "hit", "lock 未变 → 缓存复用，不重建"
        assert len(workspace["runner"].requests) == 1, "pyproject 单独漂移=零 uv sync"
        assert workspace["service"].provision("ppdrift_a", pdir)["outcome"] == "skip", "marker 已换新指纹"

    def test_fingerprint_covers_both_files_bytewise(self, tmp_path: Path) -> None:
        """指纹性质：任一文件字节变化 → 指纹变；双文件不变 → 指纹稳定。"""
        a = tmp_path / "a"
        a.mkdir()
        (a / "pyproject.toml").write_text("[project]\n", encoding="utf-8", newline="")
        (a / "uv.lock").write_text(LOCK_V1, encoding="utf-8", newline="")
        base = provision_fingerprint(a)
        assert provision_fingerprint(a) == base, "同字节面指纹稳定"
        (a / "uv.lock").write_text(LOCK_V2, encoding="utf-8", newline="")
        assert provision_fingerprint(a) != base, "lock 变 → 指纹变"
        b = tmp_path / "b"
        b.mkdir()
        (b / "pyproject.toml").write_text("[project]\n", encoding="utf-8", newline="")
        (b / "uv.lock").write_text(LOCK_V1, encoding="utf-8", newline="")
        assert provision_fingerprint(b) == base, "同内容异目录指纹一致"
        assert provision_fingerprint(tmp_path / "empty") != base, "双缺≠有契约（防跨态碰撞）"

    def test_skip_result_reports_fingerprint(self, workspace) -> None:
        pdir = make_plugin(workspace["plugins_root"], "skipfp_a", provision="uv", lock_content=LOCK_V1)
        workspace["service"].provision("skipfp_a", pdir)
        result = workspace["service"].provision("skipfp_a", pdir)
        assert result["fingerprint"] == provision_fingerprint(pdir)

    def test_hash_drift_rebuilds_new_key_and_cleans_old(self, workspace) -> None:
        pdir = make_plugin(workspace["plugins_root"], "drift_a", provision="uv", lock_content=LOCK_V1)
        assert workspace["service"].provision("drift_a", pdir)["outcome"] == "built"
        old_key = key_dir_of(workspace["user_root"], "drift_a", LOCK_V1)
        # lock 变更（hash 漂移）——同 make_plugin：newline="" 禁换行平移
        (pdir / "uv.lock").write_text(LOCK_V2, encoding="utf-8", newline="")
        result = workspace["service"].provision("drift_a", pdir)
        assert result["outcome"] == "built"
        assert len(workspace["runner"].requests) == 2, "漂移=重建"
        new_key = key_dir_of(workspace["user_root"], "drift_a", LOCK_V2)
        assert interpreter_layout(new_key).is_file(), "新键入册"
        assert not old_key.exists(), "旧键清理"
        siblings = {child.name for child in (workspace["user_root"] / REGISTRY_DIR_NAME / "drift_a").iterdir()}
        assert siblings == {new_key.name, ACTIVE_VENV_NAME}, "登记处只留现役键+active 位"
        assert interpreter_layout(active_venv_of(workspace["user_root"], "drift_a")).is_file(), \
            "旧键清理不得误删 active 位 venv"

    def test_registry_env_resolution(self, tmp_path) -> None:
        """登记处落点双源：AGENTOS_PLUGIN_VENVS_DIR 显式覆盖 > USER_ROOT/plugin-venvs；
        双缺=不可用（零回落，ADR 2026-11-07 同口径）。"""
        user_root = tmp_path / "u"
        override = tmp_path / "custom_reg"
        assert registry_root_from_env({"AGENTOS_USER_ROOT": str(user_root)}) == (user_root / REGISTRY_DIR_NAME)
        assert (
            registry_root_from_env(
                {
                    "AGENTOS_USER_ROOT": str(user_root),
                    "AGENTOS_PLUGIN_VENVS_DIR": str(override),
                }
            )
            == override
        )
        assert registry_root_from_env({}) is None
        assert registry_root_from_env({"AGENTOS_USER_ROOT": "  "}) is None, "空白值视同未设"

    def test_registry_unavailable_fails_clearly(self, workspace) -> None:
        pdir = make_plugin(workspace["plugins_root"], "noreg_a", provision="uv", lock_content=LOCK_V1)
        svc = ProvisionService(env={}, runner=workspace["runner"], clock=workspace["clock"])
        result = svc.provision("noreg_a", pdir)
        assert result["outcome"] == "failed"
        assert "登记处" in result["error"]
        assert workspace["runner"].requests == []


# ── 契约3：合宿免建 ──────────────────────────────────────────────────


class TestSharedHost:
    def test_member_with_host_venv_verifies_without_build(self, workspace) -> None:
        root = workspace["plugins_root"]
        host = root / "_host"
        host.mkdir()
        make_fake_interpreter(host / ".venv")
        pdir = make_plugin(root, "member_ok", provision="shared-host")
        result = workspace["service"].provision("member_ok", pdir)
        assert result["outcome"] == "shared_host_ok"
        assert result["host_dir"] == str(host)
        assert workspace["runner"].requests == [], "免建=零构建"
        assert not (pdir / ".venv").exists(), "合宿成员永不单独建 venv"

    def test_member_with_registry_host_venv_verifies(self, workspace) -> None:
        """装机态（刀3 迁移后）：`_host` 共享 venv 落用户空间登记处
        `<registry>/_host/.venv`，成员校验认它（插件树 `_host` 缺 .venv 不再
        判 HOST_VENV_MISSING 形失败）。"""
        root = workspace["plugins_root"]
        host = root / "_host"
        host.mkdir()
        reg_host_venv = workspace["user_root"] / REGISTRY_DIR_NAME / HOST_DIR_NAME / ACTIVE_VENV_NAME
        make_fake_interpreter(reg_host_venv)
        pdir = make_plugin(root, "member_reg", provision="shared-host")
        result = workspace["service"].provision("member_reg", pdir)
        assert result["outcome"] == "shared_host_ok", result
        assert result["host_dir"] == str(reg_host_venv.parent), "校验落到登记处共享 venv"
        assert workspace["runner"].requests == []

    def test_member_without_host_venv_fails_without_build(self, workspace) -> None:
        root = workspace["plugins_root"]
        (root / "_host").mkdir()
        pdir = make_plugin(root, "member_bad", provision="shared-host")
        result = workspace["service"].provision("member_bad", pdir)
        assert result["outcome"] == "failed"
        assert "_host" in result["error"]
        assert workspace["runner"].requests == [], "缺共享 venv 也不得替成员建"
        assert not (pdir / ".venv").exists()

    def test_find_host_dir_probes_upward(self, tmp_path) -> None:
        base = tmp_path / "grp"
        member = base / "m1"
        member.mkdir(parents=True)
        assert find_host_dir(member) is None, "_host 缺席=None"
        (base / "_host").mkdir()
        assert find_host_dir(member) == base / "_host"

    def test_member_without_any_host_dir_fails(self, workspace) -> None:
        """双源全缺（对照面：插件树无 `_host` 目录、登记处亦无 `_host/.venv`）。"""
        root = workspace["plugins_root"]
        pdir = make_plugin(root, "member_nohost", provision="shared-host")
        result = workspace["service"].provision("member_nohost", pdir)
        assert result["outcome"] == "failed"
        assert "共享宿主 venv 不在位" in result["error"]

    def test_explicit_roots_happy_path(self, workspace) -> None:
        """构造注入 python_roots：fake venv home（=登记处键目录）在登记处根下
        → 校验通过（覆盖注入根集分支）。"""
        pdir = make_plugin(workspace["plugins_root"], "roots_ok", provision="uv", lock_content=LOCK_V1)
        import uv_provision_core as uvc

        svc = ProvisionService(
            env=workspace["env"],
            runner=workspace["runner"],
            clock=workspace["clock"],
            python_roots=[str(workspace["user_root"] / uvc.REGISTRY_DIR_NAME)],
        )
        result = svc.provision("roots_ok", pdir)
        assert result["outcome"] == "built", result
        assert result["containment"]["python_home"]["ok"] is True, "注入根集生效"


# ── 契约6：失败语义与退避 ────────────────────────────────────────────


class TestFailureBackoff:
    def test_build_failure_reports_plugin_and_reason(self, workspace) -> None:
        root = workspace["plugins_root"]
        pdir = make_plugin(root, "fail_a", provision="uv", lock_content=LOCK_V1)
        svc = ProvisionService(
            env=workspace["env"],
            runner=FakeRunner(fail_projects={str(pdir)}),
            backoff=workspace["backoff"],
            clock=workspace["clock"],
        )
        result = svc.provision("fail_a", pdir)
        assert result["outcome"] == "failed"
        assert "fail_a" in result["error"], "错误含插件 id"
        assert "模拟构建失败" in result["error"], "错误含原因"
        # 失败不留半成品缓存（半供给 venv 不得伪装成缓存）
        assert not key_dir_of(workspace["user_root"], "fail_a", LOCK_V1).exists()

    def test_backoff_blocks_immediate_retry_then_allows(self, workspace) -> None:
        root = workspace["plugins_root"]
        pdir = make_plugin(root, "back_a", provision="uv", lock_content=LOCK_V1)
        clock = workspace["clock"]
        runner = FakeRunner(fail_projects={str(pdir)})
        svc = ProvisionService(env=workspace["env"], runner=runner, backoff=workspace["backoff"], clock=clock)
        assert svc.provision("back_a", pdir)["outcome"] == "failed"
        first_window = workspace["backoff"].seconds_until_retry("back_a")
        assert first_window > 0
        # 退避窗内再请求：拒绝轰炸，零新增构建动作
        clock.advance(1.0)
        result = svc.provision("back_a", pdir)
        assert result["outcome"] == "failed"
        assert "退避" in result["error"]
        assert len(runner.requests) == 1, "退避窗内零新增构建"
        assert "building" not in svc.status("back_a")["states"][1:], "窗内无第二轮 building"
        # 窗外：允许重试（新一轮 building 发生）
        clock.advance(first_window + 1.0)
        runner.fail_projects = set()
        result = svc.provision("back_a", pdir)
        assert result["outcome"] == "built"
        assert len(runner.requests) == 2

    def test_backoff_window_grows_exponentially(self, workspace) -> None:
        clock = workspace["clock"]
        backoff = workspace["backoff"]
        backoff.record_failure("p")
        w1 = backoff.seconds_until_retry("p")
        assert w1 == pytest.approx(30.0), "首败窗口=base"
        clock.advance(w1 + 0.1)
        backoff.record_failure("p")
        w2 = backoff.seconds_until_retry("p")
        assert w2 == pytest.approx(60.0), "指数退避：窗口随连败增长（base*factor）"
        clock.advance(w2 + 0.1)
        backoff.record_failure("p")
        assert backoff.seconds_until_retry("p") == pytest.approx(120.0)
        clock.advance(backoff.max_seconds * 10)
        backoff.record_failure("p")
        assert backoff.seconds_until_retry("p") <= backoff.max_seconds, "封顶"


# ── 契约4：自包含校验（配方 §4⑥ 口径）───────────────────────────────


class TestSelfContainment:
    def _fixture_venv(self, vdir: Path, home: str, editable_target: str | None) -> Path:
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / "pyvenv.cfg").write_text(f"home = {home}\n", encoding="utf-8")
        sp = vdir / "Lib" / "site-packages"
        sp.mkdir(parents=True)
        if editable_target is not None:
            (sp / "__editable__.agentos_plugin_sdk-0.2.2.pth").write_text(editable_target + "\n", encoding="utf-8")
        return vdir

    def test_good_venv_passes(self, tmp_path) -> None:
        bundled_python = tmp_path / "prereqs" / "python"
        bundled_python.mkdir(parents=True)
        sdk_src = tmp_path / "resources" / "plugins" / "sdk" / "src"
        sdk_src.mkdir(parents=True)
        vdir = self._fixture_venv(tmp_path / "venv_good", str(bundled_python), str(sdk_src))
        report = containment_report(vdir, python_roots=[str(bundled_python)], editable_roots=[str(sdk_src)])
        assert report["junction_free"]["ok"] is True
        assert report["python_home"]["ok"] is True
        assert report["editable_refs"]["ok"] is True

    def test_main_repo_refs_are_flagged(self, tmp_path) -> None:
        """主仓路径引用（pyvenv.cfg home 或 editable 指向禁区）必须被点名。"""
        bundled_python = tmp_path / "prereqs" / "python"
        bundled_python.mkdir(parents=True)
        sdk_src = tmp_path / "resources" / "plugins" / "sdk" / "src"
        sdk_src.mkdir(parents=True)
        main_repo = tmp_path / "main_repo_dev_checkout"
        # home 指向主仓检出（非包内 python）
        vdir = self._fixture_venv(tmp_path / "venv_home_bad", str(main_repo / "py"), str(sdk_src))
        report = containment_report(vdir, python_roots=[str(bundled_python)], editable_roots=[str(sdk_src)])
        assert report["python_home"]["ok"] is False
        assert main_repo.as_posix() in report["python_home"]["reason"]
        # editable 指向主仓
        vdir2 = self._fixture_venv(tmp_path / "venv_ed_bad", str(bundled_python), str(main_repo / "sdk" / "src"))
        report2 = containment_report(vdir2, python_roots=[str(bundled_python)], editable_roots=[str(sdk_src)])
        assert report2["editable_refs"]["ok"] is False
        assert report2["editable_refs"]["offenders"], "违例引用逐条点名"

    def test_junction_root_is_flagged(self, tmp_path) -> None:
        """junction/symlink 寄生=违例（2026-11-09 裁定的机械执法面）。"""
        real = tmp_path / "real-venv-target"
        real.mkdir()
        self._fixture_venv(real, str(tmp_path), None)
        link = tmp_path / "linked-venv"
        created = False
        if sys.platform == "win32":
            proc = subprocess.run(
                ["cmd", "/C", "mklink", "/J", str(link), str(real)],
                capture_output=True,
                check=False,
            )
            created = proc.returncode == 0 and link.exists()
        else:
            try:
                link.symlink_to(real, target_is_directory=True)
                created = True
            except OSError:
                created = False
        assert created, "测试基建：junction/symlink 创建须成功"
        report = containment_report(link)
        assert report["junction_free"]["ok"] is False

    def test_missing_pyvenv_cfg_reported(self, tmp_path) -> None:
        vdir = tmp_path / "venv_bare"
        vdir.mkdir()
        report = containment_report(vdir)
        assert report["python_home"]["ok"] is False

    def test_service_flow_produces_junction_free_real_dir(self, workspace) -> None:
        pdir = make_plugin(workspace["plugins_root"], "real_a", provision="uv", lock_content=LOCK_V1)
        assert workspace["service"].provision("real_a", pdir)["outcome"] == "built"
        report = containment_report(active_venv_of(workspace["user_root"], "real_a"))
        assert report["junction_free"]["ok"] is True, "实体落位=零 junction"


# ── 契约5：四态可观测 ────────────────────────────────────────────────


class TestObservability:
    def test_four_states_observable_in_ledger(self, workspace) -> None:
        root = workspace["plugins_root"]
        pdir = make_plugin(root, "obs_a", provision="uv", lock_content=LOCK_V1)
        runner = FakeRunner(fail_projects={str(pdir)})
        clock = workspace["clock"]
        svc = ProvisionService(env=workspace["env"], runner=runner, backoff=workspace["backoff"], clock=clock)
        assert svc.provision("obs_a", pdir)["outcome"] == "failed"
        runner.fail_projects = set()
        clock.advance(workspace["backoff"].seconds_until_retry("obs_a") + 1.0)
        assert svc.provision("obs_a", pdir)["outcome"] == "built"
        shutil.rmtree(active_venv_of(workspace["user_root"], "obs_a"))
        assert svc.provision("obs_a", pdir)["outcome"] == "hit"
        st = svc.status("obs_a")
        for state in ("building", "copying", "hit", "failed"):
            assert state in st["states"], f"四态须可查询：缺 {state}"
        assert svc.status()["obs_a"]["states"] == st["states"], "全量查询可用"

    def test_events_carry_plugin_context(self, workspace) -> None:
        pdir = make_plugin(workspace["plugins_root"], "obs_b", provision="uv", lock_content=LOCK_V1)
        svc = workspace["service"]
        svc.provision("obs_b", pdir)
        ev = svc.status("obs_b")["events"]
        assert ev, "事件可重放（方案：可观测可重放）"
        assert {e["plugin_id"] for e in ev} == {"obs_b"}
        assert {e["state"] for e in ev} >= {"building", "copying"}


# ── server.py 装配（声明↔实现契约）──────────────────────────────────


def _load_server_module():
    """以唯一模块名加载 server.py（'server' 裸名跨插件 sys.path 冲突禁用，
    agent_config_load 判例同法）；SDK 缺席环境显式跳过。"""
    pytest.importorskip("agentos_plugin_sdk")
    import importlib.util

    spec = importlib.util.spec_from_file_location("uv_provision_server", str(_DIR / "server.py"))
    assert spec is not None, "server.py 模块规格必在"
    assert spec.loader is not None, "server.py loader 必在"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestServerWiring:
    def test_server_registers_exactly_declared_services(self) -> None:
        """server.py 注册面与 plugin.json services 声明逐字一致（G2 声明↔实现
        比对同口径：漂移即剔除）。"""
        module = _load_server_module()
        manifest = json.loads((_DIR / "plugin.json").read_text(encoding="utf-8"))
        declared = {s["name"] for s in manifest["capabilities"]["services"]}
        registered = set(module.plugin._tools)
        assert registered == declared, f"声明与注册漂移: {registered ^ declared}"
        # handler 与服务名一一对应可调用（返回协程的函数）
        for name in declared:
            handler = module.plugin._tools[name].handler
            assert callable(handler)

    def test_provision_handler_delegates_to_core(self, workspace) -> None:
        """服务 handler 薄适配：结果即核心 provision 结果（不另造语义）。"""
        import asyncio

        module = _load_server_module()
        module.reset_service_for_test(workspace["service"])
        pdir = make_plugin(workspace["plugins_root"], "wire_a", provision=None)
        result = asyncio.run(module.provision_handler("wire_a", str(pdir)))
        assert result["outcome"] == "noop"

    def test_lazy_service_and_status_handlers(self, workspace, monkeypatch) -> None:
        """get_service 懒构建单例（缺省走进程环境）；status_handler 透传账本。"""
        import asyncio

        module = _load_server_module()
        module.reset_service_for_test(None)
        # 进程环境可能无 USER_ROOT——get_service 只需不炸（懒构建语义）
        svc = module.get_service()
        assert svc is module.get_service(), "单例缓存"
        module.reset_service_for_test(workspace["service"])
        st = asyncio.run(module.status_handler("no_such_plugin"))
        assert st["plugin_id"] == "no_such_plugin"
        assert st["states"] == []

    def test_main_entry_invokes_plugin_run(self, monkeypatch) -> None:
        """`python server.py` 入口契约：__main__ 执行即进 SDK 服务循环
        （plugin.run 恰好一次；runpy 以 __main__ 名重放模块体）。"""
        import runpy

        import agentos_plugin_sdk.plugin as sdk_plugin_module

        calls: list[int] = []
        monkeypatch.setattr(sdk_plugin_module.AgentOSPlugin, "run", lambda *_args: calls.append(1))
        runpy.run_path(str(_DIR / "server.py"), run_name="__main__")
        assert len(calls) == 1, "__main__ 入口必须调用 plugin.run（sidecar 启动）"


# ── 分支补全：布局 / 校验器纯函数 / 解链 / 执行体错误值 ────────────────


class TestLayoutAndLinkDetection:
    def test_posix_layout_and_link_detection(self, tmp_path, monkeypatch) -> None:
        """posix 分支：解释器布局 bin/python；reparse 判定走 islink 单源。"""
        import uv_provision_core as uvc

        monkeypatch.setattr(sys, "platform", "linux")
        assert uvc.interpreter_layout(tmp_path) == tmp_path / "bin" / "python"
        plain = tmp_path / "plain"
        plain.mkdir()
        assert uvc._is_reparse_point(plain) is False, "posix 普通目录=False"

    def test_islink_true_short_circuits(self, tmp_path, monkeypatch) -> None:
        """islink 命中即判 True（posix symlink 单源）。"""
        import uv_provision_core as uvc

        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(Path, "is_symlink", lambda *_a: True)
        assert uvc._is_reparse_point(tmp_path / "whatever") is True


class TestContainmentViolationPure:
    def test_each_branch_reports_its_violation(self, tmp_path) -> None:
        """containment_violation 三分支各报各的（纯函数直测）。"""
        base = str(tmp_path)
        junction = {
            "venv_dir": f"{base}/v",
            "junction_free": {"checked": True, "ok": False},
            "python_home": {"checked": True, "ok": True, "home": base, "reason": None},
            "editable_refs": {"checked": True, "ok": True, "refs": [], "offenders": [], "reason": None},
        }
        out = containment_violation(junction)
        assert out is not None
        assert "junction" in out
        pybad = {
            "venv_dir": f"{base}/v",
            "junction_free": {"checked": True, "ok": True},
            "python_home": {"checked": True, "ok": False, "home": base, "reason": "主仓引用"},
            "editable_refs": {"checked": True, "ok": True, "refs": [], "offenders": [], "reason": None},
        }
        out = containment_violation(pybad)
        assert out is not None
        assert "pyvenv.cfg" in out
        assert "主仓引用" in out
        edbad = {
            "venv_dir": f"{base}/v",
            "junction_free": {"checked": True, "ok": True},
            "python_home": {"checked": True, "ok": True, "home": base, "reason": None},
            "editable_refs": {
                "checked": True,
                "ok": False,
                "refs": [f"{base}/x"],
                "offenders": [f"{base}/x"],
                "reason": "越界",
            },
        }
        out = containment_violation(edbad)
        assert out is not None
        assert "editable" in out

    def test_clean_report_has_no_violation(self) -> None:
        clean = {
            "venv_dir": "v",
            "junction_free": {"checked": True, "ok": True},
            "python_home": {"checked": True, "ok": True, "home": "p", "reason": None},
            "editable_refs": {"checked": True, "ok": True, "refs": [], "offenders": [], "reason": None},
        }
        assert containment_violation(clean) is None


class TestContainmentReportExtraBranches:
    def test_pth_comment_and_import_lines_skipped(self, tmp_path) -> None:
        """pth 非路径行（注释/finder import）不入引用集（262 分支）。"""
        vdir = tmp_path / "v"
        sp = vdir / "Lib" / "site-packages"
        sp.mkdir(parents=True)
        (sp / "__editable__.x-1.0.pth").write_text(
            "# comment line\nimport __editable___x_finder\nD:\\nowhere\\sdk\n",
            encoding="utf-8",
        )
        report = containment_report(vdir)
        assert report["editable_refs"]["refs"] == ["D:/nowhere/sdk"], "只收路径行"

    def test_refs_without_editable_roots_are_unchecked(self, tmp_path) -> None:
        """有引用但根集未给：checked=False + ok=None（显式不静默）。"""
        vdir = tmp_path / "v"
        sp = vdir / "Lib" / "site-packages"
        sp.mkdir(parents=True)
        (sp / "__editable__.x-1.0.pth").write_text("D:\\nowhere\\sdk\n", encoding="utf-8")
        report = containment_report(vdir)
        er = report["editable_refs"]
        assert er["checked"] is False
        assert er["ok"] is None
        assert er["refs"], "引用清单仍在（只是无法判定归属）"

    def test_under_any_oserror_paths(self, tmp_path, monkeypatch) -> None:
        """resolve 失败（目标/根任一）= 不在任根集（错误是值，不炸）。"""
        import uv_provision_core as uvc

        real = tmp_path / "r"
        real.mkdir()
        original = uvc.Path.resolve

        def fake_resolve(self, *a, **k):
            if "BOOM" in str(self):
                raise OSError("resolve 失败注入")
            return original(self, *a, **k)

        monkeypatch.setattr(uvc.Path, "resolve", fake_resolve)
        assert uvc._under_any("BOOM/target", [str(real)]) is False
        assert uvc._under_any(str(real), ["BOOM/root"]) is False
        assert uvc._under_any(str(real), [str(real)]) is True, "正常路径不受影响"


class TestRemoveVenvPath:
    def test_removes_plain_file(self, tmp_path) -> None:
        import uv_provision_core as uvc

        f = tmp_path / "f.txt"
        f.write_text("x", encoding="utf-8")
        uvc._remove_venv_path(f)
        assert not f.exists()

    @pytest.mark.skipif(os.name != "nt", reason="junction 为 Windows NTFS 概念（mklink /J），POSIX 无此形态")
    def test_removes_junction_link_only(self, tmp_path) -> None:
        """junction 只解链不穿透：目标目录原样保留（§4⑥ 红线行为）。"""
        import uv_provision_core as uvc

        real = tmp_path / "real-target"
        real.mkdir()
        (real / "keep.txt").write_text("keep", encoding="utf-8")
        link = tmp_path / "linked"
        proc = subprocess.run(["cmd", "/C", "mklink", "/J", str(link), str(real)], capture_output=True, check=False)
        assert proc.returncode == 0, "junction 创建须成功"
        uvc._remove_venv_path(link)
        assert not link.exists(), "链已解"
        assert (real / "keep.txt").is_file(), "穿透即违规：目标必须原样"

    def test_unlink_failure_warns_without_raise(self, tmp_path, monkeypatch) -> None:
        """解链全败：留痕告警不抛（日志面兜底）。"""
        import uv_provision_core as uvc

        link = tmp_path / "stubborn"
        link.mkdir()
        monkeypatch.setattr(sys, "platform", "linux")

        def boom(*a, **k):
            raise OSError("拒绝注入")

        monkeypatch.setattr(type(link), "is_symlink", lambda *_a: True)
        monkeypatch.setattr(type(link), "unlink", boom)
        monkeypatch.setattr(type(link), "rmdir", boom)
        uvc._remove_venv_path(link)  # 不抛即通过


class TestDefaultRunnerErrors:
    def test_nonzero_exit_raises_with_detail(self) -> None:
        import uv_provision_core as uvc

        req = uvc.BuildRequest(
            program=sys.executable,
            argv=["-c", "import sys; print('boom-reason'); sys.exit(3)"],
            env=dict(os.environ),
            project_dir=".",
            target_dir=".",
            timeout_secs=30,
        )
        with pytest.raises(uvc.UvBuildError) as excinfo:
            uvc._default_runner(req)
        assert "exit 3" in str(excinfo.value)
        assert "boom-reason" in str(excinfo.value)

    def test_timeout_raises(self) -> None:
        import uv_provision_core as uvc

        req = uvc.BuildRequest(
            program=sys.executable,
            argv=["-c", "import time; time.sleep(5)"],
            env=dict(os.environ),
            project_dir=".",
            target_dir=".",
            timeout_secs=0.5,
        )
        with pytest.raises(uvc.UvBuildError) as excinfo:
            uvc._default_runner(req)
        assert "超时" in str(excinfo.value)

    def test_program_missing_raises(self) -> None:
        import uv_provision_core as uvc

        req = uvc.BuildRequest(
            program="no-such-uv-exe-xyz-981",
            argv=["sync"],
            env=dict(os.environ),
            project_dir=".",
            target_dir=".",
            timeout_secs=10,
        )
        with pytest.raises(uvc.UvBuildError) as excinfo:
            uvc._default_runner(req)
        assert "拉起失败" in str(excinfo.value)


class TestServiceErrorEdges:
    def test_unexpected_exception_becomes_structured_failure(self, workspace) -> None:
        """runner 抛非 UvBuildError → 服务边界转结构化失败（记录+返回，不吞）。"""
        pdir = make_plugin(workspace["plugins_root"], "boom_a", provision="uv", lock_content=LOCK_V1)

        def explode(request):
            raise ValueError("意外爆炸")

        svc = ProvisionService(env=workspace["env"], runner=explode, clock=workspace["clock"])
        result = svc.provision("boom_a", pdir)
        assert result["outcome"] == "failed"
        assert "boom_a" in result["error"]
        assert "意外爆炸" in result["error"]
        assert "failed" in svc.status("boom_a")["states"]

    def test_unreadable_manifest_fails_clearly(self, workspace) -> None:
        pdir = workspace["plugins_root"] / "nomanifest"
        pdir.mkdir()
        result = workspace["service"].provision("nomanifest", pdir)
        assert result["outcome"] == "failed"
        assert "plugin.json" in result["error"]

    def test_last_failure_and_cleanup_defensive_paths(self, workspace) -> None:
        """防御分支直测：账本无失败事件的兜底返回；登记处缺目录的清理早退。"""
        svc = workspace["service"]
        fallback = svc._last_failure("ghost")
        assert fallback["outcome"] == "failed"
        assert fallback["error"] == "供给失败"
        # 早退不炸：登记处无该插件目录
        svc._cleanup_stale_keys(workspace["user_root"] / "plugin-venvs", "ghost", "k")


class TestContainmentEnforcementInFlow:
    def test_built_path_violation_purges_cache_and_backs_off(self, workspace) -> None:
        """构建产物违例（home 不在包内根集）：目标+缓存键双清、退避入账、
        失败原因点名（毒化缓存不得留册——后续命中会复毒化）。"""
        root = workspace["plugins_root"]
        pdir = make_plugin(root, "enforce_a", provision="uv", lock_content=LOCK_V1)
        bundled = workspace["user_root"] / "prereqs" / "python"
        bundled.mkdir(parents=True)
        svc = ProvisionService(
            env={**workspace["env"], "UV_PYTHON": str(bundled / "python.exe")},
            runner=workspace["runner"],
            backoff=workspace["backoff"],
            clock=workspace["clock"],
        )
        result = svc.provision("enforce_a", pdir)
        assert result["outcome"] == "failed"
        assert "§4⑥" in result["error"] or "自包含" in result["error"]
        assert not active_venv_of(workspace["user_root"], "enforce_a").exists(), "违例目标已清"
        key = key_dir_of(workspace["user_root"], "enforce_a", LOCK_V1)
        assert not key.exists(), "违例缓存键已清（防毒化命中）"
        assert workspace["backoff"].seconds_until_retry("enforce_a") > 0, "计退避"

    def test_hit_path_violation_fails_with_editable_offender(self, workspace) -> None:
        """命中搬入校验揪出 editable 越界：失败点名 offenders。"""
        root = workspace["plugins_root"]
        pdir = make_plugin(root, "enforce_b", provision="uv", lock_content=LOCK_V1)
        assert workspace["service"].provision("enforce_b", pdir)["outcome"] == "built"
        key = key_dir_of(workspace["user_root"], "enforce_b", LOCK_V1)
        sp = key / "Lib" / "site-packages"
        sp.mkdir(parents=True)
        (sp / "__editable__.agentos_plugin_sdk-0.2.2.pth").write_text(
            "D:\\main_repo_checkout\\plugins\\sdk\\src\n", encoding="utf-8", newline=""
        )
        shutil.rmtree(active_venv_of(workspace["user_root"], "enforce_b"))
        svc = ProvisionService(
            env=workspace["env"],
            runner=workspace["runner"],
            backoff=workspace["backoff"],
            clock=workspace["clock"],
            editable_roots=["X:\\install_tree\\resources\\plugins\\sdk\\src"],
        )
        result = svc.provision("enforce_b", pdir)
        assert result["outcome"] == "failed"
        assert "main_repo_checkout" in result["error"], "越界引用点名"
        assert not active_venv_of(workspace["user_root"], "enforce_b").exists()
        assert not key.exists(), "毒化缓存已清"


# ── 真实链路兜底（唯一走真 uv 的用例）────────────────────────────────


def _uv_available() -> bool:
    try:
        probe = subprocess.run(["uv", "--version"], capture_output=True, check=False)
        return probe.returncode == 0
    except OSError:
        return False


class TestRealUvChain:
    @pytest.mark.skipif(not _uv_available(), reason="uv 不在 PATH")
    def test_real_build_hit_and_drift(self, tmp_path) -> None:
        """真实 uv 全链：lock→构建→入册→命中零构建→漂移重建旧键清理；
        真实 venv 的 §4⑥ 断言（junction 归零 + pyvenv.cfg home 真实在位）。"""
        plugins_root = tmp_path / "plugins" / "shared"
        plugins_root.mkdir(parents=True)
        pdir = plugins_root / "real_probe"
        pdir.mkdir()
        (pdir / "plugin.json").write_text(json.dumps({"id": "real_probe", PROVISION_FIELD: "uv"}), encoding="utf-8")
        # 空依赖探针：uv lock 离线可解（对齐 venv_provision.rs 真实重建用例做法）
        (pdir / "pyproject.toml").write_text(
            '[project]\nname = "real-probe"\nversion = "0.1.0"\nrequires-python = ">=3.11"\ndependencies = []\n',
            encoding="utf-8",
        )
        lock = subprocess.run(["uv", "lock", "--project", str(pdir)], capture_output=True, check=False)
        assert lock.returncode == 0, lock.stderr.decode("utf-8", "replace")[:500]

        user_root = tmp_path / "user_root"
        user_root.mkdir()
        # 真实子进程需完整进程环境（Windows 缺 SystemRoot 会让 uv 临时目录
        # 解析炸 os error 5）——登记处键显式叠加。
        svc = ProvisionService(env={**os.environ, "AGENTOS_USER_ROOT": str(user_root)})
        result = svc.provision("real_probe", pdir)
        assert result["outcome"] == "built", result
        assert interpreter_layout(active_venv_of(user_root, "real_probe")).is_file()
        lock_text = (pdir / "uv.lock").read_text(encoding="utf-8")
        kdir = key_dir_of(user_root, "real_probe", lock_text)
        assert interpreter_layout(kdir).is_file(), "登记处缓存键在位"

        # §4⑥ 口径：junction 归零 + pyvenv.cfg home 真实在位（真实 uv 产物）
        report = containment_report(active_venv_of(user_root, "real_probe"))
        assert report["junction_free"]["ok"] is True
        home = report["python_home"]["home"]
        assert home, "pyvenv.cfg home 必有值"
        assert Path(home).exists(), f"真实 pyvenv.cfg home 在位: {home}"

        # 命中：清掉 active 位副本再供给，零构建复用（搬入出清缓存键）
        shutil.rmtree(active_venv_of(user_root, "real_probe"))
        assert svc.provision("real_probe", pdir)["outcome"] == "hit"

        # 漂移：requires-python 变更 → 重锁 → 指纹漂移重建（离线可解）
        pp = pdir / "pyproject.toml"
        pp.write_text(
            pp.read_text(encoding="utf-8").replace('requires-python = ">=3.11"', 'requires-python = ">=3.12"'),
            encoding="utf-8",
        )
        rel = subprocess.run(["uv", "lock", "--project", str(pdir)], capture_output=True, check=False)
        assert rel.returncode == 0, rel.stderr.decode("utf-8", "replace")[:500]
        assert svc.provision("real_probe", pdir)["outcome"] == "built"
        new_lock_text = (pdir / "uv.lock").read_text(encoding="utf-8")
        new_key = key_dir_of(user_root, "real_probe", new_lock_text)
        assert interpreter_layout(new_key).is_file()
        siblings = {child.name for child in (user_root / REGISTRY_DIR_NAME / "real_probe").iterdir()}
        assert siblings == {new_key.name, ACTIVE_VENV_NAME}, "漂移后只留现役键+active 位"


# ── 刀5：目标清单派生（供给归一+启动屏障的触发面）────────────────────


class TestDeriveProvisionDecl:
    """derive_provision_decl：显式声明优先 > host_group > _host > 事实派生。"""

    def test_explicit_field_wins_over_all_facts(self) -> None:
        assert (
            derive_provision_decl(
                {"provision": "uv", "host_group": "light"},
                has_pyproject=False,
                has_uv_lock=False,
            )
            == "uv"
        )
        assert (
            derive_provision_decl(
                {"provision": "shared-host"},
                has_pyproject=True,
                has_uv_lock=True,
            )
            == "shared-host"
        )

    def test_unknown_explicit_value_returned_verbatim(self) -> None:
        """未知声明值原样上抛（服务面按失败语义上报，派生层不吞）。"""
        assert (
            derive_provision_decl(
                {"provision": "frobnicate"},
                has_pyproject=True,
                has_uv_lock=True,
            )
            == "frobnicate"
        )

    def test_host_group_member_derives_shared_host(self) -> None:
        assert (
            derive_provision_decl(
                {"host_group": "light"},
                has_pyproject=True,
                has_uv_lock=True,
            )
            == "shared-host"
        )

    def test_host_dir_without_manifest_derivates_uv(self) -> None:
        """_host 无 plugin.json：is_host 派生恒 uv（合宿全体 spawn 的前置）。"""
        assert (
            derive_provision_decl(None, has_pyproject=True, has_uv_lock=True, is_host=True)
            == "uv"
        )

    def test_facts_pyproject_plus_lock_derivates_uv(self) -> None:
        assert derive_provision_decl({}, has_pyproject=True, has_uv_lock=True) == "uv"

    def test_pyproject_without_lock_is_noop(self) -> None:
        """缺 uv.lock 不派生：构建契约=uv.lock 唯一依赖契约，禁默默 pip install。"""
        assert derive_provision_decl({}, has_pyproject=True, has_uv_lock=False) is None
        assert derive_provision_decl(None, has_pyproject=False, has_uv_lock=False) is None


class TestEnumerateProvisionTargets:
    def test_host_first_then_sorted_with_decl(self, tmp_path: Path) -> None:
        root = tmp_path
        make_plugin(root, "zeta", provision=None, lock_content=LOCK_V1)
        (root / "zeta" / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        make_plugin(root, "alpha", provision=None, lock_content=LOCK_V1)
        (root / "alpha" / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        # 合宿成员：host_group 免建
        member = make_plugin(root, "coho", provision=None)
        pp = member / "plugin.json"
        manifest = json.loads(pp.read_text(encoding="utf-8"))
        manifest["host_group"] = "light"
        pp.write_text(json.dumps(manifest), encoding="utf-8")
        (member / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        (member / "uv.lock").write_text(LOCK_V1, encoding="utf-8", newline="")
        # 非插件目录与散文件跳过
        (root / "_libs").mkdir()
        (root / "stray.txt").write_text("x", encoding="utf-8")
        # _host：无 plugin.json，有 pyproject+uv.lock
        host = root / "_host"
        host.mkdir()
        (host / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        (host / "uv.lock").write_text(LOCK_V1, encoding="utf-8", newline="")

        targets = enumerate_provision_targets(root)
        assert [t[0] for t in targets] == ["_host", "alpha", "coho", "zeta"]
        assert targets[0][2] == "uv"
        assert targets[1][2] == "uv"
        assert targets[2][2] == "shared-host"
        assert targets[3][2] == "uv"

    def test_explicit_provision_field_attached(self, tmp_path: Path) -> None:
        make_plugin(tmp_path, "declared", provision="uv", lock_content=LOCK_V1)
        targets = enumerate_provision_targets(tmp_path)
        assert targets == [("declared", tmp_path / "declared", "uv")]

    def test_provision_key_is_manifest_id_not_dir_name(self, tmp_path: Path) -> None:
        """目录名 ≠ manifest id 时，登记处键必须用 id（内核 spawn 按 id 查）。"""
        pdir = make_plugin(tmp_path, "llm", provision="uv", lock_content=LOCK_V1)
        manifest = json.loads((pdir / "plugin.json").read_text(encoding="utf-8"))
        manifest["id"] = "llm_service"
        (pdir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")

        targets = enumerate_provision_targets(tmp_path)
        assert targets == [("llm_service", pdir, "uv")]


class TestHostWithoutManifestProvision:
    """_host 无 plugin.json 的服务面供给（刀5 屏障的构造性前置）。"""

    def test_host_dir_provisions_as_uv(self, workspace) -> None:
        host = workspace["plugins_root"] / "_host"
        host.mkdir()
        (host / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        (host / "uv.lock").write_text(LOCK_V1, encoding="utf-8", newline="")
        result = workspace["service"].provision("_host", host)
        assert result["outcome"] == "built", result
        assert interpreter_layout(
            workspace["user_root"] / REGISTRY_DIR_NAME / HOST_DIR_NAME / ACTIVE_VENV_NAME
        ).is_file(), "_host 共享 venv 同样落登记处 active 位"

    def test_host_without_lock_rejected(self, workspace) -> None:
        host = workspace["plugins_root"] / "_host"
        host.mkdir()
        (host / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        result = workspace["service"].provision("_host", host)
        assert result["outcome"] == "failed"
        assert "uv.lock 缺失" in result["error"]


class RecordingService:
    """provision 调用序记录（批量顺序断言用）。"""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.calls: list[str] = []

    def provision(self, plugin_id: str, plugin_dir, *, decl_override=None) -> dict:
        self.calls.append(plugin_id)
        return self.inner.provision(plugin_id, plugin_dir, decl_override=decl_override)


class TestBatchRunner:
    def _mixed_tree(self, root: Path) -> Path:
        host = root / "_host"
        host.mkdir()
        (host / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        (host / "uv.lock").write_text(LOCK_V1, encoding="utf-8", newline="")
        stdlib = make_plugin(root, "stdlib_only", provision=None)
        assert not (stdlib / "uv.lock").exists(), "stdlib fixture 不带 uv.lock（零动作派生前提）"
        member = make_plugin(root, "member", provision=None)
        pp = member / "plugin.json"
        manifest = json.loads(pp.read_text(encoding="utf-8"))
        manifest["host_group"] = "light"
        pp.write_text(json.dumps(manifest), encoding="utf-8")
        (member / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        (member / "uv.lock").write_text(LOCK_V1, encoding="utf-8", newline="")
        indep = make_plugin(root, "indep", provision=None)
        (indep / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        (indep / "uv.lock").write_text(LOCK_V2, encoding="utf-8", newline="")
        return root

    def test_order_noop_skip_and_summary(self, workspace) -> None:
        root = self._mixed_tree(workspace["plugins_root"])
        recorder = RecordingService(workspace["service"])
        report = run_batch(root, service=recorder, clock=workspace["clock"])
        # _host 恒首建；noop（stdlib_only）不进服务调用
        assert recorder.calls == ["_host", "indep", "member"]
        summary = report["summary"]
        assert summary["built"] == 2  # _host + indep（FakeRunner 构建入册）
        assert summary["noop"] == 1  # stdlib_only（派生层零动作）
        assert summary["shared_host_ok"] == 1  # member（_host 就绪后校验）
        assert summary["failed"] == 0
        assert report["failed"] == []

    def test_failure_listed_and_reported(self, workspace) -> None:
        root = self._mixed_tree(workspace["plugins_root"])
        # indep 显式声明 uv + uv.lock 缺失 → 服务面拒构建 failed（构造性失败，
        # 不触真 uv；事实派生下无 lock 只会归零动作，拒构建语义需显式声明触达）
        pp = root / "indep" / "plugin.json"
        manifest = json.loads(pp.read_text(encoding="utf-8"))
        manifest[PROVISION_FIELD] = "uv"
        pp.write_text(json.dumps(manifest), encoding="utf-8")
        (root / "indep" / "uv.lock").unlink()
        report = run_batch(root, service=workspace["service"], clock=workspace["clock"])
        assert report["summary"]["failed"] == 1
        assert report["failed"][0]["plugin_id"] == "indep"

    def test_second_round_skips_all_and_counts(self, workspace) -> None:
        """增量判定批量面：第二轮健康同指纹目标全 skip、零构建；汇总面 skip
        计数成立（2026-12-08 用户裁定：不全盘重建）。"""
        root = self._mixed_tree(workspace["plugins_root"])
        svc = workspace["service"]
        first = run_batch(root, service=svc, clock=workspace["clock"])
        assert first["summary"]["built"] == 2, "首轮照常构建"
        second = run_batch(root, service=svc, clock=workspace["clock"])
        assert second["summary"]["skip"] == 2, "_host + indep 指纹一致 → skip"
        assert second["summary"]["built"] == 0, "第二轮零构建"
        assert second["summary"]["shared_host_ok"] == 1, "合宿成员仍走校验语义"
        assert second["summary"]["noop"] == 1
        assert second["failed"] == []

    def test_only_filter_keeps_host_first(self, workspace) -> None:
        root = self._mixed_tree(workspace["plugins_root"])
        recorder = RecordingService(workspace["service"])
        report = run_batch(
            root, only=["member", "_host"], service=recorder, clock=workspace["clock"]
        )
        assert recorder.calls == ["_host", "member"]
        assert report["target_count"] == 2

    def test_unknown_decl_value_surfaces_as_failed(self, workspace) -> None:
        bad = make_plugin(workspace["plugins_root"], "bad_decl", provision="frobnicate")
        (bad / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        (bad / "uv.lock").write_text(LOCK_V1, encoding="utf-8", newline="")
        report = run_batch(
            workspace["plugins_root"], service=workspace["service"], clock=workspace["clock"]
        )
        assert report["summary"]["failed"] == 1
        assert "声明值未知" in report["failed"][0]["error"]


class TestBatchCli:
    """CLI e2e（子进程跑真实解释器；用例全部避开真 uv：幂等短路/拒构建）。"""

    def _run(self, plugins_dir: Path):
        env = {
            k: v
            for k, v in os.environ.items()
            if k.startswith(("SYSTEM", "PATH", "TEMP", "TMP", "COMSPEC", "USERPROFILE"))
        }
        env["AGENTOS_PLUGIN_VENVS_DIR"] = str(plugins_dir.parent / "registry")
        return subprocess.run(
            [sys.executable, str(_DIR / "uv_provision_batch.py"), "--plugins-dir", str(plugins_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=120,
            check=False,
        )

    def test_all_noop_exit_zero_with_json_summary(self, tmp_path: Path) -> None:
        plugins = tmp_path / "plugins"
        plugins.mkdir()
        make_plugin(plugins, "stdlib_only", provision=None)
        proc = self._run(plugins)
        assert proc.returncode == 0, proc.stderr
        report = json.loads(proc.stdout)
        assert report["summary"]["noop"] == 1
        assert report["failed"] == []

    def test_skip_short_circuit_no_uv_needed(self, tmp_path: Path) -> None:
        plugins = tmp_path / "plugins"
        plugins.mkdir()
        pdir = make_plugin(plugins, "cached", provision="uv", lock_content=LOCK_V1)
        # active venv 在用户空间登记处（刀3 落位），指纹 marker 同指纹 → skip 零构建
        active = tmp_path / "registry" / "cached" / ACTIVE_VENV_NAME
        make_fake_interpreter(active)
        (active / FINGERPRINT_MARKER_NAME).write_text(
            provision_fingerprint(pdir), encoding="utf-8"
        )
        proc = self._run(plugins)
        assert proc.returncode == 0, proc.stderr
        report = json.loads(proc.stdout)
        assert report["summary"]["skip"] == 1

    def test_missing_lock_fail_exit_one(self, tmp_path: Path) -> None:
        plugins = tmp_path / "plugins"
        plugins.mkdir()
        pdir = make_plugin(plugins, "nolock", provision="uv", lock_content=LOCK_V1)
        (pdir / "uv.lock").unlink()
        proc = self._run(plugins)
        assert proc.returncode == 1
        report = json.loads(proc.stdout)
        assert report["summary"]["failed"] == 1
        assert "uv.lock 缺失" in report["failed"][0]["error"]


class TestBatchCliInProcess:
    """main() 进程内直调（插桩车道可度量；subprocess e2e 的覆盖盲区补位）。"""

    def _plugins_with_failure(self, tmp_path: Path) -> Path:
        plugins = tmp_path / "plugins"
        plugins.mkdir()
        pdir = make_plugin(plugins, "nolock", provision="uv", lock_content=LOCK_V1)
        (pdir / "uv.lock").unlink()
        return plugins

    def test_main_exit_one_on_failure(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        plugins = self._plugins_with_failure(tmp_path)
        rc = cli_main(["--plugins-dir", str(plugins)])
        assert rc == 1
        report = json.loads(capsys.readouterr().out)
        assert report["summary"]["failed"] == 1

    def test_main_exit_zero_and_only_filter(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        plugins = tmp_path / "plugins"
        plugins.mkdir()
        pdir = make_plugin(plugins, "cached", provision="uv", lock_content=LOCK_V1)
        # active venv 在登记处（刀3 落位）+ 指纹 marker → 增量 skip 零构建零 uv
        active = tmp_path / "registry" / "cached" / ACTIVE_VENV_NAME
        make_fake_interpreter(active)
        (active / FINGERPRINT_MARKER_NAME).write_text(
            provision_fingerprint(pdir), encoding="utf-8"
        )
        make_plugin(plugins, "other", provision=None)
        # 登记处显式给 env（进程内 main 继承真实 os.environ，无键=登记处不可用）
        monkeypatch.setenv("AGENTOS_PLUGIN_VENVS_DIR", str(tmp_path / "registry"))
        rc = cli_main(["--plugins-dir", str(plugins), "--only", "cached"])
        assert rc == 0
        report = json.loads(capsys.readouterr().out)
        assert report["target_count"] == 1
        assert report["summary"]["skip"] == 1


class TestBatchBootstrapGuard:
    """批量触发器模块自引导守卫：sys.path 无插件目录时加载仍成立（CLI 直跑
    依赖 Python 的脚本目录注入，-m 形态无此待遇——守卫行须真实执行过）。"""

    def test_reload_without_dir_on_sys_path_inserts_it(self) -> None:
        import importlib.util
        import sys

        batch_file = _DIR / "uv_provision_batch.py"
        plugin_dir_str = str(_DIR)
        saved_path = list(sys.path)
        try:
            sys.path[:] = [p for p in saved_path if p != plugin_dir_str]
            spec = importlib.util.spec_from_file_location(
                f"uv_provision_batch_bootcheck_{uuid.uuid4().hex}", batch_file
            )
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)  # 守卫行：plugin_dir 不在 sys.path → 插入
            assert plugin_dir_str in sys.path
            assert hasattr(module, "run_batch")
        finally:
            sys.path[:] = saved_path


class TestEnumerateDefensiveBranches:
    """注入 fs 的防御分支（非目录/manifest 缺失/manifest 不可读）。"""

    def test_non_dir_and_missing_manifest_skipped(self, tmp_path: Path) -> None:
        (tmp_path / "plainfile").write_text("x", encoding="utf-8")
        (tmp_path / "nodir").mkdir()  # 目录但无 plugin.json → 跳过
        targets = enumerate_provision_targets(tmp_path)
        assert targets == []

    def test_isdir_raise_treated_as_skip(self, tmp_path: Path) -> None:
        (tmp_path / "boom").mkdir()
        (tmp_path / "boom" / "plugin.json").write_text("{}", encoding="utf-8")

        def raising_isdir(p: Path) -> bool:
            if p.name == "boom":
                raise OSError("注入失败")
            return p.is_dir()

        targets = enumerate_provision_targets(tmp_path, stat_isdir=raising_isdir)
        assert targets == []

    def test_unreadable_manifest_falls_back_to_facts(self, tmp_path: Path) -> None:
        pdir = tmp_path / "broken"
        pdir.mkdir()
        (pdir / "plugin.json").write_text("{not json", encoding="utf-8")
        (pdir / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        (pdir / "uv.lock").write_text(LOCK_V1, encoding="utf-8", newline="")
        targets = enumerate_provision_targets(tmp_path)
        assert targets == [("broken", pdir, "uv")]  # manifest 不可读 → 事实派生
