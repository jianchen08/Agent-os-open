# @feature: FP-0.2.六 记忆检索 | @vision: V1 可进化 | @ci: python-coverage
"""hindsight.retain 直存通道（extract=False；2026-11-24 用户裁定：压缩即抽取，
压缩后直存）。

现象（装机 2026-11-24，管道 7fb38fe89e82）：上下文压缩完成后落记忆库走默认
同步 retain——hindsight-api 对每条产物再内嵌一次 LLM 事实抽取；抽取上游 502，
六件产物串行各重试三次，压缩总耗时 263s 里 167s 耗在这段必然失败的重复工序
上。压缩 LLM 已经完成抽取（产出 L1/L2/快照/记忆条目），落库不得二次抽取。

契约：
1. extract=False → 经 bank 级 retain strategy（retain_extraction_mode=chunks，
   上游该模式零 LLM 调用、按 chunk 原样落库）直存；默认路径行为不变；
2. strategy 先确保后使用：bank 上未定义/被改写 → PATCH 合并写入（保留 bank
   既有 strategies）并读回核验；已就位只核验不写；
3. fail-closed：上游对未定义 strategy 名只告警并静默回退 LLM 抽取——核验
   不通过/配置面不可用/探测异常时直存判失败（stored=False + error），
   绝不回退默认抽取路径；
4. 直存沿用有界重试（5xx/网络类 1s/2s 三次）与 tags/memory_type/document_id
   语义。
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

try:
    from hindsight_client_api.exceptions import ServiceException  # type: ignore[attr-defined]
except ImportError:
    class ServiceException(Exception):  # type: ignore[no-redef]  # 契约替身双臂（同 test_hindsight_retain_retry）
        def __init__(self, status=None, reason=None, **_kw: Any) -> None:
            super().__init__(f"({status})\nReason: {reason}\n")
            self.status = status

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

_DIRECT = {"retain_extraction_mode": "chunks"}


class _StubBankConfigUpdate:
    """hindsight_client_api.models.bank_config_update.BankConfigUpdate 契约替身
    （仓库 uv venv 未装 hindsight 客户端；只承载 updates 载荷）。"""

    def __init__(self, updates: dict[str, Any]) -> None:
        self.updates = updates


def _load_module() -> Any:
    mod_name = "hindsight_direct_store_test"
    spec = importlib.util.spec_from_file_location(mod_name, _PLUGIN_DIR / "server.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def srv(monkeypatch: pytest.MonkeyPatch) -> Any:
    module = _load_module()
    module._client = None
    module._init_inflight = None
    stub = types.ModuleType("hindsight_client_api.models.bank_config_update")
    stub.BankConfigUpdate = _StubBankConfigUpdate
    monkeypatch.setitem(sys.modules, stub.__name__, stub)
    return module


def _config(strategies: dict[str, Any] | None) -> MagicMock:
    """banks.get_bank_config 返回形态（BankConfigResponse.model_dump 契约）。"""
    resp = MagicMock()
    resp.model_dump.return_value = {
        "bank_id": "b1",
        "config": {"retain_extraction_mode": "concise", "retain_strategies": strategies},
        "overrides": {"retain_strategies": strategies},
    }
    return resp


def _client(
    reads: list[MagicMock | Exception],
) -> tuple[MagicMock, AsyncMock, AsyncMock]:
    client = MagicMock()
    client.aretain = AsyncMock(return_value=MagicMock(id="mem-llm"))
    client.aretain_batch = AsyncMock(return_value=MagicMock(items_count=1, operation_id=None))
    getter = AsyncMock(side_effect=reads)
    updater = AsyncMock(return_value=None)
    client.banks.get_bank_config = getter
    client.banks.update_bank_config = updater
    return client, getter, updater


async def _retain(module: Any, **kwargs: Any) -> dict[str, Any]:
    td = module.plugin._tools["hindsight.retain"]
    return await td.handler(content=kwargs.pop("content", "压缩产物"), **kwargs)


def _stub_sleep(srv: Any, monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """打桩 asyncio.sleep 记录退避序列（不真等；模块经全局 asyncio 取 sleep）。"""
    delays: list[float] = []

    async def fake_sleep(t: float) -> None:
        delays.append(t)

    monkeypatch.setattr(srv.asyncio, "sleep", fake_sleep)
    return delays


class TestDirectStoreChannel:
    async def test_direct_store_defines_strategy_then_writes_without_llm(self, srv: Any) -> None:
        """extract=False：bank 未定义 strategy → PATCH 写入 chunks 覆盖 → 读回
        核验 → 带 strategy 直存；默认抽取路径零调用。"""
        srv._client, getter, updater = _client([_config(None), _config({"agentos_direct": _DIRECT})])

        result = await _retain(srv, bank_id="b1", document_id="mem-1", extract=False)

        assert result["id"] == "mem-1"
        assert result["stored"] is True
        assert updater.await_count == 1
        assert updater.await_args is not None
        assert updater.await_args.args[0] == "b1"
        assert updater.await_args.args[1].updates == {
            "retain_strategies": {"agentos_direct": _DIRECT}
        }
        assert getter.await_count == 2, "写入前后各核验一次"
        srv._client.aretain_batch.assert_awaited_once()
        kwargs = srv._client.aretain_batch.await_args.kwargs
        assert kwargs["bank_id"] == "b1"
        assert kwargs["items"][0]["strategy"] == "agentos_direct"
        assert kwargs["items"][0]["content"] == "压缩产物"
        srv._client.aretain.assert_not_awaited(), "直存不得走 LLM 抽取路径"

    async def test_direct_store_skips_update_when_strategy_in_place(self, srv: Any) -> None:
        """strategy 已就位：只核验不写（幂等，零 PATCH）。"""
        srv._client, getter, updater = _client([_config({"agentos_direct": _DIRECT})])

        result = await _retain(srv, bank_id="b1", document_id="mem-1", extract=False)

        assert result["stored"] is True
        assert getter.await_count == 1
        updater.assert_not_awaited()

    async def test_direct_store_merges_existing_strategies(self, srv: Any) -> None:
        """bank 既有 strategies 保留（合并而非整体替换）。"""
        existing = {"kb_verbatim": {"retain_extraction_mode": "verbatim"}}
        srv._client, _, updater = _client(
            [_config(existing), _config({**existing, "agentos_direct": _DIRECT})]
        )

        result = await _retain(srv, bank_id="b1", document_id="mem-1", extract=False)

        assert result["stored"] is True
        assert updater.await_args is not None
        assert updater.await_args.args[1].updates["retain_strategies"] == {
            **existing,
            "agentos_direct": _DIRECT,
        }

    async def test_direct_store_rewrites_tampered_strategy(self, srv: Any) -> None:
        """同名 strategy 被改写成抽取模式 → 视为未就位，覆盖回 chunks。"""
        tampered = {"agentos_direct": {"retain_extraction_mode": "concise"}}
        srv._client, _, updater = _client([_config(tampered), _config({"agentos_direct": _DIRECT})])

        result = await _retain(srv, bank_id="b1", document_id="mem-1", extract=False)

        assert result["stored"] is True
        assert updater.await_count == 1

    async def test_direct_store_passes_tags_type_and_update_mode(self, srv: Any) -> None:
        """直存保持 tags/memory_type/document_id/update_mode 语义（会话 bank 追加
        thread tag、调用方 tags 提升）。"""
        srv._client, _, _ = _client([_config({"agentos_direct": _DIRECT})])
        metadata = {"tags": json.dumps(["pipeline:p1", "L1"])}

        result = await _retain(
            srv,
            bank_id="thread-x",
            memory_type="chunk",
            metadata=metadata,
            document_id="mem-1",
            update_mode="replace",
            extract=False,
        )

        assert result["stored"] is True
        kwargs = srv._client.aretain_batch.await_args.kwargs
        item = kwargs["items"][0]
        assert item["tags"] == ["type:chunk", "pipeline:p1", "L1", "thread-x"]
        assert item["metadata"]["memory_type"] == "chunk"
        assert item["update_mode"] == "replace"
        assert kwargs["document_id"] == "mem-1"
        assert kwargs["retain_async"] is False

    async def test_direct_store_async_returns_operation_id(self, srv: Any) -> None:
        """显式异步直存：幂等 operation_id 透传，回传 operation_id 作锚点。"""
        srv._client, _, _ = _client([_config({"agentos_direct": _DIRECT})])
        srv._client.aretain_batch.return_value = MagicMock(operation_id="op-9")

        result = await _retain(
            srv, bank_id="b1", retain_async=True, operation_id="op-9", extract=False
        )

        assert result["id"] == "op-9"
        kwargs = srv._client.aretain_batch.await_args.kwargs
        assert kwargs["retain_async"] is True
        assert kwargs["operation_id"] == "op-9"

    async def test_direct_store_retries_5xx_then_succeeds(
        self, srv: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """直存沿用有界重试：5xx 两次后第三次成功，退避 1s/2s。"""
        delays = _stub_sleep(srv, monkeypatch)
        srv._client, _, _ = _client([_config({"agentos_direct": _DIRECT})])
        srv._client.aretain_batch.side_effect = [
            ServiceException(status=500, reason="Internal Server Error"),
            ServiceException(status=502, reason="Bad Gateway"),
            MagicMock(items_count=1, operation_id=None),
        ]

        result = await _retain(srv, bank_id="b1", document_id="mem-1", extract=False)

        assert result["stored"] is True
        assert srv._client.aretain_batch.await_count == 3
        assert delays == [1.0, 2.0]


class TestDirectStoreFailClosed:
    """上游对未定义 strategy 名静默回退 LLM 抽取——通道不确定即判失败，
    绝不回落默认抽取路径（否则等于没修）。"""

    async def test_verify_mismatch_fails_without_llm_fallback(self, srv: Any) -> None:
        srv._client, _, updater = _client([_config(None), _config(None)])

        result = await _retain(srv, bank_id="b1", document_id="mem-1", extract=False)

        assert result["stored"] is False
        assert result["id"] == ""
        assert "agentos_direct" in result["error"]
        assert updater.await_count == 1, "首次核验未命中须先尝试写入"
        srv._client.aretain_batch.assert_not_awaited()
        # 核验失败不得回退 LLM 抽取
        srv._client.aretain.assert_not_awaited()

    async def test_missing_bank_config_api_fails_without_write(self, srv: Any) -> None:
        srv._client, _, _ = _client([])
        srv._client.banks = types.SimpleNamespace()  # 无配置面客户端

        result = await _retain(srv, bank_id="b1", document_id="mem-1", extract=False)

        assert result["stored"] is False
        assert "error" in result
        srv._client.aretain_batch.assert_not_awaited()
        srv._client.aretain.assert_not_awaited()

    async def test_config_probe_error_fails_without_write(self, srv: Any) -> None:
        srv._client, _, updater = _client([RuntimeError("bank config api disabled")])

        result = await _retain(srv, bank_id="b1", document_id="mem-1", extract=False)

        assert result["stored"] is False
        assert "bank config api disabled" in result["error"]
        updater.assert_not_awaited()
        srv._client.aretain_batch.assert_not_awaited()
        srv._client.aretain.assert_not_awaited()

    async def test_config_shape_mismatch_fails_without_write(self, srv: Any) -> None:
        """bank 配置读回形态不符（非 dict）→ 判通道不可用：不写入、不回落抽取。"""
        srv._client, _, updater = _client([MagicMock()])

        result = await _retain(srv, bank_id="b1", document_id="mem-1", extract=False)

        assert result["stored"] is False
        assert "shape mismatch" in result["error"]
        updater.assert_not_awaited()
        srv._client.aretain_batch.assert_not_awaited()
        srv._client.aretain.assert_not_awaited()

    async def test_5xx_exhausted_reports_failure(
        self, srv: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """重试耗尽：三次尝试全败 → stored=False，原样上抛的错误进 error。"""
        _stub_sleep(srv, monkeypatch)
        srv._client, _, _ = _client([_config({"agentos_direct": _DIRECT})])
        srv._client.aretain_batch.side_effect = ServiceException(status=503, reason="Unavailable")

        result = await _retain(srv, bank_id="b1", document_id="mem-1", extract=False)

        assert result["stored"] is False
        assert result["id"] == ""
        assert "503" in result["error"]
        assert srv._client.aretain_batch.await_count == 3
        srv._client.aretain.assert_not_awaited()


class TestDefaultPathUnchanged:
    async def test_default_retain_keeps_llm_extraction_path(self, srv: Any) -> None:
        """extract 缺省：走原同步 retain，bank 配置面零触碰。"""
        srv._client, getter, updater = _client([])

        result = await _retain(srv, bank_id="b1", document_id="mem-1")

        assert result["id"] == "mem-1"
        assert result["stored"] is True
        srv._client.aretain.assert_awaited_once()
        srv._client.aretain_batch.assert_not_awaited()
        getter.assert_not_awaited()
        updater.assert_not_awaited()

    async def test_explicit_extract_true_is_default_path(self, srv: Any) -> None:
        srv._client, getter, _ = _client([])

        result = await _retain(srv, bank_id="b1", document_id="mem-1", extract=True)

        assert result["stored"] is True
        srv._client.aretain.assert_awaited_once()
        getter.assert_not_awaited()


class TestManifestParity:
    def test_manifest_service_schema_matches_decorator(self, srv: Any) -> None:
        """plugin.json 的 hindsight.retain 服务 schema 与实现逐字等值（含新参
        extract——声明面漂移会让跨插件调用方按旧面发参）。"""
        manifest = json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        declared = next(
            s for s in manifest["capabilities"]["services"] if s["name"] == "hindsight.retain"
        )
        implemented = srv.plugin._tools["hindsight.retain"].schema

        assert declared["input_schema"] == implemented
        extract = declared["input_schema"]["properties"]["extract"]
        assert extract["type"] == "boolean"
        assert extract["default"] is True
        assert "extract" not in declared["input_schema"]["required"]
