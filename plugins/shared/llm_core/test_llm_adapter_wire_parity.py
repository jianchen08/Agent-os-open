# @feature: FP-T07 llm api | @ci: python-coverage
"""契约快照回归：同模型同输入，适配面 wire 请求与冻结契约字节级一致。

判据（FP-LLM-STACK-SINGLE-SOURCE AC-3 批 3 改造件）：适配服务面
（``llm_adapter`` / ``llm_dialects`` → 共享件 ``_llm_wire_stack``）在同一模型、
同一输入（messages / tools / 采样参数 / 超时）下产出的 wire 请求要素
（base_url / api_key / timeout / body 字节）与冻结契约快照完全一致。

快照来源（批 3 切换前取证）：既有「迁移期 parity」测试在切换前基线
（llm_core 车道 356 passed）机器证明了复制件与源实现
（``plugins/shared/llm/adapter.py`` + ``wire_client.py`` @ c0fe6922fc 派生）
字节级一致；本快照冻结自该复制件路径（``_run_new`` 流程）的实际请求输出。
llm 侧复制件随批 4 退役后，本测试以共享件为唯一被测对象、快照为唯一基准。

方法：走真实生产代码路径到方言发送点（唯一桩 = 方言 ``stream`` 捕获替身，
外部依赖替身，不触网）；捕获的 body 经 httpx 真实序列化器编码为字节后
与快照逐字节比较（字节级比较同时锁定键序契约）。覆盖两条有区分度的消息
适配路径（deepseek 采样保留 / minimax 非首位 system 角色修复）与无工具
纯正文路径；响应侧同时断言聚合契约（text/finish/usage）。
"""

from __future__ import annotations

import asyncio
import copy
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[3]
_LLM_CORE_DIR = _REPO_ROOT / "plugins" / "shared" / "llm_core"
_LLM_DIR = _REPO_ROOT / "plugins" / "shared" / "llm"
# llm_core 目录必须压过 llm 目录（两处 adapter.py 同名，`from adapter import
# LLMResponse` 须命中本目录实现——类型/协议归属地）。
for _d in (_LLM_DIR, _LLM_CORE_DIR):
    if str(_d) in sys.path:
        sys.path.remove(str(_d))
sys.path.insert(0, str(_LLM_DIR))
sys.path.insert(0, str(_LLM_CORE_DIR))

import llm_adapter  # noqa: E402
import llm_dialects  # noqa: E402

_LLM_DATA: dict[str, Any] = {
    "providers": {
        "deepseek": {
            "type": "deepseek",
            "api_base": "https://api.deepseek.test/v1",
            "keys": [{"id": "ds_main", "api_key": "sk-deepseek", "api_base": "https://api.deepseek.test/v1"}],
        },
        "minimax": {
            "type": "minimax",
            "api_base": "https://api.minimax.test/v1",
            "api_key": "sk-minimax",
        },
        "zhipu_coding": {
            "type": "zai",
            "api_base": "https://open.bigmodel.test/api/coding/paas/v4/",
            "api_key": "sk-zai",
        },
    },
    "models": {
        "deepseek-v4-pro": {"provider": "deepseek", "model_name": "deepseek-v4-pro"},
        "MiniMax-M3": {"provider": "minimax", "model_name": "MiniMax-M3"},
        "gw-glm-5.3-flash": {"provider": "zhipu_coding", "model_name": "glm-5.3-flash"},
    },
    "defaults": {},
}

with_tools: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "run shell",
            "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
        },
    }
]


def _text_chunks() -> list[Any]:
    return [
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="你", reasoning_content=None, tool_calls=None), finish_reason=None)],
            usage=None,
        ),
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="好", reasoning_content=None, tool_calls=None), finish_reason="stop")],
            usage=None,
        ),
        SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=5, completion_tokens=2, total_tokens=7, prompt_tokens_details=None)),
    ]


class _StubStream:
    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks
        self._idx = 0
        self.closed = False

    def __aiter__(self) -> _StubStream:
        return self

    async def __anext__(self) -> Any:
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    async def aclose(self) -> None:
        self.closed = True


class _Capture:
    """wire 发送点替身：记录请求要素，返回脚本化流。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def stream_chat(
        self, base_url: str, api_key: str, body: dict[str, Any], *, timeout: float, model_label: str = ""
    ) -> _StubStream:
        self.calls.append(
            {
                "base_url": base_url,
                "api_key": api_key,
                "body": copy.deepcopy(body),
                "timeout": timeout,
                "model_label": model_label,
            }
        )
        return _StubStream(_text_chunks())


@dataclass
class _Case:
    model: str
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] | None
    params: dict[str, Any]


_CASES = [
    pytest.param(
        _Case(
            model="deepseek-v4-pro",
            messages=[
                {"role": "system", "content": "系统提示"},
                {
                    "role": "assistant",
                    "content": "查一下",
                    "reasoning_content": "先想",
                    "tool_calls": [
                        {"id": "call_1", "type": "function", "function": {"name": "bash", "arguments": '{"cmd": "ls"}'}}
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "a.txt"},
                {"role": "user", "content": "总结🌊"},
            ],
            tools=with_tools,
            params={"temperature": 0.3, "max_tokens": 512, "reasoning_effort": "high"},
        ),
        id="deepseek-tools-thinking-cjk",
    ),
    pytest.param(
        _Case(
            model="MiniMax-M3",
            messages=[
                {"role": "system", "content": "s1"},
                {"role": "assistant", "content": "答", "reasoning_content": "想"},
                {"role": "system", "content": "运行时注入", "name": "inject"},
                {"role": "user", "content": "继续"},
            ],
            tools=None,
            params={"temperature": 0.7},
        ),
        id="minimax-role-fix",
    ),
    pytest.param(
        _Case(
            model="gw-glm-5.3-flash",
            messages=[
                {"role": "system", "content": "你是助手"},
                {"role": "user", "content": "你好，介绍一下你自己 😀"},
            ],
            tools=None,
            params={},
        ),
        id="zai-plain-cjk",
    ),
]

# ─────────────────── 契约快照（冻结自切换前复制件路径，勿手改） ───────────────────
# 取证方法见文件头；键序即请求字节序的一部分，逐字节比较会锁定它。

_CONTRACT_SNAPSHOT: dict[str, dict[str, Any]] = {
    "deepseek-tools-thinking-cjk": {
        "base_url": "https://api.deepseek.test/v1",
        "api_key": "sk-deepseek",
        "timeout": 30.0,
        "body": {
            "model": "deepseek-v4-pro",
            "messages": [
                {"role": "system", "content": "系统提示"},
                {
                    "role": "assistant",
                    "content": "查一下",
                    "reasoning_content": "先想",
                    "tool_calls": [
                        {"id": "call_1", "type": "function", "function": {"name": "bash", "arguments": '{"cmd": "ls"}'}}
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "a.txt"},
                {"role": "user", "content": "总结🌊"},
            ],
            "tools": with_tools,
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": 0.3,
            "max_tokens": 512,
            "reasoning_effort": "high",
        },
        "text": "你好",
        "finish": "stop",
        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7, "cached_tokens": 0},
    },
    "minimax-role-fix": {
        "base_url": "https://api.minimax.test/v1",
        "api_key": "sk-minimax",
        "timeout": 30.0,
        "body": {
            "model": "MiniMax-M3",
            "messages": [
                {"role": "system", "content": "s1"},
                {"role": "assistant", "content": "答", "reasoning_content": "想"},
                {"role": "user", "content": "运行时注入"},
                {"role": "user", "content": "继续"},
            ],
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": 0.7,
        },
        "text": "你好",
        "finish": "stop",
        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7, "cached_tokens": 0},
    },
    "zai-plain-cjk": {
        "base_url": "https://open.bigmodel.test/api/coding/paas/v4/",
        "api_key": "sk-zai",
        "timeout": 30.0,
        "body": {
            "model": "glm-5.3-flash",
            "messages": [
                {"role": "system", "content": "你是助手"},
                {"role": "user", "content": "你好，介绍一下你自己 😀"},
            ],
            "stream": True,
            "stream_options": {"include_usage": True},
        },
        "text": "你好",
        "finish": "stop",
        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7, "cached_tokens": 0},
    },
}


def _request_bytes(call: dict[str, Any]) -> bytes:
    """按 wire 发送形态（_auth_headers + json body）求真实 httpx 编码字节。"""
    headers = {"Authorization": f"Bearer {call['api_key']}", "Content-Type": "application/json"}
    request = httpx.Request("POST", "http://wire.parity.test/chat/completions", json=call["body"], headers=headers)
    return request.content


def _run_face(case: _Case) -> tuple[dict[str, Any], dict[str, Any]]:
    """适配服务面真实路径跑到方言发送点（唯一桩 = 方言 stream 捕获替身）。"""
    capture = _Capture()
    original = llm_dialects.get_dialect(llm_dialects.OPENAI_COMPAT)
    patched = llm_dialects.Dialect(
        key=original.key,
        type_keys=original.type_keys,
        build_payload=original.build_payload,
        stream=capture.stream_chat,
        post=original.post,
    )
    llm_dialects.register_dialect(patched, replace=True)
    try:
        face = llm_adapter.LLMAdapterFace(config_provider=lambda: {"llm": _LLM_DATA})
        result = asyncio.run(
            face.execute(
                model=case.model,
                messages=copy.deepcopy(case.messages),
                tools=copy.deepcopy(case.tools),
                stream=True,
                params={**case.params, "first_chunk_timeout": 30, "inter_chunk_timeout": 30},
            )
        )
    finally:
        llm_dialects.register_dialect(original, replace=True)
    assert len(capture.calls) == 1, "适配服务面应恰好发送一次（异常/重试会暴露）"
    return capture.calls[0], result


@pytest.mark.parametrize("case", _CASES)
def test_request_payload_byte_identical_before_and_after(case: _Case) -> None:
    """适配面（共享件线材）请求要素与冻结契约快照一致：URL / 鉴权 / 超时 /
    body 字节（含键序）逐项一致；响应侧聚合契约（text / finish / usage）同快照。

    名称沿 AC-3 载体语义：before = 切换前复制件路径冻结的契约快照，
    after = 共享件线材的现网请求（批 3 起被测对象）——两者字节级一致。"""
    call, result = _run_face(case)
    snap = _CONTRACT_SNAPSHOT[_case_id(case)]

    assert call["base_url"] == snap["base_url"]
    assert call["api_key"] == snap["api_key"]
    assert call["timeout"] == snap["timeout"]
    # dict 等值（失败时可读 diff）+ 字节级等值（锁定键序契约）双重断言
    assert call["body"] == snap["body"]
    assert _request_bytes(call) == _request_bytes(snap)
    assert len(_request_bytes(call)) > 0
    # 响应侧聚合契约与快照同源
    assert result["status"] == "streamed"
    assert result["dialect"] == "openai-compat"
    assert result["text"] == snap["text"]
    assert result["finish_reason"] == snap["finish"]
    assert result["usage"] == snap["usage"]


def _case_id(case: _Case) -> str:
    """参数化用例 id（与 _CASES 的 pytest.param id 对齐）。"""
    for param in _CASES:
        if param.values[0] is case:
            return str(param.id)
    raise AssertionError("未登记的快照用例")
