"""记忆向量模型按需化——插件侧触发调度器与配置面（FP-EMB，WP-K）。

职责切面（FP-EMB 边界）：向量模型驻留与触发语义的**业务判定**归本插件；模型会话
的 load/unload 与补嵌执行归上游 hindsight-api（经最小入口 patch：管理端点 +
``embedding IS NULL`` 增量键 + ``async_operations`` 持久队列）。本模块零 hindsight
导入——上游耦合面只有注入的 ``status_fn`` / ``trigger_fn`` 两个异步回调（生产形态
= server.py 注入 urllib 管理端点调用；测试形态 = 桩），这是「上游是通用包、业务
触发策略归插件」（design.md §二）的承载。

数据流（deferred 档）：retain/导入 → 上游落文档（embedding 置 NULL = 入账本）→
本调度器按三路触发（攒批阈值 / 批量导入 / 时间兜底）→ POST backfill（上游
enqueue 一轮批处理：加载模型 → 补嵌账本全量 → 空闲窗后释放模型）。

账本真值 = 上游 PG 的 ``embedding IS NULL`` 行集（落盘、可续跑——AC-7 的持久介质
就是库本身，插件侧不另设文件账本）；本模块只持触发判定所需的最小内存态
（上次触发时刻 + 写前快照 + 在飞旗标）。

时序判定一律经模块级 ``_now()``（可注入时钟，AC-5 载体；fake clock 于模块命名
空间打桩，不碰真实墙钟）。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


def _now() -> float:
    """单调时钟（可注入接缝：测试 monkeypatch 本名，AC-5 fake clock 载体）。"""
    return time.monotonic()


# ── 五类旋钮（FP-EMB AC-8）与默认值依据（交付说明 §六 实测） ──────────────

DEFAULT_WRITE_MODE = "deferred"
DEFAULT_BATCH_THRESHOLD = 20
DEFAULT_BULK_IMPORT_CHUNKS = 50
DEFAULT_BACKSTOP_INTERVAL_SECS = 12 * 3600
DEFAULT_MODEL_IDLE_UNLOAD_SECS = 15 * 60

_VALID_WRITE_MODES = frozenset({"sync", "deferred"})


@dataclass(frozen=True)
class OnDemandConfig:
    """按需化五类旋钮（经插件配置面 ``embedding_on_demand`` 读写，plugin.json）。

    - ``write_mode``：sync = 现状语义逐字保持（写入即向量化，写后立即可语义检索，
      不引入账本）；deferred = 写入跳过向量化、入待嵌账本，**批处理窗内新记忆不可
      语义检索**（documents 原文/tag 定向可读），默认档经用户签发 FP-EMB 即视为
      接受该可见性差异（AC-9）。
    """

    write_mode: str
    batch_threshold: int
    bulk_import_chunks: int
    backstop_interval_secs: int
    model_idle_unload_secs: int

    @property
    def scheduler_enabled(self) -> bool:
        """deferred 档才需要触发调度（sync 档无账本，AC-9 不引入批处理面）。"""
        return self.write_mode == "deferred"


def resolve_config(cfg: Mapping[str, Any]) -> OnDemandConfig:
    """插件配置 → 旋钮五元组；未配置取内置默认，非法/越界值回落默认（不拒启动）。

    默认值依据（写进 plugin.json 配置描述与交付说明 §六，AC-8）：
    - 攒批 20 条：单条向量化 p50 1.7 s、模型载入 3.5–4.0 s，≥20 条才值得一次
      独立加载；装机簇均次 5.4（12-08）/ 2.1（12-09），阈值 20 意味着大部分簇
      靠兜底收尾。
    - 导入 50 chunks：装机现状无 import 样本，取保守值，可配置调整。
    - 兜底 12 h：≈一天 2 次，量级吻合用户「一天 1~2 次」；无增量不跑。
    - 空闲窗 15 min：实测重载单价 3.5–4.0 s（热缓存）；装机簇内相邻间隔中位
      0–95 s、p75 95–302 s——15 min 覆盖簇内空闲、簇间必卸。
    """
    write_mode = cfg.get("write_mode")
    if write_mode not in _VALID_WRITE_MODES:
        if write_mode not in (None, ""):
            logger.warning("[on-demand] 配置 write_mode=%r 非法（合法值 sync/deferred），回落默认 %s", write_mode, DEFAULT_WRITE_MODE)
        write_mode = DEFAULT_WRITE_MODE
    return OnDemandConfig(
        write_mode=str(write_mode),
        batch_threshold=_positive_int(cfg.get("batch_threshold"), DEFAULT_BATCH_THRESHOLD, "batch_threshold"),
        bulk_import_chunks=_positive_int(cfg.get("bulk_import_chunks"), DEFAULT_BULK_IMPORT_CHUNKS, "bulk_import_chunks"),
        backstop_interval_secs=_positive_int(
            cfg.get("backstop_interval_secs"), DEFAULT_BACKSTOP_INTERVAL_SECS, "backstop_interval_secs"
        ),
        model_idle_unload_secs=_non_negative_int(
            cfg.get("model_idle_unload_secs"), DEFAULT_MODEL_IDLE_UNLOAD_SECS, "model_idle_unload_secs"
        ),
    )


def _positive_int(raw: Any, default: int, name: str) -> int:
    """旋钮解析：正整数；非法/非正回落默认并 warn。"""
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("[on-demand] 配置 %s=%r 非整数，回落默认 %s", name, raw, default)
        return default
    if value <= 0:
        logger.warning("[on-demand] 配置 %s=%r 必须为正整数，回落默认 %s", name, raw, default)
        return default
    return value


def _non_negative_int(raw: Any, default: int, name: str) -> int:
    """旋钮解析：非负整数（0 = 不卸载）；非法/负值回落默认并 warn。"""
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("[on-demand] 配置 %s=%r 非整数，回落默认 %s", name, raw, default)
        return default
    if value < 0:
        logger.warning("[on-demand] 配置 %s=%r 不能为负，回落默认 %s", name, raw, default)
        return default
    return value



# ── 触发调度器 ───────────────────────────────────────────────────────


class EmbeddingOnDemand:
    """deferred 档触发调度器：三路触发 → 上游 backfill（上游侧合并去重）。

    并发语义（AC-2/AC-4「并发触发合并为一次加载/只跑一轮」）：本模块只负责
    「要不要触发」的判定与投递；重复触发的合并归上游 enqueue 去重承载
    （``async_operations`` 里同 bank 的 pending/processing 补嵌操作存在即复用、
    返回 ``deduplicated``），模型加载单飞归上游 load 锁承载——插件侧不做时间窗
    抑制（会吞掉合法的新触发，如攒批触发后紧跟的批量导入）。
    """

    def __init__(
        self,
        config: OnDemandConfig,
        *,
        status_fn: Callable[[], Awaitable[dict[str, Any]]],
        trigger_fn: Callable[[str], Awaitable[dict[str, Any]]],
        now: Callable[[], float] | None = None,
    ) -> None:
        self.config = config
        self._status_fn = status_fn
        self._trigger_fn = trigger_fn
        self._now = now or _now
        self._last_run_ts = self._now()
        self._pending_before_write: int | None = None

    @property
    def last_run_ts(self) -> float:
        return self._last_run_ts

    async def write_guard(self) -> None:
        """写前快照账本深度（批量导入触发的增量口径基准）。"""
        try:
            self._pending_before_write = int((await self._status_fn()).get("pending", 0))
        except Exception as exc:  # noqa: BLE001 —— 快照失败不阻断写入本体
            self._pending_before_write = None
            logger.warning("[on-demand] 写前账本快照失败（增量口径本笔降级为总量口径）| error=%s", exc)

    async def note_write(self) -> dict[str, Any] | None:
        """写后判定：批量导入（单笔增量 ≥ 导入阈值）优先，其次攒批阈值。

        Returns:
            触发结果 dict（含上游 ``deduplicated`` 合并标记）；未触发返回 None。
            写前快照缺失（write_guard 未调/失败）时增量口径不可用，按总量口径
            判定攒批阈值。
        """
        try:
            pending = int((await self._status_fn()).get("pending", 0))
        except Exception as exc:  # noqa: BLE001 —— 状态读失败不阻断写入返回
            logger.warning("[on-demand] 写后账本读取失败（本笔不判定触发）| error=%s", exc)
            return None
        before = self._pending_before_write
        self._pending_before_write = pending
        if before is not None and (pending - before) >= self.config.bulk_import_chunks:
            return await self.trigger("bulk_import")
        if pending >= self.config.batch_threshold:
            return await self.trigger("threshold")
        return None

    async def poll_tick(self) -> dict[str, Any] | None:
        """时间兜底判定（调度循环每 tick 调一次）：超间隔且待嵌 > 0 才跑。"""
        if (self._now() - self._last_run_ts) < self.config.backstop_interval_secs:
            return None
        try:
            pending = int((await self._status_fn()).get("pending", 0))
        except Exception as exc:  # noqa: BLE001 —— 状态读失败本轮放弃，下轮再判
            logger.warning("[on-demand] 兜底判定账本读取失败（本轮放弃）| error=%s", exc)
            return None
        if pending <= 0:
            return None  # 无增量不跑：空转零加载（AC-5）
        return await self.trigger("backstop")

    async def trigger(self, reason: str) -> dict[str, Any]:
        """投递一轮补嵌批处理触发；重复触发的合并由上游去重（``deduplicated``）。"""
        result = await self._trigger_fn(reason)
        self._last_run_ts = self._now()
        logger.info("[on-demand] 已投递补嵌批处理触发 | reason=%s | result=%s", reason, result)
        return {"reason": reason, **(result or {})}
