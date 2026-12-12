# @feature: FP-EMB 记忆向量模型按需化 | @vision: V1 可进化 | @ci: none-local
"""FP-EMB 记忆向量模型按需化——AC-1…AC-9 全载体测试（ISO-1 隔离车道）。

真值：``docs/req/M-ENGINE/FP-EMB/FP-EMB.md``（已签发 active，提交 0382e3719）；
机制与实测依据：``docs/working/perf_20261209/WP-K_向量模型按需化.md``。

两层载体：
- 调度器单元（AC-3/4/5/8）：插件侧触发逻辑（攒批阈值/批量导入/时间兜底/配置旋钮）
  用真实 ``embedding_on_demand.EmbeddingOnDemand`` + 桩注入的 status/trigger 回调
  （外部依赖=对 hindsight-api 的 HTTP 面；被测逻辑本体不 mock）+ 可注入时钟。
- 隔离实例集成（AC-1/2/6/7/9）：真实 spawn hindsight-api 子进程（生产同款
  ``_start_api_server``），断言模型级 load/unload、懒加载单飞、增量补嵌、
  账本可续跑、sync 档等价——全部走本地向量模式（bge-m3 ONNX，读本机 HF 缓存，
  零下载；LLM 段哑值 + 直存通道零 LLM）。

隔离（ISO-1，``tests/_hindsight_test_isolation`` 单源）：实例名
``hindsight-on-demand-<hex6>``、独立 PG/API 端口（远离 8420/5432）、独立数据
目录，预检不过 fail-closed skip 绝不回落默认坐标；清场（杀自己的 API 树 +
pg0 drop 自己的实例）在异常路径也执行。本机装机版生产实例全程不触碰。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

# 车道标记与同插件既有套件一致（unit；coverage gate MARKER_FILTER=not timing 兼容）。
# 无 aux venv 环境（CI/Linux）集成用例逐个 fail-closed skip，零 spawn 成本。
pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _PLUGIN_DIR.parents[2]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

from embedding_on_demand import (  # noqa: E402 —— 被测插件模块（同插件平铺）
    DEFAULT_BACKSTOP_INTERVAL_SECS,
    DEFAULT_BATCH_THRESHOLD,
    DEFAULT_BULK_IMPORT_CHUNKS,
    DEFAULT_MODEL_IDLE_UNLOAD_SECS,
    DEFAULT_WRITE_MODE,
    EmbeddingOnDemand,
    OnDemandConfig,
    resolve_config,
)

from tests._hindsight_test_isolation import (  # noqa: E402 —— 仓根入 path 后才能包导入
    HindsightIsolationPlan,
    assert_env_injected,
    aux_venv_python,
    cleanup_instance,
    create_plan,
)

# hindsight 客户端在 sidecar venv（插件目录 .venv），测试进程（仓根 venv）按需挂载。
_SIDECAR_SITE_PACKAGES = _PLUGIN_DIR / ".venv" / "Lib" / "site-packages"
_SIDECAR_UNIX_SITE_PACKAGES = _PLUGIN_DIR / ".venv" / "lib" / "python3.12" / "site-packages"


def _mount_sidecar_client_path() -> None:
    """把 sidecar venv 的 site-packages 追加到 sys.path（hindsight_client 0.9.1）。

    追加在尾部：仓根 venv 已有依赖（httpx/pydantic）版本兼容且优先；sidecar 独有
    包（hindsight_client / hindsight_client_api）从尾部命中。
    """
    for candidate in (_SIDECAR_SITE_PACKAGES, _SIDECAR_UNIX_SITE_PACKAGES):
        if candidate.is_dir() and str(candidate) not in sys.path:
            sys.path.append(str(candidate))


def _load_server_module() -> Any:
    """动态加载 server.py（生产同款 spawn 助手；独立模块名防串扰）。"""
    mod_name = "hindsight_on_demand_server"
    path = _PLUGIN_DIR / "server.py"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None, "cannot load server.py"
    assert spec.loader is not None, "cannot load server.py"
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


_server = _load_server_module()

_AUX_VENV_OK = _server._aux_venv_usable(str(_PLUGIN_DIR))
_AUX_PYTHON = aux_venv_python(_PLUGIN_DIR)
_REASON_NO_VENV = "aux venv（.venv-hindsight）不可用——隔离实例测试只在已供给的开发机运行"

# 上游 patch（模型级 load/unload 钩子 + 写入跳过向量化模式）是否已在位：
# 以 status 端点探测（未 patch 的上游 404）。探测需要跑实例——集成测试内部逐个判定，
# patch 缺失即 fail（本仓 dev 环境由 patches/ + 供给集成保证在位），不静默跳过。


# ═════════════════════════════════════════════════════════════════════
# 第一层：调度器单元（AC-3 / AC-4 / AC-5 / AC-8）——桩注入外部 HTTP 面
# ═════════════════════════════════════════════════════════════════════


class _StubApi:
    """hindsight-api embeddings 管理面的桩（外部依赖：本地 HTTP 端点）。

    ``trigger`` 按上游真实契约模拟 enqueue 去重：pending/processing 补嵌操作
    存在时返回 ``deduplicated=True`` 并复用既有操作（不新建）——AC-4 的
    「重复触发合并」由上游承载，本桩忠实还原该外部行为。
    """

    def __init__(self, pending: int = 0, loaded: bool = False) -> None:
        self.pending = pending
        self.loaded = loaded
        self.trigger_reasons: list[str] = []
        self.status_reads = 0
        self.op_in_flight = False

    async def status(self) -> dict[str, Any]:
        self.status_reads += 1
        return {"pending": self.pending, "loaded": self.loaded}

    async def trigger(self, reason: str) -> dict[str, Any]:
        if self.op_in_flight:
            return {"deduplicated": True, "banks": []}
        self.trigger_reasons.append(reason)
        self.op_in_flight = True
        self.pending = 0  # 批处理领取后清账本（与上游 enqueue+worker 语义对齐）
        return {"deduplicated": False, "banks": ["stub-bank"]}

    def write_pending(self, delta: int) -> None:
        self.pending += delta


def _make_scheduler(
    api: _StubApi,
    config: OnDemandConfig | None = None,
    now: Any = None,
) -> EmbeddingOnDemand:
    return EmbeddingOnDemand(
        config or resolve_config({}),
        status_fn=api.status,
        trigger_fn=api.trigger,
        now=now,
    )


def test_config_knobs_and_defaults() -> None:
    """AC-8 旋钮齐备：五类旋钮经插件配置面读写，未配置取内置默认；越界回落默认。"""
    cfg = resolve_config({})
    assert cfg == OnDemandConfig(
        write_mode=DEFAULT_WRITE_MODE,
        batch_threshold=DEFAULT_BATCH_THRESHOLD,
        bulk_import_chunks=DEFAULT_BULK_IMPORT_CHUNKS,
        backstop_interval_secs=DEFAULT_BACKSTOP_INTERVAL_SECS,
        model_idle_unload_secs=DEFAULT_MODEL_IDLE_UNLOAD_SECS,
    )
    # FP-EMB 冻结的默认值（AC-8 判定条件引用值）
    assert DEFAULT_WRITE_MODE == "deferred"
    assert DEFAULT_BATCH_THRESHOLD == 20
    assert DEFAULT_BULK_IMPORT_CHUNKS == 50
    assert DEFAULT_BACKSTOP_INTERVAL_SECS == 12 * 3600
    assert DEFAULT_MODEL_IDLE_UNLOAD_SECS == 15 * 60

    # 配置面覆盖可读写
    custom = resolve_config(
        {
            "write_mode": "sync",
            "batch_threshold": 7,
            "bulk_import_chunks": 11,
            "backstop_interval_secs": 3600,
            "model_idle_unload_secs": 60,
        }
    )
    assert custom == OnDemandConfig("sync", 7, 11, 3600, 60)

    # 非法值回落内置默认（配置面韧性：不因坏值拒绝启动）
    assert resolve_config({"write_mode": "bogus"}).write_mode == DEFAULT_WRITE_MODE
    assert resolve_config({"batch_threshold": 0}).batch_threshold == DEFAULT_BATCH_THRESHOLD
    assert resolve_config({"batch_threshold": "abc"}).batch_threshold == DEFAULT_BATCH_THRESHOLD
    assert resolve_config({"bulk_import_chunks": -3}).bulk_import_chunks == DEFAULT_BULK_IMPORT_CHUNKS
    assert resolve_config({"backstop_interval_secs": -1}).backstop_interval_secs == DEFAULT_BACKSTOP_INTERVAL_SECS
    assert resolve_config({"backstop_interval_secs": "oops"}).backstop_interval_secs == DEFAULT_BACKSTOP_INTERVAL_SECS
    assert resolve_config({"model_idle_unload_secs": -5}).model_idle_unload_secs == DEFAULT_MODEL_IDLE_UNLOAD_SECS
    assert resolve_config({"model_idle_unload_secs": "bad"}).model_idle_unload_secs == DEFAULT_MODEL_IDLE_UNLOAD_SECS
    assert resolve_config({"model_idle_unload_secs": 0}).model_idle_unload_secs == 0  # 0 = 永不卸载，合法

    # sync 档不启动调度器（无账本）——配置解析层面即区分
    assert resolve_config({"write_mode": "sync"}).scheduler_enabled is False
    assert resolve_config({"write_mode": "deferred"}).scheduler_enabled is True


def test_server_config_resolution_injected_namespace_and_manifest_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-8 运行链：内核注入命名空间优先，manifest 内联字段兜底（AC-8 旋钮
    在真实启动链可达——修复面回归：flat 读取会让旋钮静默失效）。"""
    # 无注入 → manifest 内联（monkeypatch 模拟设置页写回值）
    monkeypatch.setattr(_server, "_manifest_model_config", lambda: {"batch_threshold": "30"})
    cfg = _server._resolve_on_demand_config_from({})
    assert cfg.batch_threshold == 30
    assert cfg.write_mode == "deferred"
    # 注入命名空间优先于 manifest
    cfg = _server._resolve_on_demand_config_from({"embedding_on_demand": {"batch_threshold": 7}})
    assert cfg.batch_threshold == 7
    # 注入形态非 dict → 整体回落 manifest
    cfg = _server._resolve_on_demand_config_from({"embedding_on_demand": "garbage"})
    assert cfg.batch_threshold == 30


def test_config_descriptions_carry_defaults_and_visibility_contract() -> None:
    """AC-8 默认值有据 + AC-9 deferred 差异写明：plugin.json 配置描述走查（机读部分）。"""
    manifest = json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
    sections = {c["id"]: c for c in manifest.get("config_files", [])}
    section = sections.get("embedding_on_demand")
    assert section is not None, "plugin.json 缺 embedding_on_demand 配置节（AC-8 旋钮面）"
    fields = {f["name"]: f for f in section["fields"]}
    for name in (
        "write_mode",
        "batch_threshold",
        "bulk_import_chunks",
        "backstop_interval_secs",
        "model_idle_unload_secs",
    ):
        assert name in fields, f"配置节缺字段 {name}"
    # AC-9 deferred 差异明示文案（FP-EMB 原文表述）
    assert "批处理窗内新记忆不可语义检索" in fields["write_mode"]["description"]
    assert "sync" in fields["write_mode"]["description"]
    # AC-8 默认值依据（交付说明 §六 实测单价与装机频率）
    assert "3.5" in fields["model_idle_unload_secs"]["description"]  # 重载 3.5–4 s 实测
    assert "12" in fields["backstop_interval_secs"]["description"]  # 兜底 12 h
    assert "20" in fields["batch_threshold"]["description"]  # 攒批 20 条
    assert "50" in fields["bulk_import_chunks"]["description"]  # 导入 50 chunks
    assert "15" in fields["model_idle_unload_secs"]["description"]  # 空闲窗 15 min


def test_apply_upstream_patch_parse_apply_idempotent(tmp_path: Path) -> None:
    """上游 patch 应用器（供给链第四步的承载件）：解析→应用→幂等→错位拒绝。

    合成树（tmp_path，零生产触碰）端到端真实执行 parse/apply/幂等判定/错误
    路径——脚本逻辑是供给链功能要件，改动行必须有真实执行覆盖。
    """
    from patches.apply_upstream_patch import _find_block, apply_to_tree, parse_patch

    nl = chr(10)
    site = tmp_path / "site-packages"
    pkg = site / "hindsight_api" / "sub"
    pkg.mkdir(parents=True)
    original = ["alpha" + nl, "beta" + nl, "gamma" + nl]
    target = pkg / "mod.py"
    target.write_text("".join(original), encoding="utf-8", newline="")

    patch_text = nl.join(
        [
            "diff --git a/hindsight_api/sub/mod.py b/hindsight_api/sub/mod.py",
            "--- a/hindsight_api/sub/mod.py",
            "+++ b/hindsight_api/sub/mod.py",
            "@@ -1,3 +1,4 @@",
            " alpha",
            " beta",
            "+beta2",
            " gamma",
        ]
    ) + nl
    patch_path = tmp_path / "p.patch"
    patch_path.write_text(patch_text, encoding="utf-8", newline="")

    # 首次应用：beta2 插入，alpha/beta/gamma 保持
    report = apply_to_tree(site, patch_path)
    assert report == {"sub/mod.py": "applied"}
    assert target.read_text(encoding="utf-8").splitlines() == ["alpha", "beta", "beta2", "gamma"]

    # 幂等：旧侧块不在位（beta 与 gamma 之间已有 beta2）→ already
    report = apply_to_tree(site, patch_path)
    assert report == {"sub/mod.py": "already"}

    # 新文件形态：--- /dev/null → 落盘；再跑 already
    new_patch = tmp_path / "new.patch"
    new_patch.write_text(
        nl.join(
            [
                "diff --git a/hindsight_api/newmod.py b/hindsight_api/newmod.py",
                "new file mode 100644",
                "--- /dev/null",
                "+++ b/hindsight_api/newmod.py",
                "@@ -0,0 +1,1 @@",
                "+hello",
            ]
        ) + nl,
        encoding="utf-8",
    )
    assert apply_to_tree(site, new_patch) == {"newmod.py": "applied"}
    assert (pkg.parent / "newmod.py").read_text(encoding="utf-8") == "hello" + nl
    assert apply_to_tree(site, new_patch) == {"newmod.py": "already"}

    # 错位拒绝：上下文不匹配 → error（不盲写），目标内容保持
    bad = tmp_path / "bad.patch"
    bad.write_text(patch_text.replace(" alpha" + nl, " ALPHA" + nl), encoding="utf-8")
    target.write_text("".join(original), encoding="utf-8", newline="")
    report = apply_to_tree(site, bad)
    assert report["sub/mod.py"].startswith("error:")
    assert target.read_text(encoding="utf-8").splitlines() == ["alpha", "beta", "gamma"]

    # 解析与匹配原语的最小直验（错位拒绝路径依赖它们）
    diffs = parse_patch(patch_text)
    assert len(diffs) == 1
    assert diffs[0].rel_path == "sub/mod.py"
    assert _find_block(["x" + nl, "beta" + nl], ["beta" + nl], 0) == 1
    assert _find_block(["x" + nl], ["beta" + nl], 0) == -1


def test_apply_upstream_patch_cli_and_site_packages_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """应用器 CLI 面（供给链入口）：main 直跑 + site-packages 双布局解析 + 缺布局报错。"""
    from patches import apply_upstream_patch as applier

    site = tmp_path / "site-packages"
    pkg = site / "hindsight_api"
    pkg.mkdir(parents=True)
    (pkg / "mod.py").write_text("alpha\n", encoding="utf-8", newline="")
    patch_path = tmp_path / "p.patch"
    patch_path.write_text(
        "\n".join(
            [
                "diff --git a/hindsight_api/mod.py b/hindsight_api/mod.py",
                "--- a/hindsight_api/mod.py",
                "+++ b/hindsight_api/mod.py",
                "@@ -1,1 +1,2 @@",
                " alpha",
                "+beta",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    rc = applier.main(["--site-packages", str(site), "--patch", str(patch_path)])
    assert rc == 0
    assert (pkg / "mod.py").read_text(encoding="utf-8") == "alpha\nbeta\n"
    assert "[apply_upstream_patch] mod.py: applied" in capsys.readouterr().out

    # --aux-venv-root 双布局解析（win Lib/site-packages / unix lib/python3.12）
    win_root = tmp_path / "winroot"
    win_site = win_root / "Lib" / "site-packages"
    win_site.mkdir(parents=True)
    assert applier._find_site_packages(win_root) == win_site
    unix_root = tmp_path / "unixroot"
    unix_site = unix_root / "lib" / "python3.12" / "site-packages"
    unix_site.mkdir(parents=True)
    assert applier._find_site_packages(unix_root) == unix_site

    with pytest.raises(SystemExit):
        applier._find_site_packages(tmp_path / "emptyroot")


def test_apply_upstream_patch_edge_paths(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """应用器边缘路径：缺目标文件的 error 上抛出口（exit 1）、删除行块、空块原语。"""
    from patches import apply_upstream_patch as applier
    from patches.apply_upstream_patch import _contains_block, _find_block, apply_to_tree, parse_patch

    nl = chr(10)
    site = tmp_path / "site-packages"
    pkg = site / "hindsight_api"
    pkg.mkdir(parents=True)

    # (a) 目标文件缺失 -> error 项 + main 返回 1（供给流可见失败，不静默）
    patch_path = tmp_path / "missing.patch"
    patch_path.write_text(
        nl.join(
            [
                "diff --git a/hindsight_api/ghost.py b/hindsight_api/ghost.py",
                "--- a/hindsight_api/ghost.py",
                "+++ b/hindsight_api/ghost.py",
                "@@ -1,1 +1,2 @@",
                " alpha",
                "+beta",
            ]
        )
        + nl,
        encoding="utf-8",
    )
    report = apply_to_tree(site, patch_path)
    assert report["ghost.py"].startswith("error:")
    rc = applier.main(["--site-packages", str(site), "--patch", str(patch_path)])
    assert rc == 1
    assert "error" in capsys.readouterr().out

    # (b) 纯删除行块（"-" 行只进 old_block）+ 应用后幂等
    target = pkg / "del.py"
    target.write_text("a" + nl + "b" + nl, encoding="utf-8", newline="")
    del_patch = tmp_path / "del.patch"
    del_patch.write_text(
        nl.join(
            [
                "diff --git a/hindsight_api/del.py b/hindsight_api/del.py",
                "--- a/hindsight_api/del.py",
                "+++ b/hindsight_api/del.py",
                "@@ -1,2 +1,1 @@",
                " a",
                "-b",
            ]
        )
        + nl,
        encoding="utf-8",
    )
    assert apply_to_tree(site, del_patch) == {"del.py": "applied"}
    assert target.read_text(encoding="utf-8") == "a" + nl
    assert apply_to_tree(site, del_patch) == {"del.py": "already"}

    # (c) 空块原语边界 + 解析形状（old/new 块分工）
    assert _find_block(["x"], [], 3) == 3
    assert _contains_block(["x"], []) is False
    hunk = parse_patch(del_patch.read_text(encoding="utf-8"))[0].hunks[0]
    assert hunk.old_block == ["a" + nl, "b" + nl]  # 上下文行剥前导空格，删除行剥 "-"
    assert hunk.new_block == ["a" + nl]

    # (d) 防御分支：@@ 前出现的类内容行（无 hunk 归属）被解析器安全忽略
    stray = parse_patch("some stray content" + nl + del_patch.read_text(encoding="utf-8"))
    assert len(stray) == 1
    assert stray[0].hunks


def test_batch_threshold_triggers_run() -> None:
    """AC-3 阈值触发：待嵌账本达到配置阈值即触发一次批处理。"""
    api = _StubApi(pending=0)
    sched = _make_scheduler(api, resolve_config({"batch_threshold": 3}))

    async def scenario() -> None:
        api.write_pending(2)  # 低于阈值
        await sched.note_write()
        assert api.trigger_reasons == []
        api.write_pending(1)  # 达到阈值 3
        result = await sched.note_write()
        assert result is not None
        assert result["reason"] == "threshold"
        assert api.trigger_reasons == ["threshold"]

    asyncio.run(scenario())


def test_below_threshold_no_run() -> None:
    """AC-3 未到阈值不触发：只累积账本，不加载模型不跑批处理。"""
    api = _StubApi(pending=0, loaded=False)
    sched = _make_scheduler(api, resolve_config({"batch_threshold": 20}))

    async def scenario() -> None:
        for _ in range(19):
            api.write_pending(1)
            assert await sched.note_write() is None
        assert api.trigger_reasons == []
        assert api.loaded is False  # 未加载模型

    asyncio.run(scenario())


def test_bulk_import_triggers_run() -> None:
    """AC-4 导入即触发：单次导入 chunk 数达到导入阈值立即触发，不等攒批阈值。"""
    api = _StubApi(pending=100)  # 既有存量 100（攒批阈值 200 下不会阈值触发）
    sched = _make_scheduler(api, resolve_config({"batch_threshold": 200, "bulk_import_chunks": 50}))

    async def scenario() -> None:
        await sched.write_guard()
        api.write_pending(50)  # 单次导入 50 chunks
        result = await sched.note_write()
        assert result is not None
        assert result["reason"] == "bulk_import"
        assert api.trigger_reasons == ["bulk_import"]

    asyncio.run(scenario())


def test_triggers_coalesce_into_one_run() -> None:
    """AC-4 重复触发合并：导入与攒批条件同时满足只跑一轮批处理。"""
    api = _StubApi(pending=80)
    sched = _make_scheduler(api, resolve_config({"batch_threshold": 20, "bulk_import_chunks": 50}))

    async def scenario() -> None:
        await sched.write_guard()
        api.write_pending(50)  # 同一次写入同时满足 bulk（delta 50）与 threshold（pending 130 ≥ 20）
        results = await asyncio.gather(sched.note_write(), sched.trigger("threshold"))
        # 两个触发源只有一轮真正建操作；另一方被上游 enqueue 去重合并（deduplicated=True）
        assert len(api.trigger_reasons) == 1, f"并发触发应合并为一轮，实得 {api.trigger_reasons}"
        assert [r["deduplicated"] for r in results if r is not None].count(True) == 1, (
            "合并方应拿到上游 deduplicated 标记"
        )

    asyncio.run(scenario())


def test_interval_backstop_runs_when_pending() -> None:
    """AC-5 到期且有增量才跑：超间隔且待嵌 > 0 → 触发一次批处理。"""
    clock = {"t": 1000.0}
    api = _StubApi(pending=5)
    sched = _make_scheduler(
        api,
        resolve_config({"backstop_interval_secs": 100}),
        now=lambda: clock["t"],
    )

    async def scenario() -> None:
        clock["t"] = 1050.0  # 未到间隔
        assert await sched.poll_tick() is None
        clock["t"] = 1100.0  # 超间隔且有增量
        result = await sched.poll_tick()
        assert result is not None
        assert result["reason"] == "backstop"
        assert api.trigger_reasons == ["backstop"]
        # 刚跑完立即再 tick：last_run 已更新（可观测），不再重复触发
        assert sched.last_run_ts == 1100.0
        assert await sched.poll_tick() is None

    asyncio.run(scenario())


def test_interval_backstop_skips_when_no_pending() -> None:
    """AC-5 无增量不跑：超间隔且待嵌 = 0 → 不加载模型不跑批处理（空转零加载）。"""
    clock = {"t": 1000.0}
    api = _StubApi(pending=0, loaded=False)
    sched = _make_scheduler(
        api,
        resolve_config({"backstop_interval_secs": 100}),
        now=lambda: clock["t"],
    )

    async def scenario() -> None:
        clock["t"] = 999999.0  # 远超间隔
        assert await sched.poll_tick() is None
        assert api.trigger_reasons == []
        assert api.loaded is False  # 空转零加载

    asyncio.run(scenario())


def test_clock_injection(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-5 时序可判：时序判定用可注入时钟（模块命名空间打桩），不依赖真实墙钟。"""
    import embedding_on_demand as od

    fake = {"t": 1000.0}
    monkeypatch.setattr(od, "_now", lambda: fake["t"])  # fake clock 于模块命名空间打桩
    api = _StubApi(pending=3)
    sched = _make_scheduler(api, resolve_config({"backstop_interval_secs": 100}))

    # 构造时读取的 last_run 基准同样取注入时钟
    async def scenario() -> None:
        # 假时钟不动（哪怕真实世界流逝）→ 永不触发
        assert await sched.poll_tick() is None
        assert await sched.poll_tick() is None
        assert api.trigger_reasons == []
        fake["t"] += 100  # 假时钟跨过间隔 → 立即触发（与真实墙钟无关）
        result = await sched.poll_tick()
        assert result is not None
        assert result["reason"] == "backstop"

    asyncio.run(scenario())


class _BrokenApi:
    """status 恒失败的桩（外部依赖故障形态：API 不可达/端点异常）。"""

    async def status(self) -> dict[str, Any]:
        raise RuntimeError("api down")

    async def trigger(self, reason: str) -> dict[str, Any]:  # pragma: no cover — 不应被触达
        raise AssertionError("trigger must not be reached when status fails")


def test_status_failure_paths_degrade_without_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    """账本读取失败三路径（写前/写后/兜底）都降级不抛——写入本体与轮询循环不被拖垮。"""
    import embedding_on_demand as od

    monkeypatch.setattr(od, "_now", lambda: 10**9)  # 远超任意兜底间隔
    sched = EmbeddingOnDemand(resolve_config({}), status_fn=_BrokenApi().status, trigger_fn=_BrokenApi().trigger)

    async def scenario() -> None:
        await sched.write_guard()  # 快照失败 → before=None，不抛
        assert await sched.note_write() is None  # 写后判定失败 → None，不抛
        assert await sched.poll_tick() is None  # 兜底判定失败 → 本轮放弃，不抛

    asyncio.run(scenario())


def test_bulk_delta_falls_back_to_total_when_guard_missing() -> None:
    """写前快照缺失（write_guard 未调）→ 增量口径不可用，按总量口径判攒批阈值。"""
    api = _StubApi(pending=0)
    sched = _make_scheduler(api, resolve_config({"batch_threshold": 5, "bulk_import_chunks": 50}))

    async def scenario() -> None:
        api.write_pending(6)  # 未 write_guard，总量 6 ≥ 5
        result = await sched.note_write()
        assert result is not None
        assert result["reason"] == "threshold"  # 不是 bulk_import（无 before 基准）

    asyncio.run(scenario())


# ═════════════════════════════════════════════════════════════════════
# 第 1.5 层：server.py 运行时接线（deferred 档注入/调度器生命周期/写后钩子）
# ═════════════════════════════════════════════════════════════════════


class _StubClient:
    """aretain 成功的最小 hindsight 客户端桩（外部依赖：上游 HTTP）。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def aretain(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)

        class _R:
            id = "doc-1"

        return _R()


class _RecordingSched:
    """note_write 记录器（验证写后钩子真实触达调度器）。"""

    def __init__(self, raise_on_note: bool = False) -> None:
        self.notes = 0
        self._raise = raise_on_note

    async def note_write(self) -> None:
        self.notes += 1
        if self._raise:
            raise RuntimeError("boom")


def test_apply_on_demand_env_sync_noop_deferred_injects(monkeypatch: pytest.MonkeyPatch) -> None:
    """deferred 档注入三开关（setdefault），sync 档零注入，显式 env 逃生口最高优先。"""
    for key in (
        "HINDSIGHT_API_EMBEDDINGS_WRITE_DEFERRED",
        "HINDSIGHT_API_EMBEDDINGS_LAZY_LOAD",
        "HINDSIGHT_API_EMBEDDINGS_IDLE_UNLOAD_SECS",
    ):
        monkeypatch.delenv(key, raising=False)
    _server._apply_on_demand_env(resolve_config({"write_mode": "sync"}))
    assert os.environ.get("HINDSIGHT_API_EMBEDDINGS_WRITE_DEFERRED") is None
    assert os.environ.get("HINDSIGHT_API_EMBEDDINGS_LAZY_LOAD") is None

    _server._apply_on_demand_env(resolve_config({"write_mode": "deferred", "model_idle_unload_secs": 900}))
    assert os.environ.get("HINDSIGHT_API_EMBEDDINGS_WRITE_DEFERRED") == "1"
    assert os.environ.get("HINDSIGHT_API_EMBEDDINGS_LAZY_LOAD") == "1"
    assert os.environ.get("HINDSIGHT_API_EMBEDDINGS_IDLE_UNLOAD_SECS") == "900"

    # 显式 env 已设（逃生口）→ setdefault 不覆盖；0 窗不注入 idle 键
    monkeypatch.setenv("HINDSIGHT_API_EMBEDDINGS_LAZY_LOAD", "0")
    monkeypatch.delenv("HINDSIGHT_API_EMBEDDINGS_IDLE_UNLOAD_SECS", raising=False)
    _server._apply_on_demand_env(resolve_config({"write_mode": "deferred", "model_idle_unload_secs": 0}))
    assert os.environ.get("HINDSIGHT_API_EMBEDDINGS_LAZY_LOAD") == "0"
    assert os.environ.get("HINDSIGHT_API_EMBEDDINGS_IDLE_UNLOAD_SECS") is None


def test_admin_embeddings_request_parses_and_normalizes(monkeypatch: pytest.MonkeyPatch) -> None:
    """管理端点同步调用：dict 透传、非 dict 归空、HTTPError 原样上抛（探测面消费）。"""
    import urllib.error
    import urllib.request

    class _Resp:
        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *a: Any) -> None:
            return None

        def read(self) -> bytes:
            return b'{"pending": 3}'

    calls: list[tuple[str, str]] = []

    def fake_urlopen(req: Any, timeout: Any) -> Any:
        calls.append((req.full_url, req.get_method()))
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    out = _server._admin_embeddings_request("http://127.0.0.1:1", "/v1/default/embeddings/status")
    assert out == {"pending": 3}
    assert calls == [("http://127.0.0.1:1/v1/default/embeddings/status", "GET")]

    def _raise_http_error(*_a: Any, **_k: Any) -> Any:
        raise urllib.error.HTTPError("u", 404, "nf", {}, b"")  # type: ignore[arg-type]

    monkeypatch.setattr(urllib.request, "urlopen", _raise_http_error)
    with pytest.raises(urllib.error.HTTPError):
        _server._admin_embeddings_request("http://127.0.0.1:1", "/v1/default/embeddings/status")


def test_start_on_demand_scheduler_paths(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """调度器生命周期：配置缺失/patch 缺失不起；成功起并在 unload 收口。"""
    import asyncio as _aio

    async def scenario() -> None:
        # (a) sync 档（scheduler_enabled=False）→ 直接返回
        monkeypatch.setattr(_server, "_on_demand_cfg", resolve_config({"write_mode": "sync"}))
        monkeypatch.setattr(_server, "_on_demand", None)
        monkeypatch.setattr(_server, "_on_demand_task", None)
        await _server._start_on_demand_scheduler("http://127.0.0.1:1")
        assert _server._on_demand is None

        # (b) patch 缺失（管理端点不可达）→ warn + 不起
        def _raise_sync(*a: Any) -> dict[str, Any]:
            raise RuntimeError("404")

        monkeypatch.setattr(_server, "_on_demand_cfg", resolve_config({}))
        monkeypatch.setattr(_server, "_admin_embeddings_request", _raise_sync)
        await _server._start_on_demand_scheduler("http://127.0.0.1:1")
        assert _server._on_demand is None

        # (c) 成功 → 调度器 + 轮询任务在位；status/trigger 回调可用；unload 收口清干净
        def _ok_sync(*a: Any) -> dict[str, Any]:
            return {"pending": 0}

        monkeypatch.setattr(_server, "_admin_embeddings_request", _ok_sync)
        await _server._start_on_demand_scheduler("http://127.0.0.1:1")
        assert _server._on_demand is not None
        assert _server._on_demand_task is not None
        assert (await _server._on_demand._status_fn()) == {"pending": 0}
        assert (await _server._on_demand._trigger_fn("backstop")) == {"pending": 0}
        await _server._stop_on_demand()
        assert _server._on_demand is None
        assert _server._on_demand_task is None

    _aio.run(scenario())


def test_on_demand_loop_survives_poll_error(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """兜底轮询体：poll_tick 抛错只留痕继续；CancelledError 透传（收口语义）。"""

    class _BrokenSched:
        def __init__(self) -> None:
            self.ticks = 0

        async def poll_tick(self) -> None:
            self.ticks += 1
            if self.ticks == 1:
                raise RuntimeError("poll boom")  # 可重试异常：吞掉留痕继续
            raise asyncio.CancelledError()  # 收口取消：透传退出

    sched = _BrokenSched()
    monkeypatch.setattr(_server, "_on_demand", sched)

    async def fake_sleep(_s: float) -> None:
        if sched.ticks >= 3:
            raise asyncio.CancelledError()

    monkeypatch.setattr(_server.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_server._on_demand_loop())
    assert sched.ticks == 2  # tick1 可重试异常被吞（留痕继续），tick2 取消透传退出（收口语义）
    assert any("兜底轮询异常" in r.getMessage() for r in caplog.records)


def test_on_demand_note_write_swallows_failure() -> None:
    """写后钩子：调度器异常被吞（兜底轮询兜底），绝不把写入判失败。"""
    async def scenario() -> None:
        _server._on_demand = _RecordingSched(raise_on_note=True)
        await _server._on_demand_note_write()  # 不抛
        _server._on_demand = None
        await _server._on_demand_note_write()  # 未装配 → 直接返回

    asyncio.run(scenario())


def test_retain_and_import_hooks_reach_scheduler(monkeypatch: pytest.MonkeyPatch) -> None:
    """deferred 档写后钩子：retain/import_document 成功后触达调度器（AC-3 触发面接线）。"""

    async def scenario() -> None:
        client = _StubClient()
        sched = _RecordingSched()
        monkeypatch.setattr(_server, "_client", client)
        monkeypatch.setattr(_server, "_on_demand", sched)
        monkeypatch.setattr(_server, "_init_inflight", None)

        out = await _server.hindsight_retain(content="接线验证内容", bank_id="wiring_bank")
        assert out["stored"] is True
        assert out["id"] == "doc-1"
        assert sched.notes == 1

        out = await _server.hindsight_import_document(bank_id="wiring_bank", text="导入文本")
        assert out["chunks_imported"] == 1
        assert sched.notes == 2

    asyncio.run(scenario())


def test_on_unload_stops_scheduler(monkeypatch: pytest.MonkeyPatch) -> None:
    """unload 收口：调度器任务取消清引用（进程级生命周期闭环）。"""
    import asyncio as _aio

    async def scenario() -> None:
        async def _noop_loop() -> None:
            await _aio.sleep(3600)

        monkeypatch.setattr(_server, "_on_demand", _RecordingSched())
        monkeypatch.setattr(_server, "_client", None)
        monkeypatch.setattr(_server, "_api_process", None)
        task = asyncio.get_running_loop().create_task(_noop_loop())
        monkeypatch.setattr(_server, "_on_demand_task", task)
        await _server._on_unload({})
        assert _server._on_demand is None
        assert _server._on_demand_task is None
        assert task.cancelled()

    _aio.run(scenario())


def test_kb_upload_hook_reaches_scheduler(monkeypatch: pytest.MonkeyPatch) -> None:
    """deferred 档 KB 上传钩子：upload 成功后触达调度器（AC-4 导入触发面接线）。"""
    import base64 as _b64

    import knowledge_base as kb_mod

    async def _fake_upload(**kwargs: Any) -> dict[str, Any]:
        return {"item_id": "it-1", "chunks_imported": 1}

    captured: dict[str, Any] = {}

    async def _spy_upload(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return await _fake_upload(**kwargs)

    monkeypatch.setattr(kb_mod, "upload_document", _spy_upload)
    monkeypatch.setattr(_server, "_client", object())
    sched = _RecordingSched()
    monkeypatch.setattr(_server, "_on_demand", sched)

    boundary = "testboundary123"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="doc.txt"\r\n'
        "Content-Type: text/plain\r\n"
        "\r\n"
        "hello kb\r\n"
        f"--{boundary}--\r\n"
    ).encode()

    async def scenario() -> dict[str, Any]:
        resp = await _server._handle_kb_domain(
            path="/ext/hindsight_memory_service/knowledge-base/upload",
            method="POST",
            raw_body=_b64.b64encode(body).decode("ascii"),
            query={},
            headers={"content-type": f"multipart/form-data; boundary={boundary}"},
        )
        return resp if isinstance(resp, dict) else {}

    result = asyncio.run(scenario())
    body = json.loads(_b64.b64decode(result["data"]["body"]).decode("utf-8"))
    assert body.get("chunks_imported") == 1
    assert captured.get("filename") == "doc.txt"
    assert sched.notes == 1  # 上传成功 → 写后钩子触达调度器


# ═════════════════════════════════════════════════════════════════════
# 第二层：隔离实例集成（AC-1 / AC-2 / AC-6 / AC-7 / AC-9）
# ═════════════════════════════════════════════════════════════════════


def _admin(base_url: str, path: str, method: str = "GET") -> dict[str, Any]:
    """调上游 embeddings 管理端点（patch 入口面）。"""
    req = urllib.request.Request(f"{base_url}{path}", method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return dict(json.loads(resp.read().decode("utf-8")))
    except urllib.error.HTTPError as exc:  # type: ignore[attr-defined]
        body = exc.read().decode("utf-8", errors="replace")
        raise AssertionError(f"管理端点 {method} {path} 失败 status={exc.code} body={body[:300]}") from exc


def _to_dict(item: Any) -> dict[str, Any]:
    """客户端模型对象/dict → dict（测试侧取回原文用）。"""
    if hasattr(item, "model_dump"):
        return dict(item.model_dump())
    if isinstance(item, dict):
        return item
    return dict(vars(item)) if hasattr(item, "__dict__") else {"raw": str(item)}


async def _commit_bytes(stack: _Stack) -> int:
    """API 进程提交量（WP-K 口径）——经上游 status 自报（跨进程读计数在本环境
    受沙箱掩蔽，子进程自报 PrivateUsage 才是真实提交量）。"""
    value = (await stack.status()).get("process_commit_bytes")
    assert isinstance(value, int), f"status 未返回 process_commit_bytes 数值: {value!r}"
    assert value > 0, f"process_commit_bytes 必须为正: {value!r}"
    return value


async def _wait_until(predicate: Any, timeout_s: float, what: str) -> None:
    """轮询等待异步条件成立；超时带上下文失败。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.5)
    raise AssertionError(f"等待超时（{timeout_s:.0f}s）：{what}")


def _pending_is(stack: _Stack, bank: str, target: int) -> Any:
    """构造「bank 待嵌数 == target」的异步谓词（_wait_until 消费）。"""

    async def check() -> bool:
        return await stack.pending(bank) == target

    return check


def _status_is(stack: _Stack, key: str, target: Any) -> Any:
    """构造「status[key] == target」的异步谓词（_wait_until 消费）。"""

    async def check() -> bool:
        return (await stack.status()).get(key) == target

    return check


def _backfilled_at_least(stack: _Stack, floor: int) -> Any:
    """构造「本进程补嵌已嵌条数 ≥ floor」的异步谓词（_wait_until 消费）。

    计数取上游补嵌专用计数（backfill_embedded_total，只算账本补嵌行）——全局
    encode 计数含查询向量化/初始化探针/mental-model 刷新，不能做增量口径断言。
    """

    async def check() -> bool:
        return int((await stack.status()).get("backfill_embedded_total", 0)) >= floor

    return check


class _Stack:
    """一个隔离实例上的 API 生命周期助手（spawn/杀/重生 + 客户端 + 管理端点）。"""

    def __init__(self, plan: HindsightIsolationPlan, extra_env: dict[str, str]) -> None:
        self.plan = plan
        self.extra_env = extra_env
        self.proc: Any = None
        self.data_dir = plan.data_dir / "api_runtime"
        self.data_dir.mkdir(parents=True, exist_ok=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.plan.api_port}"

    async def start(self) -> None:
        """spawn API 并等就绪（协程：可入既有事件循环，重启用例在 async 场景内调）。"""
        for key, value in {**self.plan.env_vars(), **self.extra_env}.items():
            os.environ[key] = value
        # fail-closed 预检第四件：隔离三要件确实在子进程将收到的同一份 env 里
        assert_env_injected(os.environ, self.plan)
        self.proc, stderr_path = _server._start_api_server(self.plan.api_port, str(self.data_dir))
        await _server._wait_api_ready(self.base_url, self.proc, str(stderr_path))

    def kill(self) -> None:
        if self.proc is not None:
            _server.kill_process_tree(self.proc.pid)
            self.proc = None

    async def client(self) -> Any:
        _mount_sidecar_client_path()
        from hindsight_client import Hindsight  # noqa: PLC0415

        return Hindsight(base_url=self.base_url)

    async def status(self, bank_id: str | None = None) -> dict[str, Any]:
        suffix = f"?bank_id={bank_id}" if bank_id else ""
        return _admin(self.base_url, f"/v1/default/embeddings/status{suffix}")

    async def backfill(self) -> dict[str, Any]:
        return _admin(self.base_url, "/v1/default/embeddings/backfill", "POST")

    async def unload(self) -> dict[str, Any]:
        return _admin(self.base_url, "/v1/default/embeddings/unload", "POST")

    async def pending(self, bank_id: str | None = None) -> int:
        return int((await self.status(bank_id))["pending"])

    async def retain_direct(self, client: Any, bank: str, content: str, document_id: str | None = None) -> Any:
        """直存写入（零 LLM；deferred 档下落账本不向量化）。"""
        from direct_store import DIRECT_STORE_STRATEGY, ensure_direct_strategy  # noqa: PLC0415

        await ensure_direct_strategy(client, bank)
        item: dict[str, Any] = {
            "content": content,
            "metadata": {"memory_type": "semantic"},
            "tags": ["type:semantic"],
            "strategy": DIRECT_STORE_STRATEGY,
        }
        return await client.aretain_batch(
            bank_id=bank,
            items=[item],
            document_id=document_id,
        )


_ON_DEMAND_ENV = {
    "HINDSIGHT_API_EMBEDDINGS_PROVIDER": "onnx",
    "HINDSIGHT_API_EMBEDDINGS_ONNX_MODEL_ID": "BAAI/bge-m3",
    "HINDSIGHT_API_EMBEDDINGS_ONNX_QUERY_PREFIX": "",
    "HINDSIGHT_API_EMBEDDINGS_ONNX_PASSAGE_PREFIX": "",
    "HINDSIGHT_API_EMBEDDINGS_ONNX_DIMENSIONS": "1024",
    "HINDSIGHT_API_EMBEDDINGS_LAZY_LOAD": "1",
    "HINDSIGHT_API_EMBEDDINGS_IDLE_UNLOAD_SECS": "0",  # 单元内不受空闲卸载干扰；AC-1 用例单独起进程
    "HINDSIGHT_API_EMBEDDINGS_WRITE_DEFERRED": "1",
    "HINDSIGHT_API_EMBEDDINGS_BACKFILL_BATCH_SIZE": "8",
    # 与 server.py `_LOCAL_EMBEDDINGS_ENVS` 同口径：huggingface.co 直连在本机
    # 不可达（2026-12-12 全量实证：懒加载模型拉取 WinError 10060 → recall 500），
    # 模型下载必须走 hf-mirror，且禁 xet 协议（镜像 xet 协商不完整）。
    "HF_ENDPOINT": "https://hf-mirror.com",
    "HF_HUB_DISABLE_XET": "1",
    # LLM 段哑值（直存零 LLM；bank 管理不调用 LLM）。base_url 钉死本机不可达
    # 端口：子进程会按 cwd 加载 .env（真实云端端点），哑 key 外发=骚扰真
    # provider——显式 env 优先于 .env，把一切 LLM 调用（自动整合等后台噪声）
    # 打到不可达地址，零外发请求。
    "HINDSIGHT_API_LLM_PROVIDER": "openai",
    "HINDSIGHT_API_LLM_API_KEY": "sk-on-demand-dummy",
    "HINDSIGHT_API_LLM_MODEL": "on-demand-dummy-model",
    "HINDSIGHT_API_LLM_BASE_URL": "http://127.0.0.1:9/v1",
    "HINDSIGHT_API_RERANKER_PROVIDER": "rrf",
}


def _make_plan(lane: str, tmp_path: Path) -> HindsightIsolationPlan:
    try:
        plan = create_plan(
            lane,
            tmp_path / "hindsight_on_demand_data",
            api_port_candidates=[18424],
            pg_port_candidates=[55435],
        )
    except Exception as exc:  # noqa: BLE001 —— IsolationPrecheckError 原样可见
        pytest.skip(f"[hindsight 隔离] 预检未过，fail-closed skip（绝不回落默认坐标连生产）: {exc}")
    assert not plan.instance_data_dir.exists(), "隔离实例目录应全新随机，不得复用"
    return plan


def test_lazy_load_on_first_recall(tmp_path: Path) -> None:
    """AC-2 懒加载：模型未加载态发起 recall → 有界窗内加载完成，recall 正常返回，只加载一次。"""
    if not _AUX_VENV_OK:
        pytest.skip(_REASON_NO_VENV)
    plan = _make_plan("lazy-recall", tmp_path)
    stack = _Stack(plan, _ON_DEMAND_ENV)
    try:
        asyncio.run(stack.start())
        status = _admin(stack.base_url, "/v1/default/embeddings/status")
        assert status["loaded"] is False, "lazy 档启动后模型不应预载"
        assert status["lazy_load"] is True

        _mount_sidecar_client_path()
        from hindsight_client import Hindsight  # noqa: PLC0415

        client = Hindsight(base_url=stack.base_url)
        bank = "lazy_bank"

        async def recall() -> Any:
            await client.acreate_bank(bank_id=bank)
            return await client.arecall(bank_id=bank, query="什么都可以")

        started = time.monotonic()
        result = asyncio.run(recall())
        assert time.monotonic() - started < 120, "recall 应在有界窗内完成（含模型加载）"
        assert result is not None

        status = _admin(stack.base_url, "/v1/default/embeddings/status")
        assert status["loaded"] is True, "recall 应触发模型加载"
        assert status["load_count"] == 1, f"全程只发生一次模型加载，实得 load_count={status['load_count']}"
        assert status["encode_calls"] >= 1  # 查询向量化确实发生
    finally:
        stack.kill()
        cleanup_instance(plan, aux_python=_AUX_PYTHON, api_pid=None)


def test_concurrent_calls_single_load(tmp_path: Path) -> None:
    """AC-2 并发去重：并发 N 个需要模型的调用只触发一次加载（其余等待同一加载完成）。"""
    if not _AUX_VENV_OK:
        pytest.skip(_REASON_NO_VENV)
    plan = _make_plan("concurrent", tmp_path)
    stack = _Stack(plan, _ON_DEMAND_ENV)
    try:
        asyncio.run(stack.start())
        _mount_sidecar_client_path()
        from hindsight_client import Hindsight  # noqa: PLC0415

        client = Hindsight(base_url=stack.base_url)
        bank = "concurrent_bank"

        async def fanout() -> tuple[list[Any], int, dict[str, Any]]:
            await client.acreate_bank(bank_id=bank)
            # 先制造一次已加载基线，再卸载回冷态（保证从同一冷态并发起跑）
            await client.arecall(bank_id=bank, query="预热")
            status = await stack.status()
            assert status["loaded"] is True
            assert (await stack.unload())["unloaded"] is True
            baseline = (await stack.status())["load_count"]

            async def one(i: int) -> Any:
                return await client.arecall(bank_id=bank, query=f"并发查询 {i}")

            results = list(await asyncio.gather(*(one(i) for i in range(6))))
            after = await stack.status()
            return results, baseline, after

        results, baseline, after = asyncio.run(fanout())

        assert all(r is not None for r in results), "全部并发调用都应成功返回"
        assert after["loaded"] is True
        assert after["load_count"] - baseline == 1, (
            f"并发调用应只触发一次加载，实得 {after['load_count'] - baseline} 次"
        )
    finally:
        stack.kill()
        cleanup_instance(plan, aux_python=_AUX_PYTHON, api_pid=None)


def test_idle_unload_releases_model(tmp_path: Path) -> None:
    """AC-1 空闲卸载：向量化后静置超空闲窗，模型会话释放、提交量回落底座水平。"""
    if not _AUX_VENV_OK:
        pytest.skip(_REASON_NO_VENV)
    plan = _make_plan("idle-unload", tmp_path)
    env = {**_ON_DEMAND_ENV, "HINDSIGHT_API_EMBEDDINGS_IDLE_UNLOAD_SECS": "5"}
    stack = _Stack(plan, env)
    try:
        asyncio.run(stack.start())
        asyncio.run(_scenario_idle(stack))
    finally:
        stack.kill()
        cleanup_instance(plan, aux_python=_AUX_PYTHON, api_pid=None)


async def _scenario_idle(stack: _Stack) -> None:
    client = await stack.client()
    bank = "idle_bank"
    await client.acreate_bank(bank_id=bank)
    await stack.retain_direct(client, bank, "空闲卸载验证内容（直存一行）")
    await stack.backfill()
    await _wait_until(_pending_is(stack, bank, 0), 120, "backfill 完成")
    await _wait_until(_status_is(stack, "loaded", True), 120, "模型已加载")
    loaded_commit = await _commit_bytes(stack)
    assert loaded_commit > 1_200_000_000, f"模型加载态提交量应含 ≈1.49GB 权重，实得 {loaded_commit}"

    # 静置超空闲窗（窗 5s + 看门狗扫描余量）
    await _wait_until(_status_is(stack, "loaded", False), 90, "空闲窗后模型卸载")
    unloaded_commit = await _commit_bytes(stack)
    saved = loaded_commit - unloaded_commit
    assert saved > 900_000_000, f"卸载应释放模型权重量级（实测 ≈1.49GB），实得释放 {saved} 字节"
    assert unloaded_commit < 900_000_000, f"空闲态提交量应回落底座水平（≈441MB±余量），实得 {unloaded_commit}"


def test_unload_keeps_process_serving(tmp_path: Path) -> None:
    """AC-1 卸载不伤进程：卸载后 documents 原文可取、/health 200、进程不退出不重启。"""
    if not _AUX_VENV_OK:
        pytest.skip(_REASON_NO_VENV)
    plan = _make_plan("unload-serve", tmp_path)
    stack = _Stack(plan, _ON_DEMAND_ENV)
    try:
        asyncio.run(stack.start())
        asyncio.run(_scenario_unload_serving(stack))
    finally:
        stack.kill()
        cleanup_instance(plan, aux_python=_AUX_PYTHON, api_pid=None)


async def _scenario_unload_serving(stack: _Stack) -> None:
    client = await stack.client()
    bank = "serve_bank"
    await client.acreate_bank(bank_id=bank)
    content = "卸载不伤进程验证：documents 原文/tag 定向可读（唯一指纹 fngerprint-9f27）"
    await stack.retain_direct(client, bank, content, document_id="serve-doc-1")
    await stack.backfill()
    await _wait_until(_pending_is(stack, bank, 0), 120, "backfill 完成")

    assert (await stack.unload())["unloaded"] is True
    pid_before = stack.proc.pid
    with urllib.request.urlopen(f"{stack.base_url}/health", timeout=5) as resp:
        assert resp.status == 200
    doc = _to_dict(await client.documents.get_document(bank_id=bank, document_id="serve-doc-1"))
    texts = json.dumps(doc, ensure_ascii=False)
    assert "fngerprint-9f27" in texts, "卸载后 documents API 原文仍可取"
    assert stack.proc.poll() is None, "进程不退出不重启"
    assert stack.proc.pid == pid_before, "进程不退出不重启"


def test_run_processes_only_pending(tmp_path: Path) -> None:
    """AC-6 增量口径：批处理输入恰为账本未嵌条目；完成后账本清空、已嵌不重算（计数断言）。"""
    if not _AUX_VENV_OK:
        pytest.skip(_REASON_NO_VENV)
    plan = _make_plan("incremental", tmp_path)
    stack = _Stack(plan, _ON_DEMAND_ENV)
    try:
        asyncio.run(stack.start())
        asyncio.run(_scenario_incremental(stack))
    finally:
        stack.kill()
        cleanup_instance(plan, aux_python=_AUX_PYTHON, api_pid=None)


async def _scenario_incremental(stack: _Stack) -> None:
    client = await stack.client()
    bank = "incremental_bank"
    await client.acreate_bank(bank_id=bank)
    for i in range(3):
        await stack.retain_direct(client, bank, f"增量账本条目 {i}（唯一指纹 inc-{i}）")
    assert await stack.pending(bank) == 3, "写入未嵌 → 账本应记 3 条待嵌"

    before = (await stack.status())["backfill_embedded_total"]
    await stack.backfill()
    await _wait_until(_pending_is(stack, bank, 0), 120, "backfill 完成")
    after = (await stack.status())["backfill_embedded_total"]
    assert after - before == 3, f"批处理向量化条数应恰为账本待嵌总量 3，实得 {after - before}"

    # 完成后再触发一轮：无增量 → 不重算（计数不变）
    await stack.backfill()
    await _wait_until(_pending_is(stack, bank, 0), 30, "二次触发后账本仍空")
    again = (await stack.status())["backfill_embedded_total"]
    assert again == after, f"已嵌存量不得二次向量化，实得多嵌 {again - after} 条"


def test_updated_item_reembedded(tmp_path: Path) -> None:
    """AC-6 更新重嵌：已向量化内容更新按新增量处理（重嵌更新项，不动未变项）。"""
    if not _AUX_VENV_OK:
        pytest.skip(_REASON_NO_VENV)
    plan = _make_plan("update", tmp_path)
    stack = _Stack(plan, _ON_DEMAND_ENV)
    try:
        asyncio.run(stack.start())
        asyncio.run(_scenario_update(stack))
    finally:
        stack.kill()
        cleanup_instance(plan, aux_python=_AUX_PYTHON, api_pid=None)


async def _scenario_update(stack: _Stack) -> None:
    client = await stack.client()
    bank = "update_bank"
    await client.acreate_bank(bank_id=bank)
    await stack.retain_direct(client, bank, "更新前的旧内容（unchanged-stay 指纹）", document_id="upd-doc")
    await stack.retain_direct(client, bank, "不动的另一条（untouched-item 指纹）", document_id="stay-doc")
    await stack.backfill()
    await _wait_until(_pending_is(stack, bank, 0), 120, "首轮 backfill")
    before = (await stack.status())["backfill_embedded_total"]

    # 更新 upd-doc（replace：删旧单元、写新单元 → 新单元入账本）
    await stack.retain_direct(client, bank, "更新后的新内容（updated-new 指纹）", document_id="upd-doc")
    assert await stack.pending(bank) == 1, "更新项应作为新增量入账本"
    await stack.backfill()
    await _wait_until(_pending_is(stack, bank, 0), 120, "更新 backfill")
    after = (await stack.status())["backfill_embedded_total"]
    assert after - before == 1, f"只应重嵌更新项 1 条，实得 {after - before} 条（未变项不得重嵌）"

    upd_doc = _to_dict(await client.documents.get_document(bank_id=bank, document_id="upd-doc"))
    stay_doc = _to_dict(await client.documents.get_document(bank_id=bank, document_id="stay-doc"))
    upd_payload = json.dumps(upd_doc, ensure_ascii=False)
    stay_payload = json.dumps(stay_doc, ensure_ascii=False)
    assert "updated-new" in upd_payload, "更新项原文应替换"
    assert "unchanged-stay" not in upd_payload, "更新项原文应替换"
    assert "untouched-item" in stay_payload, "未变项原文不受影响"


def test_pending_ledger_survives_restart(tmp_path: Path) -> None:
    """AC-7 落盘：待嵌增量账本持久（DB 即账本），进程重启后账本完整、可续跑。"""
    if not _AUX_VENV_OK:
        pytest.skip(_REASON_NO_VENV)
    plan = _make_plan("ledger", tmp_path)
    stack = _Stack(plan, _ON_DEMAND_ENV)
    try:
        asyncio.run(stack.start())
        asyncio.run(_scenario_ledger_restart(stack))
    finally:
        stack.kill()
        cleanup_instance(plan, aux_python=_AUX_PYTHON, api_pid=None)


async def _scenario_ledger_restart(stack: _Stack) -> None:
    client = await stack.client()
    bank = "ledger_bank"
    await client.acreate_bank(bank_id=bank)
    for i in range(2):
        await stack.retain_direct(client, bank, f"重启不丢条目 {i}（ledger-{i}）")
    assert await stack.pending(bank) == 2

    pid_before = stack.proc.pid
    stack.kill()  # 硬杀（无优雅退出）
    assert stack.proc is None
    await stack.start()  # 同一隔离实例（PG 数据在实例名下，不随进程死）
    assert stack.proc.pid != pid_before, "确认是重启后的新进程"
    assert await stack.pending(bank) == 2, "重启后账本必须完整保留"

    await stack.backfill()
    await _wait_until(_pending_is(stack, bank, 0), 120, "重启后续跑完成")
    assert (await stack.status())["backfill_embedded_total"] == 2, "续跑恰好补嵌 2 条（不丢不重）"


def test_interrupted_run_resumes(tmp_path: Path) -> None:
    """AC-7 中断续跑：批处理中断（进程被杀）后重启：已完成不重嵌、未完成续跑。"""
    if not _AUX_VENV_OK:
        pytest.skip(_REASON_NO_VENV)
    plan = _make_plan("resume", tmp_path)
    stack = _Stack(plan, _ON_DEMAND_ENV)
    try:
        asyncio.run(stack.start())
        asyncio.run(_scenario_resume(stack))
    finally:
        stack.kill()
        cleanup_instance(plan, aux_python=_AUX_PYTHON, api_pid=None)


async def _scenario_resume(stack: _Stack) -> None:
    client = await stack.client()
    bank = "resume_bank"
    await client.acreate_bank(bank_id=bank)
    total = 24
    for i in range(total):
        await stack.retain_direct(client, bank, f"中断续跑条目 {i:02d}（resume-{i:02d}）")
    assert await stack.pending(bank) == total

    await stack.backfill()
    # 等第一批（batch_size=8）已嵌即杀（批处理中断）
    await _wait_until(_backfilled_at_least(stack, 8), 180, "第一批补嵌完成")
    encoded_run1 = (await stack.status())["backfill_embedded_total"]
    stack.kill()

    await stack.start()
    pending_after_restart = await stack.pending(bank)
    assert pending_after_restart + encoded_run1 == total, (
        f"账本守恒：已完成 {encoded_run1} + 未完成 {pending_after_restart} 应恰为 {total}"
    )
    await stack.backfill()
    await _wait_until(_pending_is(stack, bank, 0), 180, "续跑完成")
    encoded_run2 = (await stack.status())["backfill_embedded_total"]
    assert encoded_run1 + encoded_run2 == total, (
        f"两轮合计应恰嵌 {total} 条（已完成不重嵌），实得 {encoded_run1 + encoded_run2}"
    )


def test_sync_mode_preserves_current_semantics(tmp_path: Path) -> None:
    """AC-9 sync 档等价：写入即向量化、写后立即可语义检索、不引入批处理账本。"""
    if not _AUX_VENV_OK:
        pytest.skip(_REASON_NO_VENV)
    plan = _make_plan("sync-mode", tmp_path)
    # 显式置 0 而非剔除键：测试进程 os.environ 可能残留此前用例注入的 lazy/deferred
    # 开关（Stack.start 累积写 os.environ），显式 false 才能压过（上游 "0"/"false"=False）。
    sync_env = {
        **_ON_DEMAND_ENV,
        "HINDSIGHT_API_EMBEDDINGS_LAZY_LOAD": "0",
        "HINDSIGHT_API_EMBEDDINGS_WRITE_DEFERRED": "0",
        "HINDSIGHT_API_EMBEDDINGS_IDLE_UNLOAD_SECS": "0",
    }
    stack = _Stack(plan, sync_env)
    try:
        asyncio.run(stack.start())
        asyncio.run(_scenario_sync(stack))
    finally:
        stack.kill()
        cleanup_instance(plan, aux_python=_AUX_PYTHON, api_pid=None)


async def _scenario_sync(stack: _Stack) -> None:
    status = await stack.status()
    assert status["loaded"] is True, "sync 档（无 lazy env）保持现状：启动即预载"
    assert status["write_deferred"] is False
    client = await stack.client()
    bank = "sync_bank"
    await client.acreate_bank(bank_id=bank)
    await stack.retain_direct(client, bank, "同步档立即可检索的唯一指纹 sync-hit-4e1a")

    # 写后立即 recall 命中（与现状逐语义等价）
    result = await client.arecall(bank_id=bank, query="同步档立即可检索")
    items = result.results if hasattr(result, "results") else []
    assert items, "sync 档 retain 返回后 recall 应立即命中"
    blob = json.dumps([i.model_dump() if hasattr(i, "model_dump") else i for i in items], ensure_ascii=False)
    assert "sync-hit-4e1a" in blob

    assert await stack.pending(bank) == 0, "sync 档不引入批处理账本（无待嵌余量）"
