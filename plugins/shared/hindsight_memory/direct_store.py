"""hindsight 直存通道：bank 级 retain strategy（零 LLM 落库）的确保与核验。

调用方已完成抽取时（上下文压缩 LLM 产出 L1/L2/快照/记忆条目），落库不得
再过一遍 hindsight 的 LLM 事实抽取（2026-11-24 用户裁定：压缩即抽取，压缩
后直存）。实现载体 = bank 配置 ``retain_strategies`` 里的具名 strategy，其
覆盖项把 ``retain_extraction_mode`` 切到 ``chunks``——上游该模式「skip LLM
entirely, store each chunk as-is」。bank 的默认抽取模式与其余调用方不受
影响。

fail-closed：上游对未定义的 strategy 名只告警并按 bank 默认模式处理（静默
回退 LLM 抽取），故每次直存前都核验 strategy 在位；核验不过、配置面缺失、
探测异常一律判通道不可用，由调用方决定降级，绝不回落默认抽取路径。
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

#: 直存 strategy 名（bank 级 retain_strategies 的键）
DIRECT_STORE_STRATEGY = "agentos_direct"
#: strategy 覆盖项：chunks 抽取模式（零 LLM，按 chunk 原样落库）
DIRECT_STORE_OVERRIDES: dict[str, Any] = {"retain_extraction_mode": "chunks"}


class DirectStoreUnavailable(RuntimeError):
    """直存通道不可用（bank 配置面缺失 / 探测异常 / 核验不过）。"""


def _strategy_in_place(strategies: Any) -> bool:
    """解析后配置里直存 strategy 是否就位（覆盖项逐键一致即算）。"""
    entry = strategies.get(DIRECT_STORE_STRATEGY) if isinstance(strategies, dict) else None
    return isinstance(entry, dict) and all(entry.get(k) == v for k, v in DIRECT_STORE_OVERRIDES.items())


async def ensure_direct_strategy(client: Any, bank_id: str) -> None:
    """确保 bank 上直存 strategy 就位并读回核验；不就位抛 DirectStoreUnavailable。

    判定取解析后配置（``config.retain_strategies``，即上游 apply_strategy
    实际查的那份——服务端全局默认已含该 strategy 时无需写 bank）；未就位则
    合并写入 bank 覆盖（``overrides.retain_strategies`` 为底，保留 bank 既有
    strategies）后再读回核验。每次直存都核验：bank 被删重建/配置被重置后
    进程内缓存会失真，fail-closed 优先于省一次读（实测读一次约 10ms）。

    Args:
        client: hindsight 客户端（``Hindsight`` 实例；``banks`` 面需具备
            ``get_bank_config`` / ``update_bank_config``）
        bank_id: 目标 bank

    Raises:
        DirectStoreUnavailable: 配置面缺失 / 响应形状不符 / 写入后核验不过。
            配置读写的调用异常原样上抛，由调用方归入通道不可用。
    """
    banks = getattr(client, "banks", None)
    getter = getattr(banks, "get_bank_config", None)
    updater = getattr(banks, "update_bank_config", None)
    if not callable(getter) or not callable(updater):
        raise DirectStoreUnavailable("bank config api unavailable on hindsight client")

    async def _read() -> tuple[Any, Any]:
        """返回 (解析后 strategies, bank 覆盖 strategies)；形态不符归空。"""
        config = await getter(bank_id=bank_id)
        if hasattr(config, "model_dump"):
            config = config.model_dump()
        if not isinstance(config, dict):
            raise DirectStoreUnavailable("bank config response shape mismatch")

        def _strategies(section: str) -> dict[str, Any]:
            value = (config.get(section) or {}).get("retain_strategies")
            return value if isinstance(value, dict) else {}

        return _strategies("config"), _strategies("overrides")

    resolved, bank_overrides = await _read()
    if not _strategy_in_place(resolved):
        from hindsight_client_api.models.bank_config_update import (  # noqa: PLC0415  客户端库仅插件 venv 在位
            BankConfigUpdate,
        )

        merged = {**bank_overrides, DIRECT_STORE_STRATEGY: dict(DIRECT_STORE_OVERRIDES)}
        await updater(bank_id, BankConfigUpdate(updates={"retain_strategies": merged}))
        resolved, _ = await _read()
        if not _strategy_in_place(resolved):
            raise DirectStoreUnavailable(
                f"retain strategy '{DIRECT_STORE_STRATEGY}' not in place after update "
                f"(bank={bank_id})"
            )
