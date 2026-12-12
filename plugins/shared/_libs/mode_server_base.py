"""模式插件 server.py 共享基面：profile 服务 + 面板页响应 + server.py 骨架面。

六件模式插件（mode_coding / mode_evolution / mode_godot / mode_research /
mode_roleplay / mode_writing）的 profile 服务面（mode.yaml 读取 +
mode.describe / mode.get_profile 服务注册）与 webview 面板页的
HttpHandleResponse 封装是同构样板——唯一实现收敛在本模块，六件 server.py
经 bootstrap_plugin 引导后导入，各自保留与契约测试耦合的模块级名
（load_profile / mode_describe / mode_get_profile / _PANEL_HTML_PATH /
_panel_html_response）。

骨架面（CD2 二期扩展）：mode 包 server.py 的同构骨架五族收敛在本模块——
provider 读数桥（set_provider / reset_providers / call_provider /
install_kernel_read_providers）、task_submit 派发体（dispatch_task）、HTTP
响应封装（json_response / parse_body）、messages 归一（norm_messages）。
各包持有自己的 `_PROVIDERS` / `_WARNED` 状态与 `logger`（基面函数一律显式
收状态参数：本模块在同一测试进程内被多包共享装载，模块级状态会造成跨包
串扰），薄壳委托保住契约测试耦合的模块级名。parse_body / json_response
与共享根 http_json 的两处语义差（非法 JSON 回 {} 不抛、dumps 不带
default=str）是 mode 包现状契约，锁存不统一。

可达性契约：bootstrap_plugin 的 shared_root 判定（含 SDK 位置锚回退，
SDK bootstrap 模块）使本模块对仓内布局与用户空间播种副本均可达；profile
与服务声明仍随各包自包含（mode.yaml / plugin.json 在包内），本模块只承载
无状态实现面。
"""
from __future__ import annotations

import base64
import json
import logging
from collections.abc import Callable
from typing import Any

import yaml

from agentos_plugin_sdk.capability import bind_capability_caller

__all__ = [
    "DESCRIBE_FIELDS",
    "load_mode_profile",
    "register_profile_services",
    "html_file_response",
    "html_text_response",
    "set_provider",
    "reset_providers",
    "call_provider",
    "install_kernel_read_providers",
    "dispatch_task",
    "json_response",
    "parse_body",
    "norm_messages",
]

# mode.describe 透出的元数据字段（profile 键白名单，六模式同构）
DESCRIBE_FIELDS: tuple[str, ...] = (
    "mode",
    "name",
    "chain",
    "weights",
    "budget",
    "panel_page_id",
)

_DESCRIBE_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "mode",
        "name",
        "chain",
        "weights",
        "budget",
        "profile_path",
        "panel_page_id",
    ],
    "properties": {
        "mode": {"type": "string"},
        "name": {"type": "string"},
        "chain": {"type": "object"},
        "weights": {"type": "object"},
        "budget": {"type": "object"},
        "profile_path": {"type": "string"},
        "panel_page_id": {"type": "string"},
    },
}

_GET_PROFILE_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["mode"],
    "properties": {"mode": {"type": "string"}},
}


def load_mode_profile(path: str) -> dict[str, Any]:
    """读取包内 mode.yaml；空文件或缺 mode 键视为种子损坏（fail-closed）。"""
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict) or not data.get("mode"):
        raise ValueError(f"profile 种子损坏（缺 mode 键）: {path}")
    return data


def register_profile_services(
    plugin: Any,
    profile_path: str,
    describe_description: str,
    get_profile_description: str,
) -> tuple[Any, Any]:
    """注册 mode.describe / mode.get_profile 两服务（manifest
    capabilities.services 声明面的服务端实现，wire = MCP tools/call）。

    返回两 handler 供 server 模块级别名（契约测试直调缝，与注册同一实现）。
    """
    async def mode_describe() -> dict[str, Any]:
        profile = load_mode_profile(profile_path)
        describe = {field: profile[field] for field in DESCRIBE_FIELDS}
        describe["profile_path"] = profile_path
        return describe

    async def mode_get_profile() -> dict[str, Any]:
        return load_mode_profile(profile_path)

    plugin.tool(
        name="mode.describe",
        schema={"type": "object", "properties": {}},
        description=describe_description,
        output_schema=_DESCRIBE_OUTPUT_SCHEMA,
    )(mode_describe)
    plugin.tool(
        name="mode.get_profile",
        schema={"type": "object", "properties": {}},
        description=get_profile_description,
        output_schema=_GET_PROFILE_OUTPUT_SCHEMA,
    )(mode_get_profile)
    return mode_describe, mode_get_profile


def html_text_response(html: str) -> dict[str, Any]:
    """HTML 文本 → HttpHandleResponse（text/html，body base64，内核约定）。"""
    return {
        "status": 200,
        "headers": {"Content-Type": "text/html; charset=utf-8"},
        "body": base64.b64encode(html.encode("utf-8")).decode("ascii"),
        "body_encoding": "base64",
    }


def html_file_response(path: str) -> dict[str, Any]:
    """包内 HTML 文件 → HttpHandleResponse（text/html，body base64）。

    path 由调用方每次传入（server 模块级 `_PANEL_HTML_PATH` 在调用时读取，
    测试经 monkeypatch 换路径断言 500 边界）。
    """
    with open(path, encoding="utf-8") as fh:
        return html_text_response(fh.read())


# ── 内核读数桥（monitoring kernel_reads 同构：provider 注册 + 未就绪降级空）──────
# 状态面归各包：`_PROVIDERS` / `_WARNED` 与 `logger` 由消费方模块级持有并随调
# 传入——本模块被同进程多包共享装载，模块级状态会跨包串扰（契约测试按包隔离
# provider 态依赖此语义）。


def set_provider(providers: dict[str, Any], warned: set[str], name: str, fn: Any) -> None:
    """注册内核读 provider（幂等，重复注入以后者为准）。"""
    providers[name] = fn
    warned.discard(name)


def reset_providers(providers: dict[str, Any], warned: set[str]) -> None:
    """清空全部 provider（单测隔离用）。"""
    providers.clear()
    warned.clear()


async def call_provider(
    providers: dict[str, Any],
    warned: set[str],
    logger: logging.Logger,
    name: str,
    **kwargs: Any,
) -> Any:
    """调用已注入 provider；未注入/调用失败时 warn 一次并返回空（读面降级）。"""
    fn = providers.get(name)
    if fn is None:
        if name not in warned:
            warned.add(name)
            logger.warning("provider %s 未注入（内核能力不可用），降级空数据", name)
        return []
    try:
        return await fn(**kwargs)
    except Exception as exc:  # noqa: BLE001 —— 读面降级：能力失败不崩 handler
        if name not in warned:
            warned.add(name)
            logger.warning("provider %s 调用失败（降级空数据）: %s", name, exc)
        return []


def install_kernel_read_providers(
    plugin: Any,
    register: Callable[[str, Any], None],
) -> None:
    """on_load 函数体：注入三内核读 providers（调用时惰性取能力——on_load 时机
    能力握手未必完成）。闭包捕获传入的 plugin 对象（get_capability 调用时
    解析，测试经实例属性注入假句柄可达）；register 收各包自己的注册薄壳，
    保住「注册进该包状态面」的语义。
    """

    async def _state_rows() -> Any:
        handle = plugin.get_capability("pipeline-state")
        rows = await handle.call("list", {})
        return rows if isinstance(rows, list) else []

    async def _messages(pipeline_id: str, limit: int | None = None) -> Any:
        params: dict[str, Any] = {"pipeline_id": pipeline_id}
        if limit is not None:
            params["limit"] = int(limit)
        handle = plugin.get_capability("service-registry")
        return await handle.call("messages.list", params)

    async def _invoke(payload: dict[str, Any]) -> Any:
        te = plugin.get_capability("tool-executor")
        caller = bind_capability_caller(te, "tool-executor")
        return await caller("tool-executor.invoke", payload)

    register("pipeline-state", _state_rows)
    register("messages", _messages)
    register("tool-executor", _invoke)


# ── 写动作派发体（task_submit；eval_harness 先例：tool-executor 显式通道）────────


async def dispatch_task(
    get_provider: Callable[[str], Any],
    args: dict[str, Any],
) -> dict[str, Any]:
    """经 tool-executor 调 task_submit；通道不可用/调用失败如实返回 error。"""
    fn = get_provider("tool-executor")
    if fn is None:
        return {"error": "任务派发通道不可用（tool-executor 能力未注入）"}
    try:
        res = await fn({"tool_name": "task_submit", "args": args})
    except Exception as exc:  # noqa: BLE001 —— 写面：失败透传（不静默假成功）
        return {"error": f"task_submit 调用失败: {exc}"}
    data = res.get("data") if isinstance(res, dict) else None
    body = data if isinstance(data, dict) else {}
    task_id = str(body.get("task_id") or body.get("id") or "")
    if not task_id:
        return {"error": f"task_submit 未返回任务 id: {str(res)[:200]}"}
    return {"task_id": task_id}


# ── HTTP 响应封装（HttpHandleResponse 信封；与 http_json 的语义差锁存）────────────


def json_response(payload: dict[str, Any], status: int = 200) -> dict[str, Any]:
    """任意 JSON 对象 → HttpHandleResponse（body base64，内核约定）。"""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return {
        "status": status,
        "headers": {"Content-Type": "application/json; charset=utf-8"},
        "body": base64.b64encode(body).decode("ascii"),
        "body_encoding": "base64",
    }


def parse_body(raw_body: str) -> dict[str, Any]:
    """POST 动作载荷解析（内核 base64 契约 + 裸 JSON 双形态，先 base64 后原文）。

    内核 http_dispatcher 把请求原始字节 base64 编码后作 raw_body 传入
    （kernel/crates/api/src/http_dispatcher.rs），宿主桥直发 JSON 的 MCP 直调
    形态则是裸 JSON 字符串——两形态都收。解码顺序与
    plugins/shared/http_json.py::decode_body 同源（先 base64，解出 {/[ 开头
    才采用，否则回退原文）；两处语义差**现状锁存**不与 http_json 统一：
    非法 JSON 回 {}（decode_body 抛 ValueError，交缺参 400 路径）；
    json_response 的 dumps 不带 default=str（http_json 带）。
    """
    if not raw_body:
        return {}
    decoded = raw_body
    try:
        attempt = base64.b64decode(raw_body).decode("utf-8")
        if attempt.lstrip().startswith(("{", "[")):
            decoded = attempt
    except (ValueError, UnicodeDecodeError):
        pass
    try:
        data = json.loads(decoded)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def norm_messages(rows: Any) -> list[dict[str, Any]]:
    """messages.list 行 → 面板对话行（content_preview = 读时重建全文）。"""
    items: list[dict[str, Any]] = []
    for msg in rows if isinstance(rows, list) else []:
        if not isinstance(msg, dict):
            continue
        items.append(
            {
                "role": str(msg.get("role") or ""),
                "content": str(msg.get("content_preview") or ""),
                "status": str(msg.get("status") or ""),
                "created_at": str(msg.get("created_at") or ""),
            }
        )
    return items
