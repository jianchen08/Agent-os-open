# @feature: FP-0.2.二 内部模块 manifest | @ci: python-coverage
"""cost_control traces 用量读面 SQL 聚合测试（PL-2 第 2 项）。

读面结构（返回语义与形状不变，明细照返回）：
- `_trace_usage_stats`：**一条** SQL 聚合（按 租户×日×月窗×模型 分组）出
  daily/monthly/total/by_model——/usage/statistics 只发这一条；
- `_trace_usage_records`：明细查询，仅 /report 消费；total/by_model 从同一
  明细行集累计（`_stats_from_records`）——/report 只发明细一条。

三层断言：
1. 等价：新读面（聚合 SQL + 归并）与「修前明细行 Python 累计」逐字段一致——
   参照实现吃同一库上修前明细 SQL 的真实返回（含 "unknown" 归桶、null tokens
   计 0、窗口按 UTC），不在测试里硬造行；
2. 字面期望：多天/多模型/null tokens/数字模型的归并与窗口取值写死；
3. 分流与降级：statistics 不再发明细查询；聚合失败 → 统计全 0 + warn（原降级
   语义）；明细失败 → records 空但统计保留（异常路径细粒度化，交付说明记录）。

db-read 用共享替身 FakeDbRead（真 SQL 落测试自有 sqlite 文件），不是内核库。
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import importlib.util
import json
import logging
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent  # plugins/shared/cost_control/
while str(_PLUGIN_DIR) in sys.path:
    sys.path.remove(str(_PLUGIN_DIR))
sys.path.insert(0, str(_PLUGIN_DIR))

# 裸名逐出（平铺名遍布各插件，防别的插件占位）
for _bare in ("exceptions", "budget_manager", "config"):
    sys.modules.pop(_bare, None)

from budget_manager import reset_budget_manager  # noqa: E402

_SHARED_ROOT = str(_PLUGIN_DIR.parent)
if _SHARED_ROOT not in sys.path:
    sys.path.insert(0, _SHARED_ROOT)

from _libs.testing.db_read_fake import FakeDbRead  # noqa: E402 — 共享测试基建

_TOK_A = "Bearer tok-a"
_TENANT = "tenant-a"
_AUTH_HEADERS = {"X-AgentOS-Tenant": _TENANT, "authorization": _TOK_A}

# 修前明细 SQL（server.py 逐字，等价测试的参照数据来源）——明细查询修后原样保留
_LEGACY_DETAIL_SQL = (
    "SELECT json_extract(patch_data, '$.llm_usage.input_tokens'),"
    "       json_extract(patch_data, '$.llm_usage.output_tokens'),"
    "       json_extract(patch_data, '$.llm_usage.total_tokens'),"
    "       json_extract(patch_data, '$.llm_model'),"
    "       created_at, tenant_id"
    " FROM traces WHERE json_extract(patch_data, '$.llm_usage') IS NOT NULL"
)


def _load_server() -> Any:
    """动态加载 cost_control/server.py（唯一模块名，隔离模块级单例）。"""
    mod_name = "cost_control_usage_sql_server"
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


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _decode(result: dict[str, Any]) -> tuple[int, Any]:
    assert result["success"], result
    resp = result["data"]
    return resp["status"], json.loads(base64.b64decode(resp["body"]))


def _install_db_read(db: Path) -> FakeDbRead:
    fake = FakeDbRead(db, {_TOK_A: _TENANT})
    server_mod.plugin._capabilities["db-read"] = fake
    return fake


def _seed_traces(path: Path, rows: list[tuple[Any, Any, str]]) -> None:
    """traces 表（列形态对齐内核 traces 表）：按 (total_tokens, model, created_at) 播行。"""
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE traces (trace_id TEXT, plugin_id TEXT, patch_data TEXT,"
            " tenant_id TEXT, created_at TEXT)"
        )
        for i, (total, model, created_at) in enumerate(rows):
            usage = {"input_tokens": 0, "output_tokens": 0}
            if total is not None:
                usage["total_tokens"] = total
            conn.execute(
                "INSERT INTO traces VALUES (?, ?, ?, ?, ?)",
                (
                    f"t-{i}",
                    "core",
                    json.dumps({"llm_usage": usage, "llm_model": model}),
                    _TENANT,
                    created_at,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _legacy_stats_from_detail_rows(detail_rows: list[list[Any]]) -> dict[str, Any]:
    """修前聚合口径的参照实现：明细行 Python 累计 + daily/monthly 两条窗口 SQL 的语义。

    daily/monthly 在修前来自两条独立聚合 SQL（UTC 今日 / 当月，SUM 忽略 NULL
    tokens）；参照实现按同一窗口谓词对明细行求和——与 SQL 结果逐字段同口径。
    """
    stats: dict[str, Any] = {"daily": 0, "monthly": 0, "total": 0, "by_model": {}, "records": []}
    today = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d")
    month = today[:7]
    for _inp, _out, raw_total, raw_model, created_at, _tenant in detail_rows:
        total = int(raw_total) if raw_total is not None else 0
        stats["total"] += total
        if str(created_at or "")[:10] == today:
            stats["daily"] += total
        if str(created_at or "")[:7] == month:
            stats["monthly"] += total
        model = str(raw_model or "unknown")
        stats["by_model"][model] = stats["by_model"].get(model, 0) + total
        stats["records"].append(
            {"tokens": total, "model": model, "timestamp": str(created_at or "")}
        )
    return stats


def _legacy_detail_rows(db: Path) -> list[list[Any]]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return [list(r) for r in conn.execute(_LEGACY_DETAIL_SQL).fetchall()]
    finally:
        conn.close()


def _utc_stamp(dt: datetime.datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


# ══ 1. 等价：新读面（SQL 聚合）== 修前明细行 Python 累计 ══════════════════


def _generated_rows(rng: Any) -> list[tuple[Any, Any, str]]:
    """确定性随机场景：多天 × 多模型 × null tokens × 空模型 × 数字模型。

    llm_model 形态取真实数据面（text/null；快照 43,007 行全是 text 与 null）。
    """
    now = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
    models: list[Any] = ["m1", "", None, "glm-5.3-flash", "MiniMax-M3.1-Flash", 42, "0"]
    rows: list[tuple[Any, Any, str]] = []
    for _ in range(rng.randint(1, 40)):
        offset_days = rng.choice([0, 0, 1, 7, 29, 31, 40, 90])
        created = now - datetime.timedelta(days=offset_days, minutes=rng.randint(0, 1440))
        total = rng.choice([None, 0, 1, 100, 500, 12345])
        rows.append((total, rng.choice(models), _utc_stamp(created)))
    return rows


@pytest.mark.parametrize("seed", range(10))
def test_usage_stats_equivalent_to_legacy_detail_aggregation(tmp_path: Path, seed: int) -> None:
    """聚合读面与修前口径在同一库上逐字段一致（daily/monthly/total/by_model/records）。"""
    rng = __import__("random").Random(seed)
    rows = _generated_rows(rng)
    rng.shuffle(rows)
    db = tmp_path / "equiv.db"
    _seed_traces(db, rows)
    _install_db_read(db)

    stats = _run(server_mod._trace_usage_stats(_TENANT, _TOK_A))
    records = _run(server_mod._trace_usage_records(_TENANT, _TOK_A))

    legacy = _legacy_stats_from_detail_rows(_legacy_detail_rows(db))
    assert stats["daily"] == legacy["daily"]
    assert stats["monthly"] == legacy["monthly"]
    assert stats["total"] == legacy["total"]
    assert stats["by_model"] == legacy["by_model"]
    assert records == legacy["records"]
    # /report 路径的统计（明细行集累计）与聚合单点同口径
    total_from_records, by_model_from_records = server_mod._stats_from_records(records)
    assert total_from_records == legacy["total"]
    assert by_model_from_records == legacy["by_model"]


def test_usage_stats_fail_closed_without_tenant() -> None:
    """身份缺失：契约查询一次不发，统计/明细全空。"""
    fake = _install_db_read(Path("unused.db"))

    stats = _run(server_mod._trace_usage_stats("", _TOK_A))
    records = _run(server_mod._trace_usage_records("", _TOK_A))

    assert stats == {"daily": 0, "monthly": 0, "total": 0, "by_model": {}}
    assert records == []
    assert fake.calls == []


# ══ 2. 字面期望：窗口取值与归桶写死 ══════════════════════════════════════


def test_usage_stats_literal_windows_and_buckets(tmp_path: Path) -> None:
    """今日(UTC)/昨日/上月三行两模型：daily/monthly/total/by_model 写死断言。

    时间点经 datetime 现算对齐 UTC 窗口（昨日=本月与否按今天日期推导，不硬编码）。
    """
    now = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
    yesterday_is_same_month = (now - datetime.timedelta(days=1)).strftime("%Y-%m") == now.strftime("%Y-%m")
    rows = [
        (100, "m1", _utc_stamp(now)),                                   # 今日 + 本月
        (200, "m2", _utc_stamp(now - datetime.timedelta(days=1))),      # 昨日
        (400, "m1", _utc_stamp(now - datetime.timedelta(days=40))),     # 40 天前（必非本月）
        (None, "m1", _utc_stamp(now)),                                  # 今日 null tokens（计 0）
        (50, "", _utc_stamp(now)),                                      # 今日空模型（归 unknown）
        (60, None, _utc_stamp(now - datetime.timedelta(days=40))),      # 上月 null 模型
        (70, 42, _utc_stamp(now)),                                      # 今日数字模型（"42"）
    ]
    db = tmp_path / "literal.db"
    _seed_traces(db, rows)
    _install_db_read(db)

    stats = _run(server_mod._trace_usage_stats(_TENANT, _TOK_A))
    records = _run(server_mod._trace_usage_records(_TENANT, _TOK_A))

    assert stats["daily"] == 100 + 50 + 70  # null tokens 计 0
    assert stats["total"] == 100 + 200 + 400 + 50 + 60 + 70
    expected_monthly = 100 + 50 + 70
    if yesterday_is_same_month:
        expected_monthly += 200  # 昨日在本月（今天非 1 号）时计入月窗
    assert stats["monthly"] == expected_monthly
    assert stats["by_model"] == {
        "m1": 100 + 400,
        "m2": 200,
        "unknown": 50 + 60,
        "42": 70,
    }
    assert len(records) == len(rows)
    assert [r["model"] for r in records].count("unknown") == 2
    assert records[0]["timestamp"] != ""
    # 窗口单调性质（月 ⊆ 全量；日 ⊆ 月）
    assert stats["daily"] <= stats["monthly"]


# ══ 3. 分流：statistics 不再发明细查询 ══════════════════════════════════


def _load_cost_server() -> Any:
    """on_load 装配真实 BudgetManager，用后复位（同既有 cost_server fixture 口径）。"""
    _run(server_mod._on_load({}))
    return server_mod


def test_statistics_endpoint_runs_aggregation_only(tmp_path: Path) -> None:
    """/usage/statistics 只发聚合查询，不再全取明细（修前白取 4.2 万行）。"""
    now = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
    db = tmp_path / "stats.db"
    _seed_traces(db, [(1500, "m1", _utc_stamp(now))])
    fake = _install_db_read(db)
    cost_server = _load_cost_server()
    try:
        status, body = _decode(
            _run(
                cost_server.http_handle(
                    path="/ext/cost_control/usage/statistics", method="GET", headers=_AUTH_HEADERS
                )
            )
        )
    finally:
        cost_server._budget_manager = None
        reset_budget_manager()

    assert status == 200
    assert body["global_stats"]["daily_tokens"] == 1500
    assert body["global_stats"]["monthly_tokens"] == 1500
    assert len(fake.calls) == 1, "statistics 端点只发一条聚合查询"
    assert "GROUP BY" in str(fake.calls[0]["sql"])


def test_report_endpoint_keeps_records_and_stats(tmp_path: Path) -> None:
    """/report 明细照返回：items 与修前 records 一致，total/by_model 从明细行集
    累计（同一行集，修前口径）——不再为统计多扫一遍库。"""
    now = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
    db = tmp_path / "report.db"
    _seed_traces(
        db,
        [(100, "m1", _utc_stamp(now)), (200, "m2", _utc_stamp(now - datetime.timedelta(days=1)))],
    )
    fake = _install_db_read(db)
    cost_server = _load_cost_server()
    try:
        status, body = _decode(
            _run(
                cost_server.http_handle(
                    path="/ext/cost_control/report", method="GET", headers=_AUTH_HEADERS,
                    query={"period": "daily"},
                )
            )
        )
    finally:
        cost_server._budget_manager = None
        reset_budget_manager()

    assert status == 200
    legacy = _legacy_stats_from_detail_rows(_legacy_detail_rows(db))
    assert body["total_tokens"] == legacy["total"] == 300
    assert {m: v["tokens"] for m, v in body["by_model"].items()} == legacy["by_model"]
    assert [item["tokens"] for item in body["items"]] == [r["tokens"] for r in legacy["records"]]
    assert [item["model"] for item in body["items"]] == [r["model"] for r in legacy["records"]]
    assert len(fake.calls) == 1, "report 端点只发明细一条查询（统计从明细行集累计）"
    assert "GROUP BY" not in str(fake.calls[0]["sql"])


# ══ 4. 降级：聚合失败全 0 + warn；明细失败 records 空而统计保留 ══════════


def test_stats_degrade_to_zero_on_query_failure(caplog: pytest.LogCaptureFixture) -> None:
    """聚合查询失败（契约错误）：统计全 0 + warn 留痕（原降级语义）。"""
    _install_db_read(Path("unused.db"))
    caplog.set_level(logging.WARNING, logger="cost_control.server")

    stats = _run(server_mod._trace_usage_stats(_TENANT, _TOK_A))

    assert stats == {"daily": 0, "monthly": 0, "total": 0, "by_model": {}}
    assert any("traces 用量聚合失败" in r.message for r in caplog.records)


def test_records_degrade_to_empty_on_query_failure(caplog: pytest.LogCaptureFixture) -> None:
    """明细查询失败：records 空列表（report 端点明细降级），统计读面不受牵连。"""
    _install_db_read(Path("unused.db"))
    caplog.set_level(logging.WARNING, logger="cost_control.server")

    records = _run(server_mod._trace_usage_records(_TENANT, _TOK_A))

    assert records == []
    assert any("traces 明细读取失败" in r.message for r in caplog.records)


def test_corrupt_db_degrades_statistics_endpoint(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """端点级降级：非 sqlite 文件 → statistics 消耗字段全 0 + warn（既有契约回归）。"""
    bogus = tmp_path / "not_a_db.db"
    bogus.write_text("this is definitely not a sqlite database", encoding="utf-8")
    _install_db_read(bogus)
    caplog.set_level(logging.WARNING, logger="cost_control.server")
    cost_server = _load_cost_server()
    try:
        status, body = _decode(
            _run(
                cost_server.http_handle(
                    path="/ext/cost_control/usage/statistics", method="GET", headers=_AUTH_HEADERS
                )
            )
        )
    finally:
        cost_server._budget_manager = None
        reset_budget_manager()

    assert status == 200
    assert body["global_stats"]["daily_tokens"] == 0
    assert body["global_stats"]["monthly_tokens"] == 0
    assert any("traces 用量聚合失败" in r.message for r in caplog.records)
