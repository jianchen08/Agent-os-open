# @feature: FP-0.2.〇 世界内嵌谱系 | @vision: V1 可进化 | @ci: python-coverage
"""mode_roleplay 游戏面测试共享装配（game/operation ↔ game/tick 同族脚手架）。

仅测试面共享：由同目录 test_roleplay_operations.py / test_roleplay_tick.py
裸名 import（pytest prepend 把本目录注入 sys.path）；文件名带 test_ 前缀以
匹配 coverage omit `*/test_*.py`（测试装配不进产品覆盖率测量），模块本体
无可收集用例，不含产品运行时面。

承载两文件逐条同构的部分（断言/装配语义与拆分前一致）：
- sys.path 补插（state_marker_parse 的 state_contract 真身）；
- server 模块唯一名装载、yaml 写盘、capability 存根、tool-executor 桩
  （state.adjudicate 直调 validate_and_apply——与生产服务同一实现）；
- 会话引导（rp fixture 公共主体）：会话行 + 双根卡/包 + 桩接线；
- HTTP 调用/回执解码/审计行读取捷径。

两种 adjudicate 现值来源形态（生产两条真实调用约定）：
- game/operation：桩用账本自持现值（use_caller_current=False，默认）；
- game/tick：编排侧随 accepted 逐步传 running 现值，同 tick 内后续步必须见
  前序结算结果（use_caller_current=True，不用账本自持）。
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

MODES_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Validator 单源真身（state_marker_parse 包内 state_contract；测试桩经它结算，
# 与生产 state.adjudicate 服务同一实现——禁第二套）。
_SHARED = MODES_DIR  # MODES_DIR = plugins/shared（三连 dirname 惯例，同族测试一致）
_STMP_DIR = os.path.join(MODES_DIR, "state_marker_parse")
for _p in (str(_SHARED), _STMP_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)
from state_contract import validate_and_apply  # noqa: E402

PANEL_EP = "/ext/mode_roleplay"
CONFIG = f"{PANEL_EP}/game/config"
ATTACH = f"{PANEL_EP}/game/session/attach"
MANIFEST = Path(MODES_DIR) / "mode_roleplay" / "plugin.json"
SDK_DOC = Path(MODES_DIR) / "mode_roleplay" / "webview" / "GAME_HOST_SDK.md"


def load_server(mod_name: str) -> Any:
    """按唯一模块名装载 mode_roleplay server.py（防与其它模式测试模块互覆）。"""
    path = os.path.join(MODES_DIR, "mode_roleplay", "server.py")
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def write_yaml(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(data, fh, allow_unicode=True)


class StubPlugin:
    """未 bootstrap 测试环境的 capability 存根：get_capability 恒可取。"""

    def __init__(self, handle: Any) -> None:
        self._handle = handle

    def get_capability(self, ns: str) -> Any:
        return self._handle


class FakeToolExecutor:
    """tool-executor 桩：character_state.get/update + state.adjudicate 三工具。

    state.adjudicate 分支直调真身 validate_and_apply（与生产服务同一实现）；
    账本现值内存态 + update 捕获，测试断言落账面。现值来源两形态见模块
    docstring（use_caller_current）。
    """

    def __init__(
        self,
        values: dict[str, Any],
        captured: list[tuple[str, str, dict]],
        *,
        use_caller_current: bool = False,
    ) -> None:
        self.values = values
        self.captured = captured
        self.updates: list[dict[str, Any]] = []
        self.fail_tools: set[str] = set()
        self.use_caller_current = use_caller_current

    async def call(self, method: str, params: dict[str, Any], timeout: float | None = None) -> Any:
        assert method == "invoke", "capability handle 收剥前缀方法名（tool-executor.invoke）"
        name = str(params.get("tool_name") or "")
        plugin_id = str(params.get("plugin_id") or "")
        args = params.get("args") or {}
        self.captured.append((name, plugin_id, args))
        if name in self.fail_tools:
            raise RuntimeError(f"{name} 不可用")
        if name == "character_state.get":
            return {"success": True, "data": {"card_id": args.get("card_id"), "values": dict(self.values)}}
        if name == "state.adjudicate":
            if self.use_caller_current:
                # 生产服务 = 纯委托：current 由调用方传（tick 编排传 running，随
                # accepted 逐步更新）——桩同构，不用账本自持值（同 tick 内后续步
                # 必须见前序结算结果）。
                current = dict(args.get("current") or {})
            else:
                current = dict(self.values)
            result = validate_and_apply(
                current, args.get("changes") or {},
                args.get("schema"), args.get("hard_rules"),
            )
            return {"success": True, "data": {
                "accepted": result.accepted, "rejected": result.rejected, "audit": result.audit,
            }}
        if name == "character_state.update":
            self.updates.append(dict(args))
            self.values.update(args.get("changes") or {})
            return {"success": True, "data": {"card_id": args.get("card_id"), "applied": True}}
        return {"success": False, "error": f"未知工具: {name}"}


def audit_rows(workspace: str) -> list[dict[str, Any]]:
    path = os.path.join(workspace, "rp_state_audit.jsonl")
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def bootstrap_session(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    patch_shared: Any,
    *,
    mod_name: str,
    row_schema: dict[str, Any],
    pack_decl: dict[str, Any],
    initial_values: dict[str, Any],
    card_name: str,
    pack_id: str,
    use_caller_current: bool = False,
) -> Any:
    """rp fixture 公共主体：server 模块 + 会话行（含 schema）+ 双根卡/包 + 桩。"""
    monkeypatch.setenv("AGENTOS_USER_CONFIG_DIR", str(tmp_path / "user_config"))
    module = load_server(mod_name)
    module.reset_providers()
    module._reset_game_channels()
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    module._OPS_ROWS = [{
        "pipeline_id": "pipe-1",
        "thread_id": "thread-1",
        "mode": "roleplay",
        "agent_id": "mode_roleplay/card_hero",
        "workspace": str(ws),
        "context.rp_state_schema": row_schema,
        "context.rp_state_hard_rules": {},
    }]

    async def _state_rows(**_kwargs: Any) -> list[dict[str, Any]]:
        return list(module._OPS_ROWS)

    module._set_provider("pipeline-state", _state_rows)
    captured: list[tuple[str, str, dict]] = []
    te = FakeToolExecutor(initial_values, captured, use_caller_current=use_caller_current)
    module.plugin = StubPlugin(te)
    patch_shared("plugin", module.plugin)  # 拆分后 rp_* 各持绑定，传播到消费点
    module.ops_te = te
    module.ops_captured = captured
    write_yaml(
        os.path.join(str(module._user_cards_dir()), "card_hero.yaml"),
        {"name": card_name, "pack_ids": [pack_id]},
    )
    write_yaml(os.path.join(str(module._user_packs_dir()), f"{pack_id}.yaml"), dict(pack_decl))
    return module


def call(
    module: Any,
    path: str,
    method: str = "GET",
    raw_body: str = "",
    query: dict[str, str] | None = None,
) -> dict[str, Any]:
    return asyncio.run(
        module.http_handle(path=path, method=method, raw_body=raw_body, query=query)
    )


def post(module: Any, path: str, body: dict[str, Any]) -> dict[str, Any]:
    return call(module, path, method="POST", raw_body=json.dumps(body))


def payload(result: dict[str, Any]) -> dict[str, Any]:
    assert result["success"] is True
    data = result["data"]
    assert data["body_encoding"] == "base64"
    return json.loads(base64.b64decode(data["body"]).decode("utf-8"))


def status_of(result: dict[str, Any]) -> int:
    return int(result["data"]["status"])
