// @feature: FP-0.2.〇 存储账本 | @vision: V3 可观测 | @ci: rust-test
//! 查询计划回归（优化器统计）：键集裁剪点查 `load_pipeline_state_keys` 的语句形态
//! 是 `WHERE pipeline_id=? AND tenant_id=? AND (field_key IN (…) OR substr(前缀)… OR …)`
//! ——OR 链整组不可走索引，主键只能约束到 `pipeline_id` 一列。库内没有优化器统计
//! （`sqlite_stat1`）时规划器无法判断 `pipeline_id=?` 与 `tenant_id=?` 谁更选择性，
//! 退化成 `idx_state_key_value (tenant_id=?)`：每次单管道点查扫完整个租户的索引项并
//! 逐项回表（装机库 17,556 项/查）。统计就位后同一语句走
//! `sqlite_autoindex_pipeline_state_1 (pipeline_id=?)` 点查。
//!
//! 本构建（bundled，`SQLITE_ENABLE_STAT4`）下统计有两层：`sqlite_stat1`（行数/组数
//! 概估）与 `sqlite_stat4`（键值样本，规划器按真实绑定值插值）。带分析限额位的
//! `PRAGMA optimize`（内核掩码）只写 stat1；不带限额位的全量 ANALYZE 连 stat4 一起
//! 写——小体量时采样的 stat4 会让上述点查退化成 `SCAN pipeline_state`（全表扫，随
//! 表线性变慢），仅 stat1 的计划在任何采样时点都稳定选主键（见
//! `refresh_replaces_degenerate_full_sampling`）。
//!
//! 夹具与装机库同构：每管道约 53 个持久化键、其中约七成在出口键集内（76 个精确键
//! 轮转 + 5 个尾点前缀的动态键）；规模两组（≈17k 行 / ≈35k 行）。断言对象 = 内核
//! 自带 SQLite 上真实语句的 `EXPLAIN QUERY PLAN` 文本、`sqlite_stat1` 的内容与查询
//! 结果，不断言实现细节、不断言耗时（耗时见交付说明的实测表）。

use super::*;

use rusqlite::types::Value as SqlValue;

/// 内核运行域结构基线键（`api/src/routes.rs` `STATE_BASELINE_KEYS` 同名同形）。
const BASELINE_KEYS: &[&str] = &[
    "current_phase",
    "ended",
    "title",
    "run_status",
    "run_stop_reason",
    "suspended_reason",
    "run.plugin_errors",
    "session_id",
    "thread_id",
    "pipeline_id",
    "max_iterations",
    "ckpt_max_seq",
    "suspended",
    "metadata",
    "input",
    "raw_result",
    "raw_error",
];

/// 插件 `export_fields` 声明的尾点前缀（带尾点 = 存储层键裁剪接口的前缀条目形态）。
const PREFIX_KEYS: &[&str] = &[
    "context.",
    "task.owned.",
    "task.subtasks_pending.",
    "task.trigger.registry.",
    "trigger.registry.",
];

/// 出口键集：内核基线键 ∪ 插件精确键（补足到 `exact_total` 个）∪ 尾点前缀键——与
/// `GET /api/v1/pipelines/state` / `pipeline-state.list` 下推存储层的键集同形态。
fn export_keys(exact_total: usize) -> Vec<String> {
    let mut keys: Vec<String> = BASELINE_KEYS.iter().map(|s| s.to_string()).collect();
    for i in keys.len()..exact_total {
        keys.push(format!("export.field_{i:02}"));
    }
    keys.extend(PREFIX_KEYS.iter().map(|p| format!("{p}.")));
    keys
}

fn pipeline_id(index: usize) -> String {
    format!("pipe{index:012x}")
}

/// 一个管道的持久化键：33 个精确键（起点随管道轮转，各管道持不同子集）+ 15 个
/// 前缀动态键 + 5 个出口外键 = 53 键。
fn pipeline_keys(index: usize, keys: &[String]) -> Vec<String> {
    let exact = &keys[..keys.len() - PREFIX_KEYS.len()];
    let mut out: Vec<String> = (0..33)
        .map(|i| exact[(index + i) % exact.len()].clone())
        .collect();
    for (p, prefix) in PREFIX_KEYS.iter().enumerate() {
        for j in 0..=p {
            out.push(format!("{prefix}obj{j}.field"));
        }
    }
    out.extend((0..5).map(|i| format!("zz.internal_{i}")));
    out
}

const SEED_SQL: &str = "INSERT INTO pipeline_state \
     (pipeline_id, field_key, value, value_kind, tenant_id, updated_at) \
     VALUES (?1, ?2, ?3, 'str', ?4, '2026-12-09T00:00:00Z')";

/// 灌入 `[start, start+count)` 号管道（单事务）。`conn` 可为 store 写连接或裸连接。
fn seed_pipelines(conn: &Connection, tenant: &str, start: usize, count: usize, keys: &[String]) {
    let tx = conn.unchecked_transaction().unwrap();
    {
        let mut stmt = tx.prepare(SEED_SQL).unwrap();
        for n in start..start + count {
            let pid = pipeline_id(n);
            for key in pipeline_keys(n, keys) {
                stmt.execute(rusqlite::params![pid, key, format!("v-{n}"), tenant])
                    .unwrap();
            }
        }
    }
    tx.commit().unwrap();
}

/// 键集裁剪点查的语句与绑定值：生产拼装点的原样输出（与真实读路径执行的同一文本）。
fn keys_query(pipeline_id: &str, tenant_id: &str, keys: &[String]) -> (String, Vec<SqlValue>) {
    super::super::query_planner::state_keys_query(pipeline_id, tenant_id, keys)
        .expect("非空键集必有点查语句")
}

/// `EXPLAIN QUERY PLAN` 全文（各步骤以 " | " 连接）。
fn query_plan(conn: &Connection, sql: &str, binds: &[SqlValue]) -> String {
    let mut stmt = conn.prepare(&format!("EXPLAIN QUERY PLAN {sql}")).unwrap();
    let rows = stmt
        .query_map(rusqlite::params_from_iter(binds.iter()), |r| {
            r.get::<_, String>(3)
        })
        .unwrap();
    rows.collect::<Result<Vec<_>, _>>().unwrap().join(" | ")
}

fn assert_point_lookup_plan(plan: &str) {
    assert!(
        plan.contains("sqlite_autoindex_pipeline_state_1 (pipeline_id=?"),
        "键集裁剪点查必须按 pipeline_id 走主键点查，实际计划：{plan}"
    );
    assert!(
        !plan.contains("idx_state_key_value") && !plan.contains("SCAN pipeline_state"),
        "键集裁剪点查不得按 tenant_id 扫全租户索引项或全表，实际计划：{plan}"
    );
}

fn stat_table_exists(conn: &Connection) -> bool {
    conn.query_row(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='sqlite_stat1'",
        [],
        |r| r.get::<_, i64>(0),
    )
    .unwrap()
        > 0
}

fn temp_db_path(tag: &str) -> (tempfile::TempDir, String) {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join(format!("{tag}.db"));
    (dir, path.to_str().unwrap().to_string())
}

/// `sqlite_stat1` 里 pipeline_state 两索引的统计文本（任何连接读到同一份）。
fn pipeline_stat_text(conn: &Connection) -> String {
    conn.query_row(
        "SELECT COALESCE(group_concat(idx || '=' || stat, ' ; '), '') \
         FROM sqlite_stat1 WHERE tbl = 'pipeline_state'",
        [],
        |r| r.get(0),
    )
    .unwrap_or_default()
}

/// `sqlite_stat4` 行数；表不存在 = -1（非 STAT4 构建或从未全量采样）。
fn stat4_row_count(conn: &Connection) -> i64 {
    let exists: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='sqlite_stat4'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    if exists == 0 {
        return -1;
    }
    conn.query_row("SELECT COUNT(*) FROM sqlite_stat4", [], |r| r.get(0))
        .unwrap()
}

/// 出口键集的匹配规则（精确命中 / 尾点前缀命中）——参考结果的独立算子。
fn key_requested(key: &str, keys: &[String]) -> bool {
    keys.iter()
        .any(|k| k == key || (k.ends_with('.') && key.starts_with(k.as_str())))
}

/// AC-1：经内核自身建库/迁移路径打开后，`sqlite_stat1` 存在，键集裁剪点查与整管道
/// 读在两组规模下都走主键，且结果与「整管道读 + 出口规则过滤」的参考结果逐键相等。
#[test]
fn opened_store_has_planner_statistics_and_pipeline_point_lookup() {
    let keys = export_keys(76);
    for pipelines in [329usize, 658] {
        let (_dir, path) = temp_db_path("planner_stats");
        {
            let store = SqliteStore::open(&path).unwrap();
            seed_pipelines(&store.conn.lock(), "default", 0, pipelines, &keys);
        }

        let store = SqliteStore::open(&path).unwrap();
        assert!(
            store
                .with_conn::<_, rusqlite::Error>(|c| Ok(stat_table_exists(c)))
                .unwrap(),
            "{pipelines} 管道：内核打开后 sqlite_stat1 必须存在"
        );
        for n in [0, pipelines / 2, pipelines - 1] {
            let pid = pipeline_id(n);
            let (sql, binds) = keys_query(&pid, "default", &keys);
            // 读池连接 = 真实读路径所用连接（与写连接各自加载 schema）
            let conn = store.read_conn().unwrap();
            let plan = query_plan(&conn, &sql, &binds);
            assert_point_lookup_plan(&plan);
            // 同病的另一条语句形态：整管道读（冷启动重建用，`load_pipeline_state`）
            // 是两条等值、无 OR 链——无统计时同样落到租户索引。
            let full_read = query_plan(
                &conn,
                "SELECT field_key, value, value_kind FROM pipeline_state \
                 WHERE pipeline_id=?1 AND tenant_id=?2",
                &[
                    SqlValue::Text(pid.clone()),
                    SqlValue::Text("default".into()),
                ],
            );
            assert_point_lookup_plan(&full_read);

            let got = store
                .load_pipeline_state_keys(&pid, "default", &keys)
                .unwrap();
            let expected: std::collections::HashMap<String, serde_json::Value> = store
                .load_pipeline_state(&pid, "default")
                .unwrap()
                .into_iter()
                .filter(|(k, _)| key_requested(k, &keys))
                .collect();
            assert_eq!(
                got, expected,
                "{pipelines} 管道 / {pid}：出口键值须与参考结果一致"
            );
        }
    }
}

/// AC-2：存量库升级——已有大量数据但无统计信息（装机库形态，等比缩小），经内核
/// `open` 走一次建库/迁移路径后计划切到主键点查，结果与升级前逐键相等。
#[test]
fn opening_populated_db_without_statistics_switches_to_point_lookup() {
    let keys = export_keys(76);
    let (_dir, path) = temp_db_path("planner_upgrade");
    let pid = pipeline_id(300);
    let expected: std::collections::HashMap<String, serde_json::Value> = {
        // 裸连接按现行 DDL 建库灌数并盖上现行 schema 版本：不经过内核的统计步骤
        // = 装机库「有数据、无 sqlite_stat1」形态。
        let conn = Connection::open(&path).unwrap();
        conn.execute_batch(&super::super::schema::ddl_sql())
            .unwrap();
        conn.execute_batch(&format!("PRAGMA user_version = {SCHEMA_VERSION};"))
            .unwrap();
        seed_pipelines(&conn, "default", 0, 329, &keys);
        assert!(!stat_table_exists(&conn), "夹具前提：存量库无统计表");
        // 升级前的错计划（Bug 复现）与结果基线
        let (sql, binds) = keys_query(&pid, "default", &keys);
        let plan = query_plan(&conn, &sql, &binds);
        assert!(
            plan.contains("idx_state_key_value (tenant_id=?)"),
            "夹具必须复现错计划（按 tenant_id 扫全租户索引项），实际计划：{plan}"
        );
        let mut stmt = conn.prepare(&sql).unwrap();
        let rows = stmt
            .query_map(rusqlite::params_from_iter(binds.iter()), |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
            })
            .unwrap();
        rows.collect::<Result<Vec<_>, _>>()
            .unwrap()
            .into_iter()
            .map(|(k, v)| (k, serde_json::Value::String(v)))
            .collect()
    };

    let store = SqliteStore::open(&path).unwrap();
    assert!(
        store
            .with_conn::<_, rusqlite::Error>(|c| Ok(stat_table_exists(c)))
            .unwrap(),
        "存量库经内核打开后 sqlite_stat1 必须存在"
    );
    let (sql, binds) = keys_query(&pid, "default", &keys);
    assert_point_lookup_plan(&query_plan(&store.read_conn().unwrap(), &sql, &binds));
    assert_eq!(
        store
            .load_pipeline_state_keys(&pid, "default", &keys)
            .unwrap(),
        expected,
        "升级后出口键值须与升级前逐键相等"
    );
}

/// 周期刷新让**已打开的连接**用上新统计：统计重写只改 `sqlite_stat1` 的行、不改
/// schema cookie，已开连接不会自行重载——刷新（有重析）后池连接读到的统计内容必须
/// 更新、计划保持主键点查；无变化的刷新不推进 schema cookie、内容不变。
#[test]
fn statistics_refresh_reaches_pooled_connections() {
    let keys = export_keys(76);
    let (_dir, path) = temp_db_path("planner_refresh");
    let store = SqliteStore::open(&path).unwrap();
    seed_pipelines(&store.conn.lock(), "default", 0, 2, &keys);
    assert!(
        store.refresh_query_planner_statistics().unwrap(),
        "首次刷新：索引尚无统计，须建立统计"
    );

    let pid = pipeline_id(1);
    let (sql, binds) = keys_query(&pid, "default", &keys);
    // 池连接 = 真实读路径的连接（此时建立，持有当前统计直到被令重载）。
    let pooled = || -> (String, String) {
        let conn = store.read_conn().unwrap();
        conn.query_row("SELECT COUNT(*) FROM pipeline_state", [], |r| {
            r.get::<_, i64>(0)
        })
        .unwrap();
        (pipeline_stat_text(&conn), query_plan(&conn, &sql, &binds))
    };
    let (tiny_text, tiny_plan) = pooled();
    assert!(
        tiny_text.contains("106"),
        "夹具前提：统计已建立（{tiny_text}）"
    );
    assert_point_lookup_plan(&tiny_plan);

    // 数据增长两个量级（642 管道 ≈ 34k 行）：统计未刷新时池连接读到旧内容。
    seed_pipelines(&store.conn.lock(), "default", 2, 640, &keys);
    assert_eq!(
        pooled().0,
        tiny_text,
        "夹具前提：统计重写前已开的池连接读不到新统计"
    );

    assert!(
        store.refresh_query_planner_statistics().unwrap(),
        "行数较上次分析变化超 10 倍，须重析"
    );
    let (fresh_text, fresh_plan) = pooled();
    assert!(
        fresh_text.contains("34026") && fresh_text != tiny_text,
        "刷新后已开的池连接必须看到重析后的统计（schema 重载），实际：{fresh_text}"
    );
    assert_point_lookup_plan(&fresh_plan);

    // 无变化的刷新：内容不变、cookie 不动、计划不回退。
    let cookie = || -> i64 {
        store
            .with_conn::<_, rusqlite::Error>(|c| {
                c.query_row("PRAGMA schema_version", [], |r| r.get::<_, i64>(0))
            })
            .unwrap()
    };
    let before = cookie();
    assert!(
        !store.refresh_query_planner_statistics().unwrap(),
        "统计已是最新：再刷新不产生变化"
    );
    assert_eq!(cookie(), before, "无变化时不推进 schema cookie");
    assert_eq!(pooled().0, fresh_text, "无变化的刷新不得改变池连接的统计");
}

/// 小体量时采样的 stat4 全量统计（无限额位 ANALYZE 的产物）使点查退化为全表扫；
/// 内核打开路径的统计刷新把它替换成仅 stat1 的统计，计划恢复主键点查。这是掩码
/// 带限额位（抑制 stat4 采样）的根据。
#[test]
fn refresh_replaces_degenerate_full_sampling() {
    let keys = export_keys(76);
    let (_dir, path) = temp_db_path("planner_degenerate");
    let pid = pipeline_id(1);
    let (sql, binds) = keys_query(&pid, "default", &keys);
    {
        // 夹具：2 管道时全量 ANALYZE（掩码 65538 = 无限额位 → stat1 + stat4 样本）。
        let conn = Connection::open(&path).unwrap();
        conn.execute_batch(&super::super::schema::ddl_sql())
            .unwrap();
        seed_pipelines(&conn, "default", 0, 2, &keys);
        conn.execute_batch("PRAGMA optimize = 65538;").unwrap();
        assert!(
            stat4_row_count(&conn) > 0,
            "夹具前提：无限额位 ANALYZE 写出 stat4 样本"
        );
        let plan = query_plan(&conn, &sql, &binds);
        assert!(
            plan.contains("SCAN pipeline_state"),
            "夹具前提：小体量全量统计使点查退化为全表扫，实际计划：{plan}"
        );
    }
    // 数据长到 642 管道，陈旧退化统计无人刷新（外部工具建库的形态）。
    {
        let conn = Connection::open(&path).unwrap();
        seed_pipelines(&conn, "default", 2, 640, &keys);
    }

    let store = SqliteStore::open(&path).unwrap();
    assert_eq!(
        stat4_row_count(&store.conn.lock()),
        0,
        "内核刷新替换统计后 stat4 样本必须清空（限额位抑制采样）"
    );
    let text = pipeline_stat_text(&store.conn.lock());
    assert!(
        text.contains("34026"),
        "行数变化超 10 倍：init 刷新必须重析（stat1 反映新行数），实际：{text}"
    );
    let conn = store.read_conn().unwrap();
    conn.query_row("SELECT COUNT(*) FROM pipeline_state", [], |r| {
        r.get::<_, i64>(0)
    })
    .unwrap();
    assert_point_lookup_plan(&query_plan(&conn, &sql, &binds));
}

/// 统计刷新失败的处理策略：周期面把失败显式上抛（不推进 schema cookie）；建库/迁移
/// 面的统计步骤失败不阻断 init（其余步骤照常完成——统计是优化项，缺席只是计划
/// 退化到刷新前的行为）。
#[test]
fn statistics_refresh_failure_is_reported_and_does_not_block_init() {
    use rusqlite::hooks::{AuthAction, AuthContext, Authorization};

    fn deny_analyze(ctx: AuthContext<'_>) -> Authorization {
        match ctx.action {
            AuthAction::Analyze { .. } => Authorization::Deny,
            _ => Authorization::Allow,
        }
    }
    let schema_version = |conn: &Connection| -> rusqlite::Result<i64> {
        conn.query_row("PRAGMA schema_version", [], |r| r.get(0))
    };

    // 周期面：ANALYZE 被拒 → 错误上抛，schema cookie 不动
    let keys = export_keys(76);
    let store = SqliteStore::open_memory().unwrap();
    seed_pipelines(&store.conn.lock(), "default", 0, 3, &keys);
    store
        .with_conn::<_, rusqlite::Error>(|c| {
            c.authorizer(Some(deny_analyze));
            Ok(())
        })
        .unwrap();
    let cookie_before = store.with_conn(schema_version).unwrap();
    let err = store.refresh_query_planner_statistics().unwrap_err();
    assert!(
        err.to_string().contains("not authorized"),
        "刷新失败须原样上抛（可诊断），实际：{err}"
    );
    assert_eq!(
        store.with_conn(schema_version).unwrap(),
        cookie_before,
        "刷新失败不得推进 schema cookie"
    );

    // 建库/迁移面：同一拒绝下 init 仍成功，库可正常读写
    let conn = Connection::open_in_memory().unwrap();
    conn.authorizer(Some(deny_analyze));
    SqliteStore::init(&conn).expect("统计刷新被拒不得让 init 失败");
    conn.authorizer(None::<fn(AuthContext<'_>) -> Authorization>);
    conn.execute_batch("CREATE TABLE writable_after_init (x);")
        .unwrap();
    let version: i64 = conn
        .query_row("PRAGMA user_version", [], |r| r.get(0))
        .unwrap();
    assert_eq!(version, SCHEMA_VERSION, "init 其余步骤须照常完成");
}
