"""hindsight 测试车道隔离单源（fail-closed）：唯一实例名 + 独立 PG 端口 + 独立 API 端口 + 独立数据目录。

背景（真值 docs/working/perf_20261209/WP-K_向量模型按需化.md §二，ISO-1）：
上游 hindsight-api 默认库 URL = "pg0" → 解析为**全局实例名 hindsight**、数据落
``~/.pg0/instances/hindsight``、PG 端口 5432；插件 ``_connect_backend`` 又优先复用
8420 上的健康服务。本机装机版正以该默认形态常驻——任何不注入隔离坐标的真实启动
（冒烟 / 验证车道）都会读写装机生产记忆库，甚至杀掉 / 停掉装机记忆服务，违反
「装机/开发版严禁运行时耦合」裁定。

隔离机制（上游既有契约，零产品运行时改动）：
- 环境变量 ``HINDSIGHT_API_DATABASE_URL=pg0://<实例名>:<PG端口>`` 让 API 子进程连到
  按名隔离的 pg0 实例（数据目录 ``~/.pg0/instances/<实例名>``，与进程 cwd 无关——
  旧注释「临时工作目录隔离 pg0 数据」的假设不成立，目录隔离只能靠实例名）；
- API 端口经 ``HINDSIGHT_PORT``（插件 on_load 读取）或显式 ``--port``（直接 spawn）
  远离 8420，既避免复用生产 API，也避免 ``_pre_clean_port`` 把装机 API 当孤儿清障；
- ``HINDSIGHT_DATA_DIR`` 只是 API 子进程日志目录（pg0 数据目录由实例名决定），
  指向 pytest 临时目录防污染插件目录。

红线（本模块任何路径都不得越过）：
- 不对实例名 ``hindsight`` 执行 stop / drop——``guard_instance_name`` 是清场
  命令的单一咽喉，``create_plan`` 与 ``cleanup_instance`` 双侧把关；
- 端口永不取 8420 / 5432；数据目录永不落在生产实例目录之下（也永不成为其祖先）；
- 预检不过一律 skip（可见原因、可统计），**绝不回落默认坐标去跑**；
- 只清理本车道自己拉起的进程与自己的实例。

消费方式：车道用 :func:`run_isolated`（预检不过自动 skip + 异常路径必清场），或
自行组合 :func:`create_plan` / :func:`cleanup_instance`（既有 try/finally 车道）。
"""

from __future__ import annotations

import logging
import os
import random
import re
import secrets
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

logger = logging.getLogger(__name__)

# ── 生产坐标（红线常量：只用于「避开」，从不用于「连接」）──────────────
PRODUCTION_INSTANCE_NAME = "hindsight"
PRODUCTION_API_PORT = 8420
PRODUCTION_PG_PORT = 5432
FORBIDDEN_PORTS = frozenset({PRODUCTION_API_PORT, PRODUCTION_PG_PORT})

# 隔离实例命名契约：hindsight-<lane>-<hex6>；lane 为小写字母数字与连字符段。
_LANE_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
INSTANCE_NAME_RE = re.compile(r"^hindsight-[a-z0-9]+(?:-[a-z0-9]+)*-[0-9a-f]{6}$")

# 上游 env 契约（hindsight_api.config.ENV_DATABASE_URL / 插件 server.py on_load 读取面）
ENV_DATABASE_URL = "HINDSIGHT_API_DATABASE_URL"
ENV_PORT = "HINDSIGHT_PORT"
ENV_DATA_DIR = "HINDSIGHT_DATA_DIR"

# 随机兜底端口尝试次数（首选候选全忙时在高位段随机找空闲口）
_RANDOM_PORT_TRIES = 20
_RANDOM_PORT_LOW, _RANDOM_PORT_HIGH = 20000, 45999


class IsolationPrecheckError(RuntimeError):
    """隔离预检失败（原因聚合）。消费方必须 skip 并给出可见原因，不得回落默认坐标。"""

    def __init__(self, reasons: Sequence[str]) -> None:
        self.reasons = [str(r) for r in reasons]
        super().__init__("; ".join(self.reasons))


def guard_instance_name(name: str) -> None:
    """生产实例名守卫：任何建计划 / 清场路径的强制咽喉。

    独立成函数而非仅在 create_plan 内联：cleanup 的 stop/drop 是真正有破坏力的
    面，必须在消费点再验一次，不信任调用链上游已验。
    """
    if name == PRODUCTION_INSTANCE_NAME:
        raise IsolationPrecheckError(
            [f"实例名撞生产实例 {PRODUCTION_INSTANCE_NAME!r}——红线拒绝（装机生产记忆库不可触碰）"]
        )
    if not INSTANCE_NAME_RE.match(name):
        raise IsolationPrecheckError([f"实例名 {name!r} 不符合隔离命名 hindsight-<lane>-<hex6>，拒绝"])


@dataclass(frozen=True)
class HindsightIsolationPlan:
    """一个车道的隔离三要件（实例名 / PG 端口 / API 端口 / 数据目录）。"""

    lane: str
    instance_name: str
    api_port: int
    pg_port: int
    data_dir: Path

    @property
    def database_url(self) -> str:
        """上游 pg0 URL 形态：pg0://<实例名>:<PG端口>（pg0.py parse_db_url 契约）。"""
        return f"pg0://{self.instance_name}:{self.pg_port}"

    @property
    def instance_data_dir(self) -> Path:
        """pg0 全局布局：实例数据目录按名落 ~/.pg0/instances/<名>（与 cwd 无关）。"""
        return Path.home() / ".pg0" / "instances" / self.instance_name

    def env_vars(self) -> dict[str, str]:
        """注入子进程（API spawn / 插件 on_load）的隔离环境变量。"""
        return {
            ENV_DATABASE_URL: self.database_url,
            ENV_PORT: str(self.api_port),
            ENV_DATA_DIR: str(self.data_dir),
        }


def default_port_in_use(port: int) -> bool:
    """端口占用探测（psutil LISTEN 表，零额外子进程；Windows/Linux 同源）。"""
    import psutil  # noqa: PLC0415 —— 根依赖，惰性导入保持 helper 轻量

    # 桩类型 laddr = addr | tuple[str, int] | tuple[()]（后两者无 .port 属性）：
    # 运行时 laddr 恒为 addr NamedTuple，getattr 缺省 None 既绕开联合类型收窄，
    # 也让空元组形态（无地址槽位）安全落 False。
    return any(
        conn.status == psutil.CONN_LISTEN and getattr(conn.laddr, "port", None) == port
        for conn in psutil.net_connections(kind="inet")
    )


def _pick_port(
    candidates: Sequence[int],
    *,
    label: str,
    reasons: list[str],
    in_use: Callable[[int], bool],
) -> int:
    """从首选候选起找第一个「非禁区且空闲」的端口；候选全不可用则高位段随机兜底。

    禁区（8420/5432）候选直接跳过——即使它空闲也不取（红线不问占用状态）。
    """
    for port in candidates:
        if port in FORBIDDEN_PORTS:
            continue
        if not in_use(port):
            return port
    rng = random.Random()
    for _ in range(_RANDOM_PORT_TRIES):
        port = rng.randint(_RANDOM_PORT_LOW, _RANDOM_PORT_HIGH)
        if port in FORBIDDEN_PORTS or in_use(port):
            continue
        return port
    reasons.append(
        f"{label}端口无空闲可用（候选 {list(candidates)} 全忙/禁区，随机兜底 {_RANDOM_PORT_TRIES} 次失败）——预检不过"
    )
    raise IsolationPrecheckError(reasons)


def create_plan(
    lane: str,
    data_dir: str | Path,
    *,
    api_port_candidates: Sequence[int] = (),
    pg_port_candidates: Sequence[int] = (),
    port_in_use: Callable[[int], bool] = default_port_in_use,
    home: Path | None = None,
) -> HindsightIsolationPlan:
    """产出一个车道的隔离计划；任何一项预检不过即抛 :class:`IsolationPrecheckError`。

    预检四件：实例名不是 hindsight（且符合隔离命名）、端口不冲突（非 8420/5432
    且当前空闲）、数据目录不落在生产实例目录之下（也永不成为其祖先——防临时目录
    清理误删生产数据）、数据目录就绪。
    """
    home = home or Path.home()
    reasons: list[str] = []

    if not _LANE_RE.match(lane or ""):
        raise IsolationPrecheckError([f"lane {lane!r} 不符合小写字母数字命名，拒绝"])

    instance_name = f"hindsight-{lane}-{secrets.token_hex(3)}"
    # 需求硬性断言：隔离实例名绝不等于生产实例名（构造后仍显式把关）。
    assert instance_name != PRODUCTION_INSTANCE_NAME, "隔离实例名不得为生产实例名 hindsight"
    try:
        guard_instance_name(instance_name)
    except IsolationPrecheckError as exc:  # pragma: no cover —— 构造即合规，防御性保留
        reasons.extend(exc.reasons)
        raise IsolationPrecheckError(reasons) from exc

    dir_path = Path(data_dir)
    if not dir_path.is_absolute():
        reasons.append(f"数据目录 {dir_path} 非绝对路径——隔离面无法判定，拒绝")
        raise IsolationPrecheckError(reasons)
    prod_instance_dir = home / ".pg0" / "instances" / PRODUCTION_INSTANCE_NAME
    prod_pg_root = home / ".pg0"
    dir_str = str(dir_path)
    prod_str = str(prod_instance_dir)
    if dir_str == prod_str or dir_str.startswith(prod_str + os.sep) or dir_str.startswith(prod_str + "/"):
        reasons.append(f"数据目录 {dir_path} 落在生产实例目录 {prod_instance_dir} 之内/相等——拒绝")
    elif dir_path == prod_pg_root or str(dir_path) == str(prod_pg_root):
        reasons.append(f"数据目录不得为 pg0 全局根 {prod_pg_root}——拒绝")
    elif prod_instance_dir.is_relative_to(dir_path):
        # 数据目录是生产实例目录的祖先：pytest 临时区清理（rmtree）会殃及生产数据。
        reasons.append(f"数据目录 {dir_path} 是生产实例目录 {prod_instance_dir} 的祖先（清理会误删生产数据）——拒绝")
    if reasons:
        raise IsolationPrecheckError(reasons)
    dir_path.mkdir(parents=True, exist_ok=True)

    api_port = _pick_port(
        list(api_port_candidates) or [_RANDOM_PORT_LOW + 1],
        label="API",
        reasons=reasons,
        in_use=port_in_use,
    )
    pg_port = _pick_port(
        list(pg_port_candidates) or [_RANDOM_PORT_LOW + 2],
        label="PG",
        reasons=reasons,
        in_use=port_in_use,
    )
    if api_port == pg_port:
        reasons.append(f"API 端口与 PG 端口撞同一端口 {api_port}——拒绝")
        raise IsolationPrecheckError(reasons)

    return HindsightIsolationPlan(
        lane=lane,
        instance_name=instance_name,
        api_port=api_port,
        pg_port=pg_port,
        data_dir=dir_path,
    )


def assert_env_injected(env: Mapping[str, str], plan: HindsightIsolationPlan) -> None:
    """预检第四件：隔离环境变量确实在将要传给子进程的 env 里（fail-closed）。

    ``env`` 传「子进程将收到的同一份 env」（os.environ 或显式拼好的 dict）——
    键缺或值不符即抛错，绝不带默认坐标起进程。
    """
    bad = [
        f"{key} 期望 {value!r} 实得 {env.get(key)!r}" for key, value in plan.env_vars().items() if env.get(key) != value
    ]
    if bad:
        raise IsolationPrecheckError([f"隔离环境变量未注入子进程 env: {'; '.join(bad)}"])


def aux_venv_python(plugin_dir: str | Path) -> str:
    """hindsight 辅助 venv（.venv-hindsight）解释器路径；缺失返回空串。

    pg0 随 hindsight-api 依赖装入该 venv，清场命令（pg0 drop）必须经它执行。
    """
    base = Path(plugin_dir)
    for rel in (Path(".venv-hindsight") / "Scripts" / "python.exe", Path(".venv-hindsight") / "bin" / "python"):
        candidate = base / rel
        if candidate.is_file():
            return str(candidate)
    return ""


def _default_kill_tree(pid: int) -> None:
    """兜底进程树终止（psutil；车道已持有更强杀树件时可经 killer 注入替代）。"""
    import psutil  # noqa: PLC0415

    try:
        procs = [psutil.Process(pid)] + psutil.Process(pid).children(recursive=True)
    except psutil.Error:
        return
    for proc in procs:
        try:
            proc.kill()
        except psutil.Error:
            continue
    psutil.wait_procs(procs, timeout=10)


def _default_runner(cmd: Sequence[str], timeout_s: float) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(list(cmd), capture_output=True, timeout=timeout_s, check=False)


def _pg0_cmd(aux_python: str, mode: str, instance_name: str) -> list[str]:
    """经辅助 venv 解释器执行 pg0 stop/drop（pg0 包随 hindsight-api venv 供给）。"""
    stmt = f"import sys, pg0; pg0.{mode}(name=sys.argv[1])"
    return [aux_python, "-c", stmt, instance_name]


def cleanup_instance(
    plan: HindsightIsolationPlan,
    *,
    aux_python: str,
    killer: Callable[[int], object] | None = None,
    runner: Callable[[Sequence[str], float], subprocess.CompletedProcess[bytes]] | None = None,
    api_pid: int | None = None,
    dir_wait_s: float = 10.0,
) -> dict[str, object]:
    """清场：停掉本车道拉起的 API 进程树（可选）+ drop **自己的** pg0 实例。

    - 咽喉守卫：执行任何 pg0 命令前再过一次 :func:`guard_instance_name`——
      任何情况下都不会对实例 ``hindsight`` 执行 stop/drop。
    - best-effort：pg0 缺席 / drop 非零退出不抛异常（不遮蔽车道本体结果），
      一律记入返回的 report 并 log warning 可见。
    - 车道自己的 API 进程树由车道既有 finally（terminate / kill_process_tree）
      优先负责；``api_pid`` 供无既有杀树面的车道兜底注入。
    """
    guard_instance_name(plan.instance_name)
    report: dict[str, object] = {
        "instance_name": plan.instance_name,
        "api_pid": api_pid,
        "pg0_ran": False,
        "pg0_rc": None,
        "instance_data_dir_removed": False,
    }
    if api_pid is not None:
        (killer or _default_kill_tree)(api_pid)
        report["api_tree_killed"] = True
    if not aux_python:
        logger.warning(
            "[hindsight 隔离] 辅助 venv 解释器缺失，无法执行 pg0 drop（实例 %s 数据目录 %s "
            "如已创建需人工清理；辅助 venv 缺席环境下 API 本就不会 spawn，通常无实例可清）",
            plan.instance_name,
            plan.instance_data_dir,
        )
        report["instance_data_dir_removed"] = not plan.instance_data_dir.exists()
        return report

    runner = runner or _default_runner
    for attempt in (1, 2):
        proc = runner(_pg0_cmd(aux_python, "drop", plan.instance_name), 120.0)
        report["pg0_ran"] = True
        report["pg0_rc"] = getattr(proc, "returncode", None)
        if getattr(proc, "returncode", 1) == 0:
            break
        logger.warning(
            "[hindsight 隔离] pg0 drop 第 %d 次非零退出（实例 %s）：%s",
            attempt,
            plan.instance_name,
            (getattr(proc, "stderr", b"") or b"")[-400:],
        )
        time.sleep(1.0)

    deadline = time.monotonic() + dir_wait_s
    while plan.instance_data_dir.exists() and time.monotonic() < deadline:
        time.sleep(0.5)
    removed = not plan.instance_data_dir.exists()
    report["instance_data_dir_removed"] = removed
    if not removed:
        logger.warning(
            "[hindsight 隔离] 实例 %s 数据目录 %s 未随 drop 消失——请人工核查（只许清自己的实例）",
            plan.instance_name,
            plan.instance_data_dir,
        )
    return report


def run_isolated(
    lane: str,
    data_dir: str | Path,
    plugin_dir: str | Path,
    body: Callable[[HindsightIsolationPlan], object],
    *,
    api_port_candidates: Sequence[int] = (),
    pg_port_candidates: Sequence[int] = (),
    port_in_use: Callable[[int], bool] = default_port_in_use,
    killer: Callable[[int], object] | None = None,
    runner: Callable[[Sequence[str], float], subprocess.CompletedProcess[bytes]] | None = None,
    aux_python: str | None = None,
):
    """车道一级入口：预检 → body(plan) → 清场（异常路径也执行）。

    - 预检不过 → ``pytest.skip``（可见原因，不回落默认坐标）；
    - body 正常返回 / 抛异常 / skip 之外的一切出口，``finally`` 都执行
      :func:`cleanup_instance`（只动自己的实例与进程）。
    """
    try:
        plan = create_plan(
            lane,
            data_dir,
            api_port_candidates=api_port_candidates,
            pg_port_candidates=pg_port_candidates,
            port_in_use=port_in_use,
        )
    except IsolationPrecheckError as exc:
        pytest.skip(f"[hindsight 隔离] 预检未过，fail-closed skip（绝不回落默认坐标连生产）: {exc}")
    try:
        return body(plan)
    finally:
        cleanup_instance(
            plan,
            aux_python=aux_python if aux_python is not None else aux_venv_python(plugin_dir),
            killer=killer,
            runner=runner,
        )
