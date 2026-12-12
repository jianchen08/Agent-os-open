// @feature: FP-0.2.〇 存储账本 | @vision: V3 可观测 | @ci: rust-test
//! Token 用量聚合的租户覆盖索引回归（monitoring 按模型/按日趋势 + cost_control 明细）。
//!
//! 三类消费查询经 db-read 契约读 traces（tenant 档），契约层把调用方 SELECT 包装成
//! `SELECT * FROM (<调用方SQL>) AS _scoped WHERE tenant_id = :__tenant__`（租户谓词
//! 经下推进入内层）。租户包装需要 `tenant_id`，而 `idx_traces_llm_usage` 不含该列——
//! 计划回落 `idx_traces_tenant_created (tenant_id=?)` 全租户扫描：每次触达整个
//! traces b-tree（装机库约 819 MiB 级，单次 1.15–1.29 s）。含 `tenant_id` 前导的
//! 部分覆盖索引使三类查询都走「租户等值 + llm_usage 行子集」。
//!
//! 断言三层：①计划（EXPLAIN QUERY PLAN 用新索引、不再回落 tenant_created 全扫）；
//! ②结果与索引无关（三组夹具的字面期望值 = 修前行为固化：跨多租户 / 单日多模型 /
//! 空区间）；③迁移幂等（重复打开不重复建、不报错）。

use super::*;

use rusqlite::types::Value as SqlValue;

/// monitoring 按模型调用次数（plugins/shared/monitoring/server.py `_collect_token_usage`
/// 的 traces 次数面原文）。
const BY_MODEL_SQL: &str = "SELECT COALESCE(json_extract(patch_data, '$.llm_usage.model'), ''), \
     COUNT(*), tenant_id FROM traces \
     WHERE json_extract(patch_data, '$.llm_usage') IS NOT NULL GROUP BY tenant_id, 1";

/// monitoring 按日趋势（`_collect_token_usage_by_time`，since/until 显式区间分支原文）。
const BY_TIME_SQL: &str = "SELECT substr(created_at, 1, 10) AS day, \
     COALESCE(SUM(json_extract(patch_data, '$.llm_usage.input_tokens')), 0), \
     COALESCE(SUM(json_extract(patch_data, '$.llm_usage.output_tokens')), 0), \
     COALESCE(SUM(json_extract(patch_data, '$.llm_usage.total_tokens')), 0), \
     COALESCE(SUM(json_extract(patch_data, '$.llm_usage.cached_tokens')), 0), \
     COUNT(*), tenant_id FROM traces \
     WHERE json_extract(patch_data, '$.llm_usage') IS NOT NULL \
       AND substr(created_at, 1, 10) >= :since AND substr(created_at, 1, 10) <= :until \
     GROUP BY tenant_id, 1 ORDER BY 1 DESC";

/// cost_control 用量明细（`_trace_stats_dict` 的 records 明细原文）。
const DETAIL_SQL: &str = "SELECT json_extract(patch_data, '$.llm_usage.input_tokens'), \
     json_extract(patch_data, '$.llm_usage.output_tokens'), \
     json_extract(patch_data, '$.llm_usage.total_tokens'), \
     json_extract(patch_data, '$.llm_model'), created_at, tenant_id FROM traces \
     WHERE json_extract(patch_data, '$.llm_usage') IS NOT NULL";

/// read_faces 租户档的同构包装（db-admin/src/read_faces.rs：租户谓词经下推进内层；
/// 命名/位置占位对计划无差）。返回 (包装SQL, 绑定值)，绑定末位 = 租户收窄值。
fn wrapped(inner: &str, extra_binds: &[(&str, &str)]) -> (String, Vec<(String, SqlValue)>) {
    // 绑定名带 `:` 前缀（rusqlite 命名占位契约，read_faces 同款）。
    let mut binds: Vec<(String, SqlValue)> = extra_binds
        .iter()
        .map(|(k, v)| {
            (
                format!(":{}", k.trim_start_matches(':')),
                SqlValue::Text(v.to_string()),
            )
        })
        .collect();
    binds.push((":__tenant__".to_string(), SqlValue::Text("tenant-a".into())));
    (
        format!("SELECT * FROM ({inner}) AS _scoped WHERE tenant_id = :__tenant__"),
        binds,
    )
}

fn bind_pairs(binds: &[(String, SqlValue)]) -> Vec<(&str, &dyn rusqlite::ToSql)> {
    binds
        .iter()
        .map(|(k, v)| (k.as_str(), v as &dyn rusqlite::ToSql))
        .collect()
}

/// 计划文本。EXPLAIN 语句无绑定面（explain 程序零参数），命名占位替换为字面量——
/// 夹具值即受控字面量；计划形状只取决于谓词结构，不依赖具体值（结果断言走真绑定）。
fn query_plan(conn: &Connection, sql: &str, binds: &[(String, SqlValue)]) -> String {
    let mut text = format!("EXPLAIN QUERY PLAN {sql}");
    for (name, value) in binds {
        let SqlValue::Text(v) = value else {
            unreachable!("夹具绑定值均为文本")
        };
        let bare = name.trim_start_matches(':');
        text = text.replace(&format!(":{bare}"), &format!("'{v}'"));
    }
    let mut stmt = conn.prepare(&text).unwrap();
    let rows = stmt.query_map([], |r| r.get::<_, String>(3)).unwrap();
    rows.collect::<Result<Vec<_>, _>>().unwrap().join(" | ")
}

fn plan_uses_tenant_covering_index(plan: &str) {
    assert!(
        plan.contains("idx_traces_llm_usage_tenant"),
        "租户包装查询必须走含 tenant_id 的 llm_usage 覆盖索引，实际计划：{plan}"
    );
    assert!(
        !plan.contains("idx_traces_tenant_created") && !plan.contains("SCAN traces"),
        "租户包装查询不得回落 tenant_created 全租户扫描，实际计划：{plan}"
    );
}

/// 一条 llm_usage 轨迹（patch_data 形态与 llm_core 写出一致：llm_usage 明细 +
/// 顶层 llm_model 同值）。
#[allow(clippy::too_many_arguments)]
fn usage_row(
    trace_id: &str,
    tenant: &str,
    created_at: &str,
    model: &str,
    input: i64,
    output: i64,
    total: i64,
    cached: i64,
) -> String {
    format!(
        "INSERT INTO traces (trace_id, pipeline_id, seq, plugin_id, patch_type, patch_data, \
         tenant_id, created_at) VALUES ('{trace_id}', 'pipe_usage', 0, 'llm_core', 'state_update', \
         '{{\"llm_usage\":{{\"model\":\"{model}\",\"provider\":\"prov-{model}\",\
         \"input_tokens\":{input},\"output_tokens\":{output},\"total_tokens\":{total},\
         \"cached_tokens\":{cached}}},\"llm_model\":\"{model}\"}}', '{tenant}', '{created_at}')"
    )
}

/// 建库（经内核 open 路径，统计在位）并灌多租户夹具：
/// tenant-a = 2 天 × 3 模型（input 按 (日,模型) 阶梯取值）；tenant-b = 1 行隔离对照；
/// 另一条巨型无 llm_usage 轨迹（不得进部分索引、不得出现在结果）。
fn open_multi_tenant_fixture(tag: &str) -> (tempfile::TempDir, String, SqliteStore) {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join(format!("{tag}.db"));
    let owned = path.to_str().unwrap().to_string();
    let store = SqliteStore::open(&owned).unwrap();
    let conn = store.conn.lock();
    let mut sql = String::new();
    for (day, i) in [("2026-12-01", 0i64), ("2026-12-02", 1)] {
        for (model, n) in [("m-fast", 0i64), ("m-big", 1), ("m-nano", 2)] {
            let input = 100 * (n + 1) + i;
            sql.push_str(&usage_row(
                &format!("a_{day}_{model}"),
                "tenant-a",
                &format!("{day}T10:0{n}:00Z"),
                model,
                input,
                input / 2,
                input + input / 2,
                input / 4,
            ));
            sql.push(';');
        }
    }
    sql.push_str(&usage_row(
        "b_only",
        "tenant-b",
        "2026-12-03T08:00:00Z",
        "m-other",
        7,
        8,
        15,
        1,
    ));
    sql.push(';');
    // 巨型非用量行：patch_data 不含 llm_usage，部分索引条件把它排除在外。
    let big = format!(
        "INSERT INTO traces (trace_id, pipeline_id, seq, plugin_id, patch_type, patch_data, \
         tenant_id, created_at) VALUES ('big_non_usage', 'pipe_usage', 1, 'core', \
         'state_update', '{{\"messages\":[{{\"role\":\"user\",\"content\":\"{}\"}}]}}', \
         'tenant-a', '2026-12-02T09:00:00Z')",
        "x".repeat(64)
    );
    sql.push_str(&big);
    sql.push(';');
    // 非用量轨迹占多数（装机分布：traces 总行 ≈ 6.5x 用量行）——部分索引的裁剪
    // 优势必须反映进统计的选择性估计，否则规划器在两索引估算打平时无据可依。
    for n in 0..40i64 {
        let tenant = if n % 4 == 3 { "tenant-b" } else { "tenant-a" };
        let patch = serde_json::json!({ "note": format!("step trace {n}") }).to_string();
        conn.execute(
            "INSERT INTO traces (trace_id, pipeline_id, seq, plugin_id, patch_type, patch_data,              tenant_id, created_at) VALUES (?1, 'pipe_usage', 2, 'core', 'state_update',              ?2, ?3, ?4)",
            rusqlite::params![
                format!("plain_{n}"),
                patch,
                tenant,
                format!("2026-12-0{}T12:{:02}:00Z", n % 2 + 1, n % 60)
            ],
        )
        .unwrap();
    }
    conn.execute_batch(&sql).unwrap();
    drop(conn);
    // 数据落地后的首轮刷新（镜像内核生命周期：空库 init 不建统计——空表上的全量
    // ANALYZE 会给部分索引留下「0 行」毒统计条目；刷新点在数据到位后触发）。
    assert!(
        store.refresh_query_planner_statistics().unwrap(),
        "夹具：数据落地后的首轮刷新须建立真实统计"
    );
    (dir, owned, store)
}

/// AC-3：三类查询在租户包装下走含 tenant_id 的覆盖索引；AC-4 隔离语义：tenant-a 的
/// 聚合绝不带 tenant-b 的行，非用量行不进结果；AC-4 幂等：重复打开不重复建。
#[test]
fn tenant_wrapped_usage_aggregations_use_covering_index() {
    let (_dir, path, store) = open_multi_tenant_fixture("usage_tenant_idx");

    // ── ① 按模型：计划 + tenant-a 三模型计数（无 tenant-b 行、无非用量行）──
    {
        let (sql, binds) = wrapped(BY_MODEL_SQL, &[]);
        let conn = store.read_conn().unwrap();
        plan_uses_tenant_covering_index(&query_plan(&conn, &sql, &binds));
        let mut stmt = conn.prepare(&sql).unwrap();
        let mut rows: Vec<(String, i64)> = stmt
            .query_map(bind_pairs(&binds).as_slice(), |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?))
            })
            .unwrap()
            .map(|r| r.unwrap())
            .collect();
        rows.sort_unstable();
        assert_eq!(
            rows,
            vec![
                ("m-big".to_string(), 2),
                ("m-fast".to_string(), 2),
                ("m-nano".to_string(), 2),
            ],
            "按模型计数必须恰好等于 tenant-a 夹具"
        );
    }

    // ── ② 按日趋势（显式区间含两天）：token 四列与行数逐值相等（cached 被真实消费）──
    {
        let (sql, binds) = wrapped(
            BY_TIME_SQL,
            &[("since", "2026-12-01"), ("until", "2026-12-02")],
        );
        let conn = store.read_conn().unwrap();
        plan_uses_tenant_covering_index(&query_plan(&conn, &sql, &binds));
        let mut stmt = conn.prepare(&sql).unwrap();
        let mut rows: Vec<(String, i64, i64, i64, i64, i64)> = stmt
            .query_map(bind_pairs(&binds).as_slice(), |r| {
                Ok((
                    r.get(0)?,
                    r.get(1)?,
                    r.get(2)?,
                    r.get(3)?,
                    r.get(4)?,
                    r.get(5)?,
                ))
            })
            .unwrap()
            .map(|r| r.unwrap())
            .collect();
        rows.sort_unstable();
        // 夹具字面值：day=01 → input=100+200+300=600；day=02 → input=101+201+301=603；
        // output = 各行 input/2（整数截断）；total = input+output；cached = 各行 input/4。
        let day = |base: i64| -> (i64, i64, i64, i64, i64) {
            let inputs = [base + 100, base + 200, base + 300];
            let input: i64 = inputs.iter().sum();
            let output: i64 = inputs.iter().map(|i| i / 2).sum();
            let cached: i64 = inputs.iter().map(|i| i / 4).sum();
            (input, output, input + output, cached, 3)
        };
        let expected: Vec<(String, i64, i64, i64, i64, i64)> =
            [(0, "2026-12-01"), (1, "2026-12-02")]
                .into_iter()
                .map(|(base, day_str)| {
                    let (i, o, t, c, n) = day(base);
                    (day_str.to_string(), i, o, t, c, n)
                })
                .collect();
        assert_eq!(rows, expected, "按日聚合必须与夹具逐值相等（修前行为固化）");
    }

    // ── ③ cost_control 明细：行数与逐行字段关系（含顶层 $.llm_model 与完整 created_at）──
    {
        let (sql, binds) = wrapped(DETAIL_SQL, &[]);
        let conn = store.read_conn().unwrap();
        plan_uses_tenant_covering_index(&query_plan(&conn, &sql, &binds));
        let mut stmt = conn.prepare(&sql).unwrap();
        let rows: Vec<(i64, i64, i64, String, String)> = stmt
            .query_map(bind_pairs(&binds).as_slice(), |r| {
                Ok((
                    r.get::<_, i64>(0)?,
                    r.get::<_, i64>(1)?,
                    r.get::<_, i64>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, String>(4)?,
                ))
            })
            .unwrap()
            .map(|r| r.unwrap())
            .collect();
        assert_eq!(rows.len(), 6, "明细行数 = tenant-a 的 6 条用量轨迹");
        assert!(
            rows.iter().all(|(i, o, t, _, _)| *t == i + o),
            "明细行 total = input+output 必须逐行保持: {rows:?}"
        );
        let models: std::collections::BTreeSet<String> =
            rows.iter().map(|(_, _, _, m, _)| m.clone()).collect();
        assert_eq!(
            models,
            ["m-big", "m-fast", "m-nano"]
                .into_iter()
                .map(String::from)
                .collect(),
            "明细行的模型取自顶层 $.llm_model，且只有 tenant-a 的三模型"
        );
        assert!(
            rows.iter()
                .all(|(_, _, _, _, d)| d.starts_with("2026-12-0")),
            "created_at 为完整时间戳（非日期前缀截断）: {rows:?}"
        );
    }

    // ── ④ 空区间：显式 since/until 窗口无行 → 空结果（计划仍走新索引）──
    {
        let (sql, binds) = wrapped(
            BY_TIME_SQL,
            &[("since", "2027-01-01"), ("until", "2027-01-02")],
        );
        let conn = store.read_conn().unwrap();
        plan_uses_tenant_covering_index(&query_plan(&conn, &sql, &binds));
        let mut stmt = conn.prepare(&sql).unwrap();
        let n: usize = stmt
            .query_map(bind_pairs(&binds).as_slice(), |r| r.get::<_, String>(0))
            .unwrap()
            .count();
        assert_eq!(n, 0, "空区间必须空结果");
    }

    // ── ⑤ 迁移幂等：drop store 重开（DDL IF NOT EXISTS 再次执行）不报错、不重复建 ──
    drop(store);
    let store = SqliteStore::open(&path).unwrap();
    let n: i64 = store
        .with_conn::<_, rusqlite::Error>(|c| {
            c.query_row(
                "SELECT COUNT(*) FROM sqlite_master \
                 WHERE type='index' AND name='idx_traces_llm_usage_tenant'",
                [],
                |r| r.get(0),
            )
        })
        .unwrap();
    assert_eq!(n, 1, "重复打开后同名索引必须恰一个");
    let (sql, binds) = wrapped(BY_MODEL_SQL, &[]);
    let conn = store.read_conn().unwrap();
    plan_uses_tenant_covering_index(&query_plan(&conn, &sql, &binds));
}
