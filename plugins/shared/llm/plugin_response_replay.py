"""via=plugin 聚合响应 → 网关消费机可消费的形态。

provider 插件按聚合契约（ADR 2026-11-04）一次返回整体结果，不产逐 chunk 流；
网关的流式 / 非流式消费机都按上游原始响应形状取数，直接拿到聚合对象会解包失败：
流式在首块预读处对其调 ``__aiter__``，非流式取 ``.choices[0]``。本模块把聚合
结果还原成消费机认识的形状，事件翻译 / 半截快照 / 退化终判随之照常工作：

- 流式：归一 chunk 异步迭代器（``__aiter__`` / ``aclose`` 契约同 wire 层流对象）；
- 非流式：上游原始响应形状（``choices[0].message`` / ``usage``）。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

#: 重放片段的字符上限：整体结果已到手，单个流事件的体量仍须有界。
PIECE_CHARS = 512


def _replay_chunk(
    *,
    content: str | None = None,
    reasoning: str | None = None,
    tool_call: Any = None,
) -> SimpleNamespace:
    delta = SimpleNamespace(
        content=content, reasoning_content=reasoning, tool_calls=[tool_call] if tool_call else None
    )
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)], usage=None)


def _num(value: Any) -> int:
    return int(value or 0)


def aggregated_chunks(aggregated: Any) -> list[Any]:
    """聚合结果 → 归一 chunk 序列（思考 → 正文 → 工具调用 → usage 尾块）。

    ``finish_reason`` 的落点服从消费机的观察面：首 chunk 恒观察，后续 chunk 仅在
    同 chunk 携带 tool_calls 时观察——有工具调用时挂在最后一个工具调用 chunk 上，
    否则挂在首 chunk 上。
    """
    thinking = aggregated.thinking_text or ""
    text = aggregated.text or ""
    pieces: list[Any] = [_replay_chunk(reasoning=thinking[i : i + PIECE_CHARS]) for i in range(0, len(thinking), PIECE_CHARS)]
    pieces += [_replay_chunk(content=text[i : i + PIECE_CHARS]) for i in range(0, len(text), PIECE_CHARS)]
    tool_calls = aggregated.tool_calls or []
    pieces += [
        _replay_chunk(
            tool_call=SimpleNamespace(
                index=idx,
                id=tc.get("id"),
                function=SimpleNamespace(name=tc.get("name"), arguments=tc.get("arguments")),
            )
        )
        for idx, tc in enumerate(tool_calls)
    ]
    if not pieces:
        pieces.append(_replay_chunk())
    finish_at = len(pieces) - len(tool_calls) if tool_calls else 0
    pieces[finish_at].choices[0].finish_reason = aggregated.finish_reason

    usage = aggregated.usage or {}
    if usage:
        pieces.append(
            SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content=None, reasoning_content=None, tool_calls=None), finish_reason=None)],
                usage=SimpleNamespace(
                    prompt_tokens=_num(usage.get("prompt_tokens")),
                    completion_tokens=_num(usage.get("completion_tokens")),
                    total_tokens=_num(usage.get("total_tokens")),
                    prompt_tokens_details=SimpleNamespace(cached_tokens=_num(usage.get("cached_tokens"))),
                ),
            )
        )
    return pieces


class AggregatedChunkStream:
    """聚合响应的归一 chunk 流（``__aiter__`` / ``aclose`` 契约同 wire 层流对象）。"""

    def __init__(self, aggregated: Any) -> None:
        self.aggregated = aggregated
        self._chunks = iter(aggregated_chunks(aggregated))

    def __aiter__(self) -> AggregatedChunkStream:
        return self

    async def __anext__(self) -> Any:
        try:
            return next(self._chunks)
        except StopIteration:
            raise StopAsyncIteration from None

    async def aclose(self) -> None:
        """整体结果已在手，没有可释放的传输资源；保留契约供消费机 finally 与槽位释放绑定调用。"""


def aggregated_as_raw(aggregated: Any) -> Any:
    """非流式聚合结果按上游原始响应形状呈现（供非流式解析路径照常取数）。"""
    usage = aggregated.usage or {}
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=aggregated.text,
                    tool_calls=[
                        SimpleNamespace(
                            id=tc.get("id"),
                            function=SimpleNamespace(name=tc.get("name"), arguments=tc.get("arguments")),
                        )
                        for tc in aggregated.tool_calls or []
                    ],
                    reasoning_content=aggregated.thinking_text,
                ),
                finish_reason=aggregated.finish_reason,
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=_num(usage.get("prompt_tokens")),
            completion_tokens=_num(usage.get("completion_tokens")),
            total_tokens=_num(usage.get("total_tokens")),
            prompt_tokens_details=SimpleNamespace(cached_tokens=_num(usage.get("cached_tokens"))),
        )
        if usage
        else None,
    )
