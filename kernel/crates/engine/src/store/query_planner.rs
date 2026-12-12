//! 查询计划面（store 子模块）：优化器统计维护 + 键集裁剪点查的语句拼装。
//!
//! 由 store.rs `mod query_planner` 挂载。两件事同属「让规划器选对索引」：
//! - 语句形态：[`state_keys_query`] 是键集裁剪点查
//!   （[`SqliteStore::load_pipeline_state_keys`]）的**唯一** SQL 拼装点——精确键走
//!   `IN (…)`、尾点前缀走 `substr(…)`，整组以 OR 相连；
//! - 统计信息：上述 OR 链整组不可走索引，主键只能约束到 `pipeline_id` 一列，
//!   `pipeline_id=?` 与 `tenant_id=?` 谁更选择性只有统计信息（`sqlite_stat1`）能
//!   告诉规划器。库内无统计时同一语句退化为 `idx_state_key_value (tenant_id=?)`：
//!   每次单管道点查扫完整个租户的索引项并逐项回表。统计维护两处接线——建库/迁移
//!   路径末尾（[`init_statistics`]）与周期家政
//!   （[`SqliteStore::refresh_query_planner_statistics`]）。
use agentos_core::types::StorageError;
use rusqlite::types::Value as SqlValue;
use rusqlite::Connection;
use tracing::error;

use super::schema::table_exists;
use super::{append_key_filter_predicates, partition_state_keys, SqliteStore};

/// `PRAGMA optimize` 掩码（SQLite 对长寿命连接的推荐值）：
/// - `0x0002`：对索引缺统计、或行数较上次分析变化 10 倍的表执行 ANALYZE；
/// - `0x0010`：分析期间套临时 analysis_limit——大表按采样估计，耗时有界；本构建
///   （`SQLITE_ENABLE_STAT4`）下限额位同时抑制 `sqlite_stat4` 键值样本采样：小体量
///   时采样的 stat4 会让单管道点查退化成 `SCAN pipeline_state`（全表扫，随表线性
///   变慢），仅 stat1 的计划在任何采样时点都稳定选主键——限额位不可省；
/// - `0x10000`：逐表复核体积。缺此位时只复核「本连接用过其统计」的表，而读查询
///   跑在读池连接上，写连接上的周期刷新对读热点恒为空转。
const OPTIMIZE_MASK: u32 = 0x0002 | 0x0010 | 0x10000;

/// `sqlite_stat1` 一行 = (表名, 索引名, 统计文本)；idx 为空 = 表级统计行。
type StatRow = (String, Option<String>, Option<String>);

/// `sqlite_stat1` 的全部行（按表名、索引名排序）；统计表不存在 = 空快照。
fn statistics_snapshot(conn: &Connection) -> Result<Vec<StatRow>, StorageError> {
    if !table_exists(conn, "sqlite_stat1")? {
        return Ok(Vec::new());
    }
    let mut stmt = conn.prepare("SELECT tbl, idx, stat FROM sqlite_stat1 ORDER BY tbl, idx")?;
    let rows = stmt.query_map([], |row| {
        Ok((
            row.get::<_, String>(0)?,
            row.get::<_, Option<String>>(1)?,
            row.get::<_, Option<String>>(2)?,
        ))
    })?;
    rows.collect::<Result<Vec<_>, _>>()
        .map_err(StorageError::from)
}

/// 是否存在至少一张含行的用户表（统计只对有数据的库有意义）。
fn any_user_table_has_rows(conn: &Connection) -> Result<bool, StorageError> {
    let mut stmt =
        conn.prepare("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'")?;
    let names = stmt
        .query_map([], |row| row.get::<_, String>(0))?
        .collect::<Result<Vec<_>, _>>()?;
    for name in names {
        let has: i64 = conn.query_row(
            &format!("SELECT EXISTS (SELECT 1 FROM \"{name}\")"),
            [],
            |row| row.get(0),
        )?;
        if has != 0 {
            return Ok(true);
        }
    }
    Ok(false)
}

/// 在给定连接上刷新优化器统计；返回 `sqlite_stat1` 的内容是否有变化（有表被分析
/// 或重析）。变化以统计表内容前后快照判定——ANALYZE 写统计表的行不计入连接的
/// 行变更计数，不能以 `total_changes` 判定。
///
/// 全空库上 `PRAGMA optimize` 不分析任何表也不建统计表——此时**不补**兜底
/// `ANALYZE`：空库上的全量 ANALYZE 会给部分索引留下「0 行」统计条目（表级行被
/// 省略），数据落地后它就是陈旧毒统计，会把点查/聚合计划翻向别的索引。空库跳过，
/// 数据落地后的下一个刷新点（下次打开/周期 tick）自然填充真实统计。
fn refresh_statistics(conn: &Connection) -> Result<bool, StorageError> {
    let before = statistics_snapshot(conn)?;
    conn.execute_batch(&format!("PRAGMA optimize = {OPTIMIZE_MASK};"))?;
    if !table_exists(conn, "sqlite_stat1")? && any_user_table_has_rows(conn)? {
        conn.execute_batch("ANALYZE;")?;
    }
    Ok(statistics_snapshot(conn)? != before)
}

/// 建库/迁移路径末尾的统计刷新（[`SqliteStore::init`] 末尾调用）。
///
/// 失败不阻断 init：统计是查询计划的优化项而非正确性项——缺席只让计划退化到
/// 刷新前的行为。error 留痕，留待周期刷新或下次启动重试。
pub(super) fn init_statistics(conn: &Connection) {
    if let Err(e) = refresh_statistics(conn) {
        error!(error = %e, "优化器统计刷新失败（查询计划可能退化，留待周期刷新或下次启动重试）");
    }
}

/// 键集裁剪点查的语句与绑定值；空键集或无有效键 = `None`（调用方零查询直返空）。
pub(super) fn state_keys_query(
    pipeline_id: &str,
    tenant_id: &str,
    keys: &[String],
) -> Option<(String, Vec<SqlValue>)> {
    let (exact, prefixes) = partition_state_keys(keys);
    if exact.is_empty() && prefixes.is_empty() {
        return None;
    }
    let mut conds: Vec<String> = Vec::new();
    let mut binds: Vec<SqlValue> = vec![
        SqlValue::Text(pipeline_id.to_string()),
        SqlValue::Text(tenant_id.to_string()),
    ];
    append_key_filter_predicates("field_key", &exact, &prefixes, &mut conds, &mut binds);
    Some((
        format!(
            "SELECT field_key, value, value_kind FROM pipeline_state \
             WHERE pipeline_id=?1 AND tenant_id=?2 AND ({})",
            conds.join(" OR ")
        ),
        binds,
    ))
}

/// 租户级键集集合式读取的语句与绑定值（[`SqliteStore::
/// load_tenant_pipeline_state_keys`]，FP-PSLIST `fields` 投影读面）：
/// `tenant_id=?` 打头走 `idx_state_key_value (tenant_id, field_key, value)`
/// 现有索引，键过滤谓词同 [`state_keys_query`]（精确 IN + 尾点前缀 substr）。
/// 空键集或无有效键 = `None`（调用方零查询直返空）。
pub(super) fn state_keys_tenant_query(
    tenant_id: &str,
    keys: &[String],
) -> Option<(String, Vec<SqlValue>)> {
    let (exact, prefixes) = partition_state_keys(keys);
    if exact.is_empty() && prefixes.is_empty() {
        return None;
    }
    let mut conds: Vec<String> = Vec::new();
    let mut binds: Vec<SqlValue> = vec![SqlValue::Text(tenant_id.to_string())];
    append_key_filter_predicates("field_key", &exact, &prefixes, &mut conds, &mut binds);
    Some((
        format!(
            "SELECT pipeline_id, field_key, value, value_kind FROM pipeline_state \
             WHERE tenant_id=?1 AND ({})",
            conds.join(" OR ")
        ),
        binds,
    ))
}

impl SqliteStore {
    /// 周期刷新优化器统计（家政；同步 SQLite 调用，调用方放到阻塞执行域），返回
    /// `sqlite_stat1` 的内容是否有变化。
    ///
    /// 统计重写只改 `sqlite_stat1` 的行、不改 schema cookie，已打开的其它连接
    /// （读池）不会重载——统计有变化时推进 schema cookie，令它们在下一条语句
    /// 执行时重载 schema 与统计；本连接同步更新内存 cookie，不触发重载。
    pub fn refresh_query_planner_statistics(&self) -> Result<bool, StorageError> {
        let conn = self.conn.lock();
        if !refresh_statistics(&conn)? {
            return Ok(false);
        }
        let cookie: i64 = conn.query_row("PRAGMA schema_version", [], |row| row.get(0))?;
        conn.execute_batch(&format!("PRAGMA schema_version = {};", cookie + 1))?;
        Ok(true)
    }
}
