#!/usr/bin/env python3
"""hindsight server.py 无状态助手平移件（文件长度闸触碰即拆）。

拆分判据（win_job.py 同款纪律，ADR 2026-10-12：拆或缩，不放宽基线）：本模块只收
server.py 里**不读模块级可变状态**的纯助手——retain 有界重试面（§一）、tag 归一
与召回/响应投影（§二）、llm.yaml 端点解析（§三）、spawn 子进程支撑（§四）、
按需化 admin 探针（§五）、工具面常量（§六）。凡读 ``_client`` / ``_init_inflight``
等模块状态或被测试以 ``server.<名字>`` 打桩的助手（如 ``_aretain_with_retry`` /
``_wait_backend_ready`` / ``_recall_across_banks`` / ``_find_port_listener_pid``）
一律留在 server.py——被平移函数与留驻函数间的调用经 server.py 的 re-import 名字
解析，打桩语义不变。

符号面契约：server.py 顶部 re-import 本模块全部公开名（含下划线名），既有测试经
``server.<名字>`` 直调/引用的通路不变；本模块自身被 import 时要求插件目录已在
sys.path（经 server.py 的 bootstrap_plugin 或测试装载器保证，与 direct_store /
memory_backend 同约定）。

[来源: plugins/shared/hindsight_memory/server.py（2026-12-11 perf Q6 平移）]
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import TYPE_CHECKING, Any

from direct_store import DIRECT_STORE_STRATEGY
from memory_backend import SESSION_TAG_PREFIX as _SESSION_TAG_PREFIX, THREAD_BANK_PREFIX as _THREAD_BANK_PREFIX

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════
# §一 retain 写入面：有界重试 + 直存 item 投影 + 降级包
# ═══════════════════════════════════════════════════════════

# retain 有界重试（装机 2026-11-05 §B3）：hindsight-api 对 retain 做事实抽取时
# 内嵌调一次 LLM（同网关上游），上游 502 窗口把抽取失败包装成 HTTP 500——抽取
# 调用单发无重试使多 agent 并发高峰窗口记忆写入 100% 全灭（装机断流 5 天实证）。
# 只对 5xx/网络类指数退避重试（1s/2s，共 3 次尝试），4xx 客户端错误不重试。
_RETAIN_MAX_ATTEMPTS = 3
_RETAIN_RETRY_BASE_DELAY_S = 1.0


def _degrade_dict(operation: str) -> dict[str, Any]:
    """构造统一的降级返回（_client 未就绪时）。"""
    return {
        "error": "hindsight not initialized",
        "initialized": False,
        "operation": operation,
    }


def _is_retryable_error(exc: BaseException) -> bool:
    """retain 重试面分类：5xx 与网络类可重试，4xx/未知形态不重试。

    hindsight_client_api（OpenAPI 生成客户端）异常面：HTTP 错误统一 ApiException
    家族带 ``status`` 属性——5xx=ServiceException；连接层失败包装 status=0
    （rest.py）；4xx 按 BadRequestException/UnauthorizedException 等分型。非
    ApiException 形态按超时/传输层基类判定（aiohttp ClientError 懒导入兜底）；
    判不出的一律不重试（重试面白名单制，避免把参数错误放大成重试风暴）。
    """
    status = getattr(exc, "status", None)
    if isinstance(status, int):
        return status == 0 or 500 <= status <= 599
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    try:
        import aiohttp  # noqa: PLC0415
    except ImportError:
        return False
    return isinstance(exc, aiohttp.ClientError)


async def _with_retain_retry(call: Callable[[], Awaitable[Any]]) -> Any:
    """retain 调用有界重试：5xx/网络类指数退避重试（1s/2s），末次失败原样上抛。

    仅 retain 工具路径消费——import_document 的 chunk 并发面错误已逐块降级，
    不走本重试（需求面=装机 §B3 retain 抽取断流）。
    """
    for attempt in range(1, _RETAIN_MAX_ATTEMPTS + 1):
        try:
            return await call()
        except Exception as exc:  # noqa: BLE001 — 分类后不可重试即原样上抛
            if attempt >= _RETAIN_MAX_ATTEMPTS or not _is_retryable_error(exc):
                raise
            delay = _RETAIN_RETRY_BASE_DELAY_S * (2 ** (attempt - 1))
            logger.warning(
                "[hindsight.retain] 可重试错误（attempt %d/%d），%.1fs 后重试 | error=%s",
                attempt,
                _RETAIN_MAX_ATTEMPTS,
                delay,
                str(exc)[:200],
            )
            await asyncio.sleep(delay)
    raise RuntimeError("unreachable: retry loop always returns or raises")  # pragma: no cover


def _direct_store_item(call_kwargs: dict[str, Any]) -> dict[str, Any]:
    """默认 retain 的单条调用参数 → aretain_batch 的直存 item（按条带 strategy）。

    document_id / retain_async / operation_id 走 aretain_batch 的批级参数，
    item 只承载内容、tags、metadata、更新语义与 strategy。
    """
    item: dict[str, Any] = {
        "content": call_kwargs["content"],
        "metadata": call_kwargs["metadata"],
        "tags": call_kwargs["tags"],
        "strategy": DIRECT_STORE_STRATEGY,
    }
    if call_kwargs.get("update_mode"):
        item["update_mode"] = call_kwargs["update_mode"]
    return item


# ═══════════════════════════════════════════════════════════
# §二 tag 归一与召回/响应投影（工具面对 hindsight-api 响应的纯投影）
# ═══════════════════════════════════════════════════════════


def _normalize_thread_tag(tag: str) -> str:
    """tag 归一为会话 bank id：剥 ``session:`` 前缀后须以 ``thread-`` 开头。

    Args:
        tag: 原始 tag（"thread-X" 原生 / "session:thread-X" memory 工具注入
            形态 / 其他业务 tag）

    Returns:
        会话 bank id；非 thread tag 返回空串。
    """
    value = tag.removeprefix(_SESSION_TAG_PREFIX)
    return value if value.startswith(_THREAD_BANK_PREFIX) else ""


def _thread_tag_filters(tags: list[str]) -> list[str]:
    """从合并 tags 提取 thread tag（两种形态归一到 bank id），保序去重。"""
    out: list[str] = []
    for tag in tags:
        normalized = _normalize_thread_tag(str(tag))
        if normalized and normalized not in out:
            out.append(normalized)
    return out


def _build_tag_groups(merged_tags: list[str], thread_tags: list[str], tags_match: str) -> list[dict[str, Any]]:
    """thread-tag 召回的服务端布尔 tag 组（组间 AND，组内按各自 match）。

    - 组 1（会话归属）：thread tag 双形态（"thread-X" 原生注入 /
      "session:thread-X" memory 工具注入——存量记忆只有后者）any_strict：
      任一形态命中即归属该会话，无 tag 记忆排除（无标记不可归属）；
    - 组 2（其余过滤）：type:*（memory_type）与调用方业务 tag，沿调用方
      tags_match 语义（缺省 any）。
    """
    forms: list[str] = []
    for normalized in thread_tags:
        for form in (normalized, f"{_SESSION_TAG_PREFIX}{normalized}"):
            if form not in forms:
                forms.append(form)
    groups: list[dict[str, Any]] = [{"tags": forms, "match": "any_strict"}]
    others = [t for t in merged_tags if not _normalize_thread_tag(str(t))]
    if others:
        groups.append({"tags": others, "match": tags_match or "any"})
    return groups


def _recall_items(result: Any) -> list[dict[str, Any]]:
    """arecall 响应 → 条目 dict 列表（results 主字段；text 统一为 content）。"""
    items: list[dict[str, Any]] = []
    collection = getattr(result, "results", None)
    if collection:
        for item in collection:
            if hasattr(item, "model_dump"):
                items.append(item.model_dump())
            elif isinstance(item, dict):
                items.append(item)
            else:
                items.append({"content": str(item)})
    for item in items:
        if "text" in item and "content" not in item:
            item["content"] = item.pop("text")
    return items


def _recall_final_score(item: dict[str, Any]) -> float:
    """召回条目相关度：RecallResult 分数在嵌套 scores.final（顶层无 score 键）。"""
    nested = item.get("scores")
    final = nested.get("final") if isinstance(nested, dict) else None
    return float(final) if isinstance(final, (int, float)) else 0.0


def _extract_summary_text(result: Any) -> str:
    """从容错提取 reflect 输出中的摘要文本（字段名多样，逐个尝试）。

    Returns:
        摘要文本；无法提取时返回空串（调用方降级）。
    """
    # pydantic 响应（ReflectResponse 等）先 model_dump 再提取——直接
    # str(obj) 会得到对象 repr（summarize 摘要面预存缺陷，与 arecall
    # 传参 TypeError 同路径）
    if hasattr(result, "model_dump"):
        result = result.model_dump()
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        for key in ("summary", "text", "content", "result", "reflection", "response"):
            val = result.get(key)
            if isinstance(val, str) and val.strip():
                return val
        parts = [str(v) for v in result.values() if isinstance(v, (str, int, float)) and str(v).strip()]
        return "\n".join(parts)
    return str(result) if result is not None else ""


def _deleted_from_response(resp: Any) -> bool:
    """从 DeleteDocumentResponse 取语义值 success。

    模型/dict 读 success 键；None 及其它形态按客户端契约视为成功
    （204 风格无体删除响应）。
    """
    if hasattr(resp, "model_dump"):
        payload = resp.model_dump()
        return bool(payload.get("success", True))
    if isinstance(resp, dict):
        return bool(resp.get("success", True))
    return True


# ═══════════════════════════════════════════════════════════
# §三 llm.yaml 端点解析（_apply_llm_env 消费；进程 env 优先、.env 兜底）
# ═══════════════════════════════════════════════════════════


def _resolve_env_ref(ref: str, env_file: dict[str, str]) -> str:
    """解析 ``${VAR}`` 凭证引用：进程 env 优先，项目根 .env 兜底；非引用式原样返回。"""
    if ref.startswith("${") and ref.endswith("}"):
        var = ref[2:-1]
        return os.environ.get(var) or env_file.get(var, "")
    return ref


def _resolve_model_endpoint(
    model_id: str, llm_cfg: dict[str, Any], env_file: dict[str, str]
) -> tuple[str, str, str, str, str] | None:
    """llm.yaml 模型 id → (api_base, model_name, 已解析 key, provider type, 声明维度)。

    解析链 models[id] → providers[entry.provider]（keys[0].api_key 为 ${VAR}
    引用）；id 或 provider 条目缺失返回 None。api_base 与主 LLM 路径同口径
    （llm/_config_models.py）：模型条目优先，provider 条目回退——只配在
    provider 上的端点（如 ollama-oline）否则解析为空串。维度取模型条目
    dimension 字段，未声明为空串（消费方据此决定是否透传）。
    """
    entry = (llm_cfg.get("models") or {}).get(model_id)
    provider = (llm_cfg.get("providers") or {}).get(str((entry or {}).get("provider")))
    if not isinstance(entry, dict) or not isinstance(provider, dict):
        return None
    keys = provider.get("keys") or []
    key_ref = str(keys[0].get("api_key", "")) if keys and isinstance(keys[0], dict) else ""
    return (
        str(entry.get("api_base", "") or provider.get("api_base", "")),
        str(entry.get("model_name", "")),
        _resolve_env_ref(key_ref, env_file),
        str(provider.get("type", "")),
        str(entry.get("dimension") or ""),
    )


# ═══════════════════════════════════════════════════════════
# §四 spawn 子进程支撑（流日志轮转 handler + API 子进程 env 装配）
# ═══════════════════════════════════════════════════════════

# hindsight-api 子进程流日志轮转上限（10MB × 3 备份）：uvicorn/pg0 日志无界
# 追加是磁盘泄漏面，经父侧排空线程 + RotatingFileHandler 收敛。
_STDERR_ROTATE_MAX_BYTES = 10 * 1024 * 1024
_STDERR_ROTATE_BACKUP_COUNT = 3


def _build_stream_log_handler(log_path: str) -> Any:
    """构造 hindsight-api 子进程流（stdout/stderr）轮转 handler（10MB × 3 备份）。

    单独成函数便于测试断言轮转配置（maxBytes/backupCount）生效。
    """
    from logging.handlers import RotatingFileHandler  # noqa: PLC0415

    handler = RotatingFileHandler(
        log_path,
        maxBytes=_STDERR_ROTATE_MAX_BYTES,
        backupCount=_STDERR_ROTATE_BACKUP_COUNT,
    )
    handler.setFormatter(logging.Formatter("%(message)s"))
    return handler


def _build_api_env() -> dict:
    """API 子进程 env：BLAS/OMP 线程钳制（P0-3，commit 爆涨方案）+ UTF-8 强制。

    numpy 捆绑 OpenBLAS 按 36 线程预分配 per-thread 缓冲是 idle commit 大头
    （装机实测真身 36 线程/commit 1956MB/驻留 19MB）。setdefault 语义=部署侧
    显式设置优先，插件钳制只兜缺省。

    PYTHONUTF8：子进程 stdout 落管道（非控制台）时 Python 按 ANSI 代码页
    编码——zh-CN 机器为 GBK，hindsight-api 启动横幅含方块字符（U+2580 等）
    在 GBK 下不可编码，print_banner 即 UnicodeEncodeError 秒死（装机
    2026-10-21 实证，stderr 日志累计 41 次）。强制子进程 UTF-8 模式根除；
    外部显式设置（部署侧已自设 PYTHONUTF8/PYTHONIOENCODING）优先。
    """
    env = os.environ.copy()
    env.setdefault("OPENBLAS_NUM_THREADS", "1")
    env.setdefault("OMP_NUM_THREADS", "1")
    env.setdefault("PYTHONUTF8", "1")
    return env


# ═══════════════════════════════════════════════════════════
# §五 按需化 admin 探针（FP-EMB 调度器对上游 embeddings 管理端点的同步调用）
# ═══════════════════════════════════════════════════════════


def _admin_embeddings_request(base_url: str, path: str, method: str = "GET") -> dict[str, Any]:
    """上游 embeddings 管理端点同步调用（线程池内执行，不占事件循环）。"""
    import urllib.error  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415

    req = urllib.request.Request(f"{base_url}{path}", method=method)
    with urllib.request.urlopen(req, timeout=10) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload if isinstance(payload, dict) else {}


# ═══════════════════════════════════════════════════════════
# §六 工具面常量
# ═══════════════════════════════════════════════════════════

# reflect/summarize 缺省查询（query 未提供时触发反思/巩固的通用查询）
_DEFAULT_REFLECT_QUERY = "总结最近的记忆和经验"

# 允许导入的文件扩展名
_ALLOWED_DOC_EXTS = (".txt", ".md")
