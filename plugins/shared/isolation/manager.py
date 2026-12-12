"""
隔离环境管理器

暴露接口：
- async get_isolation_manager(config_path: str | None) -> IsolationManager：获取全局隔离管理器（线程安全）
- get_stats(self) -> dict[str, Any]：get_stats功能
- IsolationManager：IsolationManager类
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path, PurePath, PurePosixPath  # noqa: F401
from typing import Any, cast

from providers.base import IsolationProvider
from providers.docker_provider import DockerProvider
from providers.external_docker_provider import PROVIDER_TYPE as EXTERNAL_PROVIDER_TYPE
from providers.external_docker_provider import ExternalDockerProvider
from providers.host_provider import HostProvider
from providers.sandbox_service_provider import SandboxServiceProvider
from providers.linux_native_provider import LinuxNativeProvider
from providers.mxc_native_provider import MxcNativeProvider
from providers.wsl_native_provider import WslNativeProvider
from agentos_plugin_sdk.isolation_types import (
    EnvironmentStatus,
    ExecutionResult,
    IsolationContext,
    IsolationEnvironment,
    IsolationLevel,
    OperationType,
    TaskType,
)

# 共享根（_libs 单源件所在）显式入 sys.path：本插件不经 bootstrap_plugin 引导
# （server.py 只注入插件目录），实现模块自持解析（同 providers/host_provider 先例）。
# 派生走 os.path 不走 pathlib：pathlib.Path 按当下 os.name 分派，manager 在
# 平台门测试里于 os.name=posix 假象下装载，模块级 Path() 会炸成 PosixPath。
_SHARED_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SHARED_ROOT not in sys.path:
    sys.path.insert(0, _SHARED_ROOT)

from _libs.isolation_decider import IsolationDecider, IsolationUnrecoverableError  # noqa: E402

logger = logging.getLogger(__name__)

# 外部绑定注册表持久化文件名（R15）：绑定登记必须跨 sidecar 实例/重启存活。
# 之前注册表纯进程内存——light 宿主组按负载多实例 + 空闲回收/整组重建时，
# 持有注册表的实例与接收查询的实例分离 → 同一 workspace 键间歇 bound=False
# （终跑 57 查 7 miss 实证），fs 族工具静默回落宿主路径语义（模型侧表现为
# 路径时好时坏）。持久化后任何实例启动/查询未命中即从文件自愈。
_EXTERNAL_BINDINGS_STORE_SUBDIR = "isolation"
_EXTERNAL_BINDINGS_STORE_NAME = "external_bindings.json"


def _external_bindings_store_path() -> Path | None:
    """外部绑定注册表持久化文件路径（数据根解析同 tenant_data 约定）。

    env ``AGENTOS_DATA_DIR`` 优先；否则用户空间数据根（shared root 由
    server bootstrap 注入后 ``user_space`` 可达）；再不可得返回 None
    （持久化退化为内存-only，行为同修复前，不崩）。
    """
    env = os.environ.get("AGENTOS_DATA_DIR")
    if env:
        return Path(env) / _EXTERNAL_BINDINGS_STORE_SUBDIR / _EXTERNAL_BINDINGS_STORE_NAME
    try:
        from _root_api import user_data_dir  # noqa: PLC0415

        base = user_data_dir()
        if base:
            return Path(base) / _EXTERNAL_BINDINGS_STORE_SUBDIR / _EXTERNAL_BINDINGS_STORE_NAME
    except Exception:
        pass
    return None


def _is_linux_platform() -> bool:
    """linux_native 平台门谓词：bwrap/namespace 是 Linux 内核机制，仅 Linux 生效。

    os.name 不足以判定（posix 混含 macOS——macOS 无 namespace/bwrap，结构性
    不可实例化），sys.platform == "linux" 精确。与 isolation_guard 同名谓词
    双端一致（跨插件不可 import，一致性由接线测试钉死，ADR 2026-10-12）。
    """
    return sys.platform == "linux"


def extract_providers_config(full_config: dict[str, Any]) -> dict[str, Any]:
    """从插件 get_config() 的全量配置里提取隔离提供者配置。

    get_config() = 内核 load_config 注入的全系统配置快照：config/ 目录树 →
    {目录名: {文件 stem: {…yaml 内容…}}}。隔离插件声明的 isolation_config.yaml
    落位 `isolation.isolation_config.providers`；兜底兼容平铺结构
    （`isolation_config.providers`，单文件目录形态）。

    Returns:
        {"providers": {...}}（供 _create_providers_from_config 使用）；
        找不到时返回空 providers（调用方走默认/自适应）。
    """
    iso_cfg: dict[str, Any] = {}
    if isinstance(full_config.get("isolation"), dict):
        iso_entry = full_config["isolation"]
        if isinstance(iso_entry.get("isolation_config"), dict):
            iso_cfg = iso_entry["isolation_config"]
    if not iso_cfg and isinstance(full_config.get("isolation_config"), dict):
        iso_cfg = full_config["isolation_config"]
    providers = iso_cfg.get("providers")
    return {"providers": providers} if isinstance(providers, dict) else {}


def _create_providers_from_config(
    providers_config: dict[str, Any],
    profile: dict[str, Any] | None = None,
    sandbox_service_caller: Any | None = None,
) -> dict[IsolationLevel, IsolationProvider]:
    """根据配置创建提供者实例。

    Args:
        providers_config: providers 配置字典（来自 isolation_config.yaml 注入
            或显式 override；必填——2026-11-13 裁定删除 None→隐藏二次读取的
            静默兜底面，空配置 = 显式默认集，缺省后端语义见 wsl_native 分支）。
        profile: 硬件自适应资源配额（来自 hardware_profile.compute_resource_profile）。
                 非 None 时，其值优先于 providers_config 的 limits（自适应覆盖配置）。
    """
    providers: dict[IsolationLevel, IsolationProvider] = {}

    # 宿主机提供者
    host_config = providers_config.get("host", {})
    if host_config.get("enabled", True):
        providers[IsolationLevel.HOST] = HostProvider()

    # mxc_native 提供者：Windows 上的 MXC 原生后端（ProcessContainer/WSLC），
    # 槽位顺序在 wsl_native 之前（显式 opt-in 才先占）。profile→backend 由
    # providers.mxc_native.backends 注册表静态决定（选择真值），运行期探测
    # 只做健康检查、不改选后端（ADR 2026-10-09；设计草案 §4）。平台门与
    # wsl_native 同谓词（os.name == "nt"）：非 Windows 不注册。默认关闭
    # （enabled 缺省 false），关闭时槽位竞争回落到 wsl_native。
    mxc_native_config = providers_config.get("mxc_native", {})
    if (
        IsolationLevel.CONTAINER not in providers
        and bool(mxc_native_config.get("enabled", False))
        and os.name == "nt"
    ):
        providers[IsolationLevel.CONTAINER] = MxcNativeProvider(mxc_native_config)
        logger.info(
            "[IsolationManager] 创建 MxcNativeProvider（MXC 原生后端，profile 注册表=%s）",
            providers[IsolationLevel.CONTAINER].registered_profiles(),
        )
    elif bool(mxc_native_config.get("enabled", False)):
        logger.info(
            "[IsolationManager] mxc_native 已启用但平台非 Windows，不参与 CONTAINER 槽位竞争"
        )

    # sandbox_service 提供者：Codex 执行器沙箱（FP-EXEC B2），显式 opt-in。
    # 槽位顺序在 wsl_native 之前：启用即优先于平台缺省原生后端；未启用时
    # 行为与现状完全一致。命令插件凭 provider_info.exec_backend 的 endpoint
    # 经执行器协议执行。
    sandbox_service_config = providers_config.get("sandbox_service", {})
    if bool(sandbox_service_config.get("enabled", False)):
        providers[IsolationLevel.CONTAINER] = SandboxServiceProvider(
            sandbox_service_caller
        )
        logger.info("[IsolationManager] 创建 SandboxServiceProvider（Codex 执行器沙箱）")

    # wsl_native 提供者：启用时占据 CONTAINER 槽位（与 docker/linux_native 互斥）。
    # 隔离级别语义不变（仍 IsolationLevel.CONTAINER="isolated"），decider/policy/
    # 审批豁免照常运作，只是底层执行机制从容器换成 WSL 原生沙箱环境。
    # 平台门：wsl_native 是 Windows 专属后端（wsl.exe 是 Windows 二进制，非
    # Windows 平台不存在性是先验事实），enabled 语义收敛为「Windows 上启用」；
    # 非 Windows（os.name != "nt"，与 hardware_profile/sensitive_paths 同谓词）
    # 该配置不参与槽位竞争（装载期平台适配，非 F11 禁止的运行期静默兜底——
    # 选择结果经 info 日志显式留痕，与 isolation_guard 装载端同一谓词，双端
    # 一致）。
    # Windows 缺省启用（2026-11-13 用户裁定：隔离技术栈 Codex 式原生优先，
    # 无论哪个系统——Windows=wsl_native、Linux=linux_native，Docker 仅显式
    # opt-in）：「providers 段在而 wsl_native 缺席」在 Windows 上不再视作
    # docker 合法缺省，而是缺省启用 wsl_native。动因=2026-11-13 装机实测：
    # 内核启动时资源树处于换包中间态，配置快照丢 wsl_native 段 → 旧缺省
    # 语义下 Docker 静默补位（无镜像/无 Dockerfile/Hub 不通 → 全部隔离
    # bash 被 fail-closed 拦截）；缺省启用后注入链断裂也无法把 Windows
    # 静默降到 Docker。显式 enabled: false 仍尊重。
    wsl_native_config = providers_config.get("wsl_native", {})
    wsl_enabled = bool(wsl_native_config.get("enabled", os.name == "nt"))
    # 同槽先占者生效：mxc_native 已占 CONTAINER 时本段不覆盖（槽位注册表
    # 「先注册者生效」语义，全部原生后端分支共用此守卫）。
    if IsolationLevel.CONTAINER not in providers and wsl_enabled and os.name == "nt":
        providers[IsolationLevel.CONTAINER] = WslNativeProvider(wsl_native_config)
    elif wsl_enabled and os.name != "nt":
        logger.info(
            "[IsolationManager] wsl_native 已启用但平台非 Windows（wsl.exe 不存在），"
            "不参与 CONTAINER 槽位竞争（Linux 默认落 linux_native，其余落 Docker）"
        )

    # linux_native 提供者：Linux 平台的默认 CONTAINER 后端（enabled 默认 true，
    # Codex 式免 daemon：bubblewrap namespace 沙箱，环境随进程消亡、结构性
    # 无泄漏）。Docker 在 Linux 降级为显式 opt-out（enabled: false 才回 Docker，
    # ADR 2026-10-12 修订 2026-10-09 的「Linux 自动落 Docker」语义）。bwrap
    # 缺失不静默回 Docker——is_available False fail-closed（decider 据可用性
    # 拒绝容器要求型工具，F11：禁止运行期静默兜底）。平台门：非 Linux
    # （Windows/macOS）不参与槽位竞争，选择结果 info 留痕（与 guard 装载端
    # 同一 _is_linux_platform 谓词，双端一致）。
    linux_native_config = providers_config.get("linux_native", {})
    if IsolationLevel.CONTAINER not in providers:
        if linux_native_config.get("enabled", True) and _is_linux_platform():
            providers[IsolationLevel.CONTAINER] = LinuxNativeProvider(linux_native_config)
            logger.debug("[IsolationManager] 创建 LinuxNativeProvider（Linux 默认原生后端）")
        elif linux_native_config.get("enabled", True):
            logger.info(
                "[IsolationManager] linux_native 已启用但平台非 Linux"
                "（bwrap/namespace 为 Linux 机制），CONTAINER 槽位按既有顺序落 Docker 后端"
            )

    # Docker 提供者（仅显式 opt-in：2026-11-13 用户裁定隔离技术栈 Codex 式
    # 原生优先——Windows=wsl_native、Linux=linux_native；Docker 不再缺省补位，
    # 配置须显式 enabled: true（出厂 yaml 已带）。 macOS 无原生后端，出厂
    # 配置的显式 cua 段即其通路。原生后端缺席时 CONTAINER 槽位留空 →
    # fail-closed 拒绝并给指引，绝不静默降 Docker（F11）。）
    if IsolationLevel.CONTAINER not in providers:
        docker_config = providers_config.get("docker", providers_config.get("cua", {}))
        if docker_config.get("enabled", False):
            # 配额来源优先级：yaml 显式 limits > hardware_profile 自适应 > 默认 512m。
            # 显式配置优先：写了就是用户明确指定（自适应是低配机保护兜底）；
            # AO_CONTAINER_* 环境变量在 hardware_profile 内层应用（优先级最高）。
            cfg_limits = docker_config.get("limits", {})
            if cfg_limits:
                memory_limit = cfg_limits.get("memory", "512m")
                cpu_limit = cfg_limits.get("cpus", "1.0")
                memory_swap = cfg_limits.get("memory_swap", memory_limit)
                pids_limit = cfg_limits.get("pids_limit", 100)
                quota_source = "config-file(explicit)"
            elif profile:
                memory_limit = profile.get("container_memory", "512m")
                cpu_limit = profile.get("container_cpus", "1.0")
                memory_swap = profile.get("memory_swap", memory_limit)
                pids_limit = profile.get("pids_limit", 100)
                quota_source = "hardware-adaptive"
            else:
                memory_limit = "512m"
                cpu_limit = "1.0"
                memory_swap = memory_limit
                pids_limit = 100
                quota_source = "default"

            providers[IsolationLevel.CONTAINER] = DockerProvider(
                config={
                    "image": docker_config.get("image", "agentos:latest"),
                    "memory_limit": memory_limit,
                    "cpu_limit": cpu_limit,
                    "memory_swap": memory_swap,
                    "pids_limit": pids_limit,
                    "network_mode": docker_config.get("network_mode", "bridge"),
                    # system-issue #3 escape hatch：容器端口映射到宿主，默认空。
                    "publish_ports": docker_config.get("publish_ports", []),
                    # 首次无镜像时自动构建：本地有 Dockerfile 则 docker build
                    # （BuildKit 缓存复用本机已下载的包），无 Dockerfile 则回退 pull。
                    # 默认 dockerfile_path/build_context 相对仓库根；超时默认 600s
                    # （镜像含 apt+pip+playwright 下载，分钟级）。
                    "auto_build": docker_config.get("auto_build", True),
                    "dockerfile_path": docker_config.get("dockerfile_path", "docker_assets/agentos/Dockerfile"),
                    "build_context": docker_config.get("build_context", "."),
                    "build_timeout": docker_config.get("build_timeout", 1800),
                },
            )
            logger.debug(
                "[IsolationManager] 创建 DockerProvider: image=%s memory=%s cpu=%s swap=%s pids=%s (source=%s)",
                docker_config.get("image", "agentos:latest"),
                memory_limit,
                cpu_limit,
                memory_swap,
                pids_limit,
                quota_source,
            )

    return providers


def _prune_task_done(task: "asyncio.Task[None]") -> None:
    """prune 后台任务的完成回调：取消属正常收尾，其余异常必须留痕。"""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("[IsolationManager] 镜像清理后台任务异常退出: %s", exc, exc_info=exc)


def _ws_basename(workspace: str) -> str:
    """工作空间 basename（宿主无关单一出口）。

    Windows 风格路径串（含反斜杠）在 POSIX 宿主上 PurePath 不切反斜杠，
    取尾段退化成整串——按「ws_key 取 basename」契约统一按双分隔符切尾段，
    保证同一 workspace 串在任一宿主解析出同一 ws_key。
    """
    if not workspace:
        return ""
    if chr(92) in workspace:
        return workspace.replace("/", chr(92)).rstrip(chr(92)).rsplit(chr(92), 1)[-1]
    return PurePath(workspace).name


class IsolationManager:
    """隔离环境管理器

    负责：
    - 创建和销毁隔离环境
    - 环境生命周期管理（由任务状态驱动）
    - 环境复用

    容器生命周期策略：
    - 子任务共享根任务容器
    - 任务进入终态（COMPLETED/FAILED/CANCELLED/TIMEOUT）时自动销毁容器
    - 项目关闭时停止容器（不删除）
    - 项目启动时恢复已停止容器
    """

    CONTAINER_NAME_PREFIX = "cua-"

    # 连续建环境失败达此阈值即熔断（跨 core-retry 累计，ws 维度计数）。
    # docker create 自身已有「重建1次」+ engine core retry 3 次，这里的计数是
    # 在更高一层的「每轮 tool_execute」维度累计：连续 N 轮都建不起来即判定
    # 隔离环境不可恢复，抛 IsolationUnrecoverableError 让 engine_chain 挂引擎，
    # 不再每轮空转 docker create 30s。
    _MAX_ENV_FAILURES = 3

    def __init__(
        self,
        providers: dict[IsolationLevel, IsolationProvider] | None = None,
        decider: IsolationDecider | None = None,
        config_path: str | None = None,
        task_repository=None,
        providers_config_override: dict[str, Any] | None = None,
        sandbox_service_caller: Any | None = None,
    ):
        """初始化管理器

        Args:
            providers_config_override: 提供者配置（{"providers": {...}} 形状，
                来自插件 get_config() 显式注入）。非 None 时优先于 config_path
                读取（config 中心在插件侧不可达时的配置通路，见
                P1-7 DEBT 与 extract_providers_config）。
        """
        # 硬件自适应：启动时检测硬件，计算资源配额
        # profile 决定容器内存/CPU/数量上限，保护低配机不被压垮
        try:
            from hardware_profile import get_resource_profile  # noqa: PLC0415

            self._resource_profile = get_resource_profile()
        except Exception as e:
            logger.warning(f"[IsolationManager] 硬件检测失败，使用保守默认值: {e}")
            self._resource_profile = {
                "max_environments": 3,
                "container_memory": "256m",
                "container_cpus": "0.25",
                "memory_swap": "256m",
                "pids_limit": 64,
                "max_concurrent_tasks": 3,
                "tier": "low(fallback)",
            }

        if providers is not None:
            self._providers = providers
        else:
            if providers_config_override is not None:
                # override 约定形状 {"providers": {...}}（与 extract_providers_config
                # 对齐）；解包后交给 _create_providers_from_config。
                embedded = providers_config_override.get("providers")
                providers_config = embedded if isinstance(embedded, dict) else providers_config_override
            elif config_path:
                try:
                    from config.config_center import get_config_center  # noqa: PLC0415
                    # P1-7 DEBT(task_11): 🔴 高危——隔离提供者配置直读（动态 path 分支），
                    # 迁移前提同 #2。见 docs/working/p1_7_config_center_migration_checklist.md #3。

                    # config_path 可能是绝对路径或相对路径，ConfigCenter 统一解析
                    rel = str(config_path).replace("\\", "/")
                    if "config/" in rel:
                        rel = rel[rel.index("config/") + len("config/") :]
                    config = get_config_center().get(rel) or {}
                    providers_config = config.get("providers", {})
                except Exception as e:
                    # 加载失败 = 显式默认集（2026-11-13 裁定：无隐藏二次兜底
                    # 读取面；缺省后端语义由 _create_providers_from_config
                    # 的平台缺省决定，不再有 None→隐藏读取的静默路径）。
                    logger.warning(f"[IsolationManager] 加载配置文件失败: {e}")
                    providers_config = {}
            else:
                # 无注入 = 显式默认集（缺省后端语义见 wsl_native 分支注释）。
                providers_config = {}
            self._providers = _create_providers_from_config(
            providers_config,
            profile=self._resource_profile,
            sandbox_service_caller=sandbox_service_caller,
        )

        self._decider = decider or IsolationDecider()  # 内部自动创建 IsolationPolicyLoader
        self._task_repository = task_repository
        # pipeline_state 聚合行读面（``task.ws_meta`` 坐标真值通道，与
        # environment_lifecycle 同源）：server.py on_load 注入，销毁面
        # _resolve_workspace_key 据此解析任务工作空间（原 task_repository
        # 注入面全仓零调用且 TaskRecord.metadata 无生产者，已死）。
        self._state_rows_provider: Any = None
        # 点查读面（server.py on_load 注入，pipeline-state.get）：按管道 id 取
        # 指定键的单行读取器。只需个别管道行的坐标解析走这里——不读全租户
        # 聚合，不被聚合的按租户单飞合并排队。None = 未注入（回落聚合）。
        self._state_point_provider: Any = None

        self._environments: dict[str, IsolationEnvironment] = {}
        self._reuse_map: dict[str, str] = {}
        # workspace 标识 → env_id，同 workspace 复用同一容器
        self._workspace_env_map: dict[str, str] = {}
        # 外部容器绑定注册表（Terminal-Bench 参赛通道）：ws_key/task_id →
        # 绑定记录。绑定由适配器经服务面 bind_external_env 显式登记，
        # get_or_create_environment 命中即收养外部容器（不创建）；
        # 容器生命周期归外部所有，销毁面只解登记不删容器。
        self._external_bindings: dict[str, dict[str, Any]] = {}
        # container_ref → ExternalDockerProvider 实例缓存（同一容器复用同一
        # provider，环境登记随 provider 持有）。
        self._external_providers: dict[str, ExternalDockerProvider] = {}
        # workspace 标识 → 专属锁，串行化同一 workspace 的「查找→创建→写缓存」，
        # 防止并发任务重复创建同名容器（docker create 报 Conflict）。
        self._ws_locks: dict[str, asyncio.Lock] = {}
        # workspace 标识 → 连续建环境失败次数。成功建/复用即清零；
        # 达 _MAX_ENV_FAILURES 抛 IsolationUnrecoverableError 熔断。
        self._ws_env_fail_counts: dict[str, int] = {}
        self._running = False
        # 启动期 fire-and-forget 的 prune 后台任务引用（异常经完成回调留痕）
        self._prune_task: asyncio.Task[None] | None = None

    async def start(self):
        """启动管理器"""
        if self._running:
            return

        self._running = True

        # R15：持久化注册表自愈加载（sidecar 重启/多实例起步即恢复绑定面，
        # 消除「登记实例与查询实例分离」的间歇 bound=False）。
        self._load_external_bindings_from_disk()

        await self._resume_containers()

        # 清理 Docker 镜像/构建缓存（异步不阻塞启动）。
        # 限频：距上次清理不足 24h 则跳过，避免频繁启动管理器时反复对 daemon
        # 施加全局持锁重操作（image/builder prune 会遍历所有镜像层），
        # 加剧 WSL2 后端的 ext4.vhdx 锁死与 daemon 假死风险。
        if self._should_prune():
            # 引用保存 + 完成回调：prune 失败不再静默丢失（error 级留痕）。
            self._prune_task = asyncio.ensure_future(self._prune_docker_images())
            self._prune_task.add_done_callback(_prune_task_done)
        else:
            logger.debug("[IsolationManager] 跳过镜像清理（距上次不足 24h）")

        logger.debug("隔离环境管理器已启动")

    _PRUNE_INTERVAL_SEC = 24 * 3600
    _PRUNE_MARK_FILE = ".docker_prune_last"

    def _should_prune(self) -> bool:
        """是否应该执行镜像清理（距上次清理超 24h）。

        用项目根的持久化标记文件记录上次清理时间，跨进程重启有效，
        避免每次启动管理器就触发一次全局 prune。
        """
        import time  # noqa: PLC0415

        mark = Path(self._PRUNE_MARK_FILE)
        try:
            last = mark.read_text(encoding="utf-8").strip()
            if last and (time.time() - float(last)) < self._PRUNE_INTERVAL_SEC:
                return False
        except (FileNotFoundError, ValueError):
            pass
        except Exception:
            logger.warning("[IsolationManager] 读取 prune 标记失败，执行清理", exc_info=True)
        return True

    def _mark_prune_done(self) -> None:
        """记录本次清理完成的时间戳。"""
        import time  # noqa: PLC0415

        try:
            with open(self._PRUNE_MARK_FILE, "w", encoding="utf-8") as f:
                f.write(str(time.time()))
        except Exception:
            logger.warning("[IsolationManager] 写入 prune 标记失败", exc_info=True)

    async def _run_docker_sync(
        self,
        sync_fn: Any,
        *,
        timeout: float,
        op_name: str,
    ) -> Any:
        """在线程池执行同步 Docker SDK 调用，硬超时兜底防 daemon 假死。

        docker Python SDK 的 HTTP 调用默认 socket 无超时，daemon 假死
        （挂起不响应、不抛错）时会永久阻塞；这些调用若直接跑在事件循环
        线程，会冻死整个 asyncio 事件循环（所有任务停摆，只能强杀进程）。
        此处把同步调用丢进线程池 + asyncio.wait_for 硬超时兜底：
        超时返回 None；异常透传由调用方按语义处理。

        Args:
            sync_fn: 同步可调用对象（封装一次完整的 docker SDK 交互）
            timeout: 硬超时秒数
            op_name: 操作名（日志标识）

        Returns:
            sync_fn 的返回值；超时返回 None；异常透传。
        """
        loop = asyncio.get_event_loop()
        try:
            return await asyncio.wait_for(
                loop.run_in_executor(None, sync_fn),
                timeout=timeout,
            )
        except TimeoutError:
            logger.warning(f"[IsolationManager] {op_name} 超时({timeout}s)，daemon 可能假死，放弃操作")
            return None

    async def _resume_containers(self):  # noqa: PLR0912
        """恢复未完成任务的容器，清理已完成/不存在任务的容器

        项目启动时：
        1. 查找所有 cua-* 容器
        2. 从容器名提取 workspace 标识，验证该 workspace 是否还有活跃任务
        3. 仅恢复有活跃任务的容器
        4. 无活跃任务的容器直接销毁
        """
        if self._container_backend_is_native():
            # 原生后端无常驻环境可恢复：metadata 即真相，缺失按需由
            # _find_existing_container 收养路径自愈。
            logger.debug("[IsolationManager] 原生后端（wsl_native/linux_native），跳过容器恢复扫描")
            return
        try:
            from docker.errors import DockerException, NotFound  # noqa: PLC0415

            import docker  # noqa: PLC0415

            # timeout=10：daemon 假死时 HTTP 调用 10s 后超时抛异常，
            # 避免永久阻塞冻死事件循环（本方法结构含循环+await，
            # 不做完整线程池拆分，靠 socket 超时兜底）
            client = docker.from_env(timeout=10)
            containers = client.containers.list(all=True)

            active_ws_keys = await self._load_active_workspace_keys()
            if active_ws_keys is None:
                # fail-closed：加载失败时跳过销毁逻辑，仅尝试恢复 exited 容器
                logger.warning("[IsolationManager] 活跃 workspace 加载失败，跳过容器销毁逻辑，仅尝试恢复 exited 容器")

            resumed_count = 0
            destroyed_count = 0
            for container in containers:
                if not container.name.startswith(self.CONTAINER_NAME_PREFIX):
                    continue

                ws_key = container.name[len(self.CONTAINER_NAME_PREFIX) :]

                # 仅当成功加载活跃 workspace 时才执行销毁逻辑，避免 fail-open 误销毁在用容器
                if active_ws_keys is not None and ws_key not in active_ws_keys:
                    logger.debug(f"[IsolationManager] workspace {ws_key} 无活跃任务，销毁容器: {container.name}")
                    try:
                        container.stop(timeout=5)
                        container.remove()
                        destroyed_count += 1
                    except (DockerException, NotFound) as e:
                        logger.warning(f"[IsolationManager] 销毁容器失败: {container.name}, 错误: {e}")
                    continue

                workspace_path = None
                mounts = container.attrs.get("Mounts", [])
                for mount in mounts:
                    if mount.get("Destination") == "/workspace" and mount.get("Type") == "bind":
                        workspace_path = mount.get("Source")
                        break

                if workspace_path:
                    from pathlib import Path  # noqa: PLC0415

                    workspace_dir = Path(workspace_path)
                    if not workspace_dir.exists():
                        logger.debug(f"[IsolationManager] 工作空间目录不存在，正在创建: {workspace_path}")
                        workspace_dir.mkdir(parents=True, exist_ok=True)

                if container.status == "exited":
                    try:
                        container.start()
                        logger.debug(f"[IsolationManager] 已恢复容器: {container.name}")
                        resumed_count += 1
                    except DockerException as e:
                        logger.warning(f"[IsolationManager] 恢复容器失败: {container.name}, 错误: {e}")

            if resumed_count > 0:
                logger.debug(f"[IsolationManager] 共恢复 {resumed_count} 个容器")
            if destroyed_count > 0:
                logger.debug(f"[IsolationManager] 共销毁 {destroyed_count} 个无效容器")

            client.close()

        except Exception as e:
            logger.warning(f"[IsolationManager] 恢复容器失败: {e}")

    async def _prune_docker_images(self) -> None:
        """清理 Docker 悬挂镜像和过期构建缓存。

        每次构建/拉取镜像后，旧版本标签被新镜像抢占，旧镜像变为
        <none>:<none> 悬挂镜像。同时 Docker 构建缓存不断累积中间层。
        此方法在启动时清理这些垃圾，防止 VHDX 无限膨胀。

        策略：
        - 删除所有悬挂镜像（<none>:<none>）
        - 保留近 72 小时的构建缓存（加速频繁重建）
        - 静默失败不阻塞启动
        """
        if self._container_backend_is_native():
            # 原生后端无镜像/构建缓存可清理
            return
        await asyncio.sleep(5)  # 延迟 5s，等 Docker daemon 完全就绪
        import subprocess as _sp  # noqa: PLC0415

        try:
            loop = asyncio.get_event_loop()

            # 1. 清理悬挂镜像
            proc = await loop.run_in_executor(
                None,
                lambda: _sp.run(  # noqa: PLW1510
                    ["docker", "image", "prune", "-f"],
                    capture_output=True,
                    timeout=60,
                ),
            )
            if proc.returncode == 0:
                logger.debug("[IsolationManager] Docker 悬挂镜像已清理")
            else:
                err = proc.stderr.decode("utf-8", errors="replace") if proc.stderr else ""
                logger.debug(
                    "[IsolationManager] image prune 跳过（Docker 不可用或无需清理）: %s",
                    err.strip()[:200],
                )

            # 2. 清理过期构建缓存（保留近 72 小时）
            # 注：run_in_executor 实际返回 CompletedProcess（不可迭代），此 unpack
            # 运行时抛 TypeError 落入下方 except Exception——保持既有行为不动，
            # cast 仅向类型检查器声明形状，运行时为零开销恒等。
            rc2, _, stderr2 = cast(
                "tuple[int, bytes, bytes]",
                await loop.run_in_executor(
                    None,
                    lambda: _sp.run(  # noqa: PLW1510
                        ["docker", "builder", "prune", "-f", "--filter", "until=72h"],
                        capture_output=True,
                        timeout=60,
                    ),
                ),
            )
            if rc2 == 0:
                logger.debug("[IsolationManager] Docker 过期构建缓存已清理")
            else:
                err2 = stderr2.decode("utf-8", errors="replace") if stderr2 else ""
                logger.debug(
                    "[IsolationManager] builder prune 跳过: %s",
                    err2.strip()[:200],
                )

            # 记录本次清理时间戳（即使部分跳过也算尝试过，限频防反复触发）
            self._mark_prune_done()

        except FileNotFoundError:
            logger.debug("[IsolationManager] Docker CLI 不可用，跳过镜像清理")
        except TimeoutError:
            logger.debug("[IsolationManager] 镜像清理超时（Docker 可能未就绪）")
        except Exception as e:
            logger.debug("[IsolationManager] 镜像清理失败（非致命）: %s", e)

    async def _load_active_workspace_keys(self) -> set[str] | None:
        """从 YAML 任务存储加载所有非终态任务的 workspace 标识集合

        Returns:
            活跃 workspace 标识集合；加载失败时返回 None（fail-closed），
            调用方需检查 None 以避免误销毁在用容器。
        """
        if self._task_repository is None:
            logger.warning("[IsolationManager] task_repository 未注入，无法加载活跃 workspace")
            return None
        try:
            from tasks.types import TaskStatus  # noqa: PLC0415

            terminal_statuses = {
                TaskStatus.COMPLETED,
                TaskStatus.FAILED,
                TaskStatus.STOPPED,
                TaskStatus.TIMEOUT,
            }
            # 公共快照接口（只读）：TaskService.snapshot_tasks()（门面）或
            # TaskStorage.list_all()（直挂仓储形态，project_registry 同款公共面）。
            # 不下钻 storage/_tasks 私有层（B8 私有互访收敛）。
            repository = self._task_repository
            snapshot = getattr(repository, "snapshot_tasks", None) or getattr(
                repository, "list_all", None
            )
            if not callable(snapshot):
                logger.warning(
                    "[IsolationManager] task_repository 无公共任务快照接口，无法加载活跃 workspace"
                )
                return None
            all_tasks = snapshot()
            active_ws_keys: set[str] = set()
            for t in all_tasks:
                if t.status in terminal_statuses:
                    continue
                ws_meta = (t.metadata or {}).get("ws_meta") or {}
                workspace = ws_meta.get("path")
                if workspace:
                    key = _ws_basename(workspace)
                    if key:
                        active_ws_keys.add(key)
            return active_ws_keys
        except Exception as e:
            # fail-closed：返回 None 让调用方跳过销毁逻辑，避免空集合导致在用容器被误销毁
            logger.warning(f"[IsolationManager] 加载活跃 workspace 失败: {e}")
            return None

    async def stop(self):
        """停止管理器"""
        if not self._running:
            return

        self._running = False

        await self._stop_containers()

        logger.debug("隔离环境管理器已停止")

    async def _stop_containers(self):
        """停止所有活跃任务的容器（不删除）

        项目关闭时，查找所有 cua-* 容器，
        仅停止仍有活跃任务的 workspace 对应的容器
        """
        if self._container_backend_is_native():
            # 原生后端无常驻进程可停止（环境随用随起、随进程消亡）
            logger.debug("[IsolationManager] 原生后端（wsl_native/linux_native），跳过容器停机清点")
            return
        try:
            from docker.errors import DockerException  # noqa: PLC0415

            import docker  # noqa: PLC0415

            # timeout=10：daemon 假死时 HTTP 调用 10s 后超时抛异常，避免永久阻塞
            client = docker.from_env(timeout=10)
            containers = client.containers.list(all=True)

            active_ws_keys = await self._load_active_workspace_keys()
            if active_ws_keys is None:
                active_ws_keys = set()

            stopped_count = 0
            for container in containers:
                if not container.name.startswith(self.CONTAINER_NAME_PREFIX):
                    continue

                ws_key = container.name[len(self.CONTAINER_NAME_PREFIX) :]
                if ws_key not in active_ws_keys:
                    continue

                if container.status == "running":
                    try:
                        container.stop(timeout=5)
                        logger.debug(f"[IsolationManager] 已停止容器: {container.name}")
                        stopped_count += 1
                    except DockerException as e:
                        logger.warning(f"[IsolationManager] 停止容器失败: {container.name}, 错误: {e}")

            if stopped_count > 0:
                logger.debug(f"[IsolationManager] 共停止 {stopped_count} 个容器")

            client.close()

        except Exception as e:
            logger.warning(f"[IsolationManager] 停止容器失败: {e}")

    async def get_or_create_environment(  # noqa: PLR0912,PLR0915
        self,
        task_id: str,
        task_type: TaskType,
        operation_type: OperationType | None = None,
        parent_env_id: str | None = None,
        workspace: str | None = None,
        parent_workspace: str | None = None,
        is_root_task: bool = True,
        isolation_level: IsolationLevel | None = None,
        metadata: dict | None = None,
        parent_task_id: str | None = None,
        tool_name: str | None = None,
    ) -> IsolationEnvironment:
        """获取或创建隔离环境"""
        # 1. 按 workspace 生成容器名（同 workspace 共享一个容器）
        ws_key = _ws_basename(workspace) if workspace else task_id
        container_name = self._workspace_to_container_name(workspace, task_id)
        # 1.1 后端声明的环境名作用域后缀：同一 workspace 在不同
        # execution_profile（如 linux-bash / native-win）下必须落到不同环境，
        # 否则先建者被后者收养（后端机制不兼容）。无后缀声明的 provider
        # （host/docker/wsl_native/linux_native）行为零变化。
        suffix = self._env_name_suffix(metadata)
        if suffix:
            ws_key = f"{ws_key}{suffix}"
            container_name = f"{container_name}{suffix}"

        logger.debug(f"[IsolationManager] 任务 {task_id} 的 workspace={workspace}，容器名称: {container_name}")

        async with self._get_ws_lock(ws_key):
            # 1.5 外部容器绑定拦截（Terminal-Bench 参赛通道）：命中绑定的
            # 请求一律走外部收养路径，绝不落下方自建流程——通用复用/收养
            # 路径会把外部容器登记成 provider_type="docker" 的自有环境
            # （_adopt_found_env），销毁面随之 docker rm 外部容器（判分现场
            # 被毁）。外部环境生命周期归 Harbor 所有，本系统只借用执行。
            external = self._external_binding_for(task_id, ws_key)
            if external is not None:
                return await self._get_or_create_external_env(
                    external,
                    ws_key=ws_key,
                    task_id=task_id,
                    task_type=task_type,
                    operation_type=operation_type,
                    parent_env_id=parent_env_id,
                    workspace=workspace,
                    parent_workspace=parent_workspace,
                    is_root_task=is_root_task,
                    isolation_level=isolation_level,
                    metadata=metadata,
                )

            # 2. 检查是否已有该 workspace 的容器（优先复用；复用前 daemon 验活）
            if ws_key in self._workspace_env_map:
                env_id = self._workspace_env_map[ws_key]
                existing = self._environments.get(env_id)
                if existing and existing.status == EnvironmentStatus.READY.value:
                    if await self._registered_env_alive(existing):
                        existing.last_used_at = datetime.now(UTC).isoformat()
                        logger.debug(f"[IsolationManager] 复用 workspace 容器: {container_name} (env_id={env_id})")
                        self._ws_env_fail_counts.pop(ws_key, None)
                        return existing
                    # 登记 READY 但 daemon 侧失联（daemon 重启清容器/外部删除/
                    # 探针异常）：清登记落到下方收养/创建路径按名找回或重建，
                    # 绝不把死登记当可用环境外返。
                    logger.warning(
                        f"[IsolationManager] 登记环境已失活，清登记走收养/重建 | ws_key={ws_key} env_id={env_id}"
                    )
                    self._forget_env(env_id)

            # 3. 尝试从 Docker 查找已有容器
            existing_env = await self._find_existing_container(container_name)
            if existing_env:
                logger.debug(f"[IsolationManager] 恢复已有容器: {container_name}")
                return self._adopt_found_env(existing_env, ws_key)

            # 4. 检查是否可以复用父级环境（复用前同样 daemon 验活）
            if parent_env_id:
                existing = self._environments.get(parent_env_id)
                if existing and existing.status == EnvironmentStatus.READY.value:
                    if await self._registered_env_alive(existing):
                        existing.last_used_at = datetime.now(UTC).isoformat()
                        logger.debug(f"复用父级环境: {parent_env_id}")
                        self._ws_env_fail_counts.pop(ws_key, None)
                        return existing
                    logger.warning(
                        f"[IsolationManager] 父级环境已失活，清登记走新建 | parent_env_id={parent_env_id}"
                    )
                    self._forget_env(parent_env_id)

            # 5. 决策隔离级别
            available = await self._check_providers_availability()
            if isolation_level:
                level = isolation_level
                requires_approval = level == IsolationLevel.HOST
                logger.debug(f"使用指定的隔离级别: {level.value} (requires_approval={requires_approval})")
            else:
                # 使用决策器根据工具名决策隔离策略
                # 注意：decider 需要的是 tool_name（如 bash_execute）而非 task_type（atomic），
                # 否则 policy 匹配不到工具级规则会落到 default=host。
                tool_category = operation_type.value if operation_type else None
                policy = await self._decider.decide(
                    tool_name=tool_name or task_type.value,
                    tool_category=tool_category,
                    available_providers=available,
                )
                level = policy.isolation
                requires_approval = policy.approval
                logger.debug(
                    f"为任务 {task_id} 选择隔离级别: {level.value} (requires_approval={requires_approval})"
                    f"(tool_name={tool_name}, task_type={task_type.value}, operation_type={operation_type.value if operation_type else None})"
                )

            # 6. 创建新环境
            provider = self._providers.get(level)
            if not provider:
                raise RuntimeError(f"找不到 {level.value} 对应的提供者")

            # 资源保护：容器隔离时检查环境数量上限（防止低配机被压垮）
            # 自适应 profile 决定上限，超限时拒绝新建，保护系统稳定性
            if level == IsolationLevel.CONTAINER:
                max_env = self._resource_profile.get("max_environments", 8)
                # 统计活跃的容器环境（READY/BUSY/CREATING），排除已停止和出错的
                inactive_statuses = {EnvironmentStatus.STOPPED.value, EnvironmentStatus.ERROR.value}
                current_count = sum(
                    1
                    for env in self._environments.values()
                    if env.level == IsolationLevel.CONTAINER and env.status not in inactive_statuses
                )
                if current_count >= max_env:
                    logger.error(
                        f"[IsolationManager] 隔离环境数量已达上限 {current_count}/{max_env} "
                        f"(tier={self._resource_profile.get('tier', '?')}), "
                        f"拒绝为 workspace {ws_key} 创建新环境。"
                        f"可通过环境变量 AO_MAX_ENVIRONMENTS 调整上限。"
                    )
                    raise RuntimeError(
                        f"隔离环境数量已达上限 ({current_count}/{max_env})，"
                        f"无法为任务创建新环境。请等待现有任务完成，"
                        f"或通过环境变量 AO_MAX_ENVIRONMENTS 调整上限。"
                    )

            context = IsolationContext(
                task_id=task_id,
                task_type=task_type,
                operation_type=operation_type,
                parent_env_id=parent_env_id,
                workspace=workspace,
                parent_workspace=parent_workspace,
                is_root_task=True,
                isolation_level=level,
                requires_approval=requires_approval,
                metadata=metadata or {},
            )

            if level == IsolationLevel.CONTAINER:
                env = await provider.create_environment(context, container_name=container_name)
            else:
                env = await provider.create_environment(context)

            # ── 撞名兜底：create 报 daemon Conflict = 同名容器实际存在 ──
            # find 一次超时/慢响应会被当成"不存在"走到 create，而容器其实
            # 在跑；Conflict 是"容器在"的确定性信号，回头复查复用，绝不把
            # 存在的容器当创建失败上抛（否则 bash_execute 全线
            # container_create_failed 且每轮重试都撞同一个 Conflict）。
            if (
                env.status == EnvironmentStatus.ERROR.value
                and self._is_container_name_conflict(
                    str((env.provider_info or {}).get("error", ""))
                )
            ):
                logger.warning(
                    f"[IsolationManager] create 撞名（容器已存在），复查复用: {container_name}"
                )
                recovered = await self._find_existing_container(container_name)
                if recovered is not None:
                    return self._adopt_found_env(recovered, ws_key)

            self._environments[env.env_id] = env
            self._workspace_env_map[ws_key] = env.env_id

            logger.debug(f"创建新隔离环境: {env.env_id} (level={level.value}, container_name={container_name})")
            self._ws_env_fail_counts.pop(ws_key, None)
            return env

    def set_task_repository(self, repo: Any) -> None:
        """注入任务仓储，启用按 workspace 销毁容器。

        注入后，destroy_by_task_id 会查询 repo 获取任务的 workspace，
        再按 workspace 标识销毁对应容器。repo 需实现同步 get(task_id)。

        Args:
            repo: 任务仓储实例（如 TaskService._storage，TaskStorage）
        """
        self._task_repository = repo
        logger.debug("[IsolationManager] task_repository 已注入，按 workspace 管理容器")

    def set_state_rows_provider(self, provider: Any) -> None:
        """注入 pipeline_state 聚合行读面（``task.ws_meta`` 坐标真值通道）。

        约定签名 ``async def provider() -> list[dict]``（内核
        pipeline-state.list 聚合行，扁平点号键）。注入后
        ``_resolve_workspace_key`` 从任务行的 ``task.ws_meta.path`` 解析
        workspace 标识（与 environment_lifecycle 的 state 真值通道同源），
        经 server.py on_load 接线；未注入时按任务销毁面返回 None（跳过）。

        Args:
            provider: 异步聚合行提供者
        """
        self._state_rows_provider = provider
        logger.debug("[IsolationManager] state_rows_provider 已注入，销毁面走 state 坐标")

    def set_state_point_provider(self, provider: Any) -> None:
        """注入 pipeline_state 点查读面（``async (ids, keys) -> list[dict]``）。

        约定：按管道 id 取指定键的单行读取器（内核 pipeline-state.get）。
        未注入时 ``_resolve_workspace_key`` 回落聚合 provider，行为与修前一致。
        """
        self._state_point_provider = provider
        logger.debug("[IsolationManager] state_point_provider 已注入，坐标解析走点查")

    # ── 外部容器绑定（Terminal-Bench 参赛通道） ─────────────────

    async def bind_external_env(
        self,
        task_id: str,
        workspace: str,
        container: str,
        workdir: str = "/workspace",
    ) -> dict[str, Any]:
        """登记外部容器绑定：此后该 task/workspace 的隔离请求收养该容器。

        bind 时即 docker inspect 验证容器存在——不可达显式失败（success=False
        携带原因），绝不降级。绑定键两把（ws_key 与 task_id），命中任一即走
        外部通道；同容器重复 bind 幂等（provider 实例缓存复用）。

        Args:
            task_id: 绑定的任务 id（会话面任务可用 "session" 兜底键）。
            workspace: 任务工作空间（宿主真实存在路径；ws_key 取 basename）。
            container: 外部容器名或 id（cua- 前缀拒绝——该前缀命名空间归
                本系统自建容器，停机清点/按名兜底删除路径会碰它）。
            workdir: 容器内工作目录（isolation.execute 默认 cwd 与审计记录）。

        Returns:
            {"success": bool, "container_name": str, "error": str}。
        """
        if not container or not str(container).strip():
            return {"success": False, "container_name": "", "error": "container 不能为空"}
        container = str(container).strip()
        if container.startswith(self.CONTAINER_NAME_PREFIX):
            return {
                "success": False,
                "container_name": "",
                "error": f"拒绝绑定 cua- 前缀容器（该命名空间归本系统自建容器）: {container}",
            }
        if not task_id:
            return {"success": False, "container_name": "", "error": "task_id 不能为空"}
        if not workspace:
            return {"success": False, "container_name": "", "error": "workspace 不能为空"}

        provider = self._external_providers.get(container)
        if provider is None:
            provider = ExternalDockerProvider(container, workdir=workdir)
        rc, container_id, resolved_name, err_tail = await provider.inspect_target()
        if rc != 0:
            # bind 时即验证：容器不可达显式失败（不降级、不登记无效绑定）
            logger.error(
                "[IsolationManager] 外部容器绑定失败（容器不可达）"
                " | ref=%s | task=%s | err=%s",
                container,
                task_id,
                err_tail,
            )
            return {
                "success": False,
                "container_name": "",
                "error": f"外部容器不可达: {err_tail}",
            }

        provider = ExternalDockerProvider(resolved_name or container, workdir=workdir)
        self._external_providers[container] = provider
        self._external_providers[resolved_name or container] = provider
        ws_key = _ws_basename(workspace) if workspace else task_id
        canonical_workspace = self._materialize_workspace_anchor(workspace, ws_key, task_id)
        record = {
            "task_id": task_id,
            "ws_key": ws_key,
            "container_name": resolved_name or container,
            "container_id": container_id,
            "workdir": workdir,
            "workspace": canonical_workspace,
        }
        self._external_bindings[record["ws_key"]] = record
        self._external_bindings[task_id] = record
        # R15：登记即落盘（跨实例/重启权威面；失败仅留痕，内存面先行生效）
        self._save_external_bindings_to_disk()
        logger.info(
            "[IsolationManager] 外部容器已绑定 | task=%s | ws_key=%s | container=%s | workdir=%s | workspace=%s",
            task_id,
            record["ws_key"],
            record["container_name"],
            workdir,
            canonical_workspace,
        )
        return {
            "success": True,
            "container_name": record["container_name"],
            "container_id": container_id,
            "workdir": workdir,
            "workspace": canonical_workspace,
            "error": "",
        }

    def _materialize_workspace_anchor(self, workspace: str, ws_key: str, task_id: str) -> str:
        """外部绑定的内核侧工作空间锚（R7）：编排器宿主路径在本侧不存在时落空锚。

        外部编排器（Harbor）的 trial 工作空间在本编排宿主（如 Ubuntu 侧），
        内核侧不存在——isolation_guard 的悬空挂载预检
        （Path(workspace).exists()）会在绑定查找**之前**拒绝，bash 全线
        container_create_failed（真内核实证：失败管道 workspace =
        "jobs-agentos/.../tb-xxx" 纯编排器相对路径）。外部容器无挂载源，
        workspace 在此仅承担绑定键 + 预检存在性两个职责：内核侧不存在即落
        空锚目录（<workspace_base>/external-bind/<ws_key>）并作为规范
        workspace 返回（调用方据此下发 execution_context；basename 不变，
        绑定键两端一致）。
        """
        workspace_str = str(workspace)
        if Path(workspace_str).exists():
            return workspace_str
        try:
            from workspace import get_workspace_base_dir  # noqa: PLC0415

            anchor = get_workspace_base_dir() / "external-bind" / ws_key
            anchor.mkdir(parents=True, exist_ok=True)
            logger.info(
                "[IsolationManager] 外部绑定工作空间锚已落（编排器宿主路径本侧不存在）"
                " | original=%s | anchor=%s",
                workspace_str,
                anchor,
            )
            return str(anchor)
        except Exception as exc:  # noqa: BLE001 — 锚落地失败保留原值（行为同修复前）
            logger.warning(
                "[IsolationManager] 工作空间锚落地失败（保留原 workspace）"
                " | workspace=%s | err=%s",
                workspace_str,
                exc,
            )
            return workspace_str

    def unbind_external_env(self, task_id: str | None = None, workspace: str | None = None) -> int:
        """解除外部容器绑定（只删绑定记录，不碰容器；找不到 = 幂等成功）。

        Returns:
            解除的绑定记录数（同一记录可能同时占 task_id/ws_key 两键）。
        """
        removed: set[int] = set()
        for key in (_ws_basename(workspace) if workspace else None, task_id):
            if not key:
                continue
            record = self._external_bindings.pop(key, None)
            if record is not None:
                removed.add(id(record))
        if removed:
            # R15：解登记同刀落盘（与 bind 对称，持久化面同步收敛）
            self._save_external_bindings_to_disk()
        return len(removed)

    def lookup_external_binding(self, task_id: str | None = None, workspace: str | None = None) -> dict[str, Any]:
        """查询外部绑定（R11 fs 工具路由的判据面）：按 task_id / ws_key 双键。

        R15 自愈：内存未命中时从持久化文件重载一次再查（登记实例与查询实例
        分离/本实例晚于登记启动的场景，文件是跨实例权威面）——重载后命中即
        恢复路由恒定；仍未命中才回 bound=False（真未绑定会话，宿主路径语义
        合法保留）。

        Returns:
            {"bound": bool, "container_name": str, "workdir": str}——bound=False
            时后两键为空。guard 据此把 fs 族工具重分类进容器路径并注入
            锚定工作目录（相对路径锚 bound workdir）。
        """
        ws_key = _ws_basename(workspace) if workspace else ""
        record = self._external_binding_for(task_id or "", ws_key)
        if record is None:
            if self._load_external_bindings_from_disk():
                record = self._external_binding_for(task_id or "", ws_key)
            if record is not None:
                logger.info(
                    "[IsolationManager] 外部绑定查询未命中经持久化自愈命中"
                    " | task_id=%s | ws_key=%s",
                    task_id,
                    ws_key,
                )
        if record is None:
            if self._external_bindings:
                # 注册表非空但键未命中（诊断面）：在册键一并留痕
                logger.info(
                    "[IsolationManager] 外部绑定查询未命中（注册表非空）"
                    " | task_id=%s | ws_key=%s | keys=%s",
                    task_id,
                    ws_key,
                    list(self._external_bindings.keys()),
                )
            return {"bound": False, "container_name": "", "workdir": ""}
        return {
            "bound": True,
            "container_name": str(record.get("container_name") or ""),
            "workdir": str(record.get("workdir") or "/workspace"),
        }

    # ── 外部绑定注册表持久化（R15）─────────────────────────────

    def _save_external_bindings_to_disk(self) -> None:
        """注册表落盘（原子写：tmp + os.replace）。失败仅留痕不阻断内存面。"""
        store = _external_bindings_store_path()
        if store is None:
            return
        records: dict[str, dict[str, Any]] = {}
        for record in self._external_bindings.values():
            # 双键别名指向同一记录：按 ws_key 去重（每记录一份）
            records[str(record.get("ws_key") or "")] = record
        payload = json.dumps(
            {"version": 1, "records": records}, ensure_ascii=False, indent=1
        )
        try:
            store.parent.mkdir(parents=True, exist_ok=True)
            tmp = store.with_suffix(".json.tmp")
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(store)
        except OSError as exc:
            logger.warning(
                "[IsolationManager] 外部绑定注册表落盘失败（内存面不受影响）"
                " | path=%s | err=%s",
                store,
                exc,
            )

    def _load_external_bindings_from_disk(self) -> bool:
        """从持久化文件恢复注册表（启动/查询未命中自愈）。有新数据载入 = True。"""
        store = _external_bindings_store_path()
        if store is None or not store.is_file():
            return False
        try:
            payload = json.loads(store.read_text(encoding="utf-8"))
            records = payload.get("records")
            if not isinstance(records, dict):
                return False
        except (OSError, ValueError) as exc:
            logger.warning(
                "[IsolationManager] 外部绑定注册表读取失败（保留内存面）"
                " | path=%s | err=%s",
                store,
                exc,
            )
            return False
        loaded = 0
        for ws_key, record in records.items():
            if not isinstance(record, dict) or record.get("ws_key") != ws_key:
                continue
            if ws_key in self._external_bindings:
                continue
            self._external_bindings[ws_key] = record
            task_id = str(record.get("task_id") or "")
            if task_id:
                self._external_bindings[task_id] = record
            loaded += 1
        if loaded:
            logger.info(
                "[IsolationManager] 外部绑定注册表自愈加载 %d 条（持久化面）"
                " | keys=%s",
                loaded,
                list(self._external_bindings.keys()),
            )
        return loaded > 0

    def _external_binding_for(self, task_id: str, ws_key: str) -> dict[str, Any] | None:
        """按 task_id / ws_key 查外部绑定（命中任一即用）。"""
        record = self._external_bindings.get(task_id) or self._external_bindings.get(ws_key)
        return record if isinstance(record, dict) else None

    async def _get_or_create_external_env(
        self,
        binding: dict[str, Any],
        *,
        ws_key: str,
        task_id: str,
        task_type: TaskType,
        operation_type: OperationType | None,
        parent_env_id: str | None,
        workspace: str | None,
        parent_workspace: str | None,
        is_root_task: bool,
        isolation_level: IsolationLevel | None,
        metadata: dict | None,
    ) -> IsolationEnvironment:
        """外部绑定请求的环境获取/收养（幂等；错误显式登记，不降级自建）。

        复用登记的外部环境前经其 provider 验活（绝不走通用 docker 查找路径
        ——那会把外部容器登记成 provider_type="docker"，销毁面误删）。失联
        登记清掉后重收养；容器确已不在时返回 ERROR 环境（调用方按
        provider_error 显式失败转 blocked，与自建路径的失败信封同约定）。
        """
        container_name = str(binding.get("container_name") or "")
        env_id = container_name

        # 1. 复用已登记的外部环境（验活走外部 provider，按容器名实时探）
        existing = self._environments.get(env_id)
        if (
            existing is not None
            and existing.provider_type == EXTERNAL_PROVIDER_TYPE
            and existing.status == EnvironmentStatus.READY.value
        ):
            provider = self._provider_for_env(existing)
            if provider is not None:
                try:
                    status = await provider.get_environment_status(env_id)
                except Exception:
                    status = EnvironmentStatus.ERROR
                if status == EnvironmentStatus.READY:
                    existing.last_used_at = datetime.now(UTC).isoformat()
                    self._ws_env_fail_counts.pop(ws_key, None)
                    return existing
            logger.warning(
                "[IsolationManager] 外部环境已失活，清登记重收养 | env_id=%s",
                env_id,
            )
            self._forget_env(env_id)

        # 2. 收养（provider.inspect_target 复验容器存在；失败=ERROR 环境）
        provider = self._external_providers.get(container_name)
        if provider is None:
            provider = ExternalDockerProvider(
                container_name, workdir=str(binding.get("workdir") or "/workspace")
            )
            self._external_providers[container_name] = provider
        context = IsolationContext(
            task_id=task_id,
            task_type=task_type,
            operation_type=operation_type,
            parent_env_id=parent_env_id,
            workspace=workspace,
            parent_workspace=parent_workspace,
            is_root_task=True,
            isolation_level=isolation_level or IsolationLevel.CONTAINER,
            requires_approval=False,
            metadata=metadata or {},
        )
        env = await provider.create_environment(context)
        self._environments[env.env_id] = env
        self._workspace_env_map[ws_key] = env.env_id
        self._ws_env_fail_counts.pop(ws_key, None)
        if env.status == EnvironmentStatus.ERROR.value:
            logger.error(
                "[IsolationManager] 外部容器收养失败（显式失败） | env_id=%s | error=%s",
                env.env_id,
                (env.provider_info or {}).get("error", ""),
            )
        else:
            logger.debug(
                "[IsolationManager] 外部容器环境就绪 | env_id=%s | ws_key=%s",
                env.env_id,
                ws_key,
            )
        return env

    def _external_provider_for_container(self, container_name: str) -> ExternalDockerProvider | None:
        """按容器名取已登记的外部 provider（环境执行/销毁分流用）。"""
        for provider in self._external_providers.values():
            if container_name in (provider.container_ref,):
                return provider
        return None

    def _provider_for_env(self, env: IsolationEnvironment) -> IsolationProvider | None:
        """按环境取执行/销毁 provider：外部环境走其绑定的 provider，其余按级。"""
        if env.provider_type == EXTERNAL_PROVIDER_TYPE:
            container_name = str(
                (env.provider_info or {}).get("container_name") or env.env_id
            )
            provider = self._external_provider_for_container(container_name)
            if provider is not None:
                return provider
            # provider 缓存丢失（理论不可达：绑定与 env 同生命周期）：返回
            # None 让调用方按「找不到提供者」显式失败，绝不借道 level provider
            # （那会把外部容器当自有容器销毁/重建）。
            logger.error(
                "[IsolationManager] 外部环境缺少对应 provider 实例 | env=%s",
                env.env_id,
            )
            return None
        return self._providers.get(env.level)

    def _get_ws_lock(self, ws_key: str) -> asyncio.Lock:
        """获取 workspace 专属锁（同 ws_key 恒返回同一把锁）。

        用于串行化同一 workspace 的 get_or_create_environment，防止并发任务
        同时通过「容器不存在」检查后重复 docker create 同名容器（Conflict）。
        不同 ws_key 互不阻塞。
        """
        return self._ws_locks.setdefault(ws_key, asyncio.Lock())

    def _env_name_suffix(self, metadata: dict | None) -> str:
        """CONTAINER 槽位 provider 声明的工作空间作用域后缀（缺省为空）。

        供应商可选的 ``env_name_suffix(metadata)`` 钩子：同一 workspace 在不
        同执行档（如 MXC 的 execution_profile）下需要不同环境名时，由 provider
        决定后缀；manager 只负责把它同时作用到 ws_key 与容器名（复用登记/
        锁/按名收养三处一致）。未实现钩子的 provider 行为零变化。
        """
        provider = self._providers.get(IsolationLevel.CONTAINER)
        resolver = getattr(provider, "env_name_suffix", None)
        if not callable(resolver):
            return ""
        try:
            suffix = str(resolver(metadata or {}))
        except Exception as exc:  # noqa: BLE001 - 后缀解析失败不阻断环境获取
            logger.warning("[IsolationManager] env_name_suffix 解析失败（按空后缀处理） | error=%s", exc)
            return ""
        return suffix if re.fullmatch(r"[A-Za-z0-9_.-]*", suffix) else ""

    @staticmethod
    def _workspace_to_container_name(workspace: str | None, task_id: str) -> str:
        """根据 workspace 路径生成容器名。

        同一 workspace 共享一个容器，避免每个任务创建独立容器。
        容器名取 workspace 路径的最后一段（如 container_036fa__wt_726def4a），
        兜底用 task_id。

        docker 容器名只允许 [a-zA-Z0-9][a-zA-Z0-9_.-]：最后一段含中文等非法
        字符时（如 D:\\myproject\\修仙游戏）改用 workspace 的 md5 前 12 位，
        保证合法且同一 workspace 稳定复用同一容器。

        Args:
            workspace: workspace 绝对路径
            task_id: 任务 ID（workspace 为空时兜底）

        Returns:
            容器名（含 cua- 前缀）
        """
        if workspace:
            from pathlib import PurePath  # noqa: PLC0415

            name = _ws_basename(workspace) or task_id
        else:
            name = task_id
        import re  # noqa: PLC0415

        sanitized = re.sub(r"[^a-zA-Z0-9_.-]", "", name).lstrip(".-")
        if not sanitized or sanitized != name:
            import hashlib  # noqa: PLC0415

            seed = workspace if workspace else name
            sanitized = hashlib.md5(seed.encode("utf-8")).hexdigest()[:12]
        return f"{IsolationManager.CONTAINER_NAME_PREFIX}{sanitized}"

    def _container_backend_is_native(self) -> bool:
        """CONTAINER 槽位是否由原生无常驻后端（wsl_native/linux_native/mxc_native）承载。

        manager 内所有 docker 直连路径（收养扫描/停机清点/按名删/镜像清理）
        以此为分流条件：原生后端无常驻容器/镜像可清点——清点/清理跳过、
        按名操作委托 provider（D6 语义单点在 provider）；其余一律走既有
        docker 直连路径。
        """
        backend = self._providers.get(IsolationLevel.CONTAINER)
        return isinstance(backend, (WslNativeProvider, LinuxNativeProvider, MxcNativeProvider))

    async def _find_existing_container(self, container_name: str) -> IsolationEnvironment | None:
        """查找已存在的容器（异步外壳：线程池+硬超时防 daemon 假死阻塞）。

        同步实现见 _find_existing_container_sync；超时/异常均返回 None，
        不冻死事件循环。
        """
        if self._container_backend_is_native():
            # 原生后端：按名查找委托 provider（D6① 收养语义单点在
            # provider），失败按不存在处理——create 路径自带存在性未知保护
            # （D6②），不会误撞。
            provider = self._providers.get(IsolationLevel.CONTAINER)
            if provider is None:
                return None
            try:
                return await provider.find_environment_by_name(container_name)
            except Exception as e:
                logger.warning(f"[IsolationManager] 查找隔离环境失败: {e}")
                return None
        try:
            return await self._run_docker_sync(
                lambda: self._find_existing_container_sync(container_name),
                timeout=15,
                op_name="find_existing_container",
            )
        except Exception as e:
            logger.warning(f"[IsolationManager] 查找容器失败: {e}")
            return None

    def _find_existing_container_sync(self, container_name: str) -> IsolationEnvironment | None:
        """查找已存在容器的同步实现（由 _run_docker_sync 在线程池执行）。

        - running → exec 探针验活性后返回 READY 环境（setns 脱节的坏容器探针会失败）
        - created/exited → 尝试 start；失败（如挂载脏路径）删容器返回 None
        - NotFound → None

        第三层根因修复：setns 命名空间脱节时 docker inspect 仍报 running，
        旧实现直接信任 status 复用坏容器 → 后续 exec 全部 setns 失败。
        修复：running 容器加 exec_run(["true"]) 探针，runc 卡死的容器探针会抛
        APIError（setns failure），此时删容器返回 None，让上层走 create_environment
        真正新建。探针开销极小（true 是 no-op），且只在复用路径触发。
        """
        from docker.errors import DockerException, NotFound  # noqa: PLC0415

        import docker  # noqa: PLC0415

        client = docker.from_env(timeout=10)
        try:
            container = client.containers.get(container_name)

            # 仅 running 可直接复用；created/exited 需启动。
            # 启动失败（如 created 卡死在挂载脏路径）→ 删除容器返回 None，
            # 让上层走新建路径（create_environment 内含 start 失败重建重试）。
            if container.status != "running":
                try:
                    container.start()
                    container.reload()
                    logger.debug(f"[IsolationManager] 已恢复停止的容器: {container_name}")
                except DockerException as e:
                    logger.warning(f"[IsolationManager] 恢复容器失败，将重建: {container_name}, 错误: {e}")
                    with contextlib.suppress(DockerException):
                        container.remove(force=True)
                    return None

            # 活性探针：running 容器也可能是 runc 命名空间脱节的"僵尸"
            # （inspect 报 running 但 setns 已坏）。exec_run(["true"]) 正是
            # 会触发 setns 的操作——坏容器探针抛 APIError，健康容器返回 (0, ...)。
            # 用 no-op 命令把开销压到最小；探针失败则当坏容器处理：尝试删，
            # 删不掉也无妨（docker rm -f 对卡死容器会失败），返回 None 让上层新建。
            try:
                exit_code, _ = container.exec_run(["true"])
                if exit_code != 0:
                    logger.warning(
                        f"[IsolationManager] 容器活性探针失败（exec 非零），视为坏容器重建: "
                        f"{container_name}, exit_code={exit_code}"
                    )
                    with contextlib.suppress(DockerException):
                        container.remove(force=True)
                    return None
            except DockerException as e:
                logger.warning(
                    f"[IsolationManager] 容器活性探针异常（疑似 runc 命名空间脱节），视为坏容器重建: "
                    f"{container_name}, 错误: {e}"
                )
                with contextlib.suppress(DockerException):
                    container.remove(force=True)
                return None

            workspace_path = None
            mounts = container.attrs.get("Mounts", [])
            for mount in mounts:
                if mount.get("Destination") == "/workspace" and mount.get("Type") == "bind":
                    workspace_path = mount.get("Source")
                    break

            if workspace_path:
                from pathlib import Path  # noqa: PLC0415

                workspace_dir = Path(workspace_path)
                if not workspace_dir.exists():
                    logger.debug(f"[IsolationManager] 工作空间目录不存在，正在创建: {workspace_path}")
                    workspace_dir.mkdir(parents=True, exist_ok=True)
                    logger.debug(f"[IsolationManager] 已创建工作空间目录: {workspace_path}")

            now = datetime.now(UTC)

            # 统一使用 container_name 作为 env_id（与 create_environment 一致），
            # 同一 workspace 对应同一 container_name，env_id 稳定不变。
            env = IsolationEnvironment(
                env_id=container_name,
                level=IsolationLevel.CONTAINER,
                provider_type="cua",
                status=EnvironmentStatus.READY.value,
                context=IsolationContext(
                    task_id=container_name.replace(self.CONTAINER_NAME_PREFIX, ""),
                    task_type=TaskType.ATOMIC,
                    is_root_task=True,
                    isolation_level=IsolationLevel.CONTAINER,
                ),
                provider_info={
                    "container_id": container.id,
                    "container_name": container_name,
                    "workspace_root": workspace_path,
                },
                created_at=now.isoformat(),
                last_used_at=now.isoformat(),
            )
            return env

        except NotFound:
            return None
        finally:
            client.close()

    def _adopt_found_env(self, env: IsolationEnvironment, ws_key: str) -> IsolationEnvironment:
        """把 docker 侧找到的既有容器注册进内存映射并返回。

        _find_existing_container 绕过 provider 直接构造了 env，内存映射与
        provider 侧都要补注册（provider._environments 无记录则后续
        execute_in_environment 在 provider 侧命不中）。
        """
        self._environments[env.env_id] = env
        self._workspace_env_map[ws_key] = env.env_id
        provider = self._providers.get(env.level)
        if provider is not None:
            provider._environments[env.env_id] = env
        self._ws_env_fail_counts.pop(ws_key, None)
        return env

    async def ensure_container_alive(self, container_name: str) -> bool:
        """校验容器当前可服务（存在 + running + 活性探针通过）。

        state 持久绑定的消费面：调用方凭 state 里的容器名直读执行环境，
        验活失败（被删/失活/daemon 慢超时）即重新走 get_or_create_environment
        落地并刷新绑定。
        """
        return await self._find_existing_container(container_name) is not None

    async def _registered_env_alive(self, env: IsolationEnvironment) -> bool:
        """内存登记环境的 daemon 活体校验（复用前每轮验活，快路径与父级复用共用）。

        容器级环境以 env_id（= 容器名，创建/收养两路径一致）向 daemon 探活，
        探针异常按失活处理——不可验证 ≠ 存活，复用面 fail-safe 走收养/重建，
        绝不把验不过的登记当可用环境外返。host 级环境无 daemon 侧资源可失联，
        登记即真免探（按容器名探 host 环境必然 NotFound，会误杀每轮重建）。
        """
        if env.level != IsolationLevel.CONTAINER:
            return True
        try:
            return await self.ensure_container_alive(env.env_id)
        except Exception as exc:
            logger.warning(
                f"[IsolationManager] 登记环境验活异常，按失活处理 | env_id={env.env_id} | error={exc}"
            )
            return False

    def _forget_env(self, env_id: str) -> None:
        """清掉失活环境的内存登记（环境表 + 全部指向它的 workspace 映射）。

        与 destroy_environment 的清理同款清扫面；此后 get_or_create_environment
        落到 _find_existing_container 收养（同名容器仍在时按名找回）或创建重建。
        """
        self._environments.pop(env_id, None)
        ws_keys = [k for k, v in self._workspace_env_map.items() if v == env_id]
        for key in ws_keys:
            del self._workspace_env_map[key]

    @staticmethod
    def _is_container_name_conflict(error_msg: str) -> bool:
        """daemon 报容器名被占（Conflict ... already in use）= 同名容器存在。"""
        lowered = error_msg.lower()
        return "conflict" in lowered and "already in use" in lowered

    async def destroy_by_task_id(self, task_id: str, success: bool = True) -> None:
        """根据任务 ID 销毁关联的隔离容器（强制销毁）

        从任务元数据读取 workspace，按 workspace 标识销毁对应容器。
        同一 workspace 的所有任务共享容器，销毁时一次清理。
        用于任务显式删除场景——无论 workspace 是否还有其他任务都销毁。
        """
        ws_key = await self._resolve_workspace_key(task_id)
        if ws_key is None:
            logger.warning(f"[IsolationManager] 任务 {task_id} 无 workspace 信息，跳过容器销毁")
            return

        env_id = self._workspace_env_map.get(ws_key)
        if env_id:
            logger.debug(f"[IsolationManager] 任务 {task_id} (workspace {ws_key}) 通过内存映射销毁容器 {env_id}")
            await self.destroy_environment(env_id, success=success)
            return

        await self._destroy_container_by_name(ws_key)

    async def destroy_if_workspace_idle(self, task_id: str) -> None:
        """任务进入终态时尝试销毁容器（仅当 workspace 无其他活跃任务时）

        同一 workspace 的任务共享容器。单个任务终态时不能贸然销毁——
        需检查该 workspace 是否还有其他非终态任务：
        - 有活跃任务 → 保留容器（兄弟任务还在用）
        - 无活跃任务 → 销毁容器（整个 workspace 已结束）

        失败任务重启时，get_or_create_environment 会自动重建容器。
        """
        ws_key = await self._resolve_workspace_key(task_id)
        if ws_key is None:
            return

        active_ws_keys = await self._load_active_workspace_keys()
        if active_ws_keys is None:
            # 加载失败 fail-closed，不销毁避免误删在用容器
            logger.debug(f"[IsolationManager] 任务 {task_id} 终态，但活跃 workspace 加载失败，跳过销毁")
            return

        if ws_key in active_ws_keys:
            logger.debug(f"[IsolationManager] 任务 {task_id} 终态，但 workspace {ws_key} 仍有活跃任务，保留容器")
            return

        logger.debug(f"[IsolationManager] 任务 {task_id} 终态且 workspace {ws_key} 无活跃任务，销毁容器")
        env_id = self._workspace_env_map.get(ws_key)
        if env_id:
            await self.destroy_environment(env_id, success=True)
        else:
            await self._destroy_container_by_name(ws_key)

    @staticmethod
    def _coerce_ws_meta(value: Any) -> dict[str, Any]:
        """state 字段值 → ws_meta dict（原生 dict 直收；JSON 字符串还原；其余空）。

        与 plugins/shared/state_fields.py 统一读取契约同构的最小就地实现
        （跨边界序列化形态容忍）；解析失败按无坐标处理。
        """
        if isinstance(value, dict):
            return value
        if isinstance(value, str) and value.strip().startswith("{"):
            try:
                import json  # noqa: PLC0415

                parsed = json.loads(value)
            except json.JSONDecodeError:
                return {}
            if isinstance(parsed, dict):
                return parsed
        return {}

    async def _resolve_workspace_key(self, task_id: str) -> str | None:
        """从 pipeline_state 解析 task 的 workspace 标识（路径最后一段）。

        state 真值通道（与 environment_lifecycle 同源）：任务行
        ``task.ws_meta.path`` 是工作空间坐标权威值。子任务行无坐标时沿
        ``lineage.parent_pipeline_id`` 向上查找带坐标的祖先行（子任务共享
        父工作空间）。

        读面：点查 provider 已注入（pipeline-state.get）→ 按 id 逐跳取本行
        ``task.ws_meta`` 与父血缘键，只读解析链上的行；点查面缺席/故障 →
        回落聚合 provider（原全量行 + by_pid 逻辑不变）。

        Args:
            task_id: 任务 ID（= 任务管道 pipeline_id）

        Returns:
            workspace 标识（如 container_036fa__wt_726def4a），无信息返回 None
        """
        if self._state_point_provider is not None:
            try:
                return await self._resolve_workspace_key_point(task_id)
            except Exception as e:  # noqa: BLE001 — 点查面降级，回落聚合读面
                logger.warning(
                    f"[IsolationManager] 解析任务 {task_id} 的 workspace 点查失败"
                    f"（回落聚合读面）: {e}"
                )
        if self._state_rows_provider is None:
            return None
        try:
            rows = await self._state_rows_provider()
            if not isinstance(rows, list):
                return None
            by_pid: dict[str, dict[str, Any]] = {
                str(row.get("pipeline_id") or ""): row
                for row in rows
                if isinstance(row, dict)
            }
            current_id = task_id
            visited: set[str] = set()
            while current_id and current_id not in visited:
                visited.add(current_id)
                row = by_pid.get(current_id)
                if row is None:
                    break
                ws_meta = self._coerce_ws_meta(row.get("task.ws_meta"))
                workspace = str(ws_meta.get("path") or "")
                if workspace:
                    return _ws_basename(workspace) or None
                # 子任务行无坐标：沿血缘向上找祖先行
                current_id = str(row.get("lineage.parent_pipeline_id") or "")
        except Exception as e:
            logger.warning(f"[IsolationManager] 解析任务 {task_id} 的 workspace 失败: {e}")
        return None

    async def _resolve_workspace_key_point(self, task_id: str) -> str | None:
        """点查版坐标解析：逐跳按 id 取 ``task.ws_meta`` + 父血缘键。"""
        current_id = task_id
        visited: set[str] = set()
        while current_id and current_id not in visited:
            visited.add(current_id)
            rows = await self._state_point_provider(
                [current_id], ["task.ws_meta", "lineage.parent_pipeline_id"]
            )
            if not isinstance(rows, list):
                return None
            row = next(
                (
                    r
                    for r in rows
                    if isinstance(r, dict)
                    and str(r.get("pipeline_id") or "") == current_id
                ),
                None,
            )
            if row is None:
                break
            ws_meta = self._coerce_ws_meta(row.get("task.ws_meta"))
            workspace = str(ws_meta.get("path") or "")
            if workspace:
                return _ws_basename(workspace) or None
            current_id = str(row.get("lineage.parent_pipeline_id") or "")
        return None

    async def _destroy_container_by_name(self, ws_key: str) -> None:
        """按 workspace 标识销毁环境（D6③：无内存登记时的按名兜底删除）。"""
        container_name = f"{self.CONTAINER_NAME_PREFIX}{ws_key}"
        if self._container_backend_is_native():
            # 原生后端：按名销毁委托 provider（删档即真删，幂等语义
            # 由 provider 保证），失败如实告警。
            provider = self._providers.get(IsolationLevel.CONTAINER)
            if provider is not None:
                ok = await provider.destroy_environment(container_name)
                if not ok:
                    logger.warning(f"[IsolationManager] 按名销毁失败: {container_name}")
            return
        try:
            await self._run_docker_sync(
                lambda: self._destroy_container_by_name_sync(container_name),
                timeout=15,
                op_name="destroy_container",
            )
        except Exception as e:
            logger.warning(f"[IsolationManager] 通过 Docker API 删除容器失败: {container_name}, error={e}")

    def _destroy_container_by_name_sync(self, container_name: str) -> None:
        """删除容器的同步实现（由 _run_docker_sync 在线程池执行）。"""
        from docker.errors import NotFound  # noqa: PLC0415

        import docker  # noqa: PLC0415

        client = docker.from_env(timeout=10)
        try:
            try:
                container = client.containers.get(container_name)
                container.stop(timeout=5)
                container.remove()
                logger.debug(f"[IsolationManager] 已通过 Docker API 删除容器: {container_name}")
            except NotFound:
                logger.debug(f"[IsolationManager] 容器不存在，无需删除: {container_name}")
        finally:
            client.close()

    async def destroy_environment(self, env_id: str, success: bool = True) -> bool:
        """销毁隔离环境。

        返回 provider 层是否真正删除成功（provider.destroy_environment 现返回 bool）。
        provider 删除失败（如 runc 卡死删不掉）时返回 False 且不清理内存映射——
        docker 里容器仍在，记录不能丢，供上层重建逻辑判断是否可重建。
        """
        env = self._environments.get(env_id)
        if not env:
            logger.warning(f"尝试销毁不存在的环境: {env_id}")
            return True  # 无可销毁记录，视为已成功（幂等）

        logger.debug(f"销毁隔离环境: {env_id}")

        # 外部环境按 provider_type 分流到其绑定的 provider（销毁=仅解登记，
        # 绝不 docker rm 外部容器）；缺 provider 实例显式失败，绝不借道
        # level provider（会把外部容器当自有容器删）。
        provider = self._provider_for_env(env)
        destroyed_ok = True
        if env.provider_type == EXTERNAL_PROVIDER_TYPE and provider is None:
            # 登记仍在但 provider 丢失：仅清内存登记（容器不可删也不该删）
            logger.warning(
                "[IsolationManager] 外部环境 provider 缺失，仅清内存登记 | env=%s",
                env_id,
            )
            self._environments.pop(env_id, None)
            ws_keys_to_remove = [k for k, v in self._workspace_env_map.items() if v == env_id]
            for key in ws_keys_to_remove:
                del self._workspace_env_map[key]
            return True
        if provider:
            try:
                destroyed_ok = await provider.destroy_environment(env_id, success=success)
            except Exception as e:
                logger.error(f"提供者销毁环境失败: {e}")
                destroyed_ok = False

        # 只有 provider 真删成功，才清理内存映射；删失败时保留记录
        # （docker 里容器仍在，内存记录不能脱节，否则上层误判）。
        if destroyed_ok:
            self._environments.pop(env_id, None)

            keys_to_remove = [k for k, v in self._reuse_map.items() if v == env_id]
            for key in keys_to_remove:
                del self._reuse_map[key]

            ws_keys_to_remove = [k for k, v in self._workspace_env_map.items() if v == env_id]
            for key in ws_keys_to_remove:
                del self._workspace_env_map[key]

        return destroyed_ok

    async def execute_in_isolation(
        self,
        task_id: str,
        task_type: TaskType,
        operation: dict,
        operation_type: OperationType | None = None,
        parent_env_id: str | None = None,
        workspace: str | None = None,
        parent_workspace: str | None = None,
        is_root_task: bool = True,
        isolation_level: IsolationLevel | None = None,
        parent_task_id: str | None = None,
        tool_name: str | None = None,
    ) -> ExecutionResult:
        """在隔离环境中执行操作"""
        # 复用/重建环境所需入参（执行前自愈重建时复用）
        rebuild_kwargs: dict[str, Any] = {
            "task_id": task_id,
            "task_type": task_type,
            "operation_type": operation_type,
            "parent_env_id": parent_env_id,
            "workspace": workspace,
            "parent_workspace": parent_workspace,
            "is_root_task": is_root_task,
            "isolation_level": isolation_level,
            "parent_task_id": parent_task_id,
            "tool_name": tool_name,
        }

        # docker create/pull 超时（subprocess.TimeoutExpired）不能向上冒泡为 Core
        # 异常——engine_chain 会当 transient 处理而不熔断。这里把建环境整体 try：
        # 未达阈值返回失败 result（走正常路径回 LLM，LLM 可自行调整）；
        # 达阈值抛 IsolationUnrecoverableError 让 engine_chain 直接 ENDED 挂引擎。
        try:
            env = await self.get_or_create_environment(**rebuild_kwargs)

            # 执行前健康检查：容器非就绪(created/exited/dead)时透明自愈重建一次，
            # 避免 docker start 失败被吞后，用卡死的容器执行导致 "is not running"。
            env = await self._ensure_env_healthy_or_rebuild(
                env,
                rebuild_kwargs=rebuild_kwargs,
            )
        except IsolationUnrecoverableError:
            raise  # 熔断信号原样上抛，engine_chain 收到后 ENDED
        except Exception as build_exc:
            ws_key = _ws_basename(workspace) if workspace else (task_id or "unknown")
            count = self._ws_env_fail_counts.get(ws_key, 0) + 1

            if count >= self._MAX_ENV_FAILURES:
                # 隔离环境连续多次建不起来：自愈已无意义（docker/WSL 长时间不可用），
                # 继续重试/next_llm 只会空转烧钱。清零计数后抛熔断信号挂引擎。
                self._ws_env_fail_counts.pop(ws_key, None)
                logger.error(
                    "[IsolationManager] 隔离环境连续 %d/%d 次不可用，触发熔断 | ws_key=%s task=%s | last_error=%s",
                    count,
                    self._MAX_ENV_FAILURES,
                    ws_key,
                    task_id,
                    build_exc,
                )
                raise IsolationUnrecoverableError(
                    f"隔离环境连续 {count} 次不可用，自愈失败，已熔断。"
                    f"请检查 Docker/WSL 是否正常运行"
                    f"（docker ps 是否秒回、agentos:latest 镜像是否存在）。"
                    f"最近错误: {build_exc}"
                ) from build_exc

            self._ws_env_fail_counts[ws_key] = count
            logger.warning(
                "[IsolationManager] 建隔离环境失败 (%d/%d)，返回失败结果 | ws_key=%s | error=%s",
                count,
                self._MAX_ENV_FAILURES,
                ws_key,
                build_exc,
            )
            return ExecutionResult(
                success=False,
                output=None,
                error=f"隔离环境暂不可用({count}/{self._MAX_ENV_FAILURES}): {build_exc}",
                metadata={"isolation_unavailable": True, "fail_count": count},
            )

        logger.debug(f"在环境 {env.env_id} 中执行操作: {operation.get('type', 'unknown')}")

        # 在环境中执行（外部环境按 provider_type 分流到其绑定 provider）
        provider = self._provider_for_env(env)
        if not provider:
            return ExecutionResult(
                success=False,
                output=None,
                error=f"找不到 {env.level.value} 对应的提供者",
            )

        try:
            result = await provider.execute_in_environment(env.env_id, operation)

            # post-exec 自愈：runc 命名空间脱节（setns failure）。
            # 这类故障下 docker inspect 仍报 running，pre-exec 健康检查（上面的
            # _ensure_env_healthy_or_rebuild）无法发现，错误只在 exec 时以 runc
            # 特征串冒泡。命中则 destroy + recreate + 单次重试——重建容器通常即恢复，
            # 与 _create_and_start / _ensure_image 的「自愈重试一次」范式一致。
            # 不计熔断：setns 是容器级瞬时故障，与 build 失败的熔断语义不同。
            # 仅 command 操作纳入：file_operation 走不同 exec 组装路径，暂不覆盖。
            # 标记识别（runc 特征串）与 provider 实例无关，直接用静态方法判定，
            # 故不绑 isinstance——只对 CONTAINER 层（env.level）的 docker 容器路径有意义。
            # 外部环境（external_docker）跳过：自愈语义=销毁重建容器，外部容器
            # 归 Harbor/verifier 所有，销毁即毁掉判分现场——错误如实回传。
            if (
                not result.success
                and operation.get("type") == "command"
                and env.provider_type != EXTERNAL_PROVIDER_TYPE
                and self._is_namespace_desync_result(result)
            ):
                result = await self._rebuild_and_retry_exec(
                    env, rebuild_kwargs, operation, original_error=result.error
                )

            # post-exec 自愈：9p/drvfs 挂载通道损坏（EIO）。
            # WSL docker 模式下宿主 /mnt/<盘> 的 9p 通道会静默损坏（WSL2 已知缺陷，
            # 高负载 + VM 异常终止时频发），容器内访问 bind mount 的 Windows 路径
            # 时报 "Input/output error"。与 setns 不同，根因在宿主挂载点：
            # 只 destroy+recreate 容器不够（新容器 bind mount 同一坏路径仍 EIO），
            # 必须先 umount+mount 修宿主挂载，再重建容器。仅 command 操作纳入
            # （与 setns 自愈覆盖范围对齐，file_operation 走不同 exec 组装路径）。
            # 放在 setns 自愈之后：两者 marker 不重叠，不会互相吞掉；若 setns 自愈
            # 已成功（result.success=True），本分支自然跳过。外部环境跳过（同 setns：
            # 销毁重建毁判分现场，错误如实回传）。
            if (
                not result.success
                and operation.get("type") == "command"
                and env.provider_type != EXTERNAL_PROVIDER_TYPE
                and self._is_io_error_result(result)
            ):
                result = await self._remount_and_retry_exec(
                    env, rebuild_kwargs, operation, original_error=result.error
                )

            env.last_used_at = datetime.now(UTC).isoformat()

            return result

        except Exception as e:
            logger.error(f"执行操作失败: {e}", exc_info=True)
            return ExecutionResult(
                success=False,
                output=None,
                error=f"执行操作失败: {str(e)}",
            )

    @staticmethod
    def _is_namespace_desync_result(result: ExecutionResult) -> bool:
        """判断 exec 失败结果是否为 runc 命名空间脱节（同时看 error 与 output.stderr）。"""
        if DockerProvider._is_namespace_desync_error(result.error):
            return True
        # output 可能是 dict（command exec 的标准结构）也可能为 None
        if isinstance(result.output, dict):
            return DockerProvider._is_namespace_desync_error(result.output.get("stderr"))
        return False

    @staticmethod
    def _is_io_error_result(result: ExecutionResult) -> bool:
        """判断 exec 失败结果是否为 9p/drvfs EIO（同时看 error 与 output.stderr）。

        与 setns 自愈对称：EIO 根因在宿主 /mnt/<盘> 的 9p 通道损坏，
        命中后需先修宿主挂载（umount+mount）再 destroy+recreate 容器。
        """
        if DockerProvider._is_io_error(result.error):
            return True
        if isinstance(result.output, dict):
            return DockerProvider._is_io_error(result.output.get("stderr"))
        return False

    async def _rebuild_and_retry_exec(
        self,
        env: IsolationEnvironment,
        rebuild_kwargs: dict[str, Any],
        operation: dict[str, Any],
        *,
        original_error: str | None,
    ) -> ExecutionResult:
        """命中 setns 命名空间脱节后：destroy + recreate + 单次重试。

        重建/重试过程中的任何异常都只记 warning 并返回原失败 result——自愈逻辑
        本身不应把引擎搞挂（重建失败说明 docker 长时间不可用，会由后续轮次的
        建环境熔断器接管）。重试成功则在 metadata 标记 namespace_desync_recovered。

        第三层根因闭环：runc 卡死的容器 docker rm -f 会失败（删不掉），且同名新
        容器 create 必冲突（容器名唯一）。destroy 返回 False（没删干净）时绝不进
        重建——否则重建要么被 _find_existing_container 捡回坏容器，要么 create
        同名冲突，必然失败并空转。此时直接返回明确错误（坏容器删不掉，需重启
        docker），让熔断器/LLM 知道该 workspace 已不可恢复，避免空转烧资源。
        """
        logger.warning(
            "[IsolationManager] exec 命中 runc 命名空间脱节，触发自愈重建 | env=%s | err_tail=%s",
            env.env_id,
            (original_error or "")[:200],
        )

        # 1. 销毁脱节的旧容器。destroy 现在返回是否真从 docker 删除成功。
        # rm -f 对 runc 卡死的容器会失败（could not kill ... no exit event），
        # 此时 docker 里坏容器仍在，同名 create 必冲突——重建注定失败，
        # 不空转，直接报错提示需重启 docker 清理。
        try:
            destroyed_ok = await self.destroy_environment(env.env_id, success=False)
        except Exception as e:
            logger.warning(
                "[IsolationManager] setns 自愈：销毁旧环境异常 | env=%s | error=%s",
                env.env_id, e,
            )
            destroyed_ok = False

        if not destroyed_ok:
            logger.error(
                "[IsolationManager] setns 自愈：坏容器删不掉（runc 卡死），重建将同名冲突，"
                "放弃重建避免空转 | env=%s | 提示：需重启 docker 清理僵尸容器",
                env.env_id,
            )
            return ExecutionResult(
                success=False,
                output=None,
                error=(
                    f"容器命名空间脱节且无法删除（runc 卡死），已无法自愈。"
                    f"原错误: {original_error}。"
                    f"请在宿主执行 systemctl restart docker（或 service docker restart）"
                    f"清理僵尸容器后重试。"
                ),
                metadata={"namespace_desync_unremovable": True},
            )

        # 2. 重建（复用 get_or_create_environment，与 pre-exec 自愈同路径）
        try:
            new_env = await self.get_or_create_environment(**rebuild_kwargs)
        except Exception as e:
            logger.warning(
                "[IsolationManager] setns 自愈：重建环境失败，返回原失败结果 | error=%s", e,
            )
            return ExecutionResult(
                success=False,
                output=None,
                error=original_error,
                metadata={"namespace_desync_rebuild_failed": True},
            )

        # 3. 在新环境上单次重试
        provider = self._providers.get(new_env.level)
        if not provider:
            logger.warning(
                "[IsolationManager] setns 自愈：新环境无对应 provider | level=%s",
                new_env.level,
            )
            return ExecutionResult(
                success=False, output=None, error=original_error,
            )

        try:
            retry_result = await provider.execute_in_environment(new_env.env_id, operation)
        except Exception as e:
            logger.warning(
                "[IsolationManager] setns 自愈：重试执行抛异常，返回原失败结果 | error=%s", e,
            )
            return ExecutionResult(
                success=False,
                output=None,
                error=original_error,
                metadata={"namespace_desync_retry_failed": True},
            )

        if retry_result.success:
            logger.info(
                "[IsolationManager] setns 自愈重建成功 | old=%s | new=%s",
                env.env_id, new_env.env_id,
            )
            retry_result.metadata["namespace_desync_recovered"] = True
        else:
            logger.warning(
                "[IsolationManager] setns 自愈：重试仍失败 | new=%s | err_tail=%s",
                new_env.env_id,
                (retry_result.error or "")[:200],
            )
        return retry_result

    async def _repair_host_mount(self, workspace: str | None, env_id: str) -> bool:
        """修复宿主 /mnt/<盘> 的 9p/drvfs 挂载（WSL docker 模式专属）。

        EIO 自愈的关键步骤：从 workspace 路径解析出挂载盘（如
        /mnt/d/myproject/xxx -> /mnt/d），然后 umount -l + mount -t drvfs
        重建 9p 通道。所有操作套 timeout（8s），防 9p 卡死时 umount/mount
        无限挂起（9p 通道损坏时这些 syscall 本身可能阻塞）。

        从 Windows manager 进程通过 wsl.exe 调用宿主 WSL shell 执行。
        返回是否成功重挂；任何失败只记 warning 返回 False，不抛异常——
        调用方（_remount_and_retry_exec）会继续尝试只重建容器作为兜底。

        非 WSL docker 模式（Docker Desktop）不调用：daemon 在 Windows 侧，
        无 9p 通道，EIO 在那种环境下是别的原因（如磁盘真坏），重挂无意义。
        """
        import subprocess as _sp  # noqa: PLC0415

        if not workspace:
            logger.warning(
                "[IsolationManager] EIO 自愈：workspace 为空，无法定位挂载盘 | env=%s", env_id,
            )
            return False

        # 从 /mnt/d/myproject/xxx 提取 /mnt/d（WSL 路径的前两段）
        # 同时从 /mnt/d 反推 Windows 盘符 D:（drvfs mount 用）
        # workspace 是 WSL 侧路径，必须按 POSIX 语法解析（PurePosixPath 纯路径，
        # 跨平台无 fs 访问）：宿主 pathlib（Windows → PureWindowsPath）会把
        # parts[0] 解析成 "\\"，守卫恒早退、修复体恒死（簇 E 立案缺陷的根因）。
        # POSIX 宿主同理：PurePath("/mnt/d").parts = ("/", "mnt", "d")，
        # parts[0] 是 "/" 亦非 "/mnt"——两种宿主都只有显式 POSIX 解析可达。
        parts = PurePosixPath(workspace).parts
        if len(parts) < 3 or parts[0] != "/" or parts[1] != "mnt" or len(parts[2]) != 1:
            logger.warning(
                "[IsolationManager] EIO 自愈：workspace 非 /mnt/<x>/... 形态，跳过宿主修复 | env=%s | ws=%s",
                env_id, workspace,
            )
            return False
        drive_letter = parts[2].upper()
        mount_point = f"/mnt/{parts[2].lower()}"

        # umount -l（lazy，不阻塞即使有进程在用）+ mount -t drvfs 重建 9p 通道。
        # 用 && 串联：umount 失败则不 mount（避免重复挂载）。
        # timeout 8 包住每个 syscall：9p 损坏时 umount/mount 可能挂住。
        repair_cmd = (
            f"timeout 8 umount -l {mount_point} 2>/dev/null && "
            f"timeout 8 mount -t drvfs {drive_letter}: {mount_point} "
            f"-o noatime,uid=0,gid=0 2>&1"
        )
        try:
            loop = asyncio.get_event_loop()
            proc = await loop.run_in_executor(
                None,
                lambda: _sp.run(  # noqa: PLW1510
                    ["wsl.exe", "-d", "Ubuntu", "-u", "root", "--", "bash", "-c", repair_cmd],
                    capture_output=True,
                    timeout=25,  # 外层兜底（umount 8 + mount 8 + 进程开销）
                ),
            )
            # 验证重挂是否真的成功：能 ls -ld 挂载点且不报 EIO
            verify_proc = await loop.run_in_executor(
                None,
                lambda: _sp.run(  # noqa: PLW1510
                    ["wsl.exe", "-d", "Ubuntu", "-u", "root", "--", "bash", "-c",
                     f"timeout 5 ls -ld {mount_point}"],
                    capture_output=True,
                    timeout=12,
                ),
            )
            verify_err = verify_proc.stderr.decode("utf-8", errors="replace") if verify_proc.stderr else ""
            if verify_proc.returncode == 0 and "input/output error" not in verify_err.lower():
                logger.info(
                    "[IsolationManager] EIO 自愈：宿主挂载已修复 | env=%s | mount=%s | rc=%s",
                    env_id, mount_point, proc.returncode,
                )
                return True
            logger.warning(
                "[IsolationManager] EIO 自愈：宿主重挂后仍不可访问 | env=%s | mount=%s | verify_err=%s",
                env_id, mount_point, verify_err.strip()[:200],
            )
            return False
        except Exception as e:
            logger.warning(
                "[IsolationManager] EIO 自愈：修宿主挂载异常（回退到只重建容器） | env=%s | error=%s",
                env_id, e,
            )
            return False

    async def _remount_and_retry_exec(
        self,
        env: IsolationEnvironment,
        rebuild_kwargs: dict[str, Any],
        operation: dict[str, Any],
        *,
        original_error: str | None,
    ) -> ExecutionResult:
        """命中 9p/drvfs EIO 后：修宿主挂载 + destroy + recreate + 单次重试。

        与 setns 自愈（_rebuild_and_retry_exec）的关键差异：EIO 根因在宿主
        /mnt/<盘> 的 9p 通道损坏，只 destroy+recreate 容器不够（新容器 bind mount
        同一坏路径仍 EIO），必须先 umount+mount 修宿主挂载，再走标准的
        destroy+recreate+retry 路径。

        策略：
        1. 仅 WSL docker 模式才修宿主（Docker Desktop 模式 daemon 在 Windows，无 9p）
        2. 宿主修复失败不放弃：仍走 destroy+recreate（万一 9p 自己恢复了，或 EIO
           是容器 bind mount 老化而非宿主问题，重建容器可能就够了）
        3. 复用 _rebuild_and_retry_exec 的 destroy+recreate+retry 逻辑，确保各级
           失败处理（destroy 失败、rebuild 失败、retry 失败）与 setns 自愈一致
        4. 重试成功则在 metadata 标记 io_error_recovered / host_mount_repaired，
           便于上层观测与去重（避免同一 EIO 被重复自愈）
        """
        logger.warning(
            "[IsolationManager] exec 命中 9p/drvfs EIO，触发自愈（修宿主挂载+重建容器） | env=%s | err_tail=%s",
            env.env_id,
            (original_error or "")[:200],
        )

        # 1. 修宿主挂载（仅 WSL docker 模式）
        provider = self._providers.get(env.level)
        remounted = False
        if isinstance(provider, DockerProvider) and provider._is_wsl_docker():
            ws_path = provider._resolve_mount_path(
                env.context.workspace if env.context else None,
            )
            remounted = await self._repair_host_mount(ws_path, env.env_id)
        else:
            logger.info(
                "[IsolationManager] EIO 自愈：非 WSL docker 模式，跳过宿主修复，仅重建容器 | env=%s",
                env.env_id,
            )

        # 2. 复用 setns 自愈的 destroy+recreate+retry 路径
        result = await self._rebuild_and_retry_exec(
            env, rebuild_kwargs, operation, original_error=original_error,
        )

        # 3. 标记 EIO 自愈元数据（仅在成功时，便于上层观测自愈命中率）
        if result.success:
            result.metadata["io_error_recovered"] = True
            if remounted:
                result.metadata["host_mount_repaired"] = True
        return result

    async def _ensure_env_healthy_or_rebuild(
        self,
        env: IsolationEnvironment,
        *,
        rebuild_kwargs: dict[str, Any],
    ) -> IsolationEnvironment:
        """执行前确保容器健康；异常态(created/exited/dead)时透明重建。

        docker start 失败（如 WSL2 挂载脏路径）可能留下卡在 created 的容器，
        后续 docker exec 会报 "container is not running"。此处用 docker inspect
        复核真实状态，非 READY 即销毁重建，对调用方透明。重建走
        get_or_create_environment → create_environment（已含 start 失败删除+重试）。

        单次调用最多重建一次：重建返回的新 env 不再二次检查，直接交付执行；
        重建失败返回原 env，执行将以错误告终，不形成循环。

        外部环境（external_docker）只做状态复核、不重建：容器归外部所有，
        「销毁重建」等于毁掉判分现场。非 READY 时原样返回，执行报明确错误。

        Args:
            env: 当前环境
            rebuild_kwargs: get_or_create_environment 的入参（用于重建）

        Returns:
            READY 的环境；重建失败时返回原 env。
        """
        provider = self._provider_for_env(env)
        if provider is None:
            return env
        if env.provider_type == EXTERNAL_PROVIDER_TYPE:
            try:
                status = await provider.get_environment_status(env.env_id)
            except Exception as e:
                logger.warning(f"[IsolationManager] 外部环境健康检查失败，按原环境执行: {e}")
                return env
            if status != EnvironmentStatus.READY:
                logger.warning(
                    f"[IsolationManager] 外部环境非就绪（不重建，容器归外部所有）"
                    f" | env={env.env_id} | status={status.value}"
                )
            return env
        try:
            status = await provider.get_environment_status(env.env_id)
        except Exception as e:
            logger.warning(f"[IsolationManager] 健康检查失败，按原环境执行: {e}")
            return env
        if status == EnvironmentStatus.READY:
            return env

        logger.info(f"[IsolationManager] 容器非就绪，触发自愈重建 | env={env.env_id} | status={status.value}")
        try:
            await self.destroy_environment(env.env_id, success=False)
        except Exception as e:
            logger.warning(f"[IsolationManager] 自愈前销毁旧环境失败: {e}")

        try:
            new_env = await self.get_or_create_environment(**rebuild_kwargs)
            logger.info(f"[IsolationManager] 自愈重建完成 | old={env.env_id} | new={new_env.env_id}")
            return new_env
        except Exception as e:
            logger.error(f"[IsolationManager] 自愈重建失败，返回原环境: {e}")
            return env

    async def get_environment(self, env_id: str) -> IsolationEnvironment | None:
        """获取环境"""
        return self._environments.get(env_id)

    async def list_environments(
        self,
        task_id: str | None = None,
        level: IsolationLevel | None = None,
    ) -> list[IsolationEnvironment]:
        """列出环境"""
        envs = list(self._environments.values())

        if task_id:
            envs = [e for e in envs if e.context.task_id == task_id]

        if level:
            envs = [e for e in envs if e.level == level]

        return envs

    async def _check_providers_availability(
        self,
    ) -> dict[IsolationLevel, bool]:
        """检查所有提供者的可用性"""
        available = {}
        for level, provider in self._providers.items():
            is_avail, _ = await provider.is_available()
            available[level] = is_avail
            logger.debug(f"提供者 {level.value} 可用性: {is_avail}")

        return available

    def get_stats(self) -> dict[str, Any]:
        """获取统计信息"""
        level_counts: dict[str, int] = {}
        for env in self._environments.values():
            level = env.level.value
            level_counts[level] = level_counts.get(level, 0) + 1

        return {
            "total_environments": len(self._environments),
            "level_counts": level_counts,
            "running": self._running,
        }


# 全局单例（带 asyncio.Lock 保护，防止并发创建）
_manager_lock = asyncio.Lock()
_global_manager: IsolationManager | None = None


async def get_isolation_manager(config_path: str | None = None) -> IsolationManager:
    """获取全局隔离管理器（线程安全，通过 asyncio.Lock 防止并发重复创建）"""
    global _global_manager  # noqa: PLW0603
    async with _manager_lock:
        if _global_manager is None:
            _global_manager = IsolationManager(config_path=config_path)
        return _global_manager


async def stop_isolation_manager():
    """停止全局隔离管理器"""
    global _global_manager  # noqa: PLW0603
    async with _manager_lock:
        if _global_manager:
            await _global_manager.stop()
            _global_manager = None
