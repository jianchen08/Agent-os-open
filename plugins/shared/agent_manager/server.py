#!/usr/bin/env python3
"""Agent Manager 服务端——agent 配置聚合注册表（原内核 /api/v1/agents* 4 路由语义承接）。

端点（http.handle 按 path 分发，协议与 task_form/monitoring 同款）：
- GET  /ext/agent_manager/agents                    列表（?agent_type= 过滤，{items,total,
                                                    mode_registry}；系统注册表 + 模式包注册表
                                                    聚合，条目带 source: system|mode:<plugin_id>；
                                                    schema 取不到时降级仅系统表并注明）
- GET  /ext/agent_manager/agents/schema             字段声明（硬编码 12 字段，原样搬内核）
- GET  /ext/agent_manager/agents/{id}/config        读系统侧 agent（掩码 + 磁盘原文 etag；
                                                    admin 之外的写闸见 PUT）
- PUT  /ext/agent_manager/agents/{id}/config        写系统侧 agent → config/agents（语法校验
                                                    400 → If-Match 409 → .bak 备份 → 写回；
                                                    admin 由本插件自持检查）
- GET  /ext/agent_manager/agents/{mode_id}/{stem}/config   读模式包 agent（用户副本优先；
                                                    副本不存在回落出厂种子只读呈现
                                                    readonly:true, source:factory_seed）
- PUT  /ext/agent_manager/agents/{mode_id}/{stem}/config   写模式包 agent 用户副本
                                                    <USER_ROOT>/plugins/modes/mode_<mode>/
                                                    agents/<stem>.yaml（落盘 + 用户仓
                                                    git commit 尝试，失败 warn 不阻断；
                                                    越界 fail-closed；auth:user 用户门控）
- GET  /ext/agent_manager/agents/{id}/prompt-preview      组装预览：配置（agent.get 同源，
                                                    系统键/模式键同口）映射 context 片段
                                                    → tool-executor 调 pipeline_prompt_build
                                                    的 prompt.preview 服务（组装单源零复制；
                                                    服务不可用 502；预览态无任务工作空间）

服务（capabilities.services，供跨插件经 tool-executor 显式 plugin_id 调用）：
- agent.get             按 agent_id（系统两轮匹配或模式键 mode_X/<stem>）取解析后的 yaml dict
- agent.list            列表（双来源聚合；服务面无 caller token，模式注册表缺席时注明）
- agent.config-validate yaml 语法校验（不写盘）
- mode.list             模式目录条目 [{mode,name,description,pipelines:[{name,context}],
                        chain:{entry},icon,theme,plan_spec,planning_executors,skills}]
                        （{{mode_catalog}} 占位符渲染的取数单源，设计 D5/D10；
                        icon/theme/plan_spec/planning_executors 随载荷透出供
                        选择器/主题/骨架第零步/闸门聚合消费，不进目录文本；
                        skills = 包内技能清单聚合，供智能体得知该模式可用技能）

行为契约（照 kernel/crates/api/src/routes.rs 现实现逐项搬移，一项不丢）：
- 两轮匹配：顶层 <id>.yaml 优先 → 递归文件名匹配 → config_id 回退（server.rs find_agent_yaml）
- agent_id 白名单 [A-Za-z0-9_-]（防路径穿越，routes.rs is_safe_agent_id）；模式键
  mode_X/<stem> 形态校验复用 plugins/shared/mode_keys.py（与 context_build 同口径）
- 掩码：key 含 api_key/apikey/secret/token/password → 值 "****"（${ENV} 占位符保留；
  config_service.rs mask_secrets）
- etag：磁盘原文 sha256 hex（B4 compute_etag）；PUT if_match 缺失/不匹配 → 409
  （模式包首写以出厂种子内容为乐观锁基线）
- 备份：写前 copy 为 <file>.yaml.bak（模式包首写建副本无备份，出厂种子即出厂回落）；
  非法 yaml → 400 不写盘
[来源: docs/decisions/2026-08-20-agent-manager-plugin.md;
 docs/working/模式体系落地设计_20260915.md §4.4]
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import yaml

from agentos_plugin_sdk import AgentOSPlugin
from agentos_plugin_sdk.bootstrap import bootstrap_plugin
from agentos_plugin_sdk.capability import bind_capability_caller

logger = logging.getLogger(__name__)
plugin = AgentOSPlugin("agent_manager")

_paths = bootstrap_plugin(__file__)  # 插件目录 + plugins/shared 根（http_json）入 sys.path

from _root_api import (  # noqa: E402  # noqa: E402
    atomic_write_text as _atomic_write_text,  # noqa: E402
    decode_body as _decode_body,
    decode_kernel_token as _decode_kernel_token,  # noqa: E402
    error as _error,
    is_planning_executor_key,
    is_skill_name,
    json_response as _json_response,
    list_package_skills,
    ok as _ok,
    parse_mode_agent_key as _parse_mode_agent_key,
    user_plugins_dir as _user_plugins_dir,  # noqa: E402
    user_root as _user_root,
)

# ── 目录定位：AGENTOS_CONFIG_ROOT（内核启动写入，sidecar 继承进程环境）优先；
#    回退 __file__ 上溯项目根（与 context_build/task_form 同款防御）。──
_PLUGIN_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _PLUGIN_DIR.parents[2]  # plugins/shared/agent_manager → 仓库根

# 内核 0.2 开发期 token 格式（http/src/auth.rs）：base64_nopad("access:{user_id}:{username}:{exp}")
_BUILTIN_ADMIN_USER_ID = "00000000-0000-0000-0000-000000000001"


def _agents_dir() -> Path:
    """定位 config/agents 目录（内核 AGENTOS_CONFIG_ROOT=<root>/config）。"""
    root = os.environ.get("AGENTOS_CONFIG_ROOT", "")
    if root:
        return Path(root) / "agents"
    return _PROJECT_ROOT / "config" / "agents"


# ══ 模式包注册表（§4.4 聚合注册表的 mode 面）══
#
# 键形态 mode_X/<stem> 解析复用 mode_keys.parse_mode_agent_key（与 context_build/
# task_submit 同口径，stem 白名单天然杜绝路径穿越）。双根取数：
#   用户副本  <USER_ROOT>/plugins/modes/mode_<mode>/agents/<stem>.yaml（写面落点，
#             装机布局契约不动）
#   出厂种子  plugins/shared/mode_<mode>/agents/<stem>.yaml（只读回落；拍平布局
#             ADR 2026-10-13，与 mode_keys 出厂根同式）
# 注册表真值 = 内核 /api/v1/schema 的 mode_agents（{key, plugin_id, path}，P2 透出）。


def _factory_modes_dir() -> Path:
    """出厂模式包根（拍平布局 = bootstrap shared_root，mode_* 前缀子目录）。

    独立函数面保留给测试注入缝（隔离环境替换推导）。
    """
    return Path(_paths.shared_root)


def _mode_factory_seed_path(mode: str, stem: str) -> Path:
    """出厂种子 agent yaml 路径（`mode` 为 mode_keys 语义的不带前缀模式名）。"""
    return _factory_modes_dir() / f"mode_{mode}" / "agents" / f"{stem}.yaml"


def _mode_user_copy_dir(mode: str) -> Path | None:
    """模式包用户副本 agents/ 目录；用户根不可得（极端环境）→ None。"""
    plugins_root = _user_plugins_dir()
    if plugins_root is None:
        return None
    return Path(plugins_root) / "modes" / f"mode_{mode}" / "agents"


def _mode_user_copy_path(mode: str, stem: str) -> Path | None:
    """用户副本 agent yaml 路径（不判存在；用户根不可得 → None）。"""
    agents_dir = _mode_user_copy_dir(mode)
    return None if agents_dir is None else agents_dir / f"{stem}.yaml"


def _resolve_mode_agent_source(agent_id: str) -> tuple[Path, str, bool] | None:
    """模式包 agent 读路径三元组（path, source, readonly）；不可读 → None。

    用户副本存在 → 可编辑（source=user_copy）；否则出厂种子 → 只读回落
    （source=factory_seed）；两者皆无（非模式键/文件不存在）→ None。
    """
    parsed = _parse_mode_agent_key(agent_id) if agent_id else None
    if parsed is None:
        return None
    mode, stem = parsed
    copy = _mode_user_copy_path(mode, stem)
    if copy is not None and copy.is_file():
        return copy, "user_copy", False
    seed = _mode_factory_seed_path(mode, stem)
    if seed.is_file():
        return seed, "factory_seed", True
    return None


# ══ 内核 schema 取数（模式包注册表真值面）══

_SCHEMA_TIMEOUT_SECONDS = 3.0  # 列表端点 timeout_ms=5000 内必须让路，超时即降级


def _kernel_base_url() -> str:
    """内核 HTTP 基址（AGENTOS_KERNEL_PORT，sidecar 继承内核进程环境；缺省 9100）。

    回环固定 127.0.0.1：localhost 主机名在用户态系统代理 profile 切换/远端节点
    时会被劫持转发到代理远端（装机 2026-11-05 §B4 实证 502 ×18），127.0.0.1
    不经代理解析。
    """
    port = (os.environ.get("AGENTOS_KERNEL_PORT") or "").strip() or "9100"
    return f"http://127.0.0.1:{port}"


def _open_no_proxy(req: urllib.request.Request, timeout: float) -> Any:
    """回环请求强制无代理 opener（ProxyHandler({}) 覆盖注册表/env 代理面）。

    先例 llm/router_factory.disable_llm_proxy（LLM 出口强制直连）：回环调用
    走代理在任何部署形态都不成立（装机 2026-11-05 §B4）。
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(req, timeout=timeout)


def _bearer_token(headers: dict[str, str] | None) -> str | None:
    """从转发头提取 caller bearer token（内核 dispatcher 原样透传 Authorization）。"""
    for k, v in (headers or {}).items():
        if isinstance(k, str) and k.lower() == "authorization" and isinstance(v, str):
            bare = v[7:] if v[:7].lower() == "bearer " else v
            return bare or None
    return None


def fetch_mode_agents(token: str | None) -> tuple[list[dict[str, Any]], str | None]:
    """GET /api/v1/schema 取 mode_agents（{key, plugin_id, path}）。

    返回 (entries, error)：error 为 None = 取数成功（entries 可为空表）；
    非 None = 取数失败原因（调用方降级仅系统表并注明）。无 caller token 时
    不发请求（schema 需已认证读角色）。内核未透出该字段（旧版本 additive
    缺席）按空注册表处理，不算降级。
    """
    if not token:
        return [], "no caller token: /api/v1/schema requires authentication"
    req = urllib.request.Request(
        f"{_kernel_base_url()}/api/v1/schema",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with _open_no_proxy(req, _SCHEMA_TIMEOUT_SECONDS) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError) as exc:  # URLError/HTTPError/超时 ⊆ OSError；JSON ⊆ ValueError
        logger.warning("[agent_manager] /api/v1/schema 取数失败（降级仅系统表）| error=%s", exc)
        return [], f"schema fetch failed: {exc}"
    entries = payload.get("mode_agents") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return [], None
    return [e for e in entries if isinstance(e, dict)], None


# ══ 定位与扫描（routes.rs collect_yaml_files / resolve_agent_yaml_path +
#    server.rs find_agent_yaml 语义）══


def is_safe_agent_id(agent_id: str) -> bool:
    """agent_id 白名单（字母/数字/`-`/`_`）——防 percent-decode 后路径穿越。"""
    return bool(agent_id) and all(c.isascii() and (c.isalnum() or c in "-_") for c in agent_id)


def collect_yaml_files(dir_path: Path) -> list[Path]:
    """递归收集 .yaml/.yml（按路径排序保证稳定）。"""
    if not dir_path.is_dir():
        return []
    files = [p for p in dir_path.rglob("*") if p.suffix in (".yaml", ".yml") and p.is_file()]
    return sorted(files)


def find_agent_yaml(dir_path: Path, agent_id: str) -> Path | None:
    """两轮匹配：文件名 <agent_id>.yaml → yaml 内 config_id（递归）。"""
    target = f"{agent_id}.yaml"
    fallback: list[Path] = []
    for p in sorted(dir_path.iterdir()) if dir_path.is_dir() else []:
        if p.is_dir():
            found = find_agent_yaml(p, agent_id)
            if found is not None:
                return found
        elif p.name == target:
            return p
        elif p.suffix == ".yaml":
            fallback.append(p)
    for p in fallback:
        try:
            raw = p.read_text(encoding="utf-8")
            cfg = yaml.safe_load(raw)
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(cfg, dict) and cfg.get("config_id") == agent_id:
            return p
    return None


def resolve_agent_yaml_path(agent_id: str) -> Path | None:
    """顶层 config/agents/<id>.yaml 优先，再递归分类子目录；非法 id 一律 None。"""
    if not is_safe_agent_id(agent_id):
        return None
    agents_dir = _agents_dir()
    top = agents_dir / f"{agent_id}.yaml"
    if top.is_file():
        return top
    return find_agent_yaml(agents_dir, agent_id)


# ══ 掩码与 etag（config_service.rs mask_secrets / compute_etag 语义）══

_SECRET_KEY_MARKERS = ("api_key", "apikey", "secret", "token", "password")


def _is_secret_key(key: str) -> bool:
    lower = key.lower()
    return any(marker in lower for marker in _SECRET_KEY_MARKERS)


def _mask_secret_value(value: Any) -> Any:
    """`${ENV}` 占位符原样，真实明文 → `****`（非字符串原样保留）。"""
    if not isinstance(value, str):
        return value
    if value.startswith("${") and value.endswith("}"):
        return value
    return "****"


def mask_secrets(value: Any) -> Any:
    """递归掩码敏感字段值（secret 命中后其子树不再递归——对齐内核实现）。"""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if isinstance(k, str) and _is_secret_key(k):
                out[k] = _mask_secret_value(v)
            else:
                out[k] = mask_secrets(v)
        return out
    if isinstance(value, list):
        return [mask_secrets(v) for v in value]
    return value


def compute_etag(raw: str) -> str:
    """磁盘原文 sha256 hex（弱校验语义，B4）。"""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ══ 业务语义（routes.rs agents_handler / get / put 逐项对齐）══


def _agent_list_item(parsed: dict[str, Any], fallback_id: str, item_id: str | None = None) -> dict[str, Any] | None:
    """yaml dict → 列表条目（config_id/name 身份字段语义单点，系统/模式两源共用）。

    config_id 链 = yaml config_id → yaml id → fallback_id（模式面 fallback 为键
    stem，注册键权威）；item_id 覆盖寻址 id（模式面为完整模式键）。
    """
    config_id = str(parsed.get("config_id") or parsed.get("id") or fallback_id)
    if not config_id:
        return None
    return {
        "id": item_id or config_id,
        "config_id": config_id,
        "name": str(parsed.get("name") or config_id),
        "description": str(parsed.get("description") or ""),
        # 图标配置原样透出（emoji 优先，其次内置图标名）：
        # 渲染语义在前端单一真值里定，后端不猜缺省图标；
        # 未配置 = 空串交前端兜底。
        "icon": str(parsed.get("icon") or ""),
        "agent_type": str(parsed.get("agent_type") or ""),
        "status": "active",
        "model": str(parsed.get("model") or parsed.get("model_tier") or ""),
        "level": str(parsed.get("level") or ""),
        "model_tier": str(parsed.get("model_tier") or ""),
    }


def _agent_matches(item: dict[str, Any], agent_type: str | None, needle: str) -> bool:
    """agent_type 精确过滤 + name/config_id/description 大小写不敏感子串过滤。"""
    if agent_type is not None and item["agent_type"] != agent_type:
        return False
    if needle:
        haystack = (item["name"] + "\n" + item["config_id"] + "\n" + item["description"]).lower()
        if needle not in haystack:
            return False
    return True


def list_agents(agent_type: str | None = None, search: str | None = None) -> dict[str, Any]:
    """扫描 config/agents/**/*.yaml → {items, total}（agent_type 过滤 + search 子串过滤）。

    search 对 name/config_id/description 做大小写不敏感子串匹配；空白串视为
    不过滤（对齐前端搜索框清空场景）。条目标 source: system。
    """
    needle = (search or "").strip().lower()
    items: list[dict[str, Any]] = []
    for path in collect_yaml_files(_agents_dir()):
        try:
            parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        if not isinstance(parsed, dict):
            continue
        item = _agent_list_item(parsed, fallback_id="")
        if item is None or not _agent_matches(item, agent_type, needle):
            continue
        item["source"] = "system"
        items.append(item)
    return {"items": items, "total": len(items)}


def _mode_agent_items(entries: list[dict[str, Any]], agent_type: str | None, needle: str) -> list[dict[str, Any]]:
    """schema mode_agents 注册表 → 列表条目（用户副本内容优先，坏条目跳过）。"""
    items: list[dict[str, Any]] = []
    for entry in entries:
        key = str(entry.get("key") or "")
        plugin_id = str(entry.get("plugin_id") or "")
        parsed_key = _parse_mode_agent_key(key) if key else None
        if parsed_key is None or not plugin_id:
            continue
        mode, stem = parsed_key
        copy = _mode_user_copy_path(mode, stem)
        raw_path = entry.get("path")
        seed = Path(str(raw_path)) if raw_path else _mode_factory_seed_path(mode, stem)
        source_file = copy if (copy is not None and copy.is_file()) else seed
        try:
            parsed = yaml.safe_load(source_file.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        if not isinstance(parsed, dict):
            continue
        item = _agent_list_item(parsed, fallback_id=stem, item_id=key)
        if item is None or not _agent_matches(item, agent_type, needle):
            continue
        item["source"] = f"mode:{plugin_id}"
        items.append(item)
    return items


def aggregate_agents(
    agent_type: str | None = None,
    search: str | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """双来源聚合列表（§4.4）：系统注册表 + 模式包注册表。

    模式包条目经 /api/v1/schema 的 mode_agents 取数（caller token 复用内核
    鉴权）；取不到时降级仅系统表，经顶层 mode_registry 注明（available=false
    + error 原因），条目缺模式面不误报为全量。
    """
    base = list_agents(agent_type, search)
    entries, error = fetch_mode_agents(token)
    items = list(base["items"])
    if error is None:
        items.extend(_mode_agent_items(entries, agent_type, (search or "").strip().lower()))
    return {
        "items": items,
        "total": len(items),
        "mode_registry": {"available": error is None, "error": error},
    }


# ══ 模式声明面聚合（mode.yaml 单一真值，2026-09-28 设计 D5）══

# mode.yaml 声明字段白名单（schema fail-closed：未知字段 = 拒绝——防拼写漂移与
# 空转声明回流；评估域字段经 mode.get_profile 消费，一并入册不算空转）。
_MODE_DECL_REQUIRED = ("mode", "name")
_MODE_DECL_ENUMS = {
    "presenter_source": {"data_cards", "agent_registry", "none"},
    "tool_card": {"native", "collapse", "hide"},
    # 管道消费情境（D2 多管裁定）：conversation=对话链（会话路由）/ task=任务链（派发路由）
    "pipeline_context": {"conversation", "task"},
    # 持有方式：本批只开 registry（登记处引用）；package 包内自持落地通道留拍板，
    # 校验拒绝（fail-closed，防声明了走不通）
    "pipeline_source": {"registry"},
}
_MODE_DECL_KNOWN = {
    "mode",
    "name",
    "description",
    "pipelines",
    "panel_page_id",
    "presenter",
    "tool_card",
    "material",
    "persona",
    "theme",
    "icon",
    "plan_spec",
    "planning_executors",
    "chain",
    "suite",
    "material_scope",
    "levers",
    "verifier_families",
    "weights",
    "budget",
    "default",
    "inject_tools",
    "inject_tool_ids",
    # 任务级门禁声明（L0 通用层，2026-10-28 方案 §3.2 / ADR 2026-10-27 步骤 2）：
    # 与 verifier_families 分工（后者服务自进化 suite 回归）。base 引用的指标 id
    # 单源在 evaluation 插件的指标清单（config_files 注入面），漂移由
    # tests/plugins/shared/test_l0_metrics_declaration.py 守。
    "ci",
    # 前台可选声明（R10③ 补充裁定 2026-10-14）：false = 不出现在前台模式
    # 选择面选项（默认模式=兜底无需选、自进化等后台型模式不在前台选）；
    # 缺省 = 可选（向后兼容既有声明），显式声明才隐藏。
    "foreground_selectable",
}
_PIPELINE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


def _validate_pipelines(data: dict[str, Any]) -> str:
    """pipelines 列表声明校验（D2 多管列表化，批 F）。

    name 非空登记名且唯一（一管一配置）、context 枚举必填（消费情境随声明）、
    source 缺省 registry 且仅 registry（package 包内自持待拍板，fail-closed）。
    返回错误串（空 = 合法）；零声明 = 不写该键（空列表拒绝——缺省语义不靠空列表表达）。
    """
    pipelines = data.get("pipelines")
    if pipelines is None:
        return ""
    if not isinstance(pipelines, list) or not pipelines:
        return f"pipelines 须为非空列表: {pipelines!r}（零声明 = 不写该键，缺省共享 autonomous）"
    seen: set[str] = set()
    for item in pipelines:
        if not isinstance(item, dict):
            return f"pipelines 条目须为 dict: {item!r}"
        name = item.get("name")
        if not (isinstance(name, str) and _PIPELINE_ID_RE.match(name)):
            return f"pipelines[].name 形态非法: {name!r}（须为 config/pipelines 登记名）"
        if name in seen:
            return f"pipelines[].name 重复: {name!r}（一管一配置，name 唯一）"
        seen.add(name)
        context = item.get("context")
        if context not in _MODE_DECL_ENUMS["pipeline_context"]:
            return (
                f"pipelines[].context 须为 {sorted(_MODE_DECL_ENUMS['pipeline_context'])} 之一"
                f"（消费情境必填）: {context!r}"
            )
        source = item.get("source", "registry")
        if source == "package":
            return "pipelines[].source=package 包内自持待拍板（现行通道 = registry 登记处引用）"
        if source not in _MODE_DECL_ENUMS["pipeline_source"]:
            return f"pipelines[].source 须为 registry: {source!r}"
    return ""


def validate_mode_declaration(data: Any) -> tuple[dict[str, Any] | None, str]:
    """mode.yaml 声明校验：返回 (声明, 错误)；错误非空 = 无效（调用方 fail-closed）。"""
    if not isinstance(data, dict):
        return None, "非 dict 形态"
    for key in _MODE_DECL_REQUIRED:
        if not isinstance(data.get(key), str) or not data[key].strip():
            return None, f"缺必需字段 {key}"
    unknown = sorted(set(data) - _MODE_DECL_KNOWN)
    if unknown:
        return None, f"未知字段 {unknown}（白名单外禁止）"
    err = _validate_pipelines(data)
    if err:
        return None, err
    presenter = data.get("presenter")
    if presenter is not None and (
        not isinstance(presenter, dict) or presenter.get("source") not in _MODE_DECL_ENUMS["presenter_source"]
    ):
        return None, f"presenter.source 须为 {sorted(_MODE_DECL_ENUMS['presenter_source'])} 之一"
    tool_card = data.get("tool_card")
    if tool_card is not None and tool_card not in _MODE_DECL_ENUMS["tool_card"]:
        return None, f"tool_card 须为 {sorted(_MODE_DECL_ENUMS['tool_card'])} 之一"
    persona = data.get("persona")
    if persona is not None and (
        not isinstance(persona, dict) or not isinstance(persona.get("from"), str) or not persona.get("from", "").strip()
    ):
        return None, "persona 须为 {replace: bool, from: <execution_context 键>}"
    # theme/icon（批 G⑤ 声明面开启，消费在 G-B 前端）：可选非空字符串，
    # 简单形态校验（theme=主题 id，icon=选择器选项图标 emoji）。零声明 =
    # 不写该键（缺省语义不靠空值表达，与 pipelines 同口径）。
    for key in ("theme", "icon"):
        if key in data:
            value = data[key]
            if not isinstance(value, str) or not value.strip():
                return None, f"{key} 须为非空字符串（不声明 = 不切换主题/无图标）"
    # plan_spec（批 B2 领域规格注册）：可选，值形态 = 技能名（包内 skills/
    # 随包，工作空间并集快照按名可读；形态闸与技能解析同源 is_skill_name）。
    # 只收技能名一种形态——不声明 = 无方案规格；路径形态拒收（消费通道仅
    # 「按名读快照」一条，防第二路径形态回流）。
    if "plan_spec" in data:
        plan_spec = data["plan_spec"]
        if not is_skill_name(plan_spec):
            return None, ("plan_spec 须为技能名形态（如 skill-solution-software；不声明 = 不写该键）")
    # planning_executors（批 B4 plan 态白名单注册化）：可选字符串列表，元素 =
    # plan 态可派发执行者键（mode_X/<stem> 或系统 agent 裸名，形态闸与
    # mode_keys 聚合消费同源 is_planning_executor_key）。零声明 = 不写该键
    # （空列表拒绝，缺省语义不靠空值表达，与 pipelines 同口径）；重复键不在
    # 此拒——消费方按集合语义聚合去重。
    if "planning_executors" in data:
        declared = data["planning_executors"]
        if not isinstance(declared, list) or not declared:
            return None, ("planning_executors 须为非空列表（不声明 = 不写该键，缺省 = 零贡献）")
        for key in declared:
            if not is_planning_executor_key(key):
                return None, (f"planning_executors[] 执行者键须为 mode_X/<stem> 或系统 agent 裸名形态: {key!r}")
    # default（出生默认模式，M1 并入刀）：可选布尔；至多一包可标 true，
    # 多标在 _scan_mode_declarations 聚合层整批复决（fail-closed）。
    if "default" in data and not isinstance(data["default"], bool):
        return None, "default 须为布尔（不声明 = 非默认模式）"
    # inject_tools（包级工具并入声明，守卫 C）：可选布尔；true = 本包
    # plugin.json capabilities.tools 参与非任务管道并入（mode_keys 聚合消费），
    # 未声明/false = 注册式工具包零贡献。
    if "inject_tools" in data and not isinstance(data["inject_tools"], bool):
        return None, "inject_tools 须为布尔（不声明 = 不参与工具并入）"
    # inject_tool_ids（2026-11-11 模式标签注入）：可选非空列表，元素 = 工具 id
    # 形态；工具由别的插件注册（本包只声明借用的工具 id），任务/会话管道都并入
    # （消费点 agent_config_load._merge_mode_tools 经 mode_keys 聚合）。
    if "inject_tool_ids" in data:
        declared_tools = data["inject_tool_ids"]
        if not isinstance(declared_tools, list) or not declared_tools:
            return None, "inject_tool_ids 须为非空列表（不声明 = 零贡献）"
        for name in declared_tools:
            if not (isinstance(name, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", name)):
                return None, f"inject_tool_ids[] 工具 id 形态非法: {name!r}"
    # foreground_selectable（R10③ 补充裁定 2026-10-14）：可选布尔；false =
    # 不出现在前台模式选择面选项（默认兜底/后台型模式），缺省 = 可选。
    if "foreground_selectable" in data and not isinstance(data["foreground_selectable"], bool):
        return None, "foreground_selectable 须为布尔（不声明 = 前台可选）"
    return data, ""


def _scan_mode_declarations(
    root: Path | None = None,
) -> tuple[list[tuple[str, dict[str, Any]]], list[str]]:
    """出厂模式包 mode.yaml 扫描 + schema 校验（聚合读面与目录取数单点）。

    root 缺省取 `_factory_modes_dir()`（测试注入缝同一语义；显式传入供
    mode.list 缓存保证指纹与实际计算读同一个根）。

    返回 ((包目录名, 声明), errors)：包目录名即插件 id（前端端点路由消费，
    与 mode 键独立保留）。单包校验失败 = 该包缺位 + errors 记原因
    （fail-closed 不带病透出），其余包不受影响；目录缺失 = 空集（无模式包
    的合法形态）。用户自建包双根接管留 Wave2（出厂七包为现役全集）。
    """
    decls: list[tuple[str, dict[str, Any]]] = []
    errors: list[str] = []
    root = _factory_modes_dir() if root is None else root
    if root.is_dir():
        for pkg in sorted(root.glob("mode_*")):
            # 包资格 = mode.yaml 在位：共享根 mode_ 前缀还有平铺文件
            # （mode_keys.py）与非模式包插件（mode_material_inject 管道步骤）
            if not (pkg / "mode.yaml").is_file():
                continue
            decl_path = pkg / "mode.yaml"
            try:
                data = yaml.safe_load(decl_path.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError) as exc:
                errors.append(f"{pkg.name}: mode.yaml 不可读（{exc}）")
                continue
            decl, err = validate_mode_declaration(data)
            if decl is None:
                errors.append(f"{pkg.name}: {err}")
                continue
            decls.append((pkg.name, decl))
    # default 至多一个（M1 并入刀，契约 §3 增强 3）：多标 = 全部 default 标记
    # 拒绝（fail-closed 不带病透出——宁无默认不可歧义默认），errors 记各包原因。
    default_pkgs = [name for name, decl in decls if decl.get("default") is True]
    if len(default_pkgs) > 1:
        errors.extend(f"{name}: default 多标（至多一个默认模式）" for name in default_pkgs)
        decls = [(name, {k: v for k, v in decl.items() if k != "default"}) for name, decl in decls]
    return decls, errors


def _declared_pipelines(decl: dict[str, Any]) -> list[dict[str, str]]:
    """声明透传为 [{name, context}]（schema 已校验；无声明 = 空列表，消费侧回落
    共享 autonomous——缺省语义在消费面表达，不在此补默认条目）。"""
    pipelines = decl.get("pipelines")
    if not isinstance(pipelines, list):
        return []
    return [
        {"name": item["name"], "context": item["context"]}
        for item in pipelines
        if isinstance(item, dict) and isinstance(item.get("name"), str) and isinstance(item.get("context"), str)
    ]


def aggregate_modes() -> dict[str, Any]:
    """出厂模式包 mode.yaml 聚合（直读包目录，进程内文件面，零服务依赖）。

    persona 声明原样透传 {replace, from}（schema 已校验；未声明 = None——前端
    附身注入键按 persona.from 派生、会话出生提示按 persona.replace 判定，
    批 G-B 前端通用化消费面）。
    """
    decls, errors = _scan_mode_declarations()
    modes = [
        {
            "mode": decl["mode"],
            "name": decl["name"],
            "description": decl.get("description"),
            "pipelines": _declared_pipelines(decl),
            "panel_page_id": decl.get("panel_page_id"),
            "presenter": decl.get("presenter") or {"source": "none"},
            "tool_card": decl.get("tool_card") or "native",
            "material": decl.get("material"),
            "persona": decl.get("persona"),
            "theme": decl.get("theme"),
            "icon": decl.get("icon"),
            "plan_spec": decl.get("plan_spec"),
            "planning_executors": decl.get("planning_executors"),
            "default": decl.get("default") is True,
            "foreground_selectable": decl.get("foreground_selectable") is not False,
            "plugin_id": pkg_name,
        }
        for pkg_name, decl in decls
    ]
    return {"modes": modes, "total": len(modes), "errors": errors}


# ══ mode.list 模式目录缓存（PL-5：按注册表指纹缓存，注册表变更即失效）══
#
# 取数面 = 出厂模式包磁盘声明（mode_<name>/mode.yaml + skills/<name>/SKILL.md
# 的 frontmatter description），进程内文件面、与租户/用户无关（用户自建包
# 双根接管不在本读面）。注册表无版本/修订面（内核 mode_registry 状态机已
# 退役，/api/v1/schema 的 mode_agents 按需聚合），故缓存键 = 注册表内容指纹：
# 包目录名 + mode.yaml 全文 sha256 + 技能目录名 + SKILL.md 全文 sha256。
# 指纹逐调用现算（当前七包 12 技能 ≈ 3ms，远低于现算 25.7ms/59ms），命中即
# 返回深拷贝，调用方改动不回污缓存；失效边界 = 指纹覆盖的文件集（含增删），
# 包外资源（plugin.json/agents/ 等）不进 mode.list 载荷、由各消费面自持。
_MODE_LIST_CACHE_LOCK = threading.Lock()
_MODE_LIST_CACHE: tuple[tuple[Any, ...], list[dict[str, Any]]] | None = None


def _mode_registry_fingerprint(root: Path) -> tuple[Any, ...]:
    """模式目录注册表内容指纹（mode.list 缓存键；任何字节/条目变化即变）。

    与取数面同口径枚举：`mode_*` 目录（mode.yaml 在位为包资格）+ 包内
    `skills/<name>/SKILL.md`（约定目录即注册）。mode.yaml 与 SKILL.md 取全文
    摘要——载荷只消费二者内容，内容哈希可捕获 mtime+size 不变的重写。
    任一读失败按该条目缺位记录（与取数面 fail-closed 语义一致：坏包/坏技能
    不贡献载荷，指纹只需可判别状态）。
    """
    items: list[Any] = [str(root)]
    try:
        with os.scandir(root) as scan:
            pkg_entries = sorted(
                (entry for entry in scan if entry.name.startswith("mode_") and entry.is_dir()),
                key=lambda entry: entry.name,
            )
    except OSError:
        return tuple(items)  # 根目录缺失/不可读 = 空注册表（取数面同语义）
    for pkg in pkg_entries:
        decl_digest: str | None = None
        try:
            with open(os.path.join(pkg.path, "mode.yaml"), "rb") as decl:
                decl_digest = hashlib.sha256(decl.read()).hexdigest()
        except OSError:
            pass  # 无/不可读 mode.yaml：该包不进取数面，摘要 None 亦为稳定状态
        items.append((pkg.name, decl_digest))
        try:
            with os.scandir(os.path.join(pkg.path, "skills")) as skill_scan:
                skill_entries = sorted(
                    (entry for entry in skill_scan if entry.is_dir()),
                    key=lambda entry: entry.name,
                )
        except OSError:
            continue  # 无 skills/ 目录 = 空技能清单
        for skill in skill_entries:
            skill_digest: str | None = None
            try:
                with open(os.path.join(skill.path, "SKILL.md"), "rb") as skill_md:
                    skill_digest = hashlib.sha256(skill_md.read()).hexdigest()
            except OSError:
                pass  # 无 SKILL.md = 该目录不是技能（约定目录即注册）
            if skill_digest is not None:
                items.append((pkg.name, skill.name, skill_digest))
    return tuple(items)


def _compute_mode_list(root: Path) -> list[dict[str, Any]]:
    """现算模式目录条目（list_modes 的未缓存计算体；取数语义见其 docstring）。"""
    decls, _errors = _scan_mode_declarations(root)
    entries: list[dict[str, Any]] = []
    for pkg_name, decl in decls:
        chain = decl.get("chain")
        entry = chain.get("entry") if isinstance(chain, dict) else None
        desc = decl.get("description")
        icon = decl.get("icon")
        theme = decl.get("theme")
        plan_spec = decl.get("plan_spec")
        planning_executors = decl.get("planning_executors")
        entries.append(
            {
                "mode": decl["mode"],
                "name": decl["name"],
                "description": desc if isinstance(desc, str) else None,
                "pipelines": _declared_pipelines(decl),
                "chain": {"entry": entry if isinstance(entry, str) else None},
                "icon": icon if isinstance(icon, str) else None,
                "theme": theme if isinstance(theme, str) else None,
                "plan_spec": plan_spec if isinstance(plan_spec, str) else None,
                "planning_executors": planning_executors if isinstance(planning_executors, list) else None,
                "default": decl.get("default") is True,
                # 技能清单与 mode.yaml 读自同一个包目录（双根胜负只有一套）
                "skills": list_package_skills(root / pkg_name),
            }
        )
    return sorted(entries, key=lambda e: e["mode"])


def list_modes() -> list[dict[str, Any]]:
    """模式目录条目（mode.list 服务取数面，{{mode_catalog}} 渲染单一真值）。

    条目 = mode 键 + name + description + 路由（pipelines 列表按消费情境 +
    chain.entry 入口执行者）——目录**文本**仅此两件（设计 D10 用户裁定）；
    另随载荷透出 icon/theme/plan_spec/planning_executors/default（批 G⑤ 选择器
    图标/主题声明 + 批 B2 领域方案规格注册 + 批 B4 规划期外包执行者声明 +
    default 出生默认绑定标志——{{mode_catalog}} 渲染面不消费——不进目录文本；
    plan_spec 消费 = 方案规划段骨架第零步按名查注册表，planning_executors 消费
    = task_submit plan 态闸经 mode_keys 磁盘聚合，default 消费 = 前端
    modeSessionBinder 出生无显式选择时绑定）。按 mode 键排序确定性输出（占位符
    渲染缓存前缀稳定依赖此）。description 未声明 = None，chain.entry 未声明 =
    None，pipelines 未声明 = 空列表（渲染侧回落共享 autonomous），icon/theme/
    plan_spec/planning_executors 未声明 = None，default 未声明 = False。
    skills = 包内技能清单聚合（`skills/<name>/SKILL.md` 在位即注册，免声明；
    取数与 mode.yaml 同一个包目录）——模式插件据此告诉智能体该模式有哪些技能
    可用；随载荷透出、不进目录文本，无 skills/ 目录 = 空列表。

    缓存：键 = `_mode_registry_fingerprint`（注册表内容哈希，注册表变更即失效，
    无需重启/事件接线）；命中返回深拷贝（调用方改动不回污缓存）。现算前后各取
    一次指纹，仅两次一致才入缓存——计算期间注册表被改写的载荷不落缓存。锁只用
    于缓存读写；插件宿主内 async 工具直接跑事件循环，另加锁防护多线程直调。
    缓存与租户无关（取数面为出厂包磁盘文件，无租户坐标）。
    """
    global _MODE_LIST_CACHE
    root = _factory_modes_dir()
    fingerprint = _mode_registry_fingerprint(root)
    with _MODE_LIST_CACHE_LOCK:
        cached = _MODE_LIST_CACHE
        if cached is not None and cached[0] == fingerprint:
            return copy.deepcopy(cached[1])
    entries = _compute_mode_list(root)
    if _mode_registry_fingerprint(root) == fingerprint:
        with _MODE_LIST_CACHE_LOCK:
            _MODE_LIST_CACHE = (fingerprint, copy.deepcopy(entries))
    return entries


# 字段声明原样搬内核 agents_schema_handler（来源 .agent_template_spec.yaml）
AGENT_SCHEMA_FIELDS: list[dict[str, Any]] = [
    {"name": "config_id", "type": "string", "label": "配置ID", "required": True},
    {"name": "name", "type": "string", "label": "名称", "required": True},
    {"name": "display_name", "type": "string", "label": "显示名称"},
    {"name": "description", "type": "textarea", "label": "描述"},
    {
        "name": "agent_type",
        "type": "select",
        "label": "类型",
        "options": [
            {"label": "主控", "value": "main"},
            {"label": "编排", "value": "orchestrator"},
            {"label": "专用", "value": "specialized"},
            {"label": "原子", "value": "atomic"},
            {"label": "系统", "value": "system"},
        ],
    },
    {
        "name": "level",
        "type": "select",
        "label": "层级",
        "options": [
            {"label": "L1", "value": "L1"},
            {"label": "L2", "value": "L2"},
            {"label": "L3", "value": "L3"},
        ],
    },
    {"name": "model_tier", "type": "string", "label": "模型档位"},
    {"name": "system_prompt", "type": "textarea", "label": "系统提示词"},
    {"name": "tool_ids", "type": "multiselect", "label": "工具"},
    {"name": "max_iterations", "type": "number", "label": "最大迭代"},
    {"name": "timeout_seconds", "type": "number", "label": "超时秒"},
    {"name": "tags", "type": "multiselect", "label": "标签"},
]


def _read_config_payload(config_id: str, path: Path, *, source: str, readonly: bool) -> tuple[int, dict[str, Any]]:
    """读 agent yaml 共用体（掩码 + 磁盘原文 etag + 来源/只读标注）。"""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return 500, {"error": f"read agent config {path}: {exc}"}
    etag = compute_etag(raw)
    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        return 500, {"error": f"agent config yaml parse error: {exc}"}
    if parsed is None:
        parsed = {}
    masked = mask_secrets(parsed)
    yaml_text = yaml.safe_dump(masked, allow_unicode=True, sort_keys=True, default_flow_style=False)
    return 200, {
        "config_id": config_id,
        "yaml": yaml_text,
        "etag": etag,
        "source": source,
        "readonly": readonly,
    }


def get_agent_config(agent_id: str) -> tuple[int, dict[str, Any]]:
    """读 agent yaml：系统侧 config/agents；模式包用户副本优先、出厂种子只读回落。"""
    path = resolve_agent_yaml_path(agent_id)
    if path is not None:
        return _read_config_payload(agent_id, path, source="system", readonly=False)
    resolved = _resolve_mode_agent_source(agent_id)
    if resolved is None:
        return 404, {"error": f"agent config not found: {agent_id}"}
    mode_path, source, readonly = resolved
    return _read_config_payload(agent_id, mode_path, source=source, readonly=readonly)


def put_agent_config(agent_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """写回 agent yaml：语法校验 400 → If-Match 409 → .bak 备份 → 写回。

    系统侧写 config/agents（既有机制原样）；模式包 agent（键 mode_X/<stem>）
    写用户副本文件，出厂种子回落作首写乐观锁基线，越界 fail-closed。
    """
    new_yaml = body.get("yaml")
    if not isinstance(new_yaml, str):
        return 400, {"error": "missing required field: yaml"}
    if_match = body.get("if_match")

    path = resolve_agent_yaml_path(agent_id)
    if path is None:
        parsed = _parse_mode_agent_key(agent_id) if agent_id else None
        if parsed is None:
            return 404, {"error": f"agent config not found: {agent_id}"}
        return _put_mode_agent_config(agent_id, parsed[0], parsed[1], new_yaml, if_match)

    # 语法校验先行（T2）：解析失败一律 400 拒写，磁盘保持原值。
    try:
        yaml.safe_load(new_yaml)
    except yaml.YAMLError as exc:
        return 400, {"error": f"agent config yaml invalid: {exc}"}

    # If-Match 乐观锁（A13）：必须匹配磁盘当前 ETag（缺失/不匹配 → 409）。
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return 500, {"error": f"read agent config {path}: {exc}"}
    current_etag = compute_etag(raw)
    if not (isinstance(if_match, str) and if_match == current_etag):
        return 409, {"error": f"ETag mismatch: current={current_etag}, given={if_match!r}"}

    # 先备份原文件（同目录，内核 with_extension("yaml.bak") 同构：<stem>.yaml.bak），
    # 再以原子替换写入新内容（write_text 直写有崩溃窗口 = agent 配置截断）。
    backup = path.with_suffix(".yaml.bak")
    try:
        backup.write_text(raw, encoding="utf-8")
        _atomic_write_text(path, new_yaml)
    except OSError as exc:
        return 500, {"error": f"write agent config {path}: {exc}"}
    return 200, {
        "config_id": agent_id,
        "success": True,
        "backup": backup.name,
        "etag": compute_etag(new_yaml),
    }


def _put_mode_agent_config(
    agent_id: str, mode: str, stem: str, new_yaml: str, if_match: Any
) -> tuple[int, dict[str, Any]]:
    """模式包 agent 写用户副本（<USER_ROOT>/plugins/modes/mode_<mode>/agents/）。

    用户副本已存在 → If-Match 对副本、.bak 备份副本；首写（副本不存在）→
    If-Match 对出厂种子内容（编辑器 GET 种子回落拿到的 etag），副本落盘无
    备份（出厂种子文件原样保留 = 出厂回落语义）。写盘成功后尝试用户仓
    git commit（<USER_ROOT>/.git 存在时；失败 warn 不阻断）。
    """
    copy = _mode_user_copy_path(mode, stem)
    if copy is None:
        return 500, {"error": "user root unavailable: mode agent user copy dir unresolved"}
    # agents_dir 与 copy 同源于 _user_plugins_dir()——copy 非 None 蕴含其非 None。
    agents_dir = _mode_user_copy_dir(mode)
    assert agents_dir is not None
    seed = _mode_factory_seed_path(mode, stem)
    if copy.is_file():
        current_path = copy
    elif seed.is_file():
        current_path = seed
    else:
        return 404, {"error": f"agent config not found: {agent_id}"}

    # 路径越界 fail-closed：写目标必须落在本模式包用户副本 agents/ 内
    # （解析器回归防御——键形态校验之外的第二道闸）。
    try:
        copy.resolve().relative_to(agents_dir.resolve())
    except (OSError, ValueError):
        return 400, {"error": f"write target escapes mode user copy dir: {agent_id}"}

    # 语法校验先行（T2，与系统侧一致）。
    try:
        yaml.safe_load(new_yaml)
    except yaml.YAMLError as exc:
        return 400, {"error": f"agent config yaml invalid: {exc}"}

    # If-Match 乐观锁：副本存在对副本，否则对出厂种子（首写基线）。
    try:
        raw = current_path.read_text(encoding="utf-8")
    except OSError as exc:
        return 500, {"error": f"read agent config {current_path}: {exc}"}
    current_etag = compute_etag(raw)
    if not (isinstance(if_match, str) and if_match == current_etag):
        return 409, {"error": f"ETag mismatch: current={current_etag}, given={if_match!r}"}

    backup: Path | None = None
    try:
        if copy.is_file():
            backup = copy.with_suffix(".yaml.bak")
            backup.write_text(raw, encoding="utf-8")
        else:
            copy.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(copy, new_yaml)
    except OSError as exc:
        return 500, {"error": f"write agent config {copy}: {exc}"}
    user_root = _user_root()
    if user_root is not None:
        _git_commit_user_copy(user_root, copy, agent_id)
    return 200, {
        "config_id": agent_id,
        "success": True,
        "backup": backup.name if backup is not None else None,
        "etag": compute_etag(new_yaml),
        "source": "user_copy",
        "readonly": False,
    }


def _git_commit_user_copy(user_root: Path, file_path: Path, agent_id: str) -> None:
    """用户仓 git 提交尝试（`<USER_ROOT>/.git` 存在时 add + commit）。

    git 不可用/非仓库/无变化/身份未配置/超时一律 warn 不阻断——文件落盘已
    成功，版本层失败不回滚写面（与 kernel 侧 user_space.rs git 提交助手
    并行开发中的语义对齐：UI 是编辑器，git 是同一份文件的版本层）。
    """
    if not (user_root / ".git").exists():
        return
    try:
        rel = file_path.resolve().relative_to(user_root.resolve()).as_posix()
    except (OSError, ValueError):
        logger.warning(
            "[agent_manager] 用户副本不在用户根内，跳过 git 提交 | agent=%s file=%s",
            agent_id,
            file_path,
        )
        return
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for subcommand, args in (
        ("add", ["add", "--", rel]),
        ("commit", ["commit", "-m", f"agent_manager: 更新模式包 agent 用户副本 {agent_id}"]),
    ):
        try:
            proc = subprocess.run(
                ["git", "-C", str(user_root), *args],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=8,
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning(
                "[agent_manager] 用户仓 git %s 执行失败（不阻断）| agent=%s error=%s",
                subcommand,
                agent_id,
                exc,
            )
            return
        if proc.returncode != 0:
            logger.warning(
                "[agent_manager] 用户仓 git %s 未成功（不阻断）| agent=%s stdout=%s stderr=%s",
                subcommand,
                agent_id,
                proc.stdout.strip(),
                proc.stderr.strip(),
            )
            return


# ══ PUT 鉴权（内核 0.2 token 自持检查，write_surface_auth 的 /ext 等价）══


def _require_admin(headers: dict[str, str] | None) -> tuple[int, str] | None:
    """admin 闸：无效/缺失/过期 token → 401；有效但非 admin → 403。

    内核 write_surface_auth 不覆盖 /ext/**，本插件自持等价检查。角色判定按
    token 内 username/user_id（内核 token 无签名同水位；store 自定义 admin
    用户名不同时会误拒——0.2 单 admin 开发期已知限制，ADR 已记录）。
    """
    authz = ""
    for k, v in (headers or {}).items():
        if isinstance(k, str) and k.lower() == "authorization" and v:
            authz = str(v)
            break
    token = authz[7:] if authz.lower().startswith("bearer ") else ""
    if not token:
        return 401, "missing bearer token"
    decoded = _decode_kernel_token(token)
    if decoded is None:
        return 401, "invalid or expired token"
    user_id, username, exp = decoded
    if int(time.time()) >= exp:
        return 401, "invalid or expired token"
    if username != "admin" and user_id != _BUILTIN_ADMIN_USER_ID:
        return 403, "admin role required"
    return None


# ══ 组装预览（/agents/{id}/prompt-preview：配置 → context 片段 → prompt_build 服务）══


def _preview_context_from_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """agent yaml dict → prompt.preview 的 context 片段（镜像 agent_config_load 装载语义）。

    逐项对齐 plugins/shared/agent_config_load/plugin.py 的装载行为：static_vars/
    dynamic_vars 取 items（enabled 缺省 True，非空列表才装载）、约束渲染
    "- [必须] "/"- [建议] " 行（无 constraints 中转）、agent_name 取 display_name。
    """

    def _items(key: str) -> list[Any]:
        block = cfg.get(key)
        if isinstance(block, dict) and block.get("enabled", True):
            items = block.get("items")
            if isinstance(items, list) and items:
                return items
        return []

    hard = cfg.get("hard_constraints")
    soft = cfg.get("soft_constraints")
    lines: list[str] = []
    if isinstance(hard, list):
        lines += [f"- [必须] {c}" for c in hard if isinstance(c, str)]
    if isinstance(soft, list):
        lines += [f"- [建议] {c}" for c in soft if isinstance(c, str)]
    return {
        "system_prompt": str(cfg.get("system_prompt", "") or ""),
        "static_vars": _items("static_vars"),
        "dynamic_vars": _items("dynamic_vars"),
        "constraints_text": "\n".join(lines),
        "agent_name": str(cfg.get("display_name") or ""),
    }


def _prompt_preview_caller() -> Any:
    """tool-executor 能力句柄的 async caller（跨插件服务调用既有通道，同
    prompt_build.fetch_mode_catalog 形态）。惰性解析：句柄未附送（KeyError）
    延迟到调用点，由 preview_agent_prompt 的 502 降级路径统一处理。"""
    te = plugin.get_capability("tool-executor")
    return bind_capability_caller(te, "tool-executor")


async def preview_agent_prompt(agent_id: str) -> tuple[int, dict[str, Any]]:
    """组装预览：agent.get 取配置 → context 片段 → prompt.preview 服务（组装单源）。

    系统键与模式键 mode_X/<stem> 同口（agent.get 两轮匹配 + 模式源解析）。
    预览态语义：无任务工作空间，{{session_workspace}} 注入为空。

    Returns:
        (status, payload)：404 not-found / 502 服务不可用或返回无效 /
        200 {system_message, dynamic_vars_message, agent_id, source_path}。
    """
    loaded = await agent_get(agent_id)
    if not loaded.get("found"):
        return 404, {"error": f"agent not found: {agent_id}"}
    try:
        caller = _prompt_preview_caller()
        envelope = await caller(
            "tool-executor.invoke",
            {
                "tool_name": "prompt.preview",
                "plugin_id": "pipeline_prompt_build",
                "args": {"context": _preview_context_from_config(loaded.get("config") or {})},
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[agent_manager] prompt.preview 服务调用失败 | agent_id=%s error=%s",
            agent_id,
            exc,
        )
        return 502, {"error": f"prompt preview service unavailable: {exc}"}
    data = envelope.get("data") if isinstance(envelope, dict) else None
    payload = data if isinstance(data, dict) else envelope
    if not isinstance(payload, dict) or not isinstance(payload.get("system_message"), str):
        return 502, {"error": f"prompt preview invalid response: {str(envelope)[:200]}"}
    return 200, {**payload, "agent_id": agent_id, "source_path": loaded.get("path", "")}


# ══ http.handle 分发（/ext/agent_manager/** 入口）══

_CONFIG_PATH_RE = re.compile(r"^/ext/agent_manager/agents/(?P<id>[^/]+)/config$")
# 模式包 agent 配置路由：{mode_id}/{stem} 两个单段参数组合寻址（键含 `/`，与
# 系统键在 URL 段数上不相交；manifest 侧为同形模板，寻址段数互斥无歧义）。
_MODE_CONFIG_PATH_RE = re.compile(r"^/ext/agent_manager/agents/(?P<mode>[^/]+)/(?P<stem>[^/]+)/config$")
# 组装预览路由：系统键单段 / 模式键两段，与 config 路由同构（字面尾段区分）。
_PREVIEW_PATH_RE = re.compile(r"^/ext/agent_manager/agents/(?P<id>[^/]+)/prompt-preview$")
_MODE_PREVIEW_PATH_RE = re.compile(r"^/ext/agent_manager/agents/(?P<mode>[^/]+)/(?P<stem>[^/]+)/prompt-preview$")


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
    description="HTTP endpoint handler for /ext/agent_manager/** (agent config management)",
)
async def http_handle(
    path: str = "",
    method: str = "GET",
    plugin_id: str = "",
    raw_body: str = "",
    headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
) -> dict[str, Any]:
    """按 path 分发到 agent_manager 端点（语义对齐原内核 /api/v1/agents* + 模式面）。"""
    try:
        q = query or {}

        if path == "/ext/agent_manager/agents" and method == "GET":
            agent_type = q.get("agent_type") or None
            # 聚合读面：复用 caller bearer token 取模式包注册表（取不到降级注明）。
            return _ok(
                _json_response(aggregate_agents(agent_type, search=q.get("search"), token=_bearer_token(headers)))
            )

        if path == "/ext/agent_manager/agents/schema" and method == "GET":
            return _ok(_json_response({"fields": AGENT_SCHEMA_FIELDS}))

        if path == "/ext/agent_manager/modes" and method == "GET":
            return _ok(_json_response(aggregate_modes()))

        m = _CONFIG_PATH_RE.match(path) if path else None
        mm = _MODE_CONFIG_PATH_RE.match(path) if path else None
        pm = _PREVIEW_PATH_RE.match(path) if path else None
        pmm = _MODE_PREVIEW_PATH_RE.match(path) if path else None

        if pm and method == "GET":
            status, payload = await preview_agent_prompt(pm.group("id"))
            return _ok(_json_response(payload, status))

        if pmm and method == "GET":
            mode_agent_id = f"{pmm.group('mode')}/{pmm.group('stem')}"
            status, payload = await preview_agent_prompt(mode_agent_id)
            return _ok(_json_response(payload, status))

        if m and method == "GET":
            status, payload = get_agent_config(m.group("id"))
            return _ok(_json_response(payload, status))

        if mm and method == "GET":
            mode_agent_id = f"{mm.group('mode')}/{mm.group('stem')}"
            status, payload = get_agent_config(mode_agent_id)
            return _ok(_json_response(payload, status))

        if m and method == "PUT":
            # admin 闸先行（内核 middleware 语义：鉴权先于 handler 一切判定）。
            denied = _require_admin(headers)
            if denied is not None:
                status, message = denied
                return _ok(_json_response({"error": message}, status))
            try:
                body = _decode_body(raw_body)
            except ValueError as exc:
                return _ok(_json_response({"error": str(exc)}, 400))
            status, payload = await asyncio.to_thread(put_agent_config, m.group("id"), body)
            return _ok(_json_response(payload, status))

        if mm and method == "PUT":
            # 模式面用户门控：manifest auth:user（dispatcher 验签），插件侧不再设
            # admin 闸——用户副本是用户可写资产（§4.4 双面编辑：系统面 admin、
            # 模式面用户）。
            try:
                body = _decode_body(raw_body)
            except ValueError as exc:
                return _ok(_json_response({"error": str(exc)}, 400))
            mode_agent_id = f"{mm.group('mode')}/{mm.group('stem')}"
            # 写回链含用户仓 git add/commit（同步子进程，timeout 8s ×2），
            # 出事件循环执行（light 合宿宿主 watchdog 判停滞即整组退出）。
            status, payload = await asyncio.to_thread(put_agent_config, mode_agent_id, body)
            return _ok(_json_response(payload, status))

        logger.warning("http.handle: no route for path=%s method=%s", path, method)
        return _ok(_json_response({"error": "not found", "path": path}, 404))
    except Exception as exc:  # noqa: BLE001
        logger.exception("agent_manager http.handle failed: %s", exc)
        return _error(f"agent_manager service error: {exc}", 500)


# ══ 服务面（capabilities.services 声明即契约，G2 校验声明=实现）══


@plugin.tool(
    name="agent.get",
    schema={
        "type": "object",
        "properties": {
            "agent_id": {
                "type": "string",
                "description": "Agent ID (yaml filename stem or config_id)",
            }
        },
        "required": ["agent_id"],
    },
    description="Load one agent config (parsed yaml dict) by agent_id (filename or config_id two-round match)",
)
async def agent_get(agent_id: str = "") -> dict[str, Any]:
    """按 agent_id 取解析后的 yaml dict（内部服务，不掩码——消费方为插件而非面板）。

    系统侧两轮匹配；模式键 mode_X/<stem> 用户副本优先、出厂种子回落。
    """
    path = resolve_agent_yaml_path(agent_id)
    if path is None:
        resolved = _resolve_mode_agent_source(agent_id)
        path = resolved[0] if resolved is not None else None
    if path is None:
        return {"found": False, "config": None}
    try:
        parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        # 配置存在但不可读/损坏：对外与 not-found 同形（契约不变），留痕供排查
        logger.warning(
            "[agent_manager] agent 配置读取失败（按 not-found 返回）| agent_id=%s path=%s error=%s", agent_id, path, exc
        )
        return {"found": False, "config": None}
    if not isinstance(parsed, dict):
        parsed = {}
    return {"found": True, "config": parsed, "path": str(path)}


@plugin.tool(
    name="agent.list",
    schema={
        "type": "object",
        "properties": {
            "agent_type": {
                "type": "string",
                "description": "Optional filter by agent_type field (e.g. main/orchestrator/specialized/atomic/system)",
            }
        },
    },
    description="List agent configs from config/agents/**/*.yaml (optional agent_type filter)",
)
async def agent_list(agent_type: str = "") -> dict[str, Any]:
    """agent 列表（双来源聚合，同 HTTP 列表语义；agent_type 空串 = 不过滤）。

    服务面无 caller token，模式包注册表取不到时按降级注明（mode_registry）。
    """
    return aggregate_agents(agent_type or None, token=None)


@plugin.tool(
    name="mode.list",
    schema={"type": "object", "properties": {}},
    description=(
        "List mode catalog entries [{mode, name, description, pipelines: [{name, context}], chain: {entry}, icon, theme, plan_spec, planning_executors, default, skills: [{name, description}]}] "
        "sorted by mode key (single source for the {{mode_catalog}} prompt placeholder); skills = the mode package's own skills (what the agent can load in that mode)"
    ),
)
async def mode_list() -> dict[str, Any]:
    """模式目录列表（mode.yaml 单一真值；条目 = 描述 + 路由，设计 D10）。"""
    modes = list_modes()
    return {"modes": modes, "total": len(modes)}


@plugin.tool(
    name="agent.config-validate",
    schema={
        "type": "object",
        "properties": {
            "yaml": {
                "type": "string",
                "description": "Agent config yaml text to validate",
            }
        },
        "required": ["yaml"],
    },
    description="Validate agent config yaml syntax (parse check, no disk write)",
)
async def agent_config_validate(**kwargs: Any) -> dict[str, Any]:
    """yaml 语法校验（解析检查，不写盘）。

    参数名 ``yaml`` 与模块名冲突，经 ``**kwargs`` 接收（SDK 按签名过滤，
    VAR_KEYWORD 全量透传——agentos_plugin_sdk/server.py:_filter_handler_kwargs）。
    """
    yaml_text = kwargs.get("yaml")
    if not isinstance(yaml_text, str) or not yaml_text:
        return {"valid": False, "error": "missing required field: yaml"}
    try:
        yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        return {"valid": False, "error": f"agent config yaml invalid: {exc}"}
    return {"valid": True, "error": None}


@plugin.on_load
async def _on_load(_params: dict[str, Any]) -> None:
    logger.info(
        "agent_manager started (agents dir: %s, factory modes: %s)",
        _agents_dir(),
        _factory_modes_dir(),
    )


if __name__ == "__main__":
    plugin.run()
