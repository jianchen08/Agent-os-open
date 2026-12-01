"""工作空间服务。"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

# 裸名 models = 本目录 models.py（插件目录已入 sys.path）；全名 workspace.models
# 在合宿平铺环境下被非包同名模块遮蔽 → 成员装载失败 fail-fast 拖垮 light 组
from models import Workspace

logger = logging.getLogger(__name__)


class WorktreeRelocateHintMissingError(RuntimeError):
    """worktree 死路径重定位 hint 点查显式失败（拒绝猜测，2026-12-01 用户裁定）。

    触发：无 hint（调用方契约缺口）/ 点查读面未注入 / 点查行无可映射
    worktree 元数据（行不存在、plain 行、缺坐标行、形状异常行）。语义 =
    显式失败——不降级全量扫描、不产出猜测映射；message 面向业务信封可直读。
    """


def _relative_under(target: Path, root_dir: str) -> Path | None:
    """target 位于 root_dir 之下时返回其相对路径，否则 None。

    两侧路径同源（agent 注入的 workspace 与 ws_meta.path 同一产出链），
    字符串形态一致，做精确前缀匹配即可，不做大小写猜测。
    """
    try:
        rel = target.relative_to(root_dir)
    except ValueError:
        return None
    return rel if str(rel) not in ("", ".") else None


def resolve_meta_workspace_path(meta: dict) -> str | None:
    """从 ws_meta 形态字典解析可用工作区坐标。

    worktree 模式：副本目录存在返回副本（运行中任务的真实工作区）；副本已删
    （合并清理）而 project_root 存在 → 返回 project_root（合并目标，产物所在
    地）。其余模式取 path。
    """
    path = str(meta.get("path") or "")
    if not path:
        return None
    if meta.get("mode") == "worktree":
        project_root = str(meta.get("project_root") or "")
        if project_root and not Path(path).is_dir() and Path(project_root).is_dir():
            return project_root
    return path

# ── GAP-1 统一：state 聚合读取器（on_load 注入）──
# 约定签名：``() -> list[dict]``（sync 或 async，管道 state 聚合行，行为扁平点号键
# 如 {"pipeline_id": ..., "task.scope": ..., "lineage.parent_pipeline_id": ...}）。
# None = 未注入（读面缺失即无坐标，如实 no_workspace，无兜底通道）。
_state_reader: Any = None


def set_state_reader(reader: Any) -> None:
    """注入 state 聚合读取器（on_load 经 pipeline-state capability）。

    换 reader 即失效行缓存：TTL 窗内行是旧 reader 的派生物，测试/热换注入
    新 reader 后不得复用旧行。
    """
    global _state_reader, _state_rows_cache  # noqa: PLW0603
    _state_reader = reader
    _state_rows_cache = None
    _resolve_cache.clear()  # 行源换即解析结果派生源换：解析缓存一并失效


def _get_state_reader() -> Any:
    """获取 state 聚合读取器（None = 未注入）。"""
    return _state_reader


# 打开链路读放大消除（2026-11-30 装机实测）：reader() 是全量聚合读，单次
# 成本随库体量增长（装机库 1.7GB 实测内核全量聚合 3.1~3.3s、单请求 4.2~6.8s）——
# 文件打开的坐标解析与死路径重定位、文件树每层请求都触发，用户点击后长时间
# 无反馈的直接放大器。TTL 窗口内重复解析复用同一份行。
#
# TTL=300s（2026-12-01 装机实测裁定）：用户树浏览/打开操作间隔远超 5s，短
# TTL 在慢聚合面形同虚设（每次操作都全量重扫）。代价：worktree 合并后旧
# 路径重定位存在 ≤5min 盲窗（缓存行滞后于 ws_meta 写入）——合并动作低频、
# 旧路径点击多为历史卡片，两害相权取其轻；升级条件=用户报障「合并后打开
# 旧文件失败」频次上升（届时给合并步骤挂显式失效钩子）。
# 坐标解析主路径走点查（set_state_point_reader，O(1) 不随库增长），本缓存
# 只兜底点查缺席场景（resolve_workspace_from_state 的 else 分支全量读）；
# worktree 死路径重定位只走单行点查，不消费本缓存。
# 窗口内新写坐标最多延迟一个 TTL
# 生效——打开/浏览是读面非状态权威面，可接受。
_STATE_ROWS_TTL_SECS = 300.0
_state_rows_cache: tuple[float, list[dict[str, Any]]] | None = None

# 点查 reader（内核 pipeline-state.get）：按 pipeline_id 取单行，成本只随
# 请求行数增长（装机实测单管道 ~30ms vs 全量聚合 3.1~3.3s）。resolve 主路径
# 优先走它；未注入（旧内核/测试）回退全量缓存行。
_state_point_reader: Any = None


def set_state_point_reader(reader: Any) -> None:
    """注入 state 点查读取器（on_load 经 pipeline-state.get）。

    按 pipeline_id 取单行——内核按 id 索引点查，不随库内管道总数增长。
    点查失败按无坐标处理，不回退全量（内核不可达时全量同样不可达，避免
    失败场景放大为双倍超时）。
    """
    global _state_point_reader  # noqa: PLW0603
    _state_point_reader = reader
    _resolve_cache.clear()  # 点查源换即解析结果派生源换：解析缓存一并失效


def _get_state_point_reader() -> Any:
    """获取 state 点查读取器（None = 未注入）。"""
    return _state_point_reader


# ── 坐标解析结果缓存（d8c9c65ca636）：点查之上再省稳态重复查询 ──
# 坐标键写入形态是「出生即写、之后几乎不变」，而解析是高频动作（每层展开、
# 每次文件操作都过一次 插件→capability→内核→SQLite 主键点查 ~30ms）。数据
# 没变，答案不该重算：进程内缓存 pipeline_id → (path, owner, is_task_row)，
# state 仍是单一真相源（缓存是带失效钩子的派生物）。失效三钩：
# ① 按需失效（主）：命中后 is_dir 活性校验（~0.1ms），死路径即失效重解析
#   （worktree 合并删副本 → 下次解析重定位到 project_root，零盲窗，优于纯
#   TTL 的窗内死路径盲区）；② TTL 窗口（次）：覆盖坐标被改且新目录也在的
#   罕见场景（restore 类）；③ 换 reader 注入即清（派生源换）。
# 只缓存坐标指向活目录的条目：空坐标（任务未写坐标的暂态）与死坐标（工作
# 区已消失）不缓存——前者缓存住会让出生后首解析死在旧空值上，后者防负缓存。
_RESOLVE_TTL_SECS = 300.0
_resolve_cache: dict[str, tuple[float, tuple[str, str, bool]]] = {}


def clear_resolve_cache() -> None:
    """清坐标解析结果缓存（测试/换 reader 注入钩子共用）。"""
    _resolve_cache.clear()


async def _resolve_cache_get(pipeline_id: str) -> tuple[str, str, bool] | None:
    """读解析缓存：TTL 窗内且坐标仍指活目录才命中（按需失效主钩在此）。"""
    entry = _resolve_cache.get(pipeline_id)
    if entry is None:
        return None
    ts, value = entry
    if time.monotonic() - ts >= _RESOLVE_TTL_SECS:
        _resolve_cache.pop(pipeline_id, None)
        return None
    path = value[0]
    if not await asyncio.to_thread(Path(path).is_dir):
        _resolve_cache.pop(pipeline_id, None)
        return None
    return value


async def _resolve_cache_put(pipeline_id: str, value: tuple[str, str, bool]) -> None:
    """写解析缓存：仅坐标指向活目录的条目入缓存（死/空坐标不缓存）。"""
    path = value[0]
    if not path or not await asyncio.to_thread(Path(path).is_dir):
        return
    _resolve_cache[pipeline_id] = (time.monotonic(), value)


# 坐标解析所需行键集合（pipeline-state.get 点查 keys）：归属闸与坐标兜底链的
# 全部消费键；pipeline_id 由内核 get 处理器恒随行注入，无需请求。键经内核
# export 白名单过滤（STATE_BASELINE_KEYS + 插件 export_fields 并集），坐标键
# 由 workspace_lifecycle/tasks 域声明出口（装机 P 响应实测行含全集合）。
_WORKSPACE_ROW_KEYS = (
    "task.ws_meta",
    "ws_meta",
    "workspace",
    "task.submitted_by",
    "task.id",
)


async def _get_state_rows_cached() -> list[dict[str, Any]] | None:
    """state 聚合行 TTL 缓存读取（窗口内复用，未注入/非 list 不缓存）。

    时间戳取聚合完成时点而非函数入口——聚合本身可能耗时长于 TTL（装机
    实测 3.1~3.3s vs 旧 5s TTL，入口时间戳使缓存写入即已过期，连续请求
    反复触发全量扫描，2026-12-01 装机连发实测 burst4 距缓存写入 0.9s 仍
    miss）。
    """
    global _state_rows_cache  # noqa: PLW0603
    cached = _state_rows_cache
    if cached is not None and time.monotonic() - cached[0] < _STATE_ROWS_TTL_SECS:
        return cached[1]
    reader = _get_state_reader()
    if reader is None:
        return None
    rows = reader()
    if asyncio.iscoroutine(rows):
        rows = await rows
    if not isinstance(rows, list):
        return None
    _state_rows_cache = (time.monotonic(), rows)  # 完成时点：慢聚合不再自我失效
    return rows

# 全局单例
_workspace_service: WorkspaceService | None = None


def get_workspace_service() -> WorkspaceService:
    """获取全局工作空间服务单例。"""
    global _workspace_service  # noqa: PLW0603
    if _workspace_service is None:
        _workspace_service = WorkspaceService()
    return _workspace_service


def reset_workspace_service() -> None:
    """重置全局单例（测试用）。"""
    global _workspace_service  # noqa: PLW0603
    _workspace_service = None
    clear_resolve_cache()


class WorkspaceService:
    """工作空间服务（纯内存版）。"""

    def __init__(self) -> None:
        self._workspaces: dict[str, Workspace] = {}

    async def get_or_create_workspace(
        self,
        container_task_id: str,
        session_id: str = "",
        title: str = "",
        description: str = "",
    ) -> Workspace:
        """获取或创建工作空间。"""
        ws = self._workspaces.get(container_task_id)
        if ws:
            return ws

        workspace = Workspace(
            container_task_id=container_task_id,
            session_id=session_id,
            title=title or f"工作空间-{container_task_id[:8]}",
            description=description,
        )

        self._workspaces[container_task_id] = workspace
        logger.info(
            "[WorkspaceService] 创建工作空间 | id=%s | container_task_id=%s",
            workspace.id,
            container_task_id,
        )
        return workspace

    async def get_workspace(self, container_task_id: str) -> Workspace | None:
        """获取工作空间。"""
        return self._workspaces.get(container_task_id)

    async def list_artifacts_by_workspace(
        self,
        container_task_id: str,
    ) -> dict[str, Any]:
        """聚合工作空间下所有制品。"""
        ws = self._workspaces.get(container_task_id)
        if not ws:
            return {"items": [], "total": 0}

        # 延迟导入避免循环依赖
        from artifacts.artifact_service import get_artifact_service  # noqa: PLC0415

        artifact_service = get_artifact_service()

        items: list[dict[str, Any]] = []

        task_ids = await self._get_child_task_ids(container_task_id)
        # 包含容器任务自身
        task_ids.add(container_task_id)

        for task_id in task_ids:
            result = await artifact_service.list_artifacts_by_task(task_id, limit=100)
            items.extend(result["items"])

        return {"items": items, "total": len(items)}

    async def resolve_workspace_from_state(self, pipeline_id: str) -> tuple[str, str, bool]:
        """按 pipeline_id 从 state 聚合行解析工作区坐标与任务归属（非任务管道关联通道）。

        主路径走点查 reader（pipeline-state.get，O(1) 不随库增长——装机
        1.7GB 库实测全量聚合 3.1~3.3s/次 vs 单管道点查 ~30ms，文件树每层
        展开都走本解析，全量扫描是加载慢的直接放大器）；点查未注入（旧
        内核/测试）回退全量 TTL 缓存行。解析结果再进进程内缓存（d8c9c65ca636）：
        命中条件 = TTL 窗内且坐标仍指活目录；死路径按需失效重解析（worktree
        合并删副本零盲窗）；死/空坐标不回填（防负缓存）；换 reader 即清。

        Returns:
            ``(workspace_path, owner_sub, is_task_row)``——owner 为同行
            ``task.submitted_by``（任务归属权威字段，task_submit 出生协议写全；
            会话投影行无该键 → 空串）。is_task_row 标记命中行是否携带任务身份
            （``task.id`` / ``task.submitted_by`` / ``task.ws_meta`` 任一在场）：
            归属闸只对任务行要求 submitted_by；会话行（无任何任务身份标记）
            坐标即服务端 state 真值，不构成缺归属。单次读取同源返回，避免
            二次读行的归属错位。
        """
        cached = await _resolve_cache_get(pipeline_id)
        if cached is not None:
            return cached
        parsed: tuple[str, str, bool] = ("", "", False)
        try:
            point = _get_state_point_reader()
            if point is not None:
                rows = await point(pipeline_id, list(_WORKSPACE_ROW_KEYS))
                for row in rows or []:
                    got = self._parse_row_coords(row, pipeline_id)
                    if got is not None:
                        parsed = got
                        break
            else:
                rows = await _get_state_rows_cached()
                if isinstance(rows, list):
                    for row in rows:
                        got = self._parse_row_coords(row, pipeline_id)
                        if got is not None:
                            parsed = got
                            break
        except Exception as exc:  # noqa: BLE001 — 解析失败按无坐标处理（无兜底通道）
            logger.warning(
                "[WorkspaceService] state 行工作区解析失败 | pipeline=%s | err=%s",
                pipeline_id,
                exc,
            )
        await _resolve_cache_put(pipeline_id, parsed)
        return parsed

    @staticmethod
    def _parse_row_coords(row: Any, pipeline_id: str) -> tuple[str, str, bool] | None:
        """单行坐标解析（点查/全量两通道共用）：pipeline_id 不匹配返回 None
        （继续找下一行），匹配则按 task.ws_meta → ws_meta → workspace 兜底链
        返回 (path, owner, is_task_row)，命中行无工作区键返回 ("", owner,
        is_task_row)。
        """
        if not isinstance(row, dict):
            return None
        if str(row.get("pipeline_id") or "") != pipeline_id:
            return None
        owner = str(row.get("task.submitted_by") or "")
        is_task_row = bool(row.get("task.id") or owner or row.get("task.ws_meta"))
        for key in ("task.ws_meta", "ws_meta"):
            meta = row.get(key)
            if not isinstance(meta, dict):
                continue
            path = resolve_meta_workspace_path(meta)
            if path:
                return path, owner, is_task_row
        ws = row.get("workspace")
        if isinstance(ws, str) and ws:
            return ws, owner, is_task_row
        return "", owner, is_task_row

    async def resolve_merged_worktree_target(
        self, path: str, hint_pipeline_id: str | None = None
    ) -> str | None:
        """已合并 worktree 的死路径重定位：路径落在某任务 worktree 副本内
        → project_root + 相对后缀。

        worktree 任务合并后副本即删，任务过程中产出的绝对路径（工具结果/
        文件卡片）随之失效；state 行的 worktree 元数据（ws_meta / task.ws_meta）
        合并后仍持久，是重定位真值源。仅匹配绝对路径。

        点查单源：hint_pipeline_id 指向的 state 行是唯一判定依据——按 id 单行
        点查。行含可映射 worktree 元数据 → 返回 project_root + 相对后缀；行可
        判定而 target 在副本外 → 确定性 None；行不可判定（不存在 / plain / 缺
        坐标 / 形状异常）→ 抛 WorktreeRelocateHintMissingError；无 hint / 点查
        读面未注入 → 同类显式失败；点查调用抛错 → 原样传播（调用方翻译为业务
        失败信封）。不做全量聚合扫描兜底，避免慢路径放大与跨行猜测掩盖状态不一致。
        """
        if "__wt_" not in path or not Path(path).is_absolute():
            return None
        target = Path(path)
        if not hint_pipeline_id:
            raise WorktreeRelocateHintMissingError(
                "worktree 死路径重定位缺少 hint_pipeline_id（调用方契约缺口），"
                f"拒绝猜测映射: {path}"
            )
        point = _get_state_point_reader()
        if point is None:
            raise WorktreeRelocateHintMissingError(
                "worktree 死路径重定位点查读面未注入（pipeline-state.get 缺席），"
                f"拒绝降级全量扫描: {path}"
            )
        hint_rows = await point(hint_pipeline_id, list(_WORKSPACE_ROW_KEYS))
        if not isinstance(hint_rows, list):
            raise WorktreeRelocateHintMissingError(
                "worktree 死路径重定位点查返回形状异常（非列表），"
                f"拒绝猜测: hint={hint_pipeline_id}"
            )
        for row in hint_rows:
            mapped = self._relocate_from_row(row, target)
            if mapped is not None:
                return mapped
            if self._row_is_relocatable_worktree(row):
                # 行携带完整 worktree 元数据而 target 不在副本内 → 确定性
                # 无命中（能判断 ≠ miss），如实 None，调用方报文件不存在
                return None
        raise WorktreeRelocateHintMissingError(
            f"worktree 死路径重定位点查未命中（hint={hint_pipeline_id} 的 state 行"
            f"无可映射 worktree 元数据），拒绝猜测映射: {path}"
        )

    @staticmethod
    def _row_is_relocatable_worktree(row: Any) -> bool:
        """行是否携带可判定的 worktree 元数据（mode=worktree 且坐标齐全）。

        与 _relocate_from_row 的坐标校验同源口径：True = 能对 target 给出
        确定性结论（在内 → 映射 / 在外 → None）；False = 行不可判定（miss，
        显式失败）。
        """
        if not isinstance(row, dict):
            return False
        meta = row.get("ws_meta")
        if not isinstance(meta, dict):
            meta = row.get("task.ws_meta")
        if not isinstance(meta, dict) or meta.get("mode") != "worktree":
            return False
        return bool(str(meta.get("path") or "")) and bool(str(meta.get("project_root") or ""))

    @staticmethod
    def _relocate_from_row(row: Any, target: Path) -> str | None:
        """单行 worktree 元数据 → 重定位目标（project_root + 相对后缀）。

        行非 dict / 元数据非 worktree / 缺坐标 / target 不在副本内 → None。
        hint 点查行唯一消费方：与 _row_is_relocatable_worktree 同源判定口径——
        本 helper 返回 None 且行可判定（元数据完整）时调用方给确定性 None；行
        不可判定时上抛 WorktreeRelocateHintMissingError 显式失败。
        """
        if not isinstance(row, dict):
            return None
        meta = row.get("ws_meta")
        if not isinstance(meta, dict):
            meta = row.get("task.ws_meta")
        if not isinstance(meta, dict) or meta.get("mode") != "worktree":
            return None
        wt_root = str(meta.get("path") or "")
        project_root = str(meta.get("project_root") or "")
        if not wt_root or not project_root:
            return None
        rel = _relative_under(target, wt_root)
        if rel is None:
            return None
        return str(Path(project_root) / rel)

    async def get_file_tree(
        self,
        container_task_id: str,
        base_path: str | None = None,
        sub_path: str = "",
    ) -> dict[str, Any]:
        """列出工作空间指定层级的一层直接子项（懒加载文件树供数）。

        每次现列（不落 Workspace 模型——曾经的扫描回写会让 get_workspace
        详情返回"上次扫描冻结值"，与专树端点不同源，B11-S7 已删）。
        只列一层、不递归：目录下钻由前端按 path 逐层拉取，单层条目数受
        _LAYER_MAX_ENTRIES 封顶。曾经的全量递归扫描在 worktree junction
        依赖链接场景会穿透进主仓依赖森林且不可收敛（2026-10-16 失控实证：
        单次请求 45 分钟 + 2.7 GB），单层列举让该问题类别整体消失。
        """
        if base_path and os.path.isdir(base_path):  # noqa: PTH112
            return await asyncio.to_thread(self._list_layer, base_path, sub_path)
        return {"entries": [], "truncated": False}

    async def _get_child_task_ids(self, project_id: str) -> set[str]:
        """获取项目名下所有子任务 ID（挂靠键 = state 行 task.parent_project_id）。"""
        try:
            rows = await self._read_state_rows()
            if rows is None:
                # 读面未注入 → fail-closed 空集并留痕（静默空集会让制品列表
                # 不完整，须可观测）
                logger.warning(
                    "[workspace] 子任务聚合失败（state 读面未注入，返回空集，制品列表可能不完整）| project_id=%s",
                    project_id,
                )
                return set()

            return {
                str(r.get("pipeline_id") or "")
                for r in rows
                if str(r.get("task.parent_project_id") or "") == project_id
                and str(r.get("pipeline_id") or "")
            }
        except Exception as e:
            # 子任务聚合失败静默空集会让制品列表不完整——留痕可观测
            logger.warning(
                "[workspace] 子任务聚合失败（返回空集，制品列表可能不完整）| project_id=%s | error=%s",
                project_id,
                e,
            )
            return set()

    async def _read_state_rows(self) -> list[dict[str, Any]] | None:
        """读管道 state 聚合行（pipeline-state.list；None = 桥未就绪）。"""
        reader = _get_state_reader()
        if reader is None:
            return None
        try:
            rows = reader()
            if asyncio.iscoroutine(rows):
                rows = await rows
            return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else None
        except Exception as exc:  # noqa: BLE001 — 读面降级不崩
            logger.warning("[WorkspaceService] state 聚合读取失败: %s", exc)
            return None

    # Windows 保留名（CON 等）在文件树中不可见：条目名命中即跳过。
    _WINDOWS_RESERVED_NAMES = frozenset(
        {
            "CON",
            "PRN",
            "AUX",
            "NUL",
            "COM1",
            "COM2",
            "COM3",
            "COM4",
            "COM5",
            "COM6",
            "COM7",
            "COM8",
            "COM9",
            "LPT1",
            "LPT2",
            "LPT3",
            "LPT4",
            "LPT5",
            "LPT6",
            "LPT7",
            "LPT8",
            "LPT9",
        }
    )

    # 单层列举条目数上限：一次响应内可见条目数封顶，超限截断并打 truncated
    # 标记（跳过的隐藏条目不计入）。防御性预算而非展示限制——单层也可能被
    # node_modules 等巨目录撑爆内存与响应体。
    _LAYER_MAX_ENTRIES = 500

    @staticmethod
    def _normalize_sub_path(sub_path: str) -> str | None:
        """子路径词法归一：仅接受工作区内的正向下钻段，输入侧逃逸即拒绝。

        只做词法校验、不做 realpath 解析——junction/symlink 物理指向工作区
        之外是链接继承的预期形态（worktree 依赖链接），物理越界合法；要拦的
        是 ``..`` / 绝对路径 / 盘符这类输入侧逃逸。空串/点归一为根层。
        返回 posix 分隔的规范化相对路径；非法返回 None。
        """
        raw = (sub_path or "").strip()
        if not raw or raw == ".":
            return ""
        if re.match(r"^[A-Za-z]:", raw) or raw.startswith(("/", "\\")):
            return None
        segments: list[str] = []
        for seg in raw.replace("\\", "/").split("/"):
            if seg in ("", "."):
                continue
            if seg == "..":
                return None
            segments.append(seg)
        return "/".join(segments)

    @staticmethod
    def _entry_type(full_path: str) -> str:
        """条目类型：link（symlink/junction）判定优先于 directory/file。

        顺序即语义：指向目录的链接按链接呈现（前端展开时列目标第一层，由
        单层列举天然封顶），不再被当作普通目录下钻——os.path.isdir 会穿透
        junction，类型判定必须先于它。
        """
        if os.path.islink(full_path):  # noqa: PTH114
            return "link"
        # os.path.isjunction 为 3.12+ 且仅 ntpath 定义（junction 是 Windows
        # 概念），getattr 守卫保持 POSIX 侧（Linux 部署）直接可运行。
        is_junction = getattr(os.path, "isjunction", None)
        if is_junction is not None and is_junction(full_path):
            return "link"
        if os.path.isdir(full_path):  # noqa: PTH112
            return "directory"
        return "file"

    @staticmethod
    def _classify_entry(entry: os.DirEntry[str]) -> str:
        """scandir 条目分类（语义逐字对齐 _entry_type：link 优先于 directory/file）。

        symlink 走 entry.is_symlink()（d_type 缓存，不落盘）；junction 无
        scandir 捷径，仍按路径走 os.path.isjunction（仅 ntpath 定义，POSIX
        上 getattr 守卫恒跳过零开销）；其余目录判定 follow_symlinks=False
        （symlink 已先行返回，此处只为少一次网络往返）。
        """
        if entry.is_symlink():
            return "link"
        is_junction = getattr(os.path, "isjunction", None)
        if is_junction is not None and is_junction(entry.path):
            return "link"
        if entry.is_dir(follow_symlinks=False):
            return "directory"
        return "file"

    def _list_layer(self, base_path: str, sub_path: str = "") -> dict[str, Any]:
        """列出 base_path 下 sub_path（工作区内相对路径，posix）的一层子项。

        返回 ``{"entries": [{name, type, path}...], "truncated": bool}``，
        path 为自工作区根起的 posix 相对路径（前端懒加载按它回传 path 参数，
        文件操作端点同源消费）。目录不可读降级为空层并留痕。
        """
        rel = self._normalize_sub_path(sub_path)
        if rel is None:
            return {
                "entries": [],
                "truncated": False,
                "error": f"非法子路径（仅接受工作区内相对下钻）: {sub_path}",
            }
        target = os.path.join(base_path, *rel.split("/")) if rel else base_path
        try:
            # scandir 一次遍历携带条目类型缓存（d_type）：网络文件系统（9p/WinFsp
            # 挂载）上 listdir+逐条目 stat 每条目 2-3 次往返，实测 203 条目 ≈664ms
            # 且撞上内核繁忙期即超前端 30s 预算——树层「加载中…」卡死（2026-11-27
            # 任务实测：scandir 全量 1.2ms，550 倍差）。islink/junction 语义不变，
            # 由 entry.is_symlink()/follow-symlink is_dir() 逐字对齐 _entry_type。
            with os.scandir(target) as it:
                raw_entries = sorted(it, key=lambda e: e.name)  # noqa: PTH208
        except (PermissionError, OSError) as exc:
            logger.warning("[workspace] 目录不可读（返回空层）: %s | %s", target, exc)
            return {"entries": [], "truncated": False}

        entries: list[dict[str, Any]] = []
        truncated = False
        for entry in raw_entries:
            name = entry.name
            if name == "__pycache__" or name.startswith("."):
                continue
            if name.split(".")[0].upper() in self._WINDOWS_RESERVED_NAMES:
                continue
            if len(entries) >= self._LAYER_MAX_ENTRIES:
                truncated = True
                break
            entries.append(
                {
                    "name": name,
                    "type": self._classify_entry(entry),
                    "path": f"{rel}/{name}" if rel else name,
                }
            )
        return {"entries": entries, "truncated": truncated}
