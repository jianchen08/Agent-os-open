# @feature: FP-0.2.五 审批闭环 | @ci: python-coverage
"""审批 inbox 读面窄查询测试。

读面契约（plugins/shared/approval/server.py ``_approval_inbox_payload``）：收件箱
只按 ``approval.tickets.`` 前缀取当前租户的 state 行（db-read 契约
pipeline_state_resolved 数据面，tenant 档；FP-PSLIST：该面声明 blob 重建列，
大值票据内容可读），不再拉全量 ``pipeline-state.list``。

三层断言：
1. 字面期望：分组 / 排序 / ``?pipeline_id=`` / 已消费两种形态的排除——期望值写死，
   不依赖参照实现；
2. 等价：输出与「旧聚合口径喂以含票面键的全量行」逐字段一致（参照实现
   ``_legacy_inbox_from_list_rows`` 取代改动前的聚合逻辑本体；内核摘要行键序 =
   BTreeMap 升序，由 ``_list_rows_to_table_rows`` 的行序假设显式给出）；
3. 降级与大值形态：db-read 能力缺席/查询失败 → 空 inbox + warning；blob_ref 形态
   的票内容经面重建后照常入箱；悬空（value 仍 blob 编号）显式告警、不静默丢、
   不影响同批正常票。

db-read 用共享测试替身 ``FakeDbRead``（真 SQL 落测试自有 sqlite 文件，tenant 档
包装收窄同式），不是内核库。
"""

from __future__ import annotations

import base64
import importlib.util
import json
import logging
import random
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

# SDK 路径（agentos_plugin_sdk 未安装时）
_SDK_DIR = Path(__file__).resolve().parents[3] / "sdk" / "src"
if str(_SDK_DIR) not in sys.path:
    sys.path.insert(0, str(_SDK_DIR))

# plugins/shared 根（http_json / db_read / _libs 测试替身裸名导入）
_SHARED_ROOT = Path(__file__).resolve().parents[1]
if str(_SHARED_ROOT) not in sys.path:
    sys.path.insert(0, str(_SHARED_ROOT))

from _libs.testing.db_read_fake import FakeDbRead  # noqa: E402 — 共享测试基建

from agentos_plugin_sdk.db_read import DbReadQueryError  # noqa: E402

_MOD_NAME = "approval_server_inbox_read_test"
_INBOX_PATH = "/ext/approval_service/approval/inbox"
_TOKEN = "Bearer tok-a"
_TENANT = "tenant-a"
_PREFIX = "approval.tickets."

# 内核 pipeline_state 表形态（kernel/crates/engine/src/store/schema.rs
# PIPELINE_STATE_DDL）：索引与真库一致，前缀区间走哪个索引可在测试库上复现。
_PIPELINE_STATE_DDL = """
CREATE TABLE pipeline_state (
    pipeline_id  TEXT NOT NULL,
    field_key    TEXT NOT NULL,
    value        TEXT NOT NULL,
    value_kind   TEXT NOT NULL DEFAULT 'str',
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (pipeline_id, field_key, tenant_id)
);
CREATE INDEX idx_state_key_value ON pipeline_state(tenant_id, field_key, value);
"""

# 表行：(pipeline_id, field_key, value, value_kind, tenant_id)
_StateRow = tuple[str, str, str, str, str]


def _load_server() -> Any:
    """动态加载 server.py（每次新建，模块级 plugin 状态跨测试隔离）。"""
    if _MOD_NAME in sys.modules:
        del sys.modules[_MOD_NAME]
    spec = importlib.util.spec_from_file_location(_MOD_NAME, _PLUGIN_DIR / "server.py")
    assert spec is not None, "Cannot load server.py"
    assert spec.loader is not None, "Cannot load server.py"
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MOD_NAME] = module
    spec.loader.exec_module(module)
    return module


def _make_db(tmp_path: Path, rows: list[_StateRow]) -> Path:
    """测试自有 sqlite 文件：内核 pipeline_state 表形态 + 播种行。"""
    db_path = tmp_path / "agentos_kernel.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(_PIPELINE_STATE_DDL)
    conn.executemany(
        "INSERT INTO pipeline_state (pipeline_id, field_key, value, value_kind, tenant_id, updated_at)"
        " VALUES (?, ?, ?, ?, ?, '2026-12-09T00:00:00Z')",
        rows,
    )
    conn.commit()
    conn.close()
    return db_path


def _ticket(ticket_id: str, **over: Any) -> dict[str, Any]:
    """human/service.py ``_make_ticket`` 的落盘形态（取与读面相关的字段）。"""
    ticket: dict[str, Any] = {
        "ticket_id": ticket_id,
        "title": f"title-{ticket_id}",
        "status": "pending",
        "options": ["A", "B"],
        "decision": None,
        "consumed_at": None,
    }
    ticket.update(over)
    return ticket


def _ticket_row(pipeline_id: str, ticket: dict[str, Any], tenant: str = _TENANT) -> _StateRow:
    return (
        pipeline_id,
        _PREFIX + str(ticket["ticket_id"]),
        json.dumps(ticket, sort_keys=True, separators=(",", ":")),
        "json",
        tenant,
    )


def _encode_state_value(value: Any) -> tuple[str, str]:
    """内核 encode_state_value 的写入形态：(value 文本, value_kind)。"""
    if value is None:
        return "", "null"
    if isinstance(value, bool):
        return ("true" if value else "false"), "bool"
    if isinstance(value, int):
        return str(value), "int"
    if isinstance(value, float):
        return repr(value), "real"
    if isinstance(value, str):
        return value, "str"
    return json.dumps(value, sort_keys=True, separators=(",", ":")), "json"


def _list_rows_to_table_rows(rows: list[dict[str, Any]], tenant: str = _TENANT) -> list[_StateRow]:
    """全量 list 行（含票面键）→ pipeline_state 表行；行内每个键各落一行。"""
    out: list[_StateRow] = []
    for row in rows:
        for key, value in row.items():
            if key in ("pipeline_id", "thread_id", "source"):
                continue  # list 行元字段，不是 state 键
            text, kind = _encode_state_value(value)
            out.append((str(row["pipeline_id"]), key, text, kind, tenant))
    return out


def _legacy_inbox_from_list_rows(rows: list[dict[str, Any]], query: dict[str, str]) -> dict[str, Any]:
    """旧聚合口径的参照实现（改动前 ``_approval_inbox_payload`` 的聚合本体）。

    入参 = ``pipeline-state.list`` 的全量行；行内键序即迭代序（内核摘要行 =
    serde_json BTreeMap 升序）。只替换数据来源，不改任何聚合语义。
    """
    want = str(query.get("pipeline_id") or "")
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        pid = str(row.get("pipeline_id") or "")
        if not pid or (want and pid != want):
            continue
        for key, ticket in row.items():
            if not key.startswith(_PREFIX) or not isinstance(ticket, dict):
                continue
            if ticket.get("consumed_at") or row.get(f"{key}.consumed_at"):
                continue
            groups.setdefault(pid, []).append(ticket)
    pipelines = [
        {
            "pipeline_id": pid,
            "tickets": sorted(tickets, key=lambda t: 0 if t.get("status") == "pending" else 1),
        }
        for pid, tickets in sorted(groups.items())
    ]
    return {"pipelines": pipelines}


class _RecordingStateCap:
    """假 pipeline-state 能力：只记录 list 被问次数（收件箱不得再问它）。"""

    def __init__(self) -> None:
        self.list_calls = 0

    async def call(self, method: str, params: dict[str, Any]) -> Any:
        if method == "list":
            self.list_calls += 1
        return []


async def _inbox(server: Any, query: dict[str, str] | None = None) -> dict[str, Any]:
    """GET inbox 端点（经 http.handle 分发）→ 解包后的 JSON 载荷。"""
    res = await server.http_handle(
        path=_INBOX_PATH,
        method="GET",
        query=query or {},
        headers={"authorization": _TOKEN},
    )
    assert res.get("success") is True
    return json.loads(base64.b64decode(res["data"]["body"]))


def _install(server: Any, fake: FakeDbRead) -> FakeDbRead:
    server.plugin._capabilities["db-read"] = fake  # type: ignore[attr-defined]
    return fake


@pytest.fixture(scope="module")
def server_mod() -> Any:
    """纯函数测试共用一份 server 模块（前缀上界 / 标量解码 / SQL 常量无模块级状态依赖）。"""
    return _load_server()


# ══ 1. 读面只按键前缀取行，不再拉全量 list ════════════════════════════════


async def test_inbox_reads_by_key_prefix_and_never_lists_all_state(tmp_path: Path) -> None:
    """收件箱只查 approval.tickets.* 行：不出现在该前缀下的键不取，也不问全量 list。"""
    server = _load_server()
    state_cap = _RecordingStateCap()
    server.plugin._capabilities["pipeline-state"] = state_cap  # type: ignore[attr-defined]
    db = _make_db(
        tmp_path,
        [
            _ticket_row("p1", _ticket("ap-1")),
            ("p2", "task.status", "running", "str", _TENANT),
            ("p3", "approval.inbox_rev", "7", "int", _TENANT),
        ],
    )
    _install(server, FakeDbRead(db, {_TOKEN: _TENANT}))

    payload = await _inbox(server)

    assert payload == {"pipelines": [{"pipeline_id": "p1", "tickets": [_ticket("ap-1")]}]}
    assert state_cap.list_calls == 0, "收件箱不得再拉全量 pipeline-state.list"


async def test_inbox_query_targets_pipeline_state_face_with_prefix_range(tmp_path: Path) -> None:
    """取数一条 SQL：pipeline_state 数据面、前缀闭开区间两个绑定值、原样转发 Authorization。"""
    server = _load_server()
    fake = _install(server, FakeDbRead(_make_db(tmp_path, []), {_TOKEN: _TENANT}))

    await _inbox(server)

    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["face"] == "pipeline_state_resolved"
    assert call["_authorization"] == _TOKEN, "身份经 Authorization 原头由内核复权"
    assert call["params"] == {"prefix": "approval.tickets.", "prefix_upper": "approval.tickets/"}
    sql = str(call["sql"])
    assert ":prefix" in sql, "前缀值走绑定参数，不拼进 SQL 文本"
    assert ":prefix_upper" in sql, "前缀值走绑定参数，不拼进 SQL 文本"
    assert "tenant_id" in sql, "尾列投影真实租户列，供契约收窄谓词引用"


def test_inbox_query_plan_is_index_range_on_tenant_and_field_key(tmp_path: Path, server_mod: Any) -> None:
    """契约包装后的计划 = idx_state_key_value 上 (tenant_id, field_key) 双列范围。

    按键前缀扫必须落在 ``field_key`` 的索引范围上：退回「函数包列」写法
    （substr(field_key, …) = ?）时 field_key 只能逐项过滤，计划随之退化。
    """
    db_path = _make_db(tmp_path, [_ticket_row("p1", _ticket("ap-1"))])
    sql = server_mod._INBOX_TICKET_ROWS_SQL
    wrapped = f"SELECT * FROM ({sql}) AS _scoped WHERE tenant_id = :__tenant__"
    binds = {
        "prefix": server_mod._TICKET_KEY_PREFIX,
        "prefix_upper": server_mod._TICKET_KEY_PREFIX_UPPER,
        "__tenant__": _TENANT,
    }
    conn = sqlite3.connect(db_path)
    try:
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + wrapped, binds)]
    finally:
        conn.close()

    assert len(plan) == 1, plan
    assert "SEARCH pipeline_state USING INDEX idx_state_key_value" in plan[0]
    assert "tenant_id=?" in plan[0]
    assert "field_key>?" in plan[0]
    assert "field_key<?" in plan[0]


# ══ 2. 字面期望：分组 / 排序 / 过滤 / 已消费两种形态 ══════════════════════


async def test_inbox_groups_by_pipeline_with_pending_first(tmp_path: Path) -> None:
    """按管道分组、组按 pipeline_id 升序；组内待决优先，同状态保持票面键升序。"""
    server = _load_server()
    _install(
        server,
        FakeDbRead(
            _make_db(
                tmp_path,
                [
                    _ticket_row("p2", _ticket("b-2"), _TENANT),
                    _ticket_row("p1", _ticket("c-1", status="approved")),
                    _ticket_row("p1", _ticket("a-1", status="denied")),
                    _ticket_row("p1", _ticket("d-1")),
                    _ticket_row("p1", _ticket("b-1")),
                ],
            ),
            {_TOKEN: _TENANT},
        ),
    )

    payload = await _inbox(server)

    assert payload == {
        "pipelines": [
            {
                "pipeline_id": "p1",
                "tickets": [
                    _ticket("b-1"),
                    _ticket("d-1"),
                    _ticket("a-1", status="denied"),
                    _ticket("c-1", status="approved"),
                ],
            },
            {"pipeline_id": "p2", "tickets": [_ticket("b-2")]},
        ]
    }


async def test_inbox_filters_by_pipeline_id(tmp_path: Path) -> None:
    """?pipeline_id= 只返回该管道。"""
    server = _load_server()
    _install(
        server,
        FakeDbRead(
            _make_db(
                tmp_path,
                [_ticket_row("p1", _ticket("a-1")), _ticket_row("p2", _ticket("a-2"))],
            ),
            {_TOKEN: _TENANT},
        ),
    )

    payload = await _inbox(server, {"pipeline_id": "p2"})

    assert payload == {"pipelines": [{"pipeline_id": "p2", "tickets": [_ticket("a-2")]}]}


@pytest.mark.parametrize(
    ("marker_value", "excluded"),
    [
        pytest.param(("2026-12-09T00:00:00+00:00", "str"), True, id="truthy-timestamp"),
        pytest.param(("", "str"), False, id="empty-string"),
        pytest.param(("", "null"), False, id="null"),
        pytest.param(("0", "int"), False, id="zero-int"),
        pytest.param(("false", "bool"), False, id="false-bool"),
        pytest.param(('"x"', "json"), True, id="truthy-json-string"),
        pytest.param(("null", "json"), False, id="json-null"),
    ],
)
async def test_inbox_sibling_consumed_marker_excludes_only_when_truthy(
    tmp_path: Path, marker_value: tuple[str, str], excluded: bool
) -> None:
    """已消费兄弟标记键 <key>.consumed_at：取值判真才排除该票（与内核解码后的真值一致）。"""
    server = _load_server()
    _install(
        server,
        FakeDbRead(
            _make_db(
                tmp_path,
                [
                    _ticket_row("p1", _ticket("a-1")),
                    ("p1", _PREFIX + "a-1.consumed_at", marker_value[0], marker_value[1], _TENANT),
                    _ticket_row("p1", _ticket("b-1")),
                ],
            ),
            {_TOKEN: _TENANT},
        ),
    )

    payload = await _inbox(server)

    titles = [t["title"] for t in payload["pipelines"][0]["tickets"]]
    assert ("title-a-1" in titles) is (not excluded)
    assert "title-b-1" in titles, "兄弟标记只作用于对应票"


async def test_inbox_excludes_ticket_consumed_in_dict(tmp_path: Path) -> None:
    """已消费内嵌形态：ticket.consumed_at 非空不进 inbox；已决未消费仍在。"""
    server = _load_server()
    decided = _ticket("a-7", status="approved", consumed_at="2026-11-20T10:00:00+08:00")
    _install(
        server,
        FakeDbRead(
            _make_db(
                tmp_path,
                [_ticket_row("p1", decided), _ticket_row("p1", _ticket("a-1", status="approved"))],
            ),
            {_TOKEN: _TENANT},
        ),
    )

    payload = await _inbox(server)

    assert payload == {"pipelines": [{"pipeline_id": "p1", "tickets": [_ticket("a-1", status="approved")]}]}


async def test_inbox_skips_non_object_values_under_prefix(tmp_path: Path) -> None:
    """前缀下的标量行不是票：各 value_kind 都按内核口径解码，非对象一律跳过。"""
    server = _load_server()
    scalars: list[Any] = ["plain", 7, 1.5, True, None, '["not", "object"]', "{broken json"]
    rows = [_ticket_row("p1", _ticket("a-1"))]
    for i, value in enumerate(scalars):
        text, kind = _encode_state_value(value)
        if value == "{broken json":
            kind = "json"
        rows.append(("p1", f"{_PREFIX}scalar-{i}", text, kind, _TENANT))
    _install(server, FakeDbRead(_make_db(tmp_path, rows), {_TOKEN: _TENANT}))

    payload = await _inbox(server)

    assert payload == {"pipelines": [{"pipeline_id": "p1", "tickets": [_ticket("a-1")]}]}


async def test_inbox_empty_when_no_ticket_rows(tmp_path: Path) -> None:
    """无票：pipelines 空数组；他前缀的行不取。"""
    server = _load_server()
    _install(
        server,
        FakeDbRead(
            _make_db(tmp_path, [("p1", "task.status", "running", "str", _TENANT)]),
            {_TOKEN: _TENANT},
        ),
    )

    assert await _inbox(server) == {"pipelines": []}


async def test_inbox_only_sees_caller_tenant_rows(tmp_path: Path) -> None:
    """租户收窄由契约内建（调用方不写租户谓词）：他租户的票不可见。"""
    server = _load_server()
    _install(
        server,
        FakeDbRead(
            _make_db(
                tmp_path,
                [
                    _ticket_row("p1", _ticket("a-1"), tenant=_TENANT),
                    _ticket_row("p1", _ticket("b-1"), tenant="tenant-b"),
                ],
            ),
            {_TOKEN: _TENANT},
        ),
    )

    payload = await _inbox(server)

    assert payload == {"pipelines": [{"pipeline_id": "p1", "tickets": [_ticket("a-1")]}]}


# ══ 3. 等价：旧聚合口径喂含票面键的全量行 ════════════════════════════════


def _generated_list_rows(rng: random.Random) -> list[dict[str, Any]]:
    """确定性随机场景：多管道 × 多票，四种消费形态 + 前缀下标量 + 非票面键。"""
    rows: list[dict[str, Any]] = []
    for i in range(rng.randint(1, 5)):
        pid = f"p{i}"
        fields: dict[str, Any] = {"task.status": rng.choice(["running", "completed"])}
        for _ in range(rng.randint(0, 4)):
            ticket_id = f"t{rng.randint(0, 999):03d}-{rng.randint(0, 9)}"
            ticket = _ticket(
                ticket_id,
                status=rng.choice(["pending", "pending", "approved", "denied", "cancelled"]),
                blocking=rng.choice([True, False]),
            )
            form = rng.choice(["open", "consumed_in_dict", "sibling_truthy", "sibling_falsy"])
            if form == "consumed_in_dict":
                ticket["consumed_at"] = "2026-12-09T00:00:00+00:00"
            elif form == "sibling_truthy":
                fields[f"{_PREFIX}{ticket_id}.consumed_at"] = "2026-12-09T00:00:00+00:00"
            elif form == "sibling_falsy":
                fields[f"{_PREFIX}{ticket_id}.consumed_at"] = rng.choice(["", None, 0, False])
            fields[_PREFIX + ticket_id] = ticket
        if rng.random() < 0.4:
            fields[f"{_PREFIX}scalar"] = rng.choice(["x", 3, None, 2.5])
        row: dict[str, Any] = {"pipeline_id": pid, "thread_id": pid, "source": "memory"}
        row.update({key: fields[key] for key in sorted(fields)})
        rows.append(row)
    return rows


@pytest.mark.parametrize("seed", range(12))
async def test_inbox_equivalent_to_legacy_aggregation_on_full_rows(tmp_path: Path, seed: int) -> None:
    """表行乱序入库 + 他租户诱饵行在场：输出仍与旧聚合口径逐字段一致。"""
    rng = random.Random(seed)
    list_rows = _generated_list_rows(rng)
    table_rows = _list_rows_to_table_rows(list_rows)
    decoys = _list_rows_to_table_rows(list_rows, tenant="tenant-b")
    rng.shuffle(table_rows)
    server = _load_server()
    _install(server, FakeDbRead(_make_db(tmp_path, table_rows + decoys), {_TOKEN: _TENANT}))

    for query in ({}, {"pipeline_id": "p0"}, {"pipeline_id": "absent"}):
        assert await _inbox(server, query) == _legacy_inbox_from_list_rows(list_rows, query)


# ══ 4. 大值形态：blob_ref 票显式告警，不静默丢 ════════════════════════════


def _oversized_ticket(ticket_id: str) -> dict[str, Any]:
    """合成的超阈值票：序列化后超过内核 STATE_BLOB_REF_THRESHOLD_BYTES(4096)。"""
    return _ticket(ticket_id, description="说明" * 2000)


async def test_inbox_warns_on_blob_ref_ticket_and_keeps_other_tickets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """不可重建的 blob_ref 票（悬空/面未声明重建）：告警带 pipeline_id 与
    ticket_id，同批正常票照常返回。"""
    oversized = _oversized_ticket("ap-big")
    assert len(json.dumps(oversized).encode()) > 4096, "合成票须确实超过 blob 化阈值"
    server = _load_server()
    caplog.set_level(logging.WARNING, logger=_MOD_NAME)
    _install(
        server,
        FakeDbRead(
            _make_db(
                tmp_path,
                [
                    # 写侧对超阈值值的落库形态：value = blob 编号，value_kind = blob_ref
                    ("p1", _PREFIX + "ap-big", "c" * 64, "blob_ref", _TENANT),
                    _ticket_row("p1", _ticket("ap-1")),
                    ("p2", _PREFIX + "ap-big2", "d" * 64, "blob_ref", _TENANT),
                ],
            ),
            {_TOKEN: _TENANT},
        ),
    )

    payload = await _inbox(server)

    assert payload == {
        "pipelines": [
            {"pipeline_id": "p1", "tickets": [_ticket("ap-1")]},
        ]
    }
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2, "每个不可重建的 blob_ref 票每请求告警一次"
    assert any("pipeline_id=p1" in m and "ticket_id=ap-big" in m for m in warnings)
    assert any("pipeline_id=p2" in m and "ticket_id=ap-big2" in m for m in warnings)


async def test_inbox_reads_blob_ticket_content_via_resolved_face(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """pipeline_state_resolved 面（FP-PSLIST）：blob_ref 票 value 已由内核重建为
    内容原文 → 照常进 inbox 且不告警；悬空（value 仍 blob 编号）→ 告警 +
    不进 inbox。"""
    oversized = _oversized_ticket("ap-big-resolved")
    server = _load_server()
    caplog.set_level(logging.WARNING, logger=_MOD_NAME)
    _install(
        server,
        FakeDbRead(
            _make_db(
                tmp_path,
                [
                    # 内核重建后的形态：value = 内容原文（写盘编码文本），value_kind 保持 blob_ref
                    ("p1", _PREFIX + "ap-big-resolved", json.dumps(oversized), "blob_ref", _TENANT),
                    # 悬空：blob 已被清理，value 仍是 blob 编号
                    ("p1", _PREFIX + "ap-gone", "0" * 64, "blob_ref", _TENANT),
                ],
            ),
            {_TOKEN: _TENANT},
        ),
    )

    payload = await _inbox(server)

    assert payload == {
        "pipelines": [
            {"pipeline_id": "p1", "tickets": [oversized]},
        ]
    }
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, "只有悬空票告警一次"
    assert "ticket_id=ap-gone" in warnings[0]


async def test_inbox_no_warning_on_normal_tickets(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """正常路径不误报：只有 json 形态的票时没有任何 warning。"""
    server = _load_server()
    caplog.set_level(logging.WARNING, logger=_MOD_NAME)
    _install(
        server,
        FakeDbRead(
            _make_db(
                tmp_path,
                [
                    _ticket_row("p1", _ticket("a-1")),
                    ("p1", _PREFIX + "a-1.consumed_at", "", "str", _TENANT),
                ],
            ),
            {_TOKEN: _TENANT},
        ),
    )

    payload = await _inbox(server)

    assert [p["pipeline_id"] for p in payload["pipelines"]] == ["p1"]
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


# ══ 5. 降级：db-read 能力缺席 / 查询失败 → 空 inbox + warning ══════════════


async def test_inbox_degrades_when_db_read_capability_missing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """db-read 能力缺席：空 inbox（读面降级不崩）+ warning。"""
    server = _load_server()
    server.plugin._capabilities.pop("db-read", None)  # type: ignore[attr-defined]
    caplog.set_level(logging.WARNING, logger=_MOD_NAME)

    assert await _inbox(server) == {"pipelines": []}
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(FakeDbRead(Path("unused.db"), {}, fail=RuntimeError("channel down")), id="channel-error"),
        pytest.param(FakeDbRead(Path("unused.db"), {}, fail=DbReadQueryError("boom")), id="contract-error"),
    ],
)
async def test_inbox_degrades_when_query_fails(failure: FakeDbRead, caplog: pytest.LogCaptureFixture) -> None:
    """查询通道异常 / 契约错误：空 inbox + warning，不向上抛。"""
    server = _load_server()
    _install(server, failure)
    caplog.set_level(logging.WARNING, logger=_MOD_NAME)

    assert await _inbox(server) == {"pipelines": []}
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


async def test_inbox_degrades_when_identity_rejected(tmp_path: Path) -> None:
    """内核信封非 200（如缺凭证 401 / 档位拒绝 403）：空 inbox。"""
    server = _load_server()
    _install(
        server,
        FakeDbRead(_make_db(tmp_path, [_ticket_row("p1", _ticket("a-1"))]), {_TOKEN: _TENANT}),
    )

    res = await server.http_handle(path=_INBOX_PATH, method="GET", query={}, headers={})
    payload = json.loads(base64.b64decode(res["data"]["body"]))

    assert res["success"] is True
    assert payload == {"pipelines": []}


async def test_inbox_skips_malformed_rows(tmp_path: Path) -> None:
    """畸形行（非列表 / 列数不足）跳过，不让单行异常炸整个读面。"""
    server = _load_server()

    class _RaggedDbRead(FakeDbRead):
        async def call(self, method: str, params: dict[str, Any], timeout: float | None = None) -> Any:
            envelope = await super().call(method, params, timeout)
            assert isinstance(envelope, dict)
            assert envelope.get("status") == 200
            body = envelope["body"]
            assert isinstance(body, dict)
            body["rows"] = ["not-a-row", ["p9"], *body["rows"]]
            return envelope

    _install(server, _RaggedDbRead(_make_db(tmp_path, [_ticket_row("p1", _ticket("a-1"))]), {_TOKEN: _TENANT}))

    assert await _inbox(server) == {"pipelines": [{"pipeline_id": "p1", "tickets": [_ticket("a-1")]}]}


# ══ 6. 纯函数：前缀上界 / 标量解码（镜像内核口径） ════════════════════════


@pytest.mark.parametrize(
    ("prefix", "expected"),
    [
        pytest.param("approval.tickets.", "approval.tickets/", id="ascii-tail"),
        pytest.param("a.é", "a.ê", id="multibyte-tail"),
        pytest.param("票.\U0010ffff", "票/", id="max-codepoint-tail-dropped"),
        pytest.param("\ud7ff", "\ue000", id="surrogate-gap-skipped"),
    ],
)
def test_prefix_upper_bound(prefix: str, expected: str, server_mod: Any) -> None:
    """闭开区间上界 = 大于「以 prefix 开头的全部键」的最小前缀。"""
    upper = server_mod._prefix_upper_bound(prefix)

    assert upper == expected
    # 性质：闭开区间 [prefix, upper) 恰好覆盖以 prefix 开头的全部键
    for suffix in ("", "z", "\U0010ffff\U0010ffff", "abc.consumed_at"):
        assert prefix <= prefix + suffix < upper
    assert prefix[:-1] < prefix, "前一档的键被下界排除"


def test_prefix_upper_bound_rejects_prefix_without_successor(server_mod: Any) -> None:
    """全是最大码点的前缀没有下一个前缀：显式拒绝，不静默退化成错误区间。"""
    with pytest.raises(ValueError, match="没有下一个前缀"):
        server_mod._prefix_upper_bound("\U0010ffff")


@pytest.mark.parametrize(
    ("kind", "raw", "expected"),
    [
        pytest.param("json", '{"a": 1, "b": [true, null]}', {"a": 1, "b": [True, None]}, id="json"),
        pytest.param("json", "{broken", "{broken", id="json-broken-falls-back-to-text"),
        pytest.param("str", "plain 文本", "plain 文本", id="str"),
        pytest.param("null", "", None, id="null"),
        pytest.param("bool", "true", True, id="bool-true"),
        pytest.param("bool", "false", False, id="bool-false"),
        pytest.param("bool", "TRUE", False, id="bool-case-sensitive"),
        pytest.param("int", "-42", -42, id="int-negative"),
        pytest.param("int", "9223372036854775807", 9223372036854775807, id="int-max"),
        pytest.param("int", "9223372036854775808", "9223372036854775808", id="int-overflow-falls-back"),
        pytest.param("int", " 7 ", " 7 ", id="int-whitespace-falls-back"),
        pytest.param("int", "1_0", "1_0", id="int-underscore-falls-back"),
        pytest.param("real", "1.5", 1.5, id="real"),
        pytest.param("real", "abc", "abc", id="real-broken-falls-back"),
        pytest.param("unknown-kind", "[1, 2]", [1, 2], id="unknown-kind-parsed-as-json"),
        pytest.param("json", None, "", id="json-null-column"),
    ],
)
def test_decode_state_value_mirrors_kernel(kind: str, raw: Any, expected: Any, server_mod: Any) -> None:
    """标量解码镜像内核 decode_state_value：按 value_kind 还原，损坏值降级为原始字符串。"""
    assert server_mod._decode_state_value(kind, raw) == expected
