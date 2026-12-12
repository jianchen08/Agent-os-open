#!/usr/bin/env python3
"""Hindsight 记忆 MCP sidecar 服务端。

使用 AgentOS Plugin SDK 封装 hindsight-all-slim（嵌入式 agent 记忆库，
内部 pg0，无 Docker/外部 DB）。hindsight 通过环境变量读取 LLM/embedding 配置。

工具：
- hindsight.retain — 存入记忆（memory_type 进 metadata 以便 recall 客户端过滤）
- hindsight.recall — 检索记忆（memory_type 可选客户端过滤）
- hindsight.reflect — 触发反思/巩固
- hindsight.delete — 删除记忆
- hindsight.import_document — 文档导入（整文档单次 retain，切块/抽取归 bank 所配原生管线）

韧性设计：hindsight 包可能未安装——on_load 内 try/except 懒导入，
失败时 _client=None，所有工具检测 None 后返回降级字典，sidecar 永不崩溃。
就绪等待后台化（装机 2026-11-20 启动优化 B）：on_load 秒级返回不阻内核
boot，spawn + /health 就绪轮询（慢档 150s 级）移后台任务；初始化在途期间
（冷启动窗，hindsight-api 子进程首启 26-40s 级）工具面有界等待初始化完成
（共享就绪事件），超时才降级——冷启动窗内等待后就成功，而非必失败。

bank_id 是多租户隔离 key（来自内核的 tenant_id），缺省回落到默认值。

[来源: docs/tasks Step 2 Hindsight memory sidecar]
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
import uuid
from typing import TYPE_CHECKING, Any

from agentos_plugin_sdk.bootstrap import bootstrap_plugin

if TYPE_CHECKING:
    import subprocess

# 本地模块可达性（插件目录）+ 共享层自举（http_json 经 plugins/shared/ 裸名导入）。
_paths = bootstrap_plugin(__file__)  # 插件目录 + plugins/shared 根入 sys.path
# 测试接缝：test_hindsight_server_lifecycle monkeypatch 此名定位隔离根，
# 测试接缝：test_hindsight_server_lifecycle monkeypatch 此名定位隔离根，
# 路径消费统一走 _THIS_DIR（勿内联为 _paths.plugin_dir）。
_THIS_DIR = _paths.plugin_dir

from _root_api import (  # noqa: E402
    decode_body as _decode_body,
    json_response as _json_response,
    kill_process_tree,  # noqa: E402  （共享根经 bootstrap 入 path）
    ok as _ok,
    parse_multipart as _parse_multipart,
)
from direct_store import (  # noqa: E402 — 同插件平铺模块（直存 strategy 确保/核验）
    ensure_direct_strategy,
)
from embedding_on_demand import (  # noqa: E402 — 同插件平铺模块（FP-EMB 按需化调度器/配置面）
    EmbeddingOnDemand,
    OnDemandConfig,
    resolve_config as resolve_on_demand_config,
)
from memory_backend import (  # noqa: E402 — 同插件单源（tag/bank 前缀契约，B11-S5）
    SESSION_TAG_PREFIX as _SESSION_TAG_PREFIX,  # noqa: F401 —— 测试符号面保留（re-export；tag 归一已平移 server_support）
    THREAD_BANK_PREFIX as _THREAD_BANK_PREFIX,
)
from patch_bootstrap import ensure_upstream_patch_for  # noqa: E402 — 同插件平铺（预烤 venv patch 自愈）

# server.py 无状态助手平移件（retain 重试/tag 投影/响应投影/llm.yaml 端点解析/
# spawn 子进程支撑，文件长度闸触碰即拆，win_job 同款纪律）；re-import 保持符号面
# ——既有测试经 server.<名字> 直调的通路不变，留驻函数（_aretain_* 等读模块状态
# 的助手未平移）经本模块名字解析调用平移件，打桩语义不变。
from server_support import (  # noqa: E402 — 平铺同目录；符号面保留供测试/生产引用
    _ALLOWED_DOC_EXTS,
    _DEFAULT_REFLECT_QUERY,
    _RETAIN_MAX_ATTEMPTS,  # noqa: F401 —— 测试符号面保留（re-export）
    _RETAIN_RETRY_BASE_DELAY_S,  # noqa: F401 —— 测试符号面保留（re-export）
    _STDERR_ROTATE_BACKUP_COUNT,  # noqa: F401 —— 测试符号面保留（re-export）
    _STDERR_ROTATE_MAX_BYTES,  # noqa: F401 —— 测试符号面保留（re-export）
    _admin_embeddings_request,
    _build_api_env,
    _build_stream_log_handler,
    _build_tag_groups,
    _degrade_dict,
    _deleted_from_response,
    _direct_store_item,
    _extract_summary_text,
    _is_retryable_error,  # noqa: F401 —— 测试符号面保留（re-export）
    _normalize_thread_tag,  # noqa: F401 —— 测试符号面保留（re-export）
    _recall_final_score,
    _recall_items,
    _resolve_env_ref,  # noqa: F401 —— 测试符号面保留（re-export）
    _resolve_model_endpoint,
    _thread_tag_filters,
    _with_retain_retry,
)
from spawn_policy import (  # noqa: E402 — 同插件平铺模块（spawn 判定纯函数面，零 I/O；Q6 2026-12-11）
    VERDICT_OWN_ORPHAN,
    SpawnRecord,
    classify_port_occupant,
    fail_fast_reason,
    prune_spawn_records,
)

from agentos_plugin_sdk import AgentOSPlugin  # noqa: E402

logger = logging.getLogger(__name__)
plugin = AgentOSPlugin("hindsight_memory_service")

# ── 运行时状态 ──────────────────────────────────────────
# hindsight client 句柄。None 表示未初始化（包未安装 / on_load 失败），
# 所有工具据此降级。模块级变量便于测试 monkeypatch。
_client: Any = None
# hindsight-api 服务器子进程（on_load 启动,on_unload 终止）
_api_process: Any = None
# 初始化在途就绪事件：on_load 进入起至后台初始化出结果（成功/失败/异常）
# 期间非 None（就绪等待后台化后，生命周期长于 on_load 本身）。任何出口必
# set + 清引用。工具面 _client is None 时依此有界等待——冷启动窗
# （hindsight-api 子进程首启 26-40s 级）内等待而非必失败；多等待者共享同一
# 事件，等待期间初始化不重入、不重复 spawn。
_init_inflight: asyncio.Event | None = None
# 后台自连任务强引用（asyncio 只弱引用任务，无强引用可能被 GC 中途回收）；
# 亦作测试驱动锚点（await 它等待后台初始化出结果）。
_init_task: asyncio.Task[None] | None = None

# ── 向量模型按需化（FP-EMB / WP-K）────────────────────────────
# deferred 档触发调度器与兜底轮询任务；sync 档全 None（不引入账本面）。
# 配置在 on_load 装配（plugin.json 配置面 embedding_on_demand 五旋钮）；
# 调度器在 _connect_backend 成功后起（client 在位才能打管理端点）。
_on_demand_cfg: OnDemandConfig | None = None
_on_demand: EmbeddingOnDemand | None = None
_on_demand_task: asyncio.Task[None] | None = None
# 兜底轮询周期（秒）：兜底间隔本身是旋钮（默认 12h），轮询只是判定节奏——
# 本地 HTTP GET 成本可忽略，取 60s 使兜底延迟 ≤ 间隔 + 1 分钟。
_ON_DEMAND_POLL_S = 60.0
# 冷启动窗有界等待上限（秒）：覆盖 _wait_api_ready 的轮询窗 + bank 建立。
# 实测冷启动（装机 2026-10-20 夜间轮）：快档 30-50s，慢档（pg0 首启建库 +
# LiteLLM 远程 cost map 拉取退避）可达 150s+——等待窗取 150s 与就绪轮询窗
# 对齐，超时那次调用降级但 on_load 继续走完（后续调用即用，不再永久降级）。
# 工具层死线 300s 内。
_COLD_START_WAIT_S = 150.0
# hindsight-api 就绪轮询窗（秒，1s/轮）：装机实测冷启动快档 30-50s、慢档
# 150s+（pg0 首启建库 + LiteLLM 远程拉取退避），60s 旧窗在慢档必超时降级
# （装机 2026-10-20 夜间轮"60s 内未就绪"两轮实证）。超窗=on_load 失败进
# 永久降级（下次 on_load 才重试），故窗宽取覆盖慢档。
_API_READY_WAIT_S = 150
# hindsight-api 监听端口
_HINDSIGHT_PORT = "8420"

# bank_id 缺省值（多租户隔离 key 缺省；运行时由内核注入 tenant_id）
_DEFAULT_BANK_ID = os.environ.get("HINDSIGHT_DEFAULT_BANK_ID", "default")

# 缺省回落 "default" 的一次性告警开关（租户隔离未生效必须可观测）
_bank_default_warned = False

# 会话 bank 前缀与 session tag 前缀（单源 memory_backend，见彼处契约注）：
# thread-tag 召回的写入/召回两侧都以此判定会话 bank。

# thread-tag 跨 bank 召回的 bank 扇出上限：每 bank 一次 arecall 向量检索，
# 无上限会随会话 bank 积累击穿工具面客户端死线（memory 工具 recall 走 SDK
# 默认 30s）。扇出序 = 自身 bank → default → 其余 thread-*（字典序）；超限
# bank 不参与 thread-tag 召回（妥协：超限老会话记忆 tag 召回不可达；升级
# 触发：实际 bank 数逼近上限时改最近活跃优先）。
_RECALL_BANK_FANOUT_CAP = 20


async def _aretain_with_retry(**call_kwargs: Any) -> Any:
    """默认 retain（LLM 抽取）的有界重试入口。"""
    return await _with_retain_retry(lambda: _client.aretain(**call_kwargs))


async def _aretain_batch_with_retry(**call_kwargs: Any) -> Any:
    """批量 retain（直存 strategy 按条携带）的有界重试入口。"""
    return await _with_retain_retry(lambda: _client.aretain_batch(**call_kwargs))


async def _wait_backend_ready(operation: str) -> None:
    """on_load in-flight 时有界等待其完成（冷启动窗内等待而非必失败）。

    调用前提：_client is None。等待共享就绪事件至 on_load 结束或超时；
    返回后由调用方复查 _client——仍 None（初始化失败/超时）才降级。
    无 in-flight on_load（永久降级态）立即返回，不加人为延迟。
    """
    ready = _init_inflight
    if ready is None:
        return
    started = time.monotonic()
    try:
        await asyncio.wait_for(ready.wait(), timeout=_COLD_START_WAIT_S)
    except TimeoutError:  # py311+ asyncio.TimeoutError 即内建 TimeoutError
        pass
    logger.info(
        "[hindsight] 记忆调用等待后端初始化（已等 %.2fs）| operation=%s initialized=%s",
        time.monotonic() - started,
        operation,
        _client is not None,
    )


def _resolve_bank_id(bank_id: str | None) -> str:
    """bank_id 缺省时回落到默认值（多租户隔离 key）。

    Args:
        bank_id: 调用方传入的 bank_id（可能为 None/空串）

    Returns:
        非空 bank_id
    """
    if bank_id:
        return bank_id
    # 运行时可被 on_load 从 config 覆盖
    fallback = getattr(sys.modules[__name__], "_DEFAULT_BANK_ID", "default")
    # 未配置缺省库而回落字面 "default" = 租户隔离未生效，一次性告警
    if fallback == "default":
        global _bank_default_warned
        if not _bank_default_warned:
            _bank_default_warned = True
            logger.warning(
                "[hindsight] bank_id 未提供且未配置缺省库"
                "（config default_bank_id / env HINDSIGHT_DEFAULT_BANK_ID），"
                "回落 'default'——多租户隔离未生效"
            )
    return fallback


# ═══════════════════════════════════════════════════════════
# 工具实现
# ═══════════════════════════════════════════════════════════


@plugin.tool(
    name="hindsight.retain",
    schema={
        "type": "object",
        "properties": {
            "bank_id": {
                "type": "string",
                "description": "Memory bank id (tenant isolation key)",
            },
            "content": {"type": "string", "description": "Memory content text"},
            "memory_type": {
                "type": "string",
                "default": "semantic",
                "description": "Memory type tag (goes into metadata for recall filter)",
            },
            "metadata": {
                "type": "object",
                "default": {},
                "description": "Optional extra metadata. Writing to a session "
                "bank (thread-*) auto-appends the bank id as a thread tag so "
                "the memory is recallable by tag across banks.",
            },
            "document_id": {
                "type": "string",
                "description": "Optional document id (returned as-is for targeted delete/update)",
            },
            "retain_async": {
                "type": "boolean",
                "default": False,
                "description": "Async background retain (slow; recall misses until extraction finishes)",
            },
            "update_mode": {
                "type": "string",
                "enum": ["replace", "append"],
                "description": "Optional update semantics for same document_id (replace/append)",
            },
            "extract": {
                "type": "boolean",
                "default": True,
                "description": "Run hindsight's LLM fact extraction on store. Set false to store the content as-is (no LLM call) when the caller already did the extraction itself (e.g. context compression).",
            },
        },
        "required": ["content"],
    },
    description="Store a memory into a hindsight bank",
)
async def hindsight_retain(
    content: str,
    bank_id: str = "",
    memory_type: str = "semantic",
    metadata: dict[str, Any] | None = None,
    document_id: str = "",
    retain_async: bool = False,
    operation_id: str | None = None,
    update_mode: str | None = None,
    extract: bool = True,
) -> dict[str, Any]:
    """Store a memory entry via hindsight client.aretain.

    memory_type 同时写入 tags(服务端过滤)和 metadata(客户端读取)。

    时序语义（2026-08-22 真机实证修正）：默认**同步 retain**——
    retain_async=True 时服务端后台抽取需数秒完成，期间 recall 检索不到
    刚写入的记忆（LLM 编排下 store→retrieve 间隔远小于抽取耗时，8-22
    测试 4 连 store 后 4 连 retrieve 全空的根因之一）。同步 retain 写入后
    立即可召回。

    document_id：调用方给定时代入作为文档 id 并原样回传（memory 工具层
    delete/update 的定向通路；真机实证 delete_document 级联删除该文档全部
    记忆单元）。operation_id 仅保留给显式 retain_async 的幂等场景。

    extract=False（直存，2026-11-24 用户裁定：压缩即抽取，压缩后直存）：
    调用方已完成抽取，内容按 chunk 原样落库、不再过 hindsight 的 LLM 事实
    抽取——经 bank 级 retain strategy（``retain_extraction_mode=chunks``）
    承载，bank 默认抽取模式与其余调用方不受影响。通道不确定（strategy
    核验不过 / 配置面不可用）即判失败（stored=False + error），绝不回落
    默认抽取路径（上游对未定义 strategy 名会静默回退）。
    """
    import uuid  # noqa: PLC0415

    if _client is None:
        await _wait_backend_ready("retain")
    if _client is None:
        return _degrade_dict("retain")

    try:
        bank = _resolve_bank_id(bank_id)
        meta = dict(metadata or {})
        meta.setdefault("memory_type", memory_type)
        # tags：type tag（recall/reflect 服务端过滤）+ 调用方 tags 提升。
        # HindsightBackend.add 把 IMemoryBackend.add 的 tags 序列化进
        # metadata["tags"]（hindsight aretain 的 metadata 是 dict[str,str]
        # pydantic 校验，list 值必炸）；此处还原为 hindsight 真实 tags，
        # 供 list_documents/recall 服务端精确过滤
        # （review 冷读按 review_id:<id> tag 定向的前提）。
        tags = [f"type:{memory_type}"]
        raw_tags = meta.get("tags")
        if isinstance(raw_tags, list):
            # 直调工具的调用方把 list 放进 metadata——同样提升，并回写
            # JSON 串保 wire 校验安全
            tags.extend(str(t) for t in raw_tags if t)
            meta["tags"] = json.dumps(raw_tags, ensure_ascii=False)
        elif isinstance(raw_tags, str):
            try:
                parsed_tags = json.loads(raw_tags)
            except (json.JSONDecodeError, ValueError):
                parsed_tags = None
            if isinstance(parsed_tags, list):
                tags.extend(str(t) for t in parsed_tags if t)

        # A4 thread tag：会话 bank（thread-*）写入自动带 bank id 标记——bank 是
        # 隔离键不随内容走，tag 才随内容走；这是 agent 按自身 thread tag 跨
        # bank 召回（hindsight.recall 的 thread tag 过滤面）的写入侧依据。
        if bank.startswith(_THREAD_BANK_PREFIX) and bank not in tags:
            tags.append(bank)

        call_kwargs: dict[str, Any] = {
            "bank_id": bank,
            "content": content,
            "metadata": meta,
            "tags": tags,
            "retain_async": retain_async,
        }
        if document_id:
            call_kwargs["document_id"] = document_id
            # update_mode 仅在同 document_id 写入时才有意义（文档级替换/追加）
            if update_mode:
                call_kwargs["update_mode"] = update_mode
        if retain_async:
            # 异步写入的幂等 id（同步 retain 下 operation_id 被客户端丢弃，
            # 传了只会造成"原样回传假 id"）
            call_kwargs["operation_id"] = operation_id or str(uuid.uuid4())
        if extract:
            result = await _aretain_with_retry(**call_kwargs)
        else:
            await ensure_direct_strategy(_client, bank)
            result = await _aretain_batch_with_retry(
                bank_id=bank,
                items=[_direct_store_item(call_kwargs)],
                document_id=document_id or None,
                retain_async=retain_async,
                **({"operation_id": call_kwargs["operation_id"]} if retain_async else {}),
            )
        # 同步 retain：文档 id（调用方给定/服务端生成）即真实落库锚点；
        # 异步 retain：回传 operation_id（调用方幂等 id）。
        mem_id = ""
        if document_id:
            mem_id = document_id
        elif retain_async:
            mem_id = str(getattr(result, "operation_id", "") or "")
        else:
            # 同步且无 document_id：aretain 给真实 id 则透传；客户端未拿到
            # id 时宁缺毋假——operation_id 是调用方幂等 id 不是落库锚点，
            # 顶替回传会让 delete/update 定向通路打到不存在的锚点。
            mem_id = str(getattr(result, "id", "") or "")
        await _on_demand_note_write()
        return {"id": mem_id, "stored": True, "metadata": meta}
    except Exception as e:
        logger.warning("[hindsight.retain] 调用失败 | error=%s", e)
        return {"id": "", "stored": False, "error": str(e)}


# ── A4 thread-tag 召回：把「跨 bank 召回」转化为 tag 过滤（BUG-76 用户裁定）──


async def _recall_target_banks(own_bank: str) -> list[str]:
    """thread-tag 召回的 bank 扇出序（上限 _RECALL_BANK_FANOUT_CAP，见常量注）。

    自身 bank 优先（tag 过滤下保底命中），随后 default 与其余 thread-*
    （字典序）。bank 发现失败（list_banks 报错/能力缺失）降级仅自身 bank——
    发现面是只读辅助通路，部分结果好于失败；warn 留痕可排查。
    """
    banks = [own_bank]
    listing = await hindsight_list_banks()
    if not isinstance(listing, dict) or listing.get("error"):
        logger.warning(
            "[hindsight.recall] bank 发现失败，thread-tag 召回降级自身 bank | detail=%s",
            listing.get("error") if isinstance(listing, dict) else listing,
        )
        return banks
    default_bank = _resolve_bank_id(None)
    extras = sorted(
        {
            str(b)
            for b in (listing.get("banks") or [])
            if b and str(b) != own_bank and (str(b) == default_bank or str(b).startswith(_THREAD_BANK_PREFIX))
        }
    )
    return (banks + extras)[:_RECALL_BANK_FANOUT_CAP]


async def _recall_across_banks(own_bank: str, query: str, tag_groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """thread-tag 跨 bank 召回：逐 bank arecall（tag_groups 服务端过滤）合并。

    并发扇出（每 bank 一次向量检索，总耗时≈最慢 bank）；单 bank 失败诚实
    上抛（与单 bank recall 同风格，吞错会把降级包成假成功）。跨 bank 按 id
    去重（同一记忆单元只落一个 bank，防御合并重复）；排序截断归调用方统一
    处理。
    """
    banks = await _recall_target_banks(own_bank)
    responses = await asyncio.gather(*(_client.arecall(bank_id=b, query=query, tag_groups=tag_groups) for b in banks))
    merged: dict[str, dict[str, Any]] = {}
    for response in responses:
        for item in _recall_items(response):
            merged.setdefault(str(item.get("id", "")), item)
    return list(merged.values())


@plugin.tool(
    name="hindsight.recall",
    schema={
        "type": "object",
        "properties": {
            "bank_id": {
                "type": "string",
                "description": "Memory bank id (tenant isolation key)",
            },
            "query": {"type": "string", "description": "Recall query"},
            "top_k": {
                "type": "integer",
                "default": 5,
                "minimum": 1,
                "maximum": 100,
            },
            "memory_type": {
                "type": "string",
                "description": "Optional client-side filter by memory_type",
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional server-side tag filter. A thread tag "
                '("thread-X" or "session:thread-X") triggers cross-bank '
                "recall: fan out over session banks (capped) with boolean tag "
                "groups, so session-X memories match wherever they landed.",
            },
            "tags_match": {
                "type": "string",
                "default": "any",
                "description": "Tag match mode: any/all/any_strict/all_strict/exact",
            },
        },
        "required": ["query"],
    },
    description="Recall relevant memories from a hindsight bank",
)
async def hindsight_recall(
    query: str,
    bank_id: str = "",
    top_k: int = 5,
    memory_type: str | None = None,
    tags: list[str] | None = None,
    tags_match: str = "any",
) -> dict[str, Any]:
    """Recall memories via hindsight client.arecall.

    memory_type 用作 tags 服务端过滤(type:<memory_type>)；tags/tags_match
    为调用方（memory 工具层 filter.tags）的显式标签过滤——服务端 tags 过滤
    是精确匹配面，比语义召回可靠（2026-08-22 真机实证）。

    空 query 直接拒绝（hindsight 服务端对空 query 必 422：
    "query must contain at least one word character"——list 工具先于查询判空）。
    """
    if _client is None:
        await _wait_backend_ready("recall")
    if _client is None:
        return _degrade_dict("recall")
    if not query or not query.strip():
        return {"results": [], "total": 0, "error": "query is required (empty query rejected)"}

    try:
        bank = _resolve_bank_id(bank_id)
        # memory_type（type: 前缀）与调用方 tags 合并后一次投给服务端——
        # 覆盖式赋值会在同传时丢掉 memory_type 过滤（pipeline chunk 检索
        # 同时带 memory_type=chunk + tags=[pipeline:{id}] 的场景）。
        merged_tags: list[str] = []
        if memory_type:
            merged_tags.append(f"type:{memory_type}")
        if tags:
            merged_tags.extend(tags)
        # A4 thread-tag 召回：tags 含 thread tag（"thread-X"/"session:thread-X"）
        # → 跨 bank 扇出 + tag_groups 布尔过滤（agent 传自己的 thread tag 即可
        # 查到自己会话的记忆，无论落在哪个 bank）；否则维持单 bank 现行为
        # （含 pipeline:{id} 等业务 tag 的既有平铺过滤面不触发扇出）。
        thread_tags = _thread_tag_filters(merged_tags)
        if thread_tags:
            items = await _recall_across_banks(bank, query, _build_tag_groups(merged_tags, thread_tags, tags_match))
        else:
            kwargs: dict[str, Any] = {"bank_id": bank, "query": query}
            if merged_tags:
                kwargs["tags"] = merged_tags
                kwargs["tags_match"] = tags_match or "any"
            result = await _client.arecall(**kwargs)
            items = _recall_items(result)
        # 相关度排序 + top_k 截断：RecallResult 的分数在嵌套 scores.final
        # （顶层无 score 键，读取归各消费方映射层），召回条数由 token 预算
        # 驱动与 top_k 无关——按 final 降序排并截断 top_k，「检索数量」契约
        # 才成立（跨 bank 合并与单 bank 同一口径）。
        limit = max(1, int(top_k or 5))
        items.sort(key=_recall_final_score, reverse=True)
        items = items[:limit]
        return {"results": items, "total": len(items)}
    except Exception as e:
        logger.warning("[hindsight.recall] 调用失败 | error=%s", e)
        return {"results": [], "total": 0, "error": str(e)}


@plugin.tool(
    name="hindsight.reflect",
    schema={
        "type": "object",
        "properties": {
            "bank_id": {
                "type": "string",
                "description": "Memory bank id (tenant isolation key)",
            },
        },
    },
    description="Trigger hindsight reflection/consolidation on a bank",
)
async def hindsight_reflect(bank_id: str = "", query: str = "") -> dict[str, Any]:
    """Trigger hindsight reflection via areflect.

    query 缺省时用一个通用查询触发反思/巩固。
    """
    if _client is None:
        await _wait_backend_ready("reflect")
    if _client is None:
        return _degrade_dict("reflect")

    try:
        bank = _resolve_bank_id(bank_id)
        result = await _client.areflect(bank_id=bank, query=query or _DEFAULT_REFLECT_QUERY)
        if hasattr(result, "model_dump"):
            return result.model_dump()
        if isinstance(result, dict):
            return result
        return {"result": str(result)}
    except Exception as e:
        logger.warning("[hindsight.reflect] 调用失败 | error=%s", e)
        return {"error": str(e)}


@plugin.tool(
    name="hindsight.summarize",
    schema={
        "type": "object",
        "properties": {
            "bank_id": {
                "type": "string",
                "description": "Memory bank id (tenant isolation key)",
            },
            "query": {"type": "string", "description": "摘要聚焦的查询（缺省总结最近记忆）"},
            "top_k": {"type": "integer", "default": 20, "description": "recall 检索条数"},
            "memory_type": {"type": "string", "description": "按记忆类型过滤检索"},
        },
    },
    description="Summarize relevant memories via recall + reflection (SUMMARY injection)",
)
async def hindsight_summarize(
    bank_id: str = "", query: str = "", top_k: int = 20, memory_type: str = ""
) -> dict[str, Any]:
    """摘要注入：recall 检索相关记忆 → reflect 反思整合 → 返回摘要文本。

    经 tool-executor.invoke 跨进程调用；失败返回降级 dict（含 error），不抛异常。
    """
    if _client is None:
        await _wait_backend_ready("summarize")
    if _client is None:
        return _degrade_dict("summarize")

    try:
        bank = _resolve_bank_id(bank_id)
        # arecall 无 top_k/memory_type 形参（透传会 TypeError 被 except 降级
        # 吞掉）：memory_type 走 tags 服务端过滤（与 hindsight_recall 同款）；
        # 检索量由 arecall 的 token 预算驱动，top_k
        # 仅作召回计数的上报上限，不再透传。
        recall_kwargs: dict[str, Any] = {"bank_id": bank, "query": query or ""}
        if memory_type:
            recall_kwargs["tags"] = [f"type:{memory_type}"]
            recall_kwargs["tags_match"] = "any"
        recall = await _client.arecall(**recall_kwargs)
        recalled_count = 0
        recall_results = getattr(recall, "results", None)
        if isinstance(recall_results, list):
            recalled_count = min(len(recall_results), max(0, top_k))
        elif isinstance(recall, dict):
            items = recall.get("results")
            recalled_count = len(items) if isinstance(items, list) else 0

        reflect = await _client.areflect(bank_id=bank, query=query or _DEFAULT_REFLECT_QUERY)
        summary_text = _extract_summary_text(reflect)
        if not summary_text:
            summary_text = "（无摘要内容）"
        return {
            "summary": summary_text,
            "recalled": recalled_count,
            "operation": "summarize",
        }
    except Exception as e:
        logger.warning("[hindsight.summarize] 调用失败 | error=%s", e)
        return {"error": str(e), "operation": "summarize"}


@plugin.tool(
    name="hindsight.delete",
    schema={
        "type": "object",
        "properties": {
            "bank_id": {
                "type": "string",
                "description": "Memory bank id (tenant isolation key)",
            },
            "memory_id": {
                "type": "string",
                "description": "Optional specific memory id to delete; if omitted deletes the whole bank",
            },
        },
    },
    description="Delete memories from a hindsight bank",
)
async def hindsight_delete(bank_id: str = "", memory_id: str = "") -> dict[str, Any]:
    """Delete memories from a hindsight bank.

    - memory_id 是文档 id：documents.delete_document 级联删除该文档及其全部
      记忆单元（真删除通路）。
    - memory_id 是记忆单元 id（retrieve 返回 RecallResult 的 id，documents
      直删 404）：按单元解析父文档后级联删除——残留条目可清理。
    - memory_id 缺省：删整个 bank（adelete_bank，既有语义保留）。
    """
    if _client is None:
        await _wait_backend_ready("delete")
    if _client is None:
        return _degrade_dict("delete")

    try:
        bank = _resolve_bank_id(bank_id)
        if memory_id:
            documents_api = getattr(_client, "documents", None)
            if documents_api is None or not hasattr(documents_api, "delete_document"):
                return {"deleted": False, "error": "client has no documents.delete_document"}
            # 先按文档直删（delete_document 级联删 document + 全部记忆单元）
            try:
                resp = await documents_api.delete_document(bank_id=bank, document_id=memory_id)
                deleted = _deleted_from_response(resp)
                doc_error: str | None = None
            except Exception as e:
                deleted = False
                doc_error = str(e)
            if deleted:
                return {"deleted": True, "memory_id": memory_id}
            # 单元 id 回退：retrieve 给的是记忆单元 id，documents API 只认
            # 文档 id——按单元解析父文档后级联删除（残留条目可清理）。
            doc_id = await _resolve_unit_document_id(bank, memory_id)
            if doc_id:
                resp = await documents_api.delete_document(bank_id=bank, document_id=doc_id)
                return {
                    "deleted": _deleted_from_response(resp),
                    "memory_id": memory_id,
                    "document_id": doc_id,
                }
            return {
                "deleted": False,
                "memory_id": memory_id,
                "error": (
                    f"memory id 既非文档也查不到所属记忆单元（不存在或已删除）| detail={doc_error or 'not found'}"
                ),
            }
        # 无 memory_id：删整个 bank
        deleter = getattr(_client, "adelete_bank", None) or getattr(_client, "adelete", None)
        if deleter is None:
            return {"deleted": False, "error": "client has no delete method"}
        result = deleter(bank_id=bank)
        # async 方法调用返回协程——必须 await（callable(coro) 恒 False 的
        # 守卫不会 await，删库会假成功）
        if asyncio.iscoroutine(result):
            result = await result
        return {"deleted": True}
    except Exception as e:
        logger.warning("[hindsight.delete] 调用失败 | error=%s", e)
        return {"deleted": False, "error": str(e)}


async def _resolve_unit_document_id(bank_id: str, memory_id: str) -> str | None:
    """记忆单元 id → 父文档 id（documents API 只认文档 id，删除回退用）。

    get_memory 返回形态 tolerant（pydantic model_dump / dict / __dict__）；
    能力缺失或解析失败返回 None——删除面照常诚实失败，不吞错误。
    """
    memory_api = getattr(_client, "memory", None)
    if memory_api is None:
        return None
    getter = getattr(memory_api, "get_memory", None)
    if not callable(getter):
        return None
    try:
        unit = await getter(bank_id=bank_id, memory_id=memory_id)
    except Exception as exc:  # noqa: BLE001 — 解析失败按"不可解析"降级，删除面照常诚实失败
        logger.debug(
            "[hindsight] unit 文档 id 解析失败（按不可解析处理）| bank=%s memory=%s error=%s", bank_id, memory_id, exc
        )
        return None
    if hasattr(unit, "model_dump"):
        unit = unit.model_dump()
    elif not isinstance(unit, dict):
        unit = vars(unit) if hasattr(unit, "__dict__") else {}
    doc_id = str((unit or {}).get("document_id", "") or "")
    return doc_id or None


@plugin.tool(
    name="hindsight.import_document",
    schema={
        "type": "object",
        "properties": {
            "bank_id": {
                "type": "string",
                "description": "Memory bank id (tenant isolation key)",
            },
            "text": {
                "type": "string",
                "description": "Document text to import (mutually exclusive with file_path)",
            },
            "file_path": {
                "type": "string",
                "description": "Path to a .txt/.md file to import",
            },
            "knowledge_name": {
                "type": "string",
                "description": "Optional knowledge label for the imported doc",
            },
        },
    },
    description="Import a text document into a hindsight bank (single whole-document "
    "retain; chunking and extraction follow the bank's native pipeline config)",
)
async def hindsight_import_document(
    bank_id: str = "",
    text: str | None = None,
    file_path: str | None = None,
    knowledge_name: str | None = None,
) -> dict[str, Any]:
    """Import a document: read file (txt/md only) or use text, single whole-document retain.

    客户端零切块（切块/抽取归 bank 所配的上游原生摄取管线——concise/verbatim/
    chunks 由 bank 级 retain_extraction_mode 决定，本工具不干预）。标题双通道
    （与 KB 域同款，ADR 2026-11-19 决策5）：内容头部前置 ``# {name}``（首 chunk
    向量化含标题语义）+ aretain context=name（逐条 fact 记录携带归属）。

    Rejects non-txt/md file paths with an error dict (no retain).
    """
    if _client is None:
        await _wait_backend_ready("import_document")
    if _client is None:
        return _degrade_dict("import_document")

    # 解析文本来源
    raw_text = text
    if file_path:
        ext = os.path.splitext(file_path)[1].lower()
        if ext not in _ALLOWED_DOC_EXTS:
            return {
                "error": f"unsupported file type: {ext or '(none)'}. Only {_ALLOWED_DOC_EXTS} are allowed.",
                "chunks_imported": 0,
            }
        try:
            with open(file_path, encoding="utf-8") as fh:
                raw_text = fh.read()
        except Exception as e:
            return {"error": f"failed to read file: {e}", "chunks_imported": 0}

    if not raw_text or not raw_text.strip():
        return {
            "error": "no text provided (pass text or file_path)",
            "chunks_imported": 0,
        }

    try:
        bank = _resolve_bank_id(bank_id)
        name = knowledge_name or "document"
        await _client.aretain(
            bank_id=bank,
            content=f"# {name}\n\n{raw_text.strip()}",
            context=name,
            metadata={
                "memory_type": "semantic",
                "knowledge_name": name,
                "source": "import_document",
            },
            tags=["type:semantic"],
        )
        await _on_demand_note_write()
        return {"chunks_imported": 1, "knowledge_name": name}
    except Exception as e:
        logger.warning("[hindsight.import_document] 导入失败 | error=%s", e)
        return {"chunks_imported": 0, "knowledge_name": knowledge_name, "error": str(e)}


@plugin.tool(
    name="hindsight.get_documents",
    schema={
        "type": "object",
        "properties": {
            "bank_id": {
                "type": "string",
                "description": "Memory bank id (tenant isolation key)",
            },
            "document_id": {
                "type": "string",
                "description": "Exact document id for single-document fetch (when given, tags/q are ignored)",
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Server-side tag filter (e.g. ['review_id:<id>'])",
            },
            "tags_match": {
                "type": "string",
                "default": "any_strict",
                "description": "Tag match mode: any/all/any_strict/all_strict/exact",
            },
            "q": {
                "type": "string",
                "description": "Case-insensitive substring filter on document id",
            },
            "limit": {
                "type": "integer",
                "default": 20,
                "minimum": 1,
                "maximum": 100,
            },
        },
    },
    description="Get raw documents (original_text + metadata) from a hindsight bank "
    "(read-only; cold-read exact recovery, not extracted facts)",
)
async def hindsight_get_documents(
    bank_id: str = "",
    document_id: str = "",
    tags: list[str] | None = None,
    tags_match: str = "any_strict",
    q: str = "",
    limit: int = 20,
) -> dict[str, Any]:
    """按 bank/tags/document_id 取回文档原文（只读）。

    冷读定向面：recall 返回抽取后事实（world/observation/experience），
    原文 JSON 永不命中、types=['memory'] 422（2026-08-19 真实 API 取证）；
    documents API 才保有 original_text。list_documents 条目不含原文
    （仅 metadata/tags/计数），故逐条 get_document 补齐。

    - document_id 给定 → get_document 直查；404 → 空结果（not found 语义）。
    - 否则 list_documents（服务端 tags 过滤，any_strict = OR 且排除无 tag）
      → 逐条 get_document 补 original_text（单条失败降级返回条目本身）。
    """
    if _client is None:
        await _wait_backend_ready("get_documents")
    if _client is None:
        return _degrade_dict("get_documents")

    def _to_dict(doc: Any) -> dict[str, Any]:
        if hasattr(doc, "model_dump"):
            doc = doc.model_dump()
        elif not isinstance(doc, dict) and hasattr(doc, "__dict__"):
            doc = vars(doc)
        return dict(doc) if isinstance(doc, dict) else {}

    try:
        bank = _resolve_bank_id(bank_id)
        documents: list[dict[str, Any]] = []
        if document_id:
            try:
                doc = await _client.documents.get_document(bank_id=bank, document_id=document_id)
            except Exception as e:
                if getattr(e, "status", None) == 404:
                    return {"documents": [], "total": 0}
                raise
            documents.append(_to_dict(doc))
        else:
            kwargs: dict[str, Any] = {"bank_id": bank, "limit": max(1, limit)}
            if tags:
                kwargs["tags"] = tags
                kwargs["tags_match"] = tags_match or "any_strict"
            if q:
                kwargs["q"] = q
            listing = await _client.documents.list_documents(**kwargs)
            items = list(getattr(listing, "items", None) or [])
            for item in items:
                doc_dict = _to_dict(item)
                doc_id = str(doc_dict.get("id", "") or "")
                if not doc_id:
                    documents.append(doc_dict)
                    continue
                try:
                    full = await _client.documents.get_document(bank_id=bank, document_id=doc_id)
                except Exception:
                    # 单条原文取失败不炸整个列举（降级返回条目本身）
                    documents.append(doc_dict)
                    continue
                merged = _to_dict(full)
                # list 条目字段补缺（full 未提供的键不丢）
                for key, value in doc_dict.items():
                    merged.setdefault(key, value)
                documents.append(merged)
        return {"documents": documents, "total": len(documents)}
    except Exception as e:
        logger.warning("[hindsight.get_documents] 调用失败 | error=%s", e)
        return {"documents": [], "total": 0, "error": str(e)}


@plugin.tool(
    name="hindsight.list_banks",
    schema={"type": "object", "properties": {}},
    description="List all memory bank ids in the hindsight instance (bank discovery for cross-bank listing surfaces)",
)
async def hindsight_list_banks() -> dict[str, Any]:
    """列举实例全部 bank id（跨 bank 列表面的发现通路，只读）。

    memory 工具按会话 bank 落库，列表面（记忆页列表/统计）先发现 bank
    集合再逐 bank 取文档，否则只见默认 bank。
    """
    if _client is None:
        await _wait_backend_ready("list_banks")
    if _client is None:
        return _degrade_dict("list_banks")

    try:
        banks_api = getattr(_client, "banks", None)
        if banks_api is None or not hasattr(banks_api, "list_banks"):
            return {"banks": [], "error": "client has no banks.list_banks"}
        listing = await banks_api.list_banks()
        if hasattr(listing, "model_dump"):
            listing = listing.model_dump()
        if isinstance(listing, dict):
            items = listing.get("banks")
        else:
            items = getattr(listing, "banks", None)
        bank_ids: list[str] = []
        for item in items or []:
            bid = (
                str(item.get("bank_id", "") or "")
                if isinstance(item, dict)
                else str(getattr(item, "bank_id", "") or "")
            )
            if bid:
                bank_ids.append(bid)
        return {"banks": bank_ids, "total": len(bank_ids)}
    except Exception as e:
        logger.warning("[hindsight.list_banks] 调用失败 | error=%s", e)
        return {"banks": [], "error": str(e)}


# ═══════════════════════════════════════════════════════════
# 生命周期
# ═══════════════════════════════════════════════════════════


def _project_root() -> str:
    """插件目录 plugins/shared/hindsight_memory → 项目根上溯 4 级。"""
    return os.path.abspath(os.path.join(_THIS_DIR, "..", "..", ".."))


def _user_space_path(*parts: str) -> str | None:
    """用户空间落点（统一用户空间公理：读侧恒用户层优先）；不可用返回 None。"""
    try:
        from _root_api import user_root  # noqa: PLC0415
    except ImportError:
        return None
    root = user_root()
    return os.path.join(str(root), *parts) if root else None


def _load_env_file() -> dict[str, str]:
    """读 .env 全量 key=value（用户空间 .env 优先，项目根 .env 为旧版回落）。

    供应商 key 解析链（_resolve_env_ref）：进程环境优先，.env 兜底——invoker 的
    env_delta_overlay 不保证把供应商 key 泡进 sidecar 进程环境。此处仅补读取，
    不改写任何内核/全局配置，未找到 key 返回空继续（health server 照起，
    向量写入时才失败）。安装形态下项目根指向安装目录，直读会漏掉设置页写入
    用户空间的 key（2026-09-28 配置读写单源化审计）。
    """
    candidates = [p for p in (_user_space_path(".env"), os.path.join(_project_root(), ".env")) if p]
    out: dict[str, str] = {}
    for env_path in candidates:
        if not os.path.isfile(env_path):
            continue
        try:
            with open(env_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, _, v = line.partition("=")
                    out[k.strip()] = v.strip().strip('"').strip("'")
        except OSError as exc:
            logger.debug("[hindsight] .env 读取失败（按无附加配置处理）| path=%s error=%s", env_path, exc)
            continue
        break
    return out


def _load_llm_yaml() -> dict[str, Any] | None:
    """读系统模型注册真值 llm.yaml（用户空间优先，安装目录为旧版回落）。

    缺失/损坏返回 None，调用方按段降级（不阻塞启动）。
    """
    import yaml  # noqa: PLC0415  # SDK 传递依赖，插件 venv 必有

    user_path = _user_space_path("config", "plugins", "llm", "llm.yaml")
    candidates = [
        p
        for p in (
            user_path,
            os.path.join(_project_root(), "config", "plugins", "llm", "llm.yaml"),
        )
        if p
    ]
    for path in candidates:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = yaml.safe_load(f)
        except (OSError, yaml.YAMLError) as exc:
            logger.warning(
                "[hindsight] llm.yaml 读取失败（按段降级，本段返回 None）: %s | %s",
                path,
                exc,
            )
            return None
        return data if isinstance(data, dict) else None
    return None


def _manifest_model_config() -> dict[str, str]:
    """读本插件 manifest 内联配置字段（config_files[].fields 的 name→default）。

    单一真值裁定（2026-09-02）：字段值内联于 manifest，设置页保存写回本文件；
    manifest 变更经 watcher 触发 respawn，下次进程启动即读到新值。
    """
    try:
        with open(os.path.join(_THIS_DIR, "plugin.json"), encoding="utf-8") as f:
            manifest = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        # 配置缺省有内置兜底，不阻断启动；但缺配置与"无配置字段"必须可区分排查
        logger.warning("plugin.json 读取失败，配置字段回退内置默认 | error=%s", e)
        return {}
    out: dict[str, str] = {}
    for entry in manifest.get("config_files") or []:
        for field in entry.get("fields") or []:
            name = field.get("name")
            if name:
                out[str(name)] = str(field.get("default") or "")
    return out


# 非 OpenAI 兼容端点的 provider type（协议不同，openai provider 直连必失败）。
# zai/minimax 等 type 虽非 "openai"，端点实测 OpenAI 兼容（探针 2026-09-07）。
_NON_OPENAI_PROVIDER_TYPES = frozenset({"anthropic", "gemini"})

# 本地向量模式（用户裁定 2026-10-10：Embedding 段未配置走本地，不回落系统默认
# 云端——远端账户余额耗尽即 402 崩退）。onnx 后端 + BAAI/bge-m3：与 llm.yaml
# 系统默认嵌入同款同 1024 维，存量向量库免清库直换；onnxruntime 随 hindsight
# venv 预装，transformers 由 requirements.txt 的 local-onnx extra 供给；模型经
# HF 镜像自动下载（huggingface.co 直连不可达、hf-mirror.com 可达，探针
# 2026-10-09），禁 xet 协议——hf-mirror 对 xet 元数据协商不完整（实测
# FileMetadataError，纯 HTTP 路径稳定）。query/passage 前缀
# 置空：bge-m3 不用 E5 式前缀，与此前云端嵌入口径一致，新旧向量可混检。
_HF_MIRROR_ENDPOINT = "https://hf-mirror.com"

_LOCAL_EMBEDDINGS_ENVS = {
    "HINDSIGHT_API_EMBEDDINGS_PROVIDER": "onnx",
    "HINDSIGHT_API_EMBEDDINGS_ONNX_MODEL_ID": "BAAI/bge-m3",
    "HINDSIGHT_API_EMBEDDINGS_ONNX_QUERY_PREFIX": "",
    "HINDSIGHT_API_EMBEDDINGS_ONNX_PASSAGE_PREFIX": "",
    # bge-m3 输出维度（WP-K 按需化前提：lazy 档启动期不加载模型，迁移/建库需要
    # 显式维度——检测值与 1024 一致，行为中性；显式声明使「不加载模型也能建库」成立）
    "HINDSIGHT_API_EMBEDDINGS_ONNX_DIMENSIONS": "1024",
    "HF_ENDPOINT": _HF_MIRROR_ENDPOINT,
    "HF_HUB_DISABLE_XET": "1",
}


def _use_local_embeddings() -> None:
    """注入本地向量模式环境（显式 env 逐键最高优先，已设值不覆盖）。"""
    for env_key, value in _LOCAL_EMBEDDINGS_ENVS.items():
        if not os.environ.get(env_key):
            os.environ[env_key] = value


def _apply_llm_env() -> None:
    """把 HINDSIGHT_API_* 配置写入环境变量（hindsight-api 从 env 读取配置）。

    注意:hindsight-api 用的是 HINDSIGHT_API_ 前缀(不是 HINDSIGHT_)。

    配置真值 = 系统 LLM 注册（config/plugins/llm/llm.yaml）+ 本插件配置字段选型
    （ADR 2026-09-07-hindsight-llm-follow-system）。每段独立解析，优先级：

      显式 HINDSIGHT_API_* env（逃生口，逐键最高优先）
        > 本插件配置 llm_model / embedding_model（非空时）
        > 系统默认 defaults.chat（仅 LLM 段；Embedding 段无系统默认回落——
          用户裁定 2026-10-10：未配置 → 本地向量模式，见 _use_local_embeddings）

    LLM 段 provider type 为 anthropic/gemini（非 OpenAI 兼容端点）时警告并跳过；
    Embedding 段解析失败（llm.yaml 无条目 / 非 OpenAI 兼容）兜底本地向量，不再
    「跳过注入」留漂移。缺 llm.yaml 时 LLM 段不注入、Embedding 段走本地。key
    未配置警告不阻塞（health server 照起，调用期才失败）。云端 Embedding 模型
    条目声明 dimension 时透传 HINDSIGHT_API_EMBEDDINGS_OPENAI_DIMENSIONS——
    显式 dimensions 下 hindsight 跳过启动期嵌入维度探测请求；未声明不注入，
    维持其内置探测行为。Reranker 固定 rrf（Reciprocal Rank Fusion，无需下载
    模型，避免 HF 被墙）。
    """
    log = logging.getLogger(__name__)
    env_file = _load_env_file()
    llm_cfg = _load_llm_yaml()
    if llm_cfg is None:
        log.warning(
            "hindsight 配置: config/plugins/llm/llm.yaml 缺失或损坏，LLM 段不注入"
            "（可用 HINDSIGHT_API_* 显式指定）；Embedding 段走本地向量模式"
        )
        _use_local_embeddings()
    else:
        defaults = llm_cfg.get("defaults") or {}
        model_cfg = _manifest_model_config()
        sections = (
            (
                "LLM",
                "llm_model",
                "chat",
                {
                    "HINDSIGHT_API_LLM_PROVIDER": "openai",
                    "HINDSIGHT_API_LLM_BASE_URL": "{api_base}",
                    "HINDSIGHT_API_LLM_MODEL": "{model_name}",
                    "HINDSIGHT_API_LLM_API_KEY": "{api_key}",
                },
            ),
            (
                "Embedding",
                "embedding_model",
                "embedding",
                {
                    "HINDSIGHT_API_EMBEDDINGS_PROVIDER": "openai",
                    "HINDSIGHT_API_EMBEDDINGS_OPENAI_BASE_URL": "{api_base}",
                    "HINDSIGHT_API_EMBEDDINGS_OPENAI_MODEL": "{model_name}",
                    "HINDSIGHT_API_EMBEDDINGS_OPENAI_API_KEY": "{api_key}",
                    "HINDSIGHT_API_EMBEDDINGS_OPENAI_DIMENSIONS": "{dimension}",
                },
            ),
        )
        for section, cfg_field, sys_default, envs in sections:
            chosen = model_cfg.get(cfg_field, "").strip()
            if section != "Embedding":
                # LLM 段维持「未配置跟随系统默认云端」（智谱云端健康；本地推理栈
                # 仅覆盖 embedding，LLM 无本地配置源）。
                chosen = chosen or str(defaults.get(sys_default) or "").strip()
            resolved = _resolve_model_endpoint(chosen, llm_cfg, env_file) if chosen else None
            if section == "Embedding" and (
                resolved is None or resolved[3] in _NON_OPENAI_PROVIDER_TYPES
            ):
                # Embedding 段条件化（用户裁定 2026-10-10）：未配置不回落系统默认
                # 云端；已配置但解析失败（llm.yaml 无条目 / provider 非 OpenAI
                # 兼容）同样兜底本地，不再「跳过注入」留漂移。
                if chosen:
                    log.warning(
                        "hindsight Embedding段: 模型 id %r 解析失败（llm.yaml 无条目或 provider 非 OpenAI 兼容），兜底本地向量",
                        chosen,
                    )
                else:
                    log.info("hindsight Embedding段: 未配置模型，使用本地向量模式")
                _use_local_embeddings()
                continue
            if resolved is None:
                if chosen:
                    log.warning(
                        "hindsight %s段: 模型 id %r 在 llm.yaml 无条目，跳过注入",
                        section,
                        chosen,
                    )
                continue
            api_base, model_name, api_key, provider_type, dimension = resolved
            if provider_type in _NON_OPENAI_PROVIDER_TYPES:
                log.warning(
                    "hindsight %s段: 模型 %s 的 provider type=%r 非 OpenAI 兼容端点，跳过注入",
                    section,
                    chosen,
                    provider_type,
                )
                continue
            if not api_base:
                log.warning(
                    "hindsight %s段: 模型 %s 的 api_base 在模型条目与 provider 条目均为空，"
                    "BASE_URL 不注入——OpenAI 兼容客户端将回落公网默认端点，调用期必失败",
                    section,
                    chosen,
                )
            for env_key, tpl in envs.items():
                if os.environ.get(env_key):
                    continue
                value = {
                    "{api_base}": api_base,
                    "{model_name}": model_name,
                    "{api_key}": api_key,
                    "{dimension}": dimension,
                }.get(tpl, tpl)
                if value:
                    os.environ[env_key] = value
    if not os.environ.get("HINDSIGHT_API_RERANKER_PROVIDER"):
        os.environ["HINDSIGHT_API_RERANKER_PROVIDER"] = "rrf"


def _hindsight_api_up(base_url: str) -> bool:
    """探测既有 hindsight-api /health 是否就绪（幂等复用常驻实例）。"""
    import urllib.request  # noqa: PLC0415

    try:
        with urllib.request.urlopen(f"{base_url}/health", timeout=2) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def _spawn_stream_drain(process: Any, stream_name: str, log_path: str) -> None:
    """排空子进程指定管道流（"stdout"/"stderr"）→ 父进程侧 RotatingFileHandler（daemon 线程）。

    为什么不把文件 fd 直接交给子进程：子进程持 fd 自写完全绕过父进程
    handler，轮转永不触发、磁盘无界。PIPE + 父侧排空线程是轮转约束
    真实生效的唯一形态；handler 逐条 flush，崩溃 tail 诊断照常可用。

    stdout 同待遇（装机 2026-11-05 §B3）：500 的服务端 traceback 与启动横幅
    不再落 DEVNULL 黑洞，可落盘诊断。
    """
    drain_logger = logging.getLogger(f"hindsight_api.{stream_name}")
    drain_logger.setLevel(logging.INFO)
    drain_logger.propagate = False

    def _drain() -> None:
        try:
            handler = _build_stream_log_handler(log_path)
        except Exception as e:  # noqa: BLE001 — 落盘日志不可建也是排空失败，自终止留痕
            drain_logger.warning("%s 排空异常终止: %s", stream_name, e)
            return
        drain_logger.addHandler(handler)
        try:
            stream = getattr(process, stream_name)
            if stream is not None:
                for raw in iter(stream.readline, b""):
                    text = raw.decode("utf-8", errors="replace").rstrip()
                    if text:
                        drain_logger.info("%s", text)
        except Exception as e:  # noqa: BLE001 — 排空线程自终止，失败留痕
            drain_logger.warning("%s 排空异常终止: %s", stream_name, e)
        finally:
            drain_logger.removeHandler(handler)
            handler.close()

    import threading  # noqa: PLC0415

    threading.Thread(target=_drain, name=f"hindsight-{stream_name}-drain", daemon=True).start()


# ── 向量模型按需化运行面（FP-EMB；上游最小入口 patch 的插件侧消费）────────


def _apply_on_demand_env(cfg: OnDemandConfig) -> None:
    """deferred 档把按需化开关注入子进程 env（setdefault：显式 env 逃生口最高优先）。

    API 子进程从 env 读配置（`_build_api_env` 以 os.environ.copy() 为底）；未打
    patch 的上游对未知 env 键不敏感（惰性忽略）——退化形态=现状语义（eager+sync），
    不破坏写入/检索。
    """
    if not cfg.scheduler_enabled:
        return
    os.environ.setdefault("HINDSIGHT_API_EMBEDDINGS_WRITE_DEFERRED", "1")
    os.environ.setdefault("HINDSIGHT_API_EMBEDDINGS_LAZY_LOAD", "1")
    if cfg.model_idle_unload_secs > 0:
        os.environ.setdefault("HINDSIGHT_API_EMBEDDINGS_IDLE_UNLOAD_SECS", str(cfg.model_idle_unload_secs))


def _resolve_on_demand_config_from(config: dict[str, Any]) -> OnDemandConfig:
    """内核注入配置 → 按需化五旋钮（FP-EMB AC-8）。

    注入形态按 config_files[].id 命名空间嵌套（内核 build_injected_config，同
    cost_control 约定）：``{"embedding_on_demand": {...}}``；未携带/形态非 dict
    时回落 manifest 内联字段（_manifest_model_config：设置页保存写回本文件的
    既有约定，字段值 str 形态由 resolve_config 统一解析）。两源合并注入优先。
    """
    injected = config.get("embedding_on_demand") if isinstance(config, dict) else None
    base = _manifest_model_config()
    merged = {**base, **injected} if isinstance(injected, dict) else base
    return resolve_on_demand_config(merged)


async def _start_on_demand_scheduler(base_url: str) -> None:
    """deferred 档启动触发调度器 + 兜底轮询（client 在位后调用，幂等）。

    上游 patch 缺失探测：status 端点 404 = 未打 patch → 按需化不生效（上游按
    默认 eager+sync 跑），warn 一次性留痕；调度器不起（无账本可判）。
    """
    global _on_demand, _on_demand_task
    if _on_demand_cfg is None or not _on_demand_cfg.scheduler_enabled or _on_demand is not None:
        return
    try:
        await asyncio.to_thread(_admin_embeddings_request, base_url, "/v1/default/embeddings/status")
    except Exception as exc:  # noqa: BLE001 —— 404/连接失败都按 patch 缺失处理
        logger.warning(
            "[hindsight.on-demand] 上游 embeddings 管理端点不可达（%s）——按需化未生效，"
            "上游按现状语义运行（eager 预载 + 写入即向量化）",
            exc,
        )
        return

    def _status_fn() -> Any:
        return asyncio.to_thread(_admin_embeddings_request, base_url, "/v1/default/embeddings/status")

    def _trigger_fn(reason: str) -> Any:
        return asyncio.to_thread(_admin_embeddings_request, base_url, "/v1/default/embeddings/backfill", "POST")

    _on_demand = EmbeddingOnDemand(_on_demand_cfg, status_fn=_status_fn, trigger_fn=_trigger_fn)
    _on_demand_task = asyncio.get_running_loop().create_task(_on_demand_loop())
    logger.info(
        "[hindsight.on-demand] 按需化调度器已启动 | mode=%s threshold=%d import=%d backstop=%ds idle=%ds",
        _on_demand_cfg.write_mode,
        _on_demand_cfg.batch_threshold,
        _on_demand_cfg.bulk_import_chunks,
        _on_demand_cfg.backstop_interval_secs,
        _on_demand_cfg.model_idle_unload_secs,
    )


async def _on_demand_loop() -> None:
    """时间兜底轮询体：每 _ON_DEMAND_POLL_S 判一次「超间隔且有增量才跑」。"""
    assert _on_demand is not None
    while True:
        await asyncio.sleep(_ON_DEMAND_POLL_S)
        try:
            await _on_demand.poll_tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 轮询异常留痕，下轮继续（兜底不丢）
            logger.warning("[hindsight.on-demand] 兜底轮询异常（下轮继续） | error=%s", exc)


async def _stop_on_demand() -> None:
    """收口调度器与轮询任务（on_unload 调用）。"""
    global _on_demand, _on_demand_task
    if _on_demand_task is not None:
        _on_demand_task.cancel()
        try:
            await _on_demand_task
        except asyncio.CancelledError:
            pass
        _on_demand_task = None
    _on_demand = None


async def _on_demand_note_write() -> None:
    """deferred 档写后判定（攒批阈值 / 批量导入触发）。

    fire-and-forget：判定/触发失败只留痕，绝不把写入本身判失败——账本仍在，
    兜底轮询会补触发。
    """
    if _on_demand is None:
        return
    try:
        await _on_demand.note_write()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[hindsight.on-demand] 写后触发判定失败（兜底轮询兜底） | error=%s", exc)


def _find_port_listener_pid(port: int) -> int | None:
    """查端口 LISTEN 占用者 PID（netstat 解析，零依赖；非 Windows 返回 None）。"""
    import subprocess  # noqa: PLC0415  （模块级仅 TYPE_CHECKING，运行时函数内取）

    if sys.platform != "win32":
        return None
    try:
        # 字节捕获 + 宽松解码：netstat 输出走 OEM 码页（zh-CN 为 GBK），
        # text=True 按解释器缺省编码严格解码——UTF-8 mode 下 reader 线程解码
        # 崩溃使 stdout 变 None，下游 splitlines 直接 AttributeError（装机
        # 2026-10-13 实证：api spawn 被掐死在端口清障，记忆服务永久降级）。
        # 解析只依赖 ASCII 词元，不可解码字节替换为 U+FFFD 对解析无损。
        proc = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            timeout=10,
        )
        out = (proc.stdout or b"").decode("utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in out.splitlines():
        parts = line.split()
        # 形态: TCP  127.0.0.1:8420  0.0.0.0:0  LISTENING  <pid>
        if len(parts) >= 5 and parts[0] == "TCP" and parts[3] == "LISTENING":
            if parts[1].rsplit(":", 1)[-1] == str(port):
                try:
                    return int(parts[4])
                except ValueError:
                    return None
    return None


def _process_cmdline(pid: int) -> list[str]:
    """进程命令行（psutil 单点，双平台原生；失败返回空表=按未知占用者处理）。

    wmic 在 Win11 22H2+ 默认移除，缺席曾使孤儿判定恒 False、端口清障自愈
    结构性失效（2026-10-20 平台差异普查 🔴-1）；psutil 已是根依赖
    （proc_tree 同源），无子进程开销与 OEM 码页解码问题。
    """
    import psutil  # noqa: PLC0415  （模块级仅 TYPE_CHECKING，运行时函数内取）

    try:
        return psutil.Process(pid).cmdline()
    except (psutil.Error, OSError):
        # NoSuchProcess/AccessDenied/ZombieProcess（均 psutil.Error 子类）与
        # 系统层失败同归「未知占用者」契约：空表 → 消费面按无关占用 fail-fast。
        return []


# ── spawn 记录注册表（Q6 2026-12-11 孤儿判定收窄的依据面）──────────────
# spawn 时生成一次性 token 经 Popen env 注入并落本面数据目录注册表（win32 上
# Popen pid 是 venv 跳板、监听真身是其子进程，pid/cmdline[0] 不可作判据；真身
# 继承 env，判定时读占用者环境对账）。dev 与装机各自 token+数据目录不同 →
# 判定面天然隔离；判定纯函数在 spawn_policy.py（零 I/O）。
_SPAWN_REGISTRY_FILENAME = "hindsight_spawn_registry.json"
_SPAWN_TOKEN_ENV_KEY = "AGENTOS_HINDSIGHT_SPAWN_TOKEN"


def _resolve_data_dir() -> str:
    """数据目录解析单源（on_load 与 spawn 记录注册表共用）：config→env→插件目录兜底。"""
    config = plugin.get_config() or {}
    return str(
        config.get("data_dir")
        or os.environ.get("HINDSIGHT_DATA_DIR")
        or os.path.join(_THIS_DIR, "data", "hindsight")
    )


def _spawn_registry_path() -> str:
    """本安装面 spawn 记录注册表路径（数据目录单源解析）。"""
    return os.path.join(_resolve_data_dir(), _SPAWN_REGISTRY_FILENAME)


def _load_spawn_records(registry_path: str) -> list[SpawnRecord]:
    """读 spawn 记录注册表；缺失/损坏按无记录处理（占用者一律按非自起 fail-fast）。"""
    try:
        with open(registry_path, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        # 损坏注册表保守按无记录处理（不清任何占用者），warn 留痕可排查
        logger.warning(
            "[hindsight] spawn 记录注册表读取失败（按无记录处理）| path=%s error=%s",
            registry_path,
            exc,
        )
        return []
    entries = raw.get("records") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        return []
    return [rec for entry in entries if isinstance(entry, dict) and (rec := SpawnRecord.from_dict(entry)) is not None]


def _record_spawn(token: str, port: int, venv_python: str, data_dir: str) -> None:
    """spawn 成功后登记 spawn 记录（best-effort：写失败 warn 不阻断 spawn——代价
    仅是本进程留下的 stale 孤儿下次不自愈、按 fail-fast 人工处置）。"""
    registry_path = os.path.join(data_dir, _SPAWN_REGISTRY_FILENAME)
    try:
        records = _load_spawn_records(registry_path)
        spawned_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        records.append(SpawnRecord(token=token, port=port, venv_python=venv_python, spawned_at=spawned_at))
        payload = {"records": [rec.to_dict() for rec in prune_spawn_records(records)]}
        os.makedirs(os.path.dirname(registry_path), exist_ok=True)
        tmp_path = f"{registry_path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, registry_path)  # noqa: PTH105 —— 与本函数 os.path 风格一致（knowledge_base.py:614 同款先例）
    except (OSError, ValueError) as exc:
        logger.warning(
            "[hindsight] spawn 记录登记失败（后续自愈面退化为 fail-fast）| path=%s error=%s",
            registry_path,
            exc,
        )


def _read_process_env_token(pid: int) -> str | None:
    """读占用者进程环境的 spawn token（真身继承跳板 env，win32 判据的关键一跳）。

    读不到（AccessDenied/进程已消失/键缺失）返回 None → 判定按非自起 fail-fast
    （既有「未知占用者」契约）。environ 键在 Windows 大小写不敏感，遍历对账。
    """
    import psutil  # noqa: PLC0415

    try:
        env = psutil.Process(pid).environ()
    except (psutil.Error, OSError, ValueError):
        return None
    return next((str(v) for k, v in env.items() if k.upper() == _SPAWN_TOKEN_ENV_KEY and v), None)


def _pre_clean_port(port: int) -> str:
    """spawn 前端口清障（Q6 2026-12-11 孤儿判定收窄：只清本安装面自己拉起过的）。

    判定（纯函数 spawn_policy.classify_port_occupant，依据=spawn 记录注册表）：
    占用者 env 里的 spawn token 与记录命中（token+端口+api 模块三要件）→ 本面
    stale 孤儿，kill_process_tree(监听者 pid) 清掉放行（跨重启自愈保留）；其余
    一律不清 fail-fast（hindsight-api=疑似另一安装面；无关/未知=既有契约）。
    代价（裁定已接受）：旧版遗留、无 token 的真孤儿不再自动清。
    """
    pid = _find_port_listener_pid(port)
    if pid is None:
        return f"clear({port})"
    cmdline = _process_cmdline(pid)
    token = _read_process_env_token(pid)
    records = _load_spawn_records(_spawn_registry_path())
    verdict = classify_port_occupant(cmdline, token, port, records)
    if verdict == VERDICT_OWN_ORPHAN:
        killed = kill_process_tree(pid)
        logger.warning(
            "[hindsight] 端口 %s 占用者命中本安装面 spawn 记录（PID=%s，本面 stale 孤儿），已清障：%s",
            port,
            pid,
            killed,
        )
        return f"killed-{pid}"
    raise RuntimeError(fail_fast_reason(verdict, port, pid, cmdline))


# win32 Job Object 钉死/恢复簇平移至 win_job.py（文件长度闸触碰即拆，
# ADR 2026-10-12 纪律：拆或缩，不放宽基线）；re-import 保持原符号面。
from win_job import (  # noqa: E402,F401 —— 平铺同目录；符号面保留供测试/生产引用
    _JOB_HANDLES,  # noqa: F401 —— 测试符号面保留（re-export）
    _close_job_handle,  # noqa: F401 —— 测试符号面保留（re-export）
    _pin_process_to_job,
    _resume_suspended_process,  # noqa: F401 —— 测试符号面保留（re-export）
)


def _start_api_server(port: int, data_dir: str) -> tuple[subprocess.Popen[bytes], str]:
    """以 hindsight 专用 venv 启动 hindsight-api 子进程。

    返回 (进程句柄, stderr 落盘路径)；venv python 缺失时抛 RuntimeError。
    stdout/stderr 均走 PIPE 由父侧排空线程各自写入轮转日志（10MB×3），
    不再交 fd 给子进程（自写绕过 handler → 轮转失效、磁盘无界），也不再
    DEVNULL（崩溃 traceback/启动横幅不可诊断，装机 2026-11-05 §B3）。
    """
    import subprocess  # noqa: PLC0415

    # 启动 hindsight-api 服务器子进程(pg0 嵌入式 PG + uvicorn HTTP)
    # 用 hindsight 专用 venv（.venv-hindsight）的 python 起子进程：venv 内
    # fastmcp 解析到其匹配的 mcp 1.x（request_ctx 等），与宿主 sidecar 的
    # AgentOS SDK（mcp>=2.0,<3）完全隔离——mcp 1.x/2.0 生态互斥问题正解
    # 在此。当前为「双 venv」布局：.venv=SDK 轨（invoker 启动 server.py
    # 用），.venv-hindsight=API 服务器栈（requirements.txt 锁版本）。
    _venv_python = _aux_venv_python(_THIS_DIR)
    if not os.path.isfile(_venv_python):
        logger.error(
            "[hindsight] API 服务器 venv python 缺失（%s），hindsight-api 无法"
            "启动。正常路径下 on_load 已后台自愈（落点=用户空间登记处 "
            "plugin-venvs/；uv 可用走 uv venv + uv pip install，无 uv 走标准库 "
            "venv + pip 降级重建）；走到此处说明自愈未触发或失败，请核对插件目录"
            "内 requirements.txt 与落点可用性，或手工执行这两步",
            _venv_python,
        )
        raise RuntimeError("hindsight venv 未初始化")
    # 预烤 aux venv 绕过「重建 venv」供给流 → patch 卫生步不会执行；spawn 前
    # 幂等补打（已应用零成本跳过）。失败只降级为现状 eager 语义，不阻断启动。
    ensure_upstream_patch_for(_venv_python, _THIS_DIR, logger)
    # 子进程 stdout/stderr 落盘不 DEVNULL：进 DEVNULL 会令崩溃原因与服务端
    # traceback（如抽取 500 的后端栈）完全不可诊断。PIPE → 父侧排空线程各写
    # 轮转日志，崩溃时带 tail 进错误消息（handler 逐条 flush，tail 读取无延迟窗口）。
    _stderr_path = os.path.join(data_dir, "hindsight_api_stderr.log")
    _stdout_path = os.path.join(data_dir, "hindsight_api_stdout.log")
    # P0-3 spawn 前端口清障：孤儿占 8420 → 清掉再起；活占用 → fail-fast。
    _pre_clean_port(port)
    # numpy 捆绑的 OpenBLAS 在 import 时按逻辑核数（24 核 ≈ +740MB）预分配
    # 线程池缓冲——记忆引擎的向量检索在 pgvector/PG 侧、embedding 走远程 API，
    # 进程内 BLAS 多线程无收益，单线程化把子进程 commit 从 ~940MB 压到 ~310MB。
    # （钳制装配收口为 _build_api_env，含 OMP；外部显式设置优先。）
    _api_env = _build_api_env()
    # Q6：一次性 spawn token 经 env 注入（上游 API 惰性忽略未知键；不走命令行
    # 参数防 argparse 拒识；不动 _build_api_env 的 setdefault 语义）。win32 上
    # Popen pid 是 venv 跳板、监听真身是其子进程——真身继承本 env，注册表凭
    # token 对账，pid/解释器路径都不可作判据。
    _spawn_token = uuid.uuid4().hex
    _api_env[_SPAWN_TOKEN_ENV_KEY] = _spawn_token
    _suspended = sys.platform == "win32"
    process = subprocess.Popen(
        [_venv_python, "-m", "hindsight_api.main", "--port", str(port), "--host", "127.0.0.1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_api_env,
        # P0-3 钉死次序契约（win32）：挂起起停（0x4=CREATE_SUSPENDED）——跳板
        # 被钉入 Job 前无法产生真身，真身经父子创建原子入 Job；无挂起时 Assign
        # 前真身可能已出生并永远留在 Job 外（见 _pin_process_to_job docstring）。
        creationflags=0x4 if _suspended else 0,
    )
    # P0-3 Job Object 钉死：宿主死亡（含 panic 崩溃路径）孙进程整树陪葬，
    # 孤儿结构性归零（孤儿环=bind 冲突重试风暴的根，见方案 §3-P0-3）。
    _pin_process_to_job(process, suspended=_suspended)
    # Q6：spawn 成功即登记 spawn 记录（token+端口落本面数据目录注册表）——
    # 跨进程重启判「自己拉起过的」唯一依据（_pre_clean_port 收窄语义）。
    _record_spawn(_spawn_token, port, _venv_python, data_dir)
    _spawn_stream_drain(process, "stderr", _stderr_path)
    _spawn_stream_drain(process, "stdout", _stdout_path)
    logger.info(
        "[hindsight] hindsight-api 子进程已启动 PID=%s port=%s stderr_log=%s stdout_log=%s",
        process.pid,
        port,
        _stderr_path,
        _stdout_path,
    )
    return process, _stderr_path


async def _wait_api_ready(
    base_url: str,
    process: subprocess.Popen[bytes],
    stderr_path: str,
) -> None:
    """轮询 /health 直至就绪（最多 _API_READY_WAIT_S 秒）；子进程提前退出则带 stderr tail 抛错。

    stderr 由父侧排空线程写轮转日志（逐条 flush），崩溃 tail 直接读落盘
    路径；本函数不持有任何文件句柄。健康探针（urlopen timeout=2）经
    ``asyncio.to_thread`` 下放，不占宿主事件循环。
    """
    import asyncio as _aio  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415

    def _probe() -> bool:
        """同步健康探针（线程内执行）；非 200 视为未就绪。"""
        with urllib.request.urlopen(f"{base_url}/health", timeout=2) as resp:
            return resp.status == 200

    for _attempt in range(_API_READY_WAIT_S):
        await _aio.sleep(1)
        try:
            if await _aio.to_thread(_probe):
                logger.info("[hindsight] 服务器就绪 (attempt=%d)", _attempt + 1)
                return
        except Exception:
            # 检查子进程是否已退出：带上 stderr tail（落盘日志最后 800
            # 字符）——崩溃原因可见，不再只有裸 exit code。
            if process.poll() is not None:
                _tail = ""
                try:
                    with open(stderr_path, "rb") as _f:
                        _tail = _f.read()[-800:].decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001
                    pass
                raise RuntimeError(f"hindsight-api 子进程已退出 code={process.returncode} stderr_tail={_tail!r}")
    raise RuntimeError(f"hindsight-api 服务器 {_API_READY_WAIT_S}s 内未就绪")


# ── 辅助 venv 自愈（装机链源头修复）────────────────────────────
# 打包 extraResources 排除一切 .venv-*，装机首启 .venv-hindsight 必缺失；内核
# venv 自愈（venv_provision.rs）只建 .venv（uv sync 语义），辅助 venv 的命名
# 与清单只有本插件知道——自愈归插件侧，知识不出插件。缺 venv 时 on_load 快速
# 返回进降级（工具面既有 degrade 语义不变），后台供给完成后自连；供给失败
# warn 留痕，下次 on_load（热重载/重启）重试。
_AUX_PROVISION_TIMEOUT_S = 900  # 冷缓存装 numpy/pg0 级依赖可到分钟级；后台运行不阻 boot，取宽上限


# ── 辅助 venv 落位与解析（用户空间登记处优先）────────────────────────
# 落位契约（2026-10-21 装机 R2 事故根治）：辅助 venv 落**用户空间登记处**
# <USER_ROOT>/plugin-venvs/<插件 id>--<目录名剥前导点>——该目录不在装机同步
# （镜像插件目录）的抹除半径内。插件目录内原地 venv 会被同步打回空壳骨架
# （site-packages 全失 → on_load 秒死 No module named 'hindsight_api'，
# 与 R236 同型复发面）。键与内核 aux_venv_registry_key 同源
# （ADR 2026-09-28-aux-venv-autoprovision）；登记项本身即 venv 根
# （<键>/Scripts|python.exe），与内核 user_plugin_venvs_dir 口径一致。
# 用户空间不可用时回落插件目录内原地（纯 dev 形态）。
_AUX_VENV_DIR_NAME = ".venv-hindsight"
_AUX_VENV_REGISTRY_KEY = "hindsight_memory_service--venv-hindsight"


def _aux_venv_registry_root() -> str | None:
    """用户空间登记处 venv 根（<USER_ROOT>/plugin-venvs/<键>）；不可用返回 None。"""
    return _user_space_path("plugin-venvs", _AUX_VENV_REGISTRY_KEY)


def _aux_venv_landing_dir(plugin_dir: str) -> str:
    """供给落点：用户空间登记处优先（装机同步打不到），不可用回落插件目录内原地。"""
    registry = _aux_venv_registry_root()
    return registry if registry else os.path.join(plugin_dir, _AUX_VENV_DIR_NAME)


def _aux_venv_roots(plugin_dir: str) -> list[str]:
    """候选 venv 根（解析序）：① 插件目录内原地 ② 用户空间登记处。"""
    roots = [os.path.join(plugin_dir, _AUX_VENV_DIR_NAME)]
    registry = _aux_venv_registry_root()
    if registry:
        roots.append(registry)
    return roots


def _venv_layout_candidates(venv_root: str) -> tuple[str, str]:
    """venv 根 → (win 布局解释器, unix 布局解释器) 候选路径。"""
    return (
        os.path.join(venv_root, "Scripts", "python.exe"),
        os.path.join(venv_root, "bin", "python"),
    )


def _venv_created_interpreter(venv_root: str) -> str:
    """新建 venv 内的解释器路径（按运行平台布局直推，不探测存在性）。

    供给期 venv 尚未创建，用只读解析器推导会指向别的路径 → uv pip install
    exit 2（装机 2026-10-21 R2 实证）。
    """
    if sys.platform == "win32":
        return os.path.join(venv_root, "Scripts", "python.exe")
    return os.path.join(venv_root, "bin", "python")


def _venv_has_api_package(interpreter_path: str) -> bool:
    """解释器所在 venv 是否已装配 hindsight_api 包（判活第二要件）。

    判活真值 = **文件在位**双要件：site-packages 下 ``hindsight_api/__init__.py``
    与 ``hindsight_api/main.py`` 双 isfile——spawn 命令是
    ``python -m hindsight_api.main``，main.py 即判活锚。isdir 会被两类残骸骗过：
    ①供给中断残骸（供给中途插件被 respawn，目录在但入口文件缺 → 判活假阳 →
    自愈永不重触 → spawn 秒死 No module named 'hindsight_api.main' 粘滞，
    装机 2026-11-28 kernel.log 三连实证，2026-11-29 修）；②namespace 残壳
    （无 ``__init__.py`` 的目录 import 探针得 ``_NamespacePath``）。
    """
    root = os.path.dirname(os.path.dirname(interpreter_path))
    site_dirs = [
        os.path.join(root, "Lib", "site-packages"),
        os.path.join(root, "lib", "site-packages"),
    ]
    lib = os.path.join(root, "lib")
    if os.path.isdir(lib):
        for entry in os.listdir(lib):
            if entry.startswith("python"):
                site_dirs.append(os.path.join(lib, entry, "site-packages"))
    return any(
        all(
            os.path.isfile(os.path.join(site, "hindsight_api", entry_file))
            for entry_file in ("__init__.py", "main.py")
        )
        for site in site_dirs
    )


def _aux_venv_python(plugin_dir: str) -> str:
    """辅助 venv 解释器路径（win/unix 双布局，与 _start_api_server 同口径）。

    解析序与内核供给落点同源（ADR 2026-09-28-aux-venv-autoprovision）：
    ① 插件目录内 `.venv-hindsight`（dev/可写原地）；② 用户空间登记处
    `plugin-venvs/<插件 id>--<目录名剥前导点>`（内核 autoprovision 按同键装配，
    插件侧按同键回读）。

    同序内**判活优先**（解释器+hindsight_api 包双在位）：装机同步把插件目录内
    venv 打回空壳骨架后，骨架不得遮蔽登记处那份健康 venv（R2/R236 同型复发面）。
    全候选皆不判活时退回「首个解释器在位者」（错误信息定位用），再退回落点的
    unix 布局默认路径（与旧行为同形）。
    """
    first_existing = ""
    for root in _aux_venv_roots(plugin_dir):
        for candidate in _venv_layout_candidates(root):
            if not os.path.isfile(candidate):
                continue
            if not first_existing:
                first_existing = candidate
            if _venv_has_api_package(candidate):
                return candidate
    if first_existing:
        return first_existing
    return os.path.join(_aux_venv_landing_dir(plugin_dir), "bin", "python")


def _aux_venv_usable(plugin_dir: str) -> bool:
    """辅助 venv 可用 = 至少一个候选落点「解释器 + hindsight_api 入口文件」双在位。

    只查解释器存在会被「同步残骸骨架」骗过——插件目录被同步重写后 venv 可能
    只剩 Scripts/python.exe 而 site-packages 全失（装机 2026-10-21 14:33 同步
    实证：isfile 判活通过 → spawn 秒死 ModuleNotFoundError → on_load 永久
    降级，自愈永不触发）。包判活按 _venv_has_api_package 的文件在位双要件
    （__init__.py + main.py；isdir 在供给中断残骸/namespace 残壳下假阳，
    装机 2026-11-28 三连粘滞实证）。
    """
    for root in _aux_venv_roots(plugin_dir):
        for candidate in _venv_layout_candidates(root):
            if os.path.isfile(candidate) and _venv_has_api_package(candidate):
                return True
    return False


def _needs_aux_provision(plugin_dir: str) -> bool:
    """辅助 venv 缺失/残缺且供给清单在位（requirements.txt 随包分发）才需要自愈。"""
    if _aux_venv_usable(plugin_dir):
        return False
    return os.path.isfile(os.path.join(plugin_dir, "requirements.txt"))


def _uv_executable() -> str | None:
    r"""uv 可执行路径：PATH 优先，其次用户本地安装位；均不可得返回 None。

    electron 拉起链的 PATH 常缺 uv（2026-10-21 装机实证：uv pip install exit 2
    → 辅助 venv 自愈无从执行 → on_load 永久降级）。uv 官方安装位在用户目录
    （%USERPROFILE%\.local\bin），按该位兜底探测。
    """
    import shutil as _shutil
    from pathlib import Path  # noqa: PLC0415

    found = _shutil.which("uv")
    if found:
        return found
    local = os.path.join(
        str(Path.home()),
        ".local",
        "bin",
        "uv.exe" if os.name == "nt" else "uv",
    )
    return local if os.path.isfile(local) else None


def _aux_provision_cmds(plugin_dir: str) -> list[list[str]]:
    """供给命令序列（uv 路径）：uv venv --clear + uv pip install + 剪除步 + 上游 patch 步，四步。

    落点 = 用户空间登记处（_aux_venv_landing_dir）：装机同步只镜像插件目录，
    登记处不在抹除半径内（R2 事故面）。

    --clear 契约：uv venv 对已存在目录默认拒绝（hint 要求 --clear）——残骸
    骨架场景（解释器在、包缺）必须整体重建；对缺失目录 clear 为无害 no-op。
    安装目标解释器按**新建 venv 的平台布局**直推（供给期 venv 尚不存在，
    用只读解析器会指向别的路径 → uv pip install exit 2，R2 实证）。

    第三步剪除 = requirements.txt 头注既定的卫生步（非功能要件）：上游依赖
    解析会装回 240MB 的 claude.exe，重建后必须重跑剪除；失败不判供给失败。
    第四步 = 上游最小入口 patch 应用（WP-K/FP-EMB，幂等）：未打 patch 的上游按
    现状语义运行，按需化静默退化，同为卫生步不判供给失败。
    """
    uv = _uv_executable() or "uv"
    landing = _aux_venv_landing_dir(plugin_dir)
    venv_python = _venv_created_interpreter(landing)
    return [
        [uv, "venv", landing, "--python", "3.12", "--clear"],
        [
            uv,
            "pip",
            "install",
            "--python",
            venv_python,
            "-r",
            os.path.join(plugin_dir, "requirements.txt"),
        ],
        [uv, "pip", "uninstall", "claude-agent-sdk", "--python", venv_python],
        _upstream_patch_cmd(venv_python, landing, plugin_dir),
    ]


def _upstream_patch_cmd(venv_python: str, landing: str, plugin_dir: str) -> list[str]:
    """供给第四步：对刚装好的 hindsight_api 应用上游最小入口 patch（WP-K/FP-EMB）。

    幂等（patches/apply_upstream_patch.py 自带已应用判定）；卫生步语义——未打
    patch 的上游按现状语义运行（eager 预载 + 写入即向量化），按需化静默退化为
    现状，不影响启动。
    """
    return [
        venv_python,
        os.path.join(plugin_dir, "patches", "apply_upstream_patch.py"),
        "--aux-venv-root",
        landing,
    ]


def _aux_fallback_provision_cmds(plugin_dir: str) -> list[list[str]]:
    """降级供给命令（uv 缺席）：标准库 venv + pip 重建 + 同款剪除 + 同款 patch，四步。

    electron 拉起链无 uv 时旧口径直接 raise → 辅助 venv 永不自愈 → on_load
    永久降级（R2 实证）。降级路径同落点、同 requirements.txt，仅解析器换标准库
    （python -m venv / -m pip），uv 二进制不再是自愈前提；第三步剪除与 uv
    路径同语义（requirements.txt 头注既定卫生步）。
    """
    landing = _aux_venv_landing_dir(plugin_dir)
    venv_python = _venv_created_interpreter(landing)
    return [
        [sys.executable, "-m", "venv", "--clear", landing],
        [
            venv_python,
            "-m",
            "pip",
            "install",
            "-r",
            os.path.join(plugin_dir, "requirements.txt"),
        ],
        [venv_python, "-m", "pip", "uninstall", "-y", "claude-agent-sdk"],
        _upstream_patch_cmd(venv_python, landing, plugin_dir),
    ]


def _aux_provision_plan(plugin_dir: str) -> list[list[str]]:
    """供给命令计划：uv 可用走 uv 四步；否则走标准库 venv+pip 降级四步。

    第三步恒为 claude-agent-sdk 剪除（两路径同语义，见 requirements.txt 头注）；
    第四步恒为上游最小入口 patch 应用（WP-K/FP-EMB，幂等卫生步）。
    """
    if _uv_executable() is not None:
        return _aux_provision_cmds(plugin_dir)
    return _aux_fallback_provision_cmds(plugin_dir)


async def _provision_aux_venv(plugin_dir: str) -> None:
    """顺序执行供给命令；失败/超时以可读错误上抛（调用方 warn 降级）。

    供给计划二选一（_aux_provision_plan）：uv 可用 → uv venv + uv pip install +
    剪除 + 上游 patch；uv 缺席（electron 拉起链，2026-10-21 装机实证）→ 标准库
    venv + pip 重建 + 同款剪除 + 同款 patch（同落点、同清单，仅解析器不同）——
    不再因缺 uv 直接放弃自愈。

    宽容边界（按命令序位）：计划前两步 = 功能要件（venv 重建 + 装依赖），
    失败/超时上抛；第三步起 = 卫生步（claude-agent-sdk 剪除 + 上游最小入口
    patch 应用）——剪除失败只损 240MB 磁盘、patch 失败按需化退化现状语义，
    均不损功能，失败/超时仅 warn 留痕继续，不判供给失败。
    """
    landing = _aux_venv_landing_dir(plugin_dir)
    os.makedirs(os.path.dirname(landing), exist_ok=True)
    plan = _aux_provision_plan(plugin_dir)
    for idx, cmd in enumerate(plan):
        hygiene = idx >= 2
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=_AUX_PROVISION_TIMEOUT_S)
        except TimeoutError:
            proc.kill()
            if hygiene:
                logger.warning("[hindsight] 辅助 venv 剪除步超时（卫生步不判供给失败）: %s", " ".join(cmd))
                continue
            raise RuntimeError(f"辅助 venv 供给超时（>{_AUX_PROVISION_TIMEOUT_S}s）: {' '.join(cmd)}")
        if proc.returncode != 0:
            if hygiene:
                logger.warning(
                    "[hindsight] 辅助 venv 剪除步失败（exit %s，卫生步不判供给失败）: %s",
                    proc.returncode,
                    " ".join(cmd),
                )
                continue
            raise RuntimeError(
                f"辅助 venv 供给失败（exit {proc.returncode}）: {' '.join(cmd)}\n"
                f"{stderr.decode('utf-8', errors='replace')[-800:]}"
            )


async def _provision_then_connect(plugin_dir: str, port: str, data_dir: str) -> None:
    """后台自愈任务体：供给成功即自连后端；任何失败 warn 留痕保持降级。"""
    global _client
    try:
        await _provision_aux_venv(plugin_dir)
    except Exception as e:  # noqa: BLE001
        logger.warning("[hindsight] 辅助 venv 自愈失败（保持降级，热重载/重启后重试） | error=%s", e)
        return
    logger.info("[hindsight] 辅助 venv 自愈完成，连接后端")
    try:
        await _connect_backend(port, data_dir)
    except Exception as e:  # noqa: BLE001
        _client = None
        logger.warning("[hindsight] 自愈后连接失败，sidecar 进入降级模式 | error=%s", e)


@plugin.on_load
async def _on_load(params: dict[str, Any]) -> None:
    """启动 hindsight-api 服务器(pg0 嵌入式 PG)并创建 HTTP 客户端。

    真实架构:hindsight-all-slim 是「客户端 + 服务器」分离设计——
    - hindsight-api(main 入口)启动 HTTP 服务器,内部用 pg0 嵌入式 PostgreSQL
    - hindsight_client.Hindsight(base_url) 是 HTTP 客户端,aretain/arecall 调服务器

    本 on_load（秒级返回不阻内核 boot，装机 2026-11-20 启动优化 B）:
    1. 配置 LLM/embedding env(GLM OpenAI 兼容端点)
    2. spawn + /health 就绪轮询 + 建客户端 + 建 bank 全部移交后台任务
       （hindsight-api 子进程监听 _HINDSIGHT_PORT；任务强引用存 _init_task）
    3. 后台就绪自连成功；失败 warn 留痕进降级（下次 on_load 重试）

    冷启动窗等待面：进入即立共享就绪事件（工具面 _client is None 期间有界
    等待它）；未移交后台任务的出口（成功/失败/异常）由 finally 唤醒全部
    等待者并清引用，移交后由后台任务出口唤醒——等待者醒来复查 _client。
    """
    global _init_inflight

    ready = asyncio.Event()
    _init_inflight = ready
    handed_off = False
    try:
        handed_off = await _on_load_init(ready)
    finally:
        if not handed_off:
            _init_inflight = None
            ready.set()


async def _connect_backend(port: str, data_dir: str) -> None:
    """spawn/复用 hindsight-api 并建立客户端（_on_load_init 与自愈任务共用）。"""
    global _client, _api_process

    base_url = f"http://127.0.0.1:{port}"
    # 幂等连接既有服务：插件重载/重启时端口可能已有健康 hindsight-api
    # （外部/上次实例常驻），直接复用而非再 spawn（端口冲突 + 首启 pg0
    # 建库慢会拖垮 on_load 轮询超时）。
    if _hindsight_api_up(base_url):
        logger.info("[hindsight] 复用既有 hindsight-api 服务 %s", base_url)
    else:
        _api_process, _stderr_path = _start_api_server(int(port), data_dir)
        await _wait_api_ready(base_url, _api_process, _stderr_path)

    from hindsight_client import Hindsight  # type: ignore  # 第三方 hindsight_client 无类型 stub

    _client = Hindsight(base_url=base_url)

    # 确保默认 bank 存在(幂等)
    try:
        await _client.acreate_bank(bank_id=_DEFAULT_BANK_ID)
    except Exception as be:  # noqa: BLE001
        logger.debug("[hindsight] 创建默认 bank(可能已存在): %s", be)

    logger.info(
        "[hindsight] 后端自连完成 | base_url=%s bank=%s model=%s",
        base_url,
        _DEFAULT_BANK_ID,
        os.environ.get("HINDSIGHT_API_LLM_MODEL"),
    )
    # deferred 档：client 在位后启动按需化调度器（攒批/导入/兜底三路触发）。
    await _start_on_demand_scheduler(base_url)


async def _on_load_init(ready: asyncio.Event) -> bool:
    """on_load 初始化主体（配置装配 + 初始化分派；失败降级不崩）。

    返回值 = 事件所有权是否已移交后台任务：True（主路径）时 on_load 秒级
    返回，等待者由 _connect_then_ready 出口唤醒；False（辅助 venv 后台自愈
    分支）由 on_load 出口立即唤醒——供给期工具面快速降级，既有语义不变。
    """
    global _client, _DEFAULT_BANK_ID, _api_process, _init_task, _on_demand_cfg

    config = plugin.get_config() or {}
    # 单键：default_bank_id（与 env HINDSIGHT_DEFAULT_BANK_ID 同名）。
    # 不做 bank_id/tenant_id 别名猜测——三键全仓无配置定义，
    # 猜测链只会掩盖"配置没接上"的事实。
    cfg_default_bank = config.get("default_bank_id")
    if cfg_default_bank:
        _DEFAULT_BANK_ID = str(cfg_default_bank)

    # 向量模型按需化（FP-EMB）：五旋钮经插件配置面解析（注入命名空间优先、
    # manifest 内联字段兜底——设置页保存写回 plugin.json，与本插件既有约定同源）；
    # deferred 档在 spawn 前注入开关 env（_build_api_env 复制 os.environ → API
    # 子进程生效）。
    _on_demand_cfg = _resolve_on_demand_config_from(config)
    _apply_on_demand_env(_on_demand_cfg)

    # 数据目录(pg0 数据存放；解析单源 _resolve_data_dir——spawn 记录注册表同源)
    data_dir = _resolve_data_dir()
    os.makedirs(data_dir, exist_ok=True)

    # LLM/embedding 环境变量(hindsight-api 从 env 读取配置)
    _apply_llm_env()

    port = int(config.get("port") or os.environ.get("HINDSIGHT_PORT") or _HINDSIGHT_PORT)

    # 辅助 venv 缺失（装机首启形态）：不阻塞 on_load，后台自愈完成后自连；
    # 本轮直接进降级（_client 恒 None，工具面既有 degrade 语义承载）。
    if _needs_aux_provision(_THIS_DIR):
        logger.warning(
            "[hindsight] 辅助 venv 缺失（%s），后台自愈启动；完成前记忆工具降级",
            os.path.join(_THIS_DIR, ".venv-hindsight"),
        )
        asyncio.get_running_loop().create_task(_provision_then_connect(_THIS_DIR, str(port), data_dir))
        return False

    # 就绪等待后台化（装机 2026-11-20 启动优化 B）：spawn + /health 轮询
    # （装机实测慢档 150s 级）不再阻塞内核 boot——on_load 此处秒级返回；事件
    # 所有权随任务移交，工具面冷启动窗有界等待语义不变（BUG-63 契约）。
    _init_task = asyncio.get_running_loop().create_task(_connect_then_ready(str(port), data_dir, ready))
    return True


async def _connect_then_ready(port: str, data_dir: str, ready: asyncio.Event) -> None:
    """后台自连任务体（on_load 移交的初始化）：spawn/复用 api + 建客户端。

    出口契约：成功建 client；任何失败 warn 留痕保持降级（_client=None，下次
    on_load 重试）——两态都必唤醒工具面等待者（事件 set + 清引用）。
    CancelledError 不吞（except Exception 不接 BaseException），被取消时
    照常传播，finally 只收口事件面。
    """
    global _init_inflight, _client
    try:
        await _connect_backend(port, data_dir)
    except Exception as e:  # noqa: BLE001 — 失败收口为降级，warn 留痕可观测
        _client = None
        logger.warning(
            "[hindsight] 后台初始化失败,sidecar 进入降级模式（下次 on_load 重试） | error=%s",
            e,
        )
    finally:
        if _init_inflight is ready:
            _init_inflight = None
        ready.set()


@plugin.on_unload
async def _on_unload(params: dict[str, Any]) -> None:
    """Cleanup hindsight client and stop api server on unload."""
    global _client, _api_process
    await _stop_on_demand()
    if _client is not None:
        try:
            aclose = getattr(_client, "aclose", None)
            if callable(aclose):
                await aclose()
            else:
                close = getattr(_client, "close", None)
                if callable(close):
                    close()
        except Exception as e:
            logger.warning("[hindsight] on_unload client 清理失败 | error=%s", e)
        finally:
            _client = None
    # 终止 hindsight-api 子进程树：pg0 嵌入式 PG 与 uvicorn 的 helper 进程
    # 可能以子进程形态残留，terminate 单进程会留孤儿——共享杀树件整棵清
    # （失败清单非空 = 有残留，warn 留痕可排查）。
    if _api_process is not None:
        failures = kill_process_tree(_api_process.pid)
        if failures:
            logger.warning(
                "[hindsight] on_unload 进程树清理失败（可能残留进程） | pid=%s | failures=%s",
                _api_process.pid,
                failures,
            )
        _api_process = None


# ═══════════════════════════════════════════════════════════
# HTTP 展示面（前端记忆页消费，B3 收口：记忆数据接成熟 Hindsight）
# 响应封装/请求解析助手（json_response/_ok/_decode_body/_parse_multipart）：
# 公共实现 plugins/shared/http_json.py（文件头已导入）。
# ═══════════════════════════════════════════════════════════


# ── memory 域：IMemoryBackend 懒构建注入 ────────────────────────────────────

_memory_backend: Any | None = None
_memory_backend_attempted = False


def _ensure_memory_backend() -> Any | None:
    """构建并缓存 IMemoryBackend（幂等）；能力缺失/构建失败时返回 None。

    与 channel_api server.py 同款懒注入：tool-executor 能力注入经    wiring.build_memory_backend 构造 HindsightBackend（唯一后端），
    None 时 memory 域端点空结果降级。
    """
    global _memory_backend, _memory_backend_attempted
    if not _memory_backend_attempted:
        _memory_backend_attempted = True
        try:
            from _root_api import build_memory_backend  # noqa: PLC0415

            _memory_backend = build_memory_backend(plugin)
        except Exception as e:  # noqa: BLE001
            logger.warning("[hindsight] 记忆后端构建失败 | error=%s", e)
    return _memory_backend


def _kberr_response(exc: Exception) -> dict[str, Any]:
    """把知识库/记忆域业务异常（KBError/MemoryAPIError，含 status_code）转 HTTP 响应。"""
    status = int(getattr(exc, "status_code", 500) or 500)
    message = getattr(exc, "message", None) or str(exc)
    return _ok(_json_response({"detail": message}, status))


async def _handle_memory_domain(
    path: str,
    method: str,
    raw_body: str,
    query: dict[str, str],
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """memory 域分发：/ext/hindsight_memory_service/memory/** → routes_memory 业务函数。

    分发前懒注入记忆后端（幂等；无能力时保持 None → 路由空结果降级），并按
    内核注入身份头解析调用方可见 bank 集合（routes_memory.resolve_caller_banks
    fail-closed 归属过滤，X4-F1）——全部端点只见归属内 bank。
    路径语义与原 /ext/channel_api/memory/** 逐项对齐（前端 memory.ts
    消费同一响应形态）。
    """
    import routes_memory as rmm  # noqa: PLC0415

    backend = _ensure_memory_backend()
    rmm.set_memory_backend(backend)

    prefix = "/ext/hindsight_memory_service/memory"
    if not path.startswith(prefix):
        return _ok(_json_response({"error": "not a memory path", "path": path}, 404))
    sub = path[len(prefix) :]  # "" / "/search" / "/episodes" / "/{memory_id}" ...
    banks = await rmm.resolve_caller_banks(plugin, headers, backend)

    def _qint(key: str, default: int) -> int:
        try:
            return int(query[key]) if key in query else default
        except (TypeError, ValueError):
            return default

    try:
        # GET ""（list，query: memory_type/limit/offset）
        if sub in ("", "/") and method == "GET":
            return _ok(
                _json_response(
                    await rmm.list_memories(
                        banks,
                        memory_type=query.get("memory_type"),
                        limit=_qint("limit", 20),
                        offset=_qint("offset", 0),
                    )
                )
            )
        # GET /search（query: query/top_k/method）
        if sub == "/search" and method == "GET":
            return _ok(
                _json_response(
                    await rmm.search_memories(
                        banks,
                        query.get("query", ""),
                        top_k=_qint("top_k", 5),
                        method=query.get("method", "keyword"),
                    )
                )
            )
        # POST /search（body: query/top_k）
        if sub == "/search" and method == "POST":
            body = _decode_body(raw_body) or None
            return _ok(_json_response(await rmm.search_memories_post(banks, body)))
        # GET /episodes（query: page/page_size）
        if sub == "/episodes" and method == "GET":
            return _ok(
                _json_response(
                    await rmm.list_episodes(
                        banks,
                        page=_qint("page", 1),
                        page_size=_qint("page_size", 20),
                    )
                )
            )
        # GET /episodes/{episode_id}
        if sub.startswith("/episodes/") and method == "GET":
            episode_id = sub[len("/episodes/") :]
            return _ok(_json_response(await rmm.get_episode(episode_id, banks)))
        # GET /semantic
        if sub == "/semantic" and method == "GET":
            return _ok(_json_response(await rmm.list_semantic(banks)))
        # POST /consolidate
        if sub == "/consolidate" and method == "POST":
            return _ok(_json_response(await rmm.consolidate_memory()))
        # GET /stats
        if sub == "/stats" and method == "GET":
            return _ok(_json_response(await rmm.get_memory_stats(banks)))
        # GET /{memory_id}（动态路径，放最后）
        if sub.startswith("/") and method == "GET" and "/" not in sub[1:]:
            memory_id = sub[1:]
            return _ok(_json_response(await rmm.get_memory(memory_id, banks)))
        # DELETE /{memory_id}
        if sub.startswith("/") and method == "DELETE" and "/" not in sub[1:]:
            memory_id = sub[1:]
            return _ok(_json_response(await rmm.delete_memory(memory_id, banks)))

        logger.warning("memory http.handle: no route for sub=%s method=%s", sub, method)
        return _ok(_json_response({"error": "not found", "path": path}, 404))
    except Exception as exc:  # noqa: BLE001
        if hasattr(exc, "status_code"):
            return _kberr_response(exc)
        logger.error("memory http.handle 未预期错误: %s", exc, exc_info=True)
        return _ok(_json_response({"error": "internal server error", "detail": str(exc)}, 500))


async def _handle_kb_domain(
    path: str, method: str, raw_body: str, query: dict[str, str], headers: dict[str, str] | None
) -> dict[str, Any]:
    """knowledge-base 域分发：/ext/hindsight_memory_service/knowledge-base/**。

    真实现（上传/分块/向量化/分类/标签/统计/check/条目/检索）。分发前注入
    hindsight client（_client）——knowledge_base 模块直接复用本 sidecar 的
    客户端（同进程同事件循环）；入站 headers 原样穿透到各业务函数（X10-F1
    租户分 bank 身份过滤，内核权威身份头由 knowledge_base 自行解析）。
    """
    import base64 as _b64  # noqa: PLC0415

    import knowledge_base as kb  # noqa: PLC0415

    kb.set_client(_client)

    prefix = "/ext/hindsight_memory_service/knowledge-base"
    if not path.startswith(prefix):
        return _ok(_json_response({"error": "not a knowledge-base path", "path": path}, 404))
    sub = path[len(prefix) :]  # "" / "/stats" / "/upload" / "/search" / "/{item_id}" ...

    def _qint(key: str, default: int) -> int:
        try:
            return int(query[key]) if key in query else default
        except (TypeError, ValueError):
            return default

    try:
        # GET ""（列表，返回数组——KnowledgeBasePage 消费形态）
        if sub in ("", "/") and method == "GET":
            return _ok(_json_response(await kb.list_items(headers=headers)))
        # GET /stats
        if sub == "/stats" and method == "GET":
            return _ok(_json_response(await kb.get_stats(headers=headers)))
        # GET /check
        if sub == "/check" and method == "GET":
            return _ok(_json_response(await kb.check_available(headers=headers)))
        # GET /search（query: query/top_k）
        if sub == "/search" and method == "GET":
            return _ok(
                _json_response(
                    await kb.search(
                        query=query.get("query", ""),
                        top_k=_qint("top_k", 10),
                        headers=headers,
                    )
                )
            )
        # POST /upload（multipart/form-data，file 字段）
        if sub == "/upload" and method == "POST":
            try:
                body_bytes = _b64.b64decode(raw_body) if raw_body else b""
            except Exception as exc:  # noqa: BLE001
                return _ok(_json_response({"error": f"invalid upload body: {exc}"}, 400))
            content_type = ""
            for k, v in (headers or {}).items():
                if isinstance(k, str) and k.lower() == "content-type" and v:
                    content_type = str(v)
                    break
            if "multipart/form-data" not in content_type:
                return _ok(
                    _json_response(
                        {"error": "upload requires multipart/form-data", "content_type": content_type},
                        400,
                    )
                )
            try:
                fields = _parse_multipart(content_type, body_bytes)
            except Exception as exc:  # noqa: BLE001
                return _ok(_json_response({"error": f"multipart parse failed: {exc}"}, 400))
            file_field = fields.get("file")
            if not isinstance(file_field, dict):
                return _ok(_json_response({"error": "missing 'file' field in multipart"}, 400))
            filename = file_field.get("filename") or "upload"
            mime_type = file_field.get("content_type") or "application/octet-stream"
            data = file_field.get("data") or b""
            upload_result = await kb.upload_document(
                filename=str(filename),
                content=data,
                mime_type=str(mime_type),
                headers=headers,
            )
            await _on_demand_note_write()
            return _ok(_json_response(upload_result))
        # GET /tags
        if sub == "/tags" and method == "GET":
            return _ok(_json_response(await kb.list_tags(headers=headers)))
        # GET /{item_id}（动态路径，放固定路径之后）
        if sub.startswith("/") and method == "GET" and "/" not in sub[1:]:
            item_id = sub[1:]
            return _ok(_json_response(await kb.get_item(item_id, headers=headers)))
        # DELETE /{item_id}
        if sub.startswith("/") and method == "DELETE" and "/" not in sub[1:]:
            item_id = sub[1:]
            return _ok(_json_response(await kb.delete_item(item_id, headers=headers)))

        logger.warning("knowledge-base http.handle: no route for sub=%s method=%s", sub, method)
        return _ok(_json_response({"error": "not found", "path": path}, 404))
    except Exception as exc:  # noqa: BLE001
        if hasattr(exc, "status_code"):
            return _kberr_response(exc)
        logger.error("knowledge-base http.handle 未预期错误: %s", exc, exc_info=True)
        return _ok(_json_response({"error": "internal server error", "detail": str(exc)}, 500))


async def _handle_recall_endpoint(
    q: dict[str, str], headers: dict[str, str] | None
) -> dict[str, Any]:
    """GET /recall 端点：按调用方可见 bank 集合检索（X4-F1 身份收敛）。

    恒查 default bank 的旧语义按调用方身份收敛：可见集合由
    routes_memory.resolve_caller_banks fail-closed 判定（缺身份头/归属不可判
    → 空集）；逐 bank arecall 后按 scores.final 降序合并截断 limit。空 query
    维持契约拒绝形态（服务端对空 query 必 422，先行短路不触 bank）。
    """
    import routes_memory as rmm  # noqa: PLC0415

    query = q.get("query", "")
    limit = max(1, min(100, int(q.get("limit", 10))))
    if not query.strip():
        return {"results": [], "total": 0, "error": "query is required (empty query rejected)"}
    banks = await rmm.resolve_caller_banks(plugin, headers, _ensure_memory_backend())
    if not banks:
        return {"results": [], "total": 0}
    merged: dict[str, dict[str, Any]] = {}
    for bank in banks:
        result = await hindsight_recall(query=query, bank_id=bank, top_k=limit)
        for item in result.get("results") or []:
            if isinstance(item, dict):
                merged.setdefault(str(item.get("id", "")), item)
    items = sorted(merged.values(), key=_recall_final_score, reverse=True)[:limit]
    return {"results": items, "total": len(items)}


@plugin.tool(
    name="http.handle",
    schema={
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "method": {"type": "string"},
            "plugin_id": {"type": "string"},
            "raw_body": {"type": "string"},
            "headers": {"type": "object"},
            "query": {"type": "object"},
        },
    },
    description="HTTP endpoint handler for /ext/hindsight_memory_service/** (memory frontend)",
)
async def http_handle(
    path: str = "",
    method: str = "GET",
    plugin_id: str = "",
    raw_body: str = "",
    headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
) -> dict[str, Any]:
    """按 path 分发：recall/stats（既有）/ memory 域 / knowledge-base 域。"""
    q = query or {}
    try:
        if path == "/ext/hindsight_memory_service/recall" and method == "GET":
            return _ok(_json_response(await _handle_recall_endpoint(q, headers)))

        if path == "/ext/hindsight_memory_service/stats" and method == "GET":
            initialized = _client is not None
            return _ok(
                _json_response(
                    {
                        "bank_id": _resolve_bank_id(q.get("bank_id")),
                        "initialized": initialized,
                        "backend": "hindsight",
                    }
                )
            )

        # memory 域（懒注入记忆后端后分发）
        if path.startswith("/ext/hindsight_memory_service/memory"):
            return await _handle_memory_domain(path, method, raw_body, q, headers)

        # knowledge-base 域（注入 hindsight client 后分发）
        if path.startswith("/ext/hindsight_memory_service/knowledge-base"):
            return await _handle_kb_domain(path, method, raw_body, q, headers)

        return _ok(_json_response({"error": "not found", "path": path}, 404))
    except Exception as exc:
        logger.exception("hindsight http.handle failed: %s", exc)
        return {"success": False, "error": str(exc), "data": _json_response({"error": str(exc)}, 500)}


if __name__ == "__main__":
    plugin.run()
