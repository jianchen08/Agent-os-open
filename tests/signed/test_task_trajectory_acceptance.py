# @feature: FP-0.2.可观测性 任务轨迹时间线·批1 M1 轨迹读面 | @vision: V1 可进化
"""任务轨迹时间线 批 1（M1 轨迹读面）签发验收测试——起草稿，未复检、未签发。

需求来源：docs/project/任务轨迹时间线/需求结构化.md §四 的 AC-TR-01 到 AC-TR-16
（含 Amd-1 增补判据）、AC-TR-18 到 AC-TR-21（Amd-2，调度方 2026-11-25 裁定回写）与 §六 的边界场景。
AC-TR-17 是核验项（G2 校验、scratch 实例装载），不产单元测试。前置契约：同目录 方案.md §三（三个端点）、
§四（数据模型）、§8.1（函数签名），以及 docs/decisions/2026-10-15-kernel-db-read-contract.md（库读契约）。

被测面：trajectory_service 的三个用例函数（overview、rounds、round_detail）、
trajectory_core 的纯函数与四个闭集、trajectory_queries 的 SQL 常量。不经过 HTTP 层与
插件装载。SQL 落在按内核 DDL 建的临时 SQLite 库上真跑（方案 §7.1 签发验收行）。

状态（2026-11-26，Amd-3）：批 1 实现由并行线在途实现（已有在途提交）；本件对实现只读，
新用例在实现在途状态上是红就红——红用例清单是它要对齐的规格，不迁就实现改期望，
不为变绿写桩实现，也不加 skip。

契约约定。G-1 到 G-13 起草时是临时约定，调度方 2026-11-25 裁定全部追认为契约（R-7）；
条款全文在方案里，每条末尾注明章节：
  G-1  db_read 的调用约定：替身同时接受 db_read(face, sql, params) 与
       db_read.call("query", {face, sql, params, _authorization}) 两种仓内既有形态，
       返回契约信封。（方案 §3.1）
  G-2  用例函数的错误返回形态：适配器接受「返回带 error 的字典」与「抛出带状态码和 reason 的异常」
       两种；其余异常原样上抛。（方案 §3.5）
  G-3  入参类型：tenant=None 表示请求头缺失；cursor、before_seq、limit 传 None 表示该
       参数缺省；limit、before_seq 接受整数与数字字符串，"abc"、2.5 一类算「不是整数」。（方案 §3.1）
  G-4  AC-TR-08 的 SQL 常量发现方式见 _SQLS 定义处的说明：按内容发现，完整语句逐条查执行
       计划，片段常量须是某个完整语句的一部分。（方案 §3.6）
  G-5  AC-TR-08 的判读：USING COVERING INDEX 算走索引；全表扫描按表名与别名一起判。（方案 §3.6）
  G-6  AC-TR-09 的三种片段允许别名限定与空白（方案 §3.6 的 Q10 到 Q12 写作
       json_each(t.patch_data, ...)）。（方案 §3.6）
  G-7  AC-TR-10 页内顺序按集合比较：页内记录的排列顺序不属于契约，不断言数组的原始顺序。（方案 §3.3）
  G-8  AC-TR-12 的 fake clock：§8.1 的签名没有时钟形参，测试整体拨快 time.time 与
       datetime.datetime 后再调一次。（方案 §3.2）
  G-9  AC-TR-16「只命中该模块 1 行」读作 git grep -c 的输出只有一行且指向
       trajectory_core.py，不断言模块内的命中行数；范围限插件目录下的非测试 Python 文件
       （裁定 R-2）。（方案 §八 批 1）
  G-10 AC-TR-01 的 pipelines 数组顺序不属于契约，按 pipeline_id 映射比较。（方案 §3.2）
  G-11 coverage 不是 partial 时 unavailable_before_ms 为 null。（方案 §3.2）
  G-12 时长为负的区间「记 0」读作 end_ms 减 start_ms 等于 0。（方案 §4.2）
  G-13 末尾的进行中区间与未收尾空闲区间没有收口 trace，其 seq 不属于契约，不断言。（方案 §4.2）

Amd-3（2026-11-26，调度方裁定 R-9 到 R-22 回写，签发测试同刀补齐）：
  - Amd-2 的四格留白全部落定并改为断言：llm_fail_streak 当且仅当 count 是 >=1 的整数（R-9）；
    dispatch 键恒在、入参没有 goal_title 时为 null（R-10）；连续 prepare 的第一条与带 post 的
    无产出轮的 kind 都是 round（R-11，方案 §4.2 为唯一真值）；存储故障在检查顺序里的位置（R-12）。
  - round_seq 的合法形态由「正整数」更正为「非负整数」（0 合法，R-20；数字串口径 R-14），
    用例名随口径由「不是正整数」改名。
  - 新增 AC-TR-22 到 AC-TR-26 的用例与状态机转移穷举用例（SM 对照表在需求结构化 §四 M1 末尾；
    GAP-1 到 GAP-4 只列不裁，不在签发面）。
  - 单源断言改文件系统统计（R-19②）；批 4 的对账与装机面不在本件（方案 §八）。

可渲染约定：测试名含需求 ID 与场景；四段式；失败报告人类化；断言到契约粒度；
每组夹具至少两组有区分度输入。时间一律直接构造时间戳，不取当前时间，不做真实等待。
"""

from __future__ import annotations

import ast
import asyncio
import datetime as _datetime_module
import importlib
import inspect
import itertools
import json
import math
import re
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from functools import partial
from pathlib import Path
from typing import Any

import pytest


def _locate_repo_root() -> Path:
    """向上逐级探测含 pyproject.toml 的目录作为仓根，找不到即显式失败。"""
    for directory in Path(__file__).resolve().parents:
        if (directory / "pyproject.toml").is_file():
            return directory
    raise RuntimeError("未找到 pyproject.toml——本件应位于仓内 tests/signed/，移出仓外属落位契约破坏。")


_REPO_ROOT = _locate_repo_root()
_PLUGIN_DIR = _REPO_ROOT / "plugins" / "shared" / "task_trajectory"
_CORE_PATH = _PLUGIN_DIR / "trajectory_core.py"
_QUERIES_PATH = _PLUGIN_DIR / "trajectory_queries.py"
_SERVICE_PATH = _PLUGIN_DIR / "trajectory_service.py"
_SERVER_PATH = _PLUGIN_DIR / "server.py"
_SCHEMA_RS = _REPO_ROOT / "kernel" / "crates" / "engine" / "src" / "store" / "schema.rs"

# 插件包内是平铺 import（AGENTS.md 插件布局），按仓内先例把插件目录加入 sys.path
# （tests/_tasks_path.py 同法）。实现未落盘时下面三句导入失败，属起草时的预期状态。
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))
core = importlib.import_module("trajectory_core")
queries = importlib.import_module("trajectory_queries")
service = importlib.import_module("trajectory_service")

_TENANT = "default"
_OTHER_TENANT = "tenant-b"
_TASK = "a47f495ca964"
_ROOT = "a47f495ca964"
_T0 = 1_760_000_000_000
_DAY = 86_400_000
_EARLIEST = _T0 - 10 * _DAY
_FRACTION_DIGITS = (3, 6, 9)
_PIPELINE_KEYS = {"pipeline_id", "depth", "parent_pipeline_id", "agent_id", "task_status", "run_status", "has_traces"}
_TOOLS_OUTCOME_KEYS = {"status", "success", "is_error"}
_SUMMARY_KEYS = ("llm_ms", "tool_ms", "human_wait_ms", "framework_ms", "idle_ms", "active_ms", "llm_tool_share", "gap_to_target_pp")
# 轮记录 timing 的七个键（方案 §4.3）：该轮没有这一段时值为 null，有这一段而时长为 0 时值为 0。
_TIMING_KEYS = ("prepare_ms", "llm_ms", "post_ms", "tool_input_ms", "tool_exec_ms", "human_wait_ms", "result_post_ms")
_CATEGORY_FIELD = (("llm_call", "llm_ms"), ("tool_exec", "tool_ms"), ("human_wait", "human_wait_ms"), ("framework", "framework_ms"), ("idle", "idle_ms"))


# ── 失败报告 ────────────────────────────────────────────────────────────────


def _describe(requirement_id: str, scenario: str, expected: object, actual: object, location: str) -> str:
    """失败报告人类化：需求 ID、场景、期望、实际、断言位置。不吞异常，不替代断言。"""
    return f"[{requirement_id}] 场景: {scenario}\n  期望: {expected!r}\n  实际: {actual!r}\n  断言位置: {location}"


def _brief(reply: _Reply) -> str:
    """响应的可读摘要：状态码、错误原因、顶层键（不展开区间与轮记录本体）。"""
    error = reply.body.get("error")
    detail = f" error={error!r}" if isinstance(error, dict) else ""
    return f"HTTP {reply.status}{detail} keys={sorted(reply.body)}"


# ── 时间与 trace 素材 ──────────────────────────────────────────────────────


def _ts(ms: int, digits: int = 9) -> str:
    """epoch 毫秒转 traces.created_at 的形态；digits 取 3、6、9（D1 §六：三种小数位都要能解析）。"""
    sec, milli = divmod(ms, 1000)
    stamp = datetime.fromtimestamp(sec, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{stamp}.{milli:03d}{'0' * (digits - 3)}+00:00"


_Step = tuple[str, dict[str, Any], int]
_Trace = tuple[int, str, int]
_Usage = dict[str, Any]

_USAGE: _Usage = {"input_tokens": 1200, "output_tokens": 34, "cached_tokens": 800, "provider": "p", "total_tokens": 1234, "model": "m-a"}
_USAGE_B: _Usage = {**_USAGE, "model": "m-b"}


def _run_init() -> dict[str, Any]:
    return {"run_started_at": _ts(_T0, 6)}


def _finalize(status: str = "completed") -> dict[str, Any]:
    return {"run_status": status}


def _prepare() -> dict[str, Any]:
    return {"tool_schemas": [], "track.messages_chars": 100}


def _call(call_id: str, name: str, arguments: str = '{"command":"ls"}') -> dict[str, Any]:
    return {"id": call_id, "name": name, "args": json.loads(arguments), "arguments": arguments}


def _llm(usage: _Usage | None = _USAGE) -> dict[str, Any]:
    """llm 步的变更键。usage 传 None 表示这一轮没有留下 llm_usage。"""
    return {} if usage is None else {"llm_usage": dict(usage), "track.messages_chars": 200}


def _tool_round(
    *,
    calls: list[dict[str, Any]],
    input_patch: dict[str, Any] | None = None,
    narration: str | None = "先看目录再改文件",
    usage: _Usage | None = _USAGE,
    formatted: list[str] | None = None,
    result_chars: list[int] | None = None,
    gaps: tuple[int, ...] = (1, 1, 1, 1, 1, 1),
    first_post_patch: dict[str, Any] | None = None,
    second_post_patch: dict[str, Any] | None = None,
) -> list[_Step]:
    """一轮带工具调用的六条 trace：prepare、llm、post、tool_input、tool_exec、post。

    键的形态取自只读快照：第一条 post 带 core_type=tool_execute 与自述；tool_input 带本批调用
    schema_validated；tool_exec 带 _executed_tool_calls 与结果摘要；第二条 post 带
    core_type=llm_call 与 tool.formatted_results。gaps 依次是六条各自与前一条 trace 的间隔。
    input_patch 传字典时整体替换 tool_input 的变更键（用于「没有 schema_validated」的夹具）；
    first_post_patch、second_post_patch 传字典时并入两条 post 的变更键（用于带轮标记键的夹具）。
    """
    first_post: dict[str, Any] = {"core_type": "tool_execute", **(first_post_patch or {})}
    if narration is not None:
        first_post["router.last_response_text"] = narration
    tool_input = input_patch if input_patch is not None else {
        "schema_validated": [{"id": c["id"], "name": c["name"], "args": c["args"], "arguments": c["arguments"]} for c in calls]
    }
    executed: dict[str, Any] = {"_executed_tool_calls": calls}
    if result_chars is not None:
        items = [{"chars": chars, "tool_name": calls[i]["name"]} for i, chars in enumerate(result_chars)]
        executed["_full_tool_results"] = {"count": len(items), "items": items}
    second_post: dict[str, Any] = {"core_type": "llm_call", **(second_post_patch or {})}
    if formatted is not None:
        second_post["tool.formatted_results"] = [{"content": content} for content in formatted]
    return [
        ("prepare", _prepare(), gaps[0]),
        ("llm", _llm(usage), gaps[1]),
        ("post", first_post, gaps[2]),
        ("tool_input", tool_input, gaps[3]),
        ("tool_exec", executed, gaps[4]),
        ("post", second_post, gaps[5]),
    ]


def _llm_round(*, gaps: tuple[int, ...] = (1, 1, 1), usage: _Usage | None = _USAGE) -> list[_Step]:
    """一轮不带工具调用的三条 trace：prepare、llm、post。"""
    return [("prepare", _prepare(), gaps[0]), ("llm", _llm(usage), gaps[1]), ("post", {"core_type": "llm_call"}, gaps[2])]


def _history_steps(count: int) -> list[_Step]:
    """一段完整 run，内含 count 轮不带工具调用的轮次。"""
    steps: list[_Step] = [("run_init", _run_init(), 0)]
    for _ in range(count):
        steps += _llm_round(gaps=(3, 5, 2))
    steps.append(("run_finalize", _finalize(), 1))
    return steps


_BASH = _call("call_a", "bash")
_READ = _call("call_b", "file_read", '{"path":"a.py"}')
_HUMAN = _call("call_h", "human_interaction", '{"message":"确认？"}')


# ── 临时库：按内核 DDL 建 traces 与 pipeline_state ─────────────────────────


def _kernel_ddl(const: str) -> str:
    """取内核建表语句原文（方案 §7.1：建表语句取自 kernel/crates/engine/src/store/schema.rs）。"""
    text = _SCHEMA_RS.read_text(encoding="utf-8")
    found = re.search(r"\bconst\s+" + const + r"\s*:\s*&str\s*=\s*\"(.*?)\"\s*;", text, re.S)
    assert found, _describe("夹具", "取内核建表语句", f"schema.rs 里有 const {const}: &str", "未找到", _SCHEMA_RS.name)
    return found.group(1).replace('\\"', '"')


class _KernelDb:
    """测试自有的内存 SQLite 库。读面不写库，所以只建 traces 与 pipeline_state 两张表。"""

    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(_kernel_ddl("TRACES_DDL") + _kernel_ddl("PIPELINE_STATE_DDL"))
        self._next_seq: Counter[str] = Counter()

    def pipeline(
        self,
        pipeline_id: str,
        *,
        task_id: str | None = None,
        parent: str | None = None,
        agent_id: str = "agent/main",
        task_status: str = "completed",
        run_status: str = "completed",
        created_at_ms: int | None = None,
        tenant: str = _TENANT,
    ) -> None:
        """写一个管道的标量键。task_id、parent、created_at_ms 传 None 即不落这个键。"""
        scalars: list[tuple[str, str]] = [("agent.id", agent_id), ("task.status", task_status), ("run_status", run_status)]
        if task_id is not None:
            scalars.append(("task.id", task_id))
        if parent is not None:
            scalars.append(("lineage.parent_pipeline_id", parent))
        if created_at_ms is not None:
            scalars.append(("task.created_at", _ts(created_at_ms, 6)))
        self.conn.executemany(
            "INSERT INTO pipeline_state(pipeline_id, field_key, value, value_kind, tenant_id, updated_at) VALUES(?,?,?,?,?,?)",
            [(pipeline_id, key, value, "str", tenant, _ts(_T0, 3)) for key, value in scalars],
        )

    def traces(self, pipeline_id: str, steps: list[_Step], *, scale: int = 1, base: int = _T0, tenant: str = _TENANT) -> list[_Trace]:
        """按 steps 顺序落 trace，返回 [(seq, plugin_id, 时刻毫秒)]。

        每条的时刻 = 前一条的时刻 + 间隔 × scale（第一条相对 base）；小数位按 seq 轮换取 3、6、9 位。
        """
        laid: list[_Trace] = []
        moment = base
        for plugin_id, patch, gap in steps:
            moment += gap * scale
            seq = self._next_seq[pipeline_id]
            self._next_seq[pipeline_id] += 1
            self.conn.execute(
                "INSERT INTO traces(trace_id, pipeline_id, seq, plugin_id, patch_type, patch_data, tenant_id, created_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (f"t_{pipeline_id}_{seq}", pipeline_id, seq, plugin_id, "set", json.dumps(patch, ensure_ascii=False), tenant, _ts(moment, _FRACTION_DIGITS[seq % 3])),
            )
            laid.append((seq, plugin_id, moment))
        return laid

    def set_run_status(self, pipeline_id: str, run_status: str, *, tenant: str = _TENANT) -> None:
        self.conn.execute(
            "UPDATE pipeline_state SET value = ? WHERE pipeline_id = ? AND field_key = 'run_status' AND tenant_id = ?",
            (run_status, pipeline_id, tenant),
        )

    def fingerprint(self) -> str:
        """全库内容的指纹，用于断言读面不写库。"""
        state = self.conn.execute("SELECT * FROM pipeline_state ORDER BY pipeline_id, field_key, tenant_id").fetchall()
        traces = self.conn.execute("SELECT * FROM traces ORDER BY pipeline_id, tenant_id, seq").fetchall()
        return json.dumps([state, traces], ensure_ascii=False, sort_keys=True)


def _seqs_of(laid: list[_Trace], plugin_id: str) -> list[int]:
    """落库结果里某一类 trace 的 seq，按落库顺序。"""
    return [seq for seq, kind, _moment in laid if kind == plugin_id]


# ── db_read 替身（G-1）────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Call:
    face: str
    sql: str


class _DbRead:
    """db-read 库读能力的替身：真 SQL 落测试自有的临时库，信封与收窄按契约。

    调用方可见面与内核契约一致：成功回 {status: 200, body: {columns, rows}}；tenant 档面按
    「SELECT * FROM (<sql>) AS _scoped WHERE tenant_id = :__tenant__」收窄，__tenant__ 是契约保留名，
    调用方自带即 422。calls 记录每一次调用（观测接口）；problems 记录库里抛出的错误原文，
    只用于失败报告。
    """

    def __init__(self, db: _KernelDb, *, tenant: str = _TENANT, fail: Exception | None = None, envelope: dict[str, Any] | None = None) -> None:
        self._db = db
        self._tenant = tenant
        self._fail = fail
        self._envelope = envelope
        self.calls: list[_Call] = []
        self.problems: list[str] = []

    async def __call__(self, face: str, sql: str | None = None, params: dict[str, Any] | None = None, authorization: str = "") -> dict[str, Any]:
        return await self.call("query", {"face": face, "sql": sql, "params": params, "_authorization": authorization})

    async def call(self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        del timeout
        assert method == "query", f"db_read 替身只认 query 方法，收到 {method!r}（G-1）"
        assert params is not None, "发给库读能力的调用缺 params（G-1）"
        assert isinstance(params.get("sql"), str), "发给库读能力的调用缺 sql（G-1）"
        assert params["sql"].strip(), "发给库读能力的 sql 是空白（G-1）"
        self.calls.append(_Call(str(params.get("face", "")), params["sql"]))
        if self._fail is not None:
            raise self._fail
        if self._envelope is not None:
            return self._envelope
        binds = dict(params.get("params") or {})
        if "__tenant__" in binds:
            return {"status": 422, "error": {"code": "DB_READ_PARAM_RESERVED", "message": "__tenant__ 为契约保留名"}}
        if params.get("face") not in ("traces", "pipeline_state"):
            return {"status": 404, "error": {"code": "DB_READ_FACE_UNKNOWN", "message": f"面未注册: {params.get('face')!r}"}}
        sql = f"SELECT * FROM ({params['sql'].strip()}) AS _scoped WHERE tenant_id = :__tenant__"
        binds["__tenant__"] = self._tenant
        try:
            cursor = self._db.conn.execute(sql, binds)
        except sqlite3.Error as exc:
            self.problems.append(f"{type(exc).__name__}: {exc} | SQL: {params['sql']}")
            raise
        columns = [column[0] for column in cursor.description]
        return {"status": 200, "body": {"columns": columns, "rows": [list(row) for row in cursor.fetchall()]}}


# ── 调用用例函数的适配器（G-2）────────────────────────────────────────────


@dataclass(frozen=True)
class _Reply:
    """用例函数一次调用的观测值：status 是它映射到的 HTTP 状态码，body 是响应体。"""

    status: int
    body: dict[str, Any]

    @property
    def reason(self) -> Any:
        error = self.body.get("error")
        return error.get("reason") if isinstance(error, dict) else None


def _contract_error_of(exc: BaseException) -> _Reply | None:
    """异常带状态码与 reason 即视为契约错误响应；其余异常返回 None，由调用方原样上抛。"""
    status = next((getattr(exc, name) for name in ("status", "status_code", "http_status") if isinstance(getattr(exc, name, None), int)), None)
    reason = getattr(exc, "reason", None)
    if status is None or not isinstance(reason, str):
        return None
    return _Reply(status, {"error": {"code": str(status), "reason": reason, "message": str(exc)}})


def _run(coro_fn: Any, *args: Any) -> _Reply:
    """调一个异步用例函数，把它的结果归一成 _Reply。"""
    try:
        payload = asyncio.run(coro_fn(*args))
    except Exception as exc:  # noqa: BLE001 —— 契约错误异常在这里转成观测值，见 _contract_error_of
        contract_error = _contract_error_of(exc)
        if contract_error is not None:
            return contract_error
        raise
    assert isinstance(payload, dict), _describe("契约", "用例函数的返回值", "dict", type(payload).__name__, getattr(coro_fn, "__name__", "用例函数"))
    error = payload.get("error")
    if isinstance(error, dict):
        return _Reply(int(error["code"]), payload)
    return _Reply(200, payload)


def _overview(stub: Any, *, task_id: Any = _TASK, cursor: Any = None, tenant: Any = _TENANT) -> _Reply:
    return _run(service.overview, stub, tenant, task_id, cursor)


def _rounds(stub: Any, *, pipeline_id: str = _ROOT, before_seq: Any = None, limit: Any = 100, task_id: Any = _TASK, tenant: Any = _TENANT) -> _Reply:
    return _run(service.rounds, stub, tenant, task_id, pipeline_id, before_seq, limit)


def _detail(stub: Any, round_seq: Any, *, pipeline_id: str = _ROOT, task_id: Any = _TASK, tenant: Any = _TENANT) -> _Reply:
    return _run(service.round_detail, stub, tenant, task_id, pipeline_id, round_seq)


# 三个端点各自不带可选参数的一次调用，供「每个端点都要满足」的判据参数化。
_ENDPOINTS = {"overview": partial(_overview), "rounds": partial(_rounds), "round_detail": partial(_detail, round_seq=1)}
_INPUT_ENDPOINTS = {"overview": _overview, "rounds": _rounds}


def _ok(reply: _Reply, requirement_id: str, scenario: str, stub: _DbRead | None = None) -> dict[str, Any]:
    """断言是 200 并返回响应体；不是 200 时带上库读替身记录的报错原文，便于定位。"""
    hint = f"；库读替身记录的报错: {stub.problems[-3:]}" if stub is not None and stub.problems else ""
    assert reply.status == 200, _describe(requirement_id, scenario, "HTTP 200", _brief(reply) + hint, "用例函数映射到的状态码")
    return reply.body


def _assert_error(reply: _Reply, status: int, reason: str, requirement_id: str, scenario: str) -> None:
    assert reply.status == status, _describe(requirement_id, scenario, f"HTTP {status}", _brief(reply), "用例函数映射到的状态码")
    assert reply.reason == reason, _describe(requirement_id, scenario, reason, reply.reason, "error.reason")


# ── 区间与汇总的断言辅助 ──────────────────────────────────────────────────


def _by_seq(intervals: list[list[Any]]) -> dict[int, list[Any]]:
    """区间按收口 seq 索引。区间形状是 [seq, category, start_ms, end_ms, sub, flags]。"""
    return {interval[0]: interval for interval in intervals}


def _category_totals(intervals: list[list[Any]]) -> dict[str, int]:
    """按类别对有结束时刻的区间求和（方案 §4.4 的口径），用作汇总的独立期望值。"""
    totals: Counter[str] = Counter()
    for _seq, category, start_ms, end_ms, _sub, _flags in intervals:
        if end_ms is not None:
            totals[category] += end_ms - start_ms
    return dict(totals)


def _assert_summary(scope: dict[str, Any], intervals: list[list[Any]], requirement_id: str, scenario: str) -> None:
    """汇总字段等于各类别有结束时刻区间之和；active 等于三类之和（方案 §4.4）。"""
    totals = _category_totals(intervals)
    for category, field in _CATEGORY_FIELD:
        assert scope[field] == totals.get(category, 0), _describe(requirement_id, scenario, {field: totals.get(category, 0)}, {field: scope.get(field)}, f"summary 的 {field}")
    assert scope["active_ms"] == scope["llm_ms"] + scope["tool_ms"] + scope["framework_ms"], _describe(requirement_id, scenario, "active_ms = llm_ms + tool_ms + framework_ms", scope, "summary 的 active_ms")


def _assert_values(got: dict[str, Any], expected: dict[str, Any], requirement_id: str, scenario: str, location: str) -> None:
    """逐键比较期望值；浮点用 math.isclose(rel_tol=1e-9)（AC-TR-06 的比较口径）。"""
    for key, want in expected.items():
        have = got[key]
        matches = have is None if want is None else isinstance(have, (int, float)) and math.isclose(have, want, rel_tol=1e-9) if isinstance(want, float) else have == want
        assert matches, _describe(requirement_id, scenario, {key: want}, {key: have}, f"{location} 的 {key}")


def _key_names(value: Any) -> set[str]:
    """递归收集响应 JSON 里全部层级的键名。"""
    names: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            names.add(key)
            names |= _key_names(item)
    elif isinstance(value, list):
        for item in value:
            names |= _key_names(item)
    return names


def _records(body: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """rounds 响应里的轮记录，按 round_seq 索引。"""
    return {record["round_seq"]: record for record in body["rounds"]}


def _shift_clock(monkeypatch: pytest.MonkeyPatch, ms: int) -> None:
    """把两个标准时钟源整体拨快 ms 毫秒（G-8）：time.time 与 datetime 模块的 datetime 类。"""

    class _ShiftedDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
            return super().now(tz) + timedelta(milliseconds=ms)

    real_now = time.time
    monkeypatch.setattr(time, "time", lambda: real_now() + ms / 1000)
    monkeypatch.setattr(_datetime_module, "datetime", _ShiftedDatetime)
    # fake clock 生效自检：拨快后的时钟确实走在真实时刻之前。
    shifted_now = _datetime_module.datetime.now(UTC)
    real_moment = datetime.fromtimestamp(real_now(), UTC)
    assert shifted_now - real_moment >= timedelta(milliseconds=ms - 1000), _describe("夹具", "fake clock 生效自检", f"时钟拨快 {ms} 毫秒", shifted_now - real_moment, "_shift_clock")


# ══ AC-TR-01 范围解析 ════════════════════════════════════════════════════════


def _chain(count: int) -> list[tuple[str, str | None]]:
    """深度 count 的血缘链：p0 是任务管道，p(i) 的父是 p(i-1)。"""
    return [(f"p{i}", None if i == 0 else f"p{i - 1}") for i in range(count)]


def _lineage_expectation(chain: list[tuple[str, str | None]], *, without_traces: tuple[str, ...] = (), depth_limit: int | None = None) -> dict[str, tuple[Any, ...]]:
    """按血缘链算每个管道的期望：(depth, parent, has_traces, agent_id, task_status, run_status)。"""
    depth: dict[str, int] = {}
    for pipeline_id, parent in chain:
        depth[pipeline_id] = 0 if parent is None else depth[parent] + 1
    return {
        pipeline_id: (depth[pipeline_id], parent, pipeline_id not in without_traces, f"agent/{pipeline_id}", "running", "suspended")
        for pipeline_id, parent in chain
        if depth_limit is None or depth[pipeline_id] <= depth_limit
    }


def _pipeline_view(item: dict[str, Any]) -> tuple[Any, ...]:
    return (item["pipeline_id"], item["depth"], item["parent_pipeline_id"], item["has_traces"], item["agent_id"], item["task_status"], item["run_status"])


_FOUR_LEVEL = [("root", None), ("a", "root"), ("a2", "root"), ("b", "a"), ("c", "b")]
_ONE_RUN: list[_Step] = [("run_init", _run_init(), 0), ("llm", _llm(), 5), ("run_finalize", _finalize(), 5)]


class TestACTR01范围解析:
    """AC-TR-01：overview.pipelines 等于任务管道加全部后代；每项七个字段；超过深度 8 层截断。"""

    @pytest.mark.parametrize(
        ("scenario", "chain", "silent", "expected", "truncated"),
        [
            pytest.param("四层血缘 root→a→b→c，a 另有兄弟 a2", _FOUR_LEVEL, ("a2",), _lineage_expectation(_FOUR_LEVEL, without_traces=("a2",)), False, id="四层血缘"),
            pytest.param("深度 9 的链", _chain(10), (), _lineage_expectation(_chain(10), depth_limit=8), True, id="深度九的链"),
        ],
    )
    def test_AC_TR_01_四层血缘与超深截断(self, scenario: str, chain: list[tuple[str, str | None]], silent: tuple[str, ...], expected: dict[str, tuple[Any, ...]], truncated: bool) -> None:
        # --- 输入数据 ---
        db = _KernelDb()
        for pipeline_id, parent in chain:
            db.pipeline(pipeline_id, task_id=_TASK if parent is None else f"task/{pipeline_id}", parent=parent, agent_id=f"agent/{pipeline_id}", task_status="running", run_status="suspended")
        for pipeline_id, _parent in chain:
            if pipeline_id not in silent:  # silent 里的子管道从未执行
                db.traces(pipeline_id, _ONE_RUN)
        stub = _DbRead(db)

        # --- 执行 ---
        body = _ok(_overview(stub), "AC-TR-01", scenario, stub)

        # --- 输出断言 ---
        got = {item[0]: item[1:] for item in map(_pipeline_view, body["pipelines"])}
        assert got == expected, _describe("AC-TR-01", scenario, expected, got, "overview.pipelines[*] 的 depth、parent_pipeline_id、has_traces、agent_id、task_status、run_status")
        assert len(body["pipelines"]) == len(expected), _describe("AC-TR-01", scenario, f"{len(expected)} 项", len(body["pipelines"]), "len(overview.pipelines)")
        required = _PIPELINE_KEYS
        assert all(required <= set(item) for item in body["pipelines"]), _describe("AC-TR-01", scenario, "每项含七个字段", [sorted(item) for item in body["pipelines"]], "overview.pipelines[*] 的键")
        assert body["scope_truncated"] is truncated, _describe("AC-TR-01", scenario, truncated, body["scope_truncated"], "overview.scope_truncated")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。全库指纹前后相等由 test_AC_TR_10_长历史逐页翻完无重无漏 统一断言。

    def test_AC_TR_01_边界_无子管道与成环只取一次(self) -> None:
        """D1 §六「集合」维度：任务没有子管道时范围只有 1 个管道；血缘成环时重复节点只取一次。"""
        # --- 输入数据 ---
        alone = _KernelDb()
        alone.pipeline("root", task_id=_TASK)
        alone.traces("root", _ONE_RUN)
        cycle = _KernelDb()
        cycle.pipeline("root", task_id=_TASK, parent="a")
        cycle.pipeline("a", task_id="task/a", parent="root")
        cycle.pipeline("b", task_id="task/b", parent="a")
        for pipeline_id in ("root", "a", "b"):
            cycle.traces(pipeline_id, _ONE_RUN)
        one = (0, None, True, "agent/main", "completed", "completed")
        cases = [
            ("任务没有子管道", alone, {"root": one}, False),
            ("血缘成环 root→a→root", cycle, {"root": one, "a": (1, "root", True, "agent/main", "completed", "completed"), "b": (2, "a", True, "agent/main", "completed", "completed")}, False),
        ]

        # --- 执行 ---
        results = [(scenario, _ok(_overview(_DbRead(db)), "AC-TR-01", scenario), expected, truncated) for scenario, db, expected, truncated in cases]

        # --- 输出断言 ---
        for scenario, body, expected, truncated in results:
            got = {item[0]: item[1:] for item in map(_pipeline_view, body["pipelines"])}
            assert got == expected, _describe("AC-TR-01", scenario, expected, got, "overview.pipelines[*]")
            assert body["scope_truncated"] is truncated, _describe("AC-TR-01", scenario, truncated, body["scope_truncated"], "overview.scope_truncated")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。


# ══ AC-TR-02 区间分类 ════════════════════════════════════════════════════════

# AC-TR-02 的夹具：一段完整 run 的 16 条 trace（D1 原文顺序）。
_FULL_RUN: list[_Step] = [
    ("run_init", _run_init(), 0),
    ("user_input", {"messages": {}}, 7_000),
    ("body_enter", {"current_phase": "main"}, 3_000),
    ("init", {"agent_level": "main"}, 4_000),
    ("body_enter", {"current_phase": "main"}, 1_000),
    ("prepare", _prepare(), 2_000),
    ("llm", _llm(), 5_000),
    ("post", {"core_type": "tool_execute", "router.last_response_text": "先看目录"}, 3_000),
    ("tool_input", {"schema_validated": [_BASH]}, 1_000),
    ("tool_exec", {"_executed_tool_calls": [_BASH]}, 4_000),
    ("post", {"core_type": "llm_call"}, 2_000),
    ("prepare", _prepare(), 1_000),
    ("llm", _llm(), 6_000),
    ("post", {"core_type": "llm_call"}, 3_000),
    ("body_enter", {"current_phase": "main"}, 2_000),
    ("run_finalize", _finalize("completed"), 1_000),
]
# 按方案 §4.2 的状态机逐条推出来的类别：llm_call 2 段、tool_exec 1 段、其余 12 段 framework、idle 0 段。
_FULL_RUN_CATEGORIES = ["framework"] * 5 + ["llm_call"] + ["framework"] * 2 + ["tool_exec"] + ["framework"] * 2 + ["llm_call"] + ["framework"] * 3
_CATEGORIES = {"llm_call", "tool_exec", "human_wait", "framework", "idle", "in_progress"}


class TestACTR02区间分类:
    """AC-TR-02：区间与 trace 一一对应；类别闭集；判类不用时长；等待人工按工具名单列（Amd-1）。"""

    def test_AC_TR_02_完整run分类与时长放大不变(self) -> None:
        # --- 输入数据 ---
        scale_results = []
        for scale in (1, 1000):  # 同一份 trace，间隔放大 1000 倍
            db = _KernelDb()
            db.pipeline(_ROOT, task_id=_TASK)
            laid = db.traces(_ROOT, _FULL_RUN, scale=scale)
            stub = _DbRead(db)
            scale_results.append((laid, _ok(_overview(stub), "AC-TR-02", f"完整 run，间隔 ×{scale}", stub)["intervals"][_ROOT]))

        # --- 执行 ---
        (laid, intervals), (_laid_scaled, intervals_scaled) = scale_results
        categories = [interval[1] for interval in intervals]
        seqs = [interval[0] for interval in intervals]
        moments = {seq: moment for seq, _plugin_id, moment in laid}
        plugins = {seq: plugin_id for seq, plugin_id, _moment in laid}

        # --- 输出断言 ---
        assert len(intervals) == 15, _describe("AC-TR-02", "完整 run 16 条 trace", "15 段（trace 数减一）", len(intervals), "len(overview.intervals[p])")
        assert seqs == list(range(1, 16)), _describe("AC-TR-02", "完整 run", "按 seq 升序的 1 到 15", seqs, "overview.intervals[p][*].seq")
        counted = Counter(categories)
        assert (counted["llm_call"], counted["tool_exec"], counted["framework"], counted["idle"]) == (2, 1, 12, 0), _describe("AC-TR-02", "完整 run", "(llm_call, tool_exec, framework, idle) = (2, 1, 12, 0)", dict(counted), "类别计数")
        assert categories == _FULL_RUN_CATEGORIES, _describe("AC-TR-02", "完整 run", _FULL_RUN_CATEGORIES, categories, "类别序列（方案 §4.2 状态机）")
        assert [(interval[0], interval[1]) for interval in intervals_scaled] == list(zip(seqs, categories, strict=True)), _describe("AC-TR-02", "间隔放大 1000 倍", list(zip(seqs, categories, strict=True)), [(i[0], i[1]) for i in intervals_scaled], "放大后的 (seq, category) 序列")
        span = [(interval[2], interval[3]) for interval in intervals]
        assert span == [(moments[seq - 1], moments[seq]) for seq in seqs], _describe("AC-TR-02", "完整 run", "每段起止 = 前一条与收口 trace 的时刻", span, "区间的 (start_ms, end_ms)")
        scaled_span = [interval[3] - interval[2] for interval in intervals_scaled]
        assert scaled_span == [1000 * (moments[seq] - moments[seq - 1]) for seq in seqs], _describe("AC-TR-02", "间隔放大 1000 倍", "每段时长放大 1000 倍", scaled_span, "放大后的区间时长")
        assert [interval[4] for interval in intervals] == [plugins[seq] if category == "framework" else "" for seq, category in zip(seqs, categories, strict=True)], _describe("AC-TR-02", "完整 run", "framework 记收口 trace 的 plugin_id，其余空串", [interval[4] for interval in intervals], "区间的 sub")
        assert [interval[5] for interval in intervals] == [[]] * 15, _describe("AC-TR-02", "完整 run", "全部空列表（没有 clock_skew）", [interval[5] for interval in intervals], "区间的 flags")
        assert set(core.CATEGORIES) == _CATEGORIES, _describe("AC-TR-02", "类别闭集", _CATEGORIES, set(core.CATEGORIES), "trajectory_core.CATEGORIES")
        parameters = list(inspect.signature(core.classify_intervals).parameters)
        assert set(parameters) == {"traces", "run_status"}, _describe("AC-TR-02", "形参名集合", {"traces", "run_status"}, set(parameters), "classify_intervals 的形参")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    @pytest.mark.parametrize(
        ("scenario", "input_patch", "calls", "expected_category", "tool_ms", "human_wait_ms", "flagged"),
        [
            pytest.param("只含一个 human_interaction 调用", None, [_HUMAN], "human_wait", 4_000, 30_000, True, id="单列"),
            pytest.param("同批含 human_interaction 与 bash 两个调用", None, [_BASH, _HUMAN], "human_wait", 4_000, 30_000, True, id="同批整段"),
            pytest.param("human_interaction 是不带 options 的通知形态", None, [{**_HUMAN, "args": {}, "arguments": "{}"}], "human_wait", 4_000, 30_000, True, id="通知形态"),
            pytest.param("tool_input trace 没有 schema_validated", {"tool_action_stats": {"bash||prefill_rejected": 0}}, [_BASH], "tool_exec", 34_000, 0, False, id="前驱无键"),
            pytest.param("对照：批里只有 bash", None, [_BASH], "tool_exec", 34_000, 0, False, id="对照bash"),
        ],
    )
    def test_AC_TR_02_等待人工单列与同批整段(self, scenario: str, input_patch: dict[str, Any] | None, calls: list[dict[str, Any]], expected_category: str, tool_ms: int, human_wait_ms: int, flagged: bool) -> None:
        """Amd-1 增补判据：收口在 tool_exec、前驱是 tool_input、且其 schema_validated[*].name 含
        human_interaction 的区间记 human_wait；同批还有别的工具时整段仍是 human_wait；间隔放大不变。"""
        # --- 输入数据 ---
        second_run = [("run_init", _run_init(), 3_000)] + _tool_round(calls=calls, input_patch=input_patch, gaps=(2_000, 9_000, 3_000, 1_000, 30_000, 500)) + [("run_finalize", _finalize(), 500)]
        scale_results = []
        for scale in (1, 1000):
            db = _KernelDb()
            db.pipeline(_ROOT, task_id=_TASK)
            laid = db.traces(_ROOT, _FULL_RUN + second_run, scale=scale)
            stub = _DbRead(db)
            body = _ok(_overview(stub), "AC-TR-02", scenario, stub)
            scale_results.append((laid, body, _ok(_rounds(stub, limit=100), "AC-TR-02", scenario, stub)))
        (laid, body, rounds_body), (_laid_scaled, scaled_body, _) = scale_results

        # --- 执行 ---
        intervals = body["intervals"][_ROOT]
        by_seq = _by_seq(intervals)
        first_tool_exec, second_tool_exec = _seqs_of(laid, "tool_exec")
        second_round = _records(rounds_body)[second_tool_exec - 4]  # 该轮首条 prepare 在 tool_exec 之前四条

        # --- 输出断言 ---
        assert (by_seq[second_tool_exec][1], by_seq[second_tool_exec][4]) == (expected_category, ""), _describe("AC-TR-02", scenario, (expected_category, ""), (by_seq[second_tool_exec][1], by_seq[second_tool_exec][4]), "第二轮 tool_exec 收口的区间的 (category, sub)")
        assert by_seq[first_tool_exec][1] == "tool_exec", _describe("AC-TR-02", scenario, "tool_exec（第一轮的 bash）", by_seq[first_tool_exec][1], "第一轮 tool_exec 收口的区间的 category")
        assert (body["summary"]["scope"]["tool_ms"], body["summary"]["scope"]["human_wait_ms"]) == (tool_ms, human_wait_ms), _describe("AC-TR-02", scenario, (tool_ms, human_wait_ms), (body["summary"]["scope"]["tool_ms"], body["summary"]["scope"]["human_wait_ms"]), "summary.scope 的 (tool_ms, human_wait_ms)")
        assert ("waits_human" in second_round["flags"]) is flagged, _describe("AC-TR-02", scenario, flagged, "waits_human" in second_round["flags"], "该轮轮记录的 flags 是否含 waits_human")
        assert [interval[1] for interval in scaled_body["intervals"][_ROOT]] == [interval[1] for interval in intervals], _describe("AC-TR-02", f"{scenario}，间隔放大 1000 倍", [interval[1] for interval in intervals], [interval[1] for interval in scaled_body["intervals"][_ROOT]], "放大后的类别序列")
        _assert_summary(body["summary"]["scope"], intervals, "AC-TR-02", scenario)

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_02_边界_零长区间照常成段与负长区间记零带clock_skew(self) -> None:
        """D1 §六「数值」维度：相邻两条 trace 时刻相同记 0ms 照常成区间；后一条早于前一条时时长记 0、
        带 clock_skew、不丢弃（G-12）。"""
        # --- 输入数据 ---
        steps: list[_Step] = [
            ("run_init", _run_init(), 0),
            ("llm", _llm(), 0),
            ("prepare", _prepare(), 5_000),
            ("post", {"core_type": "llm_call"}, -3_000),
            ("run_finalize", _finalize(), 2_000),
        ]
        db = _KernelDb()
        db.pipeline(_ROOT, task_id=_TASK)
        laid = db.traces(_ROOT, steps)
        stub = _DbRead(db)

        # --- 执行 ---
        intervals = _ok(_overview(stub), "AC-TR-02", "零长与负长区间", stub)["intervals"][_ROOT]
        by_seq = _by_seq(intervals)

        # --- 输出断言 ---
        assert len(intervals) == len(steps) - 1, _describe("AC-TR-02", "零长与负长区间", "4 段（负长区间不丢弃）", len(intervals), "len(overview.intervals[p])")
        zero_length, negative = by_seq[1], by_seq[3]
        assert (zero_length[3] - zero_length[2], zero_length[5]) == (0, []), _describe("AC-TR-02", "相邻两条 trace 时刻相同", (0, []), (zero_length[3] - zero_length[2], zero_length[5]), "seq 1 区间的 (时长, flags)")
        assert (negative[3] - negative[2], negative[5]) == (0, ["clock_skew"]), _describe("AC-TR-02", "后一条 trace 早于前一条", (0, ["clock_skew"]), (negative[3] - negative[2], negative[5]), "seq 3 区间的 (时长, flags)")
        moments = {seq: moment for seq, _plugin_id, moment in laid}
        assert (by_seq[4][2], by_seq[4][3]) == (moments[3], moments[4]), _describe("AC-TR-02", "负长区间之后的一段", (moments[3], moments[4]), (by_seq[4][2], by_seq[4][3]), "seq 4 区间的 (start_ms, end_ms)")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_02_边界_骨架超上限只取最近五万条(self) -> None:
        """D1 §六「数值」维度：单管道 trace 数大于 50000 时只取 seq 最大的 50000 条并标 truncated。"""
        # --- 输入数据 ---
        steps = [("run_init", _run_init(), 0)] + [("body_enter", {"current_phase": "main"}, 0)] * 49_999 + [("run_finalize", _finalize(), 0)]
        db = _KernelDb()
        db.pipeline(_ROOT, task_id=_TASK)
        db.traces(_ROOT, steps)
        stub = _DbRead(db)

        # --- 执行 ---
        body = _ok(_overview(stub), "AC-TR-02", "骨架 50001 条", stub)
        meta = body["pipelines"][0]

        # --- 输出断言 ---
        assert (meta["truncated"], meta["trace_count"], meta["first_seq"], meta["last_seq"]) == (True, 50_000, 1, 50_000), _describe("AC-TR-02", "骨架 50001 条", (True, 50_000, 1, 50_000), (meta["truncated"], meta["trace_count"], meta["first_seq"], meta["last_seq"]), "overview.pipelines[p] 的 (truncated, trace_count, first_seq, last_seq)")
        assert len(body["intervals"][_ROOT]) == 49_999, _describe("AC-TR-02", "骨架 50001 条", "49_999 段（所取 50000 条减一）", len(body["intervals"][_ROOT]), "len(overview.intervals[p])")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。


# ══ AC-TR-03 空闲与中断 ══════════════════════════════════════════════════════

_IDLE_REASONS = {"completed", "failed", "suspended", "cancelled", "interrupted", "unknown"}
_AFTER_FINALIZE: list[_Step] = [("run_init", _run_init(), 20_000)]
_WITH_FINALIZE = {1: "llm_call", 2: "framework", 3: "idle"}


def _restarted(finalize_status: str) -> list[_Step]:
    """一段 run 以 run_finalize 收尾，20 秒后下一段 run_init。"""
    return [("run_init", _run_init(), 0), ("llm", _llm(), 4_000), ("run_finalize", _finalize(finalize_status), 1_000)] + _AFTER_FINALIZE


_IDLE_CASES = [
    pytest.param(_restarted("completed"), "completed", _WITH_FINALIZE, ("idle", "interrupted"), id="completed"),
    pytest.param(_restarted("failed"), "failed", _WITH_FINALIZE, ("idle", "interrupted"), id="failed"),
    pytest.param(_restarted("suspended"), "suspended", _WITH_FINALIZE, ("idle", "interrupted"), id="suspended"),
    pytest.param(_restarted("cancelled"), "cancelled", _WITH_FINALIZE, ("idle", "interrupted"), id="cancelled"),
    pytest.param(_restarted("zombie"), "unknown", _WITH_FINALIZE, ("idle", "interrupted"), id="unknown"),
    pytest.param([("run_init", _run_init(), 0), ("llm", _llm(), 4_000), ("run_init", _run_init(), 20_000)], "interrupted", {1: "llm_call", 2: "idle"}, ("idle", "interrupted"), id="llm之后直接run_init"),
    pytest.param([("run_init", _run_init(), 0), ("llm", _llm(), 4_000), ("post", {"core_type": "llm_call"}, 1_000), ("prepare", _prepare(), 2_000), ("run_init", _run_init(), 20_000)], "interrupted", {1: "llm_call", 2: "framework", 3: "framework", 4: "idle"}, ("idle", "interrupted"), id="prepare之后直接run_init"),
    pytest.param([("run_init", _run_init(), 0), ("llm", _llm(), 4_000), ("run_finalize", _finalize("completed"), 1_000), ("llm", _llm(), 20_000), ("run_finalize", _finalize("completed"), 1_000)], "completed", {1: "llm_call", 2: "framework", 3: "idle", 4: "framework"}, None, id="已收尾后没有run_init标记的新一段"),
]


class TestACTR03空闲与中断:
    """AC-TR-03：空闲区间当且仅当出现在 run_init 之前或「已收尾、等下一段」状态；原因取闭集六值。"""

    @pytest.mark.parametrize(("steps", "reason", "expected_categories", "tail"), _IDLE_CASES)
    def test_AC_TR_03_空闲原因六态(self, steps: list[_Step], reason: str, expected_categories: dict[int, str], tail: tuple[str, str] | None) -> None:
        # --- 输入数据 ---
        db = _KernelDb()
        db.pipeline(_ROOT, task_id=_TASK, run_status="completed")
        db.traces(_ROOT, steps)
        stub = _DbRead(db)

        # --- 执行 ---
        intervals = _ok(_overview(stub), "AC-TR-03", reason, stub)["intervals"][_ROOT]
        ended = {interval[0]: interval[1] for interval in intervals if interval[3] is not None}
        idle_seqs = [seq for seq, category in expected_categories.items() if category == "idle"]
        target = _by_seq(intervals)[idle_seqs[0]]
        actual_tail = None if intervals[-1][3] is not None else (intervals[-1][1], intervals[-1][4])

        # --- 输出断言 ---
        assert ended == expected_categories, _describe("AC-TR-03", reason, expected_categories, ended, "有结束时刻的区间的 seq → category（idle 当且仅当）")
        assert target[4] == reason, _describe("AC-TR-03", reason, reason, target[4], "空闲区间的 sub（原因）")
        assert target[3] - target[2] == 20_000, _describe("AC-TR-03", reason, "20_000ms（收尾到下一段 run_init 的间隔）", target[3] - target[2], "空闲区间的时长")
        assert actual_tail == tail, _describe("AC-TR-03", reason, tail, actual_tail, "末尾无结束时刻区间的 (category, sub)（G-13）")
        assert set(core.IDLE_REASONS) == _IDLE_REASONS, _describe("AC-TR-03", "空闲原因闭集", _IDLE_REASONS, set(core.IDLE_REASONS), "trajectory_core.IDLE_REASONS")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。


# ══ AC-TR-04 轮次内容 ════════════════════════════════════════════════════════


class TestACTR04轮次内容:
    """AC-TR-04：自述、工具调用的 id 与 name、usage 逐字取自该轮的 trace，缺席即 null。"""

    def test_AC_TR_04_轮内容与自述缺席(self) -> None:
        # --- 输入数据 ---
        two_calls = _tool_round(calls=[_BASH, _READ], narration="先看目录再改文件", gaps=(5, 7, 3, 2, 4, 1))
        narration_absent = _tool_round(calls=[_READ], narration=None, usage=_USAGE_B, gaps=(5, 7, 3, 2, 4, 1))
        no_usage = _llm_round(usage=None)
        db = _KernelDb()
        db.pipeline(_ROOT, task_id=_TASK)
        db.traces(_ROOT, [("run_init", _run_init(), 0)] + two_calls + narration_absent + no_usage + [("run_finalize", _finalize(), 0)])
        stub = _DbRead(db)

        # --- 执行 ---
        records = _records(_ok(_rounds(stub, limit=100), "AC-TR-04", "三轮：两个调用有自述 / 自述键缺席 / 没有 usage", stub))
        first, second, third = records[1], records[7], records[13]

        # --- 输出断言 ---
        assert first["narration"] == "先看目录再改文件", _describe("AC-TR-04", "一轮两个调用且有自述", "先看目录再改文件", first["narration"], "第 1 轮的 narration")
        assert len(first["tools"]) == 2, _describe("AC-TR-04", "一轮两个调用且有自述", 2, len(first["tools"]), "len(第 1 轮的 tools)")
        assert [(tool["call_id"], tool["name"]) for tool in first["tools"]] == [("call_a", "bash"), ("call_b", "file_read")], _describe("AC-TR-04", "一轮两个调用且有自述", [("call_a", "bash"), ("call_b", "file_read")], [(tool["call_id"], tool["name"]) for tool in first["tools"]], "第 1 轮 tools[*] 的 (call_id, name)")
        assert first["usage"] == {"input_tokens": 1200, "output_tokens": 34, "cached_tokens": 800, "model": "m-a"}, _describe("AC-TR-04", "一轮两个调用且有自述", {"input_tokens": 1200, "output_tokens": 34, "cached_tokens": 800, "model": "m-a"}, first["usage"], "第 1 轮的 usage")
        assert second["narration"] is None, _describe("AC-TR-04", "自述键缺席", "null（不是空串，也不是上一轮的值）", second["narration"], "第 2 轮的 narration")
        assert second["usage"] == {"input_tokens": 1200, "output_tokens": 34, "cached_tokens": 800, "model": "m-b"}, _describe("AC-TR-04", "自述键缺席", {"input_tokens": 1200, "output_tokens": 34, "cached_tokens": 800, "model": "m-b"}, second["usage"], "第 2 轮的 usage")
        assert (third["narration"], third["usage"], third["tools"]) == (None, None, []), _describe("AC-TR-04", "没有 usage", (None, None, []), (third["narration"], third["usage"], third["tools"]), "第 3 轮的 (narration, usage, tools)")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。


# ══ AC-TR-05 不虚构工具返回 ══════════════════════════════════════════════════


class TestACTR05不虚构工具返回:
    """AC-TR-05：返回文本有则给、无则 null；读面不输出任何工具成败字段。"""

    def test_AC_TR_05_返回文本有则给无则空且不出成败字段(self) -> None:
        # --- 输入数据 ---
        keys_absent = _tool_round(calls=[_BASH, _READ], gaps=(5, 7, 3, 2, 4, 1))
        with_text = _tool_round(calls=[_BASH, _READ], formatted=["[bash] Error: x"], result_chars=[551, 12], gaps=(5, 7, 3, 2, 4, 1))
        db = _KernelDb()
        db.pipeline(_ROOT, task_id=_TASK)
        db.traces(_ROOT, [("run_init", _run_init(), 0)] + keys_absent + with_text + [("run_finalize", _finalize(), 0)])
        stub = _DbRead(db)

        # --- 执行 ---
        rounds_body = _ok(_rounds(stub, limit=100), "AC-TR-05", "键缺席与有返回文本两轮", stub)
        detail_body = _ok(_detail(stub, 7), "AC-TR-05", "键缺席与有返回文本两轮", stub)
        overview_body = _ok(_overview(stub), "AC-TR-05", "键缺席与有返回文本两轮", stub)
        records = _records(rounds_body)
        absent_tools, text_tools = records[1]["tools"], records[7]["tools"]
        leaked = _TOOLS_OUTCOME_KEYS & (_key_names(rounds_body) | _key_names(detail_body) | _key_names(overview_body))

        # --- 输出断言 ---
        assert [(tool["formatted"], tool["formatted_chars"], tool["result_chars"]) for tool in absent_tools] == [(None, None, None), (None, None, None)], _describe("AC-TR-05", "键缺席", [(None, None, None), (None, None, None)], [(tool["formatted"], tool.get("formatted_chars"), tool["result_chars"]) for tool in absent_tools], "tools[*] 的 (formatted, formatted_chars, result_chars)")
        assert text_tools[0]["formatted"] == "[bash] Error: x", _describe("AC-TR-05", "tool.formatted_results = [{\"content\": \"[bash] Error: x\"}]", "[bash] Error: x", text_tools[0]["formatted"], "tools[0].formatted")
        assert text_tools[1]["formatted"] is None, _describe("AC-TR-05", "formatted_results 只有 1 项而下标到 1", "null（下标越界）", text_tools[1]["formatted"], "tools[1].formatted")
        # Amd-3 裁定 R-22：formatted_chars 是截断前的原长度，formatted 为 null 时它也为 null。
        assert text_tools[0]["formatted_chars"] == len("[bash] Error: x"), _describe("AC-TR-05", "裁定 R-22：formatted_chars 是原长度", len("[bash] Error: x"), text_tools[0].get("formatted_chars"), "tools[0].formatted_chars")
        assert text_tools[1]["formatted_chars"] is None, _describe("AC-TR-05", "裁定 R-22：formatted 为 null 时 formatted_chars 也为 null", None, text_tools[1].get("formatted_chars"), "tools[1].formatted_chars")
        assert [tool["result_chars"] for tool in text_tools] == [551, 12], _describe("AC-TR-05", "_full_tool_results.items 的 chars 为 551 与 12", [551, 12], [tool["result_chars"] for tool in text_tools], "tools[*].result_chars")
        assert leaked == set(), _describe("AC-TR-05", "三个端点的响应 JSON", "键集合里没有 status、success、is_error", leaked, "rounds、round、overview 响应的全部层级键名")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_05_边界_返回文本截断时formatted_chars是原长度(self) -> None:
        """Amd-3 裁定 R-22：formatted 列表态截到 800、详情态截到 20000，截断时 formatted_truncated
        为 true 且 formatted_chars 恒是截断前的原长度；未达上限时 truncated 为 false。"""
        # --- 输入数据 ---
        long_text = "测" * 900
        stub = _DbRead(_single_pipeline([("run_init", _run_init(), 0)] + _tool_round(calls=[_BASH], formatted=[long_text], gaps=(1, 1, 1, 1, 1, 1)) + [("run_finalize", _finalize(), 0)]))

        # --- 执行 ---
        listed = _records(_ok(_rounds(stub, limit=100), "AC-TR-05", "返回文本 900 字符", stub))[1]["tools"][0]
        detailed = _ok(_detail(stub, 1), "AC-TR-05", "返回文本 900 字符", stub)["tools"][0]
        listed_view = (len(listed["formatted"]), listed["formatted_truncated"], listed["formatted_chars"])
        detailed_view = (len(detailed["formatted"]), detailed["formatted_truncated"], detailed["formatted_chars"])

        # --- 输出断言 ---
        assert listed_view == (800, True, 900), _describe("AC-TR-05", "返回文本 900 字符，列表态", (800, True, 900), listed_view, "rounds 响应 tools[0] 的 (formatted 长度, formatted_truncated, formatted_chars)")
        assert detailed_view == (900, False, 900), _describe("AC-TR-05", "返回文本 900 字符，详情（未达 20000 上限）", (900, False, 900), detailed_view, "round 响应 tools[0] 的 (formatted 长度, formatted_truncated, formatted_chars)")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_05_边界_参数超长在列表与详情各截到上限(self) -> None:
        """D1 §六「字符串」维度：单个调用的 arguments 大于 65536 字符时，列表截到 800、详情截到 65536，
        均带 *_truncated 为 true 与原长度（方案 §3.3、§3.4）。"""
        # --- 输入数据 ---
        long_arguments = '{"command":"' + "x" * 70_000 + '"}'
        source_chars = len(long_arguments)
        db = _KernelDb()
        db.pipeline(_ROOT, task_id=_TASK)
        db.traces(_ROOT, [("run_init", _run_init(), 0)] + _tool_round(calls=[_call("call_big", "bash", long_arguments)]) + [("run_finalize", _finalize(), 0)])
        stub = _DbRead(db)

        # --- 执行 ---
        listed = _records(_ok(_rounds(stub, limit=100), "AC-TR-05", "参数 70000 字符", stub))[1]["tools"][0]
        detailed = _ok(_detail(stub, 1), "AC-TR-05", "参数 70000 字符", stub)["tools"][0]
        listed_view = (len(listed["arguments"]), listed["arguments_truncated"], listed["arguments_chars"])
        detailed_view = (len(detailed["arguments"]), detailed["arguments_truncated"], detailed["arguments_chars"])

        # --- 输出断言 ---
        assert listed_view == (800, True, source_chars), _describe("AC-TR-05", "参数 70000 字符，列表态", (800, True, source_chars), listed_view, "rounds 响应里 tools[0] 的 (arguments 长度, arguments_truncated, arguments_chars)")
        assert detailed_view == (65_536, True, source_chars), _describe("AC-TR-05", "参数 70000 字符，详情", (65_536, True, source_chars), detailed_view, "round 响应里 tools[0] 的 (arguments 长度, arguments_truncated, arguments_chars)")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。


# ══ AC-TR-06 汇总 ════════════════════════════════════════════════════════════


def _single_pipeline(steps: list[_Step]) -> _KernelDb:
    db = _KernelDb()
    db.pipeline(_ROOT, task_id=_TASK)
    db.traces(_ROOT, steps)
    return db


def _two_pipelines() -> _KernelDb:
    db = _KernelDb()
    db.pipeline(_ROOT, task_id=_TASK)
    db.pipeline("a", task_id="task/a", parent=_ROOT)
    for pipeline_id in (_ROOT, "a"):
        db.traces(pipeline_id, [("run_init", _run_init(), 0), ("prepare", _prepare(), 1_000), ("llm", _llm(), 10_000), ("run_finalize", _finalize(), 0)])
    return db


_CLOSE_RUN: list[_Step] = [("run_finalize", _finalize(), 0), ("run_init", _run_init(), 300_000), ("run_finalize", _finalize(), 0)]
_FOUR_CATEGORY_STEPS: list[_Step] = [("run_init", _run_init(), 0)] + _tool_round(calls=[_BASH], gaps=(5_000, 90_000, 3_000, 2_000, 60_000, 0)) + _CLOSE_RUN
_HUMAN_WAIT_STEPS: list[_Step] = [("run_init", _run_init(), 0)] + _tool_round(calls=[_HUMAN], gaps=(5_000, 90_000, 3_000, 2_000, 300_000, 0)) + _tool_round(calls=[_BASH], gaps=(0, 0, 0, 0, 60_000, 0)) + _CLOSE_RUN
_IDLE_ONLY_STEPS: list[_Step] = [("run_init", _run_init(), 0), ("run_finalize", _finalize(), 0), ("run_init", _run_init(), 5_000), ("run_finalize", _finalize(), 0)]

_SUMMARY_CASES = [
    ("llm 90000、tool 60000、framework 10000、idle 300000", partial(_single_pipeline, _FOUR_CATEGORY_STEPS), {"llm_ms": 90_000, "tool_ms": 60_000, "human_wait_ms": 0, "framework_ms": 10_000, "idle_ms": 300_000, "active_ms": 160_000, "llm_tool_share": 0.9375, "gap_to_target_pp": -1.25}),
    ("Amd-1：llm 90000、tool 60000、framework 10000、human_wait 300000、idle 300000", partial(_single_pipeline, _HUMAN_WAIT_STEPS), {"llm_ms": 90_000, "tool_ms": 60_000, "human_wait_ms": 300_000, "framework_ms": 10_000, "idle_ms": 300_000, "active_ms": 160_000, "llm_tool_share": 0.9375, "gap_to_target_pp": -1.25}),
    ("只有 idle", partial(_single_pipeline, _IDLE_ONLY_STEPS), {"llm_ms": 0, "tool_ms": 0, "human_wait_ms": 0, "framework_ms": 0, "idle_ms": 5_000, "active_ms": 0, "llm_tool_share": None, "gap_to_target_pp": None}),
    ("两个管道各有 llm 10000", _two_pipelines, {"llm_ms": 20_000}),
]


class TestACTR06汇总:
    """AC-TR-06：各类时长等于对应类别区间之和；占比与差值；等待人工不进分母（Amd-1）；多管道累加。"""

    def test_AC_TR_06_汇总数值与零活跃与多管道累加(self) -> None:
        # --- 输入数据 ---
        cases = [(scenario, build(), expected) for scenario, build, expected in _SUMMARY_CASES]

        # --- 执行 ---
        results = []
        for scenario, db, expected in cases:
            stub = _DbRead(db)
            results.append((scenario, expected, _ok(_overview(stub), "AC-TR-06", scenario, stub)))

        # --- 输出断言 ---
        for scenario, expected, body in results:
            scope = body["summary"]["scope"]
            assert set(_SUMMARY_KEYS) <= set(scope), _describe("AC-TR-06", scenario, _SUMMARY_KEYS, sorted(scope), "summary.scope 的键")
            _assert_values(scope, expected, "AC-TR-06", scenario, "summary.scope")
            all_intervals = [interval for intervals in body["intervals"].values() for interval in intervals]
            _assert_summary(scope, all_intervals, "AC-TR-06", scenario)
            assert set(body["summary"]["by_pipeline"]) == set(body["intervals"]), _describe("AC-TR-06", scenario, "每个有轨迹的管道一项", sorted(body["summary"]["by_pipeline"]), "summary.by_pipeline 的键")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_06_多管道时每个管道各有明细且与scope相加一致(self) -> None:
        # --- 输入数据 ---
        db = _two_pipelines()
        stub = _DbRead(db)

        # --- 执行 ---
        body = _ok(_overview(stub), "AC-TR-06", "两个管道各有 llm 10000", stub)
        by_pipeline = body["summary"]["by_pipeline"]

        # --- 输出断言 ---
        assert {pipeline_id: item["llm_ms"] for pipeline_id, item in by_pipeline.items()} == {_ROOT: 10_000, "a": 10_000}, _describe("AC-TR-06", "两个管道各有 llm 10000", {_ROOT: 10_000, "a": 10_000}, {pipeline_id: item["llm_ms"] for pipeline_id, item in by_pipeline.items()}, "summary.by_pipeline[*].llm_ms")
        assert body["summary"]["scope"]["llm_ms"] == 20_000, _describe("AC-TR-06", "两个管道各有 llm 10000", 20_000, body["summary"]["scope"]["llm_ms"], "summary.scope.llm_ms")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。


# ══ AC-TR-07 保留期 ══════════════════════════════════════════════════════════


class TestACTR07保留期:
    """AC-TR-07：coverage 三值；partial 时给出 unavailable_before_ms；判定不读内核环境变量。"""

    @pytest.mark.parametrize(
        ("scenario", "created_at_ms", "tenant_has_trace", "coverage", "unavailable"),
        [
            pytest.param("任务没有 task.created_at 键", None, True, "unknown", None, id="无键"),
            pytest.param("创建时刻不早于本租户最早轨迹，且远早于任务自己的首条轨迹", _T0 - 5 * _DAY, True, "complete", None, id="complete"),
            pytest.param("创建时刻早于本租户最早轨迹", _T0 - 20 * _DAY, True, "partial", _EARLIEST, id="partial"),
            pytest.param("本租户没有任何 trace", _T0 - 20 * _DAY, False, "unknown", None, id="本租户无轨迹"),
            pytest.param("创建时刻等于本租户最早轨迹", _EARLIEST, True, "complete", None, id="相等"),
        ],
    )
    def test_AC_TR_07_覆盖度四态(self, scenario: str, created_at_ms: int | None, tenant_has_trace: bool, coverage: str, unavailable: int | None) -> None:
        # --- 输入数据 ---
        db = _KernelDb()
        db.pipeline(_ROOT, task_id=_TASK, created_at_ms=created_at_ms)
        if tenant_has_trace:
            db.traces(_ROOT, _ONE_RUN)
        # 本租户最早的一条轨迹来自另一个管道；tenant_has_trace 为假时它属于别的租户。
        db.traces("old", [("run_init", _run_init(), 0)], base=_EARLIEST, tenant=_TENANT if tenant_has_trace else _OTHER_TENANT)
        stub = _DbRead(db)

        # --- 执行 ---
        body = _ok(_overview(stub), "AC-TR-07", scenario, stub)

        # --- 输出断言 ---
        assert (body["coverage"], body["unavailable_before_ms"]) == (coverage, unavailable), _describe("AC-TR-07", scenario, (coverage, unavailable), (body["coverage"], body["unavailable_before_ms"]), "overview 的 (coverage, unavailable_before_ms)（G-11）")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_07_时间戳三种小数位解析到同一毫秒且先后不乱(self) -> None:
        """D1 §六「字符串」维度（H-02）：created_at 的小数位有 3、6、9 位三种，都要能解析到毫秒，
        相对先后与 seq 顺序一致。"""
        # --- 输入数据 ---
        same_instant = _T0 + 123
        instants = [_T0 + 1, _T0 + 2, _T0 + 3]  # 小数位依次取 9、6、3 位：位数递减而时刻递增

        # --- 执行 ---
        same = {core.parse_created_at(_ts(same_instant, digits)) for digits in _FRACTION_DIGITS}
        ordered = [core.parse_created_at(_ts(instant, digits)) for instant, digits in zip(instants, (9, 6, 3), strict=True)]

        # --- 输出断言 ---
        assert same == {same_instant}, _describe("AC-TR-07", "同一时刻的三种小数位", {same_instant}, same, "parse_created_at 对 3、6、9 位小数的解析结果")
        assert ordered == instants, _describe("AC-TR-07", "三个依次晚 1ms 的时刻，小数位 9、6、3", instants, ordered, "parse_created_at 的解析结果按 seq 顺序")

        # --- 副作用断言 ---
        # 无副作用：纯函数，无 I/O。


# ══ AC-TR-08 索引点查 ════════════════════════════════════════════════════════

_CONST_NAME = re.compile(r"_?[A-Z][A-Z0-9_]*")
_SQL_HEAD = re.compile(r"(?is)^(?:\s*--[^\n]*\n)*\s*select\b")
_SQL_TABLE = re.compile(r"(?is)\bfrom\s+(?:traces|pipeline_state)\b")
_PLACEHOLDER = re.compile(r"(?<![:\w]):([A-Za-z_][A-Za-z0-9_]*)")
_SQL_STRING = re.compile(r"'(?:[^']|'')*'")
_FRAGMENT_HEAD = re.compile(r"(?i)(?:json_extract|json_each|length)\s*\(\s*(?:[a-z_][a-z0-9_]*\s*\.\s*)?$")
_PATCH_DATA = re.compile(r"(?<![\w$.])patch_data\b")
_INDEX_USE = re.compile(r"\bUSING (?:COVERING )?INDEX\b")
_SQL_KEYWORDS = frozenset({"and", "as", "cross", "else", "end", "full", "group", "having", "inner", "join", "left", "limit", "natural", "not", "on", "or", "order", "right", "select", "set", "then", "union", "using", "values", "when", "where"})


def _looks_like_sql(text: object) -> bool:
    """长得像一条查 traces 或 pipeline_state 的 SELECT（去掉开头的注释行后以 select 起头）。"""
    return isinstance(text, str) and bool(_SQL_HEAD.match(text)) and bool(_SQL_TABLE.search(text))


def _sql_constant_candidates() -> dict[str, str]:
    """trajectory_queries 模块命名空间里名称是大写常量形（可带前导下划线）、值长得像 SQL 的条目。"""
    return {name: value for name, value in vars(queries).items() if _CONST_NAME.fullmatch(name) and _looks_like_sql(value)}


def _populated_db() -> _KernelDb:
    """带数据的库，供看执行计划：两个租户、六个管道，每个管道一段含工具轮与纯 LLM 轮的完整 run。"""
    db = _KernelDb()
    for index in range(6):
        tenant = _TENANT if index % 2 == 0 else _OTHER_TENANT
        pipeline_id = f"p{index:04d}"
        db.pipeline(pipeline_id, task_id=f"task/{pipeline_id}", parent=None if index % 3 == 0 else f"p{index - 1:04d}", agent_id=f"agent/{pipeline_id}", created_at_ms=_T0 - _DAY, tenant=tenant)
        steps: list[_Step] = [("run_init", _run_init(), 0)]
        for round_index in range(5):
            steps += _tool_round(calls=[_call(f"c{index}{round_index}", "bash")], formatted=["out"], result_chars=[12], gaps=(2, 3, 4, 5, 6, 7))
            steps += _llm_round(gaps=(1, 2, 1))
        steps.append(("run_finalize", _finalize(), 1))
        db.traces(pipeline_id, steps, tenant=tenant)
    return db


@pytest.fixture(scope="module")
def populated_db() -> Iterator[_KernelDb]:
    db = _populated_db()
    yield db
    db.conn.close()


def _bind_values(sql: str) -> tuple[dict[str, Any], list[str]]:
    """给 SQL 里的占位符配值，返回（已按语义配好的，需要逐种试的参数名）。

    方案 §3.6 点名的参数按语义配：租户给字符串，序号与上限给整数，任务与管道 id 给字符串。
    没点名的参数不猜类型，交调用方逐种试。
    """
    known: dict[str, Any] = {}
    unknown: list[str] = []
    for name in _PLACEHOLDER.findall(_SQL_STRING.sub("''", sql)):
        if name in known or name in unknown:
            continue
        if name == "__tenant__" or name in ("t", "tt") or "tenant" in name:
            known[name] = _TENANT
        elif name in ("from_seq", "hi", "lo") or "seq" in name:
            known[name] = 1
        elif name == "cap":
            known[name] = 800
        elif name in ("task_id", "parent", "p") or re.fullmatch(r"p\d+", name):
            known[name] = "p0001"
        else:
            unknown.append(name)
    return known, unknown


def _explain(conn: sqlite3.Connection, sql: str, values: dict[str, Any]) -> list[str]:
    """一条 SQL 的执行计划文本；SQL 本身跑不起来时把错误原文当作计划行返回。"""
    try:
        rows = conn.execute("EXPLAIN QUERY PLAN " + sql, values).fetchall()
    except sqlite3.Error as exc:
        return [f"ERROR: {type(exc).__name__}: {exc}"]
    return [str(row[3]) for row in rows]


def _scan_aliases(sql: str, table: str) -> set[str]:
    """SQL 里某张表可能出现在执行计划里的名字：表名本身与它被起的所有别名。"""
    names = {table}
    for match in re.finditer(r"\b" + table + r"\s+(?:as\s+)?([A-Za-z_][A-Za-z0-9_]*)", sql, re.I):
        if match.group(1).lower() not in _SQL_KEYWORDS:
            names.add(match.group(1))
    return names


def _full_scan_lines(sql: str, plan: list[str]) -> list[str]:
    """计划里对 traces 或 pipeline_state 做全表扫描的行（按表名与别名一起判，G-5）。"""
    return [line for line in plan for table in ("traces", "pipeline_state") for name in _scan_aliases(sql, table) if re.search(r"\bSCAN\s+" + re.escape(name) + r"\b", line)]


def _has_temp_btree(plan: list[str]) -> bool:
    return any("TEMP B-TREE" in line for line in plan)


def _bindings(sql: str):
    """一条 SQL 的候选参数绑定，依次产出。没点名类型的参数逐种组合。"""
    known, unknown = _bind_values(sql)
    for pick in itertools.islice(itertools.product(("p0001", 1), repeat=len(unknown)), 64):
        yield {**known, **dict(zip(unknown, pick, strict=True))}


def _is_complete_statement(conn: sqlite3.Connection, sql: str) -> bool:
    """SQL 能在内核 schema 上完成预处理，即是一条完整语句。"""
    return any(not _explain(conn, sql, values)[0].startswith("ERROR") for values in _bindings(sql))


def _plan(conn: sqlite3.Connection, sql: str) -> list[str]:
    """一条 SQL 的执行计划。取第一个走索引的计划；都不走索引时回第一个。"""
    first: list[str] | None = None
    for values in _bindings(sql):
        plan = _explain(conn, sql, values)
        if first is None:
            first = plan
        if _INDEX_USE.search("\n".join(plan)) and not _full_scan_lines(sql, plan) and not _has_temp_btree(plan):
            return plan
    return first if first is not None else ["ERROR: 没有生成执行计划"]


# SQL 常量的发现结果（G-4）。按内容发现，不依赖常量叫什么名字：模块命名空间里名称是大写常量形、
# 值长得像 SQL 的条目算候选。候选分两类：能在内核 schema 上完成预处理的是完整语句（_SQLS，
# 逐条查执行计划）；不能的是片段（_SQL_FRAGMENTS，例如多条查询共用的头部，须是某个完整语句的一部分）。
_SCHEMA_ONLY = _KernelDb()
_SQL_CANDIDATES = _sql_constant_candidates()
_SQLS = {name: sql for name, sql in _SQL_CANDIDATES.items() if _is_complete_statement(_SCHEMA_ONLY.conn, sql)}
_SQL_FRAGMENTS = {name: sql for name, sql in _SQL_CANDIDATES.items() if name not in _SQLS}
_NO_SQL = "<未发现 SQL 常量>"


def _sql_literals_outside_constants(path: Path, *, constants_allowed: bool) -> list[int]:
    """文件里长得像 SQL 的字符串字面量中，不在模块级常量赋值里的那些的行号。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    declared: set[int] = set()
    if constants_allowed:
        for node in tree.body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                declared.update(id(constant) for constant in ast.walk(node.value) if isinstance(constant, ast.Constant))
    return sorted(constant.lineno for constant in ast.walk(tree) if isinstance(constant, ast.Constant) and _looks_like_sql(constant.value) and id(constant) not in declared)


class TestACTR08索引点查:
    """AC-TR-08：每一条 SQL 常量在带数据的临时库上，原形与契约包装形的执行计划都走索引。"""

    @pytest.mark.parametrize("name", sorted(_SQLS) or [_NO_SQL])
    def test_AC_TR_08_全部SQL走索引(self, name: str, populated_db: _KernelDb) -> None:
        if name == _NO_SQL:  # 没发现任何常量时参数化会空转，这里显式判失败（发现方式见 G-4）。
            pytest.fail(_describe("AC-TR-08", "SQL 常量发现", "至少发现一条完整的 SQL 常量", [], "_SQLS（G-4）"))
        sql = _SQLS[name]
        # --- 输入数据 ---
        wrapped = f"select * from ({sql}) as _scoped where tenant_id = :__tenant__"

        # --- 执行 ---
        raw_plan = _plan(populated_db.conn, sql)
        wrapped_plan = _plan(populated_db.conn, wrapped)

        # --- 输出断言 ---
        for form, plan in (("原形", raw_plan), ("契约包装形", wrapped_plan)):
            text = "\n".join(plan)
            assert _INDEX_USE.search(text), _describe("AC-TR-08", f"{name}·{form}", "输出含 USING INDEX（覆盖索引也算，G-5）", plan, "EXPLAIN QUERY PLAN")
            assert _full_scan_lines(sql, plan) == [], _describe("AC-TR-08", f"{name}·{form}", "不含 SCAN traces、SCAN pipeline_state（按别名一起判）", plan, "EXPLAIN QUERY PLAN")
            assert not _has_temp_btree(plan), _describe("AC-TR-08", f"{name}·{form}", "不含 TEMP B-TREE", plan, "EXPLAIN QUERY PLAN")

        # --- 副作用断言 ---
        # 无副作用：EXPLAIN QUERY PLAN 只做规划，不执行、不写库。

    def test_AC_TR_08_SQL全部以常量声明且发现非空(self) -> None:
        """方案 §3.6「全部在 trajectory_queries.py 里以常量声明」与 §8.1「唯一的 I/O 点」：查询模块里
        长得像 SQL 的字面量必须在模块级常量赋值里；其余三个模块不许出现 SQL 字面量。"""
        # --- 输入数据 ---
        present = {path.name for path in _PLUGIN_DIR.glob("*.py")}
        stray = {
            path.name: _sql_literals_outside_constants(path, constants_allowed=path == _QUERIES_PATH)
            for path in (_QUERIES_PATH, _SERVICE_PATH, _CORE_PATH, _SERVER_PATH)
            if path.is_file()
        }

        # --- 执行 ---
        stray_lines = {name: lines for name, lines in stray.items() if lines}
        missing = {"trajectory_queries.py", "trajectory_service.py", "trajectory_core.py"} - present
        orphans = {name: value for name, value in _SQL_FRAGMENTS.items() if not any(value in statement for statement in _SQLS.values())}

        # --- 输出断言 ---
        assert missing == set(), _describe("AC-TR-08", "批 1 的文件", "trajectory_queries.py、trajectory_service.py、trajectory_core.py 在位", sorted(missing), _PLUGIN_DIR.name)
        assert _SQLS, _describe("AC-TR-08", "SQL 常量发现", "至少发现一条完整的 SQL 常量（否则参数化用例空转）", sorted(_SQL_CANDIDATES), "_SQLS（G-4）")
        assert orphans == {}, _describe("AC-TR-08", "不是完整语句的 SQL 常量", "每一段都是某个完整语句的片段", orphans, "既不能独立执行、也不出现在任何完整语句里的常量")
        assert stray_lines == {}, _describe("AC-TR-08", "SQL 只以常量声明、只在查询模块", {}, stray_lines, "不在模块级常量赋值里的 SQL 字面量（行号）")

        # --- 副作用断言 ---
        # 无副作用：只读源码文件。


# ══ AC-TR-09 列表态投影 ══════════════════════════════════════════════════════


def _bare_patch_data(sql: str) -> list[int]:
    """SQL 文本里 patch_data 的出现位置中，前面不是三种片段之一的那些（字符偏移）。"""
    return [match.start() for match in _PATCH_DATA.finditer(sql) if not _FRAGMENT_HEAD.search(sql[: match.start()])]


class TestACTR09列表态投影:
    """AC-TR-09：SQL 文本里 patch_data 只作三种函数的实参；单次 rounds 响应的轮数不超过 limit。"""

    def test_AC_TR_09_列表投影不含整列且不超限(self) -> None:
        # --- 输入数据 ---
        db = _single_pipeline(_history_steps(250))
        stub = _DbRead(db)
        before = db.fingerprint()

        # --- 执行 ---
        bare = {name: _bare_patch_data(sql) for name, sql in _SQLS.items()}
        page = _ok(_rounds(stub, limit=200), "AC-TR-09", "250 轮，limit=200", stub)
        smallest = _ok(_rounds(stub, limit=1), "AC-TR-09", "limit 取下界 1", stub)
        defaulted = _ok(_rounds(stub, limit=None), "AC-TR-09", "limit 缺省", stub)

        # --- 输出断言 ---
        offenders = {name: offsets for name, offsets in bare.items() if offsets}
        assert offenders == {}, _describe("AC-TR-09", "全部 SQL 常量", "patch_data 只出现在 json_extract(、json_each(、length( 三种片段之内（G-6）", offenders, "出现裸 patch_data 的常量与位置")
        assert len(page["rounds"]) == 200, _describe("AC-TR-09", "250 轮，limit=200", 200, len(page["rounds"]), "len(rounds 响应的 rounds)")
        assert len(page["rounds"]) <= 200, _describe("AC-TR-09", "250 轮，limit=200", "轮数不超过 limit", len(page["rounds"]), "len(rounds 响应的 rounds)")
        assert len(smallest["rounds"]) == 1, _describe("AC-TR-09", "limit 取下界 1", 1, len(smallest["rounds"]), "len(rounds 响应的 rounds)")
        assert len(defaulted["rounds"]) == 100, _describe("AC-TR-09", "limit 缺省", "100（缺省值）", len(defaulted["rounds"]), "len(rounds 响应的 rounds)")

        # --- 副作用断言 ---
        # 无副作用：只读端点不写库。观测接口是临时库的全库指纹，多次调用前后相等（D1 §六「多端同时查看」）。
        assert db.fingerprint() == before, _describe("AC-TR-09", "rounds 连续调用三次", "全库指纹不变", "全库内容变了", "临时库的 pipeline_state 与 traces 两张表")


# ══ AC-TR-10 分页 ════════════════════════════════════════════════════════════


def _round_seqs(reply: _Reply, requirement_id: str, scenario: str, stub: _DbRead) -> list[int]:
    """一页的 round_seq，按降序排列（G-7：不断言数组原始顺序）。"""
    return sorted((record["round_seq"] for record in _ok(reply, requirement_id, scenario, stub)["rounds"]), reverse=True)


class TestACTR10分页:
    """AC-TR-10：rounds 按轮的 round_seq 倒序分页，next_before_seq 指向更早的一页。"""

    def test_AC_TR_10_三轮翻页无重无漏(self) -> None:
        # --- 输入数据 ---
        # 五轮的 round_seq 正好是 1 到 5：每轮只有一条 prepare，首条在 seq 1。
        steps: list[_Step] = [("run_init", _run_init(), 0)] + [("prepare", _prepare(), 1_000)] * 5 + [("run_finalize", _finalize(), 1_000)]
        db = _single_pipeline(steps)
        stub = _DbRead(db)

        # --- 执行 ---
        first = _rounds(stub, limit=2)
        second = _rounds(stub, before_seq=4, limit=2)
        third = _rounds(stub, before_seq=2, limit=2)
        pages = [_round_seqs(reply, "AC-TR-10", scenario, stub) for reply, scenario in ((first, "第一页 limit=2"), (second, "第二页 before_seq=4"), (third, "第三页 before_seq=2"))]

        # --- 输出断言 ---
        assert pages == [[5, 4], [3, 2], [1]], _describe("AC-TR-10", "5 轮、limit=2", [[5, 4], [3, 2], [1]], pages, "三页的 round_seq（降序排列）")
        assert [_ok(reply, "AC-TR-10", "三页", stub)["next_before_seq"] for reply in (first, second, third)] == [4, 2, None], _describe("AC-TR-10", "5 轮、limit=2", [4, 2, None], [_ok(reply, "AC-TR-10", "三页", stub)["next_before_seq"] for reply in (first, second, third)], "三页的 next_before_seq")
        assert sorted(seqs for page in pages for seqs in page) == [1, 2, 3, 4, 5], _describe("AC-TR-10", "5 轮、limit=2", {1, 2, 3, 4, 5}, {seqs for page in pages for seqs in page}, "三页 round_seq 的并集")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_10_长历史逐页翻完无重无漏(self) -> None:
        """D1 §六「网络」维度（长历史按需分页）：跟着 next_before_seq 一页页翻到头，不重不漏。"""
        # --- 输入数据 ---
        db = _single_pipeline(_history_steps(12))
        stub = _DbRead(db)
        before = db.fingerprint()

        # --- 执行 ---
        pages: list[list[int]] = []
        before_seq: int | None = None
        for _ in range(10):  # 上限 10 页，防翻页死循环
            body = _ok(_rounds(stub, before_seq=before_seq, limit=5), "AC-TR-10", "12 轮，limit=5", stub)
            pages.append(sorted((record["round_seq"] for record in body["rounds"]), reverse=True))
            before_seq = body["next_before_seq"]
            if before_seq is None:
                break

        # --- 输出断言 ---
        every_round = [1 + 3 * index for index in range(12)]  # 每轮三条 trace，首条 prepare 的 seq
        assert before_seq is None, _describe("AC-TR-10", "12 轮，limit=5", "翻到头时 next_before_seq 为 null", before_seq, "最后一页的 next_before_seq")
        assert pages == [[34, 31, 28, 25, 22], [19, 16, 13, 10, 7], [4, 1]], _describe("AC-TR-10", "12 轮，limit=5", [[34, 31, 28, 25, 22], [19, 16, 13, 10, 7], [4, 1]], pages, "逐页的 round_seq（降序排列）")
        assert sorted(seq for page in pages for seq in page) == every_round, _describe("AC-TR-10", "12 轮，limit=5", every_round, sorted(seq for page in pages for seq in page), "各页 round_seq 的并集（无重不漏）")

        # --- 副作用断言 ---
        # 无副作用：只读端点不写库。观测接口是临时库的全库指纹，三次翻页前后相等。
        assert db.fingerprint() == before, _describe("AC-TR-10", "逐页翻完", "全库指纹不变", "全库内容变了", "临时库的 pipeline_state 与 traces 两张表")


# ══ AC-TR-11 增量游标 ════════════════════════════════════════════════════════

_DATA_KEYS = {"intervals", "summary", "pipelines"}


class TestACTR11增量游标:
    """AC-TR-11：游标与当前编码一致时短路；不一致时回完整响应；格式非法回 400。"""

    def test_AC_TR_11_游标短路与新轨迹重取(self) -> None:
        # --- 输入数据 ---
        db = _KernelDb()
        db.pipeline(_ROOT, task_id=_TASK, run_status="running")
        db.traces(_ROOT, [("run_init", _run_init(), 0), ("prepare", _prepare(), 5), ("llm", _llm(), 10)])
        stub = _DbRead(db)

        # --- 执行 ---
        first = _ok(_overview(stub), "AC-TR-11", "首次，无游标", stub)
        cursor = first["cursor"]
        unchanged = _ok(_overview(stub, cursor=cursor), "AC-TR-11", "带游标且无变化", stub)
        db.set_run_status(_ROOT, "completed")  # run_status 由 running 变 completed，没有新 trace
        after_status = _ok(_overview(stub, cursor=cursor), "AC-TR-11", "run_status 变了但没有新 trace", stub)
        db.traces(_ROOT, [("post", {"core_type": "llm_call"}, 5)])  # 追加一条 trace
        after_trace = _ok(_overview(stub, cursor=after_status["cursor"]), "AC-TR-11", "追加一条 trace 后带旧游标", stub)
        invalid = _overview(stub, cursor="not-a-cursor")
        with pytest.raises(ValueError):  # noqa: PT011 - 错误消息不属于契约，不匹配文案
            core.parse_cursor("not-a-cursor")

        # --- 输出断言 ---
        assert cursor == f"{_ROOT}:2:running", _describe("AC-TR-11", "首次，无游标", f"{_ROOT}:2:running", cursor, "overview.cursor（方案 §3.2 的形态）")
        assert (first["unchanged"], set(_DATA_KEYS) <= set(first)) == (False, True), _describe("AC-TR-11", "首次，无游标", "(False, 含 intervals、summary、pipelines)", (first["unchanged"], set(_DATA_KEYS) <= set(first)), "首次响应的 unchanged 与字段")
        assert (unchanged["unchanged"], set(_DATA_KEYS).isdisjoint(unchanged), unchanged.get("cursor")) == (True, True, cursor), _describe("AC-TR-11", "带游标且无变化", "(True, 不含 intervals、summary、pipelines, 游标原样)", (unchanged["unchanged"], set(_DATA_KEYS).isdisjoint(unchanged), unchanged.get("cursor")), "第 2 次响应")
        assert (after_status["unchanged"], set(_DATA_KEYS) <= set(after_status), after_status["cursor"]) == (False, True, f"{_ROOT}:2:completed"), _describe("AC-TR-11", "run_status 变了但没有新 trace", "(False, 含三个字段, 新游标)", (after_status["unchanged"], set(_DATA_KEYS) <= set(after_status), after_status["cursor"]), "第 3 次响应")
        assert (after_trace["unchanged"], set(_DATA_KEYS) <= set(after_trace), after_trace["cursor"]) == (False, True, f"{_ROOT}:3:completed"), _describe("AC-TR-11", "追加一条 trace 后带旧游标", "(False, 含三个字段, 新游标)", (after_trace["unchanged"], set(_DATA_KEYS) <= set(after_trace), after_trace["cursor"]), "第 4 次响应")
        assert len(after_trace["intervals"][_ROOT]) == len(after_status["intervals"][_ROOT]) + 1, _describe("AC-TR-11", "追加一条 trace 后带旧游标", "区间数多 1", len(after_trace["intervals"][_ROOT]), "overview.intervals[p] 的段数")
        _assert_error(invalid, 400, "invalid_cursor", "AC-TR-11", "游标格式非法")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库（库里的两处改动是测试自己做的夹具变更）。


# ══ AC-TR-12 进行中不计时 ════════════════════════════════════════════════════

_IN_FLIGHT: list[_Step] = [("run_init", _run_init(), 0)] + _tool_round(calls=[_BASH], gaps=(5_000, 9_000, 3_000, 2_000, 6_000, 1_000)) + [("prepare", _prepare(), 2_000), ("llm", _llm(), 7_000)]


class TestACTR12进行中不计时:
    """AC-TR-12：running 且未收尾时末区间 in_progress、无结束时刻、不进任何汇总。"""

    def test_AC_TR_12_进行中区间不计时(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # --- 输入数据 ---
        db = _KernelDb()
        db.pipeline(_ROOT, task_id=_TASK, run_status="running")
        db.traces(_ROOT, _IN_FLIGHT)
        stub = _DbRead(db)

        # --- 执行 ---
        running = _ok(_overview(stub), "AC-TR-12", "running 且末条不是 run_finalize", stub)
        intervals = running["intervals"][_ROOT]
        run = running["runs"][_ROOT][0]
        _shift_clock(monkeypatch, 3_600_000)  # fake clock 推进 3600000ms（G-8）
        an_hour_later = _ok(_overview(stub), "AC-TR-12", "fake clock 推进 3600000ms", stub)
        db.set_run_status(_ROOT, "completed")  # 同一夹具把 run_status 由 running 改为 completed
        ended = _ok(_overview(stub), "AC-TR-12", "run_status 改为 completed", stub)
        ended_intervals = ended["intervals"][_ROOT]

        # --- 输出断言 ---
        assert (intervals[-1][1], intervals[-1][3]) == ("in_progress", None), _describe("AC-TR-12", "running 且末条不是 run_finalize", ("in_progress", None), (intervals[-1][1], intervals[-1][3]), "末区间的 (category, end_ms)")
        assert [interval[0] for interval in intervals[:-1]] == list(range(1, 9)), _describe("AC-TR-12", "running 且末条不是 run_finalize", "seq 1 到 8 各一段", [interval[0] for interval in intervals[:-1]], "末区间之前的区间 seq")
        assert (run["open"], run["end_seq"], run["end_ms"], run["run_status"]) == (True, None, None, None), _describe("AC-TR-12", "running 且末条不是 run_finalize", (True, None, None, None), (run["open"], run["end_seq"], run["end_ms"], run["run_status"]), "runs[p][0] 的 (open, end_seq, end_ms, run_status)")
        _assert_summary(running["summary"]["scope"], intervals, "AC-TR-12", "running 且末条不是 run_finalize")
        assert an_hour_later["summary"] == running["summary"], _describe("AC-TR-12", "fake clock 推进 3600000ms", running["summary"], an_hour_later["summary"], "推进后的 summary")
        assert ended_intervals[:-1] == intervals[:-1], _describe("AC-TR-12", "run_status 改为 completed", intervals[:-1], ended_intervals[:-1], "除末区间外的 intervals 逐项")
        assert (ended_intervals[-1][1], ended_intervals[-1][4], ended_intervals[-1][3]) == ("idle", "interrupted", None), _describe("AC-TR-12", "run_status 改为 completed", ("idle", "interrupted", None), (ended_intervals[-1][1], ended_intervals[-1][4], ended_intervals[-1][3]), "末区间的 (category, sub, end_ms)（D1 §六「末段 run 未收尾且不在运行」）")
        assert ended["summary"] == running["summary"], _describe("AC-TR-12", "run_status 改为 completed", running["summary"], ended["summary"], "改后的 summary")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库（run_status 的改动是测试自己做的夹具变更）。


# ══ AC-TR-13 租户收窄 ════════════════════════════════════════════════════════


class TestACTR13租户收窄:
    """AC-TR-13：缺租户 403 且零查询；任务不在本租户、管道不在范围内都是 404。"""

    def test_AC_TR_13_缺租户零查询与越界任务管道(self) -> None:
        # --- 输入数据 ---
        db = _single_pipeline(_history_steps(2))
        db.pipeline("stranger", task_id="task/stranger")
        db.traces("stranger", _ONE_RUN)
        stub = _DbRead(db)

        # --- 执行 ---
        missing = _overview(stub, tenant=None)
        empty = _overview(stub, tenant="")
        calls_without_tenant = len(stub.calls)
        not_found = _overview(stub, task_id="no-such-task")
        out_of_scope = _rounds(stub, pipeline_id="stranger")
        out_of_scope_detail = _detail(stub, 1, pipeline_id="stranger")

        # --- 输出断言 ---
        _assert_error(missing, 403, "missing_tenant", "AC-TR-13", "请求头缺失")
        _assert_error(empty, 403, "missing_tenant", "AC-TR-13", "请求头为空串")
        _assert_error(not_found, 404, "task_not_found", "AC-TR-13", "本租户没有这个 task.id")
        _assert_error(out_of_scope, 404, "pipeline_not_in_scope", "AC-TR-13", "pipeline_id 不在该任务范围内")
        _assert_error(out_of_scope_detail, 404, "pipeline_not_in_scope", "AC-TR-13", "pipeline_id 不在该任务范围内（round 端点）")

        # --- 副作用断言 ---
        # 缺租户时不发任何查询。观测接口是 _DbRead.calls（库读能力的调用记录）。
        assert calls_without_tenant == 0, _describe("AC-TR-13", "请求头缺失与为空串", "库读能力的调用次数为 0", calls_without_tenant, "len(_DbRead.calls)")

    @pytest.mark.parametrize(
        ("scenario", "endpoint", "kwargs"),
        [
            pytest.param("租户缺失 + task_id 为空串 + round_seq 为 0", "round_detail", {"round_seq": 0, "task_id": "", "tenant": None}, id="缺租户加非法入参"),
            pytest.param("租户为空串 + limit 为 0", "rounds", {"limit": 0, "tenant": ""}, id="空租户加非法limit"),
        ],
    )
    def test_AC_TR_13_检查顺序_租户先于入参格式且零查询(self, scenario: str, endpoint: str, kwargs: dict[str, Any]) -> None:
        """检查顺序第一步（方案 §3.5）：租户缺失或为空先于一切入参格式错误，并且不发任何查询。"""
        # --- 输入数据 ---
        stub = _DbRead(_single_pipeline(_history_steps(2)))

        # --- 执行 ---
        reply = _ENDPOINTS[endpoint](stub, **kwargs)

        # --- 输出断言 ---
        _assert_error(reply, 403, "missing_tenant", "AC-TR-13", scenario)

        # --- 副作用断言 ---
        # 租户检查在最前，入参再非法也不发任何查询。观测接口是 _DbRead.calls（库读能力的调用记录）。
        assert stub.calls == [], _describe("AC-TR-13", scenario, "库读能力的调用次数为 0", len(stub.calls), "len(_DbRead.calls)")

    @pytest.mark.parametrize(
        ("scenario", "endpoint", "kwargs", "status", "reason"),
        [
            pytest.param("任务不存在 + 管道越界", "rounds", {"task_id": "no-such-task", "pipeline_id": "stranger"}, 404, "task_not_found", id="不存在任务加管道越界"),
            pytest.param("任务不存在 + limit 为 0", "rounds", {"task_id": "no-such-task", "limit": 0}, 400, "invalid_limit", id="不存在任务加非法limit"),
            pytest.param("管道越界 + round_seq 为 -1", "round_detail", {"round_seq": -1, "pipeline_id": "stranger"}, 400, "invalid_round_seq", id="越界管道加非法round_seq"),
            pytest.param("管道越界 + round_seq 为 0（0 格式合法）", "round_detail", {"round_seq": 0, "pipeline_id": "stranger"}, 404, "pipeline_not_in_scope", id="越界管道加零轮号"),
        ],
    )
    def test_AC_TR_13_检查顺序_入参格式先于任务与管道(self, scenario: str, endpoint: str, kwargs: dict[str, Any], status: int, reason: str) -> None:
        """检查顺序第二到四步（方案 §3.5）：入参格式 → 任务在本租户是否存在 → 管道是否在该任务范围内。一次请求同时踩中两条时只报排在前面的那条。"""
        # --- 输入数据 ---
        db = _single_pipeline(_history_steps(2))
        db.pipeline("stranger", task_id="task/stranger")  # 存在于本租户，但不在该任务范围内
        stub = _DbRead(db)

        # --- 执行 ---
        reply = _ENDPOINTS[endpoint](stub, **kwargs)

        # --- 输出断言 ---
        _assert_error(reply, status, reason, "AC-TR-13", scenario)

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    @pytest.mark.parametrize(
        ("scenario", "kwargs", "status", "reason"),
        [
            pytest.param("租户缺失 + 库读能力未注入", {"tenant": None}, 403, "missing_tenant", id="缺租户加存储未注入"),
            pytest.param("limit 为 0 + 库读能力未注入", {"limit": 0}, 400, "invalid_limit", id="非法入参加存储未注入"),
        ],
    )
    def test_AC_TR_13_检查顺序_租户与入参先于存储可用性(self, scenario: str, kwargs: dict[str, Any], status: int, reason: str) -> None:
        """检查顺序（方案 §3.5，裁定 R-12）：租户（第 1 步）与入参格式（第 2 步）先于存储可用性
        （第 3 步）——库读能力未注入（db_read 为 None）时前两步照常判定。"""
        # --- 执行 ---
        reply = _rounds(None, **kwargs)

        # --- 输出断言 ---
        _assert_error(reply, status, reason, "AC-TR-13", scenario)

        # --- 副作用断言 ---
        # 无副作用：前两步不发查询；此处的存储替身是 None（「未注入」的形态），无可观测调用面。

    @pytest.mark.parametrize("tenant", [None, ""], ids=["请求头缺失", "请求头为空串"])
    @pytest.mark.parametrize("endpoint", sorted(_ENDPOINTS))
    def test_AC_TR_13_边界_缺租户或空租户时三个端点均零查询(self, endpoint: str, tenant: Any) -> None:
        # --- 输入数据 ---
        stub = _DbRead(_single_pipeline(_history_steps(2)))

        # --- 执行 ---
        reply = _ENDPOINTS[endpoint](stub, tenant=tenant)

        # --- 输出断言 ---
        _assert_error(reply, 403, "missing_tenant", "AC-TR-13", f"{endpoint}，租户 {tenant!r}")

        # --- 副作用断言 ---
        assert stub.calls == [], _describe("AC-TR-13", f"{endpoint}，租户 {tenant!r}", "库读能力的调用次数为 0", len(stub.calls), "len(_DbRead.calls)")

    def test_AC_TR_13_边界_他租户的任务对本租户不可见(self) -> None:
        # --- 输入数据 ---
        db = _KernelDb()
        db.pipeline("alien", task_id=_TASK, tenant=_OTHER_TENANT)
        db.traces("alien", _ONE_RUN, tenant=_OTHER_TENANT)
        stub = _DbRead(db, tenant=_TENANT)

        # --- 执行 ---
        alien_task = _overview(stub, task_id=_TASK)
        alien_pipeline = _rounds(stub, pipeline_id="alien")

        # --- 输出断言 ---
        _assert_error(alien_task, 404, "task_not_found", "AC-TR-13", "同一个 task.id 只存在于别的租户")
        # 检查顺序（方案 §3.5）：任务在本租户不存在先于管道范围检查，所以 rounds 报的是 task_not_found。
        _assert_error(alien_pipeline, 404, "task_not_found", "AC-TR-13", "管道只存在于别的租户")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_13_边界_特殊字符任务ID只作绑定参数(self) -> None:
        """D1 §六「字符串」维度：含引号、分号、反斜杠的 task_id 只作为绑定参数；存在的 id 正常返回。"""
        # --- 输入数据 ---
        odd_id = 't\'x;y\\z"q'
        db = _KernelDb()
        db.pipeline("odd", task_id=odd_id)
        db.traces("odd", _ONE_RUN)
        stub = _DbRead(db)

        # --- 执行 ---
        found = _ok(_overview(stub, task_id=odd_id), "AC-TR-13", "task_id 含引号、分号、反斜杠", stub)
        injected = _overview(stub, task_id="x' OR '1'='1")

        # --- 输出断言 ---
        assert [item["pipeline_id"] for item in found["pipelines"]] == ["odd"], _describe("AC-TR-13", "task_id 含引号、分号、反斜杠", ["odd"], [item["pipeline_id"] for item in found["pipelines"]], "overview.pipelines[*].pipeline_id")
        _assert_error(injected, 404, "task_not_found", "AC-TR-13", "task_id 是一段拼接注入")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。


# ══ AC-TR-14 失败不降级成空数据 ══════════════════════════════════════════════

_FAILURES = (
    ("库读能力未注入", "storage_unavailable"),
    ("库读调用抛错", "storage_error"),
    ("返回信封状态不是 200", "storage_error"),
)


def _broken_db_read(mode: str) -> Any:
    if mode == "库读能力未注入":
        return None
    if mode == "库读调用抛错":
        return _DbRead(_KernelDb(), fail=RuntimeError("库读通道异常"))
    return _DbRead(_KernelDb(), envelope={"status": 500, "error": {"code": "DB_READ_FAILED", "message": "库内部错误"}})


class TestACTR14失败不降级成空数据:
    """AC-TR-14：库读不可用或出错时显式回 503，不回 200 加空数据。"""

    @pytest.mark.parametrize(("mode", "reason"), [pytest.param(mode, reason, id=mode) for mode, reason in _FAILURES])
    @pytest.mark.parametrize("endpoint", sorted(_ENDPOINTS))
    def test_AC_TR_14_存储故障显式报错不回空(self, endpoint: str, mode: str, reason: str) -> None:
        # --- 输入数据 ---
        stub = _broken_db_read(mode)

        # --- 执行 ---
        reply = _ENDPOINTS[endpoint](stub)

        # --- 输出断言 ---
        _assert_error(reply, 503, reason, "AC-TR-14", f"{endpoint}，{mode}")
        assert {"intervals", "rounds", "summary"}.isdisjoint(reply.body), _describe("AC-TR-14", f"{endpoint}，{mode}", "响应体不含 intervals、rounds、summary", sorted(reply.body), "响应体的顶层键")
        assert reply.body["error"]["code"] == "503", _describe("AC-TR-14", f"{endpoint}，{mode}", "503（状态码的字符串形式）", reply.body["error"].get("code"), "error.code")

        # --- 副作用断言 ---
        # 无副作用：失败路径不写库，也不回空数据。

    def test_AC_TR_14_检查顺序_存储错误发生在第一次真正查询处(self) -> None:
        """裁定 R-12：库读调用抛错发生在第一次真正查询处，先于任务存在检查——
        「任务不存在 + 库读抛错」返回 503 storage_error，不返回 404。"""
        # --- 输入数据 ---
        stub = _DbRead(_single_pipeline(_history_steps(2)), fail=RuntimeError("库读通道异常"))

        # --- 执行 ---
        reply = _overview(stub, task_id="no-such-task")

        # --- 输出断言 ---
        _assert_error(reply, 503, "storage_error", "AC-TR-14", "任务不存在 + 库读调用抛错")
        assert {"intervals", "rounds", "summary"}.isdisjoint(reply.body), _describe("AC-TR-14", "任务不存在 + 库读调用抛错", "响应体不含 intervals、rounds、summary", sorted(reply.body), "响应体的顶层键")

        # --- 副作用断言 ---
        # 无副作用：失败路径不写库，也不回空数据。


# ══ AC-TR-15 输入校验 ══════════════════════════════════════════════════════════

_INVALID_INPUTS = [
    pytest.param("overview", {"task_id": None}, "invalid_task_id", id="task_id缺失"),
    pytest.param("overview", {"task_id": ""}, "invalid_task_id", id="task_id空串"),
    pytest.param("overview", {"task_id": "x" * 129}, "invalid_task_id", id="task_id长度129"),
    pytest.param("overview", {"task_id": "ab\x00cd"}, "invalid_task_id", id="task_id含NUL"),
    pytest.param("overview", {"task_id": "ab\x1fcd"}, "invalid_task_id", id="task_id含C0控制字符"),
    pytest.param("rounds", {"limit": 0}, "invalid_limit", id="limit为0"),
    pytest.param("rounds", {"limit": 201}, "invalid_limit", id="limit为201"),
    pytest.param("rounds", {"limit": -1}, "invalid_limit", id="limit为负"),
    pytest.param("rounds", {"limit": "abc"}, "invalid_limit", id="limit非整数串"),
    pytest.param("rounds", {"limit": 2.5}, "invalid_limit", id="limit非整数"),
    pytest.param("rounds", {"pipeline_id": None}, "invalid_pipeline_id", id="pipeline_id缺失"),
    pytest.param("rounds", {"pipeline_id": ""}, "invalid_pipeline_id", id="pipeline_id空串"),
    pytest.param("rounds", {"pipeline_id": "x" * 129}, "invalid_pipeline_id", id="pipeline_id长度129"),
    pytest.param("rounds", {"pipeline_id": "ab\x00cd"}, "invalid_pipeline_id", id="pipeline_id含NUL"),
    pytest.param("rounds", {"pipeline_id": "ab\x1fcd"}, "invalid_pipeline_id", id="pipeline_id含C0控制字符"),
    pytest.param("rounds", {"before_seq": -1}, "invalid_before_seq", id="before_seq为负"),
    pytest.param("rounds", {"before_seq": "abc"}, "invalid_before_seq", id="before_seq非整数串"),
    pytest.param("rounds", {"before_seq": 1.5}, "invalid_before_seq", id="before_seq非整数"),
]


class TestACTR15输入校验:
    """AC-TR-15：task_id、limit、before_seq 的非法取值一律 400 并给出对应的 reason。"""

    @pytest.mark.parametrize(("endpoint", "kwargs", "reason"), _INVALID_INPUTS)
    def test_AC_TR_15_入参非法八组(self, endpoint: str, kwargs: dict[str, Any], reason: str) -> None:
        # --- 输入数据 ---
        stub = _DbRead(_single_pipeline(_history_steps(3)))

        # --- 执行 ---
        reply = _INPUT_ENDPOINTS[endpoint](stub, **kwargs)

        # --- 输出断言 ---
        _assert_error(reply, 400, reason, "AC-TR-15", f"{endpoint} {kwargs}")

        # --- 副作用断言 ---
        # 无副作用：校验失败不写库。

    def test_AC_TR_15_边界_上限内的入参均返回200(self) -> None:
        """D1 §六「数值」维度：limit 取 1 与 200 均返回 200；task_id 长度恰为 128 合法；before_seq 为 0 合法。"""
        # --- 输入数据 ---
        db = _single_pipeline(_history_steps(3))
        long_id = "t" * 128
        db.pipeline("wide", task_id=long_id)
        stub = _DbRead(db)

        # --- 执行 ---
        wide = _ok(_overview(stub, task_id=long_id), "AC-TR-15", "task_id 长度 128", stub)
        smallest = _ok(_rounds(stub, limit=1), "AC-TR-15", "limit=1", stub)
        largest = _ok(_rounds(stub, limit=200), "AC-TR-15", "limit=200", stub)
        as_text = _ok(_rounds(stub, limit="2"), "AC-TR-15", "limit 为数字字符串 2（G-3）", stub)
        zero = _ok(_rounds(stub, before_seq=0), "AC-TR-15", "before_seq=0", stub)

        # --- 输出断言 ---
        assert [item["pipeline_id"] for item in wide["pipelines"]] == ["wide"], _describe("AC-TR-15", "task_id 长度 128", ["wide"], [item["pipeline_id"] for item in wide["pipelines"]], "overview.pipelines[*].pipeline_id")
        assert (len(smallest["rounds"]), len(largest["rounds"]), len(as_text["rounds"]), len(zero["rounds"])) == (1, 3, 2, 0), _describe("AC-TR-15", "limit 取 1、200、字符串 2 与 before_seq=0", (1, 3, 2, 0), (len(smallest["rounds"]), len(largest["rounds"]), len(as_text["rounds"]), len(zero["rounds"])), "四次的轮数")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。


# ══ AC-TR-16 分类单源 ════════════════════════════════════════════════════════

_CORE_IMPORT_WHITELIST = {"__future__", "collections", "dataclasses", "datetime", "json", "math", "re", "typing"}
_RULE_FUNCTIONS = ("classify_intervals", "group_rounds", "summarize")
_EXPECTED_CLOSED_SETS: dict[str, set[str]] = {
    "CATEGORIES": {"llm_call", "tool_exec", "human_wait", "framework", "idle", "in_progress"},
    "IDLE_REASONS": {"completed", "failed", "suspended", "cancelled", "interrupted", "unknown"},
    "ROUND_KINDS": {"round", "round_no_output"},
    "ROUND_FLAGS": {"dispatch", "input_before", "waits_human", "tool_fail_streak", "llm_fail_streak", "stop_reason"},
}
_EXPECTED_PARAMETERS: dict[str, list[str]] = {
    "parse_created_at": ["text"],
    "classify_intervals": ["traces", "run_status"],
    "group_rounds": ["traces", "interval_result"],
    "summarize": ["intervals", "tokens"],
    "build_cursor": ["pipeline_states"],
    "parse_cursor": ["cursor"],
    "diff_todo_text": ["old_text", "new_text"],
    "fetch_task_pipeline": ["db_read", "tenant", "task_id"],
    "fetch_children": ["db_read", "tenant", "parent"],
    "fetch_pipeline_fields": ["db_read", "tenant", "pipeline_ids"],
    "fetch_earliest_trace_ms": ["db_read", "tenant"],
    "fetch_skeleton": ["db_read", "tenant", "pipeline_id", "from_seq"],
    "fetch_last_seq": ["db_read", "tenant", "pipeline_id"],
    "fetch_round_window": ["db_read", "tenant", "pipeline_id", "lo", "hi", "caps"],
    "overview": ["db_read", "tenant", "task_id", "cursor"],
    "rounds": ["db_read", "tenant", "task_id", "pipeline_id", "before_seq", "limit"],
    "round_detail": ["db_read", "tenant", "task_id", "pipeline_id", "round_seq"],
}


def _parameters(function: Any) -> list[str]:
    return list(inspect.signature(function).parameters)


def _imported_roots(tree: ast.Module) -> set[str]:
    """模块里全部 import 语句（含函数体内的）的顶层模块名；相对导入单独标记。"""
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            roots.add(f"<相对导入 level={node.level}>" if node.level else (node.module or "").split(".")[0])
    return roots


def _plugin_code_files() -> list[Path]:
    """插件目录下的非测试 .py 文件（AC-TR-16 单源断言的范围，Amd-2 裁定 R-2）。"""
    return sorted(path for path in _PLUGIN_DIR.glob("*.py") if not path.name.startswith("test_"))


def _rule_functions_defined(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return sorted(node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in _RULE_FUNCTIONS)


class TestACTR16分类单源:
    """AC-TR-16：分类、聚合、汇总各只有一个实现且都在 trajectory_core.py；该模块只依赖白名单内的标准库。"""

    def test_AC_TR_16_规则单源且纯函数(self) -> None:
        # --- 输入数据 ---
        core_tree = ast.parse(_CORE_PATH.read_text(encoding="utf-8"))
        imported = _imported_roots(core_tree)
        defined_in_core = Counter(node.name for node in core_tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
        defined_elsewhere = {path.name: _rule_functions_defined(path) for path in _plugin_code_files() if path != _CORE_PATH}
        # Amd-3 裁定 R-19②：单源断言基于文件系统统计（git grep 只看已跟踪文件，实现方提交前会红）；
        # 范围仍是插件目录下的非测试 Python 文件（裁定 R-2），语义不变：有命中的文件恰好一个且指向单源模块。
        hit_files: dict[str, int] = {}
        for path in _plugin_code_files():
            hits = sum(1 for line in path.read_text(encoding="utf-8").splitlines() if "llm_tool_share" in line)
            if hits:
                hit_files[path.relative_to(_PLUGIN_DIR).as_posix()] = hits

        # --- 执行 ---
        rule_counts = {name: defined_in_core[name] for name in _RULE_FUNCTIONS}

        # --- 输出断言 ---
        assert rule_counts == dict.fromkeys(_RULE_FUNCTIONS, 1), _describe("AC-TR-16", "三条规则函数", dict.fromkeys(_RULE_FUNCTIONS, 1), rule_counts, "trajectory_core.py 模块级的函数定义次数")
        assert {name: names for name, names in defined_elsewhere.items() if names} == {}, _describe("AC-TR-16", "三条规则函数", "插件其余模块不定义这三个函数", {name: names for name, names in defined_elsewhere.items() if names}, "其余 .py 文件里的同名函数定义")
        assert imported <= _CORE_IMPORT_WHITELIST, _describe("AC-TR-16", "trajectory_core.py 的 import", sorted(_CORE_IMPORT_WHITELIST), sorted(imported), "AST 扫描到的顶层模块名")
        assert list(hit_files) == ["trajectory_core.py"], _describe("AC-TR-16", "含 llm_tool_share 的非测试 Python 文件（文件系统统计，裁定 R-19②）", ["trajectory_core.py"], hit_files, "有命中的文件（G-9：只判文件唯一与指向，不断言模块内的命中行数）")

        # --- 副作用断言 ---
        # 无副作用：只读源码文件。

    def test_AC_TR_16_四个闭集与函数签名与方案一致(self) -> None:
        """方案 §4.1 的四个闭集与 §8.1 的函数签名（批 1 的验收判据：三个函数存在且形参与 §8.1 一致）。"""
        # --- 输入数据 ---
        closed = {"CATEGORIES": core.CATEGORIES, "IDLE_REASONS": core.IDLE_REASONS, "ROUND_KINDS": core.ROUND_KINDS, "ROUND_FLAGS": core.ROUND_FLAGS}
        signatures = {
            "parse_created_at": _parameters(core.parse_created_at),
            "classify_intervals": _parameters(core.classify_intervals),
            "group_rounds": _parameters(core.group_rounds),
            "summarize": _parameters(core.summarize),
            "build_cursor": _parameters(core.build_cursor),
            "parse_cursor": _parameters(core.parse_cursor),
            "diff_todo_text": _parameters(core.diff_todo_text),
            "fetch_task_pipeline": _parameters(queries.fetch_task_pipeline),
            "fetch_children": _parameters(queries.fetch_children),
            "fetch_pipeline_fields": _parameters(queries.fetch_pipeline_fields),
            "fetch_earliest_trace_ms": _parameters(queries.fetch_earliest_trace_ms),
            "fetch_skeleton": _parameters(queries.fetch_skeleton),
            "fetch_last_seq": _parameters(queries.fetch_last_seq),
            "fetch_round_window": _parameters(queries.fetch_round_window),
            "overview": _parameters(service.overview),
            "rounds": _parameters(service.rounds),
            "round_detail": _parameters(service.round_detail),
        }
        is_coroutine = {
            "fetch_task_pipeline": inspect.iscoroutinefunction(queries.fetch_task_pipeline),
            "fetch_children": inspect.iscoroutinefunction(queries.fetch_children),
            "fetch_pipeline_fields": inspect.iscoroutinefunction(queries.fetch_pipeline_fields),
            "fetch_earliest_trace_ms": inspect.iscoroutinefunction(queries.fetch_earliest_trace_ms),
            "fetch_skeleton": inspect.iscoroutinefunction(queries.fetch_skeleton),
            "fetch_last_seq": inspect.iscoroutinefunction(queries.fetch_last_seq),
            "fetch_round_window": inspect.iscoroutinefunction(queries.fetch_round_window),
            "overview": inspect.iscoroutinefunction(service.overview),
            "rounds": inspect.iscoroutinefunction(service.rounds),
            "round_detail": inspect.iscoroutinefunction(service.round_detail),
        }

        # --- 执行 ---
        closed_view = {name: (isinstance(value, tuple), isinstance(value, tuple) and len(set(value)) == len(value), set(value) if isinstance(value, tuple) else None) for name, value in closed.items()}

        # --- 输出断言 ---
        assert closed_view == {name: (True, True, members) for name, members in _EXPECTED_CLOSED_SETS.items()}, _describe("AC-TR-16", "四个闭集", _EXPECTED_CLOSED_SETS, closed_view, "trajectory_core 的 CATEGORIES、IDLE_REASONS、ROUND_KINDS、ROUND_FLAGS（是否元组、有无重复、取值）")
        assert signatures == _EXPECTED_PARAMETERS, _describe("AC-TR-16", "§8.1 的函数签名", _EXPECTED_PARAMETERS, signatures, "各函数的形参名（按顺序）")
        assert set(is_coroutine.values()) == {True}, _describe("AC-TR-16", "§8.1 的异步函数", "全是协程函数", is_coroutine, "fetch_* 与三个用例函数是否 async")

        # --- 副作用断言 ---
        # 无副作用：只读的反射检查。


# ══ AC-TR-18 轮号的两种错误 ══════════════════════════════════════════════════

# 一段 run 里一轮带工具调用的轮：seq 0 run_init、1 prepare、2 llm、3 post、4 tool_input、5 tool_exec、6 post、7 run_finalize。
_ONE_TOOL_RUN: list[_Step] = [("run_init", _run_init(), 0)] + _tool_round(calls=[_BASH]) + [("run_finalize", _finalize(), 0)]
_RECORD_DATA_KEYS = {"pipeline_id", "round_seq", "run_index", "start_ms", "end_ms", "kind", "narration", "tools", "usage", "timing", "flags", "context_chars"}


class TestACTR18轮号的两种错误:
    """AC-TR-18：round_seq 不是正整数 → 400 invalid_round_seq；格式合法但不对应任何一轮 → 404 round_not_found。"""

    @pytest.mark.parametrize(
        ("scenario", "round_seq"),
        [
            pytest.param("round_seq 缺失", None, id="缺失"),
            pytest.param("round_seq 为空串", "", id="空串"),
            pytest.param("round_seq 为负数", -1, id="为负"),
            pytest.param("round_seq 不是整数", 2.5, id="非整数"),
            pytest.param("round_seq 是非数字串", "abc", id="非数字串"),
            pytest.param("round_seq 带正负号", "+1", id="带正负号"),
            pytest.param("round_seq 带空白", " 1", id="带空白"),
        ],
    )
    def test_AC_TR_18_round_seq不是非负整数回400invalid_round_seq(self, scenario: str, round_seq: Any) -> None:
        """Amd-3 裁定 R-20：合法形态是「非负整数」（0 合法），由 Amd-2 裁定 R-4 的「正整数」更正——
        traces 的 seq 从 0 起，快照里有首条 trace 是 llm 的管道其首轮 round_seq 为 0，按「正整数」
        这些轮取不到详情；用例名随口径由「不是正整数」改名。数字串口径见裁定 R-14：只接受纯数字串，
        带正负号与带空白都不算。"""
        # --- 输入数据 ---
        stub = _DbRead(_single_pipeline(_ONE_TOOL_RUN))

        # --- 执行 ---
        reply = _detail(stub, round_seq)

        # --- 输出断言 ---
        _assert_error(reply, 400, "invalid_round_seq", "AC-TR-18", scenario)
        assert _RECORD_DATA_KEYS.isdisjoint(reply.body), _describe("AC-TR-18", scenario, "响应体里没有轮记录的数据字段", sorted(reply.body), "round 响应体的顶层键")

        # --- 副作用断言 ---
        # 无副作用：校验失败不写库。

    @pytest.mark.parametrize(
        ("scenario", "round_seq"),
        [
            pytest.param("seq 0 是非负整数，但这段 run 的轮首是 seq 1", 0, id="为零"),
            pytest.param("seq 存在，但它是这一轮里的 llm，不是轮首", 2, id="轮内的llm"),
            pytest.param("seq 存在，但它是 run_finalize", 7, id="run_finalize"),
            pytest.param("seq 恰好比末条 trace 大 1", 8, id="越过末条一条"),
            pytest.param("seq 远大于末条 trace", 10_000, id="远大于末条"),
        ],
    )
    def test_AC_TR_18_round_seq不对应任何一轮回404round_not_found(self, scenario: str, round_seq: int) -> None:
        # --- 输入数据 ---
        stub = _DbRead(_single_pipeline(_ONE_TOOL_RUN))

        # --- 执行 ---
        reply = _detail(stub, round_seq)
        found = _ok(_detail(stub, 1), "AC-TR-18", "对照：同一夹具的轮首 seq 1", stub)

        # --- 输出断言 ---
        _assert_error(reply, 404, "round_not_found", "AC-TR-18", scenario)
        assert _RECORD_DATA_KEYS.isdisjoint(reply.body), _describe("AC-TR-18", scenario, "响应体里没有轮记录的数据字段", sorted(reply.body), "round 响应体的顶层键")
        assert (found["round_seq"], found["kind"]) == (1, "round"), _describe("AC-TR-18", scenario, (1, "round"), (found.get("round_seq"), found.get("kind")), "对照：这段 run 的一轮的 (round_seq, kind)，404 不是因为夹具里没有轮")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_18_边界_没有prepare的遗留形态轮号取首条llm的seq(self) -> None:
        """方案 §3.3：round_seq 是该轮首条 prepare 的 seq；没有 prepare 的遗留形态取首条 llm 的 seq。"""
        # --- 输入数据 ---
        steps: list[_Step] = [("run_init", _run_init(), 0), ("llm", _llm(), 5_000), ("post", {"core_type": "llm_call"}, 1_000), ("run_finalize", _finalize(), 0)]
        stub = _DbRead(_single_pipeline(steps))

        # --- 执行 ---
        listed = _records(_ok(_rounds(stub, limit=100), "AC-TR-18", "没有 prepare 的遗留形态", stub))
        detailed = _ok(_detail(stub, 1), "AC-TR-18", "没有 prepare 的遗留形态", stub)
        post_seq = _detail(stub, 2)

        # --- 输出断言 ---
        assert sorted(listed) == [1], _describe("AC-TR-18", "没有 prepare 的遗留形态", [1], sorted(listed), "rounds 响应里各轮的 round_seq")
        assert (detailed["round_seq"], detailed["usage"]["model"]) == (1, "m-a"), _describe("AC-TR-18", "没有 prepare 的遗留形态", (1, "m-a"), (detailed.get("round_seq"), (detailed.get("usage") or {}).get("model")), "round 响应的 (round_seq, usage.model)")
        _assert_error(post_seq, 404, "round_not_found", "AC-TR-18", "遗留形态：seq 2 是这一轮里的 post，不是轮首")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_18_边界_首条trace是llm的管道轮号0能取到详情(self) -> None:
        """Amd-3 裁定 R-20：traces 的 seq 从 0 起，首条 trace 是 llm（没有 run_init）的遗留管道
        其首轮 round_seq 为 0——0 必须能取到详情；对照：首轮 round_seq 为 1 的管道取 0 回 404。"""
        # --- 输入数据 ---
        legacy_stub = _DbRead(_single_pipeline([("llm", _llm(), 5_000), ("post", {"core_type": "llm_call"}, 1_000), ("run_finalize", _finalize(), 0)]))
        normal_stub = _DbRead(_single_pipeline(_ONE_TOOL_RUN))

        # --- 执行 ---
        listed = _records(_ok(_rounds(legacy_stub, limit=100), "AC-TR-18", "首条 trace 是 llm 的遗留管道", legacy_stub))
        detailed = _ok(_detail(legacy_stub, 0), "AC-TR-18", "首条 trace 是 llm 的遗留管道", legacy_stub)
        zero_on_normal = _detail(normal_stub, 0)

        # --- 输出断言 ---
        assert sorted(listed) == [0], _describe("AC-TR-18", "首条 trace 是 llm 的遗留管道", [0], sorted(listed), "rounds 响应里各轮的 round_seq（首条 llm 的 seq 是 0）")
        assert (detailed["round_seq"], detailed["usage"]["model"]) == (0, "m-a"), _describe("AC-TR-18", "首条 trace 是 llm 的遗留管道，round 取 0", (0, "m-a"), (detailed.get("round_seq"), (detailed.get("usage") or {}).get("model")), "round 响应的 (round_seq, usage.model)")
        _assert_error(zero_on_normal, 404, "round_not_found", "AC-TR-18", "对照：首轮 round_seq 为 1 的管道取 0")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

# ══ AC-TR-19 轮次耗时 ════════════════════════════════════════════════════════

# 一轮的六个间隔：prepare 2000、llm 9000、首条 post 3000、tool_input 1000、tool_exec 30000、结果 post 500。
_HUMAN_ROUND_GAPS = (2_000, 9_000, 3_000, 1_000, 30_000, 500)


class TestACTR19轮次耗时:
    """AC-TR-19：轮记录的 timing 七个键恒在；等待人工的段计入 human_wait_ms、不进 tool_exec_ms；缺的段为 null。"""

    @pytest.mark.parametrize(
        ("scenario", "calls", "expected"),
        [
            pytest.param("只含一个 human_interaction 调用", [_HUMAN], {"tool_exec_ms": None, "human_wait_ms": 30_000}, id="单列"),
            pytest.param("同批含 human_interaction 与 bash", [_BASH, _HUMAN], {"tool_exec_ms": None, "human_wait_ms": 30_000}, id="同批混合"),
            pytest.param("对照：批里只有 bash", [_BASH], {"tool_exec_ms": 30_000, "human_wait_ms": None}, id="对照bash"),
        ],
    )
    def test_AC_TR_19_等待人工段计入human_wait_ms且不进tool_exec_ms(self, scenario: str, calls: list[dict[str, Any]], expected: dict[str, Any]) -> None:
        # --- 输入数据 ---
        steps = [("run_init", _run_init(), 0)] + _tool_round(calls=calls, gaps=_HUMAN_ROUND_GAPS) + [("run_finalize", _finalize(), 500)]
        stub = _DbRead(_single_pipeline(steps))
        wanted = {"prepare_ms": 2_000, "llm_ms": 9_000, "post_ms": 3_000, "tool_input_ms": 1_000, "result_post_ms": 500, **expected}

        # --- 执行 ---
        listed = _records(_ok(_rounds(stub, limit=100), "AC-TR-19", scenario, stub))[1]
        detailed = _ok(_detail(stub, 1), "AC-TR-19", scenario, stub)

        # --- 输出断言 ---
        assert listed["timing"] == wanted, _describe("AC-TR-19", scenario, wanted, listed.get("timing"), "rounds 响应第 1 轮的 timing")
        assert detailed["timing"] == wanted, _describe("AC-TR-19", scenario, wanted, detailed.get("timing"), "round 响应的 timing")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_19_各轮耗时相加等于该管道汇总的工具与等待人工(self) -> None:
        """轮级 timing 与汇总对得上：各轮 tool_exec_ms 之和等于汇总 tool_ms，各轮 human_wait_ms 之和等于汇总 human_wait_ms。"""
        # --- 输入数据 ---
        # 一段 run 里四轮：bash、只等人、同批混合、bash；四轮 tool_exec 的间隔互不相同。
        rounds = [
            _tool_round(calls=[_BASH], gaps=(1_000, 2_000, 3_000, 4_000, 5_000, 6_000)),
            _tool_round(calls=[_HUMAN], gaps=(1_000, 2_000, 3_000, 4_000, 50_000, 6_000)),
            _tool_round(calls=[_BASH, _HUMAN], gaps=(1_000, 2_000, 3_000, 4_000, 7_000, 6_000)),
            _tool_round(calls=[_BASH], gaps=(1_000, 2_000, 3_000, 4_000, 11_000, 6_000)),
        ]
        steps = [("run_init", _run_init(), 0)] + [step for each in rounds for step in each] + [("run_finalize", _finalize(), 1_000)]
        stub = _DbRead(_single_pipeline(steps))
        first_seqs = (1, 7, 13, 19)  # 每轮六条 trace；四个轮首 prepare 的 seq

        # --- 执行 ---
        records = _records(_ok(_rounds(stub, limit=100), "AC-TR-19", "四轮相加", stub))
        by_pipeline = _ok(_overview(stub), "AC-TR-19", "四轮相加", stub)["summary"]["by_pipeline"][_ROOT]
        per_round = [(records[seq]["timing"]["tool_exec_ms"], records[seq]["timing"]["human_wait_ms"]) for seq in first_seqs]
        summed = {name: sum(records[seq]["timing"][name] or 0 for seq in first_seqs) for name in ("tool_exec_ms", "human_wait_ms")}

        # --- 输出断言 ---
        assert per_round == [(5_000, None), (None, 50_000), (None, 7_000), (11_000, None)], _describe("AC-TR-19", "四轮相加", [(5_000, None), (None, 50_000), (None, 7_000), (11_000, None)], per_round, "四轮各自的 (tool_exec_ms, human_wait_ms)")
        assert summed == {"tool_exec_ms": 16_000, "human_wait_ms": 57_000}, _describe("AC-TR-19", "四轮相加", {"tool_exec_ms": 16_000, "human_wait_ms": 57_000}, summed, "四轮 timing 相加")
        assert (by_pipeline["tool_ms"], by_pipeline["human_wait_ms"]) == (16_000, 57_000), _describe("AC-TR-19", "四轮相加", (16_000, 57_000), (by_pipeline["tool_ms"], by_pipeline["human_wait_ms"]), "summary.by_pipeline[p] 的 (tool_ms, human_wait_ms)")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_19_七段耗时逐段取值缺失段为null零长段为0(self) -> None:
        # --- 输入数据 ---
        # 一段 run 里两轮：带工具调用的一轮（tool_input 与前一条 trace 时刻相同，时长 0；seq 1 到 6）、不带工具调用的一轮（seq 7 到 9）。
        tooled = _tool_round(calls=[_BASH], gaps=(2_000, 9_000, 3_000, 0, 4_000, 500))
        plain = _llm_round(gaps=(7_000, 8_000, 6_000))
        stub = _DbRead(_single_pipeline([("run_init", _run_init(), 0)] + tooled + plain + [("run_finalize", _finalize(), 0)]))
        expected = {
            1: {"prepare_ms": 2_000, "llm_ms": 9_000, "post_ms": 3_000, "tool_input_ms": 0, "tool_exec_ms": 4_000, "human_wait_ms": None, "result_post_ms": 500},
            7: {"prepare_ms": 7_000, "llm_ms": 8_000, "post_ms": 6_000, "tool_input_ms": None, "tool_exec_ms": None, "human_wait_ms": None, "result_post_ms": None},
        }

        # --- 执行 ---
        listed = {seq: record["timing"] for seq, record in _records(_ok(_rounds(stub, limit=100), "AC-TR-19", "带工具与不带工具两轮", stub)).items()}
        detailed = {seq: _ok(_detail(stub, seq), "AC-TR-19", "带工具与不带工具两轮", stub)["timing"] for seq in (1, 7)}

        # --- 输出断言 ---
        assert listed == expected, _describe("AC-TR-19", "带工具与不带工具两轮", expected, listed, "rounds 响应各轮的 timing")
        assert detailed == expected, _describe("AC-TR-19", "带工具与不带工具两轮", expected, detailed, "round 响应各轮的 timing")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_19_结果post多条求和与各段之和等于轮跨度(self) -> None:
        """Amd-3 裁定 R-15：result_post_ms 是 tool_exec 之后到下一条 prepare 之前全部 post 区间之和，
        多条 post 求和、不取第一条；性质：该轮全部区间都归入七段时，七个键的非 null 值之和等于
        该轮跨度 end_ms − start_ms（start_ms 是轮首区间的开始时刻，零长段计 0、缺段为 null 不计）。"""
        # --- 输入数据 ---
        # 第 1 轮带工具且 tool_exec 之后有两条 post（间隔 6000 与 7000）；第 2 轮纯 llm（四段缺三段）。
        round_one = _tool_round(calls=[_BASH], gaps=(1_000, 2_000, 3_000, 4_000, 5_000, 6_000))
        round_one.append(("post", {"core_type": "llm_call"}, 7_000))
        round_two = _llm_round(gaps=(8_000, 9_000, 10_000))
        db = _KernelDb()
        db.pipeline(_ROOT, task_id=_TASK)
        laid = db.traces(_ROOT, [("run_init", _run_init(), 0)] + round_one + round_two + [("run_finalize", _finalize(), 1_000)])
        stub = _DbRead(db)
        moments = {seq: moment for seq, _plugin_id, moment in laid}

        # --- 执行 ---
        records = _records(_ok(_rounds(stub, limit=100), "AC-TR-19", "tool_exec 后两条 post", stub))
        first, second = records[1], records[8]

        # --- 输出断言 ---
        wanted_one = {"prepare_ms": 1_000, "llm_ms": 2_000, "post_ms": 3_000, "tool_input_ms": 4_000, "tool_exec_ms": 5_000, "human_wait_ms": None, "result_post_ms": 13_000}
        assert first["timing"] == wanted_one, _describe("AC-TR-19", "tool_exec 后两条 post", wanted_one, first.get("timing"), "第 1 轮的 timing（result_post_ms = 6000 + 7000，不是第一条的 6000）")
        assert (first["end_ms"] - first["start_ms"], sum(value for value in first["timing"].values() if value is not None)) == (moments[7] - moments[0], moments[7] - moments[0]), _describe("AC-TR-19", "第 1 轮的性质", moments[7] - moments[0], (first["end_ms"] - first["start_ms"], sum(value for value in first["timing"].values() if value is not None)), "轮跨度与非 null 段之和")
        wanted_two = {"prepare_ms": 8_000, "llm_ms": 9_000, "post_ms": 10_000, "tool_input_ms": None, "tool_exec_ms": None, "human_wait_ms": None, "result_post_ms": None}
        assert second["timing"] == wanted_two, _describe("AC-TR-19", "纯 llm 轮缺三段", wanted_two, second.get("timing"), "第 2 轮的 timing")
        assert (second["end_ms"] - second["start_ms"], sum(value for value in second["timing"].values() if value is not None)) == (moments[10] - moments[7], moments[10] - moments[7]), _describe("AC-TR-19", "第 2 轮的性质", moments[10] - moments[7], (second["end_ms"] - second["start_ms"], sum(value for value in second["timing"].values() if value is not None)), "轮跨度与非 null 段之和（缺段不计）")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。


# ══ AC-TR-20 轮种类与上下文体量 ══════════════════════════════════════════════


class TestACTR20轮种类与上下文体量:
    """AC-TR-20：只含一条 prepare 且前驱也是 prepare 的轮是 round_no_output；context_chars 取该轮 llm trace 的 track.messages_chars。"""

    def test_AC_TR_20_只含一条prepare且前驱也是prepare的轮记round_no_output(self) -> None:
        # --- 输入数据 ---
        # seq 0 run_init；1 到 3 一轮有产出；4、5、6 连续三条 prepare；7 llm；8 post；9 run_finalize。
        steps: list[_Step] = [
            ("run_init", _run_init(), 0),
            ("prepare", _prepare(), 1_000),
            ("llm", _llm(), 2_000),
            ("post", {"core_type": "llm_call"}, 3_000),
            ("prepare", _prepare(), 4_000),
            ("prepare", _prepare(), 5_000),
            ("prepare", _prepare(), 6_000),
            ("llm", _llm(), 7_000),
            ("post", {"core_type": "llm_call"}, 8_000),
            ("run_finalize", _finalize(), 9_000),
        ]
        stub = _DbRead(_single_pipeline(steps))

        # --- 执行 ---
        records = _records(_ok(_rounds(stub, limit=100), "AC-TR-20", "连续三条 prepare", stub))
        silent = records[5]
        detail_kinds = {seq: _ok(_detail(stub, seq), "AC-TR-20", "连续三条 prepare", stub)["kind"] for seq in (5, 6)}

        # --- 输出断言 ---
        assert sorted(records) == [1, 4, 5, 6], _describe("AC-TR-20", "连续三条 prepare", [1, 4, 5, 6], sorted(records), "rounds 响应里各轮的 round_seq（四条 prepare 各开一轮）")
        assert (records[1]["kind"], silent["kind"], records[6]["kind"]) == ("round", "round_no_output", "round"), _describe("AC-TR-20", "连续三条 prepare", ("round", "round_no_output", "round"), (records[1]["kind"], silent["kind"], records[6]["kind"]), "seq 1、5、6 三轮的 kind")
        assert (silent["narration"], silent["usage"], silent["tools"], silent["context_chars"]) == (None, None, [], None), _describe("AC-TR-20", "连续三条 prepare", (None, None, [], None), (silent["narration"], silent["usage"], silent["tools"], silent["context_chars"]), "无产出轮的 (narration, usage, tools, context_chars)")
        assert detail_kinds == {5: "round_no_output", 6: "round"}, _describe("AC-TR-20", "连续三条 prepare", {5: "round_no_output", 6: "round"}, detail_kinds, "round 响应 seq 5、6 的 kind")
        assert {record["kind"] for record in records.values()} <= {"round", "round_no_output"}, _describe("AC-TR-20", "连续三条 prepare", "round、round_no_output 闭集", sorted({record["kind"] for record in records.values()}), "各轮 kind 的取值")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_20_上下文体量取该轮llm的值没有时为null(self) -> None:
        # --- 输入数据 ---
        # 第 1 轮：prepare 上是 100、llm 上是 2168000；第 2 轮：llm 只有 llm_usage，没有 track.messages_chars；第 4 轮：无产出。
        steps: list[_Step] = [
            ("run_init", _run_init(), 0),
            ("prepare", {"tool_schemas": [], "track.messages_chars": 100}, 1_000),
            ("llm", {"llm_usage": dict(_USAGE), "track.messages_chars": 2_168_000}, 2_000),
            ("post", {"core_type": "llm_call"}, 3_000),
            ("prepare", _prepare(), 4_000),
            ("llm", {"llm_usage": dict(_USAGE)}, 5_000),
            ("post", {"core_type": "llm_call"}, 6_000),
            ("prepare", _prepare(), 7_000),
            ("prepare", _prepare(), 8_000),
            ("run_finalize", _finalize(), 9_000),
        ]
        stub = _DbRead(_single_pipeline(steps))

        # --- 执行 ---
        records = _records(_ok(_rounds(stub, limit=100), "AC-TR-20", "三轮：有值、缺键、无产出", stub))
        detailed = _ok(_detail(stub, 1), "AC-TR-20", "三轮：有值、缺键、无产出", stub)

        # --- 输出断言 ---
        assert {seq: records[seq]["context_chars"] for seq in (1, 4, 8)} == {1: 2_168_000, 4: None, 8: None}, _describe("AC-TR-20", "三轮：有值、缺键、无产出", {1: 2_168_000, 4: None, 8: None}, {seq: records[seq].get("context_chars") for seq in (1, 4, 8)}, "rounds 响应 seq 1、4、8 的 context_chars")
        assert records[4]["usage"] == {"input_tokens": 1200, "output_tokens": 34, "cached_tokens": 800, "model": "m-a"}, _describe("AC-TR-20", "llm 只有 llm_usage 的那一轮", {"input_tokens": 1200, "output_tokens": 34, "cached_tokens": 800, "model": "m-a"}, records[4]["usage"], "seq 4 的 usage（usage 在而 context_chars 缺）")
        assert detailed["context_chars"] == 2_168_000, _describe("AC-TR-20", "三轮：有值、缺键、无产出", 2_168_000, detailed.get("context_chars"), "round 响应 seq 1 的 context_chars")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_20_边界_连续prepare的第一条与带post的无产出轮都是round(self) -> None:
        """裁定 R-11（T2 指出的两处只断言一半的边界，方案 §4.2 的当且仅当条件）：
        ① 连续 prepare 的第一条（前驱不是 prepare）开普通 round——「前驱也是 prepare」不成立；
        ② 没有产出但留了一条 post 的轮（装机快照里 528 轮）也是 round——「只含一条 prepare」不成立。"""
        # --- 输入数据 ---
        # seq 1 prepare（前驱 run_init）→ 边界①；seq 2 prepare（前驱 prepare）→ 对照 round_no_output；
        # seq 3 prepare + seq 4 post（前驱 prepare 但轮里不止一条 trace）→ 边界②。
        steps: list[_Step] = [
            ("run_init", _run_init(), 0),
            ("prepare", _prepare(), 1_000),
            ("prepare", _prepare(), 2_000),
            ("prepare", _prepare(), 3_000),
            ("post", {"core_type": "llm_call"}, 4_000),
            ("run_finalize", _finalize(), 1_000),
        ]
        stub = _DbRead(_single_pipeline(steps))

        # --- 执行 ---
        records = _records(_ok(_rounds(stub, limit=100), "AC-TR-20", "连续 prepare 的两个边界", stub))

        # --- 输出断言 ---
        assert sorted(records) == [1, 2, 3], _describe("AC-TR-20", "连续 prepare 的两个边界", [1, 2, 3], sorted(records), "三条 prepare 各开一轮的 round_seq")
        assert (records[1]["kind"], records[2]["kind"], records[3]["kind"]) == ("round", "round_no_output", "round"), _describe("AC-TR-20", "连续 prepare 的两个边界", ("round", "round_no_output", "round"), (records[1].get("kind"), records[2].get("kind"), records[3].get("kind")), "seq 1（前驱不是 prepare）、seq 2（对照）、seq 3（轮里还有一条 post）的 kind")
        assert (records[1]["narration"], records[1]["usage"], records[3]["narration"], records[3]["usage"]) == (None, None, None, None), _describe("AC-TR-20", "连续 prepare 的两个边界", (None, None, None, None), (records[1].get("narration"), records[1].get("usage"), records[3].get("narration"), records[3].get("usage")), "两个边界轮都没有产出（narration、usage 为 null，但 kind 是 round）")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。


# ══ AC-TR-21 轮标记与派发明细 ════════════════════════════════════════════════

_SUBMIT_ONE = _call("call_s1", "task_submit", '{"goal_title":"梳理需求","mode":"background"}')
_SUBMIT_TWO = _call("call_s2", "task_submit", '{"mode":"background","goal_title":"起草方案"}')
# 键的形态取自只读快照：llm_fail_streak 是带 count 的对象，tool_fail_streak 是按工具名计数的对象（没有失败时是空对象），
# stop_reason 是文本（没有时是空串），pending_input 的变更键只有 messages。
_LLM_STREAK = {"count": 2, "fingerprint": "b5753795338a", "run_id": "d8aec77e-116a-4caa-b2e2-2ddbca5dfb5a"}
_UNIT_GAPS = (1, 1, 1, 1, 1, 1)

# 一段 run 里五轮，各带一种标记：seq 1 到 6 派发两次；7 pending_input；8 到 13 追加输入且工具失败连击非空；
# 14、15 prepare 之后没有 llm 就是一条 post，带 llm 失败连击；16 到 18 停止原因非空、工具失败连击为空对象；19 到 21 对照。
_MARKER_RUN: list[_Step] = [
    ("run_init", _run_init(), 0),
    *_tool_round(calls=[_SUBMIT_ONE, _SUBMIT_TWO], narration="派两个子任务", gaps=_UNIT_GAPS),
    ("pending_input", {"messages": {}}, 1),
    *_tool_round(calls=[_BASH], second_post_patch={"router.tool_fail_streak": {"bash": 2}}, gaps=_UNIT_GAPS),
    ("prepare", _prepare(), 1),
    ("post", {"router.llm_fail_streak": _LLM_STREAK}, 1),
    ("prepare", _prepare(), 1),
    ("llm", _llm(), 1),
    ("post", {"core_type": "tool_execute", "router.stop_reason": "llm_fail_loop", "router.tool_fail_streak": {}}, 1),
    *_tool_round(calls=[_BASH], narration=None, first_post_patch={"router.stop_reason": ""}, gaps=_UNIT_GAPS),
    ("run_finalize", _finalize(), 1),
]
_MARKER_FLAGS = {1: {"dispatch"}, 8: {"input_before", "tool_fail_streak"}, 14: {"llm_fail_streak"}, 16: {"stop_reason"}, 19: set()}


class TestACTR21轮标记与派发明细:
    """AC-TR-21：dispatch、input_before、tool_fail_streak、llm_fail_streak、stop_reason 五种轮标记的判定；dispatch 明细取派发调用的 goal_title。"""

    def test_AC_TR_21_五种轮标记各按自己的来源判定且互不串轮(self) -> None:
        # --- 输入数据 ---
        stub = _DbRead(_single_pipeline(_MARKER_RUN))

        # --- 执行 ---
        records = _records(_ok(_rounds(stub, limit=100), "AC-TR-21", "五种标记各一轮加一轮对照", stub))
        flags = {seq: set(record["flags"]) for seq, record in records.items()}
        detail_flags = {seq: set(_ok(_detail(stub, seq), "AC-TR-21", "五种标记各一轮加一轮对照", stub)["flags"]) for seq in sorted(records)}

        # --- 输出断言 ---
        assert sorted(records) == [1, 8, 14, 16, 19], _describe("AC-TR-21", "五种标记各一轮加一轮对照", [1, 8, 14, 16, 19], sorted(records), "rounds 响应里各轮的 round_seq（五条 prepare 各开一轮）")
        assert flags == _MARKER_FLAGS, _describe("AC-TR-21", "五种标记各一轮加一轮对照", _MARKER_FLAGS, flags, "各轮 flags 的集合")
        assert all(len(record["flags"]) == len(set(record["flags"])) for record in records.values()), _describe("AC-TR-21", "五种标记各一轮加一轮对照", "没有重复的标记", [record["flags"] for record in records.values()], "各轮 flags")
        assert detail_flags == _MARKER_FLAGS, _describe("AC-TR-21", "五种标记各一轮加一轮对照", _MARKER_FLAGS, detail_flags, "round 响应各轮 flags 的集合")
        assert [item["goal_title"] for item in records[1]["dispatch"]] == ["梳理需求", "起草方案"], _describe("AC-TR-21", "一轮里派发两次", ["梳理需求", "起草方案"], [item.get("goal_title") for item in records[1]["dispatch"]], "派发轮的 dispatch[*].goal_title（按调用顺序）")
        # Amd-3 裁定 R-10：dispatch 键恒在（没有派发时为空数组），不是「不带键」。
        assert all("dispatch" in record for record in records.values()), _describe("AC-TR-21", "五种标记各一轮加一轮对照", "每条轮记录的 dispatch 键恒在", {seq: ("dispatch" in record) for seq, record in records.items()}, "各轮记录的 dispatch 键")
        assert {seq: records[seq]["dispatch"] for seq in (8, 14, 16, 19)} == {8: [], 14: [], 16: [], 19: []}, _describe("AC-TR-21", "五种标记各一轮加一轮对照", {8: [], 14: [], 16: [], 19: []}, {seq: records[seq]["dispatch"] for seq in (8, 14, 16, 19)}, "没有派发的四轮的 dispatch（空数组）")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_21_派发标题不因列表态截断参数而残缺(self) -> None:
        # --- 输入数据 ---
        long_arguments = '{"goal_description":"' + "甲" * 1_000 + '","goal_title":"标题在截断点之后"}'
        stub = _DbRead(_single_pipeline([("run_init", _run_init(), 0)] + _tool_round(calls=[_call("call_s", "task_submit", long_arguments)]) + [("run_finalize", _finalize(), 0)]))

        # --- 执行 ---
        listed = _records(_ok(_rounds(stub, limit=100), "AC-TR-21", "派发参数超过 800 字符", stub))[1]
        detailed = _ok(_detail(stub, 1), "AC-TR-21", "派发参数超过 800 字符", stub)

        # --- 输出断言 ---
        assert (len(listed["tools"][0]["arguments"]), listed["tools"][0]["arguments_truncated"]) == (800, True), _describe("AC-TR-21", "派发参数超过 800 字符", (800, True), (len(listed["tools"][0]["arguments"]), listed["tools"][0]["arguments_truncated"]), "rounds 响应 tools[0] 的 (arguments 长度, arguments_truncated)")
        assert (listed["dispatch"][0]["goal_title"], detailed["dispatch"][0]["goal_title"]) == ("标题在截断点之后", "标题在截断点之后"), _describe("AC-TR-21", "派发参数超过 800 字符", ("标题在截断点之后", "标题在截断点之后"), (listed["dispatch"][0].get("goal_title"), detailed["dispatch"][0].get("goal_title")), "rounds 与 round 两个响应的 dispatch[0].goal_title")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_21_边界_llm_fail_streak仅在count为正整数时置标记(self) -> None:
        """Amd-3 裁定 R-9：router.llm_fail_streak 当且仅当 count 是大于等于 1 的整数时算「非空」——
        count 为 0、缺失、非整数都不置 llm_fail_streak 标记。count 为 0 的依据：装机快照里带这个键的
        711 条 post 中 174 条 count 为 0，落在成功的轮上，按「容器非空」字面会把成功的轮标成失败连击。"""
        # --- 输入数据 ---
        # 一段 run 里四轮，每轮是 prepare 加一条不带 core_type 的 post（prepare 之后没有 llm 的形态），
        # 四条 post 的 llm_fail_streak 依次是 count=0、缺 count、count 非整数（字符串）、对照组 count=1。
        streaks = (
            {"router.llm_fail_streak": {"count": 0, "fingerprint": "f0", "run_id": "r0"}},
            {"router.llm_fail_streak": {"fingerprint": "f1", "run_id": "r1"}},
            {"router.llm_fail_streak": {"count": "2", "fingerprint": "f2", "run_id": "r2"}},
            {"router.llm_fail_streak": {"count": 1, "fingerprint": "f3", "run_id": "r3"}},
        )
        steps: list[_Step] = [("run_init", _run_init(), 0)]
        for patch in streaks:
            steps += [("prepare", _prepare(), 1), ("post", patch, 1)]
        steps.append(("run_finalize", _finalize(), 1))
        stub = _DbRead(_single_pipeline(steps))
        first_seqs = (1, 3, 5, 7)  # 四条 prepare 的 seq，即四轮的 round_seq

        # --- 执行 ---
        records = _records(_ok(_rounds(stub, limit=100), "AC-TR-21", "count 的四种取值", stub))
        flags = {seq: set(records[seq]["flags"]) for seq in first_seqs}

        # --- 输出断言 ---
        assert flags == {1: set(), 3: set(), 5: set(), 7: {"llm_fail_streak"}}, _describe("AC-TR-21", "count 为 0、缺失、非整数、1 四轮", {1: set(), 3: set(), 5: set(), 7: {"llm_fail_streak"}}, flags, "四轮的 flags（只有 count=1 置标记）")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_21_边界_派发入参没有goal_title时为null不编造(self) -> None:
        """Amd-3 裁定 R-10：task_submit 入参没有 goal_title 时 dispatch[i].goal_title 为 null
        （快照 285 次派发调用里 16 次没有该入参），读面不得编造标题；两个响应一致。"""
        # --- 输入数据 ---
        no_title = _call("call_n", "task_submit", '{"mode":"background"}')
        stub = _DbRead(_single_pipeline([("run_init", _run_init(), 0)] + _tool_round(calls=[no_title], narration=None) + [("run_finalize", _finalize(), 0)]))

        # --- 执行 ---
        listed = _records(_ok(_rounds(stub, limit=100), "AC-TR-21", "入参没有 goal_title", stub))[1]
        detailed = _ok(_detail(stub, 1), "AC-TR-21", "入参没有 goal_title", stub)

        # --- 输出断言 ---
        assert set(listed["flags"]) == {"dispatch"}, _describe("AC-TR-21", "入参没有 goal_title", {"dispatch"}, set(listed["flags"]), "该轮的 flags（dispatch 标记照常置，标题另说）")
        assert listed["dispatch"] == [{"goal_title": None}], _describe("AC-TR-21", "入参没有 goal_title，rounds 响应", [{"goal_title": None}], listed.get("dispatch"), "dispatch（null，不是空串也不是编造的标题）")
        assert detailed["dispatch"] == [{"goal_title": None}], _describe("AC-TR-21", "入参没有 goal_title，round 响应", [{"goal_title": None}], detailed.get("dispatch"), "dispatch（两个响应一致）")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。


# ══ AC-TR-22 框架开销明细 ════════════════════════════════════════════════════

_BREAKDOWN_KEYS = {"post", "prepare", "tool_input", "llm_round_no_output", "other"}


class TestACTR22框架开销明细:
    """AC-TR-22：summary 的 framework_breakdown 按 sub 五项拆分、求和等于 framework_ms（Amd-3，裁定 R-18）。"""

    def test_AC_TR_22_框架开销按sub五项拆分与求和等于framework_ms(self) -> None:
        # --- 输入数据 ---
        # 夹具一：完整 run（user_input、body_enter、init 落 other；收尾的 run_finalize 也落 other）。
        # 夹具二：连续 prepare（第二条的 sub 是 llm_round_no_output）。
        consecutive: list[_Step] = [("run_init", _run_init(), 0), ("prepare", _prepare(), 1_000), ("prepare", _prepare(), 2_000), ("llm", _llm(), 3_000), ("run_finalize", _finalize(), 1_000)]
        full_stub = _DbRead(_single_pipeline(_FULL_RUN))
        consecutive_stub = _DbRead(_single_pipeline(consecutive))

        # --- 执行 ---
        full_scope = _ok(_overview(full_stub), "AC-TR-22", "完整 run", full_stub)["summary"]["scope"]
        full_by_pipeline = _ok(_overview(full_stub), "AC-TR-22", "完整 run", full_stub)["summary"]["by_pipeline"][_ROOT]
        consecutive_scope = _ok(_overview(consecutive_stub), "AC-TR-22", "连续 prepare", consecutive_stub)["summary"]["scope"]

        # --- 输出断言 ---
        wanted_full = {"post": 8_000, "prepare": 3_000, "tool_input": 1_000, "llm_round_no_output": 0, "other": 18_000}
        assert set(full_scope["framework_breakdown"]) == _BREAKDOWN_KEYS, _describe("AC-TR-22", "完整 run", sorted(_BREAKDOWN_KEYS), sorted(full_scope.get("framework_breakdown", {})), "framework_breakdown 的键闭集")
        assert full_scope["framework_breakdown"] == wanted_full, _describe("AC-TR-22", "完整 run", wanted_full, full_scope.get("framework_breakdown"), "framework_breakdown 五项（run_finalize 的 sub 落 other）")
        assert (sum(full_scope["framework_breakdown"].values()), full_scope["framework_ms"]) == (30_000, 30_000), _describe("AC-TR-22", "完整 run", (30_000, 30_000), (sum(full_scope["framework_breakdown"].values()), full_scope["framework_ms"]), "五项之和与 framework_ms")
        assert full_by_pipeline["framework_breakdown"] == wanted_full, _describe("AC-TR-22", "完整 run，by_pipeline 明细", wanted_full, full_by_pipeline.get("framework_breakdown"), "by_pipeline 的 framework_breakdown")
        wanted_consecutive = {"post": 0, "prepare": 1_000, "tool_input": 0, "llm_round_no_output": 2_000, "other": 1_000}
        assert consecutive_scope["framework_breakdown"] == wanted_consecutive, _describe("AC-TR-22", "连续 prepare", wanted_consecutive, consecutive_scope.get("framework_breakdown"), "llm_round_no_output 单列、run_finalize 落 other")
        assert sum(consecutive_scope["framework_breakdown"].values()) == consecutive_scope["framework_ms"], _describe("AC-TR-22", "连续 prepare", "五项之和等于 framework_ms", (sum(consecutive_scope["framework_breakdown"].values()), consecutive_scope["framework_ms"]), "求和一致性")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。


# ══ AC-TR-23 空闲原因明细 ════════════════════════════════════════════════════


class TestACTR23空闲原因明细:
    """AC-TR-23：summary 的 idle_breakdown 按原因六项拆分、求和等于 idle_ms（Amd-3，裁定 R-18）。"""

    def test_AC_TR_23_空闲按原因六项拆分与求和等于idle_ms(self) -> None:
        # --- 输入数据 ---
        # 一段 run 以 completed 收尾、20 秒后重启；第二段 llm 之后没收尾又是 run_init（interrupted）。
        steps: list[_Step] = [("run_init", _run_init(), 0), ("llm", _llm(), 4_000), ("run_finalize", _finalize("completed"), 1_000), ("run_init", _run_init(), 20_000), ("llm", _llm(), 4_000), ("run_init", _run_init(), 20_000)]
        stub = _DbRead(_single_pipeline(steps))

        # --- 执行 ---
        scope = _ok(_overview(stub), "AC-TR-23", "completed 与 interrupted 各一段", stub)["summary"]["scope"]

        # --- 输出断言 ---
        wanted = {"completed": 20_000, "failed": 0, "suspended": 0, "cancelled": 0, "interrupted": 20_000, "unknown": 0}
        assert scope["idle_breakdown"] == wanted, _describe("AC-TR-23", "completed 与 interrupted 各一段", wanted, scope.get("idle_breakdown"), "idle_breakdown 六项（没有的原因为 0）")
        assert (sum(scope["idle_breakdown"].values()), scope["idle_ms"]) == (40_000, 40_000), _describe("AC-TR-23", "completed 与 interrupted 各一段", (40_000, 40_000), (sum(scope["idle_breakdown"].values()), scope["idle_ms"]), "六项之和与 idle_ms")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。


# ══ AC-TR-24 run 段 ════════════════════════════════════════════════════════════


class TestACTR24run段:
    """AC-TR-24：runs[p] 每段 run 一项、七个键、开收口字段与在飞段（Amd-3，裁定 R-18）。"""

    def test_AC_TR_24_run段逐段七字段与开收口(self) -> None:
        # --- 输入数据 ---
        two_runs: list[_Step] = [("run_init", _run_init(), 0), ("llm", _llm(), 4_000), ("run_finalize", _finalize("completed"), 1_000), ("run_init", _run_init(), 20_000), ("llm", _llm(), 4_000), ("run_finalize", _finalize("failed"), 1_000)]
        closed_db = _KernelDb()
        closed_db.pipeline(_ROOT, task_id=_TASK)
        closed_laid = closed_db.traces(_ROOT, two_runs)
        open_steps: list[_Step] = [("run_init", _run_init(), 0), ("prepare", _prepare(), 1_000), ("llm", _llm(), 5_000)]
        open_db = _KernelDb()
        open_db.pipeline(_ROOT, task_id=_TASK, run_status="running")
        open_laid = open_db.traces(_ROOT, open_steps)
        closed_stub = _DbRead(closed_db)
        open_stub = _DbRead(open_db)
        moments = {seq: moment for seq, _plugin_id, moment in closed_laid}
        open_moments = {seq: moment for seq, _plugin_id, moment in open_laid}

        # --- 执行 ---
        runs = _ok(_overview(closed_stub), "AC-TR-24", "两段收口的 run", closed_stub)["runs"][_ROOT]
        open_runs = _ok(_overview(open_stub), "AC-TR-24", "running 且未收尾", open_stub)["runs"][_ROOT]

        # --- 输出断言 ---
        assert len(runs) == 2, _describe("AC-TR-24", "两段收口的 run", 2, len(runs), "len(runs[p])")
        assert [item["index"] for item in runs] == [0, 1], _describe("AC-TR-24", "两段收口的 run", [0, 1], [item.get("index") for item in runs], "各段的 index")
        assert [(item["start_seq"], item["end_seq"], item["run_status"], item["open"]) for item in runs] == [(0, 2, "completed", False), (3, 5, "failed", False)], _describe("AC-TR-24", "两段收口的 run", [(0, 2, "completed", False), (3, 5, "failed", False)], [(item.get("start_seq"), item.get("end_seq"), item.get("run_status"), item.get("open")) for item in runs], "两段的 (start_seq, end_seq, run_status, open)")
        assert [(item["start_ms"], item["end_ms"]) for item in runs] == [(moments[0], moments[2]), (moments[3], moments[5])], _describe("AC-TR-24", "两段收口的 run", [(moments[0], moments[2]), (moments[3], moments[5])], [(item.get("start_ms"), item.get("end_ms")) for item in runs], "两段的 (start_ms, end_ms)")
        wanted_open = {"index": 0, "start_seq": 0, "start_ms": open_moments[0], "end_seq": None, "end_ms": None, "run_status": None, "open": True}
        assert open_runs == [wanted_open], _describe("AC-TR-24", "running 且未收尾", [wanted_open], open_runs, "在飞段整项（七个键逐一比对）")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。


# ══ AC-TR-25 轨迹条数 ════════════════════════════════════════════════════════


class TestACTR25trace计数:
    """AC-TR-25：pipelines[p].trace_count 等于取用条数、与首末 seq 自洽、无轨迹为 0（Amd-3，裁定 R-18）。"""

    def test_AC_TR_25_trace计数与首末seq及多管道各自计数(self) -> None:
        # --- 输入数据 ---
        db = _KernelDb()
        db.pipeline(_ROOT, task_id=_TASK)
        db.traces(_ROOT, _FULL_RUN)
        db.pipeline("child", task_id="task/child", parent=_ROOT)
        db.traces("child", [("run_init", _run_init(), 0), ("llm", _llm(), 5_000), ("run_finalize", _finalize(), 0)])
        db.pipeline("silent", task_id="task/silent", parent=_ROOT)  # 只有标量键，没有 trace
        stub = _DbRead(db)

        # --- 执行 ---
        body = _ok(_overview(stub), "AC-TR-25", "16 条、3 条与无轨迹管道", stub)
        by_id = {item["pipeline_id"]: item for item in body["pipelines"]}

        # --- 输出断言 ---
        assert (by_id[_ROOT]["trace_count"], by_id[_ROOT]["first_seq"], by_id[_ROOT]["last_seq"]) == (16, 0, 15), _describe("AC-TR-25", "16 条 trace 的管道", (16, 0, 15), (by_id[_ROOT].get("trace_count"), by_id[_ROOT].get("first_seq"), by_id[_ROOT].get("last_seq")), "pipelines[p] 的 (trace_count, first_seq, last_seq)")
        assert len(body["intervals"][_ROOT]) == 15, _describe("AC-TR-25", "16 条 trace 的管道", "区间数 = trace_count − 1", len(body["intervals"][_ROOT]), "len(intervals[p])")
        assert (by_id["child"]["trace_count"], by_id["child"]["first_seq"], by_id["child"]["last_seq"]) == (3, 0, 2), _describe("AC-TR-25", "3 条 trace 的子管道", (3, 0, 2), (by_id["child"].get("trace_count"), by_id["child"].get("first_seq"), by_id["child"].get("last_seq")), "子管道各自计数")
        assert (by_id["silent"]["has_traces"], by_id["silent"]["trace_count"]) == (False, 0), _describe("AC-TR-25", "只有标量键的管道", (False, 0), (by_id["silent"].get("has_traces"), by_id["silent"].get("trace_count")), "无轨迹管道的 (has_traces, trace_count)")
        assert all(item["trace_count"] == item["last_seq"] - item["first_seq"] + 1 for item in by_id.values() if item["has_traces"]), _describe("AC-TR-25", "全部有轨迹的管道", "trace_count == last_seq − first_seq + 1", {item["pipeline_id"]: (item["trace_count"], item["first_seq"], item["last_seq"]) for item in by_id.values() if item["has_traces"]}, "性质：计数与首末 seq 自洽")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。


# ══ AC-TR-26 待办勾销 ════════════════════════════════════════════════════════


class TestACTR26待办勾销:
    """AC-TR-26：diff_todo_text 只认未勾变已勾；轮记录的 todo_checked_off 恒在、只在相邻两条
    都带 context.todo_text 的 trace 之间配对、不回溯（Amd-3，裁定 R-21 与调度方补充裁定）。"""

    @pytest.mark.parametrize(
        ("scenario", "old_text", "new_text", "expected"),
        [
            pytest.param("未勾变已勾，新增的已勾条目不算", "- [ ] 甲\n- [ ] 乙", "- [ ] 甲\n- [x] 乙\n- [x] 丙", ["乙"], id="未勾变已勾"),
            pytest.param("两版相同", "- [ ] 甲\n- [ ] 乙", "- [ ] 甲\n- [ ] 乙", [], id="两版相同"),
            pytest.param("已勾变未勾不算", "- [ ] 甲\n- [x] 乙\n- [x] 丙", "- [ ] 甲\n- [ ] 乙", [], id="已勾变未勾"),
            pytest.param("大写 - [X] 不算勾销", "- [ ] 甲\n- [ ] 乙", "- [ ] 甲\n- [X] 乙", [], id="大写不算"),
            pytest.param("缩进不参与判定", "- [ ] 甲\n    - [ ] 乙", "- [ ] 甲\n- [x] 乙", ["乙"], id="缩进不参与"),
            pytest.param("多元素按新清单出现顺序", "- [ ] 甲\n- [ ] 乙\n- [ ] 丙", "- [x] 丙\n- [x] 甲\n- [ ] 乙", ["丙", "甲"], id="按新清单顺序"),
            pytest.param("旧实参为 null", None, "- [x] 甲", [], id="旧为null"),
            pytest.param("新实参为 null", "- [ ] 甲", None, [], id="新为null"),
        ],
    )
    def test_AC_TR_26_diff_todo_text未勾变已勾与各不算项(self, scenario: str, old_text: str | None, new_text: str | None, expected: list[str]) -> None:
        # --- 执行 ---
        got = core.diff_todo_text(old_text, new_text)

        # --- 输出断言 ---
        assert got == expected, _describe("AC-TR-26", scenario, expected, got, "diff_todo_text 的返回值")

        # --- 副作用断言 ---
        # 无副作用：纯函数。

    def test_AC_TR_26_轮记录todo_checked_off相邻配对与不回溯(self) -> None:
        # --- 输入数据 ---
        a_text = "- [ ] 甲\n- [ ] 乙"
        b_text = "- [ ] 甲\n- [x] 乙\n- [x] 丙"
        c_text = "- [x] 甲\n- [x] 乙\n- [x] 丙"  # 若被回溯配对，diff(b_text, c_text) 会得出「甲」——用于判「不回溯」

        def todo_post(text: str) -> _Step:
            return ("post", {"core_type": "llm_call", "context.todo_text": text}, 1_000)

        steps: list[_Step] = [
            ("run_init", _run_init(), 0),
            ("prepare", _prepare(), 1_000), ("llm", _llm(), 1_000), todo_post(a_text), todo_post(a_text),  # 第 1 轮：相邻同版 → []
            ("prepare", _prepare(), 1_000), ("llm", _llm(), 1_000), todo_post(a_text), todo_post(b_text),  # 第 2 轮：相邻两版 → ["乙"]
            ("prepare", _prepare(), 1_000), ("llm", _llm(), 1_000), todo_post(c_text),  # 第 3 轮：前一条 llm 不带键 → []（不回溯）
            ("run_finalize", _finalize(), 1_000),
        ]
        stub = _DbRead(_single_pipeline(steps))

        # --- 执行 ---
        records = _records(_ok(_rounds(stub, limit=100), "AC-TR-26", "三轮：同版、两版、不回溯", stub))
        detailed = _ok(_detail(stub, 5), "AC-TR-26", "三轮：同版、两版、不回溯", stub)

        # --- 输出断言 ---
        assert all("todo_checked_off" in record for record in records.values()), _describe("AC-TR-26", "三轮：同版、两版、不回溯", "todo_checked_off 键恒在", {seq: ("todo_checked_off" in record) for seq, record in records.items()}, "各轮记录的 todo_checked_off 键")
        assert {seq: records[seq]["todo_checked_off"] for seq in (1, 5, 9)} == {1: [], 5: ["乙"], 9: []}, _describe("AC-TR-26", "三轮：同版、两版、不回溯", {1: [], 5: ["乙"], 9: []}, {seq: records[seq].get("todo_checked_off") for seq in (1, 5, 9)}, "三轮的 todo_checked_off（第 3 轮的前一条不带键，回溯会误得「甲」）")
        assert detailed["todo_checked_off"] == ["乙"], _describe("AC-TR-26", "三轮：同版、两版、不回溯，round 响应", ["乙"], detailed.get("todo_checked_off"), "round 与 rounds 两响应一致")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。


# ══ 区间分类状态机转移穷举（Amd-3，裁定 R-11）═══════════════════════════════
# SM 编号与「状态机转移 ↔ 用例」对照表见需求结构化 §四 M1 末尾；每条转移至少正反各一，
# 既有用例能承载的转移在对照表里引用，本类只落对照表里点名的四个新用例。
# GAP-1 到 GAP-4（对照表末尾）不在签发面：状态机未定义的组合不自行补语义。


class TestACTR03状态机转移穷举:
    """方案 §4.2 状态机的转移穷举补充用例（SM-01、SM-04、SM-09、SM-10、SM-12）。"""

    def test_AC_TR_03_状态机SM01_首条trace不成区间与身份无关(self) -> None:
        """SM-01：首条 trace 无前驱、不成区间、状态进段内；身份无关——首条是 run_init 与是 llm
        都同样处理（反例对照组）。"""
        # --- 输入数据 ---
        legacy_stub = _DbRead(_single_pipeline([("llm", _llm(), 5_000), ("post", {"core_type": "llm_call"}, 1_000), ("run_finalize", _finalize(), 0)]))
        started_stub = _DbRead(_single_pipeline(_ONE_TOOL_RUN))

        # --- 执行 ---
        legacy_intervals = _ok(_overview(legacy_stub), "AC-TR-03", "SM-01：首条是 llm", legacy_stub)["intervals"][_ROOT]
        started_intervals = _ok(_overview(started_stub), "AC-TR-03", "SM-01 反例：首条是 run_init", started_stub)["intervals"][_ROOT]

        # --- 输出断言 ---
        assert [interval[0] for interval in legacy_intervals] == [1, 2], _describe("AC-TR-03", "SM-01：首条是 llm", "区间从 seq 1 起（首条不成区间）", [interval[0] for interval in legacy_intervals], "intervals[p][*].seq")
        assert [interval[0] for interval in started_intervals] == list(range(1, 8)), _describe("AC-TR-03", "SM-01 反例：首条是 run_init（身份无关，同样不成区间）", "区间从 seq 1 起、共 7 段", [interval[0] for interval in started_intervals], "intervals[p][*].seq")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_03_状态机SM04_已收尾遇chat_regenerate只出空闲不开新段(self) -> None:
        """SM-04 正例：已收尾 + chat_regenerate → 只出 idle（原因取收口 run_status），不开新段、
        状态保持已收尾（running 管道下没有尾段）。SM-05 反例：已收尾 + post → 开遗留段，running
        管道下有 in_progress 尾段。GAP-2（chat_regenerate 之后的 trace）不在签发面。"""
        # --- 输入数据 ---
        chat_db = _KernelDb()
        chat_db.pipeline(_ROOT, task_id=_TASK, run_status="running")
        chat_db.traces(_ROOT, [("run_init", _run_init(), 0), ("llm", _llm(), 4_000), ("run_finalize", _finalize("completed"), 1_000), ("chat_regenerate", {"messages": {}}, 20_000)])
        legacy_db = _KernelDb()
        legacy_db.pipeline(_ROOT, task_id=_TASK, run_status="running")
        legacy_db.traces(_ROOT, [("run_init", _run_init(), 0), ("llm", _llm(), 4_000), ("run_finalize", _finalize("completed"), 1_000), ("post", {"core_type": "llm_call"}, 20_000)])
        chat_stub = _DbRead(chat_db)
        legacy_stub = _DbRead(legacy_db)

        # --- 执行 ---
        chat_intervals = _ok(_overview(chat_stub), "AC-TR-03", "SM-04：已收尾遇 chat_regenerate", chat_stub)["intervals"][_ROOT]
        legacy_intervals = _ok(_overview(legacy_stub), "AC-TR-03", "SM-05 反例：已收尾遇 post", legacy_stub)["intervals"][_ROOT]

        # --- 输出断言 ---
        by_seq = _by_seq(chat_intervals)
        assert (by_seq[3][1], by_seq[3][4]) == ("idle", "completed"), _describe("AC-TR-03", "SM-04：已收尾遇 chat_regenerate", ("idle", "completed"), (by_seq[3][1], by_seq[3][4]), "seq 3 区间的 (category, sub)")
        assert (len(chat_intervals), chat_intervals[-1][3] is not None) == (3, True), _describe("AC-TR-03", "SM-04：不开新段、状态停在已收尾", (3, True), (len(chat_intervals), chat_intervals[-1][3] is not None), "区间总数与末段有结束时刻（无尾段）")
        assert (len(legacy_intervals), (legacy_intervals[-1][1], legacy_intervals[-1][3])) == (4, ("in_progress", None)), _describe("AC-TR-03", "SM-05 反例：已收尾遇 post 开遗留段", (4, ("in_progress", None)), (len(legacy_intervals), (legacy_intervals[-1][1], legacy_intervals[-1][3])), "对照组有尾段且类别是 in_progress")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_02_状态机SM09_前驱不是tool_input的tool_exec记tool_exec(self) -> None:
        """SM-09：tool_exec 的前驱不是 tool_input → 记 tool_exec（human_wait 只认前驱是 tool_input
        且批含 human_interaction）。反例（SM-07）：前驱是 tool_input 且批含 → human_wait。"""
        # --- 输入数据 ---
        # 第一轮 llm 之后直接 tool_exec（前驱是 llm）；第二轮 tool_input 批含 human_interaction（对照）。
        db = _KernelDb()
        db.pipeline(_ROOT, task_id=_TASK)
        laid = db.traces(_ROOT, [("run_init", _run_init(), 0)] + _llm_round(gaps=(1_000, 2_000, 3_000)) + [("tool_exec", {"_executed_tool_calls": [_BASH]}, 5_000)] + _tool_round(calls=[_HUMAN], gaps=(4_000, 5_000, 6_000, 7_000, 8_000, 9_000)) + [("run_finalize", _finalize(), 1_000)])
        stub = _DbRead(db)
        naked_tool_exec, guarded_tool_exec = _seqs_of(laid, "tool_exec")

        # --- 执行 ---
        body = _ok(_overview(stub), "AC-TR-02", "前驱不是 tool_input", stub)
        by_seq = _by_seq(body["intervals"][_ROOT])

        # --- 输出断言 ---
        assert (by_seq[naked_tool_exec][1], by_seq[naked_tool_exec][4]) == ("tool_exec", ""), _describe("AC-TR-02", "SM-09：前驱是 llm 不是 tool_input", ("tool_exec", ""), (by_seq[naked_tool_exec][1], by_seq[naked_tool_exec][4]), "该 tool_exec 收口区间的 (category, sub)")
        assert (by_seq[guarded_tool_exec][1], by_seq[guarded_tool_exec][4]) == ("human_wait", ""), _describe("AC-TR-02", "SM-09 反例：前驱是 tool_input 且批含 human_interaction", ("human_wait", ""), (by_seq[guarded_tool_exec][1], by_seq[guarded_tool_exec][4]), "对照区间的 (category, sub)")
        assert (body["summary"]["scope"]["tool_ms"], body["summary"]["scope"]["human_wait_ms"]) == (5_000, 8_000), _describe("AC-TR-02", "SM-09：两类分进不同汇总", (5_000, 8_000), (body["summary"]["scope"]["tool_ms"], body["summary"]["scope"]["human_wait_ms"]), "summary.scope 的 (tool_ms, human_wait_ms)")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_02_状态机SM10_连续prepare子类单列与反例(self) -> None:
        """SM-10：段内 prepare 的前驱也是 prepare → framework 且 sub=llm_round_no_output；
        反例（SM-11）：prepare 的前驱是 run_init → framework 且 sub=prepare（plugin_id）。"""
        # --- 输入数据 ---
        steps: list[_Step] = [("run_init", _run_init(), 0), ("prepare", _prepare(), 1_000), ("prepare", _prepare(), 2_000), ("prepare", _prepare(), 3_000), ("llm", _llm(), 4_000), ("run_finalize", _finalize(), 1_000)]
        stub = _DbRead(_single_pipeline(steps))

        # --- 执行 ---
        by_seq = _by_seq(_ok(_overview(stub), "AC-TR-02", "连续 prepare 的 sub", stub)["intervals"][_ROOT])

        # --- 输出断言 ---
        assert (by_seq[1][1], by_seq[1][4]) == ("framework", "prepare"), _describe("AC-TR-02", "SM-10 反例：前驱是 run_init", ("framework", "prepare"), (by_seq[1][1], by_seq[1][4]), "seq 1 区间的 (category, sub)——sub 是 plugin_id")
        assert (by_seq[2][1], by_seq[2][4]) == ("framework", "llm_round_no_output"), _describe("AC-TR-02", "SM-10：连续 prepare 的第二条", ("framework", "llm_round_no_output"), (by_seq[2][1], by_seq[2][4]), "seq 2 区间的 (category, sub)")
        assert (by_seq[3][1], by_seq[3][4]) == ("framework", "llm_round_no_output"), _describe("AC-TR-02", "SM-10：连续 prepare 的第三条", ("framework", "llm_round_no_output"), (by_seq[3][1], by_seq[3][4]), "seq 3 区间的 (category, sub)")
        assert (by_seq[5][1], by_seq[5][4]) == ("framework", "run_finalize"), _describe("AC-TR-02", "SM-11：收尾 trace 的 sub 是 plugin_id", ("framework", "run_finalize"), (by_seq[5][1], by_seq[5][4]), "seq 5 区间的 (category, sub)")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。

    def test_AC_TR_03_状态机SM12_收尾状态记录run_status且键缺失或异值记unknown(self) -> None:
        """SM-12：b=run_finalize → framework(sub=run_finalize)、状态进已收尾并记录它的 run_status
        ——记录值供下一段 run_init 的 idle 原因使用（failed 组是反例对照：取原值不是 unknown）；
        run_status 键缺失或取值不在四值内都记 unknown。"""
        # --- 输入数据 ---
        def finalize_then_restart(finalize_patch: dict[str, Any]) -> list[_Step]:
            return [("run_init", _run_init(), 0), ("llm", _llm(), 4_000), ("run_finalize", finalize_patch, 1_000), ("run_init", _run_init(), 20_000)]

        steps: list[_Step] = finalize_then_restart({"run_status": "failed"}) + finalize_then_restart({"run_started_at": _ts(_T0, 6)}) + finalize_then_restart({"run_status": "zombie"})
        stub = _DbRead(_single_pipeline(steps))

        # --- 执行 ---
        by_seq = _by_seq(_ok(_overview(stub), "AC-TR-03", "收尾状态的三种取值", stub)["intervals"][_ROOT])

        # --- 输出断言 ---
        assert (by_seq[2][1], by_seq[2][4]) == ("framework", "run_finalize"), _describe("AC-TR-03", "SM-12：收尾 trace 的区间", ("framework", "run_finalize"), (by_seq[2][1], by_seq[2][4]), "seq 2 区间的 (category, sub)")
        assert (by_seq[3][1], by_seq[3][4]) == ("idle", "failed"), _describe("AC-TR-03", "SM-12 反例对照：记录原值", ("idle", "failed"), (by_seq[3][1], by_seq[3][4]), "seq 3 空闲的原因取收口的 run_status 原值")
        assert (by_seq[7][1], by_seq[7][4]) == ("idle", "unknown"), _describe("AC-TR-03", "SM-12：收尾 trace 没有 run_status 键", ("idle", "unknown"), (by_seq[7][1], by_seq[7][4]), "键缺失 → unknown")
        assert (by_seq[11][1], by_seq[11][4]) == ("idle", "unknown"), _describe("AC-TR-03", "SM-12：收尾的 run_status 是四值外的 zombie", ("idle", "unknown"), (by_seq[11][1], by_seq[11][4]), "四值外 → unknown")

        # --- 副作用断言 ---
        # 无副作用：只读用例，不写库。
