# @feature: FP-0.2.二 内部模块manifest | @vision: V3 可嵌入 | @ci: python-heavy-suites
"""全插件端到端冒烟矩阵——逐个插件验证"能否正常执行"。

范围：plugins/ 下所有带 plugin.json 的插件（system / tools / pipeline / external_mcp）。

对每个 Python sidecar 插件（entry 为 python 且存在 server.py）：
1. 子进程加载 server.py（cwd=插件目录，与生产 sidecar 一致）——模拟内核拉起插件；
2. 断言 AgentOSPlugin 对象存在、工具注册非空；
3. 触发 on_load / on_unload 生命周期（内核 notification 语义）；
4. 对精选的无副作用工具执行真实调用，断言 handler 返回非 None。

用子进程而不是同进程 import 的原因见 plugin_probe.py 文档头：
插件大量使用裸名导入，同进程批量加载必然互相污染 sys.path。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests._hindsight_test_isolation import (
    HindsightIsolationPlan,
    IsolationPrecheckError,
    aux_venv_python,
    cleanup_instance,
    create_plan,
)

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
PROBE = Path(__file__).resolve().parent / "plugin_probe.py"

# 仓库根目录（供 PYTHONPATH）
_SRC = str(ROOT / "src")
_SDK = str(ROOT / "plugins" / "sdk" / "src")
_PLUGINS = str(ROOT / "plugins")

_PROBE_ENV = dict(os.environ)
# 生产等价：内核对 Python sidecar 恒注入 AGENTOS_USER_ROOT（用户数据根），
# on_load 需要用户数据目录的插件（sync_relay/trace_ingestion 等）据此装配
# 存储；探针环境未提供会让装载期就 fail——对齐生产而非放宽插件契约。
if not _PROBE_ENV.get("AGENTOS_USER_ROOT"):
    _probe_user_root = tempfile.mkdtemp(prefix="agentos-smoke-userroot-")
    _PROBE_ENV["AGENTOS_USER_ROOT"] = _probe_user_root
# 探针子进程必须能看到 src（工具实现）/ sdk（SDK 源码）/ plugins。
# 不能用于串判断"是否已存在"——父进程 PYTHONPATH 含全部路径时会把
# join 结果清成空串，导致子进程完全丢路径；必须按路径列表成员判断。
_existing_py_paths = [p for p in _PROBE_ENV.get("PYTHONPATH", "").split(os.pathsep) if p]
_PROBE_ENV["PYTHONPATH"] = os.pathsep.join(
    [p for p in (_SRC, _SDK, _PLUGINS) if p not in _existing_py_paths] + _existing_py_paths
)

# venv 单轨（uv 迁移批 D，2026-08-19）：生产 invoker 已 fail-closed——Python sidecar
# 必须以插件 .venv 解释器启动、无 PYTHONPATH 注入（SDK/依赖由 editable install 解析）。
# 冒烟矩阵对齐该语义：优先 venv 解释器 + 剥离 PYTHONPATH；仅 venv 缺失的场景
# （探针自检等非插件目录）回退 sys.executable + PYTHONPATH。
_PROBE_ENV_NO_PYTHONPATH = {k: v for k, v in _PROBE_ENV.items() if k != "PYTHONPATH"}


def _venv_python(plugin_dir: Path) -> str | None:
    """插件 venv 解释器绝对路径（与 kernel invoker `find_venv_interpreter` 同布局探测）。"""
    for rel in (".venv/Scripts/python.exe", ".venv/bin/python"):
        p = plugin_dir / rel
        if p.is_file():
            return str(p)
    return None


# 凭据/配置护栏（on_load fail-fast）：空凭据/缺配置拒载，探针（无凭据
# 环境）下这些插件的 on_load 预期为点名缺失配置的 RuntimeError——
# channel_* 渠道凭据 + trace_exporter 上报三元组（ingestion_url/origin_host/token）
# + sync_agent 端侧同步三元组（relay_url/token/watch 根，2b 多端同步）。
_CREDENTIAL_GUARDED_PLUGINS = {
    "channel_dingtalk",
    "channel_feishu",
    "channel_qq",
    "channel_wecom",
    "trace_exporter",
    "sync_agent",
}

# 零工具契约插件：manifest 不声明 tools 也无前端 contributes，且运行时
# 契约即零 LLM 工具（内部面插件）——不适用「至少注册 1 个工具」断言，
# 加载 + 生命周期仍全验。distributed_router：R24 撤工具面（四工具退役，
# ADR 2026-10-18-unified-namespace-fs-mount-and-mcp-transfer，编址/挂载
# 内部面），地盘观测归前端呈现层。
_ZERO_TOOL_CONTRACT_PLUGINS = {
    "distributed_router",
}


# ────────────────────────────────────────────────────────────
# 插件目录发现
# ────────────────────────────────────────────────────────────

_SKIP_DIRS = {"sdk", "data", "shared/data", "shared/_libs", "shared/native_test"}  # 拍平布局（ADR 2026-10-13）
_SKIP_NAMES = {"native_test", "wasm_hello"}


def _discover_plugin_dirs() -> list[Path]:
    """发现所有含 plugin.json 的插件目录。

    用带剪枝的 os.walk（rglob 会钻进 dsh_adapter runtime 的 node_modules
    连接点迷宫卡死——与 scripts/migrate_plugins_to_uv.py SKIP_DIRS 同款处置，
    2026-08-19 批 D 本地复现实证）。
    """
    skip_walk = {
        "node_modules",
        "__pycache__",
        "target",
        "runtime",
        "dsh_plugins",
        ".venv",
        ".venv-hindsight",
        ".ai_workspaces",
    }
    dirs: list[Path] = []
    for cur, subdirs, files in os.walk(ROOT / "plugins"):
        subdirs[:] = [d for d in subdirs if d not in skip_walk]
        if "plugin.json" not in files:
            continue
        d = Path(cur)
        rel = d.relative_to(ROOT / "plugins")
        parts = rel.parts
        if any(part in _SKIP_NAMES for part in parts):
            continue
        if any(str(rel) == s or str(rel).startswith(s + os.sep) for s in _SKIP_DIRS):
            continue
        dirs.append(d)
    return sorted(dirs)


def _plugin_meta(plugin_dir: Path) -> dict:
    return json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))


def _entry_of(plugin_dir: Path) -> str:
    return str(_plugin_meta(plugin_dir).get("entry", ""))


def _is_python_sidecar(plugin_dir: Path) -> bool:
    """entry 为 python 且存在 server.py 的插件。

    判定对齐生产 invoker（批 D 单轨）：entry **首词为 PATH 裸 python/python3**
    （含 .exe 等扩展）才算 Python sidecar——rust native 插件（sensitive_checker
    等带遗留 server.py 但 entry=*.dll、host_type=in_process）不经 python 轨启动，
    不纳入（其 venv 契约不适用）。
    """
    entry = _entry_of(plugin_dir)
    if not (plugin_dir / "server.py").exists() or entry.startswith("mcp:external"):
        return False
    first = entry.split()[0] if entry else ""
    if "/" in first or "\\" in first:  # 显式路径解释器是刻意选择，非 venv 契约面
        return False
    stem = first.lower()
    for ext in (".exe", ".bat", ".cmd"):
        if stem.endswith(ext):
            stem = stem[: -len(ext)]
            break
    return stem in ("python", "python3")


def _is_native_plugin(plugin_dir: Path) -> bool:
    """entry 为 .dll/.wasm 等原生产物的插件（无 python 侧可探）。"""
    entry = _entry_of(plugin_dir)
    return entry.endswith((".dll", ".wasm"))


def _is_external_mcp(plugin_dir: Path) -> bool:
    return _entry_of(plugin_dir) == "mcp:external"


PLUGIN_DIRS = [d for d in _discover_plugin_dirs() if _is_python_sidecar(d)]
EXTERNAL_MCP_DIRS = [d for d in _discover_plugin_dirs() if _is_external_mcp(d)]
NATIVE_PLUGIN_DIRS = [d for d in _discover_plugin_dirs() if _is_native_plugin(d)]

# 探针预算（秒）：须 ≥ 最重插件的 on_load 自报冷启动预算——hindsight
# _COLD_START_WAIT_S=150（慢档 pg0 首启建库 + LiteLLM cost map 退避实测
# 150s+，装机 2026-10-20 夜间轮）+ python 冷启动/spawn/杀树开销与满批并行
# 负载余量。90s 旧值 < 插件自报契约，慢档结构性必撞（独立 CI 轮 1 实锤：
# probe timeout (90s)，同轮 hindsight 真 spawn 健康检查 PASS 旁证非回归）。
PROBE_TIMEOUT_S = 240


def _run_probe(
    plugin_dir: Path,
    invoke: dict | None = None,
    extra_env: dict | None = None,
    report_env_prefix: str | None = None,
) -> dict:
    """子进程运行探针，返回 JSON 报告；超时/崩溃记为失败。

    生产等价（批 D 单轨）：插件目录有 .venv → 用 venv 解释器且**不注入
    PYTHONPATH**（对齐 invoker 翻转后的真实 spawn 环境）；无 .venv 的目录
    （探针自检等）回退 sys.executable + PYTHONPATH。
    extra_env：按车道注入的额外环境变量（hindsight 隔离三要件；其余插件不传）。
    report_env_prefix：传给探针的 env 回显前缀（注入实证用；不传则报告无 env 键）。
    """
    venv_py = _venv_python(plugin_dir)
    if venv_py:
        cmd = [venv_py, str(PROBE), str(plugin_dir)]
        env = _PROBE_ENV_NO_PYTHONPATH
    else:
        cmd = [sys.executable, str(PROBE), str(plugin_dir)]
        env = _PROBE_ENV
    if extra_env:
        env = dict(env)
        env.update(extra_env)
    if report_env_prefix:
        cmd += ["--report-env-prefix", report_env_prefix]
    if invoke:
        cmd += ["--invoke", json.dumps(invoke, ensure_ascii=False)]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(plugin_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "dir": str(plugin_dir),
            "load_ok": False,
            "load_error": f"probe timeout ({PROBE_TIMEOUT_S}s)",
        }
    try:
        report = json.loads(proc.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return {
            "dir": str(plugin_dir),
            "load_ok": False,
            "load_error": f"probe crashed (rc={proc.returncode}): {proc.stderr[-400:]}",
        }
    return report


# ────────────────────────────────────────────────────────────
# 安全工具调用清单：只调用无网络/无 LLM/无副作用的纯工具
# 键为插件相对路径（唯一映射插件目录）
# ────────────────────────────────────────────────────────────


def _safe_invocations(plugin_dir: Path, tmp_path: Path) -> dict:
    """按插件目录返回可安全执行的 {tool: kwargs}。"""
    rel = str(plugin_dir.relative_to(ROOT / "plugins")).replace("\\", "/")
    table: dict[str, dict] = {
        "shared/cost_control": {"cost_control.get_status": {}},
        "shared/human": {"interaction.get_pending": {}},
        # shared/monitoring：LLM 工具面五件退役（commit 236f7c428），读面归
        # HTTP /ext/monitoring/**——零工具即契约，declarative 分支（contributes
        # + tools 空）只验加载与生命周期，无安全调用行可列。
        "shared/review": {"review_ops": {"action": "get_report", "review_id": "smoke_nonexistent"}},
        "shared/triggers": {"trigger.list": {}},
        "shared/simple": {
            "read_execution_detail": {"pipeline_run_id": "smoke", "level": "skeleton"},
        },
    }
    if rel == "shared/evaluation":
        target = tmp_path / "smoke_artifact.txt"
        target.write_text("smoke")
        table[rel] = {
            "evaluation.run": {
                "task_id": "smoke",
                "metrics": [{"metric_id": "m1", "type": "file_check", "params": {"path": str(target)}}],
                "gate_mode": False,
            }
        }
    if rel == "shared/builtin_tools":
        target = tmp_path / "smoke_read.txt"
        target.write_text("smoke content")
        table[rel] = {"file_read": {"path": str(target)}}
    return table.get(rel, {})


# ────────────────────────────────────────────────────────────
# 矩阵测试
# ────────────────────────────────────────────────────────────

# hindsight 探针首选独立端口（8420 生产 API 口 / 5432 生产 PG 口红线永不取；
# 28421 避开 WP-K 实测曾用的 28420）；被占用时预检自动换随机空闲口。
_HINDSIGHT_PROBE_API_PORT_CANDIDATES = [28421]
_HINDSIGHT_PROBE_PG_PORT_CANDIDATES = [55434]


@pytest.fixture
def hindsight_isolation(plugin_dir: Path, tmp_path: Path) -> Iterator[HindsightIsolationPlan | None]:
    """hindsight 探针的隔离三要件（fail-closed，ISO-1 单源）。

    背景：hindsight on_load 复用 8420 健康服务或 spawn（默认库 URL=pg0 → 全局
    实例 hindsight），不注入即读写装机生产记忆库（WP-K §二）。本 fixture 只对
    hindsight_memory 插件产出隔离坐标（其余插件恒 None、零额外坐标），预检不过
    即 skip 该参数化用例（可见原因），绝不回落默认坐标；清场只 drop 自己的实例。
    """
    if plugin_dir.name != "hindsight_memory":
        yield None
        return
    try:
        plan = create_plan(
            "probe",
            tmp_path / "hindsight_probe_data",
            api_port_candidates=_HINDSIGHT_PROBE_API_PORT_CANDIDATES,
            pg_port_candidates=_HINDSIGHT_PROBE_PG_PORT_CANDIDATES,
        )
    except IsolationPrecheckError as exc:
        pytest.skip(f"[hindsight 隔离] 预检未过，fail-closed skip（绝不回落默认坐标连生产）: {exc}")
    try:
        yield plan
    finally:
        cleanup_instance(
            plan,
            aux_python=aux_venv_python(ROOT / "plugins" / "shared" / "hindsight_memory"),
        )


@pytest.mark.parametrize("plugin_dir", PLUGIN_DIRS, ids=[str(d.relative_to(ROOT)) for d in PLUGIN_DIRS])
def test_plugin_loads_and_executes(
    plugin_dir: Path, tmp_path: Path, hindsight_isolation: HindsightIsolationPlan | None
) -> None:
    """插件可加载、注册工具、触发生命周期；精选工具可真实执行。"""
    extra_env = hindsight_isolation.env_vars() if hindsight_isolation is not None else None
    report = _run_probe(
        plugin_dir,
        _safe_invocations(plugin_dir, tmp_path),
        extra_env=extra_env,
        report_env_prefix="HINDSIGHT_" if hindsight_isolation is not None else None,
    )

    assert report.get("load_ok") is True, (
        f"插件加载失败: {report.get('load_error')}\n探针报告: {json.dumps(report, ensure_ascii=False)[:500]}"
    )

    # hindsight 隔离实证：探针子进程 env 必须带着本用例的隔离坐标（探针回显），
    # 实例名绝不等于生产实例 hindsight——on_load 的复用/spawn 链只许落在隔离实例上。
    if hindsight_isolation is not None:
        assert hindsight_isolation.instance_name != "hindsight"
        probe_env = report.get("env") or {}
        assert probe_env.get("HINDSIGHT_API_DATABASE_URL") == hindsight_isolation.database_url, (
            f"隔离库 URL 未注入探针子进程: {probe_env}"
        )
        assert probe_env.get("HINDSIGHT_PORT") == str(hindsight_isolation.api_port)
        assert probe_env.get("HINDSIGHT_DATA_DIR") == str(hindsight_isolation.data_dir)

    # 声明式插件（capabilities.tools 空 + contributes 前端声明，如 debug_center
    # 纯页面路由）：零工具是**契约本身**，
    # 不适用"至少注册 1 个工具"断言——只验加载 + 生命周期。声明了 tools 的
    # 插件注册数为零仍是红灯。
    meta = _plugin_meta(plugin_dir)
    declared_tools = meta.get("capabilities", {}).get("tools", [])
    declarative = not declared_tools and bool(meta.get("contributes"))

    tools = report.get("tools", [])
    if not declarative and plugin_dir.name not in _ZERO_TOOL_CONTRACT_PLUGINS:
        assert len(tools) >= 1, f"插件 {plugin_dir.name} 未注册任何工具"

    # 凭据护栏渠道（fail-fast 契约）：探针环境不注入渠道凭据，on_load 拒载并
    # 点名缺失配置即契约正确行为；加载、工具注册与 on_unload 仍须全部正常。
    if plugin_dir.name in _CREDENTIAL_GUARDED_PLUGINS and report.get("lifecycle_on_load") is not True:
        err = str(report.get("lifecycle_on_load_error") or "")
        assert "缺少必填配置" in err, f"插件 {plugin_dir.name} on_load 失败: {err}"
    else:
        assert report.get("lifecycle_on_load") is True, (
            f"插件 {plugin_dir.name} on_load 失败: {report.get('lifecycle_on_load_error')}"
        )
    assert report.get("lifecycle_on_unload") is True, (
        f"插件 {plugin_dir.name} on_unload 失败: {report.get('lifecycle_on_unload_error')}"
    )

    invocations = report.get("invocations", {})
    for tool_name, result in invocations.items():
        assert result.get("ok") is True, f"插件 {plugin_dir.name} 工具 {tool_name} 执行失败: {result.get('error')}"


@pytest.mark.parametrize("plugin_dir", EXTERNAL_MCP_DIRS, ids=[str(d.relative_to(ROOT)) for d in EXTERNAL_MCP_DIRS])
def test_external_mcp_plugin_json_valid(plugin_dir: Path) -> None:
    """external_mcp 插件：plugin.json 结构完整，mcp 端点指向存在的服务。

    契约对齐 kernel core traits（2026-08 收敛）：endpoint 嵌套在顶层 `mcp` 下
    （McpConfig{transport, endpoint}），transport ∈ {stdio, streamable_http}
    （serde snake_case）。旧 `mcp_endpoint` 顶层字段已废弃。
    """
    meta = _plugin_meta(plugin_dir)
    assert meta.get("entry") == "mcp:external"
    mcp = meta.get("mcp")
    assert isinstance(mcp, dict), f"{plugin_dir.name} 缺少顶层 mcp 配置（McpConfig）"
    transport = str(mcp.get("transport", ""))
    assert transport in ("stdio", "streamable_http"), f"{plugin_dir.name} mcp.transport 未知: {transport}"
    endpoint = mcp.get("endpoint")
    assert isinstance(endpoint, dict), f"{plugin_dir.name} mcp.endpoint 缺失"
    if transport == "stdio":
        # stdio 端点必须给出 command + args，且引用的 python 服务端存在
        command = str(endpoint.get("command", ""))
        args = endpoint.get("args", [])
        assert command, f"{plugin_dir.name} mcp.endpoint 缺少 command"
        assert args, f"{plugin_dir.name} mcp.endpoint 缺少 args"
        for arg in args:
            p = ROOT / arg
            if p.suffix == ".py" and p.exists():
                _assert_python_server_loadable(p)
            elif p.suffix == ".py":
                pytest.fail(f"{plugin_dir.name} 引用不存在的服务端脚本: {arg}")
    else:
        # streamable_http 端点必须给出 url
        assert "url" in endpoint, f"{plugin_dir.name} streamable_http 端点缺少 url"


@pytest.mark.parametrize("plugin_dir", NATIVE_PLUGIN_DIRS, ids=[str(d.relative_to(ROOT)) for d in NATIVE_PLUGIN_DIRS])
def test_native_plugin_json_valid(plugin_dir: Path) -> None:
    """原生插件（.dll/.wasm）：plugin.json 完整，entry 指向存在的产物文件。

    产物存在性按**生产同规则**解析：取 `native.artifact` 裸名，按平台补
    cdylib 前后缀（对齐 kernel NativePluginLoader::platform_artifact_name：
    Windows `{name}.dll`、Linux `lib{name}.so`、macOS `lib{name}.dylib`）。
    manifest `entry` 字段常写死构建机后缀（.dll），跨平台 CI 直接拿 entry
    找文件会误报缺失——加载器实际走的是 native.artifact 解析路径。
    """
    meta = _plugin_meta(plugin_dir)
    entry = _entry_of(plugin_dir)
    artifact = str(meta.get("native", {}).get("artifact", ""))
    assert artifact, f"{plugin_dir.name} native.artifact 缺失"
    resolved = _platform_artifact_name(artifact)
    assert (plugin_dir / resolved).exists(), (
        f"{plugin_dir.name} native 产物不存在: {resolved}（cdylib 未构建或 artifact 声明有误）"
    )
    assert meta.get("plugin_type") in ("tool", "pipeline", "system")
    assert entry.endswith((".dll", ".wasm")), f"{plugin_dir.name} entry 非 cdylib/wasm: {entry}"


def _platform_artifact_name(artifact: str) -> str:
    """按平台约定补全 cdylib 文件名前缀/后缀（镜像 kernel native_loader）。"""
    if artifact.lower().endswith((".dll", ".so", ".dylib")):
        return artifact
    if sys.platform == "win32":
        return f"{artifact}.dll"
    if sys.platform == "darwin":
        return f"lib{artifact}.dylib"
    return f"lib{artifact}.so"


def _assert_python_server_loadable(server_path: Path) -> None:
    """子进程验证 mcp server 脚本可导入执行。"""
    cmd = [
        sys.executable,
        "-c",
        "import ast,sys; ast.parse(open(sys.argv[1],encoding='utf-8').read())",
        str(server_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 0, f"{server_path.name} 语法错误: {proc.stderr[-300:]}"


def test_probe_script_self_check() -> None:
    """探针脚本自身可运行（空目录返回 load_ok=False 的合法报告）。"""
    report = _run_probe(ROOT / "plugins" / "sdk")  # 无 server.py 的目录
    assert report["load_ok"] is False
    assert report["load_error"] == "no server.py"


def test_python_sidecar_plugins_have_uv_contract() -> None:
    """批 D 翻转镜像（fail-closed 契约闸）：Python sidecar 插件必须
    pyproject.toml + .venv 双标志齐备——生产 invoker 已删 plain PATH python 回退
    （kernel/crates/invoker resolve_sidecar_command，2026-08-19），缺任一标志
    该插件在生产侧启动即失败。矩阵层提前暴露，防"新增插件忘建 venv"回归。

    合宿成员豁免（与生产两侧同源对齐：ensure_plugin_venvs/bootstrap classify
    同规则——plugin.json 声明任意 host_group 即成员）：成员运行期从 _host
    共享 venv 拉起，自身 .venv 零消费（bootstrap 删冗余后 absent 是合法态）。
    """
    assert PLUGIN_DIRS, "插件发现异常：0 个 python sidecar"

    def _is_cohost_member(d: Path) -> bool:
        try:
            meta = json.loads((d / "plugin.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        return bool(meta.get("host_group"))

    missing = [
        str(d.relative_to(ROOT))
        for d in PLUGIN_DIRS
        if not _is_cohost_member(d) and (not (d / "pyproject.toml").is_file() or _venv_python(d) is None)
    ]
    assert not missing, (
        "以下 Python sidecar 插件缺 uv 单轨契约（pyproject.toml + .venv），"
        "生产 invoker 将 fail-closed 拒绝启动：\n  " + "\n  ".join(missing)
    )
