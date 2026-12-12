# @feature: FP-0.2.五 审批闭环 | @ci: python-coverage
"""monitoring 工具调用记录读面测试（PL-2 第 3 项）。

修前两个问题（出处 = WP-G 修复清单 P7 + 本包复验发现）：
1. SQL 用 `json_each(t.patch_data, '$.tool_results')` 表值函数展开 + JOIN 回
   traces——**内核 db-read 授权器只放行面表（traces）的列 READ，json_each
   输出列一律 DENY**（`kernel/crates/db-admin/src/read_faces.rs` 的
   AuthAction::Read 白名单口径；宿主 3.50.4 与内核自带 3.46.0 双复验）→
   两端点在 db-read 契约下 prepare 必败，生产恒返回 error 空集。修前
   336–400 ms 的实测是无授权器直连的理论值。
2. JOIN 侧被外层冗余 `t.tenant_id = :t` 谓词带偏（窗口子查询已按租户筛过，
   trace_id 又是主键），错计划下每次搜索扫全租户索引。

修后：单表窗口 SQL（tenant 谓词 + created_at 倒序 + LIMIT，O(window)）取
trace_id/pipeline_id/created_at/tool_results 子树文本，插件端 Python 解包
tool_results 数组并做过滤/聚合——语义与修前 SQL 逐字段等价（含 json_each
展开序、json_extract 的 bool→int 塌缩、CAST REAL 口径、NULL 不参与比较/平均），
响应形状不变。无 JOIN、无 json_each、无冗余谓词——授权器可执行、计划走
idx_traces_tenant_created 倒序扫描。

三层断言：
1. 授权器可执行性：模拟内核授权器（与 read_faces.rs 同规则）下修前 SQL
   prepare DENY、修后 SQL 正常执行（修复的根本判据）；
2. 等价：修前 SQL（无授权器直连，测试自有 sqlite）与修后实现同库逐字段一致；
3. 字面期望与响应形状：窗口序/过滤/截断/聚合值写死，items/stats 键集与修前一致。

[来源: 修前 SQL = HEAD plugins/shared/monitoring/server.py::_query_tool_calls /
_query_tool_call_stats（PL-2 修前基线）；授权器规则 = kernel/crates/db-admin/src/
read_faces.rs::query 的 authorizer 装配]
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent  # plugins/shared/monitoring/
while str(_PLUGIN_DIR) in sys.path:
    sys.path.remove(str(_PLUGIN_DIR))
sys.path.insert(0, str(_PLUGIN_DIR))

for _bare in ("kernel_reads",):
    sys.modules.pop(_bare, None)

_SHARED_ROOT = str(_PLUGIN_DIR.parent)
if _SHARED_ROOT not in sys.path:
    sys.path.insert(0, _SHARED_ROOT)

from _libs.testing.db_read_fake import FakeDbRead  # noqa: E402 — 共享测试基建

_TOK_A = "Bearer tok-a"
_TENANT = "tenant-a"
_TENANT_B = "tenant-b"

# 内核 traces 表形态（kernel/crates/engine/src/store/schema.rs TRACES_DDL 裁剪）：
# 索引与真库一致，窗口子查询走哪个索引可在测试库上复现。
_TRACES_DDL = """
CREATE TABLE traces (
    trace_id    TEXT PRIMARY KEY,
    pipeline_id TEXT NOT NULL DEFAULT '',
    seq         INTEGER NOT NULL,
    plugin_id   TEXT NOT NULL,
    patch_type  TEXT NOT NULL,
    patch_data  TEXT NOT NULL,
    tenant_id   TEXT NOT NULL DEFAULT 'default',
    created_at  TEXT NOT NULL
);
CREATE INDEX idx_traces_pipeline_seq ON traces(pipeline_id, tenant_id, seq);
CREATE INDEX idx_traces_tenant_created ON traces(tenant_id, created_at DESC);
"""

# ── 修前 SQL 与拼装（HEAD server.py::_query_tool_calls / _query_tool_call_stats
#    逐字；参照实现专用，修后源码里已不存在）──────────────────────────────

_LEGACY_BASE_CALLS = """
    SELECT t.trace_id, t.pipeline_id, t.created_at,
           json_extract(item.value, '$.tool_name')   AS tool_name,
           json_extract(item.value, '$.success')     AS success,
           json_extract(item.value, '$.error')       AS error,
           json_extract(item.value, '$.duration_ms') AS duration_ms,
           t.tenant_id
    FROM (
        SELECT trace_id FROM traces
        WHERE tenant_id = :t
        ORDER BY created_at DESC LIMIT :limit
    ) w
    JOIN traces t ON t.trace_id = w.trace_id,
    json_each(t.patch_data, '$.tool_results') AS item
    WHERE t.tenant_id = :t
"""

_LEGACY_BASE_STATS = """
    SELECT json_extract(item.value, '$.tool_name')  AS tool_name,
           COUNT(*) AS calls,
           SUM(CASE WHEN json_extract(item.value, '$.success') = 1 THEN 1 ELSE 0 END) AS success_calls,
           SUM(CASE WHEN json_extract(item.value, '$.success') = 0 THEN 1 ELSE 0 END) AS error_calls,
           AVG(CAST(json_extract(item.value, '$.duration_ms') AS REAL)) AS avg_duration_ms,
           MAX(t.created_at) AS last_call_at,
           t.tenant_id
    FROM (
        SELECT trace_id FROM traces
        WHERE tenant_id = :t
        ORDER BY created_at DESC LIMIT :window
    ) w
    JOIN traces t ON t.trace_id = w.trace_id,
    json_each(t.patch_data, '$.tool_results') AS item
    GROUP BY t.tenant_id, tool_name
    ORDER BY calls DESC
"""


def _legacy_calls_sql(q: dict[str, str]) -> tuple[str, dict[str, Any]]:
    """修前 _query_tool_calls 的 SQL 拼装（逐字复刻，含过滤分支）。"""
    sql = _LEGACY_BASE_CALLS
    params: dict[str, Any] = {"t": _TENANT, "limit": min(int(q.get("limit", "50") or 50), 200)}
    tool_name = q.get("tool_name", "").strip()
    status = q.get("status", "").strip()
    min_duration = q.get("min_duration", "").strip()
    if tool_name:
        sql += " AND json_extract(item.value, '$.tool_name') = :tool_name"
        params["tool_name"] = tool_name
    if status == "success":
        sql += " AND json_extract(item.value, '$.success') = 1"
    elif status == "error":
        sql += " AND json_extract(item.value, '$.success') = 0"
    if min_duration:
        try:
            min_duration_f = float(min_duration)
        except (TypeError, ValueError):
            min_duration_f = None
        if min_duration_f is not None:
            sql += " AND CAST(json_extract(item.value, '$.duration_ms') AS REAL) >= :min_duration"
            params["min_duration"] = min_duration_f
    sql += " ORDER BY t.created_at DESC LIMIT :limit"
    return sql, params


def _legacy_stats_sql(q: dict[str, str]) -> tuple[str, dict[str, Any]]:
    """修前 _query_tool_call_stats 的 SQL（窗口大小随 limit，无行级过滤）。"""
    sql = _LEGACY_BASE_STATS
    params: dict[str, Any] = {"t": _TENANT, "window": min(int(q.get("limit", "500") or 500), 2000)}
    return sql, params


def _legacy_query(db: Path, sql: str, params: dict[str, Any]) -> list[list[Any]]:
    """修前口径的取数：无授权器直连测试库（修前端点在真契约下不可执行，
    参照实现取数只能绕开授权器——这正是本修复的对象之一）。"""
    wrapped = f"SELECT * FROM ({sql}) AS _scoped WHERE tenant_id = :__tenant__"
    binds = dict(params)
    binds["__tenant__"] = _TENANT
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return [list(r) for r in conn.execute(wrapped, binds).fetchall()]
    finally:
        conn.close()


def _legacy_tool_calls(db: Path, q: dict[str, str]) -> dict[str, Any]:
    """修前 _query_tool_calls 的响应组装（逐字复刻：行序/过滤/键集）。"""
    sql, params = _legacy_calls_sql(q)
    rows = _legacy_query(db, sql, params)
    items = [
        {
            "trace_id": r[0],
            "pipeline_id": r[1],
            "created_at": r[2],
            "tool_name": r[3],
            "success": r[4],
            "error": r[5],
            "duration_ms": r[6],
        }
        for r in rows
    ]
    return {"items": items, "total": len(items)}


def _legacy_tool_call_stats(db: Path, q: dict[str, str]) -> dict[str, Any]:
    """修前 _query_tool_call_stats 的响应组装（逐字复刻）。"""
    sql, params = _legacy_stats_sql(q)
    window = params["window"]
    rows = _legacy_query(db, sql, params)
    items = [
        {
            "tool_name": r[0],
            "calls": r[1],
            "success_calls": r[2],
            "error_calls": r[3],
            "avg_duration_ms": r[4],
            "last_call_at": r[5],
        }
        for r in rows
    ]
    return {"items": items, "total": len(items), "window": window}


# ── 模拟内核授权器（与 read_faces.rs 的 authorizer 装配同规则）────────────


def _install_kernel_authorizer(conn: sqlite3.Connection) -> None:
    def auth(action: int, arg1: Any, arg2: Any, db: Any, trigger: Any) -> int:
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ and arg1 and arg1.lower() == "traces":
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    conn.set_authorizer(auth)


# ── 装载 server.py 与数据播种 ─────────────────────────────────────────────


def _load_server() -> Any:
    mod_name = "monitoring_tool_calls_window_server"
    if mod_name in sys.modules:
        del sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, _PLUGIN_DIR / "server.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


server_mod = _load_server()


@pytest.fixture(autouse=True)
def _isolated_kernel_reads() -> Any:
    """每用例前后清空 kernel_reads provider（模块级注册表隔离）。"""
    _reset_db_read()
    yield
    _reset_db_read()


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _install_db_read(db: Path) -> FakeDbRead:
    """db-read 注入走 monitoring 的 kernel_reads 缝（set_provider）。

    必须用**裸名**导入：server.py 以裸名 `import kernel_reads` 消费（插件平铺
    布局），包路径导入会得到另一个模块对象、另一个 provider 注册表。
    """
    import kernel_reads  # noqa: PLC0415 — 裸名导入（与 server.py 同一模块对象）

    fake = FakeDbRead(db, {_TOK_A: _TENANT})
    kernel_reads.set_provider("db-read", fake.provider)
    return fake


def _reset_db_read() -> None:
    import kernel_reads  # noqa: PLC0415 — 裸名导入

    kernel_reads.reset_providers()


def _seed_traces(path: Path, rows: list[tuple[str, str, str, Any]]) -> None:
    """按 (created_at, trace_id, tenant, tool_results) 播 traces 行。

    tool_results = list（展开为 tool_result 行）/ None（patch_data 无该键）/
    其他任意 JSON 值（json_each 非数组 → 0 行）。seq 按序编造。
    """
    conn = sqlite3.connect(path)
    try:
        conn.executescript(_TRACES_DDL)
        for seq, (created_at, trace_id, tenant, tool_results) in enumerate(rows):
            patch = {"tool_results": tool_results} if tool_results is not None else {}
            conn.execute(
                "INSERT INTO traces VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (trace_id, f"pipe-{trace_id[:8]}", seq, "core", "state_update",
                 json.dumps(patch), tenant, created_at),
            )
        conn.commit()
    finally:
        conn.close()


def _tool(name: str, success: Any = True, error: Any = None, duration: Any = 10) -> dict[str, Any]:
    return {"tool_name": name, "success": success, "error": error, "duration_ms": duration}


# ── 1. 授权器可执行性（修复的根本判据）────────────────────────────────────


@pytest.mark.parametrize(
    "query",
    [
        pytest.param({}, id="tool-calls"),
        pytest.param({"tool_name": "bash", "status": "error", "min_duration": "5", "limit": "50"}, id="filtered"),
    ],
)
def test_new_query_executes_under_kernel_authorizer(tmp_path: Path, query: dict[str, str]) -> None:
    """修后 SQL 在内核授权器规则下可执行；修前 SQL 在同一环境 prepare DENY。"""
    db = tmp_path / "auth.db"
    _seed_traces(db, [("2026-12-09T00:00:00Z", "t-1", _TENANT, [_tool("bash")])])

    sql, params = server_mod._tool_calls_window_sql(
        query, _TENANT, limit_key="limit", default_limit=50, max_limit=200
    )
    wrapped = f"SELECT * FROM ({sql}) AS _scoped WHERE tenant_id = :__tenant__"
    binds = dict(params)
    binds["__tenant__"] = _TENANT

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        _install_kernel_authorizer(conn)
        rows = [list(r) for r in conn.execute(wrapped, binds).fetchall()]
        assert len(rows) == 1

        _install_kernel_authorizer(conn)
        legacy_sql, legacy_params = _legacy_calls_sql(query)
        legacy_wrapped = f"SELECT * FROM ({legacy_sql}) AS _scoped WHERE tenant_id = :__tenant__"
        with pytest.raises(sqlite3.DatabaseError, match="prohibited"):
            conn.execute(legacy_wrapped, {**legacy_params, "__tenant__": _TENANT}).fetchall()
    finally:
        conn.close()


# ── 2. 等价：修后实现 == 修前 SQL + 组装（同库逐字段）──────────────────────


def _generated_tool_results(rng: Any) -> Any:
    """真实数据形态（元素为 dict）+ json_each 标量形态（数字 → 1 行全 None）。

    字符串标量形态（tool_results 或元素为 str）不进生成器：修前 SQL 对非法
    JSON 文本输入直接 malformed 炸（端点 error），修后对元素 str 容错出全
    None 行——异常路径的明确偏离，由专项测试钉住（见 scalar_collapses）。
    """
    forms = [
        _tool("bash", success=True, error=None, duration=10),
        _tool("bash", success=False, error="boom", duration=25.5),
        _tool("file", success=1, error=None, duration="100"),
        _tool("file", success=0, duration=None),
        _tool("web", duration=True),
        {"tool_name": "grep", "duration_ms": "not-a-number"},
        42,
        _tool("web", success=None, duration=None),
    ]
    roll = rng.random()
    if roll < 0.1:
        return rng.choice([None, 3])  # 键缺失 → 0 行；数字标量 → 1 行全 None
    return [rng.choice(forms) for _ in range(rng.randint(0, 6))]


def _generated_window(rng: Any) -> list[tuple[str, str, str, Any]]:
    import datetime as _dt

    now_ms = 1_700_000_000_000
    rows: list[tuple[str, str, str, Any]] = []
    for i in range(rng.randint(1, 12)):
        created = _dt.datetime.fromtimestamp(now_ms / 1000 + i, _dt.UTC).isoformat().replace("+00:00", "Z")
        tenant = _TENANT if rng.random() < 0.8 else _TENANT_B
        results = _generated_tool_results(rng)
        rows.append((created, f"trace-{i:03d}", tenant, results))
    rows.sort(key=lambda r: r[0], reverse=True)  # created_at DESC（窗口形态）
    return rows


@pytest.mark.parametrize("seed", range(8))
@pytest.mark.parametrize(
    "query",
    [
        pytest.param({}, id="no-filter"),
        pytest.param({"tool_name": "bash"}, id="by-name"),
        pytest.param({"status": "success"}, id="success-only"),
        pytest.param({"status": "error"}, id="error-only"),
        pytest.param({"min_duration": "20"}, id="min-duration"),
        pytest.param({"limit": "5"}, id="limit-5"),
    ],
)
def test_tool_calls_equivalent_to_legacy_sql(
    tmp_path: Path, seed: int, query: dict[str, str]
) -> None:
    """/tool-calls：修后实现与修前 SQL+组装在同库上逐字段一致（含他租户不可见）。"""
    rng = __import__("random").Random(f"{seed}-{sorted(query.items())}")
    rows = _generated_window(rng)
    db = tmp_path / "equiv.db"
    _seed_traces(db, rows)
    _install_db_read(db)

    got = _run(server_mod._query_tool_calls(query, _TENANT, _TOK_A))
    want = _legacy_tool_calls(db, query)

    assert got == want


@pytest.mark.parametrize("seed", range(8))
@pytest.mark.parametrize(
    "limit",
    [
        pytest.param("500", id="window-500"),
        pytest.param("3", id="window-3"),
        pytest.param("2000", id="window-2000-cap"),
    ],
)
def test_tool_call_stats_equivalent_to_legacy_sql(
    tmp_path: Path, seed: int, limit: str
) -> None:
    """/tool-calls/stats：聚合（calls/success/error/avg/last）与修前 SQL 一致。"""
    rng = __import__("random").Random(f"{seed}-{limit}")
    rows = _generated_window(rng)
    db = tmp_path / "stats.db"
    _seed_traces(db, rows)
    _install_db_read(db)

    got = _run(server_mod._query_tool_call_stats({"limit": limit}, _TENANT, _TOK_A))
    want = _legacy_tool_call_stats(db, {"limit": limit})

    assert got["window"] == want["window"]
    assert got["total"] == want["total"]
    # 组集相等（calls 并列时修前 SQL 的 ORDER BY 无第二排序键，组序未定义——
    # 修后取窗口首次出现序；等价口径 = 组集合与组内数值逐字段一致）
    assert {i["tool_name"]: i for i in got["items"]}.keys() == {
        i["tool_name"]: i for i in want["items"]
    }.keys()
    got_by_name = {i["tool_name"]: i for i in got["items"]}
    want_by_name = {i["tool_name"]: i for i in want["items"]}
    assert got_by_name == want_by_name
    # calls 非增（响应级性质）
    calls = [i["calls"] for i in got["items"]]
    assert calls == sorted(calls, reverse=True)


# ── 3. 字面期望：窗口序 / 截断 / 聚合值 / 响应形状 ────────────────────────


def test_tool_calls_window_order_and_truncation(tmp_path: Path) -> None:
    """窗口 created_at 倒序、同 trace 内数组序、limit 截断、他租户不可见。"""
    db = tmp_path / "order.db"
    _seed_traces(
        db,
        [
            ("2026-12-09T03:00:00Z", "t-3", _TENANT, [_tool("c-1"), _tool("c-2")]),
            ("2026-12-09T02:00:00Z", "t-2", _TENANT_B, [_tool("b-tenant-b")]),
            ("2026-12-09T01:00:00Z", "t-1", _TENANT, [_tool("a-1"), _tool("a-2"), _tool("a-3")]),
        ],
    )
    _install_db_read(db)

    got = _run(server_mod._query_tool_calls({}, _TENANT, _TOK_A))

    assert [i["tool_name"] for i in got["items"]] == ["c-1", "c-2", "a-1", "a-2", "a-3"]
    assert [i["trace_id"] for i in got["items"]] == ["t-3", "t-3", "t-1", "t-1", "t-1"]
    assert got["total"] == 5
    assert all(set(i) == {"trace_id", "pipeline_id", "created_at", "tool_name",
                          "success", "error", "duration_ms"} for i in got["items"])


def test_tool_calls_json_extract_scalar_collapses(tmp_path: Path) -> None:
    """json_extract 口径镜像：bool→1/0、缺键→None、数字元素/数字标量 → 全 None 行、
    缺失键 → 0 行。"""
    db = tmp_path / "scalar.db"
    _seed_traces(
        db,
        [
            ("2026-12-09T03:00:00Z", "t-3", _TENANT, [
                {"tool_name": "x", "success": True, "duration_ms": True},   # 1 / 1
                {"tool_name": "y", "success": False},                        # 0 / None
                {"tool_name": "z", "duration_ms": "12"},                     # 原样 text
                {"tool_name": "no-success"},                                 # success None
                {"duration_ms": 5},                                          # tool_name None
                42,                                                          # 数字元素 → 全 None 行
            ]),
            ("2026-12-09T02:00:00Z", "t-2", _TENANT, 3),                     # 数字标量 → 1 行全 None
            ("2026-12-09T01:00:00Z", "t-1", _TENANT, None),                  # patch_data 无键 → 0 行
        ],
    )
    _install_db_read(db)

    got = _run(server_mod._query_tool_calls({}, _TENANT, _TOK_A))

    assert [i["tool_name"] for i in got["items"]] == ["x", "y", "z", "no-success", None, None, None]
    assert [i["success"] for i in got["items"]] == [1, 0, None, None, None, None, None]
    assert [i["duration_ms"] for i in got["items"]] == [1, None, "12", None, 5, None, None]


def test_tool_calls_string_scalar_degrades_like_legacy(tmp_path: Path) -> None:
    """tool_results 为非法 JSON 文本的字符串标量：修前 json_each 对其值再解析
    直接 malformed 炸（端点 error）；修后镜像为 error 空集。"""
    db = tmp_path / "strscalar.db"
    _seed_traces(db, [("2026-12-09T01:00:00Z", "t-1", _TENANT, "scalar-not-array")])
    _install_db_read(db)

    got = _run(server_mod._query_tool_calls({}, _TENANT, _TOK_A))

    assert got["items"] == []
    assert got["total"] == 0
    assert "error" in got


def test_tool_calls_string_elem_tolerated_not_dropped(tmp_path: Path) -> None:
    """元素为字符串：修后出全 None 行（不炸、不静默丢）。

    明确偏离（交付说明记录）：修前 json_extract 对该形态直接 malformed 炸，
    整端点 error——畸形元素的容错粒度从「整查询失败」细化为「行级 None」。
    """
    db = tmp_path / "strelem.db"
    _seed_traces(db, [("2026-12-09T01:00:00Z", "t-1", _TENANT, ["not-a-dict", _tool("ok")])])
    _install_db_read(db)

    got = _run(server_mod._query_tool_calls({}, _TENANT, _TOK_A))

    assert [i["tool_name"] for i in got["items"]] == [None, "ok"]
    assert got["items"][0] == {
        "trace_id": "t-1",
        "pipeline_id": "pipe-t-1",
        "created_at": "2026-12-09T01:00:00Z",
        "tool_name": None,
        "success": None,
        "error": None,
        "duration_ms": None,
    }


def test_tool_calls_filters_literal(tmp_path: Path) -> None:
    """过滤字面期望：tool_name 精确 / success 1 与 0 / CAST REAL 与非法值忽略。"""
    db = tmp_path / "filter.db"
    _seed_traces(
        db,
        [
            ("2026-12-09T03:00:00Z", "t-3", _TENANT, [
                _tool("bash", success=True, duration=30),
                _tool("bash", success=False, error="x", duration="20"),
                _tool("bash", success="true", duration=50),   # text 不参与 success 过滤
                _tool("web", success=True, duration=10),
                _tool("bash", success=False, error="y", duration="abc"),  # CAST → 0.0
            ]),
        ],
    )
    _install_db_read(db)

    by_name = _run(server_mod._query_tool_calls({"tool_name": "bash"}, _TENANT, _TOK_A))
    assert [i["tool_name"] for i in by_name["items"]] == ["bash", "bash", "bash", "bash"]

    success_only = _run(server_mod._query_tool_calls({"status": "success"}, _TENANT, _TOK_A))
    assert [i["duration_ms"] for i in success_only["items"]] == [30, 10]

    error_only = _run(server_mod._query_tool_calls({"status": "error"}, _TENANT, _TOK_A))
    assert [i["error"] for i in error_only["items"]] == ["x", "y"]

    min_dur = _run(server_mod._query_tool_calls({"min_duration": "20"}, _TENANT, _TOK_A))
    # CAST REAL：30→30.0、"20"→20.0、50→50.0、"abc"→0.0、10→10.0 → >= 20 的前三行
    assert [i["duration_ms"] for i in min_dur["items"]] == [30, "20", 50]

    bad_dur = _run(server_mod._query_tool_calls({"min_duration": "abc"}, _TENANT, _TOK_A))
    assert bad_dur["total"] == 5, "非法 min_duration 只忽略过滤条件（修前同口径）"


def test_tool_call_stats_literal(tmp_path: Path) -> None:
    """聚合字面期望：calls/success/error 计数、AVG 忽略 NULL 与非数字、
    last_call_at = 窗口内该工具最大 created_at、窗口占位（无结果 trace）。"""
    db = tmp_path / "stats-literal.db"
    _seed_traces(
        db,
        [
            ("2026-12-09T05:00:00Z", "t-5", _TENANT, [_tool("bash", success=False, error="e", duration=40)]),
            ("2026-12-09T04:00:00Z", "t-4", _TENANT, None),  # 占窗口位，不产生计数
            ("2026-12-09T03:00:00Z", "t-3", _TENANT, [
                _tool("bash", success=True, duration=10),
                _tool("web", success=True, duration="30"),
                _tool("bash", success=True, duration=None),
            ]),
            ("2026-12-09T02:00:00Z", "t-2", _TENANT_B, [_tool("bash", success=True, duration=999)]),
        ],
    )
    _install_db_read(db)

    got = _run(server_mod._query_tool_call_stats({}, _TENANT, _TOK_A))

    assert got["window"] == 500
    items = {i["tool_name"]: i for i in got["items"]}
    assert set(items) == {"bash", "web"}
    assert items["bash"] == {
        "tool_name": "bash",
        "calls": 3,  # 40(error) + 10(ok) + None(ok)
        "success_calls": 2,
        "error_calls": 1,
        "avg_duration_ms": 25.0,  # (40 + 10) / 2；None 不参与
        "last_call_at": "2026-12-09T05:00:00Z",
    }
    assert items["web"]["calls"] == 1
    assert items["web"]["avg_duration_ms"] == 30.0
    assert got["total"] == len(got["items"])


def test_tool_call_stats_window_placeholder(tmp_path: Path) -> None:
    """窗口含无结果 trace 时不产生计数（占窗口位，诚实口径）。"""
    db = tmp_path / "window.db"
    _seed_traces(
        db,
        [
            ("2026-12-09T03:00:00Z", "t-3", _TENANT, None),
            ("2026-12-09T02:00:00Z", "t-2", _TENANT, None),
            ("2026-12-09T01:00:00Z", "t-1", _TENANT, [_tool("solo")]),
        ],
    )
    _install_db_read(db)

    got = _run(server_mod._query_tool_call_stats({"limit": "2"}, _TENANT, _TOK_A))

    assert got["window"] == 2
    assert got["items"] == [], "limit=2 窗口 = 最新两条 trace（均无 tool_results）→ 无计数行"
    assert got["total"] == 0


# ── 4. 降级：契约失败 / 解析失败 → error 空集（修前同形态）────────────────


def test_tool_calls_degrades_on_contract_error() -> None:
    """db-read 契约失败：items 空集 + error 字段（修前同形态，不抛）。"""
    _install_db_read(Path("unused.db"))

    got = _run(server_mod._query_tool_calls({}, _TENANT, _TOK_A))

    assert got["items"] == []
    assert got["total"] == 0
    assert "error" in got


def test_tool_calls_degrades_without_tenant() -> None:
    """租户身份缺失：fail-closed 空集（不查询）。"""
    fake = _install_db_read(Path("unused.db"))

    got_calls = _run(server_mod._query_tool_calls({}, "", _TOK_A))
    got_stats = _run(server_mod._query_tool_call_stats({}, "", _TOK_A))

    assert got_calls == {"items": [], "total": 0, "error": "missing tenant identity"}
    assert got_stats == {"items": [], "total": 0, "window": 0, "error": "missing tenant identity"}
    assert fake.calls == []


def test_tool_calls_error_shape_on_contract_failure(tmp_path: Path) -> None:
    """契约失败时 stats 响应携带 window 字段（修前形状）。"""
    _install_db_read(Path("unused.db"))

    got = _run(server_mod._query_tool_call_stats({}, _TENANT, _TOK_A))

    assert got["items"] == []
    assert got["total"] == 0
    assert got["window"] == 500
    assert "error" in got
