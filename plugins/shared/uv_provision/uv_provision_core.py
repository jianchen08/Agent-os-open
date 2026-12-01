# @feature: FP-0.2.一 插件协议 venv 供给归层 uv 插件（刀1） | @ci: python-coverage
"""插件 venv 供给核心逻辑——插件体系内唯一的 venv 供给主体（方案 D1）。

设计真值：docs/working/插件venv供给归层uv插件方案_20261128.md（D1/D3/D4 与合宿语义）。

- 契约输入：目标插件目录的 `uv.lock`（唯一依赖契约）+ uv 可执行（缺省 PATH，
  装机侧为包内 uv.exe——electron 前置进 PATH）+ wheelhouse 离线载荷
  （`AGENTOS_UV_WHEELHOUSE`，与内核 autoprovision / electron uvSyncRunner 同键）。
- 缓存键化（D3）：登记处 `<USER_ROOT>/plugin-venvs/<插件id>/<sha256(uv.lock)>`
  （`AGENTOS_PLUGIN_VENVS_DIR` 可覆盖，与内核 user_space 同键序、零回落）；命中=
  实体拷贝复用零构建；未命中= `uv sync --frozen` 构建入册再拷出；hash 漂移=重建
  新键+旧键清理。全程零 junction（实体 copytree），venv 产物经配方 §4⑥ 口径
  自包含校验（pyvenv.cfg home / SDK editable 指向 / junction 归零）。
- 合宿免建：目标 manifest 声明 `provision: shared-host` → 只校验 `_host` 共享
  venv 在位，**永不单独建**；`provision: uv` → 缓存键化构建；缺省=零动作。
- 失败语义：任何失败=结构化结果（含插件 id 与原因），构建失败走指数退避
  （不重试轰炸）；半成品缓存绝不入册。

形态假设：本插件为**服务形态**（plugin_type=system + capabilities.services），
非管道步骤——供给是基础设施动作，不消费管道 state；消费方（watcher/运维编排）
经服务通道按名调用。纯函数与执行体注入缝（runner/clock/backoff）使全部行为
可脱离内核与真实 uv 单测（唯一真实 uv 用例见 test_uv_provision_plugin.py）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "PROVISION_FIELD",
    "PROVISION_UV",
    "PROVISION_SHARED_HOST",
    "REGISTRY_DIR_NAME",
    "REGISTRY_DIR_ENV",
    "USER_ROOT_ENV",
    "WHEELHOUSE_ENV",
    "PYTHON_ENV",
    "SYNC_TIMEOUT_SECS",
    "HOST_DIR_NAME",
    "UvBuildError",
    "BuildRequest",
    "build_sync_args",
    "containment_report",
    "derive_provision_decl",
    "enumerate_provision_targets",
    "find_host_dir",
    "interpreter_layout",
    "make_fake_interpreter",
    "lock_sha256",
    "registry_root_from_env",
    "ProvisionService",
    "ProvisionLedger",
    "RetryBackoff",
]

logger = logging.getLogger("uv_provision")

PROVISION_FIELD = "provision"
PROVISION_UV = "uv"
PROVISION_SHARED_HOST = "shared-host"
HOST_DIR_NAME = "_host"

REGISTRY_DIR_NAME = "plugin-venvs"
REGISTRY_DIR_ENV = "AGENTOS_PLUGIN_VENVS_DIR"
USER_ROOT_ENV = "AGENTOS_USER_ROOT"
WHEELHOUSE_ENV = "AGENTOS_UV_WHEELHOUSE"
PYTHON_ENV = "UV_PYTHON"

# 单次 uv sync 上限：对齐内核 autoprovision SYNC_TIMEOUT_SECS（冷缓存装
# litellm 级依赖分钟级；超时按失败降级，绝不无限挂住）。
SYNC_TIMEOUT_SECS = 300

# 退避缺省：首败 60s、×2 指数增长、30min 封顶（防重试轰炸的下限语义）。
BACKOFF_BASE_SECS = 60.0
BACKOFF_FACTOR = 2.0
BACKOFF_MAX_SECS = 1800.0

_LEDGER_STATE_LEVEL = {
    "building": logging.INFO,
    "copying": logging.INFO,
    "hit": logging.INFO,
    "failed": logging.WARNING,
}


class UvBuildError(RuntimeError):
    """uv 构建失败（拉起失败/非零退出/超时的统一错误值）。"""


# ── 纯函数：布局 / 契约 / 登记 ────────────────────────────────────────


def interpreter_layout(venv_dir: Path) -> Path:
    """venv 解释器路径（Windows `Scripts/python.exe`，其余 `bin/python`）。"""
    exe = "python.exe" if sys.platform == "win32" else "python"
    return Path(venv_dir) / ("Scripts" if sys.platform == "win32" else "bin") / exe


def make_fake_interpreter(venv_dir: Path) -> Path:
    """造出与真实 uv 产物同构的最小 venv 形态（测试 fixture 用；真实链路另有
    真实 uv 用例兜底）。"""
    venv_dir = Path(venv_dir)
    interp = interpreter_layout(venv_dir)
    interp.parent.mkdir(parents=True, exist_ok=True)
    interp.write_text("", encoding="utf-8")
    (venv_dir / "pyvenv.cfg").write_text(f"home = {venv_dir}\n", encoding="utf-8")
    return interp


def lock_sha256(data: bytes) -> str:
    """缓存键：uv.lock 字节级 sha256（hex）。"""
    return hashlib.sha256(data).hexdigest()


def registry_root_from_env(env: Mapping[str, str]) -> Path | None:
    """登记处落点（内核 user_space 同键序、零回落）：`AGENTOS_PLUGIN_VENVS_DIR`
    显式覆盖 > `<AGENTOS_USER_ROOT>/plugin-venvs`；双缺/空白值=None。"""
    override = (env.get(REGISTRY_DIR_ENV) or "").strip()
    if override:
        return Path(override)
    user_root = (env.get(USER_ROOT_ENV) or "").strip()
    if user_root:
        return Path(user_root) / REGISTRY_DIR_NAME
    return None


def build_sync_args(project_dir: Path, *, wheelhouse: Path | None = None) -> list[str]:
    """构造 `uv sync` 参数（与内核 venv_provision.rs sync_args 同源契约）。

    `--frozen` 恒带：锁真值构建 + 离线模式必 frozen（非 frozen 会为整个
    requires-python 区间重新解析，离线库只有随包解释器单一版本必炸）；
    wheelhouse 在位时追加 `--no-index --find-links <dir>`（只吃随包 wheel）。
    `UV_PROJECT_ENVIRONMENT` 由执行侧以环境变量注入，不入 argv。
    """
    args = ["sync", "--project", str(project_dir), "--frozen"]
    if wheelhouse is not None:
        args += ["--no-index", "--find-links", str(wheelhouse)]
    return args


def find_host_dir(plugin_dir: Path) -> Path | None:
    """从成员插件目录向上探测 `_host` 共享宿主目录（装机树与仓内布局同构：
    `plugins/shared/<member>` → `plugins/shared/_host`）。缺席=None。"""
    pdir = Path(plugin_dir)
    for base in (pdir.parent, pdir.parent.parent):
        candidate = base / HOST_DIR_NAME
        if candidate.is_dir():
            return candidate
    return None


# ── 目标清单：声明派生与枚举（刀5 供给归一/启动屏障的触发面）──────────
#
# 形态假设（任务书授权「形态自定最简可用」）：内核 PluginManifest 为
# deny_unknown_fields 且刀5 禁碰 kernel/，manifest 暂不能携带 `provision`
# 字段（刀1 plugin.json 已注明该键属内核结构增补面）。本派生规则按**既有
# 事实**补齐声明语义：显式 `provision` 字段优先（内核结构增补后声明自动
# 接管，派生规则零改动退役）；缺省 host_group→shared-host、
# pyproject+uv.lock→uv、其余零动作、`_host` 共享宿主恒 uv——与刀4 实测
# 供给面（1 `_host` + 19 独立件建，87 合宿成员免建）逐件对齐。


def derive_provision_decl(
    manifest: Mapping[str, object] | None,
    *,
    has_pyproject: bool,
    has_uv_lock: bool,
    is_host: bool = False,
) -> str | None:
    """单插件供给声明派生（纯函数）：None=零动作（stdlib-only）。

    优先级：manifest 显式 `provision` 字段（未知取值原样返回，由调用方按
    ProvisionService 的失败语义上报）> host_group→shared-host（合宿成员
    永不单独建）> `_host` 共享宿主恒 uv（合宿全体 spawn 的前置）>
    pyproject+uv_lock→uv（有依赖契约即需构建）。缺 uv.lock 的 pyproject
    插件不派生（构建契约=uv.lock 唯一依赖契约，禁默默 pip install）。
    """
    if manifest is not None:
        explicit = manifest.get(PROVISION_FIELD)
        if explicit is not None:
            return str(explicit)
        if manifest.get("host_group"):
            return PROVISION_SHARED_HOST
    if is_host:
        return PROVISION_UV
    if has_pyproject and has_uv_lock:
        return PROVISION_UV
    return None


def enumerate_provision_targets(
    plugins_dir: Path,
    *,
    listdir: Callable[[Path], list[str]] | None = None,
    stat_isdir: Callable[[Path], bool] | None = None,
) -> list[tuple[str, Path, str | None]]:
    """枚举供给目标（有序）：`[("_host", dir, decl), ...]`。

    顺序即供给顺序：`_host` 恒首个（合宿全体 spawn 的前置，其 venv 就绪
    先于一切 shared-host 校验）；其余按目录名排序。定深一级——dsh_adapter
    存在自嵌套 node_modules junction，递归会挂死（刀4 巡逻同判）。无
    plugin.json 且非 `_host` 的目录跳过（非插件）。
    """
    plugins_dir = Path(plugins_dir)
    read_names = listdir or (lambda d: list(os.listdir(d)))
    is_dir = stat_isdir or (lambda p: p.is_dir())
    targets: list[tuple[str, Path, str | None]] = []
    for name in sorted(read_names(plugins_dir)):
        pdir = plugins_dir / name
        try:
            if not is_dir(pdir):
                continue
        except OSError:
            continue
        manifest: dict | None = None
        if name != HOST_DIR_NAME:
            manifest_path = pdir / "plugin.json"
            if not manifest_path.is_file():
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                manifest = None
        decl = derive_provision_decl(
            manifest,
            has_pyproject=(pdir / "pyproject.toml").is_file(),
            has_uv_lock=(pdir / "uv.lock").is_file(),
            is_host=(name == HOST_DIR_NAME),
        )
        targets.append((name, pdir, decl))
    # `_host` 恒首位（合宿全体 spawn 的前置）；其余按目录名稳定排序
    targets.sort(key=lambda t: (t[0] != HOST_DIR_NAME, t[0]))
    return targets


# ── 自包含校验（配方 §4⑥ 口径）──────────────────────────────────────


def _is_reparse_point(path: Path) -> bool:
    """junction/symlink 判定（Windows reparse point / posix symlink）。

    用 lstat 取链接自身属性——stat 会跟随 reparse point 拿到目标的属性，
    junction 特征位将不可见。
    """
    if path.is_symlink():
        return True
    if sys.platform == "win32":
        try:
            st = path.lstat()
        except OSError:
            return False
        reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        return bool(st.st_file_attributes & reparse)
    return False


def _under_any(path_str: str, roots: list[str]) -> bool:
    try:
        target = Path(path_str).resolve()
    except OSError:
        return False
    for root in roots:
        try:
            resolved_root = Path(root).resolve()
        except OSError:
            continue
        if target == resolved_root or resolved_root in target.parents:
            return True
    return False


def _site_packages_dirs(venv_dir: Path) -> list[Path]:
    found = [
        d
        for d in (
            venv_dir / "Lib" / "site-packages",
            *venv_dir.glob("lib/python*/site-packages"),
        )
        if d.is_dir()
    ]
    return found


def containment_report(
    venv_dir: Path,
    *,
    python_roots: list[str] | None = None,
    editable_roots: list[str] | None = None,
) -> dict:
    """venv 自包含校验报告（§4⑥ 口径：junction 归零 + pyvenv.cfg home +
    SDK editable 指向零主仓路径引用）。

    根集（python_roots=包内 prereqs/python；editable_roots=安装树 sdk/src）
    未提供时对应项 `ok=None`（无法判定，报告中显式注明，不静默给真值）。
    结构性缺口（pyvenv.cfg 缺失/无 home 行）恒 `ok=False`。
    """
    venv_dir = Path(venv_dir)
    junction_free = {"checked": True, "ok": not _is_reparse_point(venv_dir)}

    home_value: str | None = None
    cfg = venv_dir / "pyvenv.cfg"
    if cfg.is_file():
        for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().lower().startswith("home"):
                home_value = line.partition("=")[2].strip()
                break
    if not home_value:
        python_home = {
            "checked": True,
            "ok": False,
            "home": None,
            "reason": "pyvenv.cfg 缺失或无 home 行（venv 产物残缺）",
        }
    elif python_roots:
        ok = _under_any(home_value, python_roots)
        python_home = {
            "checked": True,
            "ok": ok,
            "home": home_value,
            "reason": None
            if ok
            else (
                f"pyvenv.cfg home 不在允许根集内（疑似主仓路径引用）: "
                f"{Path(home_value).as_posix()}（允许: {python_roots}）"
            ),
        }
    else:
        python_home = {
            "checked": False,
            "ok": None,
            "home": home_value,
            "reason": "python_roots 未提供（包内 prereqs/python 口径需部署侧注入），无法判定",
        }

    refs: list[str] = []
    for sp in _site_packages_dirs(venv_dir):
        for pth in sorted(sp.glob("__editable__*.pth")):
            for line in pth.read_text(encoding="utf-8", errors="replace").splitlines():
                candidate = line.strip()
                if not candidate or candidate.startswith(("#", "import ")):
                    continue
                refs.append(candidate)
    if editable_roots:
        offenders = [r for r in refs if not _under_any(r, editable_roots)]
        editable_refs = {
            "checked": True,
            "ok": not offenders,
            "refs": [Path(r).as_posix() for r in refs],
            "offenders": [Path(r).as_posix() for r in offenders],
            "reason": None if not offenders else "SDK editable 引用越界（禁主仓路径）",
        }
    elif refs:
        editable_refs = {
            "checked": False,
            "ok": None,
            "refs": [Path(r).as_posix() for r in refs],
            "offenders": [],
            "reason": "editable_roots 未提供，无法判定引用归属",
        }
    else:
        editable_refs = {
            "checked": True,
            "ok": True,
            "refs": [],
            "offenders": [],
            "reason": None,
        }

    return {
        "venv_dir": str(venv_dir),
        "junction_free": junction_free,
        "python_home": python_home,
        "editable_refs": editable_refs,
    }


def containment_violation(report: dict) -> str | None:
    """从报告中提取阻断性违例（None=不阻断）。结构性缺失/junction/越界引用
    均阻断；根集未给导致的 `ok=None` 不阻断（报告显式注明，非静默）。"""
    if report["junction_free"]["ok"] is False:
        return f"venv 根为 junction/symlink（禁寄生，2026-11-09 裁定）: {report['venv_dir']}"
    ph = report["python_home"]
    if ph["ok"] is False:
        return f"pyvenv.cfg 校验不过: {ph['reason']}"
    er = report["editable_refs"]
    if er["ok"] is False:
        return f"SDK editable 引用越界: {er['offenders']}"
    return None


def _remove_venv_path(path: Path) -> None:
    """删除 venv 落点；junction/symlink 只解链不穿透目标（junction 递归删会
    穿仓——配方 §4⑥ 红线）。"""
    if path.is_symlink() or _is_reparse_point(path):
        # 只解链（unlink → rmdir 兜底），递归删会穿透目标——配方 §4⑥ 红线
        for attempt in (path.unlink, path.rmdir):
            try:
                attempt()
                return
            except OSError:
                continue
        logger.warning("uv_provision: 链接落点删除失败（留痕不阻断）: %s", path)
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


# ── 可观测面：四态账本（日志 + 可查询，可重放）───────────────────────


class ProvisionLedger:
    """供给事件账本：building/copying/hit/failed 四态追加记录（带时钟戳与
    上下文字段），按插件可查询。记录即日志。"""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._events: list[dict] = []

    def record(self, plugin_id: str, state: str, **fields) -> dict:
        entry = {"plugin_id": plugin_id, "state": state, "at": self._clock(), **fields}
        self._events.append(entry)
        logger.log(
            _LEDGER_STATE_LEVEL.get(state, logging.INFO),
            "uv_provision: %s %s%s",
            plugin_id,
            state,
            "".join(f" {k}={v}" for k, v in fields.items()),
        )
        return entry

    def events(self, plugin_id: str | None = None) -> list[dict]:
        if plugin_id is None:
            return list(self._events)
        return [e for e in self._events if e["plugin_id"] == plugin_id]


# ── 失败退避（fake clock 注入，时序可测）─────────────────────────────


class RetryBackoff:
    """按插件 id 的指数退避：连败 n 次窗口 = base × factor^(n-1)，封顶 max。"""

    def __init__(
        self,
        base_seconds: float = BACKOFF_BASE_SECS,
        factor: float = BACKOFF_FACTOR,
        max_seconds: float = BACKOFF_MAX_SECS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.base = base_seconds
        self.factor = factor
        self.max_seconds = max_seconds
        self._clock = clock
        self._failures: dict[str, int] = {}
        self._next_retry: dict[str, float] = {}

    def record_failure(self, plugin_id: str) -> float:
        attempts = self._failures.get(plugin_id, 0) + 1
        self._failures[plugin_id] = attempts
        window = min(self.base * (self.factor ** (attempts - 1)), self.max_seconds)
        self._next_retry[plugin_id] = self._clock() + window
        return window

    def can_retry(self, plugin_id: str) -> bool:
        return self.seconds_until_retry(plugin_id) <= 0.0

    def seconds_until_retry(self, plugin_id: str) -> float:
        scheduled = self._next_retry.get(plugin_id)
        if scheduled is None:
            return 0.0
        return max(0.0, scheduled - self._clock())


# ── 构建执行体（注入缝：默认真 uv，测试注入替身）─────────────────────


@dataclass(frozen=True)
class BuildRequest:
    """单次构建请求：program=uv 可执行；argv=sync 参数（不含 program）；
    env=完整子进程环境（含 UV_PROJECT_ENVIRONMENT 重定向）。"""

    program: str
    argv: list[str]
    env: dict[str, str]
    project_dir: str
    target_dir: str
    timeout_secs: float


def _default_runner(request: BuildRequest) -> None:
    """真 uv 执行：失败/超时抛 UvBuildError（含 stderr 摘要）。"""
    try:
        proc = subprocess.run(
            [request.program, *request.argv],
            env=request.env,
            cwd=request.project_dir,
            capture_output=True,
            timeout=request.timeout_secs,
            check=False,  # 退出码自检（错误转 UvBuildError，非 assert 语义）
        )
    except subprocess.TimeoutExpired as exc:
        raise UvBuildError(f"uv sync 超时（>{request.timeout_secs:.0f}s）: {request.project_dir}") from exc
    except OSError as exc:
        raise UvBuildError(f"uv 进程拉起失败（uv 是否在 PATH？）: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip()
        raise UvBuildError(f"uv sync 失败（exit {proc.returncode}）: {detail[-2000:]}")


# ── 服务本体 ─────────────────────────────────────────────────────────


class ProvisionService:
    """venv 供给服务：manifest `provision` 字段驱动的单一供给主体。

    注入缝：`env`（登记处/wheelhouse/UV_PYTHON 解析源；缺省 os.environ）、
    `runner`（构建执行体；缺省真 uv）、`backoff`、`clock`（时序可测）、
    `uv_path`（包内 uv.exe 注入点；缺省 PATH 的 uv）、`python_roots`/
    `editable_roots`（§4⑥ 校验根集；缺省按部署形态推导）。
    """

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        runner: Callable[[BuildRequest], None] | None = None,
        backoff: RetryBackoff | None = None,
        clock: Callable[[], float] = time.monotonic,
        timeout_secs: float = SYNC_TIMEOUT_SECS,
        uv_path: str | None = None,
        python_roots: list[str] | None = None,
        editable_roots: list[str] | None = None,
    ) -> None:
        self._env = dict(env) if env is not None else dict(os.environ)
        self._runner = runner if runner is not None else _default_runner
        self._backoff = backoff if backoff is not None else RetryBackoff(clock=clock)
        self._clock = clock
        self._timeout_secs = timeout_secs
        self._uv_path = uv_path
        self._python_roots = list(python_roots) if python_roots is not None else None
        self._editable_roots = list(editable_roots) if editable_roots is not None else None
        self.ledger = ProvisionLedger(clock)

    # ── 查询面（契约5：状态可查询）──────────────────────────────

    def status(self, plugin_id: str | None = None) -> dict:
        if plugin_id is not None:
            events = self.ledger.events(plugin_id)
            return {
                "plugin_id": plugin_id,
                "states": [e["state"] for e in events],
                "events": events,
            }
        aggregated: dict[str, dict] = {}
        for entry in self.ledger.events():
            item = aggregated.setdefault(
                entry["plugin_id"], {"plugin_id": entry["plugin_id"], "states": [], "events": []}
            )
            item["states"].append(entry["state"])
            item["events"].append(entry)
        return aggregated

    # ── 供给主流程 ──────────────────────────────────────────────

    def provision(
        self,
        plugin_id: str,
        plugin_dir: Path,
        *,
        decl_override: str | None = None,
    ) -> dict:
        """供给一个插件的 venv。

        `decl_override`：批量触发面（uv_provision_batch，刀5）传入的派生
        声明——派生层已按「显式字段 > 事实」定序，服务面不再重读 manifest
        （缺省 None=服务面原语义：读 plugin.json 的 provision 字段驱动）。
        """
        plugin_dir = Path(plugin_dir)
        try:
            return self._provision_inner(plugin_id, plugin_dir, decl_override)
        except Exception as exc:  # 服务边界：错误转结构化结果（记录+返回，不吞）
            logger.exception("uv_provision: %s 供给未预期异常", plugin_id)
            return self._fail(plugin_id, f"插件 {plugin_id} 供给未预期异常: {exc!r}")

    def _fail(self, plugin_id: str, error: str, **extra) -> dict:
        self.ledger.record(plugin_id, "failed", error=error, **extra)
        return {"outcome": "failed", "plugin_id": plugin_id, "error": error, **extra}

    def _provision_inner(
        self,
        plugin_id: str,
        plugin_dir: Path,
        decl_override: str | None = None,
    ) -> dict:
        if plugin_id == HOST_DIR_NAME:
            # `_host` 共享宿主目录无 plugin.json（它不是插件，是合宿共享 venv
            # 的宿主本体）：供给声明恒 uv（与 derive_provision_decl 的
            # is_host 派生同判），构建契约仍=目录内 uv.lock（缺失照旧拒构建）。
            decl = PROVISION_UV
        elif decl_override is not None:
            decl = decl_override
        else:
            manifest_path = plugin_dir / "plugin.json"
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                return self._fail(plugin_id, f"插件 {plugin_id} 的 plugin.json 不可读: {exc}")

            decl = manifest.get(PROVISION_FIELD)
        if decl is None:
            logger.info("uv_provision: %s 无 provision 声明（stdlib-only 零动作）", plugin_id)
            return {"outcome": "noop", "plugin_id": plugin_id}
        if decl == PROVISION_SHARED_HOST:
            return self._provision_shared_host(plugin_id, plugin_dir)
        if decl != PROVISION_UV:
            return self._fail(
                plugin_id,
                f"插件 {plugin_id} 的 provision 声明值未知: {decl!r}（允许: uv | shared-host）",
            )
        return self._provision_uv(plugin_id, plugin_dir)

    # ── 合宿免建（契约3）────────────────────────────────────────

    def _provision_shared_host(self, plugin_id: str, plugin_dir: Path) -> dict:
        host = find_host_dir(plugin_dir)
        if host is None:
            return self._fail(
                plugin_id,
                f"插件 {plugin_id} 声明 shared-host 但未找到 _host 共享宿主目录（合宿成员永不单独建 venv）",
            )
        host_venv = host / ".venv"
        if not interpreter_layout(host_venv).is_file():
            return self._fail(
                plugin_id,
                f"插件 {plugin_id} 声明 shared-host 但共享宿主 venv 不在位: {host_venv}"
                "（HOST_VENV_MISSING；合宿成员永不单独建 venv）",
            )
        logger.info("uv_provision: %s 合宿成员免建（共享 venv 在位 %s）", plugin_id, host)
        return {
            "outcome": "shared_host_ok",
            "plugin_id": plugin_id,
            "host_dir": str(host),
        }

    # ── 缓存键化供给（契约2/4）──────────────────────────────────

    def _provision_uv(self, plugin_id: str, plugin_dir: Path) -> dict:
        target = plugin_dir / ".venv"

        registry = registry_root_from_env(self._env)
        if registry is None:
            return self._fail(
                plugin_id,
                f"插件 {plugin_id} 供给失败：用户空间登记处不可用（{REGISTRY_DIR_ENV}/{USER_ROOT_ENV} 均未设，零回落）",
            )

        lock = plugin_dir / "uv.lock"
        if not lock.is_file():
            return self._fail(
                plugin_id,
                f"插件 {plugin_id} 供给失败：uv.lock 缺失，拒构建（唯一依赖契约，禁默默 pip install）: {plugin_dir}",
            )
        cache_key = lock_sha256(lock.read_bytes())
        key_dir = registry / plugin_id / cache_key

        # 幂等短路：venv 在位且无漂移证据 → 零动作。漂移证据=登记处有本插件
        # 历史键而现键不在册（lock 变更后重建是契约要求，不得被短路吞掉）。
        if interpreter_layout(target).is_file() and not self._drift_proven(registry, plugin_id, cache_key):
            logger.info("uv_provision: %s venv 已在（幂等零动作）", plugin_id)
            return {"outcome": "present", "plugin_id": plugin_id, "venv_dir": str(target)}

        if interpreter_layout(key_dir).is_file():
            self.ledger.record(plugin_id, "hit", cache_key=cache_key, source=str(key_dir))
            copy_report = self._copy_out(plugin_id, plugin_dir, key_dir, cache_key)
            if copy_report is None:
                return self._last_failure(plugin_id)
            return {
                "outcome": "hit",
                "plugin_id": plugin_id,
                "cache_key": cache_key,
                "venv_dir": str(target),
                "source": str(key_dir),
                "containment": copy_report,
            }

        if not self._backoff.can_retry(plugin_id):
            remaining = self._backoff.seconds_until_retry(plugin_id)
            return self._fail(
                plugin_id,
                f"插件 {plugin_id} 处于退避窗（上次构建失败后 {remaining:.0f}s 内不重试，防轰炸）",
                cache_key=cache_key,
            )

        wheelhouse_raw = (self._env.get(WHEELHOUSE_ENV) or "").strip()
        wheelhouse = Path(wheelhouse_raw) if wheelhouse_raw else None
        request = BuildRequest(
            program=self._uv_path or "uv",
            argv=build_sync_args(plugin_dir, wheelhouse=wheelhouse),
            env={**self._env, "UV_PROJECT_ENVIRONMENT": str(key_dir)},
            project_dir=str(plugin_dir),
            target_dir=str(key_dir),
            timeout_secs=self._timeout_secs,
        )
        self.ledger.record(plugin_id, "building", cache_key=cache_key, target=str(key_dir))
        try:
            self._runner(request)
        except UvBuildError as exc:
            # 半成品绝不入册（残缺缓存=半供给伪装，装机三犯实证形态）
            _remove_venv_path(key_dir)
            self._backoff.record_failure(plugin_id)
            return self._fail(plugin_id, f"插件 {plugin_id} 构建失败: {exc}", cache_key=cache_key)

        self._cleanup_stale_keys(registry, plugin_id, cache_key)
        self.ledger.record(plugin_id, "copying", source=str(key_dir), target=str(target))
        copy_report = self._copy_out(plugin_id, plugin_dir, key_dir, cache_key)
        if copy_report is None:
            return self._last_failure(plugin_id)
        return {
            "outcome": "built",
            "plugin_id": plugin_id,
            "cache_key": cache_key,
            "venv_dir": str(target),
            "containment": copy_report,
        }

    def _last_failure(self, plugin_id: str) -> dict:
        """账本里最近一次 failed 事件即为结构化失败结果（copy/校验链失败时复用）。"""
        for entry in reversed(self.ledger.events(plugin_id)):
            if entry["state"] == "failed":
                return {
                    "outcome": "failed",
                    "plugin_id": plugin_id,
                    "error": entry.get("error", "供给失败"),
                    **{k: v for k, v in entry.items() if k not in ("plugin_id", "state", "at", "error")},
                }
        return {"outcome": "failed", "plugin_id": plugin_id, "error": "供给失败"}

    def _copy_out(self, plugin_id: str, plugin_dir: Path, key_dir: Path, cache_key: str) -> dict | None:
        """登记处 → 安装目录实体拷贝 + §4⑥ 自包含校验。违例=清目标+失败结果
        （返回 None），零 junction 保证在拷贝语义内天然成立。"""
        target = plugin_dir / ".venv"
        if target.exists():
            _remove_venv_path(target)
        shutil.copytree(key_dir, target)
        report = containment_report(
            target,
            python_roots=self._resolve_python_roots(),
            editable_roots=self._resolve_editable_roots(plugin_dir),
        )
        violation = containment_violation(report)
        if violation is not None:
            _remove_venv_path(target)
            # 违例产物不得留缓存（毒化后续命中）；同构建失败语义计入退避。
            _remove_venv_path(key_dir)
            self._backoff.record_failure(plugin_id)
            self._fail(
                plugin_id,
                f"插件 {plugin_id} 供给自包含校验失败（§4⑥ 口径）: {violation}",
                cache_key=cache_key,
                containment=report,
            )
            return None
        return report

    def _drift_proven(self, registry: Path, plugin_id: str, current_key: str) -> bool:
        """登记处有本插件历史键而现键不在册 = lock 已变更（漂移已证实）。"""
        base = registry / plugin_id
        if not base.is_dir():
            return False
        names = {child.name for child in base.iterdir()}
        return bool(names) and current_key not in names

    def _cleanup_stale_keys(self, registry: Path, plugin_id: str, current: str) -> None:
        base = registry / plugin_id
        if not base.is_dir():
            return
        for child in base.iterdir():
            if child.name != current:
                logger.info("uv_provision: %s 旧缓存键清理: %s", plugin_id, child)
                _remove_venv_path(child)

    # ── §4⑥ 根集推导（部署形态缺省，可注入覆盖）────────────────

    def _resolve_python_roots(self) -> list[str] | None:
        if self._python_roots is not None:
            return self._python_roots
        uv_python = (self._env.get(PYTHON_ENV) or "").strip()
        if uv_python:
            return [str(Path(uv_python).parent)]
        return None

    def _resolve_editable_roots(self, plugin_dir: Path) -> list[str] | None:
        if self._editable_roots is not None:
            return self._editable_roots
        # 布局推导：plugins/shared/<id> → <根>/plugins/sdk/src；仓内布局与
        # 装机树（resources/plugins/sdk/src，配方 §4⑥ 安装仓口径）同构。
        return [str(plugin_dir.parent.parent / "sdk" / "src")]
