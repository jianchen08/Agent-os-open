"""任务轨迹读面的 SQL 常量与库读调用——本插件唯一的 I/O 点。

读取只走内核库读契约（db-read）。``db_read`` 是注入的可调用对象
``(face, sql, params) -> 信封``，成功信封是 ``{"status": 200, "body": {"columns",
"rows"}}``，行是按 SELECT 投影序排列的值数组。契约把每条 SQL 包成
``SELECT * FROM (<sql>) AS _scoped WHERE tenant_id = :__tenant__`` 再执行，所以每条
SQL 都投影真实租户列，内层查询自带租户等值谓词（不带时执行计划退化为全管道扫描）。

SQL 纪律（方案 §3.6）：

- 全部以模块级常量声明；语句以 SELECT 起头、不含分号（契约的语句级校验）。
- 值只经命名绑定参数进入 SQL；IN 列表用 ``json_each(:ids)`` 展开一个 JSON 数组。
- 名字带点的顶层键（router.last_response_text 等）在 JSON 路径里加双引号。
- patch_data 只作 json_extract、json_each、length 的实参，列表态不读整列。
- 带 json_each 的查询不写 ORDER BY（会引入临时 B 树），结果在 trajectory_core
  里按 (seq, 下标) 排序。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Any

import trajectory_core as core

DbRead = Callable[..., Awaitable[dict[str, Any]]]

PIPELINE_STATE_FACE = "pipeline_state"
TRACES_FACE = "traces"

STORAGE_UNAVAILABLE = "storage_unavailable"
STORAGE_ERROR = "storage_error"

_OK_STATUS = 200

# ── 范围（pipeline_state）────────────────────────────────────────────────────

#: Q1 任务定位：task.id 等于该值的管道。
SQL_TASK_PIPELINE = """
SELECT pipeline_id, tenant_id
FROM pipeline_state
WHERE tenant_id = :t AND field_key = 'task.id' AND value = :task_id
LIMIT 1
"""

#: Q2 子管道：lineage.parent_pipeline_id 等于该值的管道。
SQL_CHILDREN = """
SELECT pipeline_id, tenant_id
FROM pipeline_state
WHERE tenant_id = :t AND field_key = 'lineage.parent_pipeline_id' AND value = :parent
"""

#: Q3 管道标量键（单管道版；一批管道按此逐条并发——内核库读契约的 authorizer
#: 拒绝 json_each 虚拟表列读取（装载实测），IN 列表不能用 json_each(:ids) 展开，
#: 方案 §3.1 的「占位符按个数生成」在此不可行（SQL 须以常量声明），改等值点查）。
SQL_PIPELINE_FIELDS = """
SELECT pipeline_id, field_key, value, tenant_id
FROM pipeline_state
WHERE tenant_id = :t AND pipeline_id = :p
  AND field_key IN ('task.status', 'agent.id', 'run_status', 'task.created_at')
"""

# ── traces ──────────────────────────────────────────────────────────────────

#: Q4 本租户最早的一条轨迹（保留期判定的基准）。
SQL_EARLIEST_TRACE = """
SELECT tenant_id, created_at
FROM traces
WHERE tenant_id = :t
ORDER BY created_at ASC
LIMIT 1
"""

#: Q5 骨架：时间与分类所需的轻列。tool_input 行带本批调用数组整体（JSON 文本，
#: 工具名在 trajectory_core 解析——authorizer 拒绝 json_each，不能在 SQL 里展开）。
SQL_SKELETON = """
SELECT seq, plugin_id, created_at,
       CASE WHEN plugin_id = 'run_finalize' THEN json_extract(patch_data, '$.run_status') END AS run_status,
       CASE WHEN plugin_id = 'tool_input' THEN json_extract(patch_data, '$.schema_validated') END AS tool_calls,
       tenant_id
FROM traces
WHERE pipeline_id = :p AND tenant_id = :t AND seq >= :from_seq
ORDER BY seq
"""

#: Q6 末条 seq（只读索引）。
SQL_LAST_SEQ = """
SELECT seq, tenant_id
FROM traces
WHERE pipeline_id = :p AND tenant_id = :t
ORDER BY seq DESC
LIMIT 1
"""

#: Q7 一个管道的 llm_usage（token 合计）。
SQL_LLM_USAGE = """
SELECT seq, json_extract(patch_data, '$.llm_usage') AS llm_usage, tenant_id
FROM traces
WHERE pipeline_id = :p AND tenant_id = :t AND plugin_id = 'llm' AND seq >= :from_seq
ORDER BY seq
"""

#: Q9 窗口 post 摘要：自述、失败计数、停止原因、待办清单文本。
SQL_WINDOW_POSTS = """
SELECT seq,
       json_extract(patch_data, '$.core_type') AS core_type,
       json_extract(patch_data, '$."router.last_response_text"') AS narration,
       json_extract(patch_data, '$."router.tool_fail_streak"') AS tool_fail_streak,
       json_extract(patch_data, '$."router.llm_fail_streak"') AS llm_fail_streak,
       json_extract(patch_data, '$."router.stop_reason"') AS stop_reason,
       json_extract(patch_data, '$."context.todo_text"') AS todo_text,
       tenant_id
FROM traces
WHERE pipeline_id = :p AND tenant_id = :t AND plugin_id = 'post' AND seq >= :lo AND seq <= :hi
ORDER BY seq
"""

#: Q10 窗口工具调用：本批调用数组整体（JSON 文本；截断与 goal_title 在
#: trajectory_core 解析——authorizer 拒绝 json_each 行展开）。
SQL_WINDOW_CALLS = """
SELECT seq, json_extract(patch_data, '$._executed_tool_calls') AS calls, tenant_id
FROM traces
WHERE pipeline_id = :p AND tenant_id = :t AND plugin_id = 'tool_exec' AND seq >= :lo AND seq <= :hi
ORDER BY seq
"""

#: Q11 结果字节数（摘要定位符 items 数组整体）。
SQL_WINDOW_RESULT_CHARS = """
SELECT seq, json_extract(patch_data, '$._full_tool_results.items') AS items, tenant_id
FROM traces
WHERE pipeline_id = :p AND tenant_id = :t AND plugin_id = 'tool_exec' AND seq >= :lo AND seq <= :hi
ORDER BY seq
"""

#: Q12 格式化返回文本（content 数组整体）。
SQL_WINDOW_FORMATTED = """
SELECT seq, json_extract(patch_data, '$."tool.formatted_results"') AS contents, tenant_id
FROM traces
WHERE pipeline_id = :p AND tenant_id = :t AND plugin_id = 'post' AND seq >= :lo AND seq <= :hi
ORDER BY seq
"""

#: Q13 窗口 llm：usage 与上下文体量。
SQL_WINDOW_LLM = """
SELECT seq,
       json_extract(patch_data, '$.llm_usage') AS llm_usage,
       json_extract(patch_data, '$."track.messages_chars"') AS messages_chars,
       tenant_id
FROM traces
WHERE pipeline_id = :p AND tenant_id = :t AND plugin_id = 'llm' AND seq >= :lo AND seq <= :hi
ORDER BY seq
"""

#: 窗口之前最近的一版待办清单：窗口里第一处变更要与它比对。
SQL_TODO_PREV = """
SELECT seq, json_extract(patch_data, '$."context.todo_text"') AS todo_text, tenant_id
FROM traces
WHERE pipeline_id = :p AND tenant_id = :t AND seq = :prev_seq
"""


class ReadFailure(Exception):
    """库读调用没拿到行：reason 是 storage_unavailable（能力未注入）或 storage_error。"""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


async def _rows(db_read: DbRead | None, face: str, sql: str, params: dict[str, Any]) -> list[list[Any]]:
    """执行一条查询并取出信封里的行；拿不到行一律抛 ReadFailure，不回空。"""
    if db_read is None:
        raise ReadFailure(STORAGE_UNAVAILABLE, "库读能力未注入")
    try:
        envelope = await db_read(face, sql, params)
    except Exception as exc:
        raise ReadFailure(STORAGE_ERROR, f"库读调用抛错: {exc}") from exc
    if not isinstance(envelope, dict) or envelope.get("status") != _OK_STATUS:
        raise ReadFailure(STORAGE_ERROR, f"库读返回信封异常: {envelope!r}")
    body = envelope.get("body")
    rows = body.get("rows") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        raise ReadFailure(STORAGE_ERROR, "库读信封的 body 里没有 rows 列表")
    return rows


def _count(value: Any) -> int | None:
    """整数（bool 是 int 的子类，不算）。"""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _json_object(text: Any) -> dict[str, Any] | None:
    """JSON 文本解成对象；不是对象（含 None）返回 None。"""
    if not isinstance(text, str):
        return None
    value = json.loads(text)
    return value if isinstance(value, dict) else None


def _json_array(text: Any) -> list[Any]:
    """JSON 文本解成数组；不是数组（含 None）返回空。"""
    if not isinstance(text, str):
        return []
    value = json.loads(text)
    return value if isinstance(value, list) else []


def _tool_names(text: Any) -> tuple[str, ...]:
    """tool_input trace 的本批工具名（schema_validated 各项的 name）。"""
    return tuple(
        item["name"] for item in _json_array(text) if isinstance(item, dict) and isinstance(item.get("name"), str)
    )


def _call_argument(item: dict[str, Any]) -> tuple[str | None, int | None]:
    """调用入参的文本与原长：arguments 键（字符串形态）缺席时用 args 的 JSON 文本。"""
    arguments = item.get("arguments")
    if not isinstance(arguments, str):
        args = item.get("args")
        arguments = json.dumps(args, ensure_ascii=False) if isinstance(args, dict) else None
    return (arguments, len(arguments)) if arguments is not None else (None, None)


def _parse_calls(seq: int, text: Any, cap: int) -> list[core.ToolCallRow]:
    """一条 tool_exec trace 的本批调用数组 → 按数组顺序的调用行（arguments 截到 cap）。"""
    rows: list[core.ToolCallRow] = []
    for index, item in enumerate(_json_array(text)):
        if not isinstance(item, dict):
            continue
        arguments, arguments_chars = _call_argument(item)
        goal_title = item.get("args", {}).get("goal_title") if isinstance(item.get("args"), dict) else None
        rows.append(
            core.ToolCallRow(
                seq=seq,
                index=index,
                call_id=item.get("id") if isinstance(item.get("id"), str) else None,
                name=item.get("name") if isinstance(item.get("name"), str) else None,
                arguments=arguments[:cap] if arguments is not None else None,
                arguments_chars=arguments_chars,
                goal_title=goal_title if isinstance(goal_title, str) else None,
            )
        )
    return rows


async def fetch_task_pipeline(db_read: DbRead | None, tenant: str, task_id: str) -> str | None:
    """task.id 等于 task_id 的管道；本租户没有则 None。"""
    rows = await _rows(db_read, PIPELINE_STATE_FACE, SQL_TASK_PIPELINE, {"t": tenant, "task_id": task_id})
    return str(rows[0][0]) if rows else None


async def fetch_children(db_read: DbRead | None, tenant: str, parent: str) -> list[str]:
    """lineage.parent_pipeline_id 等于 parent 的管道。"""
    rows = await _rows(db_read, PIPELINE_STATE_FACE, SQL_CHILDREN, {"t": tenant, "parent": parent})
    return [str(row[0]) for row in rows]


async def fetch_pipeline_fields(
    db_read: DbRead | None, tenant: str, pipeline_ids: Iterable[str]
) -> dict[str, dict[str, str]]:
    """这些管道的标量键：{pipeline_id: {field_key: value}}；没有键的管道不出现在结果里。

    每管道一条等值点查并发（作者器拒绝 json_each，IN 列表不能用 json_each(:ids)
    展开；SQL 须以常量声明，占位符按个数生成的形态也不可行）。
    """
    batch = [
        _rows(db_read, PIPELINE_STATE_FACE, SQL_PIPELINE_FIELDS, {"t": tenant, "p": pipeline_id})
        for pipeline_id in dict.fromkeys(pipeline_ids)
    ]
    fields: dict[str, dict[str, str]] = {}
    for rows in await asyncio.gather(*batch):
        for pipeline_id, field_key, value, _tenant_id in rows:
            fields.setdefault(str(pipeline_id), {})[str(field_key)] = str(value)
    return fields


async def fetch_earliest_trace_ms(db_read: DbRead | None, tenant: str) -> int | None:
    """本租户最早一条轨迹的时刻；没有任何轨迹则 None。"""
    rows = await _rows(db_read, TRACES_FACE, SQL_EARLIEST_TRACE, {"t": tenant})
    return core.parse_created_at(str(rows[0][1])) if rows else None


async def fetch_skeleton(db_read: DbRead | None, tenant: str, pipeline_id: str, from_seq: int) -> list[core.Trace]:
    """一个管道 seq >= from_seq 的骨架，按 seq 升序。"""
    rows = await _rows(db_read, TRACES_FACE, SQL_SKELETON, {"p": pipeline_id, "t": tenant, "from_seq": from_seq})
    return [
        core.Trace(
            seq=int(row[0]),
            plugin_id=str(row[1]),
            at_ms=core.parse_created_at(str(row[2])),
            run_status=row[3],
            tool_names=_tool_names(row[4]),
        )
        for row in rows
    ]


async def fetch_last_seq(db_read: DbRead | None, tenant: str, pipeline_id: str) -> int | None:
    """一个管道末条 trace 的 seq；没有轨迹则 None。只读索引，不碰表行。"""
    rows = await _rows(db_read, TRACES_FACE, SQL_LAST_SEQ, {"p": pipeline_id, "t": tenant})
    return int(rows[0][0]) if rows else None


async def fetch_llm_usage(db_read: DbRead | None, tenant: str, pipeline_id: str, from_seq: int) -> dict[str, int]:
    """一个管道 seq >= from_seq 的 llm 调用的 token 合计。"""
    rows = await _rows(db_read, TRACES_FACE, SQL_LLM_USAGE, {"p": pipeline_id, "t": tenant, "from_seq": from_seq})
    totals: dict[str, int] = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}
    for row in rows:
        for key, value in core.usage_totals(_json_object(row[1])).items():
            totals[key] += value
    return totals


def _parse_chars(text: Any) -> dict[int, int | None]:
    """结果摘要定位符 items 数组 → {下标: chars}。"""
    items = _json_array(text)
    return {index: _count(item.get("chars")) for index, item in enumerate(items) if isinstance(item, dict)}


def _parse_formatted(text: Any, cap: int) -> dict[int, core.FormattedText]:
    """格式化返回文本数组 → {下标: (截断文本, 原长)}。"""
    parsed: dict[int, core.FormattedText] = {}
    for index, item in enumerate(_json_array(text)):
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if content is not None and not isinstance(content, str):
            continue
        parsed[index] = core.FormattedText(
            content=content[:cap] if content is not None else None,
            content_chars=len(content) if content is not None else None,
        )
    return parsed


def _group_posts(rows: Sequence[Sequence[Any]]) -> tuple[dict[int, core.PostRow], list[tuple[int, str]]]:
    posts: dict[int, core.PostRow] = {}
    todo: list[tuple[int, str]] = []
    for row in rows:
        seq = int(row[0])
        posts[seq] = core.PostRow(
            seq=seq,
            core_type=row[1],
            narration=row[2],
            tool_fail_streak=row[3],
            llm_fail_streak=_json_object(row[4]),
            stop_reason=row[5],
        )
        if row[6] is not None:
            todo.append((seq, str(row[6])))
    return posts, todo


def _group_llm(rows: Sequence[Sequence[Any]]) -> dict[int, core.LlmRow]:
    return {
        int(row[0]): core.LlmRow(seq=int(row[0]), usage=_json_object(row[1]), messages_chars=_count(row[2]))
        for row in rows
    }


async def fetch_round_window(
    db_read: DbRead | None,
    tenant: str,
    pipeline_id: str,
    lo: int,
    hi: int,
    caps: tuple[int, int],
) -> core.RoundWindowRows:
    """取 [lo, hi] 窗口里的轮内容：post 摘要、工具调用、结果字节数、返回文本、llm。

    caps 是 (arguments, formatted) 的截断上限（数组在 SQL 里整键取回，截断在这里做）。
    todo 前面带窗口首条带键 trace 的紧邻前驱（带键才配对，不回溯）。
    """
    window = {"p": pipeline_id, "lo": lo, "hi": hi}
    tenant_window = {"t": tenant, **window}
    posts_rows, calls_rows, chars_rows, formatted_rows, llm_rows = await asyncio.gather(
        _rows(db_read, TRACES_FACE, SQL_WINDOW_POSTS, tenant_window),
        _rows(db_read, TRACES_FACE, SQL_WINDOW_CALLS, tenant_window),
        _rows(db_read, TRACES_FACE, SQL_WINDOW_RESULT_CHARS, tenant_window),
        _rows(db_read, TRACES_FACE, SQL_WINDOW_FORMATTED, tenant_window),
        _rows(db_read, TRACES_FACE, SQL_WINDOW_LLM, tenant_window),
    )
    posts, todo = _group_posts(posts_rows)
    if todo and todo[0][0] > 0:
        # 窗口首条带清单文本的 trace 的紧邻前驱：前一条也带键才与它配对（相邻配对，不回溯到更早的版本）。
        prev_rows = await _rows(
            db_read, TRACES_FACE, SQL_TODO_PREV, {"p": pipeline_id, "t": tenant, "prev_seq": todo[0][0] - 1}
        )
        if prev_rows and prev_rows[0][1] is not None:
            todo.insert(0, (int(prev_rows[0][0]), str(prev_rows[0][1])))
    calls: dict[int, list[core.ToolCallRow]] = {}
    for row in calls_rows:
        parsed_calls = _parse_calls(int(row[0]), row[1], caps[0])
        if parsed_calls:
            calls[int(row[0])] = parsed_calls
    chars: dict[int, dict[int, int | None]] = {}
    for row in chars_rows:
        parsed_chars = _parse_chars(row[1])
        if parsed_chars:
            chars[int(row[0])] = parsed_chars
    formatted: dict[int, dict[int, core.FormattedText]] = {}
    for row in formatted_rows:
        parsed_formatted = _parse_formatted(row[1], caps[1])
        if parsed_formatted:
            formatted[int(row[0])] = parsed_formatted
    return core.RoundWindowRows(
        posts=posts,
        calls=calls,
        result_chars=chars,
        formatted=formatted,
        llm=_group_llm(llm_rows),
        todo=todo,
    )


__all__ = [
    "PIPELINE_STATE_FACE",
    "ReadFailure",
    "STORAGE_ERROR",
    "STORAGE_UNAVAILABLE",
    "TRACES_FACE",
    "fetch_children",
    "fetch_earliest_trace_ms",
    "fetch_last_seq",
    "fetch_llm_usage",
    "fetch_pipeline_fields",
    "fetch_round_window",
    "fetch_skeleton",
    "fetch_task_pipeline",
]
