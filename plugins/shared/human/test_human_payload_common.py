# @feature: FP-INTERACT 交互能力 | @vision: V2 全能闭环 | @ci: python-coverage
"""human payload 契约测试共用装配（origin ↔ judgment 两契约文件单源）。

server.py 装载（唯一模块名参数化，防裸名串扰）、假 event-bus/假插件、
interaction_request payload 取件、同步跑协程捷径——两文件共享此装配；
用例面（来源四元组契约 / 判断卡三区数据面）与 seeded 夹具归各自文件
（pytest 夹具按模块声明的既定约定，同 _libs/mode_tests 做法）。

共享件带 ``test_`` 前缀匹配 coverage omit（装配不进产品覆盖率测量）、
不用 ``Test*`` 类名（防 pytest 误收集）；裸名 import 依赖 pytest prepend
把本目录注入 sys.path。
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from typing import Any

_TOOLS_DIR = Path(__file__).resolve().parent.parent


def load_server(mod_name: str) -> Any:
    """importlib 显式路径 + 唯一模块名加载 server.py（同 test_human_server 约定）。"""
    if str(_TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(_TOOLS_DIR))
    sys.modules.pop("human", None)
    sys.modules.pop(mod_name, None)
    spec = importlib.util.spec_from_file_location(
        mod_name, Path(__file__).resolve().parent / "server.py"
    )
    assert spec is not None, "cannot load human/server.py"
    assert spec.loader is not None, "cannot load human/server.py"
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


class _FakeBus:
    """记录 notify 调用的假 event-bus capability。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        self.calls.append((method, params))


class _FakePlugin:
    """假插件：get_capability 按注入表返回，缺失抛 KeyError（同 SDK 语义）。"""

    def __init__(self, caps: dict[str, Any] | None = None) -> None:
        self._caps = caps or {}

    def get_capability(self, name: str) -> Any:
        if name not in self._caps:
            raise KeyError(name)
        return self._caps[name]


def _last_request_payload(bus: _FakeBus) -> dict[str, Any]:
    """取最近一条 interaction_request 事件的 payload。"""
    for _method, params in reversed(bus.calls):
        if params.get("event") == "interaction_request":
            return params["payload"]
    raise AssertionError("no interaction_request emitted")


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
