// @feature: FP-0.2.一 插件协议（store 会话/运行存储核心） | @ci: rust-test
//! SQLite 存储实现
//!
//! 实现 StorageBackend trait，使用 rusqlite 作为 SQLite 后端。
//! 消息层为 op 模型单格式：`message_slots`（纯索引槽位表）+ `blobs`（整条消息
//! 全文，内容寻址去重）——消息持久化走单一真值，无投影链路。
//!
//! [来源: docs/working/adr_engine_design.md §4.2]

/// 内核自有 per-run 易变键：checkpoint 瘦身与冷恢复合并跳过的内核侧键集（GAP-3）。
///
/// 这些键属于"本轮运行"而非"管道累计状态"——残留会在恢复时覆盖下一轮的
/// 新输入（重启后旧 user 消息被重放消费）。内核恢复侧（api server.rs）经
/// lib.rs 再导出消费同一份，双侧语义单一来源。
///
/// 插件语义的 per-run 键（tool_schemas/conversation_mode/thinking_strength/
/// core_type/core_plugin 等）**不在本表**——由插件 manifest `state.volatile_keys`
/// 声明（P1-4 声明化）。checkpoint 落档剥离集 = 本表 ∪ 声明键并集：api 收集
/// 全部 manifest 声明，经 `StorageBackend::set_declared_volatile_keys` 注入
/// store，与内核自有键在同一剥离点（save_checkpoint）消费；恢复合并侧
/// （api merge_recovered_scalars）消费同一并集跳过。新插件引入 per-run 键
/// 零内核改动，与 persistent_fields 声明化对称。
///
/// `ended` 与 `suspended` 同属 per-run 终止标志：post 阶段每轮由追踪插件写
/// `ended=true`，若残留进下一轮 initial_state，引擎
/// `execute_steps`/`execute_body` 见 ended 即短路——冷恢复（registry 丢失）
/// 后 run 秒终 completed、LLM 一次请求都不发。
///
/// `should_stop` 同属 per-run 控制键（控制状态键契约 ADR 2026-08-30）：
/// 插件终止请求在轮边界折算为 ended，残留会让冷恢复后的 run 立即终止。
/// `router.stop_reason` 是终止署名键，与 should_stop 同写同消——署名跨
/// run 残留会让恢复后的 run 按上一 run 的原因映射终态。
pub const VOLATILE_RUN_KEYS: &[&str] = &[
    "message",
    "input",
    "message_id",
    // run_id 是本轮取消/状态轮询的定位锚：快照恢复若不跳过，上一 run 的
    // run_id 会顶掉新 run 刚种的锚，停止/中断信号路由到旧 run 而失效。
    "run_id",
    "suspended",
    "ended",
    // run_status 是内核持有的实际状态（2026-09-03 双状态裁定）：每轮派发
    // 注入 running、收束由引擎按终态映射单点改写——快照恢复若不剥离，上一
    // run 的终态（如 completed）会顶掉本轮 running 起点，轮中可观测性失真。
    "run_status",
    "should_stop",
    "router.stop_reason",
    "_assistant_id_assigned",
    "_pending_message_ops",
    // agent_id 非派发注入键：执行身份 = 管道 state 持久键 agent.id（出生方经
    // state 透传，agent_config_load/工具面消费），派发不注入。保留拦截——
    // 旧 checkpoint/轨迹恢复会把残留 agent_id 带回 state。
    "agent_id",
    // 「终态未落库」补偿标记（B5）：update_run_status 重试耗尽后的观测键，
    // 只做 G8 排空兜底的补写识别面——残留进下一轮 state 无意义且误导消费方。
    "terminal_persist_failed",
    // 真删型 run 簿记键（run_ended_at / suspended_reason）：表行是唯一真值，
    // state 副本是陈旧快照——不入档、不回流新 run（起步真删表行后旧副本会
    // 顶回上一轮终点/归因）。run_stop_reason 不在本表：表行空串压得住副本。
    "run_ended_at",
    "suspended_reason",
];

use std::sync::Arc;
use std::time::Duration;

use agentos_core::traits::{
    MessageQueryOpts, SessionListFilter, StorageBackend, StreamingSlotSweep,
};
use agentos_core::types::{
    DispatchRequest, MessageRecord, PatchType, PendingInputRecord, PipelineRunInfo, RunRecord,
    RunStatus, SegmentRecord, SessionRecord, StorageError, TraceEntry, UserRecord,
};
use async_trait::async_trait;
use parking_lot::Mutex;
use r2d2_sqlite::SqliteConnectionManager;
use rusqlite::{Connection, OptionalExtension};
use tracing::{error, info, warn};

mod blob_readback;
mod query_planner;
mod schema;
mod toolres_v2;
/// traces 保留天数默认值（ADR 2026-09-11）：traces 每 step 追加一行、blobs
/// 内容寻址去重且不随消息/管道删除级联清理，无保留机制两表无界增长。
/// `AGENTOS_TRACE_RETENTION_DAYS` 可覆盖；0 = 禁用清扫。
pub const TRACE_RETENTION_DAYS_DEFAULT: u64 = 90;

/// 保留天数钳制上限（≈100 年）：env 误配超大值时把 cutoff 钳在 DateTime
/// 值域内，清扫任务不因 cutoff 计算溢出而 panic。
const TRACE_RETENTION_DAYS_MAX: u64 = 36_500;

/// traces 保留天数：`AGENTOS_TRACE_RETENTION_DAYS` > 默认
/// [`TRACE_RETENTION_DAYS_DEFAULT`]。解析失败回落默认（清扫是家政不是正确性
/// 路径，误配不阻断启动，与 `AGENTOS_MAX_CONCURRENT_RUNS` 同规）；0 = 禁用
/// （接线侧据此不启动清扫任务）；超出 [`TRACE_RETENTION_DAYS_MAX`] 按上限钳制。
pub fn trace_retention_days() -> u64 {
    std::env::var("AGENTOS_TRACE_RETENTION_DAYS")
        .ok()
        .and_then(|v| v.parse::<u64>().ok())
        .unwrap_or(TRACE_RETENTION_DAYS_DEFAULT)
        .min(TRACE_RETENTION_DAYS_MAX)
}

/// consumed_refresh_jtis 行保留窗口（秒）：与 refresh token 有效期上限对齐
/// （api auth REFRESH_TOKEN_TTL_SECS = 7 天）——token 本身过期后，其消费
/// 记录不再有吊销意义，消费写入时顺手清理窗口外旧行，表不无界增长。
const CONSUMED_REFRESH_JTI_TTL_SECS: u64 = 7 * 24 * 60 * 60;

use schema::{
    ddl_sql, migrate_add_pending_pipeline_config_id, migrate_add_tenant_id,
    migrate_add_users_must_change_password, migrate_drop_legacy_message_slots,
    migrate_retire_runs_branches, retire_table_preserve_rows, MIGRATIONS, SCHEMA_VERSION,
};

/// SQLite 连接忙等超时（毫秒）：SQLite 默认 0 = 遇锁立即返回 SQLITE_BUSY，
/// 多连接并发（db-admin 只读面每请求连接、清理前 VACUUM INTO 快照等）下忙等
/// 无防护。5000ms 与 db-admin 查询车道 5s 安全超时口径对齐。db-admin 只读
/// 连接（read_faces）经 engine 再导出消费同一常量，值不漂移。
pub const SQLITE_BUSY_TIMEOUT_MS: i64 = 5000;

/// 读连接池容量（读写分离，ADR 2026-12-04-kernel-storage-read-pool）：
/// SELECT 类读路径的并行度上限。WAL 下多连接读不互斥、读与写连接互不阻塞，
/// 2026-12-04 装机雪崩（读读在单连接互斥锁上排队放大）的对症解；写路径仍走
/// 单连接（单写者，见 [`SqliteStore`]）。运行期生效值经
/// [`resolve_read_pool_size`]（env `AGENTOS_DB_READ_POOL_SIZE` 可调，⑬ 线程/
/// 池裁定 2026-12-10「必须环境变量、负载大可调大」，默认值暂不动，阶段 B
/// env 扫参后再定）。
pub const READ_POOL_SIZE: u32 = 4;

/// 读池容量 env 旋钮解析：`AGENTOS_DB_READ_POOL_SIZE` 显式正值生效；未设 /
/// 0 / 非法回落 [`READ_POOL_SIZE`]（配置项非开关——池容量 0 无意义，
/// fail-soft 与内核其余 env 解析同型）。env 只在启动读（建池时），重启生效。
pub fn resolve_read_pool_size() -> u32 {
    std::env::var("AGENTOS_DB_READ_POOL_SIZE")
        .ok()
        .and_then(|v| v.trim().parse::<u32>().ok())
        .filter(|&n| n > 0)
        .unwrap_or(READ_POOL_SIZE)
}

/// pipeline_state 大值 blob 化阈值（字节）：超过即把值本体写入 blobs 表、
/// 行内只存 blob_id 引用（value_kind='blob_ref'）——「state 只存索引字段，
/// 大对象本体走 blobs 文件面」（ADR 2026-12-04-state-single-truth-checkpoint-demote）。
/// 「数 KB」量级：system_message（~45KB）/tool_output_contracts（~40KB）类
/// 执行态键入表行时不整块塞行。
pub const STATE_BLOB_REF_THRESHOLD_BYTES: usize = 4096;

/// blob 引用行的 value_kind 标记：value 列存 blob_id（纯文本），读面经 blobs
/// 表读时重建 JSON 值。与既有标量编解码（[`encode_state_value`]）同层。
pub const VALUE_KIND_BLOB_REF: &str = "blob_ref";

/// checkpoint 快照来源标记值（信封键 `ckpt_truth_src` 的取值）：表行同源快照
/// （新格式）。启动对账据此区分 legacy 快照（引擎内存序列化时代产物）。
pub const CHECKPOINT_TRUTH_SRC_TABLE_ROW: &str = "table_row";

/// checkpoint 信封键（非 state 内容）：随快照 JSON 存储、消费者按信封剥离，
/// 不参与「checkpoint 内容 ⊆ 表行内容」不变量。
pub const CHECKPOINT_ENVELOPE_KEYS: &[&str] = &["ckpt_max_seq", "ckpt_truth_src"];

/// 身份键清单（启动对账补齐面，ADR
/// 2026-12-04-state-single-truth-checkpoint-demote）：管道身份锚——表行缺失时
/// 由启动对账从 pipeline_sessions / 最近 checkpoint 补齐。
pub const IDENTITY_STATE_KEYS: &[&str] = &[
    "pipeline_id",
    "session_id",
    "user_id",
    "context.session_id",
    "context.task_id",
];

/// 身份键补齐的值域上限（字节）：身份键天然小值，防意外大值经迁移塞行。
const STATE_IDENTITY_VALUE_MAX_BYTES: usize = 512;

/// 启动对账身份键补齐的每启动管道上限（防超大库首启长尾；幂等，下次启动续补）。
const STATE_TRUTH_BACKFILL_BATCH: usize = 500;

/// 启动对账 legacy 漂移审计的每启动管道上限（legacy 尾巴单调收缩，续审幂等）。
const STATE_TRUTH_AUDIT_BATCH: usize = 200;

/// 漂移样本收录上限（error 日志样本条数，防超长日志）。
const STATE_TRUTH_DRIFT_SAMPLE_MAX: usize = 20;

/// 启动对账报告（reconcile_state_truth_at_boot 返回值）：调用方（boot stage）
/// 据此留痕，测试据此断言。
#[derive(Debug, Default, PartialEq, Eq)]
pub struct StateTruthReconcileReport {
    /// 身份键补齐触达的管道数。
    pub identity_backfilled_pipelines: usize,
    /// 补齐的身份键总数。
    pub identity_keys_backfilled: usize,
    /// 发现漂移的 legacy 管道数。
    pub legacy_drift_pipelines: usize,
    /// 漂移键总数（checkpoint 有、表行无）。
    pub drift_key_total: usize,
    /// 本批实际审计的 legacy 管道数。
    pub legacy_scanned: usize,
    /// legacy 管道总数（超出单批上限部分下次启动续审）。
    pub legacy_total: usize,
    /// 漂移样本（"pipeline_id::key"，上限 [`STATE_TRUTH_DRIFT_SAMPLE_MAX`]）。
    pub drift_samples: Vec<String>,
}

/// 读连接池取用超时（秒）：池耗尽（并发读 > [`READ_POOL_SIZE`] 且都未归还）
/// 时等待归还的上限，超时报错不无限悬挂。
const READ_POOL_CHECKOUT_TIMEOUT_SECS: u64 = 5;

/// 读池连接类型（Deref 到 `Connection`，guard Drop 自动归还）。
type ReadConnection = r2d2::PooledConnection<SqliteConnectionManager>;

/// 孤儿 blob 清扫临时表命名序号：同一共享连接上并发的清扫互不撞名。
static BLOB_GC_TEMP_SEQ: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

/// 孤儿 blob 单批复核上限：批间释放连接锁（单连接互斥），其它查询不被长事务
/// 饿死。
const BLOB_GC_BATCH: usize = 500;

/// 对账宽限期（秒）：只收编 created_at 早于该窗口的 blob——两阶段写入窗口
/// （blob 已落、引用行未落同事务）不被误登记；候选复核仍是最终闸。
const BLOB_GC_RECONCILE_GRACE_SECS: i64 = 600;

/// 对账单批扫描行数：批间释放连接锁（同 [`BLOB_GC_BATCH`] 模式）。
const BLOB_GC_RECONCILE_BATCH: usize = 500;

/// 对账单轮批数上限：单 tick 有界工作量；未扫完下个 tick 幂等续扫
/// （登记是 INSERT OR IGNORE）。
const BLOB_GC_RECONCILE_MAX_BATCHES: usize = 40;

/// traces 保留清扫单批删除行数：批间释放连接锁，长清扫不独占唯一连接。
const TRACE_PURGE_BATCH: usize = 1000;

/// trace 账本 blob 引用回填单批扫描行数：批间释放连接锁（同 [`BLOB_GC_BATCH`]
/// 模式），回填未完成前清扫面保守跳过。
const TRACE_BLOB_REFS_BACKFILL_BATCH: usize = 500;

/// 回填单轮批数上限：单 tick 有界工作量；未扫完下个 tick 从游标续扫。
const TRACE_BLOB_REFS_BACKFILL_MAX_BATCHES: usize = 40;

/// 从 trace 的 `patch_data` 提取账本 blob 引用：`messages._ops` 中 set op 的
/// blob_id（op 自带优先；dispatch 侧自建 op 只有 msg 时按内容寻址推导——与槽位
/// 写表/账本回溯 [`crate::store`] 消费方同口径）。其它形态返回空。
fn collect_trace_blob_refs(patch_data: &serde_json::Value) -> Vec<String> {
    let Some(ops) = patch_data
        .get("messages")
        .and_then(|m| m.get("_ops"))
        .and_then(|v| v.as_array())
    else {
        return Vec::new();
    };
    let mut refs = Vec::new();
    for op in ops {
        if op.get("op").and_then(|v| v.as_str()) != Some("set") {
            continue;
        }
        if let Some(blob_id) = op.get("blob_id").and_then(|v| v.as_str()) {
            refs.push(blob_id.to_string());
        } else if let Some(msg) = op.get("msg").filter(|m| m.is_object()) {
            let src =
                serde_json::to_string(msg).expect("serde_json Value serialization is infallible");
            refs.push(agentos_core::ids::compute_blob_id(src.as_bytes()));
        }
    }
    refs
}

/// SQLite 四表存储实现（读写分离：写单连接单写者 + 读连接池）。
///
/// 写连接：`rusqlite::Connection` 线程安全包装在 `Arc<Mutex>` 中（单写者，
/// WAL 正确语义；事务/blob 去重/trace seq 单调分配依赖该临界区）。
/// 读连接池：SELECT 类读路径经 [`SqliteStore::read_conn`] 从 r2d2 池取连接
/// （[`READ_POOL_SIZE`] 条，WAL 多读并行不互斥，ADR 2026-12-04-kernel-
/// storage-read-pool）。
/// 支持 WAL 模式以提高并发读写性能。
/// Clone 语义：浅拷 Arc 字段，多个 clone 共享同一写连接、同一读池与同一 DB
/// 线程池。DB 线程池派发转发 trait 方法时需要（'self' 借用无法 move 进闭包）。
#[derive(Clone)]
pub struct SqliteStore {
    conn: Arc<Mutex<Connection>>,
    /// 读连接池：SELECT 类读路径专用，与写连接无互斥（guard Drop 归还）。
    read_pool: Arc<r2d2::Pool<SqliteConnectionManager>>,
    /// 固定长命 DB 工作线程池：async 面的阻塞调用统一派发到此执行（见
    /// [`DedicatedDbPool`]）——固定线程持续复用 per-thread 堆，避免阻塞池
    /// 短命线程换手导致的堆废弃滞留。
    pool: Arc<DedicatedDbPool>,
    /// 插件声明 per-run 易变键并集（P1-4 声明化）：checkpoint 落档剥离集 =
    /// 内核自有键（VOLATILE_RUN_KEYS）∪ 本集。经 `set_declared_volatile_keys`
    /// 注入（api 从 manifest 声明收集，随派发刷新），缺省空集。
    declared_volatile_keys: Arc<parking_lot::RwLock<std::collections::HashSet<String>>>,
}

/// 判断 StorageError 是否为 SQLite 损坏类错误（可自愈重建）。
///
/// 覆盖 rusqlite 对坏库的典型报错：
/// - `database disk image is malformed`（SQLITE_CORRUPT=11，宿主 .kernel_02.log 即此报错）
/// - `file is not a database` / `file is encrypted or is not a database`（SQLITE_NOTADB=26）
/// - 其他包含 corrupt 字样的损坏描述
///
/// 权限/IO/磁盘满等非损坏错误**不**在此列，原样传播、不做静默降级。
fn is_corruption_error(e: &StorageError) -> bool {
    match e {
        StorageError::Database(msg) => {
            let lower = msg.to_lowercase();
            lower.contains("malformed")
                || lower.contains("not a database")
                || lower.contains("file is encrypted")
                || lower.contains("corrupt")
        }
        _ => false,
    }
}

/// 从槽位行的 blob 数据重建消息全文 JSON。
///
/// - `blob_id` 为 `None`：**合法缺失**（槽位本就无全文指针）→ 空对象，不算损坏；
/// - `blob_id` 有值但 blob 行缺失 / 非 UTF-8 / JSON 解析失败：**损坏** → 仍降级为
///   空对象（读路径行为不变），返回原因字符串供调用方聚合 warn（观测）。
fn decode_slot_message(
    blob_id: Option<&str>,
    data: Option<&[u8]>,
) -> (serde_json::Value, Option<String>) {
    let empty = || serde_json::Value::Object(Default::default());
    if blob_id.is_none() {
        return (empty(), None);
    }
    let Some(data) = data else {
        return (empty(), Some("blob 行缺失".to_string()));
    };
    let Some(text) = std::str::from_utf8(data).ok() else {
        return (empty(), Some("blob 内容非 UTF-8".to_string()));
    };
    match serde_json::from_str(text) {
        // v2 解码回填（FP-TOOLRES-V2）：有哨兵按形态码回填 content，无哨兵直通
        // （v1 盘面免迁移）；回填失败 = 损坏，沿既有损坏通道降级空对象 + warn
        // 聚合（读路径行为不变）。
        Ok(v) => match toolres_v2::decode_backfill_slot_message(v) {
            Ok(v) => (v, None),
            Err(reason) => (empty(), Some(reason)),
        },
        Err(e) => (empty(), Some(format!("blob JSON 解析失败: {e}"))),
    }
}

/// 从段成员引用列表 blob 重建成员消息全文数组（`get_message_segment` 专用）。
///
/// members_blob = 成员 blob_id 的 JSON 数组（写入方保证）；任一环缺失/解析失败
/// 显式报错——清扫保留段引用面，缺失即真损坏，降级会静默丢历史。
fn resolve_segment_members(
    conn: &Connection,
    members_blob_id: &str,
) -> Result<Vec<serde_json::Value>, StorageError> {
    let data: Option<Vec<u8>> = conn
        .query_row(
            "SELECT data FROM blobs WHERE blob_id = ?1",
            [members_blob_id],
            |row| row.get(0),
        )
        .optional()?;
    let Some(data) = data else {
        return Err(StorageError::NotFound(format!(
            "段引用列表 blob 缺失: {members_blob_id}"
        )));
    };
    let text = std::str::from_utf8(&data)
        .map_err(|e| StorageError::Serialization(format!("段引用列表非 UTF-8: {e}")))?;
    let member_blob_ids: Vec<String> = serde_json::from_str(text)
        .map_err(|e| StorageError::Serialization(format!("段引用列表解析失败: {e}")))?;
    let mut members = Vec::with_capacity(member_blob_ids.len());
    for blob_id in member_blob_ids {
        let data: Option<Vec<u8>> = conn
            .query_row(
                "SELECT data FROM blobs WHERE blob_id = ?1",
                [&blob_id],
                |row| row.get(0),
            )
            .optional()?;
        let Some(data) = data else {
            return Err(StorageError::NotFound(format!(
                "段成员 blob 缺失: {blob_id}"
            )));
        };
        let text = std::str::from_utf8(&data)
            .map_err(|e| StorageError::Serialization(format!("段成员非 UTF-8: {e}")))?;
        let member: serde_json::Value = serde_json::from_str(text)
            .map_err(|e| StorageError::Serialization(format!("段成员解析失败: {e}")))?;
        // v2 解码回填（FP-TOOLRES-V2，与 decode_slot_message 同口径）；成员读路径
        // 严格语义：回填失败 = 真损坏，显式报错不静默降级（缺失即真损坏同款）。
        let member = toolres_v2::decode_backfill_slot_message(member)
            .map_err(StorageError::Serialization)?;
        members.push(member);
    }
    Ok(members)
}

/// 从消息 JSON + 槽位元数据**读时重建** `MessageRecord`（纯索引行读路径共用）。
///
/// 纯索引行不再存内容列，所有字段从 blob 里的整条消息 JSON 提取——
/// 存储收敛，接口形状不变（前端/HTTP 读侧零改动）。
#[allow(clippy::too_many_arguments)]
fn slot_row_to_record(
    msg: &serde_json::Value,
    seq: i64,
    message_id: String,
    blob_id: Option<String>,
    created_at: String,
    pipeline_id: Option<String>,
    run_id: Option<String>,
) -> MessageRecord {
    let role = msg
        .get("role")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let content = extract_content_string(msg);
    // 读时重建全文（存储收敛后无截断限制；字段名保留 preview 以稳接口形状）
    let content_preview = content.clone();
    // tool 结果状态：envelope 优先（结构化真相：tool_result.success/error），
    // content 前缀兜底（无 envelope 时的旧语义）。
    let (status, error) = if role == "tool" {
        let env = msg.get("tool_result");
        let env_success = env
            .and_then(|tr| tr.get("success"))
            .and_then(|v| v.as_bool());
        match env_success {
            Some(false) => {
                let err = env
                    .and_then(|tr| tr.get("error"))
                    .and_then(|v| v.as_str())
                    .map(String::from)
                    .or_else(|| content.strip_prefix("Error: ").map(String::from));
                (Some("failed".to_string()), err)
            }
            Some(true) => (Some("completed".to_string()), None),
            None => {
                if let Some(err_msg) = content.strip_prefix("Error: ") {
                    (Some("failed".to_string()), Some(err_msg.to_string()))
                } else {
                    (Some("completed".to_string()), None)
                }
            }
        }
    } else {
        // 非 tool 消息：blob status 同源透出（缺陷B，台账 R1）——中断/错误半截
        // assistant 消息 blob 带 status=interrupted/error（llm_core 落库原文，
        // WS 热路径 message_status_from_blob 同键），REST 冷路径读同一真值，
        // 冷热读面同构；正常消息 blob 无 status 键 → None（handler 回退
        // completed，行为不变）。
        let blob_status = msg
            .get("status")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .map(String::from);
        (blob_status, None)
    };
    MessageRecord {
        message_id,
        run_id: run_id.unwrap_or_default(),
        seq_in_branch: seq as u32,
        role,
        blob_id,
        content_preview: Some(content_preview),
        created_at,
        pipeline_id,
        tool_calls_json: msg.get("tool_calls").map(|tc| {
            serde_json::to_string(tc).expect("serde_json Value serialization is infallible")
        }),
        tool_call_id: msg
            .get("tool_call_id")
            .and_then(|v| v.as_str())
            .map(String::from),
        reasoning_content: msg
            .get("reasoning_content")
            .and_then(|v| v.as_str())
            .map(String::from),
        status,
        error,
        // envelope 随消息持久化（tool_result 字段），读时提取
        tool_result_json: msg.get("tool_result").map(|tr| {
            serde_json::to_string(tr).expect("serde_json Value serialization is infallible")
        }),
        // 自定义元数据随 blob 全文持久化，读时原样提取（user 消息的
        // client_message_id 幂等键契约，ADR 2026-08-21）
        metadata: msg.get("metadata").filter(|m| m.is_object()).cloned(),
        // 执行身份戳记读时提取（assistant blob 的 agent_id）：空串归一为
        // None，读侧统一缺省不污染
        agent_id: msg
            .get("agent_id")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .map(String::from),
    }
}

/// 从 messages 数组元素提取 content 的字符串表示。
///
/// content 可能是字符串（普通文本/工具结果）或数组（多 part：thinking/text 等）。
/// 数组形式时拼接所有 text part 的 text 字段，保持与前端渲染一致。
fn extract_content_string(msg: &serde_json::Value) -> String {
    match msg.get("content") {
        Some(serde_json::Value::String(s)) => s.clone(),
        // 多 part：拼接 text/thinking 的内容
        Some(serde_json::Value::Array(parts)) => parts
            .iter()
            .filter(|p| {
                matches!(
                    p.get("type").and_then(|v| v.as_str()),
                    Some("text" | "thinking")
                )
            })
            .filter_map(|p| p.get("text").and_then(|v| v.as_str()))
            .collect::<Vec<_>>()
            .join("\n"),
        _ => String::new(),
    }
}

/// 流式占位行 blob 的「三空」判定（run 起手 sweep 删行判据，ADR
/// 2026-11-06-round-entry-slot-placeholder 决策6）：文本（content，含多 part
/// 形态）/ 思考（reasoning_content）/ 保留 tool_calls 三路全空 → true。
/// 与 llm_core 三路判据（2026-11-04 契约）同词汇：任一路非空即用户可见产出，
/// sweep 不得删（改标 interrupted 留账）。
fn slot_blob_is_empty(msg: &serde_json::Value) -> bool {
    let content_empty = extract_content_string(msg).trim().is_empty();
    let reasoning_empty = msg
        .get("reasoning_content")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .unwrap_or("")
        .is_empty();
    let calls_empty = msg
        .get("tool_calls")
        .and_then(|v| v.as_array())
        .map(|a| a.is_empty())
        .unwrap_or(true);
    content_empty && reasoning_empty && calls_empty
}

/// 备份损坏的 SQLite 文件（含 -wal/-shm 伴生文件）为 `<src>.corrupt-<ts>`，保留现场供排查。
///
/// 返回本次备份的路径前缀 `<path>.corrupt-<ts>`（fail-closed 错误信息据此指引现场位置）。
///
/// 注意：WAL 模式下损坏可能落在 -wal/-shm 伴生文件中，因此三个文件一起处理。
/// 个别文件备份失败只 warn 不阻断——现场能保多少保多少，open 侧无论备份成败
/// 都会在默认路径 fail-closed 拒启，不会在无现场的情况下继续。
fn backup_corrupt_files(path: &str) -> String {
    let ts = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| format!("{}.{}", d.as_secs(), d.subsec_nanos()))
        .unwrap_or_else(|_| "unknown".to_string());
    let prefix = format!("{path}.corrupt-{ts}");
    for suffix in ["", "-wal", "-shm"] {
        let src = format!("{path}{suffix}");
        let dst = format!("{prefix}{suffix}");
        if std::path::Path::new(&src).exists() {
            match std::fs::rename(&src, &dst) {
                Ok(()) => warn!(
                    from = %src,
                    to = %dst,
                    "损坏的 SQLite 文件已备份保留现场"
                ),
                Err(e) => warn!(
                    from = %src,
                    error = %e,
                    "损坏的 SQLite 文件备份失败（现场不完整，启动仍将中止）"
                ),
            }
        }
    }
    prefix
}

/// 解析 traces.patch_type 字符串为 PatchType。
///
/// 未知值静默归 StateUpdate 是既有语义（新引擎写入方全部命中已知值），
/// 但必须留痕——未知值 warn 暴露，避免冷恢复回放对新增类型静默降级。
fn parse_patch_type(patch_type: &str, plugin_id: &str) -> PatchType {
    match patch_type {
        "state_update" => PatchType::StateUpdate,
        "route_signal" => PatchType::RouteSignal,
        "error" => PatchType::Error,
        "lifecycle" => PatchType::Lifecycle,
        "rollback" => PatchType::Rollback,
        _ => {
            warn!(
                plugin_id = %plugin_id,
                patch_type = %patch_type,
                "traces 出现未知 patch_type，按 StateUpdate 处理（写入方新增类型需登记）",
            );
            PatchType::StateUpdate
        }
    }
}

/// runs.status 文本 → RunStatus：未知值 warn 留痕后按 Running 处理（读取
/// 路径不可 fail，但写入方新增状态必须登记——与 parse_patch_type 同标准）。
fn parse_run_status(status: &str, run_id: &str) -> RunStatus {
    match status {
        "running" => RunStatus::Running,
        "suspended" => RunStatus::Suspended,
        "completed" => RunStatus::Completed,
        "failed" => RunStatus::Failed,
        "cancelled" => RunStatus::Cancelled,
        _ => {
            warn!(
                run_id = %run_id,
                status = %status,
                "runs 出现未知 status，按 Running 处理（写入方新增状态需登记）",
            );
            RunStatus::Running
        }
    }
}

// ── state 标量编解码（ADR 2026-09-18：pipeline_state 值域标量化）──────────

/// serde_json Value → (标量文本, 类型标记)。结构化值（数组/对象）以
/// value_kind='json' 过渡留存（非标量声明键的域迁移批次消灭），不丢数据。
fn encode_state_value(value: &serde_json::Value) -> (String, &'static str) {
    match value {
        serde_json::Value::Null => (String::new(), "null"),
        serde_json::Value::Bool(b) => (b.to_string(), "bool"),
        serde_json::Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                (i.to_string(), "int")
            } else {
                (n.to_string(), "real")
            }
        }
        serde_json::Value::String(s) => (s.clone(), "str"),
        other => (other.to_string(), "json"),
    }
}

/// (类型标记, 标量文本) → serde_json Value。损坏值降级为原始字符串标量
/// （显式 fallback，不让单行损坏炸整个 state 重建）。
fn decode_state_value(kind: &str, raw: &str) -> serde_json::Value {
    match kind {
        "null" => serde_json::Value::Null,
        "bool" => serde_json::Value::Bool(raw == "true"),
        "int" => raw
            .parse::<i64>()
            .map(|i| serde_json::Value::Number(serde_json::Number::from(i)))
            .unwrap_or_else(|_| serde_json::Value::String(raw.to_string())),
        "real" => raw
            .parse::<f64>()
            .ok()
            .and_then(serde_json::Number::from_f64)
            .map(serde_json::Value::Number)
            .unwrap_or_else(|| serde_json::Value::String(raw.to_string())),
        "str" => serde_json::Value::String(raw.to_string()),
        _ => {
            serde_json::from_str(raw).unwrap_or_else(|_| serde_json::Value::String(raw.to_string()))
        }
    }
}

/// 带连接的解码（blob 引用行读时重建）：value_kind='blob_ref' 的行 value 列
/// 存 blob_id，经 blobs 表取回内容，按写盘对称重建（JSON 文档 → 原值；字符串
/// 原文 → 原值，见 [`blob_readback`]）。悬空（blob 缺失）降级为 blob_id 字符串
/// 并 warn 留痕——静默丢字段会让冷启动重建悄悄缺值（与 [`decode_state_value`]
/// 同一 fallback 口径）。
fn decode_state_value_with_blob(conn: &Connection, kind: &str, raw: &str) -> serde_json::Value {
    if kind != VALUE_KIND_BLOB_REF {
        return decode_state_value(kind, raw);
    }
    let data: Option<Vec<u8>> = conn
        .query_row(
            "SELECT data FROM blobs WHERE blob_id = ?1",
            rusqlite::params![raw],
            |row| row.get(0),
        )
        .optional()
        .unwrap_or(None);
    match data {
        Some(bytes) => blob_readback::rebuild_blob_ref_value(&bytes),
        None => {
            warn!(blob_id = %raw, "state blob 引用悬空（blob 已被清理），降级原始 id 字符串");
            serde_json::Value::String(raw.to_string())
        }
    }
}

/// 将请求键集拆分并去重为 `(exact, prefixes)`：
/// - 以 `.` 结尾且去尾点后非空的条目归入 `prefixes`（保留尾点以锁段边界）；
/// - 裸 `"."`（去尾点后为空）忽略，避免退化为全表通配；
/// - 其余条目归入 `exact` 精确匹配。
fn partition_state_keys(keys: &[String]) -> (Vec<&str>, Vec<&str>) {
    let mut exact = Vec::new();
    let mut exact_seen = std::collections::HashSet::new();
    let mut prefixes = Vec::new();
    let mut prefix_seen = std::collections::HashSet::new();
    for k in keys {
        if let Some(stem) = k.strip_suffix('.') {
            if !stem.is_empty() && prefix_seen.insert(k.as_str()) {
                prefixes.push(k.as_str());
            }
        } else if exact_seen.insert(k.as_str()) {
            exact.push(k.as_str());
        }
    }
    (exact, prefixes)
}

/// 将去重后的 `(exact, prefixes)` 拼为参数化 SQL 谓词并追加绑定值：
/// 精确键走 `IN (...)`，尾点前缀走 `substr(col, 1, length(?)) = ?`
/// （SQLite 二进制比较，严格区分大小写且无通配符转义面）。
fn append_key_filter_predicates(
    column: &str,
    exact: &[&str],
    prefixes: &[&str],
    conds: &mut Vec<String>,
    binds: &mut Vec<rusqlite::types::Value>,
) {
    if !exact.is_empty() {
        let base = binds.len();
        let placeholders: Vec<String> = (0..exact.len())
            .map(|i| format!("?{}", base + i + 1))
            .collect();
        conds.push(format!("{column} IN ({})", placeholders.join(",")));
        binds.extend(
            exact
                .iter()
                .map(|k| rusqlite::types::Value::Text((*k).to_string())),
        );
    }
    for p in prefixes {
        let idx = binds.len() + 1;
        conds.push(format!("substr({column}, 1, length(?{idx})) = ?{idx}"));
        binds.push(rusqlite::types::Value::Text((*p).to_string()));
    }
}

/// 运行簿记投影：pipeline_state 运行键聚合读取的中间结构（runs 表退役后的
/// RunRecord 合成源）。
struct RunProjection {
    pipeline_id: String,
    run_id: String,
    status: String,
    started_at: String,
    ended_at: Option<String>,
    config_hash: String,
    suspend_request_id: Option<String>,
}

impl RunProjection {
    /// 合成 [`RunRecord`]（对外形状契约保持：current_branch/current_seq 为
    /// 导航指针退役后的恒定兼容值；suspend_request_id 映射回
    /// metadata.pending_interaction_request_id——空串视为已清凭据，不合成
    /// "在场"形态）。
    fn into_run_record(self, tenant_id: &str) -> RunRecord {
        let suspend_request_id = self.suspend_request_id.filter(|req| !req.is_empty());
        RunRecord {
            run_id: self.run_id,
            config_hash: self.config_hash,
            status: parse_run_status(&self.status, ""),
            tenant_id: tenant_id.to_string(),
            created_at: self.started_at,
            ended_at: self.ended_at,
            current_branch: "main".to_string(),
            current_seq: 0,
            metadata: suspend_request_id
                .map(|req| serde_json::json!({ "pending_interaction_request_id": req })),
            pipeline_id: Some(self.pipeline_id),
        }
    }
}

/// 读单个管道的运行簿记投影（键缺失 = None；run_id 缺失视为无运行记录）。
fn load_run_projection(
    conn: &Connection,
    pipeline_id: &str,
    tenant_id: &str,
) -> Result<Option<RunProjection>, StorageError> {
    let row = conn.query_row(
        "SELECT \
            MAX(CASE WHEN field_key='run_id' THEN value END), \
            MAX(CASE WHEN field_key='run_status' THEN value END), \
            MAX(CASE WHEN field_key='run_started_at' THEN value END), \
            MAX(CASE WHEN field_key='run_ended_at' THEN value END), \
            MAX(CASE WHEN field_key='suspend_request_id' THEN value END) \
         FROM pipeline_state WHERE pipeline_id = ?1 AND tenant_id = ?2 AND field_key IN \
            ('run_id','run_status','run_started_at','run_ended_at','suspend_request_id')",
        rusqlite::params![pipeline_id, tenant_id],
        |row| {
            Ok((
                row.get::<_, Option<String>>(0)?,
                row.get::<_, Option<String>>(1)?,
                row.get::<_, Option<String>>(2)?,
                row.get::<_, Option<String>>(3)?,
                row.get::<_, Option<String>>(4)?,
            ))
        },
    );
    let (run_id, status, started_at, ended_at, suspend_request_id) = match row {
        Ok(v) => v,
        Err(rusqlite::Error::QueryReturnedNoRows) => return Ok(None),
        Err(e) => return Err(e.into()),
    };
    let Some(run_id) = run_id else {
        return Ok(None);
    };
    Ok(Some(RunProjection {
        pipeline_id: pipeline_id.to_string(),
        run_id,
        status: status.unwrap_or_else(|| "running".to_string()),
        started_at: started_at.unwrap_or_default(),
        ended_at,
        config_hash: String::new(),
        suspend_request_id,
    }))
}

impl SqliteStore {
    /// 在指定路径创建 SQLite 数据库并初始化表结构。
    ///
    /// 损坏 fail-closed：打开/初始化失败且错误为 SQLite 损坏类（malformed / not a
    /// database / corrupt / file is encrypted，如进程异常退出或磁盘故障留下的坏库）时，
    /// 先把损坏文件（含 -wal/-shm 伴生文件）备份为 `<path>.corrupt-<ts>` 保留现场，
    /// 然后返回明确错误中止启动——库内是 runs/traces/messages 等审计型账本，默认
    /// 静默清零重建属高危操作。环境变量 `AGENTOS_DB_AUTO_REBUILD=1` 显式选择自动
    /// 重建：备份后重建空库继续启动（原数据只在 .corrupt-* 备份中）。
    /// 其他错误（权限、IO 等）原样传播，不做静默降级。
    pub fn open(path: &str) -> Result<Self, StorageError> {
        match Self::open_inner(path) {
            Ok(store) => Ok(store),
            Err(e) if is_corruption_error(&e) => {
                let backup_prefix = backup_corrupt_files(path);
                if std::env::var("AGENTOS_DB_AUTO_REBUILD").ok().as_deref() != Some("1") {
                    return Err(StorageError::Database(format!(
                        "SQLite 数据库损坏，已备份现场并中止启动（默认 fail-closed，不自动重建空库——\
                         审计账本静默清零属高危）。损坏文件备份于 {backup_prefix}*.corrupt-*。\
                         恢复指引：离线排查该备份并恢复数据；确认可弃数据后设 \
                         AGENTOS_DB_AUTO_REBUILD=1 重启，将自动重建空库继续。库路径：{path}。\
                         原始错误：{e}"
                    )));
                }
                warn!(
                    path = %path,
                    error = %e,
                    "SQLite 数据库损坏，AGENTOS_DB_AUTO_REBUILD=1：自动备份并重建新库（原数据保留在 .corrupt-* 备份中）"
                );
                Self::open_inner(path)
            }
            Err(e) => Err(e),
        }
    }

    fn open_inner(path: &str) -> Result<Self, StorageError> {
        let conn = Connection::open(path)?;
        Self::init(&conn)?;
        let read_pool = Self::build_read_pool(path)?;
        Ok(Self {
            conn: Arc::new(Mutex::new(conn)),
            read_pool: Arc::new(read_pool),
            pool: Arc::new(DedicatedDbPool::spawn()?),
            declared_volatile_keys: Arc::new(parking_lot::RwLock::new(Default::default())),
        })
    }

    /// 创建内存数据库（用于测试）。
    ///
    /// 命名共享缓存内存库：读池连接须经同一 URI 挂到**同一**内存库——
    /// `open_in_memory()` 的连接级私有内存库对读连接不可见（各开各的空库，
    /// 读面查无表）。名字每次 uuid 新造，跨 store 实例互不串库；写连接常开
    /// 即保活，读连接关闭重开仍挂同一库。
    pub fn open_memory() -> Result<Self, StorageError> {
        let mem_uri = format!(
            "file:agentos_mem_{}?mode=memory&cache=shared",
            uuid::Uuid::new_v4().simple()
        );
        let conn = Connection::open_with_flags(&mem_uri, rusqlite::OpenFlags::default())?;
        Self::init(&conn)?;
        let read_pool = Self::build_read_pool(&mem_uri)?;
        Ok(Self {
            conn: Arc::new(Mutex::new(conn)),
            read_pool: Arc::new(read_pool),
            pool: Arc::new(DedicatedDbPool::spawn()?),
            declared_volatile_keys: Arc::new(parking_lot::RwLock::new(Default::default())),
        })
    }

    /// 构建读连接池：连接惰性按需建（`min_idle(0)`）、归还即复用；manager
    /// init 与写连接同规设 busy_timeout（WAL 写事务持锁窗口读连接忙等而非
    /// 立即 SQLITE_BUSY）。journal_mode 是库级持久 PRAGMA、写连接 init 已设，
    /// 对读连接无意义不重设。
    fn build_read_pool(path: &str) -> Result<r2d2::Pool<SqliteConnectionManager>, StorageError> {
        let manager = SqliteConnectionManager::file(path).with_init(|conn| {
            conn.busy_timeout(Duration::from_millis(SQLITE_BUSY_TIMEOUT_MS as u64))
        });
        r2d2::Pool::builder()
            .max_size(resolve_read_pool_size())
            .min_idle(Some(0))
            .connection_timeout(Duration::from_secs(READ_POOL_CHECKOUT_TIMEOUT_SECS))
            .build(manager)
            .map_err(|e| StorageError::Database(format!("read pool init failed: {e}")))
    }

    fn init(conn: &Connection) -> Result<(), StorageError> {
        conn.execute_batch("PRAGMA journal_mode=WAL;")?;
        // busy_timeout（防护性配置，见 SQLITE_BUSY_TIMEOUT_MS）：默认 0 = 遇锁
        // 立即 SQLITE_BUSY。写连接创建收敛于本函数（open/open_memory 共用）；
        // 读池连接由 build_read_pool 的 manager init 设同值。
        conn.execute_batch(&format!("PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS};"))?;
        // H9 迁移链：user_version 是版本权威。高于本内核认知 = 新版本内核写出，
        // 继续写会静默破坏不认识的 schema——显式拒绝（fail-closed，不猜）。
        let current_version: i64 = conn.query_row("PRAGMA user_version", [], |r| r.get(0))?;
        // 投影表退役（不留两套真值）：执行记录/会话消耗账本
        // 由 messages 真值派生读路径替代（调试中心执行记录/LLM 请求页），记忆面归
        // hindsight 自持存储；dynamic_tools 同样退役——动态注册的工具是 state 域
        // 数据不落内核（跨重启由插件自持 state/config 重建）。
        // 四表零生产者；必须在 DDL 之前处置——存量残留表结构与现行 DDL 的
        // CREATE INDEX 不兼容会直接炸 init。处置带保全：有行改名 `_retired_<ts>`
        // 留档（error 留痕，人工清理），空表 DROP。
        for retired in [
            "execution_records",
            "pipeline_run_summaries",
            "memory",
            "dynamic_tools",
        ] {
            retire_table_preserve_rows(conn, retired)?;
        }
        // 旧 traces 补 tenant_id（在 ADR 换轨迁移前——重建读旧表依赖该列存在）
        migrate_add_tenant_id(conn)?;
        // ADR 2026-09-18：state 标量化 + traces 换轨 pipeline op 流 + runs/branches
        // 退役（簿记收割进 state）。必须在 DDL 之前——重建后的新表形状下 DDL 幂等跳过。
        migrate_retire_runs_branches(conn)?;
        conn.execute_batch(&ddl_sql())?;
        migrate_drop_legacy_message_slots(conn)?;
        // 零兼容：0.2 消息真值 = message_slots ⨝ blobs（见文件头注释），旧 messages
        // 投影表已退役。存量库残留的该表按保全策略处置（有行改名 `_retired_<ts>`
        // 留档、空表 DROP），保证 db_admin 表清单与后端实际读写一一对应。
        retire_table_preserve_rows(conn, "messages")?;
        migrate_add_users_must_change_password(conn)?;
        migrate_add_pending_pipeline_config_id(conn)?;
        if current_version > SCHEMA_VERSION {
            return Err(StorageError::Database(format!(
                "数据库 schema 版本 {current_version} 高于本内核支持的 {SCHEMA_VERSION}（由更新版本的内核写出）——拒绝打开以防止静默破坏；请升级内核或迁移数据"
            )));
        }
        for (name, migrate) in MIGRATIONS.iter().skip(current_version.max(0) as usize) {
            migrate(conn)?;
            info!("SQLite schema migrated: {}", name);
        }
        conn.execute_batch(&format!("PRAGMA user_version = {SCHEMA_VERSION};"))?;
        query_planner::init_statistics(conn);
        info!("SQLite four-table store initialized (schema v{SCHEMA_VERSION})");
        Ok(())
    }

    // ── 运行簿记（runs 表退役后 = pipeline_state 运行键，ADR 2026-09-18）──────

    /// 运行开始簿记：写 state 运行键（run_id / run_status='running' /
    /// run_started_at / run_stop_reason=未署名空串），单事务批量 upsert。
    /// `config_hash` 形参已退役（ADR 2026-11-02-state-key-governance：零决策
    /// 读点，纯 RunRecord 外形兼容；trait 签名清理另刀），实现不再落库。
    ///
    /// 单写者契约（刀5）：`started_at` 由引擎 run_init 显式传入（state 运行键
    /// 的唯一值 origin），本方法只持久化同一字符串——在此自产 `Utc::now()` 会
    /// 造成双写值差（毫秒级），插件层字符串相等 renewal 判定每轮误判新 run。
    ///
    /// 上一轮逐 run 簿记同事务清键（新 run 起步即陈旧）：
    /// - `run_ended_at` / `suspended_reason` / `suspend_request_id`（上一轮
    ///   的审批挂起凭据，残留会让 resume_pipeline 把停泊挂起误判为审批挂起
    ///   在飞）真删：行缺席即「未发生」，不写墓碑（空串/null 会被读成在位）。
    /// - `run_stop_reason` 落空串而非真删（「未署名」的既有编码）：存量
    ///   checkpoint 副本会在冷读合并顶替缺席表行，让陈旧署名复活。
    pub fn record_run_start(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        run_id: &str,
        _config_hash: &str,
        started_at: &str,
    ) -> Result<(), StorageError> {
        let mut fields = serde_json::Map::new();
        fields.insert("run_id".into(), serde_json::json!(run_id));
        fields.insert("run_status".into(), serde_json::json!("running"));
        fields.insert("run_started_at".into(), serde_json::json!(started_at));
        fields.insert("run_stop_reason".into(), serde_json::json!(""));
        self.with_tx(|tx| {
            Self::upsert_state_fields_tx(
                tx,
                pipeline_id,
                tenant_id,
                &fields,
                &["run_ended_at", "suspended_reason", "suspend_request_id"],
            )
        })
    }

    /// 消费管道级待取消标记（首 token 前取消收口）：`pending_cancel=true` →
    /// 清为 false 并返回 true；无标记/已清除返回 false。test-and-clear 单连接
    /// 顺序执行（引擎 run 起手单点调用，同管道经执行链串行无并发竞争面）。
    pub fn consume_pending_cancel(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
    ) -> Result<bool, StorageError> {
        let conn = self.conn.lock();
        let pending: Option<String> = conn
            .query_row(
                "SELECT value FROM pipeline_state \
                 WHERE pipeline_id=?1 AND field_key='pending_cancel' AND tenant_id=?2",
                rusqlite::params![pipeline_id, tenant_id],
                |row| row.get(0),
            )
            .optional()?;
        if pending.as_deref() != Some("true") {
            return Ok(false);
        }
        let now = chrono::Utc::now().to_rfc3339();
        conn.execute(
            "UPDATE pipeline_state SET value='false', updated_at=?3 \
             WHERE pipeline_id=?1 AND field_key='pending_cancel' AND tenant_id=?2",
            rusqlite::params![pipeline_id, tenant_id, now],
        )?;
        Ok(true)
    }

    /// G8 优雅重启排空：把所有 `running` 的管道运行投影翻为 `suspended`（不设
    /// run_ended_at——运行未结束只是挂起，重启后 resume 续跑）。返回受影响行数。
    /// 与 reap_orphan_runs（崩溃清扫→failed）语义不同：这是**主动排空**，
    /// 处于可恢复状态。
    ///
    /// `reason` = 触发源区分的挂起归因（自愈/G8 手动重启/watcher cdylib
    /// 三源各传不同字串），同批落 run 域键 `suspended_reason`（P-23 片1：
    /// 此前只进 tracing 日志，exit 75 后与 DB 行无关联面）。非排空挂起
    /// （DSL 等待/审批挂起）不走此路、不写该键——键在位即「本次挂起因
    /// drain 排空」。空串语义 = 未署名（run_stop_reason「未署名轮落空串
    /// 防跨 run 残留」先例同款），恢复清键前若再排空以空串覆盖旧值。
    pub fn suspend_running_runs(&self, reason: &str) -> Result<u64, StorageError> {
        let conn = self.conn.lock();
        let now = chrono::Utc::now().to_rfc3339();
        // 先收集被排空管道坐标（UPDATE 前抓，翻转后不再 running）
        let victims: Vec<(String, String)> = {
            let mut stmt = conn.prepare(
                "SELECT pipeline_id, tenant_id FROM pipeline_state \
                 WHERE field_key = 'run_status' AND value = 'running'",
            )?;
            let rows = stmt.query_map([], |row| {
                Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
            })?;
            rows.collect::<Result<Vec<_>, _>>()?
        };
        let rows = conn.execute(
            "UPDATE pipeline_state SET value = 'suspended', updated_at = ?1 \
             WHERE field_key = 'run_status' AND value = 'running'",
            rusqlite::params![now],
        )?;
        // 挂起归因同批落键（run_status 翻转与归因写入同一持锁段，读面
        // 不会看到「已挂起无归因」窗口；upsert 形态同 upsert_state_fields_tx，
        // DO UPDATE 连 value_kind 一起更新——前次恢复清键留下的 null 行
        // 要翻回 str 标量）
        for (pipeline_id, tenant_id) in &victims {
            conn.execute(
                "INSERT INTO pipeline_state (pipeline_id, field_key, value, value_kind, tenant_id, updated_at) \
                 VALUES (?1, 'suspended_reason', ?2, 'str', ?3, ?4) \
                 ON CONFLICT(pipeline_id, field_key, tenant_id) DO UPDATE SET value=?2, value_kind='str', updated_at=?4",
                rusqlite::params![pipeline_id, reason, tenant_id, now],
            )?;
        }
        Ok(rows as u64)
    }

    /// 启动时清扫孤儿运行（B2）：进程上次崩溃留下的 `run_status='running'` 投影
    /// 标记为 `failed` 并补 `run_ended_at`，让历史/会话状态不悬空。
    /// 全租户清扫：注册用户一用户一租户，按租户过滤会让非 default 租户的
    /// 孤儿运行永远卡 running——清扫是崩溃家政，不属于任何租户的数据边界。
    ///
    /// 同批清扫崩溃残留的 `pending_cancel=true`（ADR 2026-11-02-state-key-
    /// governance）：落标与 run 起手消费之间的崩溃窗口会让标记跨重启存活，
    /// 不清则重启后第一条消息被零执行误杀。只删 `value='true'` 残留，
    /// `'false'`（链收尾正常清除后的形态）不触碰。
    ///
    /// state 唯一真值下这就是全部实现：引导期还残留 running = 收束投影没跑过，
    /// 一律 failed（真终态在收尾时已由引擎折算落库，不会被这里触碰）。
    ///
    /// 返回被清扫管道的 pipeline_id 列表（调用方落失败原因日志——装机
    /// 2026-10-10 B74/B75/B76 三连：簿记被清扫标 failed 却无任何一处日志
    /// 说明哪个任务因何失败，排障只能靠 DB 反查）。
    pub fn reap_orphan_runs(&self) -> Result<Vec<String>, StorageError> {
        let conn = self.conn.lock();
        let now = chrono::Utc::now().to_rfc3339();
        // 先收集被清扫管道坐标（UPDATE 前抓，清扫后不再 running）
        let victims: Vec<(String, String)> = {
            let mut stmt = conn.prepare(
                "SELECT pipeline_id, tenant_id FROM pipeline_state \
                 WHERE field_key = 'run_status' AND value = 'running'",
            )?;
            let rows = stmt.query_map([], |row| {
                Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
            })?;
            rows.collect::<Result<Vec<_>, _>>()?
        };
        conn.execute(
            "UPDATE pipeline_state SET value = 'failed', updated_at = ?1 \
             WHERE field_key = 'run_status' AND value = 'running'",
            rusqlite::params![now],
        )?;
        for (pipeline_id, tenant_id) in &victims {
            conn.execute(
                "INSERT INTO pipeline_state (pipeline_id, field_key, value, value_kind, tenant_id, updated_at) \
                 VALUES (?1, 'run_ended_at', ?2, 'str', ?3, ?2) \
                 ON CONFLICT(pipeline_id, field_key, tenant_id) DO UPDATE SET value = ?2, updated_at = ?2",
                rusqlite::params![pipeline_id, now, tenant_id],
            )?;
            // 崩溃署名（ADR 2026-11-12-crash-swept-running-tasks-auto-relaunch）：
            // 受害行补 run_stop_reason=crash_swept——任务插件 boot 自动恢复凭此
            // 区分「内核重启打断的 running」与「重启前就真失败」（后者自带真实
            // 归因且不在受害清单，永不被本署名覆盖）。run 收尾 terminal_run_fields
            // 每轮终态覆写该键，续跑轮收尾时署名自然消解，无跨 run 残留。
            conn.execute(
                "INSERT INTO pipeline_state (pipeline_id, field_key, value, value_kind, tenant_id, updated_at) \
                 VALUES (?1, 'run_stop_reason', 'crash_swept', 'str', ?2, ?3) \
                 ON CONFLICT(pipeline_id, field_key, tenant_id) DO UPDATE SET value = 'crash_swept', updated_at = ?3",
                rusqlite::params![pipeline_id, tenant_id, now],
            )?;
        }
        // 崩溃残留待取消标记清扫（全租户，同崩溃家政语义）
        conn.execute(
            "DELETE FROM pipeline_state \
             WHERE field_key = 'pending_cancel' AND value = 'true'",
            [],
        )?;
        Ok(victims
            .into_iter()
            .map(|(pipeline_id, _)| pipeline_id)
            .collect())
    }

    /// 按 `suspend_request_id` 查找挂起运行的投影。
    ///
    /// 用于 `dispatch_interaction_response` 根据 request_id 定位被挂起的管道。
    /// 返回合成的 [`RunRecord`]（携带 pipeline_id 供调用方做簿记回写）。
    pub fn find_suspended_run_by_request_id(
        &self,
        request_id: &str,
    ) -> Result<Option<RunRecord>, StorageError> {
        let conn = self.read_conn()?;
        let hit: Option<(String, String)> = conn
            .query_row(
                "SELECT pipeline_id, tenant_id FROM pipeline_state \
                 WHERE field_key = 'suspend_request_id' AND value = ?1 LIMIT 1",
                [request_id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?;
        let Some((pipeline_id, tenant_id)) = hit else {
            return Ok(None);
        };
        let proj = load_run_projection(&conn, &pipeline_id, &tenant_id)?;
        Ok(proj.map(|p| p.into_run_record(&tenant_id)))
    }

    /// 管道运行快照列表（统一管道管理查询，`GET /api/v1/pipelines/runs`）。
    ///
    /// runs 表退役后由 pipeline_state 运行簿记键聚合合成（每执行过的管道恰一条
    /// 当前运行投影），pipeline → 会话映射经 pipeline_sessions。按 started_at
    /// 倒序；`status` 传 None 返回全部状态；limit 由调用方给。
    /// `title` = 统一管道标题键（state.title，启用方出生写入/会话域刷新——
    /// ADR 2026-10-27-pipeline-title-field），无键不出，无回退腿。
    pub fn list_pipelines_inner(
        &self,
        tenant_id: &str,
        status: Option<&str>,
        limit: u32,
    ) -> Result<Vec<PipelineRunInfo>, StorageError> {
        let conn = self.read_conn()?;
        let mut stmt = conn.prepare(
            "SELECT st.pipeline_id, \
                    MAX(CASE WHEN st.field_key='run_id' THEN st.value END), \
                    MAX(CASE WHEN st.field_key='run_status' THEN st.value END), \
                    MAX(CASE WHEN st.field_key='run_started_at' THEN st.value END), \
                    MAX(CASE WHEN st.field_key='run_ended_at' THEN st.value END), \
                    MAX(CASE WHEN st.field_key='title' THEN st.value END), \
                    MAX(psx.thread_id) \
             FROM pipeline_state st \
             LEFT JOIN pipeline_sessions psx \
                    ON psx.pipeline_id = st.pipeline_id AND psx.tenant_id = st.tenant_id \
             WHERE st.tenant_id = ?1 AND st.field_key IN \
                   ('run_id','run_status','run_started_at','run_ended_at','title') \
             GROUP BY st.pipeline_id \
             HAVING MAX(CASE WHEN st.field_key='run_status' THEN st.value END) IS NOT NULL \
                AND (?2 IS NULL OR MAX(CASE WHEN st.field_key='run_status' THEN st.value END) = ?2) \
             ORDER BY MAX(CASE WHEN st.field_key='run_started_at' THEN st.value END) DESC \
             LIMIT ?3",
        )?;
        // run_id / run_started_at / title 聚合列可空（HAVING 只保 run_status
        // 非空：挂起/停止对未走 record_run_start 的管道单键写 run_status 投影
        // 时，这几列取 NULL）——按 Option 读取，缺失为空串（契约字段 run_id 恒
        // 序列化，Option 化属契约变更；title 本就是 Option 契约）。同
        // load_run_projection 的可空读法。
        let rows = stmt.query_map(rusqlite::params![tenant_id, status, limit], |row| {
            let status_str: String = row.get(2)?;
            let run_id: Option<String> = row.get(1)?;
            Ok(PipelineRunInfo {
                run_id: run_id.unwrap_or_default(),
                status: parse_run_status(&status_str, ""),
                started_at: row.get::<_, Option<String>>(3)?.unwrap_or_default(),
                ended_at: row.get(4)?,
                pipeline_id: row.get(0).ok(),
                title: row.get(5).ok(),
                thread_id: row.get(6).ok(),
            })
        })?;
        let mut out = Vec::new();
        for row in rows {
            out.push(row?);
        }
        Ok(out)
    }

    /// 存储 BLOB 数据（内容寻址去重）。
    pub fn store_blob(&self, data: &[u8], mime_type: &str) -> Result<String, StorageError> {
        let blob_id = agentos_core::ids::compute_blob_id(data);
        let conn = self.conn.lock();
        // 先检查是否已存在（去重）
        let exists: bool = conn
            .query_row(
                "SELECT COUNT(*) > 0 FROM blobs WHERE blob_id = ?1",
                rusqlite::params![blob_id],
                |row| row.get(0),
            )
            .unwrap_or(false);
        if !exists {
            let now = chrono::Utc::now().to_rfc3339();
            conn.execute(
                "INSERT INTO blobs (blob_id, mime_type, size_bytes, data, created_at) VALUES (?1, ?2, ?3, ?4, ?5)",
                rusqlite::params![blob_id, mime_type, data.len() as i64, data, now],
            )?;
        }
        Ok(blob_id)
    }

    // ── 域10：分层持久化投影（messages 增量对齐 + 标量快照 + checkpoint）────
    // 设计：引擎 merge state_updates 时，对 messages（系统字段）走 project_messages
    // 增量对齐（索引比对，追加 O(1)）；对插件 manifest 声明的 persistent_fields 走
    // upsert_state_field（标量快照）；传送带字段不投影。checkpoint 每 N 步复制完整 state。

    /// 应用槽位 ops 到 message_slots 表（op-based 新模型单写入器）。
    ///
    /// 内核只"按插件来"：把插件对 `state["messages"]` 的改动落表，不做 diff、不生成身份。
    /// 详见 `docs/message_persistence_design.md`。**只有三个原语**：
    ///
    /// - `{"op":"set","seq":N,"msg":<obj|null>}`：统一 append / modify / delete。
    ///   - `msg` 为对象 → 写槽位 N（append=写新末槽 max+1、modify=写已存在槽；
    ///     内容变 → `message_id` 变、`seq` 不变）
    ///   - `msg` 为 null/缺省 → 清空槽位 N（delete=留 gap，后段不动）
    /// - `{"op":"insert","at":N,"msg":{...}}`：在位置 N 插入槽位，`seq>=N` 的后段顺延 +1
    ///   （后段 `message_id` 不变，仅 `seq+1`；分支段 `base_seq >= N` 同事务同步 +1）
    /// - `{"op":"freeze_segment","id":...,"base_seq":N,"base_len":M,"visible_to":...,
    ///   "preview":...,"members":[...]}`：把 members 冻结为段（域12，不改启用序列；
    ///   成员 blob 内容寻址去重，段行按 id 幂等）。
    ///
    /// `message_id = agentos_core::ids::compute_message_id(msg)`（整消息规范化 hash，与 seq 解耦）。
    pub fn apply_messages_ops_to_table(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        ops: &[serde_json::Value],
    ) -> Result<(), StorageError> {
        let conn = self.conn.lock();
        let pid = pipeline_id.to_string();
        let now = chrono::Utc::now().to_rfc3339();

        // GAP-3：整批一个显式事务——blob 与 slot 两条写入要么都提交要么都回滚。
        // 各自 autocommit 时，进程在两条语句之间被截断会留下「slot 落了、
        // blob_id NULL」的半态（e2e 消息正文丢失）。
        // 语义等价 rusqlite 事务：出错回滚整批，不残留部分写入。
        if let Err(e) = conn.execute_batch("BEGIN") {
            return Err(StorageError::Database(format!("begin tx: {e}")));
        }
        let result = self.apply_messages_ops_in_tx(&conn, tenant_id, &pid, ops, &now);
        match result {
            Ok(()) => {
                if let Err(e) = conn.execute_batch("COMMIT") {
                    let _ = conn.execute_batch("ROLLBACK");
                    return Err(StorageError::Database(format!("commit tx: {e}")));
                }
                Ok(())
            }
            Err(e) => {
                let _ = conn.execute_batch("ROLLBACK");
                Err(e)
            }
        }
    }

    /// 事务体：逐 op 写表（原逻辑抽出，调用方负责 BEGIN/COMMIT/ROLLBACK）。
    fn apply_messages_ops_in_tx(
        &self,
        conn: &Connection,
        tenant_id: &str,
        pid: &str,
        ops: &[serde_json::Value],
        now: &str,
    ) -> Result<(), StorageError> {
        // 已删除管道写屏障：删除后到达的消息 op 不再落库。
        if crate::deleted_pipelines::is_deleted(pid) {
            return Ok(());
        }
        for op in ops {
            let kind = op.get("op").and_then(|v| v.as_str()).unwrap_or("");
            match kind {
                "set" => {
                    let Some(seq) = op.get("seq").and_then(|v| v.as_u64()) else {
                        continue;
                    };
                    match op.get("msg") {
                        Some(msg) if msg.is_object() => {
                            let run_id = op.get("_run_id").and_then(|v| v.as_str());
                            // A1：op 上的内部字段 `_message_id`（内核注入的流式 message_id）
                            // 优先作 record_id；缺省回退内容指纹。
                            let preferred_id = op.get("_message_id").and_then(|v| v.as_str());
                            self.write_slot_to_table_locked(
                                conn,
                                tenant_id,
                                pid,
                                seq as i64,
                                msg,
                                preferred_id,
                                run_id,
                                now,
                            )?;
                        }
                        _ => {
                            // 清空槽位（留 gap），不动其它槽位 → 后段 seq/id 不变。
                            // 断掉的槽位引用先登记孤儿候选（与覆写路径同一记账法）。
                            let old_blob: Option<String> = conn
                                .query_row(
                                    "SELECT blob_id FROM message_slots \
                                     WHERE tenant_id=?1 AND pipeline_id=?2 AND seq=?3",
                                    rusqlite::params![tenant_id, pid, seq as i64],
                                    |row| row.get(0),
                                )
                                .optional()
                                .unwrap_or(None);
                            conn.execute(
                                "DELETE FROM message_slots WHERE tenant_id=?1 AND pipeline_id=?2 AND seq=?3",
                                rusqlite::params![tenant_id, pid, seq as i64],
                            )?;
                            Self::mark_blob_gc_candidate(conn, old_blob.as_deref())?;
                        }
                    }
                }
                "insert" => {
                    let Some(at) = op.get("at").and_then(|v| v.as_u64()) else {
                        continue;
                    };
                    let Some(msg) = op.get("msg") else {
                        continue;
                    };
                    let at = at as i64;
                    // 复合 PK 下直接 `seq=seq+1` 会瞬态碰撞（更新途中两行抢同一 PK），
                    // 用大偏移两步法避开：① 受影响行 seq+=BIG ② 再 -=(BIG-1) → 净 +1，
                    // 两步内任意时刻 PK 都不冲突。
                    const BIG: i64 = 1_000_000_000;
                    conn.execute(
                        "UPDATE message_slots SET seq = seq + ?1 \
                         WHERE tenant_id=?2 AND pipeline_id=?3 AND seq >= ?4",
                        rusqlite::params![BIG, tenant_id, pid, at],
                    )?;
                    conn.execute(
                        "UPDATE message_slots SET seq = seq - ?1 \
                         WHERE tenant_id=?2 AND pipeline_id=?3 AND seq >= ?4",
                        rusqlite::params![BIG - 1, tenant_id, pid, BIG],
                    )?;
                    // 段坐标与槽位同事务后移（消息段模型 §2.4）：分支段 base_seq ≥ at
                    // 统一 +1，跨骑段锚不动（激活按 [base_seq, base_seq+base_len) 覆写，
                    // 恢复"当时的段落"，语义自洽）。不与槽位同事务会留下「槽位已移、
                    // 段锚未移」的坐标漂移。
                    conn.execute(
                        "UPDATE message_segments SET base_seq = base_seq + ?1 \
                         WHERE tenant_id=?2 AND pipeline_id=?3 AND base_seq >= ?4",
                        rusqlite::params![BIG, tenant_id, pid, at],
                    )?;
                    conn.execute(
                        "UPDATE message_segments SET base_seq = base_seq - ?1 \
                         WHERE tenant_id=?2 AND pipeline_id=?3 AND base_seq >= ?4",
                        rusqlite::params![BIG - 1, tenant_id, pid, BIG],
                    )?;
                    self.write_slot_to_table_locked(
                        conn, tenant_id, pid, at, msg, None, None, now,
                    )?;
                }
                "freeze_segment" => {
                    // 把 members 冻结为段（不改启用序列）：每个 member ensure_blob
                    // （内容寻址与槽位 blob 天然去重），members_blob = 成员 blob_id 的
                    // JSON 数组；段行按 id 幂等（重复投递 ON CONFLICT 不重复建行）。
                    let Some(id) = op.get("id").and_then(|v| v.as_str()) else {
                        continue;
                    };
                    let Some(base_seq) = op.get("base_seq").and_then(|v| v.as_u64()) else {
                        continue;
                    };
                    let Some(members) = op.get("members").and_then(|v| v.as_array()) else {
                        continue;
                    };
                    let base_len = members.len() as i64;
                    // op 携带的 base_len 必须与成员数一致（段行描述自身成员列表，
                    // 不一致 = 畸形 op，按缺参同款跳过）
                    if let Some(declared) = op.get("base_len").and_then(|v| v.as_u64()) {
                        if declared != base_len as u64 {
                            continue;
                        }
                    }
                    let mut member_blob_ids: Vec<String> = Vec::with_capacity(members.len());
                    for member in members {
                        let member_json = serde_json::to_string(member)
                            .expect("serde_json Value serialization is infallible");
                        let (blob_id, _) = self.ensure_blob_locked(conn, &member_json)?;
                        member_blob_ids.push(blob_id.unwrap_or_default());
                    }
                    let members_json = serde_json::to_string(&member_blob_ids)
                        .expect("serde_json Value serialization is infallible");
                    let (members_blob_id, _) = self.ensure_blob_locked(conn, &members_json)?;
                    let members_blob_id = members_blob_id.unwrap_or_default();
                    let visible_to = op.get("visible_to").and_then(|v| v.as_str()).unwrap_or("");
                    let preview = op.get("preview").and_then(|v| v.as_str());
                    conn.execute(
                        "INSERT INTO message_segments \
                           (id, tenant_id, pipeline_id, base_seq, base_len, members_blob_id, visible_to, preview, created_at) \
                         VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9) \
                         ON CONFLICT(id) DO NOTHING",
                        rusqlite::params![
                            id,
                            tenant_id,
                            pid,
                            base_seq as i64,
                            base_len,
                            members_blob_id,
                            visible_to,
                            preview,
                            now
                        ],
                    )?;
                    // 段引用面重新持有这些 blob：清候选，避免清扫按旧快照误删。
                    Self::clear_blob_gc_candidate(conn, Some(members_blob_id.as_str()))?;
                    for member_blob_id in &member_blob_ids {
                        Self::clear_blob_gc_candidate(conn, Some(member_blob_id.as_str()))?;
                    }
                }
                _ => {
                    // 未知 op 忽略（前向兼容）。
                }
            }
        }
        Ok(())
    }

    /// 把单条消息写到指定槽位（`INSERT … ON CONFLICT(pipeline_id,seq) DO UPDATE`）。
    /// 供 `apply_messages_ops_to_table` 的 `set`/`insert` 复用。调用方须已持有 `conn` 锁。
    ///
    /// 纯索引行（任务 7）：整条消息序列化成一个 blob（内容寻址去重），行上只存
    /// (seq, message_id, blob_id)——零内容列。读路径 join blobs 读时重建。
    // 技术债（同 ROADMAP 已知技术债表 PLR091x 治理方式）：8 参内部函数，
    // 拆分参数结构体的改造留待 engine 收尾时统一做。
    #[allow(clippy::too_many_arguments)]
    fn write_slot_to_table_locked(
        &self,
        conn: &Connection,
        tenant_id: &str,
        pid: &str,
        seq: i64,
        msg: &serde_json::Value,
        preferred_id: Option<&str>,
        run_id: Option<&str>,
        now: &str,
    ) -> Result<(), StorageError> {
        // 整条消息（含 role/content/tool_calls/reasoning_content/tool_result envelope）
        // 序列化进 blob——消息是不可变值，全文唯一存储在 blobs。
        // v2 编码钩子（FP-TOOLRES-V2）：role=tool 且带 tool_result 信封且 content
        // 可确定性重导出 → blob 置哨兵去 content 本体（读侧回填）；否则原样
        // （fail-safe）。message_id 仍按下方编码前 v1 原文计算，哨兵不参与身份。
        let blob_msg = toolres_v2::encode_slot_message(msg);
        let msg_json =
            serde_json::to_string(&blob_msg).expect("serde_json Value serialization is infallible");
        let (blob_id, _) = self.ensure_blob_locked(conn, &msg_json)?;
        // 覆盖写：旧 blob 的引用在这一刻断掉（进孤儿候选），新 blob 重新被引用
        // （出候选）——同槽位改写/压缩重排都会走到这里。
        let old_blob_id: Option<String> = conn
            .query_row(
                "SELECT blob_id FROM message_slots \
                 WHERE tenant_id=?1 AND pipeline_id=?2 AND seq=?3",
                rusqlite::params![tenant_id, pid, seq],
                |row| row.get::<_, Option<String>>(0),
            )
            .optional()?
            .flatten();
        // A1：内核注入的流式 message_id 优先（流式占位与 DB record_id 对齐），
        // 缺省回退内容指纹。preferred_id 只影响 record_id，blob 全文不含它。
        let message_id = preferred_id
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string())
            .unwrap_or_else(|| agentos_core::ids::compute_message_id(msg));
        conn.execute(
            "INSERT INTO message_slots
               (tenant_id, pipeline_id, seq, message_id, blob_id, run_id, created_at)
             VALUES (?1,?2,?3,?4,?5,?6,?7)
             ON CONFLICT(tenant_id, pipeline_id, seq) DO UPDATE SET
               message_id=excluded.message_id, blob_id=excluded.blob_id,
               run_id=excluded.run_id, created_at=excluded.created_at",
            rusqlite::params![tenant_id, pid, seq, message_id, blob_id, run_id, now,],
        )?;
        if old_blob_id.as_deref() != blob_id.as_deref() {
            Self::mark_blob_gc_candidate(conn, old_blob_id.as_deref())?;
        }
        Self::clear_blob_gc_candidate(conn, blob_id.as_deref())?;
        Ok(())
    }

    /// run 起手 sweep 前代流式占位行（ADR 2026-11-06-round-entry-slot-placeholder
    /// 决策6，固有同步实现；trait async 包装见下方 impl StorageBackend）。
    ///
    /// 单事务内扫描 blob `status=streaming` 且 `run_id ≠ current_run_id` 的槽位行，
    /// 逐条收口：三空（文本/思考/保留 tool_calls 全空，与 llm_core 三路判据同
    /// 词汇，2026-11-04 契约）删行；有内容改写 blob `status=interrupted`（内容
    /// 保全——blob 只换 status 键，其余字段逐字节保留，record_id/run_id 不动）。
    pub fn sweep_stale_streaming_slots(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        current_run_id: &str,
    ) -> Result<StreamingSlotSweep, StorageError> {
        let conn = self.conn.lock();
        if let Err(e) = conn.execute_batch("BEGIN") {
            return Err(StorageError::Database(format!("begin tx: {e}")));
        }
        let result =
            self.sweep_stale_streaming_in_tx(&conn, tenant_id, pipeline_id, current_run_id);
        match result {
            Ok(summary) => {
                if let Err(e) = conn.execute_batch("COMMIT") {
                    let _ = conn.execute_batch("ROLLBACK");
                    return Err(StorageError::Database(format!("commit tx: {e}")));
                }
                Ok(summary)
            }
            Err(e) => {
                let _ = conn.execute_batch("ROLLBACK");
                Err(e)
            }
        }
    }

    fn sweep_stale_streaming_in_tx(
        &self,
        conn: &Connection,
        tenant_id: &str,
        pipeline_id: &str,
        current_run_id: &str,
    ) -> Result<StreamingSlotSweep, StorageError> {
        let mut summary = StreamingSlotSweep::default();
        // blob 是 BLOB 存储（ensure_blob_locked 以 bytes 绑定），json_extract
        // 前先 CAST 成 TEXT。run_id 三值逻辑：NULL（无归属）≠ 当前 run，一并
        // 收口。
        let mut stmt = conn.prepare(
            "SELECT s.seq, s.blob_id, b.data \
             FROM message_slots s JOIN blobs b ON s.blob_id = b.blob_id \
             WHERE s.pipeline_id = ?1 AND s.tenant_id = ?2 \
               AND json_extract(CAST(b.data AS TEXT), '$.status') = 'streaming' \
               AND (s.run_id IS NULL OR s.run_id <> ?3)",
        )?;
        let rows = stmt.query_map(
            rusqlite::params![pipeline_id, tenant_id, current_run_id],
            |row| {
                Ok((
                    row.get::<_, i64>(0)?,
                    row.get::<_, Option<String>>(1)?,
                    row.get::<_, Vec<u8>>(2)?,
                ))
            },
        )?;
        let mut stale: Vec<(i64, Option<String>, Vec<u8>)> = Vec::new();
        for row in rows {
            stale.push(row?);
        }
        drop(stmt);
        for (seq, old_blob_id, data) in stale {
            let blob_str = String::from_utf8(data)
                .map_err(|e| StorageError::Database(format!("占位 blob 非 UTF-8: {e}")))?;
            let mut msg: serde_json::Value = serde_json::from_str(&blob_str)
                .map_err(|e| StorageError::Database(format!("占位 blob 非 JSON: {e}")))?;
            if slot_blob_is_empty(&msg) {
                conn.execute(
                    "DELETE FROM message_slots \
                     WHERE tenant_id=?1 AND pipeline_id=?2 AND seq=?3",
                    rusqlite::params![tenant_id, pipeline_id, seq],
                )?;
                Self::mark_blob_gc_candidate(conn, old_blob_id.as_deref())?;
                summary.deleted_empty += 1;
            } else {
                // 有内容：改写 status=interrupted（blob 其余字段逐字节保留，
                // record_id/run_id 不动——崩溃残留的半截产出按消息出口权留账）。
                if let Some(obj) = msg.as_object_mut() {
                    obj.insert("status".into(), serde_json::json!("interrupted"));
                }
                let new_json = serde_json::to_string(&msg)
                    .expect("serde_json Value serialization is infallible");
                let (new_blob_id, _) = self.ensure_blob_locked(conn, &new_json)?;
                let new_blob_id = new_blob_id.ok_or_else(|| {
                    StorageError::Database("占位 blob 改写产出空内容".to_string())
                })?;
                conn.execute(
                    "UPDATE message_slots SET blob_id=?1 \
                     WHERE tenant_id=?2 AND pipeline_id=?3 AND seq=?4",
                    rusqlite::params![new_blob_id, tenant_id, pipeline_id, seq],
                )?;
                if old_blob_id.as_deref() != Some(new_blob_id.as_str()) {
                    Self::mark_blob_gc_candidate(conn, old_blob_id.as_deref())?;
                }
                Self::clear_blob_gc_candidate(conn, Some(new_blob_id.as_str()))?;
                summary.marked_interrupted += 1;
            }
        }
        Ok(summary)
    }

    /// 删除流式占位行（决策4 收口删行）：seq + record_id 双条件命中才删——
    /// 同槽位已被真实消息覆写（record_id 不再是占位 `a_` id）时不命中返回
    /// false，防误删真消息。
    pub fn delete_streaming_placeholder(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        seq: i64,
        message_id: &str,
    ) -> Result<bool, StorageError> {
        let conn = self.conn.lock();
        let old_blob_id: Option<String> = conn
            .query_row(
                "SELECT blob_id FROM message_slots \
                 WHERE tenant_id=?1 AND pipeline_id=?2 AND seq=?3 AND message_id=?4",
                rusqlite::params![tenant_id, pipeline_id, seq, message_id],
                |row| row.get::<_, Option<String>>(0),
            )
            .optional()?
            .flatten();
        let affected = conn.execute(
            "DELETE FROM message_slots \
             WHERE tenant_id=?1 AND pipeline_id=?2 AND seq=?3 AND message_id=?4",
            rusqlite::params![tenant_id, pipeline_id, seq, message_id],
        )?;
        if affected > 0 {
            Self::mark_blob_gc_candidate(&conn, old_blob_id.as_deref())?;
        }
        Ok(affected > 0)
    }

    /// 读 `message_slots` 表（支持 before/after_sequence 游标与 limit，升序返回）。
    ///
    /// 窗口锚定方向（ADR 2026-08-23 消息窗口分页语义）：
    /// - `after_sequence` 锚定：游标之后**前** limit 条（ASC+LIMIT，断线补漏）；
    /// - 无 after 游标（首屏 / before 游标翻页）：limit 取**最新** limit 条
    ///   （尾锚定窗口：SQL DESC+LIMIT 取回后反转为 ASC）。
    ///   恒 ASC+LIMIT 会让首屏拿到最老 N 条，会话超 N 条时刷新回滚到
    ///   早期窗口，其后消息全部"消失"；before 翻页则跳空中间段留永久空洞。
    ///   纯索引行 join blobs **读时重建** `MessageRecord`（role/preview/tool_calls 等
    ///   全部从消息 JSON 提取）——存储收敛，接口形状不变。
    pub fn get_slot_messages_by_pipeline(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        opts: MessageQueryOpts,
    ) -> Result<Vec<MessageRecord>, StorageError> {
        let conn = self.read_conn()?;
        let mut sql = String::from(
            "SELECT s.seq, s.message_id, s.blob_id, s.created_at, s.pipeline_id, s.run_id, b.data \
             FROM message_slots s LEFT JOIN blobs b ON s.blob_id = b.blob_id \
             WHERE s.pipeline_id = ?1 AND s.tenant_id = ?2",
        );
        let mut idx = 3;
        if opts.before_sequence.is_some() {
            sql.push_str(&format!(" AND s.seq < ?{idx}"));
            idx += 1;
        }
        if opts.after_sequence.is_some() {
            sql.push_str(&format!(" AND s.seq > ?{idx}"));
            idx += 1;
        }
        // 尾锚定窗口：无 after 游标 + limit → DESC 取最新 N 条（结果统一反转为 ASC）；
        // after 游标 → 头锚定（游标之后前 N 条，ASC+LIMIT 即正确）。
        // 确定性第二排序键与锚定方向一致（DESC 时同样 DESC，反转后仍为 ASC 稳定序）。
        let tail_anchored = opts.after_sequence.is_none() && opts.limit.is_some();
        sql.push_str(if tail_anchored {
            " ORDER BY s.seq DESC, s.created_at DESC, s.message_id DESC"
        } else {
            " ORDER BY s.seq ASC, s.created_at ASC, s.message_id ASC"
        });
        if opts.limit.is_some() {
            sql.push_str(&format!(" LIMIT ?{idx}"));
        }

        let mut stmt = conn.prepare(&sql)?;
        let mut params: Vec<Box<dyn rusqlite::ToSql>> = vec![
            Box::new(pipeline_id.to_string()),
            Box::new(tenant_id.to_string()),
        ];
        if let Some(before) = opts.before_sequence {
            params.push(Box::new(before as i64));
        }
        if let Some(after) = opts.after_sequence {
            params.push(Box::new(after as i64));
        }
        if let Some(limit) = opts.limit {
            params.push(Box::new(limit as i64));
        }
        let param_refs: Vec<&dyn rusqlite::ToSql> = params.iter().map(|p| p.as_ref()).collect();

        // blob 解析：区分合法缺失（blob_id NULL）与损坏（有 blob_id 但读不出/解析失败）。
        // 损坏行仍降级为空对象（行为不变），计数后聚合 warn 一次——热路径逐条刷屏。
        let mut corrupted: usize = 0;
        let mut first_corrupt: Option<(i64, String, String)> = None; // (seq, message_id, 原因)
        let msgs = stmt
            .query_map(param_refs.as_slice(), |row| {
                let seq: i64 = row.get(0)?;
                let message_id: Option<String> = row.get(1)?;
                let blob_id: Option<String> = row.get(2)?;
                let blob_data: Option<Vec<u8>> = row.get(6)?;
                let (msg, reason) = decode_slot_message(blob_id.as_deref(), blob_data.as_deref());
                if let Some(reason) = reason {
                    corrupted += 1;
                    if first_corrupt.is_none() {
                        first_corrupt = Some((seq, message_id.clone().unwrap_or_default(), reason));
                    }
                }
                Ok(slot_row_to_record(
                    &msg,
                    seq,
                    message_id.unwrap_or_default(),
                    blob_id,
                    row.get(3)?,
                    row.get(4)?,
                    row.get(5)?,
                ))
            })?
            .collect::<Result<Vec<_>, _>>()?;
        if corrupted > 0 {
            if let Some((seq, message_id, reason)) = first_corrupt {
                warn!(
                    pipeline_id = %pipeline_id,
                    tenant_id = %tenant_id,
                    count = corrupted,
                    first_seq = seq,
                    message_id = %message_id,
                    reason = %reason,
                    "message_slots 的消息 blob 损坏，受影响消息降级为空对象"
                );
            }
        }
        // 尾锚定窗口取回后反转为 ASC（对外顺序契约不变）。
        let mut msgs = msgs;
        if tail_anchored {
            msgs.reverse();
        }
        Ok(msgs)
    }

    /// 冷启动历史读路径：join blobs 重建**完整消息对象数组**（含 seq），零回放。
    ///
    /// server 冷路径直读本表拿到 `state["messages"]` 工作集——消息队列的持久真值
    /// 就是 message_slots（实时投影），不依赖 checkpoint/traces 回放。
    /// 返回元素 = 消息 JSON 原样（含 tool_calls/tool_result envelope 等全部字段）+ `seq`。
    pub fn load_message_history(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
    ) -> Result<Vec<serde_json::Value>, StorageError> {
        let conn = self.read_conn()?;
        let mut stmt = conn.prepare(
            "SELECT s.seq, s.message_id, s.run_id, s.blob_id, b.data FROM message_slots s \
             LEFT JOIN blobs b ON s.blob_id = b.blob_id \
             WHERE s.pipeline_id = ?1 AND s.tenant_id = ?2 \
             ORDER BY s.seq ASC",
        )?;
        // 与 get_slot_messages_by_pipeline 同款：合法缺失与损坏分开，损坏聚合 warn。
        let mut corrupted: usize = 0;
        let mut first_corrupt: Option<(i64, String, String)> = None;
        let rows = stmt
            .query_map(rusqlite::params![pipeline_id, tenant_id], |row| {
                let seq: i64 = row.get(0)?;
                let message_id: Option<String> = row.get(1)?;
                let run_id: Option<String> = row.get(2)?;
                let blob_id: Option<String> = row.get(3)?;
                let blob_data: Option<Vec<u8>> = row.get(4)?;
                let (mut msg, reason) =
                    decode_slot_message(blob_id.as_deref(), blob_data.as_deref());
                if let Some(reason) = reason {
                    corrupted += 1;
                    if first_corrupt.is_none() {
                        first_corrupt = Some((seq, message_id.clone().unwrap_or_default(), reason));
                    }
                }
                // 槽位号塞回消息对象（内存稠密数组的元素形态：自带稳定 seq）。
                // record_id 与 run 审计锚同样随消息走：段冻结 → 激活写回必须还原
                // 这两个字段，否则写回后的槽位行丢 run_id（regenerate 审计门禁
                // 拒「目标 user 消息无有效 run_id」）且前端失去稳定消息 id。
                // 内容指纹不受影响——canonical_message 剥离这两个字段。
                if let Some(o) = msg.as_object_mut() {
                    if let Some(mid) = message_id.as_deref() {
                        o.insert("message_id".to_string(), serde_json::json!(mid));
                    }
                    if let Some(rid) = run_id.as_deref() {
                        o.insert("run_id".to_string(), serde_json::json!(rid));
                    }
                    o.insert("seq".to_string(), serde_json::json!(seq));
                }
                Ok(msg)
            })?
            .collect::<Result<Vec<_>, _>>()?;
        if corrupted > 0 {
            if let Some((seq, message_id, reason)) = first_corrupt {
                warn!(
                    pipeline_id = %pipeline_id,
                    tenant_id = %tenant_id,
                    count = corrupted,
                    first_seq = seq,
                    message_id = %message_id,
                    reason = %reason,
                    "message_slots 的消息 blob 损坏，受影响消息降级为空对象"
                );
            }
        }
        Ok(rows)
    }

    /// 列出某管道的消息段（域12，不含成员、含 preview）。
    ///
    /// 按 (base_seq, created_at) 升序——‹i/n› 代际切换的稳定展示序。
    /// 成员不解析（列表面零 blob 读放大），全文经 `get_message_segment` 按需取。
    fn list_message_segments_inner(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
    ) -> Result<Vec<SegmentRecord>, StorageError> {
        let conn = self.read_conn()?;
        let mut stmt = conn.prepare(
            "SELECT id, tenant_id, pipeline_id, base_seq, base_len, members_blob_id, \
                    visible_to, preview, created_at \
             FROM message_segments WHERE pipeline_id = ?1 AND tenant_id = ?2 \
             ORDER BY base_seq ASC, created_at ASC, id ASC",
        )?;
        let rows = stmt.query_map(rusqlite::params![pipeline_id, tenant_id], |row| {
            Ok(SegmentRecord {
                id: row.get(0)?,
                tenant_id: row.get(1)?,
                pipeline_id: row.get(2)?,
                base_seq: row.get(3)?,
                base_len: row.get(4)?,
                members_blob_id: row.get(5)?,
                visible_to: row.get(6)?,
                preview: row.get(7)?,
                created_at: row.get(8)?,
                members: None,
            })
        })?;
        let mut out = Vec::new();
        for row in rows {
            out.push(row?);
        }
        Ok(out)
    }

    /// 取单个消息段（含成员全文解析：members_blob 引用列表 → 逐成员 blob 重建）。
    ///
    /// 不存在 → None；引用列表 blob 或成员 blob 缺失/解析失败 → 显式报错
    /// （fail-closed——清扫保留段引用面，缺失即真损坏，降级会静默丢历史）。
    fn get_message_segment_inner(
        &self,
        segment_id: &str,
        tenant_id: &str,
    ) -> Result<Option<SegmentRecord>, StorageError> {
        let conn = self.read_conn()?;
        let row = conn
            .query_row(
                "SELECT id, tenant_id, pipeline_id, base_seq, base_len, members_blob_id, \
                        visible_to, preview, created_at \
                 FROM message_segments WHERE id = ?1 AND tenant_id = ?2",
                rusqlite::params![segment_id, tenant_id],
                |row| {
                    Ok(SegmentRecord {
                        id: row.get(0)?,
                        tenant_id: row.get(1)?,
                        pipeline_id: row.get(2)?,
                        base_seq: row.get(3)?,
                        base_len: row.get(4)?,
                        members_blob_id: row.get(5)?,
                        visible_to: row.get(6)?,
                        preview: row.get(7)?,
                        created_at: row.get(8)?,
                        members: None,
                    })
                },
            )
            .optional()?;
        let mut segment = match row {
            Some(s) => s,
            None => return Ok(None),
        };
        segment.members = Some(resolve_segment_members(&conn, &segment.members_blob_id)?);
        Ok(Some(segment))
    }

    /// upsert 一个 state 字段到 pipeline_state 表（覆盖最新值，O(1)）。
    ///
    /// 值域标量化：标量按类型编解码（value + value_kind）；非标量值（数组/对象）
    /// 以 value_kind='json' 过渡留存（ADR 2026-09-18：结构化声明键按域迁移批次消灭）。
    /// 大值 blob 化：超过 [`STATE_BLOB_REF_THRESHOLD_BYTES`] 的值本体入 blobs、
    /// 行存 blob_id 引用（与批量版 [`Self::upsert_state_fields_tx`] 同一编码）。
    /// 累计语义：投影层无脑覆盖；累加智能在插件里（它读 state 旧值 + 本轮）。
    /// 重建时从 pipeline_state 读出累计值喂回 state，插件自然累加，不归零。
    pub fn upsert_state_field(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        key: &str,
        value: &serde_json::Value,
    ) -> Result<(), StorageError> {
        let mut fields = serde_json::Map::new();
        fields.insert(key.to_string(), value.clone());
        self.with_tx(|tx| Self::upsert_state_fields_tx(tx, pipeline_id, tenant_id, &fields, &[]))
    }

    /// 锁内单事务执行 `write`：全成才 commit，任一失败随 tx Drop 整批回滚
    /// （[`Self::with_conn`] 的事务形态）。
    fn with_tx<F>(&self, write: F) -> Result<(), StorageError>
    where
        F: FnOnce(&rusqlite::Transaction<'_>) -> Result<(), StorageError>,
    {
        let mut conn = self.conn.lock();
        let tx = conn
            .transaction()
            .map_err(|e| StorageError::Database(format!("begin tx: {e}")))?;
        match write(&tx) {
            Ok(()) => tx
                .commit()
                .map(|_| ())
                .map_err(|e| StorageError::Database(format!("commit: {e}"))),
            Err(e) => Err(e),
        }
    }

    /// upsert 一批 state 字段到 pipeline_state 表（B6 批量事务版）。
    ///
    /// 单事务包 N 个 upsert：任一失败整体回滚（全成才 commit）——消灭
    /// 「逐键独立 autocommit，首键失败 = DB 半套，重启后旧值复活」的
    /// 部分写入面。覆盖语义与单键版一致（无脑覆盖最新值）。
    pub fn upsert_state_fields(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        fields: &serde_json::Map<String, serde_json::Value>,
    ) -> Result<(), StorageError> {
        self.with_tx(|tx| Self::upsert_state_fields_tx(tx, pipeline_id, tenant_id, fields, &[]))
    }

    /// 批量 upsert 的事务体（tx 由调用方开启并提交/回滚）。`clear_keys` =
    /// 同事务真删的键：行缺席即该键「未发生」，读面按行在位判定，不写墓碑。
    ///
    /// 大值 blob 化：序列化体积超过 [`STATE_BLOB_REF_THRESHOLD_BYTES`] 的值，
    /// 本体写入 blobs 表（同事务）、行内只存 blob_id 引用
    /// （value_kind=[`VALUE_KIND_BLOB_REF`]）。被覆盖的旧 blob 引用登记孤儿
    /// 候选、新引用清除候选（与消息 blob 同一 GC 记账法）。
    fn upsert_state_fields_tx(
        tx: &rusqlite::Transaction<'_>,
        pipeline_id: &str,
        tenant_id: &str,
        fields: &serde_json::Map<String, serde_json::Value>,
        clear_keys: &[&str],
    ) -> Result<(), StorageError> {
        // 已删除管道写屏障：删除事务提交后，在途 run 的迟到 state 回写一律
        // 丢弃（否则整份快照会把删掉的管道重新写回库，管理页现孤儿）。
        if crate::deleted_pipelines::is_deleted(pipeline_id) {
            return Ok(());
        }
        let now = chrono::Utc::now().to_rfc3339();
        for (key, value) in fields {
            let (value_text, value_kind) = Self::encode_state_value_with_blob_tx(tx, value)?;
            // 旧行 blob 引用记账：被覆盖/清除的 blob_ref 行，其 blob 若不再被
            // 本键引用（新值非 blob 或换 blob）→ 登记孤儿候选。
            let old_blob: Option<String> = tx
                .query_row(
                    "SELECT value FROM pipeline_state \
                     WHERE pipeline_id=?1 AND field_key=?2 AND tenant_id=?3 AND value_kind='blob_ref'",
                    rusqlite::params![pipeline_id, key, tenant_id],
                    |row| row.get(0),
                )
                .optional()
                .unwrap_or(None);
            tx.execute(
                "INSERT INTO pipeline_state (pipeline_id, field_key, value, value_kind, tenant_id, updated_at) \
                 VALUES (?1,?2,?3,?4,?5,?6) \
                 ON CONFLICT(pipeline_id, field_key, tenant_id) DO UPDATE SET value=?3, value_kind=?4, updated_at=?6",
                rusqlite::params![pipeline_id, key, value_text, value_kind, tenant_id, now],
            )?;
            if let Some(old) = old_blob {
                if value_kind != VALUE_KIND_BLOB_REF || old != value_text {
                    Self::mark_blob_gc_candidate(tx, Some(old.as_str()))?;
                }
            }
            if value_kind == VALUE_KIND_BLOB_REF {
                Self::clear_blob_gc_candidate(tx, Some(value_text.as_str()))?;
            }
        }
        for key in clear_keys {
            let old_blob: Option<String> = tx
                .query_row(
                    "SELECT value FROM pipeline_state \
                     WHERE pipeline_id=?1 AND field_key=?2 AND tenant_id=?3 AND value_kind='blob_ref'",
                    rusqlite::params![pipeline_id, key, tenant_id],
                    |row| row.get(0),
                )
                .optional()
                .unwrap_or(None);
            tx.execute(
                "DELETE FROM pipeline_state WHERE pipeline_id=?1 AND tenant_id=?2 AND field_key=?3",
                rusqlite::params![pipeline_id, tenant_id, key],
            )?;
            Self::mark_blob_gc_candidate(tx, old_blob.as_deref())?;
        }
        Ok(())
    }

    /// 值编码（事务内 blob 化）：小值走 [`encode_state_value`] 标量编码；
    /// 标量文本超 [`STATE_BLOB_REF_THRESHOLD_BYTES`] 的值把 JSON 全文（类型
    /// 随值保留）写入 blobs 表（同事务可见），返回 (blob_id,
    /// [`VALUE_KIND_BLOB_REF`])。
    fn encode_state_value_with_blob_tx(
        tx: &rusqlite::Transaction<'_>,
        value: &serde_json::Value,
    ) -> Result<(String, &'static str), StorageError> {
        let (text, kind) = encode_state_value(value);
        if text.len() <= STATE_BLOB_REF_THRESHOLD_BYTES {
            return Ok((text, kind));
        }
        // 存值的 JSON 序列化而非标量文本：字符串原文直存会让读回侧
        // 把它当 JSON 解析成对象/数字（类型丢失）。
        let blob_id = Self::put_blob_tx(tx, value.to_string().as_bytes(), "application/json")?;
        Ok((blob_id, VALUE_KIND_BLOB_REF))
    }

    /// 事务内写 blob（内容寻址去重：同内容复用既有行，与 [`SqliteStore::store_blob`]
    /// 同一 id 规则与去重语义）。独立于 store_blob：后者自取连接锁，不能嵌进
    /// 已开启的事务。
    fn put_blob_tx(
        tx: &rusqlite::Transaction<'_>,
        data: &[u8],
        mime_type: &str,
    ) -> Result<String, StorageError> {
        let blob_id = agentos_core::ids::compute_blob_id(data);
        let exists: bool = tx
            .query_row(
                "SELECT COUNT(*) > 0 FROM blobs WHERE blob_id = ?1",
                rusqlite::params![blob_id],
                |row| row.get(0),
            )
            .unwrap_or(false);
        if !exists {
            let now = chrono::Utc::now().to_rfc3339();
            tx.execute(
                "INSERT INTO blobs (blob_id, mime_type, size_bytes, data, created_at) VALUES (?1,?2,?3,?4,?5)",
                rusqlite::params![blob_id, mime_type, data.len() as i64, data, now],
            )?;
        }
        Ok(blob_id)
    }

    /// 批量真删 pipeline_state 行（update 的 delete_keys 落点；update 纯
    /// upsert 写 null 只留墓碑键行，键真删必须走 DELETE）。
    ///
    /// 主键 `(pipeline_id, field_key, tenant_id)` 精确删；租户隔离由 WHERE
    /// 的 tenant_id 条件保证（不触他租户同名键）。幂等：不存在的键跳过、
    /// 不报错。返回实际删除的键列表（not_found 由调用方按返回值差集推断）。
    pub fn delete_state_fields(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        keys: &[String],
    ) -> Result<Vec<String>, StorageError> {
        let conn = self.conn.lock();
        let mut deleted = Vec::with_capacity(keys.len());
        for key in keys {
            // 断掉的 blob 引用先登记孤儿候选（blob_ref 行删除时记账，与 upsert 同法）。
            let old_blob: Option<String> = conn
                .query_row(
                    "SELECT value FROM pipeline_state \
                     WHERE pipeline_id=?1 AND tenant_id=?2 AND field_key=?3 \
                       AND value_kind='blob_ref'",
                    rusqlite::params![pipeline_id, tenant_id, key],
                    |row| row.get(0),
                )
                .optional()
                .unwrap_or(None);
            let n = conn.execute(
                "DELETE FROM pipeline_state WHERE pipeline_id=?1 AND tenant_id=?2 AND field_key=?3",
                rusqlite::params![pipeline_id, tenant_id, key],
            )?;
            if n > 0 {
                Self::mark_blob_gc_candidate(&conn, old_blob.as_deref())?;
                deleted.push(key.clone());
            }
        }
        Ok(deleted)
    }

    /// 读出某 pipeline 的全部持久化字段（冷启动重建用）。标量按 value_kind 解码，
    /// 损坏值降级为原始字符串并 warn 留痕——静默丢字段会让冷启动重建悄悄缺值。
    pub fn load_pipeline_state(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
    ) -> Result<std::collections::HashMap<String, serde_json::Value>, StorageError> {
        let conn = self.read_conn()?;
        let rows = conn
            .prepare(
                "SELECT field_key, value, value_kind FROM pipeline_state \
                 WHERE pipeline_id=?1 AND tenant_id=?2",
            )?
            .query_map(rusqlite::params![pipeline_id, tenant_id], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                ))
            })?
            .collect::<Result<Vec<_>, _>>()?;
        let mut map = std::collections::HashMap::new();
        for (k, v, kind) in rows {
            let decoded = decode_state_value_with_blob(&conn, &kind, &v);
            map.insert(k, decoded);
        }
        Ok(map)
    }

    /// 按键集拉取持久化标量字段（列裁剪下推 SQL）：
    /// - 以 `.` 结尾且去尾点后非空的条目按区分大小写的尾点前缀匹配；
    /// - 裸 `"."` 忽略；
    /// - 其余条目精确匹配。
    ///
    /// 返回键集 ⊆ 请求键集，缺键不造；空键集或无有效键时零查询直返空 map。
    pub fn load_pipeline_state_keys(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        keys: &[String],
    ) -> Result<std::collections::HashMap<String, serde_json::Value>, StorageError> {
        let mut out = std::collections::HashMap::new();
        let Some((sql, binds)) = query_planner::state_keys_query(pipeline_id, tenant_id, keys)
        else {
            return Ok(out);
        };
        let conn = self.read_conn()?;
        let mut stmt = conn.prepare(&sql)?;
        let rows = stmt.query_map(rusqlite::params_from_iter(binds), |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
            ))
        })?;
        for r in rows {
            let (k, v, kind) = r?;
            let decoded = decode_state_value_with_blob(&conn, &kind, &v);
            out.insert(k, decoded);
        }
        Ok(out)
    }

    /// 管道级最新更新时间锚（增量读面，FP-PSLIST）：tenant 内全部有表行管道的
    /// `MAX(updated_at)` 分组（RFC3339 写面，字典序 = 时序）。无表行管道不在
    /// 返回集——调用方按保守方向处理（增量过滤恒包含）。
    pub fn pipeline_state_updated_at(
        &self,
        tenant_id: &str,
    ) -> Result<std::collections::HashMap<String, String>, StorageError> {
        let conn = self.read_conn()?;
        let mut stmt = conn.prepare(
            "SELECT pipeline_id, MAX(updated_at) FROM pipeline_state \
             WHERE tenant_id = ?1 GROUP BY pipeline_id",
        )?;
        let rows = stmt.query_map(rusqlite::params![tenant_id], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
        })?;
        let mut out = std::collections::HashMap::new();
        for r in rows {
            let (pid, ts) = r?;
            out.insert(pid, ts);
        }
        Ok(out)
    }

    /// 租户级键集集合式读取（FP-PSLIST `fields` 投影读面）：单条 SQL 一次拉回
    /// 本租户全部管道的白名单键行，替代逐管道点查的 N+1（354 管道 / 19,270 行
    /// 实测：9 键投影 2.5–3.0ms 对逐管道点查 3,963ms——调度方 2026-12-11 基准）。
    /// 键集语义与 [`Self::load_pipeline_state_keys`] 一致；返回
    /// pipeline_id → (键 → 值)，键集 ⊆ 请求键集，缺键不造，全缺键管道不出现；
    /// 空键集零查询直返空。走 `idx_state_key_value` 现有索引，零新索引零新表。
    pub fn load_tenant_pipeline_state_keys(
        &self,
        tenant_id: &str,
        keys: &[String],
    ) -> Result<
        std::collections::HashMap<String, std::collections::HashMap<String, serde_json::Value>>,
        StorageError,
    > {
        let mut out: std::collections::HashMap<
            String,
            std::collections::HashMap<String, serde_json::Value>,
        > = std::collections::HashMap::new();
        let Some((sql, binds)) = query_planner::state_keys_tenant_query(tenant_id, keys) else {
            return Ok(out);
        };
        let conn = self.read_conn()?;
        let mut stmt = conn.prepare(&sql)?;
        let rows = stmt.query_map(rusqlite::params_from_iter(binds), |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, String>(3)?,
            ))
        })?;
        for r in rows {
            let (pid, k, v, kind) = r?;
            let decoded = decode_state_value_with_blob(&conn, &kind, &v);
            out.entry(pid).or_default().insert(k, decoded);
        }
        Ok(out)
    }

    // ── 域11：pending 输入队列（ADR-2026-08-26 / ADR-2026-11-17）─────────

    /// 入队一条 pending 输入（created_at 即 FIFO 序）。幂等：
    /// - 同 id 重复入队忽略（INSERT OR IGNORE）；
    /// - 同一 client_message_id 重复入队忽略（网络重试/前端重发；主键 id 每次
    ///   新生成，只靠主键去重会插两条并执行两次）。空 cmid 不参与查重
    ///   （触发器/任务等无幂等键来源）。
    ///
    /// 管道键取自 `input.request.pipeline_id`（单一真值，无冗余形参）；
    /// 行形状 = 队列信封列 + request JSON 单列。
    pub fn enqueue_pending_input(
        &self,
        tenant_id: &str,
        input: &PendingInputRecord,
    ) -> Result<(), StorageError> {
        let pipeline_id = input.request.pipeline_id.as_str();
        let client_message_id = input.request.client_message_id.as_str();
        // 已删除管道写屏障：删除后退回的排队消息不再入队（重启/链尾 drain
        // 消费会让已删管道复活成幽灵 run）。
        if crate::deleted_pipelines::is_deleted(pipeline_id) {
            return Ok(());
        }
        let conn = self.conn.lock();
        // cmid 查重与 INSERT 同处一个连接锁临界区（单连接串行），并发入队也
        // 不会双插。索引 idx_pending_cmid 由 schema 初始化创建。
        if !client_message_id.is_empty() {
            let existing: Option<String> = conn
                .query_row(
                    "SELECT id FROM pipeline_pending_inputs \
                     WHERE tenant_id=?1 AND pipeline_id=?2 AND client_message_id=?3 LIMIT 1",
                    rusqlite::params![tenant_id, pipeline_id, client_message_id],
                    |row| row.get(0),
                )
                .optional()?;
            if existing.is_some() {
                return Ok(());
            }
        }
        let request = serde_json::to_string(&input.request).map_err(|e| {
            StorageError::Serialization(format!("pending request 序列化失败（{}）: {e}", input.id))
        })?;
        conn.execute(
            "INSERT OR IGNORE INTO pipeline_pending_inputs \
             (id, pipeline_id, tenant_id, client_message_id, created_at, request) \
             VALUES (?1,?2,?3,?4,?5,?6)",
            rusqlite::params![
                input.id,
                pipeline_id,
                tenant_id,
                client_message_id,
                input.created_at,
                request,
            ],
        )?;
        Ok(())
    }

    /// 将队列目标条目置为队首（FIFO 键 created_at 置最早）。
    /// 返回 false = 目标不在队列（已被消费/删除）。
    /// 单条 UPDATE，不触碰其余条目——与链尾 drain/轮边界注入并发时无重排竞态。
    pub fn promote_pending_input(
        &self,
        tenant_id: &str,
        pipeline_id: &str,
        input_id: &str,
    ) -> Result<bool, StorageError> {
        let conn = self.conn.lock();
        let updated = conn.execute(
            "UPDATE pipeline_pending_inputs SET created_at=?4 \
             WHERE tenant_id=?1 AND pipeline_id=?2 AND id=?3",
            rusqlite::params![
                tenant_id,
                pipeline_id,
                input_id,
                "0000-01-01T00:00:00+00:00"
            ],
        )?;
        Ok(updated > 0)
    }

    /// pending 行 `request` 列解析（DispatchRequest JSON）。腐败值告警后返回
    /// None = 该条目不可重放——调用方按读取面（list 跳过）或消费面（pop 跳过
    /// 并删除，防毒丸条目永久阻塞队列）处置。
    fn parse_pending_request(raw: &str, row_id: &str) -> Option<DispatchRequest> {
        match serde_json::from_str::<DispatchRequest>(raw) {
            Ok(request) => Some(request),
            Err(e) => {
                warn!(id = %row_id, error = %e, "pending 输入 request 腐败，条目不可重放");
                None
            }
        }
    }

    /// 取队首（FIFO：created_at, id 升序）第一条 pending 输入并删除（消费瞬态）。
    /// None = 队列空。删除即激活——激活后不可回退（物理边界）。
    /// request 腐败条目：告警后删除并取下一条（毒丸不得阻塞整条队列）。
    pub fn pop_pending_input(
        &self,
        tenant_id: &str,
        pipeline_id: &str,
    ) -> Result<Option<PendingInputRecord>, StorageError> {
        let conn = self.conn.lock();
        loop {
            let row = conn
                .query_row(
                    "SELECT id, tenant_id, created_at, request \
                     FROM pipeline_pending_inputs \
                     WHERE tenant_id=?1 AND pipeline_id=?2 \
                     ORDER BY created_at, id LIMIT 1",
                    rusqlite::params![tenant_id, pipeline_id],
                    |row| {
                        Ok((
                            row.get::<_, String>(0)?,
                            row.get::<_, String>(1)?,
                            row.get::<_, String>(2)?,
                            row.get::<_, String>(3)?,
                        ))
                    },
                )
                .optional()?;
            let Some((id, tnt, created, request_raw)) = row else {
                return Ok(None);
            };
            conn.execute(
                "DELETE FROM pipeline_pending_inputs WHERE id=?1 AND tenant_id=?2",
                rusqlite::params![id, tnt],
            )?;
            match Self::parse_pending_request(&request_raw, &id) {
                Some(request) => {
                    return Ok(Some(PendingInputRecord {
                        id,
                        tenant_id: tnt,
                        created_at: created,
                        request,
                    }))
                }
                None => continue,
            }
        }
    }

    /// 列出某管道全部 pending 条目（FIFO 序）。request 腐败行告警后跳过
    /// （只读面不删除；该行会在消费面按毒丸规则清除）。
    pub fn list_pending_inputs(
        &self,
        tenant_id: &str,
        pipeline_id: &str,
    ) -> Result<Vec<PendingInputRecord>, StorageError> {
        let conn = self.read_conn()?;
        let rows = conn
            .prepare(
                "SELECT id, tenant_id, created_at, request \
                 FROM pipeline_pending_inputs \
                 WHERE tenant_id=?1 AND pipeline_id=?2 \
                 ORDER BY created_at, id",
            )?
            .query_map(rusqlite::params![tenant_id, pipeline_id], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, String>(3)?,
                ))
            })?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(rows
            .into_iter()
            .filter_map(|(id, tnt, created, request_raw)| {
                let request = Self::parse_pending_request(&request_raw, &id)?;
                Some(PendingInputRecord {
                    id,
                    tenant_id: tnt,
                    created_at: created,
                    request,
                })
            })
            .collect())
    }

    /// 修改 pending 条目 content（不存在 → Ok(false)）。
    ///
    /// content 在 request JSON 内（单一真值），读-改-写同处一个连接锁临界区；
    /// request 腐败 → 显式 Serialization 错误（PUT 端 500，不静默丢弃修改）。
    pub fn update_pending_input_content(
        &self,
        tenant_id: &str,
        pipeline_id: &str,
        input_id: &str,
        new_content: &str,
    ) -> Result<bool, StorageError> {
        let conn = self.conn.lock();
        let raw: Option<String> = conn
            .query_row(
                "SELECT request FROM pipeline_pending_inputs \
                 WHERE id=?1 AND tenant_id=?2 AND pipeline_id=?3",
                rusqlite::params![input_id, tenant_id, pipeline_id],
                |row| row.get(0),
            )
            .optional()?;
        let Some(raw) = raw else {
            return Ok(false);
        };
        let mut request = Self::parse_pending_request(&raw, input_id).ok_or_else(|| {
            StorageError::Serialization(format!("pending request 腐败，无法修改（{input_id}）"))
        })?;
        request.content = new_content.to_string();
        let updated = serde_json::to_string(&request)
            .map_err(|e| StorageError::Serialization(format!("pending request 序列化失败: {e}")))?;
        let n = conn.execute(
            "UPDATE pipeline_pending_inputs SET request=?1 \
             WHERE id=?2 AND tenant_id=?3 AND pipeline_id=?4",
            rusqlite::params![updated, input_id, tenant_id, pipeline_id],
        )?;
        Ok(n > 0)
    }

    /// 删除单条 pending 输入（不存在 → Ok(false)）。
    pub fn delete_pending_input(
        &self,
        tenant_id: &str,
        pipeline_id: &str,
        input_id: &str,
    ) -> Result<bool, StorageError> {
        let conn = self.conn.lock();
        let n = conn.execute(
            "DELETE FROM pipeline_pending_inputs \
             WHERE id=?1 AND tenant_id=?2 AND pipeline_id=?3",
            rusqlite::params![input_id, tenant_id, pipeline_id],
        )?;
        Ok(n > 0)
    }

    /// 清空管道全部 pending 输入，返回删除条数。
    pub fn clear_pending_inputs(
        &self,
        tenant_id: &str,
        pipeline_id: &str,
    ) -> Result<usize, StorageError> {
        let conn = self.conn.lock();
        let n = conn.execute(
            "DELETE FROM pipeline_pending_inputs WHERE tenant_id=?1 AND pipeline_id=?2",
            rusqlite::params![tenant_id, pipeline_id],
        )?;
        Ok(n)
    }

    /// 保存 checkpoint：**pipeline_state 表当前内容的同源快照**（每 N 步 / run
    /// 结束调用，回退/分支专用存档）。
    ///
    /// 单一真值（ADR 2026-12-04-state-single-truth-checkpoint-demote）：快照源 =
    /// 同事务读出的 pipeline_state 表行（blob 引用行读时重建值），不再取引擎
    /// 内存 final_state——checkpoint 内容 ⊆ 表行内容由构造保证（同一事务同一
    /// 读取），两者不一致 = bug 的类别被写面消灭。
    ///
    /// 信封键（非 state 内容，消费者按信封处理）：`ckpt_max_seq` = 拍点时
    /// message_slots 队列最大序号（消息水位，队列真值在表；回退基线选择消费，
    /// 见 [`Self::load_checkpoint_before_seq`]）；`ckpt_truth_src` = 快照来源
    /// 标记（"table_row"，新格式识别 + 启动对账的 legacy 判据）。
    ///
    /// 瘦身剥离（延续既有口径）：messages 不进 checkpoint（队列真值在
    /// message_slots）；`_` 前缀引擎私有键不入档；per-run 易变键剥离
    /// （VOLATILE_RUN_KEYS ∪ 插件声明键，P1-4 声明化经
    /// `set_declared_volatile_keys` 注入）。剥离后快照键域 ⊆ 表行键域
    /// （⊆ 是单向包含：易变键在表行有、快照无——快照是表行的真子集视图）。
    pub fn save_checkpoint(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        step_no: i64,
    ) -> Result<(), StorageError> {
        // 已删除管道写屏障：run 收尾/步骤快照不再落库。
        if crate::deleted_pipelines::is_deleted(pipeline_id) {
            return Ok(());
        }
        let checkpoint_id = format!("cp_{pipeline_id}_{step_no}");
        let now = chrono::Utc::now().to_rfc3339();
        self.with_tx(|tx| {
            // 同源快照：同事务读表行（blob 引用行读时重建值），快照即表行视图。
            let rows = tx
                .prepare(
                    "SELECT field_key, value, value_kind FROM pipeline_state \
                     WHERE pipeline_id=?1 AND tenant_id=?2",
                )?
                .query_map(rusqlite::params![pipeline_id, tenant_id], |row| {
                    Ok((
                        row.get::<_, String>(0)?,
                        row.get::<_, String>(1)?,
                        row.get::<_, String>(2)?,
                    ))
                })?
                .collect::<Result<Vec<_>, _>>()?;
            let mut slim = serde_json::Map::new();
            for (k, v, kind) in rows {
                let decoded = decode_state_value_with_blob(tx, &kind, &v);
                slim.insert(k, decoded);
            }
            // 剥离：messages（防御——投影面从不写它）+ `_` 私有键 + 易变键。
            slim.retain(|k, _| !k.starts_with('_') && k != "messages");
            for k in VOLATILE_RUN_KEYS {
                slim.remove(*k);
            }
            for k in self.declared_volatile_keys.read().iter() {
                slim.remove(k.as_str());
            }
            // 消息水位从 message_slots 表取（队列真值在表；与快照同一事务读，
            // 水位与表行内容时点一致）。
            let max_seq: i64 = tx
                .query_row(
                    "SELECT COALESCE(MAX(seq), -1) FROM message_slots \
                     WHERE pipeline_id=?1 AND tenant_id=?2",
                    rusqlite::params![pipeline_id, tenant_id],
                    |row| row.get(0),
                )
                .map_err(|e| StorageError::Database(format!("ckpt_max_seq 读取失败: {e}")))?;
            slim.insert("ckpt_max_seq".to_string(), serde_json::json!(max_seq));
            slim.insert(
                "ckpt_truth_src".to_string(),
                serde_json::json!(CHECKPOINT_TRUTH_SRC_TABLE_ROW),
            );
            let state_json = serde_json::to_string(&serde_json::Value::Object(slim))
                .expect("serde_json Value serialization is infallible");
            // INSERT OR REPLACE：同一 step 重放幂等
            tx.execute(
                "INSERT OR REPLACE INTO pipeline_checkpoints \
                 (checkpoint_id, pipeline_id, step_no, state_json, tenant_id, created_at) \
                 VALUES (?1,?2,?3,?4,?5,?6)",
                rusqlite::params![
                    checkpoint_id,
                    pipeline_id,
                    step_no,
                    state_json,
                    tenant_id,
                    now
                ],
            )?;
            Ok(())
        })
    }

    /// 取目标消息序号之前最近的一份 checkpoint（step_no 最大且
    /// `ckpt_max_seq < seq_exclusive`）。
    ///
    /// ckpt_max_seq 是 checkpoint 拍点时的消息最大序号（save_checkpoint 写入的
    /// 水位），按它筛「目标轮次开始前」的基线；旧格式 checkpoint 无水位
    /// （json_extract 返回 NULL）自然被排除。重发状态回退读面，见
    /// `StorageBackend::load_checkpoint_before_seq`。
    pub fn load_checkpoint_before_seq(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        seq_exclusive: i64,
    ) -> Result<Option<(i64, serde_json::Value)>, StorageError> {
        let conn = self.read_conn()?;
        let row = conn
            .query_row(
                "SELECT step_no, state_json FROM pipeline_checkpoints \
                 WHERE pipeline_id=?1 AND tenant_id=?2 \
                   AND CAST(json_extract(state_json, '$.ckpt_max_seq') AS INTEGER) < ?3 \
                 ORDER BY step_no DESC LIMIT 1",
                rusqlite::params![pipeline_id, tenant_id, seq_exclusive],
                |row| Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?)),
            )
            .optional()?;
        match row {
            Some((step_no, state_json)) => {
                let mut state: serde_json::Value =
                    serde_json::from_str(&state_json).map_err(|e| {
                        StorageError::Serialization(format!(
                            "checkpoint state for pipeline {pipeline_id}: {e}"
                        ))
                    })?;
                // 剥离：messages（队列真值在 message_slots）+ 来源标记信封键
                // （ckpt_max_seq 保留——回退消费面用它报告基线水位后自行移除）。
                if let Some(obj) = state.as_object_mut() {
                    obj.remove("messages");
                    obj.remove("ckpt_truth_src");
                }
                Ok(Some((step_no, state)))
            }
            None => Ok(None),
        }
    }

    /// 用给定字段集替换某 pipeline 的全部持久化标量（单事务先清后写）。
    pub fn replace_pipeline_state(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        fields: &serde_json::Map<String, serde_json::Value>,
    ) -> Result<(), StorageError> {
        // 已删除管道写屏障：regenerate 回退不得重建已删管道的 state 行。
        if crate::deleted_pipelines::is_deleted(pipeline_id) {
            return Ok(());
        }
        self.with_tx(|tx| {
            // 全删前登记全部 blob_ref 旧引用：DELETE 先行会让 upsert 的覆盖记账
            // 读不到旧行；重新被 fields 持有的 blob 由 upsert_state_fields_tx 清候选。
            let old_blobs: Vec<String> = {
                let mut stmt = tx.prepare(
                    "SELECT value FROM pipeline_state \
                     WHERE pipeline_id=?1 AND tenant_id=?2 AND value_kind='blob_ref'",
                )?;
                let rows =
                    stmt.query_map(rusqlite::params![pipeline_id, tenant_id], |row| row.get(0))?;
                rows.collect::<Result<Vec<_>, _>>()?
            };
            for blob_id in &old_blobs {
                Self::mark_blob_gc_candidate(tx, Some(blob_id.as_str()))?;
            }
            tx.execute(
                "DELETE FROM pipeline_state WHERE pipeline_id=?1 AND tenant_id=?2",
                rusqlite::params![pipeline_id, tenant_id],
            )?;
            Self::upsert_state_fields_tx(tx, pipeline_id, tenant_id, fields, &[])
        })
    }

    /// 枚举租户内带持久化 state 的管道 (pipeline_id, thread_id)（冷读 DB 兜底）。
    /// 来源 = pipeline_state 标量 ∪ checkpoint（二者覆盖任务完成态与执行快照）；
    /// thread_id 以 pipeline_sessions 为准，缺省回退 pipeline_id（任务管道自持）。
    pub fn list_state_pipeline_ids(
        &self,
        tenant_id: &str,
    ) -> Result<Vec<(String, String)>, StorageError> {
        let conn = self.read_conn()?;
        let mut stmt = conn.prepare(
            "SELECT t.pipeline_id, COALESCE(ses.thread_id, t.pipeline_id) AS thread_id \
             FROM ( \
                 SELECT pipeline_id FROM pipeline_state WHERE tenant_id = ?1 \
                 UNION \
                 SELECT pipeline_id FROM pipeline_checkpoints WHERE tenant_id = ?1 \
             ) t \
             LEFT JOIN pipeline_sessions ses \
                    ON ses.pipeline_id = t.pipeline_id AND ses.tenant_id = ?1 \
             ORDER BY t.pipeline_id",
        )?;
        let rows = stmt.query_map(rusqlite::params![tenant_id], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
        })?;
        let mut out = Vec::new();
        for row in rows {
            out.push(row?);
        }
        Ok(out)
    }

    /// 在已有锁定连接上确保 blob 存在，返回 (blob_id, mime)。
    /// project_messages 复用同锁内的 conn，避免重复加锁死锁。
    fn ensure_blob_locked(
        &self,
        conn: &Connection,
        content: &str,
    ) -> Result<(Option<String>, &'static str), StorageError> {
        if content.is_empty() {
            return Ok((None, "text/plain"));
        }
        let blob_id = agentos_core::ids::compute_blob_id(content.as_bytes());
        let exists: bool = conn
            .query_row(
                "SELECT COUNT(*) > 0 FROM blobs WHERE blob_id = ?1",
                rusqlite::params![blob_id],
                |row| row.get(0),
            )
            .unwrap_or(false);
        if !exists {
            let now = chrono::Utc::now().to_rfc3339();
            conn.execute(
                "INSERT INTO blobs (blob_id, mime_type, size_bytes, data, created_at) VALUES (?1,?2,?3,?4,?5)",
                rusqlite::params![blob_id, "text/plain", content.len() as i64, content.as_bytes(), now],
            )?;
        }
        Ok((Some(blob_id), "text/plain"))
    }

    /// 登记孤儿候选（幂等）：引用被删除/覆盖时记账，清扫只复核候选集。
    fn mark_blob_gc_candidate(
        conn: &Connection,
        blob_id: Option<&str>,
    ) -> Result<(), StorageError> {
        let Some(blob_id) = blob_id.filter(|id| !id.is_empty()) else {
            return Ok(());
        };
        conn.execute(
            "INSERT OR IGNORE INTO blob_gc_candidates (blob_id, marked_at) VALUES (?1, ?2)",
            rusqlite::params![blob_id, chrono::Utc::now().to_rfc3339()],
        )?;
        Ok(())
    }

    /// 清除孤儿候选（幂等）：blob 重新被引用（内容寻址去重下同一 blob 可再
    /// 被写入）时调用，避免清扫按旧快照误删。
    fn clear_blob_gc_candidate(
        conn: &Connection,
        blob_id: Option<&str>,
    ) -> Result<(), StorageError> {
        let Some(blob_id) = blob_id.filter(|id| !id.is_empty()) else {
            return Ok(());
        };
        conn.execute(
            "DELETE FROM blob_gc_candidates WHERE blob_id = ?1",
            rusqlite::params![blob_id],
        )?;
        Ok(())
    }

    // ── 域2：session 标签夹内部方法 ──────────────
    // tenant_id 从 task_local 取。pipeline_ids / metadata 以 JSON 文本存储。

    /// upsert 会话（存在则更新，不存在则插入）。
    /// tenant_id 由调用方在派发到 DB 线程池前解析（task_local 不跨池线程）。
    fn upsert_session_inner(
        &self,
        session: &SessionRecord,
        tenant_id: &str,
    ) -> Result<(), StorageError> {
        let pipeline_ids_json = serde_json::to_string(&session.pipeline_ids)
            .map_err(|e| StorageError::Database(format!("serialize pipeline_ids: {e}")))?;
        let metadata_json = session.metadata.as_ref().map(|v| {
            serde_json::to_string(v).expect("serde_json Value serialization is infallible")
        });
        let conn = self.conn.lock();
        conn.execute(
            "INSERT INTO sessions (thread_id, title, intent, current_state, agent_id, active_pipeline_id, pipeline_ids, metadata, tenant_id, created_at, updated_at, last_active_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12)
             ON CONFLICT(thread_id) DO UPDATE SET
                title = excluded.title,
                intent = excluded.intent,
                current_state = excluded.current_state,
                agent_id = excluded.agent_id,
                active_pipeline_id = excluded.active_pipeline_id,
                pipeline_ids = excluded.pipeline_ids,
                metadata = excluded.metadata,
                updated_at = excluded.updated_at,
                last_active_at = excluded.last_active_at",
            rusqlite::params![
                session.thread_id,
                session.title,
                session.intent,
                session.current_state,
                session.agent_id,
                session.active_pipeline_id,
                pipeline_ids_json,
                metadata_json,
                tenant_id,
                session.created_at,
                session.updated_at,
                session.last_active_at,
            ],
        )?;
        Ok(())
    }

    /// 级联删除会话及其全部关联数据（主管道 + 子任务管道的执行数据，含 state）。
    ///
    /// 通过 `pipeline_sessions` 映射表按 thread_id 找到该会话下所有 pipeline_id
    /// （主管道 + 子管道，无需父子关系；sessions.pipeline_ids JSON 兜底防主管道
    /// 未写映射），再沿血缘 lineage.parent_pipeline_id 补全后代任务管道（子任务
    /// 自环绑定不属于任何会话），整组交给 [`Self::delete_pipelines_cascade`]
    /// 清理，最后删 sessions 行。返回实际删除的 pipeline_id 清单（调用方逐出
    /// 内存 state 注册表用）。无记录时同样返回 Ok(vec![])（幂等）。
    /// tenant_id 由调用方在派发到 DB 线程池前解析。单次事务包裹，失败回滚。
    ///
    /// 提交成功后登记进程级墓碑（[`crate::deleted_pipelines`]）：删除不会让
    /// 在途 run 立刻停手——其后的 state 回写/消息/trace/派生映射一律被写屏障
    /// 丢弃，否则整份快照会把删掉的管道重新写回库（2026-11-10 装机实证）。
    fn delete_session_inner(
        &self,
        thread_id: &str,
        tenant_id: &str,
    ) -> Result<Vec<String>, StorageError> {
        let mut conn = self.conn.lock();
        let tx = conn
            .transaction()
            .map_err(|e| StorageError::Database(format!("begin tx: {e}")))?;

        // 1. 收集该会话全部 pipeline_id：映射表 + sessions.pipeline_ids 兜底
        //    （防主管道未写映射）+ 血缘后代（子任务链）。
        let pipeline_ids = Self::collect_cascade_ids(&tx, thread_id, tenant_id)?;

        if pipeline_ids.is_empty() {
            // 无任何管道（纯标签会话）：直接删 sessions 行
            tx.execute(
                "DELETE FROM sessions WHERE thread_id = ?1 AND tenant_id = ?2",
                rusqlite::params![thread_id, tenant_id],
            )?;
            return tx
                .commit()
                .map(|_| Vec::new())
                .map_err(|e| StorageError::Database(format!("commit: {e}")));
        }

        // 3. 级联清理全部关联管道的执行数据，清单见 delete_pipelines_cascade
        Self::delete_pipelines_cascade(&tx, &pipeline_ids, tenant_id)?;

        // 4. 删 sessions 行
        tx.execute(
            "DELETE FROM sessions WHERE thread_id = ?1 AND tenant_id = ?2",
            rusqlite::params![thread_id, tenant_id],
        )?;

        tx.commit()
            .map_err(|e| StorageError::Database(format!("commit: {e}")))?;
        // 5. 提交后登记墓碑（连接锁仍持有：与删除临界区同段，迟到的写者必在
        //    本函数返回后才会拿到连接锁）。
        for pid in &pipeline_ids {
            crate::deleted_pipelines::mark_deleted(pid);
        }
        Ok(pipeline_ids)
    }

    /// 按 pipeline_id 删除单条管道的全部执行数据（任务删除语义）。
    ///
    /// 0.2 任务 = 管道（GAP-1）：删除任务即删除其管道数据。级联清单与
    /// `delete_session_inner` 共用 [`Self::delete_pipelines_cascade`]，
    /// 两份清单不得各自增删表。清单先沿血缘补全后代任务管道（删父任务
    /// 连带其派生链，否则子任务自环绑定让整链残留成幽灵）。
    /// 单次事务包裹，失败回滚；无记录时返回 Ok(vec![])（幂等）。
    /// 提交成功后登记进程级墓碑（同 `delete_session_inner`）。
    fn delete_pipeline_inner(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
    ) -> Result<Vec<String>, StorageError> {
        let mut conn = self.conn.lock();
        let tx = conn
            .transaction()
            .map_err(|e| StorageError::Database(format!("begin tx: {e}")))?;

        let mut pipeline_ids = vec![pipeline_id.to_string()];
        let descendants = descendant_pipeline_ids(&tx, &pipeline_ids, tenant_id)?;
        pipeline_ids.extend(descendants);

        Self::delete_pipelines_cascade(&tx, &pipeline_ids, tenant_id)?;

        tx.commit()
            .map_err(|e| StorageError::Database(format!("commit: {e}")))?;
        for pid in &pipeline_ids {
            crate::deleted_pipelines::mark_deleted(pid);
        }
        Ok(pipeline_ids)
    }

    /// 会话存在性（跨租户；thread_id 是 sessions 主键，全局唯一）。
    fn session_exists_inner(&self, thread_id: &str) -> Result<bool, StorageError> {
        let conn = self.read_conn()?;
        let exists: bool = conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM sessions WHERE thread_id = ?1)",
            rusqlite::params![thread_id],
            |row| row.get(0),
        )?;
        Ok(exists)
    }

    /// 挂起一组管道当前 `run_status=running` 的运行，返回其 run_id 清单。
    ///
    /// 删除前收口用：run 的 state 行可能与调用方租户不同（出生/跑轮租户错配
    /// 的存量形态），但 pipeline_id 是全局唯一 uuid——停止信号按 id 收口，
    /// 不按租户过滤（这不是删除数据，只是发停止信号）。
    fn suspend_runs_inner(&self, pipeline_ids: &[String]) -> Result<Vec<String>, StorageError> {
        if pipeline_ids.is_empty() {
            return Ok(Vec::new());
        }
        let mut conn = self.conn.lock();
        let tx = conn
            .transaction()
            .map_err(|e| StorageError::Database(format!("begin tx: {e}")))?;
        let placeholders = (0..pipeline_ids.len())
            .map(|i| format!("?{}", i + 1))
            .collect::<Vec<_>>()
            .join(", ");
        let select_sql = format!(
            "SELECT s.value FROM pipeline_state s \
             WHERE s.field_key = 'run_id' AND s.pipeline_id IN ({placeholders}) \
               AND EXISTS (SELECT 1 FROM pipeline_state r \
                           WHERE r.pipeline_id = s.pipeline_id \
                             AND r.field_key = 'run_status' AND r.value = 'running')"
        );
        let run_ids: Vec<String> = {
            let mut stmt = tx.prepare(&select_sql)?;
            let rows = stmt.query_map(rusqlite::params_from_iter(pipeline_ids.iter()), |row| {
                row.get::<_, String>(0)
            })?;
            rows.collect::<Result<Vec<_>, _>>()?
        };
        let now = chrono::Utc::now().to_rfc3339();
        let update_sql = format!(
            "UPDATE pipeline_state SET value = 'suspended', value_kind = 'str', updated_at = ?1 \
             WHERE field_key = 'run_status' AND value = 'running' AND pipeline_id IN ({})",
            (0..pipeline_ids.len())
                .map(|i| format!("?{}", i + 2))
                .collect::<Vec<_>>()
                .join(", ")
        );
        let mut params: Vec<&dyn rusqlite::ToSql> = Vec::with_capacity(pipeline_ids.len() + 1);
        params.push(&now);
        for pid in pipeline_ids {
            params.push(pid);
        }
        tx.execute(&update_sql, params.as_slice())?;
        tx.commit()
            .map_err(|e| StorageError::Database(format!("commit: {e}")))?;
        Ok(run_ids)
    }

    /// 会话级联清单收集（删除/挂起共用）：映射表 + pipeline_ids 兜底 + 血缘后代。
    fn collect_cascade_ids(
        conn: &rusqlite::Connection,
        thread_id: &str,
        tenant_id: &str,
    ) -> Result<Vec<String>, StorageError> {
        let mut ids = pipeline_ids_for_thread(conn, thread_id, tenant_id)?;
        let descendants = descendant_pipeline_ids(conn, &ids, tenant_id)?;
        ids.extend(descendants);
        Ok(ids)
    }

    /// 会话删除 / 任务删除共用的管道级联清理：删净一组管道在全部执行数据表中的行。
    ///
    /// 全部按 pipeline_id 删（runs 表退役后无 run 反查链）：traces /
    /// message_slots / message_segments / pipeline_state / pipeline_checkpoints /
    /// pipeline_pending_inputs / pipeline_sessions。
    /// state 与 pending 队列不清会留幽灵任务：任务列表从 pipeline_state
    /// 的 `task.*` 键派生；pending 队列重启后会被消费续跑，令已删任务复活。
    /// `blobs` 是内容寻址去重存储、无管道外键，不入级联；被断掉的引用先登记
    /// 进孤儿候选，由 purge_orphan_blobs 复核回收（共享 blob 复核后不删）。
    /// 事务由调用方开启；`pipeline_ids` 须非空（空 IN 列表非法）。
    fn delete_pipelines_cascade(
        tx: &rusqlite::Transaction<'_>,
        pipeline_ids: &[String],
        tenant_id: &str,
    ) -> Result<(), StorageError> {
        // 引用面删除前先把被断掉的 blob 登记进孤儿候选（清扫只复核候选）：
        // 槽位全文、段本体、段成员 JSON、state blob_ref 四面一次登记。
        for sql in [
            "INSERT OR IGNORE INTO blob_gc_candidates (blob_id, marked_at) \
             SELECT blob_id, strftime('%Y-%m-%dT%H:%M:%fZ','now') FROM message_slots \
             WHERE pipeline_id IN ({placeholders}) AND tenant_id = ? AND blob_id IS NOT NULL",
            "INSERT OR IGNORE INTO blob_gc_candidates (blob_id, marked_at) \
             SELECT members_blob_id, strftime('%Y-%m-%dT%H:%M:%fZ','now') \
             FROM message_segments \
             WHERE pipeline_id IN ({placeholders}) AND tenant_id = ?",
            "INSERT OR IGNORE INTO blob_gc_candidates (blob_id, marked_at) \
             SELECT je.value, strftime('%Y-%m-%dT%H:%M:%fZ','now') \
             FROM message_segments ms \
             JOIN blobs mb ON mb.blob_id = ms.members_blob_id \
             JOIN json_each(CAST(mb.data AS TEXT)) je \
             WHERE ms.pipeline_id IN ({placeholders}) AND ms.tenant_id = ?",
            "INSERT OR IGNORE INTO blob_gc_candidates (blob_id, marked_at) \
             SELECT value, strftime('%Y-%m-%dT%H:%M:%fZ','now') FROM pipeline_state \
             WHERE pipeline_id IN ({placeholders}) AND tenant_id = ? AND value_kind = 'blob_ref'",
        ] {
            Self::exec_in_clause(tx, sql, pipeline_ids, tenant_id)?;
        }
        // 账本引用行先于 traces 删（子查询依赖 traces 行）：管道删除后账本不再
        // 可回溯，引用同步释放。
        Self::exec_in_clause(
            tx,
            "DELETE FROM trace_blob_refs WHERE trace_id IN \
             (SELECT trace_id FROM traces WHERE pipeline_id IN ({placeholders}) AND tenant_id = ?)",
            pipeline_ids,
            tenant_id,
        )?;
        for sql in [
            "DELETE FROM traces WHERE pipeline_id IN ({placeholders}) AND tenant_id = ?",
            "DELETE FROM message_slots WHERE pipeline_id IN ({placeholders}) AND tenant_id = ?",
            "DELETE FROM message_segments WHERE pipeline_id IN ({placeholders}) AND tenant_id = ?",
            "DELETE FROM pipeline_state WHERE pipeline_id IN ({placeholders}) AND tenant_id = ?",
            "DELETE FROM pipeline_checkpoints WHERE pipeline_id IN ({placeholders}) AND tenant_id = ?",
            "DELETE FROM pipeline_pending_inputs WHERE pipeline_id IN ({placeholders}) AND tenant_id = ?",
            "DELETE FROM pipeline_sessions WHERE pipeline_id IN ({placeholders}) AND tenant_id = ?",
        ] {
            Self::exec_in_clause(tx, sql, pipeline_ids, tenant_id)?;
        }
        Ok(())
    }

    /// 辅助：按 IN (?, ?, ...) 占位符执行语句（DELETE / INSERT…SELECT 通用）。
    /// `sql_template` 中用 `{placeholders}` 标记占位符位置；`extra` 为可选的额外参数（如 tenant_id）。
    fn exec_in_clause(
        tx: &rusqlite::Transaction<'_>,
        sql_template: &str,
        values: &[String],
        extra: &str,
    ) -> Result<(), StorageError> {
        let placeholders = (0..values.len())
            .map(|i| format!("?{}", i + 1))
            .collect::<Vec<_>>()
            .join(", ");
        let sql = sql_template.replace("{placeholders}", &placeholders);
        let mut params: Vec<&dyn rusqlite::ToSql> =
            values.iter().map(|p| p as &dyn rusqlite::ToSql).collect();
        if !extra.is_empty() {
            params.push(&extra);
        }
        tx.execute(&sql, params.as_slice())?;
        Ok(())
    }

    /// 写入 pipeline↔session 映射（幂等：INSERT OR IGNORE）。
    /// 在 persist_run_start 时调用，确保每个管道（主管道/子管道）都记录所属会话。
    /// tenant_id 由调用方在派发到 DB 线程池前解析。
    fn link_pipeline_session_inner(
        &self,
        pipeline_id: &str,
        thread_id: &str,
        tenant_id: &str,
    ) -> Result<(), StorageError> {
        // 两个 id 均为内部生成的 uuid（persist_run_start / 会话创建路径）；
        // 为空即上游 bug，报错可见，不得静默跳过（跳过会丢管道-会话映射）。
        if pipeline_id.is_empty() || thread_id.is_empty() {
            return Err(StorageError::Database(format!(
                "link_pipeline_session: empty id (pipeline_id={pipeline_id:?}, thread_id={thread_id:?})"
            )));
        }
        // 已删除管道写屏障：在途 run 的下一轮开跑不得把映射重新写回（删除后
        // 重连映射 = 孤儿管道重新获得注入派发入口）。
        if crate::deleted_pipelines::is_deleted(pipeline_id) {
            return Ok(());
        }
        let conn = self.conn.lock();
        let now = chrono::Utc::now().to_rfc3339();
        conn.execute(
            "INSERT OR IGNORE INTO pipeline_sessions (pipeline_id, thread_id, tenant_id, created_at) VALUES (?1, ?2, ?3, ?4)",
            rusqlite::params![pipeline_id, thread_id, tenant_id, now],
        )?;
        Ok(())
    }

    /// 查询某会话下的全部 pipeline_id（主管道 + 子管道）。
    /// tenant_id 由调用方在派发到 DB 线程池前解析。
    fn list_pipeline_ids_by_thread_inner(
        &self,
        thread_id: &str,
        tenant_id: &str,
    ) -> Result<Vec<String>, StorageError> {
        let conn = self.read_conn()?;
        let mut stmt = conn.prepare(
            "SELECT pipeline_id FROM pipeline_sessions WHERE thread_id = ?1 AND tenant_id = ?2",
        )?;
        let rows = stmt.query_map(rusqlite::params![thread_id, tenant_id], |row| {
            row.get::<_, String>(0)
        })?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r?);
        }
        Ok(out)
    }

    /// 按管道唯一坐标反查 pipeline_sessions 映射行（会话 thread + 租户）。
    /// 只查 pipeline_sessions（唯一真值源），未命中即 None，不做 sessions 回退。
    /// pipeline_id 全局唯一（uuid），单查无歧义。
    fn pipeline_session_mapping_inner(
        &self,
        pipeline_id: &str,
    ) -> Result<Option<(String, String)>, StorageError> {
        let conn = self.read_conn()?;
        let row = conn.query_row(
            "SELECT thread_id, tenant_id FROM pipeline_sessions WHERE pipeline_id = ?1",
            rusqlite::params![pipeline_id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        );
        match row {
            Ok(t) => Ok(Some(t)),
            Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
            Err(e) => Err(e.into()),
        }
    }

    /// 按 thread_id 取单个会话。tenant_id 由调用方在派发到 DB 线程池前解析。
    fn get_session_inner(
        &self,
        thread_id: &str,
        tenant_id: &str,
    ) -> Result<Option<SessionRecord>, StorageError> {
        let conn = self.read_conn()?;
        let row = conn.query_row(
            "SELECT thread_id, title, intent, current_state, agent_id, active_pipeline_id, pipeline_ids, metadata, created_at, updated_at, last_active_at
             FROM sessions WHERE thread_id = ?1 AND tenant_id = ?2",
            rusqlite::params![thread_id, tenant_id],
            Self::row_to_session,
        );
        match row {
            Ok(s) => Ok(Some(s)),
            Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
            Err(e) => Err(e.into()),
        }
    }

    /// 列会话（可选按 session_type 过滤，按 updated_at 倒序）。
    /// tenant_id 由调用方在派发到 DB 线程池前解析（task_local 不跨池线程）。
    fn list_sessions_inner(
        &self,
        filter: &SessionListFilter,
        tenant_id: &str,
    ) -> Result<Vec<SessionRecord>, StorageError> {
        let conn = self.read_conn()?;
        let mut sql = String::from(
            "SELECT thread_id, title, intent, current_state, agent_id, active_pipeline_id, pipeline_ids, metadata, created_at, updated_at, last_active_at
             FROM sessions WHERE tenant_id = ?1",
        );
        // session_type 过滤：JSON metadata 里 session_type 字段匹配
        if filter.session_type.is_some() {
            sql.push_str(" AND json_extract(COALESCE(metadata, '{}'), '$.session_type') = ?2");
        }
        sql.push_str(" ORDER BY updated_at DESC");
        if filter.limit.is_some() {
            sql.push_str(" LIMIT ?3");
        }
        let mut stmt = conn.prepare(&sql)?;
        let mut params: Vec<Box<dyn rusqlite::ToSql>> = vec![Box::new(tenant_id)];
        if let Some(st) = &filter.session_type {
            params.push(Box::new(st.clone()));
        }
        if let Some(lim) = filter.limit {
            params.push(Box::new(lim as i64));
        }
        let param_refs: Vec<&dyn rusqlite::ToSql> = params.iter().map(|p| p.as_ref()).collect();
        let sessions = stmt.query_map(param_refs.as_slice(), Self::row_to_session)?;
        sessions
            .into_iter()
            .collect::<Result<Vec<_>, _>>()
            .map_err(StorageError::from)
    }

    /// 从查询行构造 SessionRecord（pipeline_ids/metadata 反序列化）。
    fn row_to_session(row: &rusqlite::Row<'_>) -> rusqlite::Result<SessionRecord> {
        let pipeline_ids_str: Option<String> = row.get(6)?;
        let metadata_str: Option<String> = row.get(7)?;
        // JSON 列由本 store 写侧 serde_json::to_string 写入（纯内部往返）；
        // 解析失败是数据损坏，报错而非静默清空（清空会让会话丢管道关联）。
        let pipeline_ids: Vec<String> = match pipeline_ids_str.as_deref() {
            None => Vec::new(),
            Some(s) => serde_json::from_str(s).map_err(|e| {
                rusqlite::Error::FromSqlConversionFailure(
                    6,
                    rusqlite::types::Type::Text,
                    Box::new(e),
                )
            })?,
        };
        let metadata = match metadata_str.as_deref() {
            None => None,
            Some(s) => Some(serde_json::from_str(s).map_err(|e| {
                rusqlite::Error::FromSqlConversionFailure(
                    7,
                    rusqlite::types::Type::Text,
                    Box::new(e),
                )
            })?),
        };
        Ok(SessionRecord {
            thread_id: row.get(0)?,
            title: row.get(1)?,
            intent: row.get(2)?,
            current_state: row.get(3)?,
            agent_id: row.get(4)?,
            active_pipeline_id: row.get(5)?,
            pipeline_ids,
            metadata,
            created_at: row.get(8)?,
            updated_at: row.get(9)?,
            last_active_at: row.get(10)?,
        })
    }

    // ── 域6：users（0.5.0 完整用户系统的最小持久化地基）───────────────
    // 一用户一租户：tenant_id = user_id。username 跨租户全局唯一。
    // get_user_by_username 不加 tenant 过滤（登录时还没有租户上下文）。

    /// 创建用户（username 全局唯一约束，重复返回 StorageError）。
    /// user.tenant_id 直接入库（一用户一租户，由调用方设 = user_id）。
    fn create_user_inner(&self, user: &UserRecord) -> Result<(), StorageError> {
        let conn = self.conn.lock();
        conn.execute(
            "INSERT INTO users (user_id, username, password, email, role, tenant_id, created_at, last_login_at, must_change_password)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
            rusqlite::params![
                user.user_id,
                user.username,
                user.password,
                user.email,
                user.role,
                user.tenant_id,
                user.created_at,
                user.last_login_at,
                user.must_change_password,
            ],
        )?;
        Ok(())
    }

    /// 按 user_id 取用户（跨租户全局查询，token 解析用，不加 tenant 过滤）。
    /// user_id 是全局唯一主键，按 user_id 查天然定位唯一用户。
    /// 注意：token 解析场景（resolve_tenant_id_by_user）尚未确定 tenant，
    /// 故不能按 task_local tenant 过滤（否则查不到 → 按新契约被拒分发，
    /// K8 修订 ADR 2026-10-10）。
    fn get_user_by_id_inner(&self, user_id: &str) -> Result<Option<UserRecord>, StorageError> {
        let conn = self.read_conn()?;
        let row = conn.query_row(
            "SELECT user_id, username, password, email, role, tenant_id, created_at, last_login_at, must_change_password
             FROM users WHERE user_id = ?1",
            rusqlite::params![user_id],
            Self::row_to_user,
        );
        match row {
            Ok(u) => Ok(Some(u)),
            Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
            Err(e) => Err(e.into()),
        }
    }

    /// 按用户名取用户（跨租户全局查询，登录用，不加 tenant 过滤）。
    fn get_user_by_username_inner(
        &self,
        username: &str,
    ) -> Result<Option<UserRecord>, StorageError> {
        let conn = self.read_conn()?;
        let row = conn.query_row(
            "SELECT user_id, username, password, email, role, tenant_id, created_at, last_login_at, must_change_password
             FROM users WHERE username = ?1",
            rusqlite::params![username],
            Self::row_to_user,
        );
        match row {
            Ok(u) => Ok(Some(u)),
            Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
            Err(e) => Err(e.into()),
        }
    }

    /// 列全部用户（跨租户，管理用）。
    fn list_users_inner(&self) -> Result<Vec<UserRecord>, StorageError> {
        let conn = self.read_conn()?;
        let mut stmt = conn.prepare(
            "SELECT user_id, username, password, email, role, tenant_id, created_at, last_login_at, must_change_password
                 FROM users ORDER BY created_at ASC",
        )?;
        let users = stmt.query_map([], Self::row_to_user)?;
        users
            .into_iter()
            .collect::<Result<Vec<_>, _>>()
            .map_err(StorageError::from)
    }

    /// 更新最近登录时间。
    fn update_last_login_inner(&self, user_id: &str) -> Result<(), StorageError> {
        let now = chrono::Utc::now().to_rfc3339();
        let conn = self.conn.lock();
        conn.execute(
            "UPDATE users SET last_login_at = ?1 WHERE user_id = ?2",
            rusqlite::params![now, user_id],
        )?;
        Ok(())
    }

    /// 更新口令哈希与首登改密标记。返回是否存在该行。
    fn update_user_password_inner(
        &self,
        user_id: &str,
        password_hash: &str,
        must_change_password: bool,
    ) -> Result<bool, StorageError> {
        let conn = self.conn.lock();
        let affected = conn.execute(
            "UPDATE users SET password = ?1, must_change_password = ?2 WHERE user_id = ?3",
            rusqlite::params![password_hash, must_change_password, user_id],
        )?;
        Ok(affected > 0)
    }

    /// 删除用户。返回是否删除了行。
    fn delete_user_inner(&self, user_id: &str) -> Result<bool, StorageError> {
        let conn = self.conn.lock();
        let affected = conn.execute(
            "DELETE FROM users WHERE user_id = ?1",
            rusqlite::params![user_id],
        )?;
        Ok(affected > 0)
    }

    /// 从查询行构造 UserRecord。
    fn row_to_user(row: &rusqlite::Row<'_>) -> rusqlite::Result<UserRecord> {
        Ok(UserRecord {
            user_id: row.get(0)?,
            username: row.get(1)?,
            password: row.get(2)?,
            email: row.get(3)?,
            role: row.get(4)?,
            tenant_id: row.get(5)?,
            created_at: row.get(6)?,
            last_login_at: row.get(7)?,
            must_change_password: row.get(8)?,
        })
    }

    /// 查询某会话下的 step 级轨迹（冷启动统一回放用）。
    ///
    /// 经 pipeline_sessions 映射表按 thread_id 找到全部 pipeline_id → 这些 pipeline 产生
    /// 的 run_id → 对应 traces。只返回 step 级轨迹（plugin_id 为配置 step id，不以
    /// `pipeline_` 前缀的旧插件级轨迹被忽略），按 created_at 升序以便按序 merge 回放。
    /// tenant_id 由调用方在派发到 DB 线程池前解析。
    fn get_step_traces_by_thread_inner(
        &self,
        thread_id: &str,
        tenant_id: &str,
    ) -> Result<Vec<TraceEntry>, StorageError> {
        // pipeline_id 集合：映射表 + sessions.pipeline_ids 兜底
        let conn = self.read_conn()?;
        let pipeline_ids = pipeline_ids_for_thread(&conn, thread_id, tenant_id)?;
        if pipeline_ids.is_empty() {
            return Ok(vec![]);
        }
        self.get_step_traces_for_pipelines_inner(&pipeline_ids, tenant_id)
    }

    /// 查询单个管道自己的 step 级轨迹（管道执行态冷恢复专用，见 trait 文档）。
    fn get_step_traces_by_pipeline_inner(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
    ) -> Result<Vec<TraceEntry>, StorageError> {
        self.get_step_traces_for_pipelines_inner(&[pipeline_id.to_string()], tenant_id)
    }

    /// 按 pipeline_id 集合取 step 级轨迹（seq 升序 = 日志序）。
    fn get_step_traces_for_pipelines_inner(
        &self,
        pipeline_ids: &[String],
        tenant_id: &str,
    ) -> Result<Vec<TraceEntry>, StorageError> {
        let conn = self.read_conn()?;
        // traces 已是 pipeline 级 op 流：直接按 pipeline_id 查，无 run 反查链。
        let pipeline_placeholders = (0..pipeline_ids.len())
            .map(|_| "?")
            .collect::<Vec<_>>()
            .join(", ");
        let trace_sql = format!(
            "SELECT trace_id, pipeline_id, seq, plugin_id, patch_type, patch_data, created_at FROM traces WHERE pipeline_id IN ({pipeline_placeholders}) AND tenant_id = ? AND plugin_id NOT LIKE 'pipeline_%' ORDER BY pipeline_id, seq ASC"
        );
        let mut stmt = conn.prepare(&trace_sql)?;
        let mut params: Vec<&dyn rusqlite::ToSql> = pipeline_ids
            .iter()
            .map(|p| p as &dyn rusqlite::ToSql)
            .collect();
        params.push(&tenant_id);
        let traces = stmt.query_map(params.as_slice(), |row| {
            let plugin_id: String = row.get(3)?;
            let patch_type_str: String = row.get(4)?;
            let patch_data_str: String = row.get(5)?;
            Ok(TraceEntry {
                trace_id: row.get(0)?,
                pipeline_id: row.get(1)?,
                seq: row.get::<_, i64>(2)? as u32,
                plugin_id: plugin_id.clone(),
                patch_type: parse_patch_type(&patch_type_str, &plugin_id),
                patch_data: serde_json::from_str(&patch_data_str).map_err(|e| {
                    rusqlite::Error::FromSqlConversionFailure(
                        5,
                        rusqlite::types::Type::Text,
                        Box::new(e),
                    )
                })?,
                created_at: row.get(6)?,
            })
        })?;
        traces
            .into_iter()
            .collect::<Result<Vec<_>, _>>()
            .map_err(StorageError::from)
    }

    // ── runs/traces/blobs 热路径同步体 ─────────────────────────
    //
    // 以下六个同步体只该由 [`SqliteStore::blocking`] 在专用 DB 线程池内执行
    // （trait 面 async 包装统一派发）：在 tokio worker 上直接 conn.lock() 会与
    // 池内长事务竞争同一把连接锁，长查询期间可拖住 runtime worker 造成饥饿。
    // task_local 租户只在调用方 task 存在，由 async 包装在派发前读取后随闭包带入。

    fn get_run_inner(&self, run_id: &str, tenant_id: &str) -> Result<RunRecord, StorageError> {
        let conn = self.read_conn()?;
        // run_id 是 state 标量键：反查所属管道后合成运行投影
        let pipeline_id: Option<String> = conn
            .query_row(
                "SELECT pipeline_id FROM pipeline_state \
                 WHERE field_key = 'run_id' AND value = ?1 AND tenant_id = ?2 LIMIT 1",
                rusqlite::params![run_id, tenant_id],
                |row| row.get(0),
            )
            .optional()?;
        let Some(pipeline_id) = pipeline_id else {
            return Err(StorageError::NotFound(format!("run not found: {run_id}")));
        };
        load_run_projection(&conn, &pipeline_id, tenant_id)?
            .map(|p| p.into_run_record(tenant_id))
            .ok_or_else(|| StorageError::NotFound(format!("run not found: {run_id}")))
    }

    fn list_runs_by_pipeline_inner(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
    ) -> Result<Vec<RunRecord>, StorageError> {
        let conn = self.read_conn()?;
        // ADR 2026-09-18：每管道至多一条当前运行投影
        Ok(load_run_projection(&conn, pipeline_id, tenant_id)?
            .map(|p| p.into_run_record(tenant_id))
            .into_iter()
            .collect())
    }

    fn get_blob_inner(&self, blob_id: &str) -> Result<Vec<u8>, StorageError> {
        let conn = self.read_conn()?;
        let row = conn.query_row(
            "SELECT data FROM blobs WHERE blob_id = ?1",
            rusqlite::params![blob_id],
            |row| row.get::<_, Vec<u8>>(0),
        );
        match row {
            Ok(data) => Ok(data),
            Err(rusqlite::Error::QueryReturnedNoRows) => {
                Err(StorageError::NotFound(format!("blob not found: {blob_id}")))
            }
            Err(e) => Err(e.into()),
        }
    }

    fn append_trace_inner(&self, entry: TraceEntry, tenant_id: &str) -> Result<(), StorageError> {
        // 已删除管道写屏障：迟到轨迹不再落库。
        if crate::deleted_pipelines::is_deleted(&entry.pipeline_id) {
            return Ok(());
        }
        let conn = self.conn.lock();
        let patch_type_str = match entry.patch_type {
            PatchType::StateUpdate => "state_update",
            PatchType::RouteSignal => "route_signal",
            PatchType::Error => "error",
            PatchType::Lifecycle => "lifecycle",
            PatchType::Rollback => "rollback",
        };
        let patch_data_str = serde_json::to_string(&entry.patch_data)
            .expect("serde_json Value serialization is infallible");
        // 第五面活引用登记与 trace 落库同事务：账本引用一旦可读即受清扫保护，
        // 不存在「trace 已落、引用未登记」的清扫窗口。
        let blob_refs = collect_trace_blob_refs(&entry.patch_data);
        let tx = conn.unchecked_transaction()?;
        // seq 由存储层分配（MAX(seq)+1）：单写者连接锁内单调，日志末端即"当前位置"
        tx.execute(
            "INSERT INTO traces (trace_id, pipeline_id, seq, plugin_id, patch_type, patch_data, tenant_id, created_at) \
             VALUES (?1, ?2, (SELECT COALESCE(MAX(seq), -1) + 1 FROM traces WHERE pipeline_id = ?2 AND tenant_id = ?7), ?3, ?4, ?5, ?7, ?6)",
            rusqlite::params![
                entry.trace_id,
                entry.pipeline_id,
                entry.plugin_id,
                patch_type_str,
                patch_data_str,
                entry.created_at,
                tenant_id,
            ],
        )?;
        for blob_id in blob_refs {
            tx.execute(
                "INSERT OR IGNORE INTO trace_blob_refs (trace_id, blob_id) VALUES (?1, ?2)",
                rusqlite::params![entry.trace_id, blob_id],
            )?;
        }
        tx.commit()?;
        Ok(())
    }

    /// 运行状态簿记（pipeline 键）：写 run_status 投影，终态补 run_ended_at
    /// （非终态不写该键）。簿记不变量：running/suspended 行无 run_ended_at、
    /// 无本轮 run_stop_reason 署名——新 run 起步由 [`Self::record_run_start`]
    /// 清上一轮终点与署名，终态由收尾写面补写。
    ///
    /// api 挂起/恢复/停止/防御失败共用；引擎收尾走同一键（upsert_state_fields），
    /// 单键单写面——runs 表退役后不存在第二真值。
    pub fn set_run_status_projection(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        status: RunStatus,
    ) -> Result<(), StorageError> {
        let status_str = match status {
            RunStatus::Running => "running",
            RunStatus::Suspended => "suspended",
            RunStatus::Completed => "completed",
            RunStatus::Failed => "failed",
            RunStatus::Cancelled => "cancelled",
        };
        let now = chrono::Utc::now().to_rfc3339();
        let mut fields = serde_json::Map::new();
        fields.insert("run_status".into(), serde_json::json!(status_str));
        if matches!(
            status,
            RunStatus::Completed | RunStatus::Failed | RunStatus::Cancelled
        ) {
            fields.insert("run_ended_at".into(), serde_json::json!(now));
        }
        self.upsert_state_fields(pipeline_id, tenant_id, &fields)
    }

    /// 消费 refresh token jti（api auth D12 单次轮换的持久账本，跨重启判已消费）。
    ///
    /// 返回 true = 首次消费（token 有效）；false = 已消费过（旧值复用，调用方拒绝）。
    /// 写入时顺手清理保留窗口（`CONSUMED_REFRESH_JTI_TTL_SECS`，与 refresh token
    /// 有效期上限对齐）外的旧行。经 [`SqliteStore::with_conn`] 同步执行——消费点
    /// 是低频路径（每 token 至多一次），不入 DB 线程池。
    pub fn consume_refresh_jti(&self, jti: &str) -> Result<bool, StorageError> {
        self.with_conn(|conn| {
            let now = chrono::Utc::now().timestamp();
            conn.execute(
                "DELETE FROM consumed_refresh_jtis WHERE consumed_at < ?1",
                rusqlite::params![now - CONSUMED_REFRESH_JTI_TTL_SECS as i64],
            )?;
            let inserted = conn.execute(
                "INSERT OR IGNORE INTO consumed_refresh_jtis (jti, consumed_at) VALUES (?1, ?2)",
                rusqlite::params![jti, now],
            )?;
            Ok(inserted == 1)
        })
    }

    /// 从读连接池取一条连接（SELECT 类读路径专用）：池按需建连、guard Drop
    /// 自动归还。与写连接（`conn` 互斥锁）无任何互斥——WAL 下多读并行，2026-12-04
    /// 装机雪崩（读读互斥在单连接锁上排队、墙钟=排队者服务时间累加）的对症解
    /// （ADR 2026-12-04-kernel-storage-read-pool）。
    fn read_conn(&self) -> Result<ReadConnection, StorageError> {
        self.read_pool
            .get()
            .map_err(|e| StorageError::Database(format!("read pool checkout failed: {e}")))
    }

    /// 在锁内执行任意 SQLite 操作（统一数据接口 `/api/v1/db/*` 专用）。
    ///
    /// 暴露只读的 `&Connection` 给上层做表驱动动态访问（`sqlite_master` /
    /// `PRAGMA table_info` / 通用查询/CRUD）。不改变任何持久化语义——
    /// 只是连接访问的受控出口，DDL/迁移逻辑仍由本模块独占。
    ///
    /// 错误类型 `E` 由调用方决定（如 api 层的 `ApiError`），锁获取本身不失败。
    pub fn with_conn<T, E>(&self, f: impl FnOnce(&Connection) -> Result<T, E>) -> Result<T, E> {
        let conn = self.conn.lock();
        f(&conn)
    }

    /// 统一阻塞执行包装：参数先转为 owned 再随闭包移入固定长命 DB 线程池，
    /// 同步 `_inner` 方法在池内拿 `&SqliteStore` 执行，async 侧 await oneshot 回执。
    ///
    /// SqliteStore 用同步 rusqlite，trait 面 async 包装必须把阻塞调用移出
    /// async runtime 线程。用固定线程池而非阻塞池短命线程：每轮每查询换手
    /// 线程会让 mimalloc per-thread 堆随线程废弃滞留（空闲即销毁重建），
    /// 分配密集负载下内存随换手次数增长——固定线程复用同一堆，换手归零。
    /// 闭包内的同名词方法解析遵循固有方法优先。
    async fn blocking<F, T>(&self, f: F) -> Result<T, StorageError>
    where
        F: FnOnce(&Self) -> Result<T, StorageError> + Send + 'static,
        T: Send + 'static,
    {
        let this = self.clone();
        let (ack_tx, ack_rx) = tokio::sync::oneshot::channel();
        self.pool.dispatch(Box::new(move || {
            // 发送失败 = 调用侧 future 已被 drop（取消）：结果就地丢弃，
            // 与阻塞池任务完成后调用方不再等待的既有语义一致。
            let _ = ack_tx.send(f(&this));
        }))?;
        // 回执缺失 = 任务在产出结果前消亡（任务 panic 已被池隔离为 warn 留痕，
        // 展开时丢弃回执通道）——映射为错误，不让调用方悬挂。
        ack_rx.await.map_err(|_| {
            StorageError::Database(
                "db pool task ended without a receipt (task panicked)".to_string(),
            )
        })?
    }

    // ── 保留策略：traces 保留期 + blobs 孤儿清扫（ADR 2026-09-11）────────
    //
    // 账本域离线家政：traces 保留窗口外的行、不被 message_slots 引用的孤儿
    // blob，批量 DELETE 周期回收（内核启动后清一次 + 每 6h，接线见
    // agentos-kernel）。与 delete_pipelines_cascade（删除热路径）刻意分离——
    // blobs 是内容寻址去重存储，逐次删除时判定引用归属等于热路径写放大，
    // 孤儿统一留待清扫周期廉价回收。保留天数见 [`trace_retention_days`]。

    /// 删除 created_at 早于 cutoff 的 traces 行，返回删除行数（0 = 无过期行）。
    ///
    /// created_at 由写入方统一以 `chrono::Utc::now().to_rfc3339()`（UTC
    /// RFC3339）落库，cutoff 同格式化后字典序 = 时间序，无需日期解析函数。
    /// 按租户走 `idx_traces_tenant_created(tenant_id, created_at DESC)` 索引范围，
    /// 再按 `TRACE_PURGE_BATCH` 分批 DELETE、批间释放连接锁——无 tenant 前缀的
    /// 全局 `created_at < ?` 谓词用不上该索引，单条 DELETE 在千 MB 库上实测全表
    /// 扫描持锁 127s（2026-11-25 装机），认证/WS 等查询全排队。
    pub async fn purge_traces_older_than(
        &self,
        cutoff: chrono::DateTime<chrono::Utc>,
    ) -> Result<u64, StorageError> {
        let cutoff = cutoff.to_rfc3339();
        // 租户清单：索引前导列扫描，代价 O(租户数)。
        let tenants: Vec<String> = self
            .blocking(|this| {
                let conn = this.conn.lock();
                let mut stmt = conn.prepare("SELECT DISTINCT tenant_id FROM traces")?;
                let rows = stmt.query_map([], |row| row.get::<_, String>(0))?;
                let mut out = Vec::new();
                for row in rows {
                    out.push(row?);
                }
                Ok(out)
            })
            .await?;
        let mut total = 0u64;
        for tenant_id in tenants {
            loop {
                let tenant_batch = tenant_id.clone();
                let cutoff_batch = cutoff.clone();
                let deleted = self
                    .blocking(move |this| {
                        let conn = this.conn.lock();
                        let tx = conn.unchecked_transaction()?;
                        // 账本引用行与 trace 行同批同事务删：两次子查询在同一事务
                        // 内执行（traces 未变）选中同一批 trace_id。
                        tx.execute(
                            "DELETE FROM trace_blob_refs WHERE trace_id IN \
                             (SELECT trace_id FROM traces \
                              WHERE tenant_id = ?1 AND created_at < ?2 LIMIT ?3)",
                            rusqlite::params![tenant_batch, cutoff_batch, TRACE_PURGE_BATCH as i64],
                        )?;
                        let deleted = tx.execute(
                            "DELETE FROM traces WHERE trace_id IN \
                             (SELECT trace_id FROM traces \
                              WHERE tenant_id = ?1 AND created_at < ?2 LIMIT ?3)",
                            rusqlite::params![tenant_batch, cutoff_batch, TRACE_PURGE_BATCH as i64],
                        )?;
                        tx.commit()?;
                        Ok(deleted as u64)
                    })
                    .await?;
                total += deleted;
                if deleted < TRACE_PURGE_BATCH as u64 {
                    break;
                }
            }
        }
        Ok(total)
    }

    /// trace 账本引用回填是否完成（单行状态表；无行/进行中 = 未完成）。
    async fn blob_gc_backfill_done(&self) -> Result<bool, StorageError> {
        self.blocking(|this| {
            let conn = this.conn.lock();
            let done: Option<String> = conn
                .query_row(
                    "SELECT done_at FROM blob_gc_backfill WHERE id = 1",
                    [],
                    |r| r.get(0),
                )
                .optional()?
                .flatten();
            Ok(done.is_some())
        })
        .await
    }

    /// trace 账本 blob 引用一次性回填（分批、可续、幂等）：扫存量 traces 的
    /// `messages._ops` 提取 set op blob_id 写 `trace_blob_refs`。返回 true = 完成。
    /// 完成前 [`Self::purge_orphan_blobs`] / [`Self::reconcile_blob_gc_candidates`]
    /// 保守跳过——第五面不完整时删存量 blob 有误删账本引用风险。
    ///
    /// 游标按 trace_id 单调推进（单行状态表，批间提交）；回填开始后新 trace 由
    /// 写入点同事务登记，不依赖回填覆盖。损坏 patch_data 跳过并 warn（单行卡死
    /// 会让回填永不完成、GC 永久停摆）。
    pub async fn backfill_trace_blob_refs(&self) -> Result<bool, StorageError> {
        self.backfill_trace_blob_refs_bounded(
            TRACE_BLOB_REFS_BACKFILL_BATCH,
            TRACE_BLOB_REFS_BACKFILL_MAX_BATCHES,
        )
        .await
    }

    async fn backfill_trace_blob_refs_bounded(
        &self,
        batch: usize,
        max_batches: usize,
    ) -> Result<bool, StorageError> {
        // 状态行惰性建出：无行 = 未开始（游标空、未完成）。
        self.blocking(|this| {
            let conn = this.conn.lock();
            conn.execute(
                "INSERT OR IGNORE INTO blob_gc_backfill (id, last_trace_id, done_at) \
                 VALUES (1, '', NULL)",
                [],
            )?;
            Ok(())
        })
        .await?;
        for _ in 0..max_batches {
            let done = self
                .blocking(move |this| {
                    let conn = this.conn.lock();
                    let finished: Option<String> = conn
                        .query_row(
                            "SELECT done_at FROM blob_gc_backfill WHERE id = 1",
                            [],
                            |r| r.get(0),
                        )
                        .optional()?
                        .flatten();
                    if finished.is_some() {
                        return Ok(true);
                    }
                    let cursor: String = conn.query_row(
                        "SELECT last_trace_id FROM blob_gc_backfill WHERE id = 1",
                        [],
                        |r| r.get(0),
                    )?;
                    let rows: Vec<(String, String)> = {
                        let mut stmt = conn.prepare(
                            "SELECT trace_id, patch_data FROM traces \
                             WHERE trace_id > ?1 ORDER BY trace_id LIMIT ?2",
                        )?;
                        let mapped = stmt
                            .query_map(rusqlite::params![cursor, batch as i64], |r| {
                                Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
                            })?;
                        let mut out = Vec::new();
                        for row in mapped {
                            out.push(row?);
                        }
                        out
                    };
                    if rows.is_empty() {
                        conn.execute(
                            "UPDATE blob_gc_backfill SET done_at = \
                             strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id = 1",
                            [],
                        )?;
                        return Ok(true);
                    }
                    let tx = conn.unchecked_transaction()?;
                    for (trace_id, patch_data_str) in &rows {
                        let patch_data: serde_json::Value =
                            match serde_json::from_str(patch_data_str) {
                                Ok(v) => v,
                                Err(e) => {
                                    warn!(
                                        trace_id = %trace_id,
                                        error = %e,
                                        "trace 账本回填跳过损坏 patch_data"
                                    );
                                    continue;
                                }
                            };
                        for blob_id in collect_trace_blob_refs(&patch_data) {
                            tx.execute(
                                "INSERT OR IGNORE INTO trace_blob_refs (trace_id, blob_id) \
                                 VALUES (?1, ?2)",
                                rusqlite::params![trace_id, blob_id],
                            )?;
                        }
                    }
                    let last = rows.last().map(|(id, _)| id.clone()).unwrap_or_default();
                    tx.execute(
                        "UPDATE blob_gc_backfill SET last_trace_id = ?1 WHERE id = 1",
                        rusqlite::params![last],
                    )?;
                    let complete = rows.len() < batch;
                    if complete {
                        tx.execute(
                            "UPDATE blob_gc_backfill SET done_at = \
                             strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id = 1",
                            [],
                        )?;
                    }
                    tx.commit()?;
                    Ok(complete)
                })
                .await?;
            if done {
                return Ok(true);
            }
        }
        Ok(false)
    }

    /// 清扫孤儿 blobs：只复核候选集（引用删除点增量登记），删除确认无人引用
    /// 的 blob，返回删除行数。
    ///
    /// 活引用集 = message_slots.blob_id（消息全文）∪ message_segments.members_blob_id
    /// （段引用列表本体）∪ 各段 members_blob 解析出的成员 blob_id 集合（段成员与
    /// 槽位同 blob 去重，但槽位删除后段是唯一持有方）∪ pipeline_state 的
    /// blob_ref 行（state 大值 blob 化引用，ADR
    /// 2026-12-04-state-single-truth-checkpoint-demote）。四面一次性物化进临时表
    /// （成员 JSON 每段只解析一次），候选复核只做主键查找；候选按批删除、批间
    /// 释放连接锁（单连接互斥），启动就绪/认证等其它查询不被饿死。
    pub async fn purge_orphan_blobs(&self) -> Result<u64, StorageError> {
        if !self.blob_gc_backfill_done().await? {
            info!("trace 账本引用回填未完成：孤儿 blob 清扫保守跳过（下周期重试）");
            return Ok(0);
        }
        let live = format!(
            "tmp_blob_gc_live_{}_{}",
            std::process::id(),
            BLOB_GC_TEMP_SEQ.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        );
        let build = live.clone();
        let built = self
            .blocking(move |this| {
                let conn = this.conn.lock();
                Self::materialize_blob_gc_live_set(&conn, &build)
            })
            .await;
        let result = match built {
            Ok(()) => self.purge_blob_candidates_batched(&live).await,
            Err(e) => Err(e),
        };
        // 失败也必须收回临时表（连接是长生命周期的共享句柄）。
        let cleanup = live;
        let _ = self
            .blocking(move |this| {
                let conn = this.conn.lock();
                conn.execute_batch(&format!("DROP TABLE IF EXISTS {cleanup};"))?;
                Ok(())
            })
            .await;
        result
    }

    /// 五面活引用集物化进临时表：purge 复核与对账登记共用同一 SQL（不复制粘贴）。
    /// 第五面 = trace 账本引用（`trace_blob_refs`，回填完成前清扫面保守跳过，
    /// 见 [`Self::blob_gc_backfill_done`]）。
    fn materialize_blob_gc_live_set(
        conn: &Connection,
        live_table: &str,
    ) -> Result<(), StorageError> {
        conn.execute_batch(&format!(
            "CREATE TEMP TABLE {live_table} (blob_id TEXT PRIMARY KEY);\
             INSERT OR IGNORE INTO {live_table} (blob_id) \
               SELECT blob_id FROM message_slots WHERE blob_id IS NOT NULL;\
             INSERT OR IGNORE INTO {live_table} (blob_id) \
               SELECT members_blob_id FROM message_segments \
               WHERE members_blob_id IS NOT NULL;\
             INSERT OR IGNORE INTO {live_table} (blob_id) \
               SELECT value FROM pipeline_state WHERE value_kind = 'blob_ref';\
             INSERT OR IGNORE INTO {live_table} (blob_id) \
               SELECT je.value FROM message_segments ms \
               JOIN blobs mb ON mb.blob_id = ms.members_blob_id \
               JOIN json_each(CAST(mb.data AS TEXT)) je \
               WHERE je.value IS NOT NULL;\
             INSERT OR IGNORE INTO {live_table} (blob_id) \
               SELECT DISTINCT blob_id FROM trace_blob_refs;"
        ))?;
        Ok(())
    }

    /// 周期性全量对账（只登记不直删）：按 blobs 主键游标分批扫描，把「不在四面
    /// 活引用集」且过宽限期（[`BLOB_GC_RECONCILE_GRACE_SECS`]）的 blob 登记进
    /// 候选；删除仍走 [`Self::purge_orphan_blobs`] 的既有候选复核通路——登记与
    /// 复核之间的引用变化由复核面兜住，对账自身绝不删行。挂周期家政 tick
    /// （不进启动关键路径），批间释放连接锁、单轮批数上限。返回本轮新登记数。
    ///
    /// 游标是**单轮内**游标：跨轮从头幂等重扫（登记是 INSERT OR IGNORE，已
    /// 登记窗口零新登记）；孤儿存量随轮次推进依赖同 tick 内复核删除把已收编
    /// blob 移出 blobs 表（登记→删除→扫描窗口前进）。
    pub async fn reconcile_blob_gc_candidates(&self) -> Result<u64, StorageError> {
        self.reconcile_blob_gc_candidates_bounded(
            BLOB_GC_RECONCILE_BATCH,
            BLOB_GC_RECONCILE_MAX_BATCHES,
        )
        .await
    }

    /// 对账体（批大小与批数上限参数化，供有界测试）。
    async fn reconcile_blob_gc_candidates_bounded(
        &self,
        batch: usize,
        max_batches: usize,
    ) -> Result<u64, StorageError> {
        if !self.blob_gc_backfill_done().await? {
            info!("trace 账本引用回填未完成：孤儿 blob 对账保守跳过（下周期重试）");
            return Ok(0);
        }
        let live = format!(
            "tmp_blob_gc_live_{}_{}",
            std::process::id(),
            BLOB_GC_TEMP_SEQ.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        );
        let cutoff = (chrono::Utc::now() - chrono::Duration::seconds(BLOB_GC_RECONCILE_GRACE_SECS))
            .to_rfc3339();
        let build = live.clone();
        self.blocking(move |this| {
            let conn = this.conn.lock();
            Self::materialize_blob_gc_live_set(&conn, &build)
        })
        .await?;
        let mut total = 0u64;
        let mut cursor = String::new();
        for _ in 0..max_batches {
            let live_ref = live.clone();
            let cur = cursor.clone();
            let cutoff_ref = cutoff.clone();
            let (taken, registered, last) = self
                .blocking(move |this| {
                    let conn = this.conn.lock();
                    // 窗口两语句在同一锁内执行：主键序确定，同见同一窗口。
                    let (taken, last): (i64, String) = conn.query_row(
                        "SELECT COUNT(*), COALESCE(MAX(blob_id),'') FROM \
                         (SELECT blob_id FROM blobs WHERE blob_id > ?1 \
                          ORDER BY blob_id LIMIT ?2)",
                        rusqlite::params![cur, batch as i64],
                        |r| Ok((r.get(0)?, r.get(1)?)),
                    )?;
                    if taken == 0 {
                        return Ok((0usize, 0u64, String::new()));
                    }
                    let registered = conn.execute(
                        &format!(
                            "INSERT OR IGNORE INTO blob_gc_candidates (blob_id, marked_at) \
                             SELECT blob_id, strftime('%Y-%m-%dT%H:%M:%fZ','now') FROM blobs \
                             WHERE blob_id IN (SELECT blob_id FROM blobs \
                               WHERE blob_id > ?1 ORDER BY blob_id LIMIT ?2) \
                               AND created_at < ?3 \
                               AND NOT EXISTS \
                                 (SELECT 1 FROM {live_ref} l WHERE l.blob_id = blobs.blob_id)"
                        ),
                        rusqlite::params![cur, batch as i64, cutoff_ref],
                    )?;
                    Ok((taken as usize, registered as u64, last))
                })
                .await?;
            total += registered;
            if taken == 0 {
                break;
            }
            cursor = last;
            if taken < batch {
                break;
            }
        }
        let cleanup = live;
        let _ = self
            .blocking(move |this| {
                let conn = this.conn.lock();
                conn.execute_batch(&format!("DROP TABLE IF EXISTS {cleanup};"))?;
                Ok(())
            })
            .await;
        Ok(total)
    }

    /// 按批复核并删除候选孤儿，批间释放连接锁；返回实删行数。
    async fn purge_blob_candidates_batched(&self, live_table: &str) -> Result<u64, StorageError> {
        let mut total = 0u64;
        loop {
            let live = live_table.to_string();
            let (taken, deleted) = self
                .blocking(move |this| {
                    let conn = this.conn.lock();
                    let tx = conn.unchecked_transaction()?;
                    tx.execute_batch(
                        "CREATE TEMP TABLE IF NOT EXISTS tmp_blob_gc_batch \
                           (blob_id TEXT PRIMARY KEY);\
                         DELETE FROM tmp_blob_gc_batch;",
                    )?;
                    let taken = tx.execute(
                        "INSERT OR IGNORE INTO tmp_blob_gc_batch (blob_id) \
                         SELECT blob_id FROM blob_gc_candidates LIMIT ?1",
                        rusqlite::params![BLOB_GC_BATCH as i64],
                    )?;
                    let deleted = tx.execute(
                        &format!(
                            "DELETE FROM blobs WHERE blob_id IN (\
                               SELECT b.blob_id FROM tmp_blob_gc_batch b \
                               WHERE NOT EXISTS \
                                 (SELECT 1 FROM {live} l WHERE l.blob_id = b.blob_id))"
                        ),
                        [],
                    )?;
                    tx.execute(
                        "DELETE FROM blob_gc_candidates WHERE blob_id IN \
                           (SELECT blob_id FROM tmp_blob_gc_batch)",
                        [],
                    )?;
                    tx.commit()?;
                    Ok((taken as u64, deleted as u64))
                })
                .await?;
            total += deleted;
            if taken < BLOB_GC_BATCH as u64 {
                break;
            }
        }
        Ok(total)
    }

    /// 启动对账（state 真值面统一，ADR
    /// 2026-12-04-state-single-truth-checkpoint-demote）：存量行身份键补齐 +
    /// legacy 快照漂移审计（fail-loud）。
    ///
    /// 1. **身份键补齐**（一次性迁移，选启动对账而非脚本：内核启动即自动覆盖
    ///    全部存量部署，无人工步骤、失败可重试、与 reap_orphan_runs 同属启动
    ///    家政；身份键小值直补，大值不迁移——「如实缺键降级可接受」）：对已有
    ///    pipeline_state 行但缺身份键的管道——`session_id` ←
    ///    pipeline_sessions.thread_id；`user_id` / `context.session_id` /
    ///    `context.task_id` ← 最近 legacy checkpoint 的同名键（无 checkpoint 则
    ///    跳过该键）；`pipeline_id` ← 自身。只补已有行（checkpoint-only 无行
    ///    管道属过期幽灵数据，不造行）。值域护栏：只接受非空字符串且 ≤512 字节
    ///    （身份键天然小值，防意外大值塞行）。
    /// 2. **legacy 漂移审计**：最近快照缺 `ckpt_truth_src` 标记（旧格式 = 引擎
    ///    内存序列化时代产物）的管道，按键集审计「checkpoint 有、表行无」的
    ///    漂移（剥信封键/`_`键/VOLATILE_RUN_KEYS/messages）——漂移属预期
    ///    legacy 尾巴（大值执行态键声明不迁移），但必须 fail-loud 可观测，
    ///    不静默。新格式快照（同事务表行快照）由构造保证不变量，不复审。
    ///
    /// 审计有每启动批次上限（[`STATE_TRUTH_AUDIT_BATCH`]），游标按
    /// (pipeline_id, tenant_id) 键集跨启动轮转推进（`boot_audit_cursor` 单行表
    /// 持久化）：每批成本不随存量增长，全体存量轮完即回卷从头复审（幂等）；
    /// 本方法直接在调用线程跑（同步 SQLite 专属方法，与 reap_orphan_runs
    /// 同类），由 boot stage 调用。
    pub fn reconcile_state_truth_at_boot(&self) -> Result<StateTruthReconcileReport, StorageError> {
        let conn = self.conn.lock();
        let mut report = StateTruthReconcileReport::default();

        // ── 1. 身份键补齐 ──
        // 候选：任一身份键缺席的 (pipeline, tenant)（pipeline_state 行在位即有表行）。
        let mut stmt = conn.prepare(
            "SELECT DISTINCT s.pipeline_id, s.tenant_id FROM pipeline_state s \
             WHERE NOT EXISTS (SELECT 1 FROM pipeline_state x \
                               WHERE x.pipeline_id=s.pipeline_id AND x.tenant_id=s.tenant_id \
                                 AND x.field_key='session_id') \
               OR NOT EXISTS (SELECT 1 FROM pipeline_state x \
                              WHERE x.pipeline_id=s.pipeline_id AND x.tenant_id=s.tenant_id \
                                AND x.field_key='user_id') \
               OR NOT EXISTS (SELECT 1 FROM pipeline_state x \
                              WHERE x.pipeline_id=s.pipeline_id AND x.tenant_id=s.tenant_id \
                                AND x.field_key='context.session_id') \
               OR NOT EXISTS (SELECT 1 FROM pipeline_state x \
                              WHERE x.pipeline_id=s.pipeline_id AND x.tenant_id=s.tenant_id \
                                AND x.field_key='context.task_id') \
               OR NOT EXISTS (SELECT 1 FROM pipeline_state x \
                              WHERE x.pipeline_id=s.pipeline_id AND x.tenant_id=s.tenant_id \
                                AND x.field_key='pipeline_id') \
             LIMIT ?1",
        )?;
        let candidates: Vec<(String, String)> = stmt
            .query_map(
                rusqlite::params![STATE_TRUTH_BACKFILL_BATCH as i64],
                |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
            )?
            .collect::<Result<Vec<_>, _>>()?;
        drop(stmt);

        for (pipeline_id, tenant_id) in &candidates {
            // 表行现有键集（决定补哪些；只补缺键，不覆盖已有值）。
            let mut key_stmt = conn.prepare(
                "SELECT field_key FROM pipeline_state WHERE pipeline_id=?1 AND tenant_id=?2",
            )?;
            let existing: std::collections::HashSet<String> = key_stmt
                .query_map(rusqlite::params![pipeline_id, tenant_id], |row| {
                    row.get::<_, String>(0)
                })?
                .collect::<Result<std::collections::HashSet<_>, _>>()?;
            drop(key_stmt);

            // 最近 legacy checkpoint 的身份键值（json_extract 定点抽取，不整行出库）。
            let ckpt_val = |path: &str| -> Result<Option<String>, StorageError> {
                // typeof(json_extract) 定点验型：只接受字符串身份值（数字/布尔
                // 等非文本值如实缺键——塞行防护，不 cast 硬转）。
                conn.query_row(
                    "SELECT json_extract(state_json, ?3) \
                     FROM pipeline_checkpoints \
                     WHERE pipeline_id=?1 AND tenant_id=?2 \
                       AND typeof(json_extract(state_json, ?3)) = 'text' \
                     ORDER BY step_no DESC LIMIT 1",
                    rusqlite::params![pipeline_id, tenant_id, path],
                    |row| row.get::<_, Option<String>>(0),
                )
                .optional()
                .map_err(StorageError::from)
                .map(|v| v.flatten())
            };
            let session_from_map: Option<String> = conn
                .query_row(
                    "SELECT thread_id FROM pipeline_sessions \
                     WHERE pipeline_id=?1 AND tenant_id=?2 LIMIT 1",
                    rusqlite::params![pipeline_id, tenant_id],
                    |row| row.get::<_, Option<String>>(0),
                )
                .optional()
                .map_err(StorageError::from)
                .map(|v| v.flatten())?;

            let mut fields = serde_json::Map::new();
            let mut backfilled = 0usize;
            for key in IDENTITY_STATE_KEYS {
                if existing.contains(*key) {
                    continue;
                }
                let value: Option<String> = match *key {
                    // pipeline_id 身份锚 = 行归属本身，恒可补。
                    "pipeline_id" => Some(pipeline_id.clone()),
                    // session_id：pipeline_sessions 映射表权威（thread_id 即会话锚）。
                    "session_id" => session_from_map.clone(),
                    // context.session_id：checkpoint 优先，回退会话映射同值。
                    "context.session_id" => {
                        ckpt_val("$.\"context.session_id\"")?.or_else(|| session_from_map.clone())
                    }
                    // user_id / context.task_id：仅 checkpoint 有则补（无档如实缺）。
                    "user_id" => ckpt_val("$.\"user_id\"")?,
                    "context.task_id" => ckpt_val("$.\"context.task_id\"")?,
                    other => {
                        debug_assert!(false, "未登记身份键: {other}");
                        None
                    }
                };
                // 值域护栏：非空字符串 ≤512 字节（身份键天然小值）。
                if let Some(v) =
                    value.filter(|v| !v.is_empty() && v.len() <= STATE_IDENTITY_VALUE_MAX_BYTES)
                {
                    fields.insert((*key).to_string(), serde_json::Value::String(v));
                    backfilled += 1;
                }
            }
            if !fields.is_empty() {
                let tx = conn.unchecked_transaction()?;
                Self::upsert_state_fields_tx(&tx, pipeline_id, tenant_id, &fields, &[])?;
                tx.commit()?;
                report.identity_backfilled_pipelines += 1;
                report.identity_keys_backfilled += backfilled;
            }
        }
        if report.identity_backfilled_pipelines > 0 {
            info!(
                pipelines = report.identity_backfilled_pipelines,
                keys = report.identity_keys_backfilled,
                "启动对账：存量行身份键补齐完成（session_id/user_id/context.* 家族）"
            );
        }

        // ── 2. legacy 漂移审计（fail-loud，键集游标轮转续审）──
        Self::audit_legacy_drift_with_cursor(&conn, &mut report)?;
        Ok(report)
    }

    /// legacy 漂移审计段（fail-loud，键集游标轮转续审）。legacy = 最近快照缺
    /// ckpt_truth_src 标记；只审计有表行者。游标 = 上批审计到的最后一个
    /// (pipeline_id, tenant_id)（`boot_audit_cursor` 单行表持久化，无行 = 从头）：
    /// 每启动至多一批（成本与存量无关），取满批次且其后仍有行则推进到本批末键；
    /// 尾部扫尽即删行回卷，下批从头复审（幂等）——存量全体跨启动逐步轮转覆盖，
    /// 不再固定审同一批。
    fn audit_legacy_drift_with_cursor(
        conn: &Connection,
        report: &mut StateTruthReconcileReport,
    ) -> Result<(), StorageError> {
        let audit_cursor: Option<(String, String)> = conn
            .query_row(
                "SELECT last_pipeline_id, last_tenant_id FROM boot_audit_cursor WHERE id = 1",
                [],
                |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
            )
            .optional()?;
        let mut legacy_stmt = conn.prepare(
            "SELECT c.pipeline_id, c.tenant_id, c.state_json FROM pipeline_checkpoints c \
             WHERE c.step_no = (SELECT MAX(step_no) FROM pipeline_checkpoints c2 \
                                WHERE c2.pipeline_id=c.pipeline_id AND c2.tenant_id=c.tenant_id) \
               AND json_extract(c.state_json, '$.ckpt_truth_src') IS NULL \
               AND EXISTS (SELECT 1 FROM pipeline_state s \
                           WHERE s.pipeline_id=c.pipeline_id AND s.tenant_id=c.tenant_id) \
               AND (c.pipeline_id, c.tenant_id) > (?1, ?2) \
             ORDER BY c.pipeline_id, c.tenant_id \
             LIMIT ?3",
        )?;
        let legacy_rows: Vec<(String, String, String)> = legacy_stmt
            .query_map(
                rusqlite::params![
                    audit_cursor.as_ref().map(|(p, _)| p.as_str()).unwrap_or(""),
                    audit_cursor.as_ref().map(|(_, t)| t.as_str()).unwrap_or(""),
                    (STATE_TRUTH_AUDIT_BATCH + 1) as i64
                ],
                |row| {
                    Ok((
                        row.get::<_, String>(0)?,
                        row.get::<_, String>(1)?,
                        row.get::<_, String>(2)?,
                    ))
                },
            )?
            .collect::<Result<Vec<_>, _>>()?;
        drop(legacy_stmt);
        report.legacy_total = legacy_rows.len();
        let audited_len = legacy_rows.len().min(STATE_TRUTH_AUDIT_BATCH);
        let audited = &legacy_rows[..audited_len];
        report.legacy_scanned = audited.len();
        // 游标落库（与审计读同连接）：取满批次且其后仍有行 → 推进本批末键；
        // 否则尾部已扫尽 → 删行回卷（下批从头）。
        if legacy_rows.len() > STATE_TRUTH_AUDIT_BATCH {
            let last = &legacy_rows[STATE_TRUTH_AUDIT_BATCH - 1];
            conn.execute(
                "INSERT INTO boot_audit_cursor (id, last_pipeline_id, last_tenant_id) \
                 VALUES (1, ?1, ?2) \
                 ON CONFLICT(id) DO UPDATE SET \
                   last_pipeline_id=excluded.last_pipeline_id, \
                   last_tenant_id=excluded.last_tenant_id",
                rusqlite::params![last.0, last.1],
            )?;
        } else {
            conn.execute("DELETE FROM boot_audit_cursor WHERE id = 1", [])?;
        }

        let exempt: std::collections::HashSet<&str> = CHECKPOINT_ENVELOPE_KEYS
            .iter()
            .copied()
            .chain(VOLATILE_RUN_KEYS.iter().copied())
            .chain(std::iter::once("messages"))
            .collect();

        for (pipeline_id, tenant_id, state_json) in audited {
            let ckpt: serde_json::Value = match serde_json::from_str(state_json) {
                Ok(v) => v,
                Err(_) => {
                    // 快照损坏按漂移暴露（不静默），样本标注损坏。
                    report.legacy_drift_pipelines += 1;
                    report
                        .drift_samples
                        .push(format!("{pipeline_id}::<snapshot_corrupted>"));
                    continue;
                }
            };
            let Some(ckpt_obj) = ckpt.as_object() else {
                continue;
            };
            let mut key_stmt = conn.prepare(
                "SELECT field_key FROM pipeline_state WHERE pipeline_id=?1 AND tenant_id=?2",
            )?;
            let row_keys: std::collections::HashSet<String> = key_stmt
                .query_map(rusqlite::params![pipeline_id, tenant_id], |row| {
                    row.get::<_, String>(0)
                })?
                .collect::<Result<std::collections::HashSet<_>, _>>()?;
            drop(key_stmt);
            let mut drifted = 0usize;
            for k in ckpt_obj.keys() {
                if exempt.contains(k.as_str()) || k.starts_with('_') {
                    continue;
                }
                if !row_keys.contains(k) {
                    drifted += 1;
                    if report.drift_samples.len() < STATE_TRUTH_DRIFT_SAMPLE_MAX {
                        report.drift_samples.push(format!("{pipeline_id}::{k}"));
                    }
                }
            }
            if drifted > 0 {
                report.legacy_drift_pipelines += 1;
                report.drift_key_total += drifted;
            }
        }
        if report.legacy_drift_pipelines > 0 {
            error!(
                pipelines = report.legacy_drift_pipelines,
                keys = report.drift_key_total,
                scanned = report.legacy_scanned,
                total = report.legacy_total,
                samples = ?report.drift_samples,
                "启动对账发现 legacy checkpoint 漂移（checkpoint 有、表行无）：\
                 属旧格式快照与表行写面的预期存量差异，不迁移（大值执行态键声明降级）；\
                 若新格式快照（ckpt_truth_src=table_row）出现同类漂移 = 写面 bug，须上报"
            );
        }
        if report.legacy_total > report.legacy_scanned {
            info!(
                pending = report.legacy_total - report.legacy_scanned,
                "启动对账：legacy 快照审计本批未扫完，游标已推进、下次启动续审（全体轮完回卷复审）"
            );
        }
        Ok(())
    }
}

/// 按 thread 收集会话关联的 pipeline_id 去重集合：`pipeline_sessions` 映射表
/// 为主，`sessions.pipeline_ids`（JSON 文本）兜底补全——防映射表未落行时漏掉
/// 主管道。读路径/删除路径共用。
fn pipeline_ids_for_thread(
    conn: &rusqlite::Connection,
    thread_id: &str,
    tenant_id: &str,
) -> Result<Vec<String>, StorageError> {
    let mut pipeline_ids: Vec<String> = Vec::new();
    {
        let mut stmt = conn.prepare(
            "SELECT pipeline_id FROM pipeline_sessions WHERE thread_id = ?1 AND tenant_id = ?2",
        )?;
        let rows = stmt.query_map(rusqlite::params![thread_id, tenant_id], |row| {
            row.get::<_, String>(0)
        })?;
        for r in rows {
            let pid = r?;
            if !pipeline_ids.contains(&pid) {
                pipeline_ids.push(pid);
            }
        }
    }
    // 兜底：从 sessions.pipeline_ids (JSON) 补全主管道 id
    let session_row: Option<(Option<String>,)> = conn
        .query_row(
            "SELECT pipeline_ids FROM sessions WHERE thread_id = ?1 AND tenant_id = ?2",
            rusqlite::params![thread_id, tenant_id],
            |row| Ok((row.get::<_, Option<String>>(0)?,)),
        )
        .optional()?;
    if let Some((Some(json),)) = session_row {
        let list = serde_json::from_str::<Vec<String>>(&json).map_err(|e| {
            StorageError::Serialization(format!("session {thread_id} pipeline_ids: {e}"))
        })?;
        for pid in list {
            if !pid.is_empty() && !pipeline_ids.contains(&pid) {
                pipeline_ids.push(pid);
            }
        }
    }
    Ok(pipeline_ids)
}

/// 沿血缘 `lineage.parent_pipeline_id`（子→父指针）收集根管道集的全部后代
/// 任务管道，BFS 逐层展开（防环 visited）。返回不含 roots 自身、按发现序排列。
///
/// 向下引用两类（都属于"下级执行管道"）：
/// - `lineage.parent_pipeline_id`：子任务出生血缘（子管道行指向父管道）；
/// - `task.owned.<child_id>.<field>`：提交者/父管道持有的子管道登记键——
///   review 等以 `lineage.root` 根形式出生、不挂父血缘的派生管道，只靠它
///   声明归属；不折算这类引用，删会话/任务后它们整条留成孤儿。
///
/// 删除面专用：子任务管道出生落自环 pipeline_sessions 绑定（thread=自身 id，
/// sessions 表无行），不属于任何被删会话——删除清单不沿引用补全就会整链漏删
/// （state/绑定残留，管理页幽灵条目）。标量值 str 原文存储，解析失败按原值兜底
/// （兼容 JSON 编码壳的过渡残留）。非管道实体（如项目节点）的 owned 键同样
/// 进入清单：按 id 删除对无数据者天然幂等。
fn descendant_pipeline_ids(
    conn: &rusqlite::Connection,
    roots: &[String],
    tenant_id: &str,
) -> Result<Vec<String>, StorageError> {
    if roots.is_empty() {
        return Ok(Vec::new());
    }
    let mut stmt = conn.prepare(
        "SELECT pipeline_id, field_key, value FROM pipeline_state \
         WHERE tenant_id = ?1 \
           AND (field_key = 'lineage.parent_pipeline_id' OR field_key LIKE 'task.owned.%')",
    )?;
    let rows = stmt.query_map(rusqlite::params![tenant_id], |row| {
        Ok((
            row.get::<_, String>(0)?,
            row.get::<_, String>(1)?,
            row.get::<_, String>(2)?,
        ))
    })?;
    let mut children_by_owner: std::collections::HashMap<String, Vec<String>> =
        std::collections::HashMap::new();
    for r in rows {
        let (holder, key, raw) = r?;
        if key == "lineage.parent_pipeline_id" {
            let parent: String = serde_json::from_str(&raw).unwrap_or_else(|_| raw.clone());
            if !parent.is_empty() {
                children_by_owner.entry(parent).or_default().push(holder);
            }
        } else if let Some(child) = key
            .strip_prefix("task.owned.")
            .and_then(|rest| rest.split('.').next())
            .filter(|id| !id.is_empty())
        {
            children_by_owner
                .entry(holder)
                .or_default()
                .push(child.to_string());
        }
    }
    let mut out: Vec<String> = Vec::new();
    let mut seen: std::collections::HashSet<String> = roots.iter().cloned().collect();
    let mut frontier: Vec<String> = roots.to_vec();
    while let Some(pid) = frontier.pop() {
        if let Some(children) = children_by_owner.get(&pid) {
            for child in children {
                if seen.insert(child.clone()) {
                    out.push(child.clone());
                    frontier.push(child.clone());
                }
            }
        }
    }
    Ok(out)
}

/// 池任务：自带回执通道的闭包（调用侧 [`SqliteStore::blocking`] 打包 oneshot
/// Sender，闭包执行完把结果发回 async 侧）。
type DbJob = Box<dyn FnOnce() + Send + 'static>;

/// 多工作线程共享的任务队列接收端（取任务串行化，执行在锁外）。
type DbJobQueue = Mutex<std::sync::mpsc::Receiver<DbJob>>;

/// 工作线程主循环：从共享队列竞争取任务执行，直到队列关闭且排空。
fn db_pool_worker_loop(queue: Arc<DbJobQueue>) {
    loop {
        // 锁只护取任务；Guard 在语句末释放，任务执行不持锁。
        let job = queue.lock().recv();
        match job {
            Ok(job) => {
                // panic 隔离：单个任务 panic 不许打死长命线程（池容量恒定，
                // 与原阻塞池 per-task 隔离等价）；回执通道随展开丢弃，
                // async 侧据此收到错误而非悬挂。
                if std::panic::catch_unwind(std::panic::AssertUnwindSafe(job)).is_err() {
                    warn!("db pool task panicked; worker thread survives");
                }
            }
            // 发送端全部关闭（池已 Drop）且队列已排空：长命线程自然退出。
            Err(_) => break,
        }
    }
}

/// DB 专用池线程数 env 旋钮解析：`AGENTOS_DB_POOL_THREADS` 显式正值生效；
/// 未设 / 0 / 非法回落 [`DedicatedDbPool::WORKER_THREADS`]（4，配置项非开关
/// fail-soft；⑬ 线程/池裁定 2026-12-10「必须环境变量、负载大可调大」，默认值
/// 暂不动，阶段 B env 扫参后再定）。env 只在启动读（建池时），重启生效。
/// 注意调大该值不增 SQLite 并行度（单写连接 Mutex 后串行），只增并行派发与
/// 抗个别任务阻塞能力；内存代价每线程一份 per-thread 堆底座。
fn resolve_db_pool_worker_threads() -> usize {
    std::env::var("AGENTOS_DB_POOL_THREADS")
        .ok()
        .and_then(|v| v.trim().parse::<usize>().ok())
        .filter(|&n| n > 0)
        .unwrap_or(DedicatedDbPool::WORKER_THREADS)
}

/// 固定长命 DB 工作线程池（SqliteStore 的专属执行域）。
///
/// 为什么固定线程：async 面的同步 rusqlite 调用若经阻塞池（spawn_blocking）
/// 执行，每轮每查询可能落在不同短命线程上——池空闲即销毁线程、新任务再建，
/// mimalloc 的 per-thread 堆随线程废弃滞留不归还，分配密集负载下内存随线程
/// 换手次数增长（同负载背靠背轮次 3 倍实证）。固定 4 条长命线程 + 任务队列：
/// 线程与 store 同寿命，per-thread 堆持续复用不废弃，线程换手归零。
///
/// 生命周期契约：
/// - 随 [`SqliteStore`] 创建而启动，clone 共享同一池（Arc 计数）；
/// - 随最后一份 store 消亡（本池 Drop → 发送端关闭）而关停——std mpsc 保证
///   工作线程先排空已入队任务再退出，关停不丢任务；
/// - 线程 detach、不 join：任务闭包本身持有 store clone（含本池 Arc），最后
///   一份 Arc 可能在工作线程上随闭包 Drop，此时 join 自身会死锁。
struct DedicatedDbPool {
    /// 任务队列发送端（有界）。Drop 本字段即触发关停（channel 关闭 → 线程
    /// 排空后退出）。
    tx: std::sync::mpsc::SyncSender<DbJob>,
    /// 队列满触发背压（dispatch 阻塞）的累计次数：过载可观测，不静默。
    blocked_dispatches: std::sync::atomic::AtomicU64,
}

impl DedicatedDbPool {
    /// 长命工作线程数。单连接在 Mutex 后串行执行，多线程用于并行派发与
    /// 抗个别任务阻塞（维持与原阻塞池相当的并发上限）。运行期生效值经
    /// [`resolve_db_pool_worker_threads`]（env `AGENTOS_DB_POOL_THREADS`
    /// 可调，⑬ 线程/池裁定 2026-12-10，默认值暂不动）。
    const WORKER_THREADS: usize = 4;

    /// 队列容量（有界）：DB 过载时 dispatch 阻塞等待（背压传导到调用方），
    /// 不再无界积压闭包——待执行任务内存上限恒为容量 × 单闭包大小。
    const QUEUE_CAPACITY: usize = 1024;

    fn spawn() -> Result<Self, StorageError> {
        Self::spawn_with(resolve_db_pool_worker_threads(), Self::QUEUE_CAPACITY)
    }

    /// 以指定线程数/队列容量启动（生产用 [`Self::spawn`] 常量；测试注入
    /// 小容量以确定性触发背压路径）。
    fn spawn_with(worker_threads: usize, queue_capacity: usize) -> Result<Self, StorageError> {
        let (tx, rx) = std::sync::mpsc::sync_channel::<DbJob>(queue_capacity);
        let queue = Arc::new(DbJobQueue::new(rx));
        for i in 0..worker_threads {
            let queue = Arc::clone(&queue);
            std::thread::Builder::new()
                .name(format!("agentos-db-pool-{i}"))
                .spawn(move || db_pool_worker_loop(queue))
                .map_err(|e| StorageError::Database(format!("spawn db pool worker: {e}")))?;
        }
        Ok(Self {
            tx,
            blocked_dispatches: std::sync::atomic::AtomicU64::new(0),
        })
    }

    /// 入队一个任务。队列满即阻塞派发方（背压，warn 计数留痕不静默）；
    /// 池已关停（Drop）后拒绝并返回错误，不再接受新任务。
    fn dispatch(&self, job: DbJob) -> Result<(), StorageError> {
        match self.tx.try_send(job) {
            Ok(()) => Ok(()),
            Err(std::sync::mpsc::TrySendError::Full(job)) => {
                let blocked = self
                    .blocked_dispatches
                    .fetch_add(1, std::sync::atomic::Ordering::Relaxed)
                    + 1;
                warn!(
                    blocked_dispatches = blocked,
                    "db queue full; dispatch blocking (backpressure)"
                );
                self.tx.send(job).map_err(|_| {
                    StorageError::Database("db worker pool shut down; task rejected".to_string())
                })
            }
            Err(std::sync::mpsc::TrySendError::Disconnected(_)) => Err(StorageError::Database(
                "db worker pool shut down; task rejected".to_string(),
            )),
        }
    }
}

#[async_trait]
impl StorageBackend for SqliteStore {
    // 热路径方法（get_run/list_runs_by_pipeline/get_blob/append_trace/
    // record_run_start）统一经 blocking() 派发专用 DB 线程池，
    // 不在 tokio worker 上直接 conn.lock()（同步体见固有 impl 的 *_inner）。

    async fn get_run(&self, run_id: &str) -> Result<RunRecord, StorageError> {
        // task_local 租户只在调用方 task 存在（池线程无 task_local）：
        // 必须在派发前读取，随闭包带入池内。
        let tenant_id = agentos_tenant::current_or_default("default").tenant_id;
        let run_id = run_id.to_string();
        self.blocking(move |this| this.get_run_inner(&run_id, &tenant_id))
            .await
    }

    async fn record_run_start(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        run_id: &str,
        config_hash: &str,
        started_at: &str,
    ) -> Result<(), StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        let run_id = run_id.to_string();
        let config_hash = config_hash.to_string();
        let started_at = started_at.to_string();
        self.blocking(move |this| {
            this.record_run_start(&pipeline_id, &tenant_id, &run_id, &config_hash, &started_at)
        })
        .await
    }

    async fn consume_pending_cancel(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
    ) -> Result<bool, StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        self.blocking(move |this| this.consume_pending_cancel(&pipeline_id, &tenant_id))
            .await
    }

    /// 管道运行快照列表（trait 面）：委托 list_pipelines_inner（同 HTTP /pipelines/runs）。
    async fn list_pipelines(
        &self,
        tenant_id: &str,
        status: Option<&str>,
        limit: u32,
    ) -> Result<Vec<PipelineRunInfo>, StorageError> {
        self.list_pipelines_inner(tenant_id, status, limit)
    }

    async fn list_runs_by_pipeline(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
    ) -> Result<Vec<RunRecord>, StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        self.blocking(move |this| this.list_runs_by_pipeline_inner(&pipeline_id, &tenant_id))
            .await
    }

    async fn get_messages_by_pipeline(
        &self,
        pipeline_id: &str,
        opts: MessageQueryOpts,
    ) -> Result<Vec<MessageRecord>, StorageError> {
        // 零兼容：历史读路径统一走 message_slots（纯索引 join blobs 读时重建），
        // 无 messages 投影表。接口形状（MessageRecord）不变，前端零改动。
        let tenant_id = agentos_tenant::current_or_default("default").tenant_id;
        self.get_slot_messages_by_pipeline(pipeline_id, &tenant_id, opts)
    }

    async fn get_blob(&self, blob_id: &str) -> Result<Vec<u8>, StorageError> {
        let blob_id = blob_id.to_string();
        self.blocking(move |this| this.get_blob_inner(&blob_id))
            .await
    }

    async fn append_trace(&self, entry: TraceEntry) -> Result<(), StorageError> {
        let tenant_id = agentos_tenant::current_or_default("default").tenant_id;
        self.blocking(move |this| this.append_trace_inner(entry, &tenant_id))
            .await
    }

    async fn store_blob(&self, data: &[u8], mime_type: &str) -> Result<String, StorageError> {
        let data = data.to_vec();
        let mime_type = mime_type.to_string();
        self.blocking(move |this| this.store_blob(&data, &mime_type))
            .await
    }

    // ── 域10：分层持久化投影（trait async 包装，DB 线程池派发 + task_local tenant）──

    async fn apply_messages_ops_to_table(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        ops: &[serde_json::Value],
    ) -> Result<(), StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        let ops = ops.to_vec();
        self.blocking(move |this| this.apply_messages_ops_to_table(&pipeline_id, &tenant_id, &ops))
            .await
    }

    async fn sweep_stale_streaming_slots(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        current_run_id: &str,
    ) -> Result<StreamingSlotSweep, StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        let current_run_id = current_run_id.to_string();
        self.blocking(move |this| {
            this.sweep_stale_streaming_slots(&pipeline_id, &tenant_id, &current_run_id)
        })
        .await
    }

    async fn delete_streaming_placeholder(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        seq: i64,
        message_id: &str,
    ) -> Result<bool, StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        let message_id = message_id.to_string();
        self.blocking(move |this| {
            this.delete_streaming_placeholder(&pipeline_id, &tenant_id, seq, &message_id)
        })
        .await
    }

    async fn upsert_state_field(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        key: &str,
        value: &serde_json::Value,
    ) -> Result<(), StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        let key = key.to_string();
        let value = value.clone();
        self.blocking(move |this| this.upsert_state_field(&pipeline_id, &tenant_id, &key, &value))
            .await
    }

    async fn upsert_state_fields(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        fields: &serde_json::Map<String, serde_json::Value>,
    ) -> Result<(), StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        let fields = fields.clone();
        self.blocking(move |this| this.upsert_state_fields(&pipeline_id, &tenant_id, &fields))
            .await
    }

    async fn delete_state_fields(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        keys: &[String],
    ) -> Result<Vec<String>, StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        let keys = keys.to_vec();
        self.blocking(move |this| this.delete_state_fields(&pipeline_id, &tenant_id, &keys))
            .await
    }

    async fn load_pipeline_state(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
    ) -> Result<std::collections::HashMap<String, serde_json::Value>, StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        self.blocking(move |this| this.load_pipeline_state(&pipeline_id, &tenant_id))
            .await
    }

    async fn load_pipeline_state_keys(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        keys: &[String],
    ) -> Result<std::collections::HashMap<String, serde_json::Value>, StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        let keys = keys.to_vec();
        self.blocking(move |this| this.load_pipeline_state_keys(&pipeline_id, &tenant_id, &keys))
            .await
    }

    async fn load_tenant_pipeline_state_keys(
        &self,
        tenant_id: &str,
        keys: &[String],
    ) -> Result<
        std::collections::HashMap<String, std::collections::HashMap<String, serde_json::Value>>,
        StorageError,
    > {
        let tenant_id = tenant_id.to_string();
        let keys = keys.to_vec();
        self.blocking(move |this| this.load_tenant_pipeline_state_keys(&tenant_id, &keys))
            .await
    }

    fn set_declared_volatile_keys(&self, keys: &[String]) {
        *self.declared_volatile_keys.write() = keys.iter().cloned().collect();
    }

    async fn pipeline_state_updated_at(
        &self,
        tenant_id: &str,
    ) -> Result<std::collections::HashMap<String, String>, StorageError> {
        let tenant_id = tenant_id.to_string();
        self.blocking(move |this| this.pipeline_state_updated_at(&tenant_id))
            .await
    }

    async fn save_checkpoint(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        step_no: i64,
    ) -> Result<(), StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        self.blocking(move |this| this.save_checkpoint(&pipeline_id, &tenant_id, step_no))
            .await
    }

    async fn load_checkpoint_before_seq(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        seq_exclusive: i64,
    ) -> Result<Option<(i64, serde_json::Value)>, StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        self.blocking(move |this| {
            this.load_checkpoint_before_seq(&pipeline_id, &tenant_id, seq_exclusive)
        })
        .await
    }

    async fn replace_pipeline_state(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        fields: &serde_json::Map<String, serde_json::Value>,
    ) -> Result<(), StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        let fields = fields.clone();
        self.blocking(move |this| this.replace_pipeline_state(&pipeline_id, &tenant_id, &fields))
            .await
    }

    async fn list_state_pipeline_ids(
        &self,
        tenant_id: &str,
    ) -> Result<Vec<(String, String)>, StorageError> {
        let tenant_id = tenant_id.to_string();
        self.blocking(move |this| this.list_state_pipeline_ids(&tenant_id))
            .await
    }

    async fn load_message_history(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
    ) -> Result<Vec<serde_json::Value>, StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        self.blocking(move |this| this.load_message_history(&pipeline_id, &tenant_id))
            .await
    }

    // ── 域12：消息段（替换事件的冻结内容）──────────────────────────

    async fn list_message_segments(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
    ) -> Result<Vec<SegmentRecord>, StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        self.blocking(move |this| this.list_message_segments_inner(&pipeline_id, &tenant_id))
            .await
    }

    async fn get_message_segment(
        &self,
        segment_id: &str,
        tenant_id: &str,
    ) -> Result<Option<SegmentRecord>, StorageError> {
        let segment_id = segment_id.to_string();
        let tenant_id = tenant_id.to_string();
        self.blocking(move |this| this.get_message_segment_inner(&segment_id, &tenant_id))
            .await
    }

    // ── 域11：pending 输入队列（ADR-2026-08-26）──────────────────────

    async fn enqueue_pending_input(
        &self,
        tenant_id: &str,
        input: &PendingInputRecord,
    ) -> Result<(), StorageError> {
        let tenant_id = tenant_id.to_string();
        let input = input.clone();
        self.blocking(move |this| this.enqueue_pending_input(&tenant_id, &input))
            .await
    }

    async fn promote_pending_input(
        &self,
        tenant_id: &str,
        pipeline_id: &str,
        input_id: &str,
    ) -> Result<bool, StorageError> {
        let tenant_id = tenant_id.to_string();
        let pipeline_id = pipeline_id.to_string();
        let input_id = input_id.to_string();
        self.blocking(move |this| this.promote_pending_input(&tenant_id, &pipeline_id, &input_id))
            .await
    }

    async fn pop_pending_input(
        &self,
        tenant_id: &str,
        pipeline_id: &str,
    ) -> Result<Option<PendingInputRecord>, StorageError> {
        let tenant_id = tenant_id.to_string();
        let pipeline_id = pipeline_id.to_string();
        self.blocking(move |this| this.pop_pending_input(&tenant_id, &pipeline_id))
            .await
    }

    async fn list_pending_inputs(
        &self,
        tenant_id: &str,
        pipeline_id: &str,
    ) -> Result<Vec<PendingInputRecord>, StorageError> {
        let tenant_id = tenant_id.to_string();
        let pipeline_id = pipeline_id.to_string();
        self.blocking(move |this| this.list_pending_inputs(&tenant_id, &pipeline_id))
            .await
    }

    async fn update_pending_input_content(
        &self,
        tenant_id: &str,
        pipeline_id: &str,
        input_id: &str,
        new_content: &str,
    ) -> Result<bool, StorageError> {
        let tenant_id = tenant_id.to_string();
        let pipeline_id = pipeline_id.to_string();
        let input_id = input_id.to_string();
        let new_content = new_content.to_string();
        self.blocking(move |this| {
            this.update_pending_input_content(&tenant_id, &pipeline_id, &input_id, &new_content)
        })
        .await
    }

    async fn delete_pending_input(
        &self,
        tenant_id: &str,
        pipeline_id: &str,
        input_id: &str,
    ) -> Result<bool, StorageError> {
        let tenant_id = tenant_id.to_string();
        let pipeline_id = pipeline_id.to_string();
        let input_id = input_id.to_string();
        self.blocking(move |this| this.delete_pending_input(&tenant_id, &pipeline_id, &input_id))
            .await
    }

    async fn clear_pending_inputs(
        &self,
        tenant_id: &str,
        pipeline_id: &str,
    ) -> Result<usize, StorageError> {
        let tenant_id = tenant_id.to_string();
        let pipeline_id = pipeline_id.to_string();
        self.blocking(move |this| this.clear_pending_inputs(&tenant_id, &pipeline_id))
            .await
    }

    // ── 域2：session 标签夹 CRUD ──────────────
    // 注意：tenant_id 必须在派发到 DB 线程池之前解析——tokio::task_local 不跨池线程。
    async fn create_session(&self, session: &SessionRecord) -> Result<(), StorageError> {
        let tenant_id = agentos_tenant::current_or_default("default").tenant_id;
        let session = session.clone();
        self.blocking(move |this| this.upsert_session_inner(&session, &tenant_id))
            .await
    }

    async fn get_session(&self, thread_id: &str) -> Result<Option<SessionRecord>, StorageError> {
        let tenant_id = agentos_tenant::current_or_default("default").tenant_id;
        let thread_id = thread_id.to_string();
        self.blocking(move |this| this.get_session_inner(&thread_id, &tenant_id))
            .await
    }

    async fn list_sessions(
        &self,
        filter: SessionListFilter,
    ) -> Result<Vec<SessionRecord>, StorageError> {
        let tenant_id = agentos_tenant::current_or_default("default").tenant_id;
        self.blocking(move |this| this.list_sessions_inner(&filter, &tenant_id))
            .await
    }

    async fn update_session(&self, session: &SessionRecord) -> Result<(), StorageError> {
        let tenant_id = agentos_tenant::current_or_default("default").tenant_id;
        let session = session.clone();
        self.blocking(move |this| this.upsert_session_inner(&session, &tenant_id))
            .await
    }

    async fn delete_session(&self, thread_id: &str) -> Result<Vec<String>, StorageError> {
        let tenant_id = agentos_tenant::current_or_default("default").tenant_id;
        let thread_id = thread_id.to_string();
        self.blocking(move |this| this.delete_session_inner(&thread_id, &tenant_id))
            .await
    }

    async fn delete_pipeline(&self, pipeline_id: &str) -> Result<Vec<String>, StorageError> {
        let tenant_id = agentos_tenant::current_or_default("default").tenant_id;
        let pipeline_id = pipeline_id.to_string();
        self.blocking(move |this| this.delete_pipeline_inner(&pipeline_id, &tenant_id))
            .await
    }

    async fn session_exists(&self, thread_id: &str) -> Result<bool, StorageError> {
        let thread_id = thread_id.to_string();
        self.blocking(move |this| this.session_exists_inner(&thread_id))
            .await
    }

    async fn suspend_cascade_runs(&self, thread_id: &str) -> Result<Vec<String>, StorageError> {
        let tenant_id = agentos_tenant::current_or_default("default").tenant_id;
        let thread_id = thread_id.to_string();
        self.blocking(move |this| {
            let pipeline_ids = {
                let conn = this.conn.lock();
                Self::collect_cascade_ids(&conn, &thread_id, &tenant_id)?
            };
            this.suspend_runs_inner(&pipeline_ids)
        })
        .await
    }

    async fn suspend_pipeline_runs(&self, pipeline_id: &str) -> Result<Vec<String>, StorageError> {
        let tenant_id = agentos_tenant::current_or_default("default").tenant_id;
        let pipeline_id = pipeline_id.to_string();
        self.blocking(move |this| {
            let pipeline_ids = {
                let conn = this.conn.lock();
                let mut ids = vec![pipeline_id.clone()];
                ids.extend(descendant_pipeline_ids(&conn, &ids, &tenant_id)?);
                ids
            };
            this.suspend_runs_inner(&pipeline_ids)
        })
        .await
    }

    async fn link_pipeline_session(
        &self,
        pipeline_id: &str,
        thread_id: &str,
        tenant_id: &str,
    ) -> Result<(), StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let thread_id = thread_id.to_string();
        let tenant_id = tenant_id.to_string();
        self.blocking(move |this| {
            this.link_pipeline_session_inner(&pipeline_id, &thread_id, &tenant_id)
        })
        .await
    }

    async fn list_pipeline_ids_by_thread(
        &self,
        thread_id: &str,
        tenant_id: &str,
    ) -> Result<Vec<String>, StorageError> {
        let thread_id = thread_id.to_string();
        let tenant_id = tenant_id.to_string();
        self.blocking(move |this| this.list_pipeline_ids_by_thread_inner(&thread_id, &tenant_id))
            .await
    }

    async fn get_thread_id_by_pipeline(
        &self,
        pipeline_id: &str,
    ) -> Result<Option<String>, StorageError> {
        let pipeline_id = pipeline_id.to_string();
        self.blocking(move |this| {
            this.pipeline_session_mapping_inner(&pipeline_id)
                .map(|mapping| mapping.map(|(thread_id, _)| thread_id))
        })
        .await
    }

    async fn get_pipeline_tenant_id(
        &self,
        pipeline_id: &str,
    ) -> Result<Option<String>, StorageError> {
        let pipeline_id = pipeline_id.to_string();
        self.blocking(move |this| {
            this.pipeline_session_mapping_inner(&pipeline_id)
                .map(|mapping| mapping.map(|(_, tenant_id)| tenant_id))
        })
        .await
    }

    async fn get_step_traces_by_thread(
        &self,
        thread_id: &str,
        tenant_id: &str,
    ) -> Result<Vec<TraceEntry>, StorageError> {
        let thread_id = thread_id.to_string();
        let tenant_id = tenant_id.to_string();
        self.blocking(move |this| this.get_step_traces_by_thread_inner(&thread_id, &tenant_id))
            .await
    }

    async fn get_step_traces_by_pipeline(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
    ) -> Result<Vec<TraceEntry>, StorageError> {
        let pipeline_id = pipeline_id.to_string();
        let tenant_id = tenant_id.to_string();
        self.blocking(move |this| this.get_step_traces_by_pipeline_inner(&pipeline_id, &tenant_id))
            .await
    }

    // ── 域6：users async wrapper（0.5.0 最小持久化地基）──────────────
    // 用户域查询均跨租户：get_user_by_username / list_users 不解析 task_local
    // tenant（登录/管理时无租户上下文）；get_user_by_id 是 tenant-unscoped
    // 主键查询（user_id 全局唯一——租户解析求真租户，task_local 不得参与，
    // K8 修订 ADR 2026-10-10）。

    async fn create_user(&self, user: &UserRecord) -> Result<(), StorageError> {
        let user = user.clone();
        self.blocking(move |this| this.create_user_inner(&user))
            .await
    }

    async fn get_user_by_id(&self, user_id: &str) -> Result<Option<UserRecord>, StorageError> {
        // 跨租户查询（token 解析场景，user_id 是全局主键），不依赖 task_local tenant
        let user_id = user_id.to_string();
        self.blocking(move |this| this.get_user_by_id_inner(&user_id))
            .await
    }

    async fn get_user_by_username(
        &self,
        username: &str,
    ) -> Result<Option<UserRecord>, StorageError> {
        // 跨租户查询（登录时还没有租户上下文），不解析 task_local tenant
        let username = username.to_string();
        self.blocking(move |this| this.get_user_by_username_inner(&username))
            .await
    }

    async fn list_users(&self) -> Result<Vec<UserRecord>, StorageError> {
        self.blocking(move |this| this.list_users_inner()).await
    }

    async fn update_last_login(&self, user_id: &str) -> Result<(), StorageError> {
        let user_id = user_id.to_string();
        self.blocking(move |this| this.update_last_login_inner(&user_id))
            .await
    }

    async fn update_user_password(
        &self,
        user_id: &str,
        password_hash: &str,
        must_change_password: bool,
    ) -> Result<bool, StorageError> {
        let user_id = user_id.to_string();
        let password_hash = password_hash.to_string();
        self.blocking(move |this| {
            this.update_user_password_inner(&user_id, &password_hash, must_change_password)
        })
        .await
    }

    async fn delete_user(&self, user_id: &str) -> Result<bool, StorageError> {
        let user_id = user_id.to_string();
        self.blocking(move |this| this.delete_user_inner(&user_id))
            .await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use agentos_core::types::TenantContext;
    use serde_json::json;

    #[test]
    fn test_open_memory_stamps_schema_version() {
        let store = SqliteStore::open_memory().unwrap();
        let v: i64 = store
            .conn
            .lock()
            .query_row("PRAGMA user_version", [], |r| r.get(0))
            .unwrap();
        assert_eq!(v, SCHEMA_VERSION, "打开即盖版本章");
    }

    /// 覆盖写：旧 blob 进孤儿候选、新引用清候选；清扫删除旧 blob。
    #[tokio::test]
    async fn test_blob_gc_candidate_on_slot_overwrite_and_purge() {
        let store = SqliteStore::open_memory().unwrap();
        // 清扫面要求账本引用回填已完成（空库/少量 trace 即时完成）。
        assert!(store.backfill_trace_blob_refs().await.unwrap());
        let now = "2026-01-01T00:00:00+00:00";
        {
            let conn = store.conn.lock();
            store
                .write_slot_to_table_locked(
                    &conn,
                    "default",
                    "pipe-1",
                    0,
                    &json!({"role":"user","content":"a"}),
                    None,
                    None,
                    now,
                )
                .unwrap();
            let first: Option<String> = conn
                .query_row(
                    "SELECT blob_id FROM message_slots \
                     WHERE tenant_id='default' AND pipeline_id='pipe-1' AND seq=0",
                    [],
                    |r| r.get(0),
                )
                .unwrap();
            store
                .write_slot_to_table_locked(
                    &conn,
                    "default",
                    "pipe-1",
                    0,
                    &json!({"role":"user","content":"b"}),
                    None,
                    None,
                    now,
                )
                .unwrap();
            let marked: i64 = conn
                .query_row(
                    "SELECT COUNT(*) FROM blob_gc_candidates WHERE blob_id = ?1",
                    rusqlite::params![first],
                    |r| r.get(0),
                )
                .unwrap();
            assert_eq!(marked, 1, "覆盖写把旧 blob 登记为孤儿候选");
            let marked_total: i64 = conn
                .query_row("SELECT COUNT(*) FROM blob_gc_candidates", [], |r| r.get(0))
                .unwrap();
            assert_eq!(marked_total, 1, "新 blob 被引用，不留候选");
        }
        let purged = store.purge_orphan_blobs().await.unwrap();
        assert_eq!(purged, 1, "旧 blob 无人引用，清扫删除");
        assert_eq!(
            store
                .conn
                .lock()
                .query_row("SELECT COUNT(*) FROM blobs", [], |r| r.get::<_, i64>(0))
                .unwrap(),
            1,
            "新 blob 保留"
        );
    }

    /// 账本引用登记：set op 的 blob_id 直带与「仅 msg 按内容寻址推导」两形态
    /// 都进 trace_blob_refs；非 set op / 无消息 patch 不登记。
    #[tokio::test]
    async fn test_trace_blob_refs_registered_on_append() {
        let store = SqliteStore::open_memory().unwrap();
        let msg = json!({"role":"user","content":"ledger"});
        let msg_blob_id = store
            .store_blob(
                serde_json::to_string(&msg).unwrap().as_bytes(),
                "application/json",
            )
            .unwrap();
        let direct_blob_id = store.store_blob(b"direct", "text/plain").unwrap();
        store
            .append_trace(TraceEntry {
                trace_id: "t-refs".into(),
                pipeline_id: "pipe-1".into(),
                seq: 0,
                plugin_id: "user_input".into(),
                patch_type: PatchType::StateUpdate,
                patch_data: json!({"messages": {"_ops": [
                    {"op":"set","seq":0,"blob_id": direct_blob_id, "message_id":"m1"},
                    {"op":"set","seq":1,"msg": msg},
                    {"op":"remove","seq":2,"blob_id":"b-removed"},
                ]}}),
                created_at: "2026-01-01T00:00:00+00:00".into(),
            })
            .await
            .unwrap();
        store
            .append_trace(TraceEntry {
                trace_id: "t-nomsg".into(),
                pipeline_id: "pipe-1".into(),
                seq: 0,
                plugin_id: "p".into(),
                patch_type: PatchType::StateUpdate,
                patch_data: json!({"k":"v"}),
                created_at: "2026-01-01T00:00:00+00:00".into(),
            })
            .await
            .unwrap();
        let mut refs: Vec<(String, String)> = {
            let conn = store.conn.lock();
            let mut stmt = conn
                .prepare("SELECT trace_id, blob_id FROM trace_blob_refs")
                .unwrap();
            let mapped = stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?))).unwrap();
            mapped.map(|r| r.unwrap()).collect()
        };
        refs.sort();
        assert_eq!(
            refs,
            vec![
                ("t-refs".to_string(), direct_blob_id),
                ("t-refs".to_string(), msg_blob_id),
            ],
            "只登记 set op 的 blob（直带 + msg 推导），remove op 与无消息 patch 不登记"
        );
    }

    /// 第五面保护：只被 trace 账本引用的 blob 进候选也不被清扫删除；回填完成
    /// 前清扫保守跳过（不删任何存量）。
    #[tokio::test]
    async fn test_trace_blob_refs_protect_blob_from_purge() {
        let store = SqliteStore::open_memory().unwrap();
        let blob_id = store.store_blob(b"ledger-only", "text/plain").unwrap();
        store
            .append_trace(TraceEntry {
                trace_id: "t-protect".into(),
                pipeline_id: "pipe-1".into(),
                seq: 0,
                plugin_id: "user_input".into(),
                patch_type: PatchType::StateUpdate,
                patch_data: json!({"messages": {"_ops": [
                    {"op":"set","seq":0,"blob_id": blob_id},
                ]}}),
                created_at: "2026-01-01T00:00:00+00:00".into(),
            })
            .await
            .unwrap();
        {
            let conn = store.conn.lock();
            conn.execute(
                "INSERT INTO blob_gc_candidates (blob_id, marked_at) \
                 VALUES (?1, '2026-01-01T00:00:00+00:00')",
                rusqlite::params![blob_id],
            )
            .unwrap();
        }
        assert_eq!(
            store.purge_orphan_blobs().await.unwrap(),
            0,
            "回填未完成：清扫保守跳过"
        );
        assert!(store.backfill_trace_blob_refs().await.unwrap());
        assert_eq!(
            store.purge_orphan_blobs().await.unwrap(),
            0,
            "账本引用的 blob 不得被清扫"
        );
        assert!(store.get_blob_inner(&blob_id).is_ok(), "blob 原文保留");
    }

    /// trace 保留期清扫：引用行与 trace 同事务删，之后 blob 可回收。
    #[tokio::test]
    async fn test_trace_blob_refs_released_on_trace_purge() {
        let store = SqliteStore::open_memory().unwrap();
        let blob_id = store.store_blob(b"ledger-expire", "text/plain").unwrap();
        store
            .append_trace(TraceEntry {
                trace_id: "t-expire".into(),
                pipeline_id: "pipe-1".into(),
                seq: 0,
                plugin_id: "user_input".into(),
                patch_type: PatchType::StateUpdate,
                patch_data: json!({"messages": {"_ops": [
                    {"op":"set","seq":0,"blob_id": blob_id},
                ]}}),
                created_at: "2020-01-01T00:00:00+00:00".into(),
            })
            .await
            .unwrap();
        assert!(store.backfill_trace_blob_refs().await.unwrap());
        let cutoff = chrono::DateTime::parse_from_rfc3339("2021-01-01T00:00:00+00:00")
            .unwrap()
            .with_timezone(&chrono::Utc);
        assert_eq!(store.purge_traces_older_than(cutoff).await.unwrap(), 1);
        let refs: i64 = store
            .conn
            .lock()
            .query_row("SELECT COUNT(*) FROM trace_blob_refs", [], |r| r.get(0))
            .unwrap();
        assert_eq!(refs, 0, "trace 删除同事务释放引用行");
        {
            let conn = store.conn.lock();
            conn.execute(
                "INSERT INTO blob_gc_candidates (blob_id, marked_at) \
                 VALUES (?1, '2026-01-01T00:00:00+00:00')",
                rusqlite::params![blob_id],
            )
            .unwrap();
        }
        assert_eq!(
            store.purge_orphan_blobs().await.unwrap(),
            1,
            "引用随 trace 释放后 blob 可回收"
        );
    }

    /// 存量 traces（绕过写入点直插）回填前清扫保守跳过；回填补齐引用且幂等。
    #[tokio::test]
    async fn test_trace_blob_refs_backfill_conservative_and_idempotent() {
        let store = SqliteStore::open_memory().unwrap();
        let blob_id = store.store_blob(b"legacy-ledger", "text/plain").unwrap();
        {
            let conn = store.conn.lock();
            conn.execute(
                "INSERT INTO traces (trace_id, pipeline_id, seq, plugin_id, patch_type, \
                 patch_data, tenant_id, created_at) \
                 VALUES ('t-legacy','pipe-1',0,'user_input','state_update',?1,'default',\
                 '2026-01-01T00:00:00+00:00')",
                rusqlite::params![json!({"messages":{"_ops":[
                    {"op":"set","seq":0,"blob_id": blob_id},
                ]}})
                .to_string()],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO blob_gc_candidates (blob_id, marked_at) \
                 VALUES (?1, '2026-01-01T00:00:00+00:00')",
                rusqlite::params![blob_id],
            )
            .unwrap();
        }
        assert_eq!(
            store.purge_orphan_blobs().await.unwrap(),
            0,
            "回填前不得删存量 blob"
        );
        assert!(store.get_blob_inner(&blob_id).is_ok());
        assert!(store.backfill_trace_blob_refs().await.unwrap());
        let refs: i64 = store
            .conn
            .lock()
            .query_row(
                "SELECT COUNT(*) FROM trace_blob_refs WHERE blob_id = ?1",
                rusqlite::params![blob_id],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(refs, 1, "存量 trace 的账本引用被回填");
        assert!(store.backfill_trace_blob_refs().await.unwrap(), "回填幂等");
        assert_eq!(
            store.purge_orphan_blobs().await.unwrap(),
            0,
            "回填后账本引用仍保护 blob"
        );
    }

    /// 有界回填按 trace_id 游标跨轮续扫，扫空即完成。
    #[tokio::test]
    async fn test_trace_blob_refs_backfill_bounded_resumes() {
        let store = SqliteStore::open_memory().unwrap();
        let blob_a = store.store_blob(b"a", "text/plain").unwrap();
        let blob_b = store.store_blob(b"b", "text/plain").unwrap();
        {
            let conn = store.conn.lock();
            for (tid, bid) in [("t-a", &blob_a), ("t-b", &blob_b)] {
                conn.execute(
                    "INSERT INTO traces (trace_id, pipeline_id, seq, plugin_id, patch_type, \
                     patch_data, tenant_id, created_at) \
                     VALUES (?1,'pipe-1',0,'p','state_update',?2,'default',\
                     '2026-01-01T00:00:00+00:00')",
                    rusqlite::params![
                        tid,
                        json!({"messages":{"_ops":[{"op":"set","seq":0,"blob_id": bid}]}})
                            .to_string()
                    ],
                )
                .unwrap();
            }
        }
        assert!(
            !store.backfill_trace_blob_refs_bounded(1, 1).await.unwrap(),
            "单批单行：未完成"
        );
        assert!(
            !store.backfill_trace_blob_refs_bounded(1, 1).await.unwrap(),
            "第二批：仍未完成"
        );
        assert!(
            store.backfill_trace_blob_refs_bounded(1, 1).await.unwrap(),
            "扫空即完成"
        );
        let refs: i64 = store
            .conn
            .lock()
            .query_row("SELECT COUNT(*) FROM trace_blob_refs", [], |r| r.get(0))
            .unwrap();
        assert_eq!(refs, 2, "两轮各回填一条");
    }

    /// 管道级联删除：账本引用行随 traces 同事务清。
    #[tokio::test]
    async fn test_trace_blob_refs_released_on_pipeline_cascade() {
        let store = SqliteStore::open_memory().unwrap();
        let blob_id = store.store_blob(b"cascade", "text/plain").unwrap();
        store
            .append_trace(TraceEntry {
                trace_id: "t-cascade".into(),
                pipeline_id: "pipe-del".into(),
                seq: 0,
                plugin_id: "p".into(),
                patch_type: PatchType::StateUpdate,
                patch_data: json!({"messages": {"_ops": [
                    {"op":"set","seq":0,"blob_id": blob_id},
                ]}}),
                created_at: "2026-01-01T00:00:00+00:00".into(),
            })
            .await
            .unwrap();
        {
            let conn = store.conn.lock();
            let tx = conn.unchecked_transaction().unwrap();
            SqliteStore::delete_pipelines_cascade(&tx, &["pipe-del".to_string()], "default")
                .unwrap();
            tx.commit().unwrap();
        }
        let refs: i64 = store
            .conn
            .lock()
            .query_row("SELECT COUNT(*) FROM trace_blob_refs", [], |r| r.get(0))
            .unwrap();
        assert_eq!(refs, 0, "管道删除同事务释放账本引用行");
    }

    /// 删占位行：被删槽位的 blob 进孤儿候选。
    #[tokio::test]
    async fn test_blob_gc_candidate_on_streaming_placeholder_delete() {
        let store = SqliteStore::open_memory().unwrap();
        {
            let conn = store.conn.lock();
            conn.execute(
                "INSERT INTO blobs (blob_id, mime_type, size_bytes, data, created_at) \
                 VALUES ('b-ph', 'text/plain', 2, ?1, '2026-01-01T00:00:00+00:00')",
                rusqlite::params![b"{}".as_slice()],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO message_slots (tenant_id, pipeline_id, seq, message_id, blob_id, \
                 run_id, created_at) VALUES ('default','pipe-1',0,'a_1','b-ph',NULL, \
                 '2026-01-01T00:00:00+00:00')",
                [],
            )
            .unwrap();
        }
        assert!(
            store
                .delete_streaming_placeholder("pipe-1", "default", 0, "a_1")
                .unwrap(),
            "占位行命中删除"
        );
        let marked: i64 = store
            .conn
            .lock()
            .query_row(
                "SELECT COUNT(*) FROM blob_gc_candidates WHERE blob_id='b-ph'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(marked, 1, "删行断掉的引用登记为候选");
    }

    /// 管道级联删：槽位全文、段本体、段成员 JSON 三面一次登记；清扫全删。
    #[tokio::test]
    async fn test_blob_gc_candidates_on_pipeline_cascade() {
        let store = SqliteStore::open_memory().unwrap();
        // 清扫面要求账本引用回填已完成（空库/少量 trace 即时完成）。
        assert!(store.backfill_trace_blob_refs().await.unwrap());
        {
            let mut conn = store.conn.lock();
            for (id, data) in [
                ("b-slot", br#"{"role":"user","content":"hi"}"#.as_slice()),
                ("b-members", br#"["b-m1"]"#.as_slice()),
                ("b-m1", br#"{"role":"user","content":"m1"}"#.as_slice()),
            ] {
                conn.execute(
                    "INSERT INTO blobs (blob_id, mime_type, size_bytes, data, created_at) \
                     VALUES (?1, 'text/plain', ?2, ?3, '2026-01-01T00:00:00+00:00')",
                    rusqlite::params![id, data.len() as i64, data],
                )
                .unwrap();
            }
            conn.execute(
                "INSERT INTO message_slots (tenant_id, pipeline_id, seq, message_id, blob_id, \
                 run_id, created_at) VALUES ('default','pipe-1',0,'m-1','b-slot',NULL, \
                 '2026-01-01T00:00:00+00:00')",
                [],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO message_segments (id, tenant_id, pipeline_id, base_seq, base_len, \
                 members_blob_id, visible_to, preview, created_at) \
                 VALUES ('seg-1','default','pipe-1',0,1,'b-members','',NULL, \
                 '2026-01-01T00:00:00+00:00')",
                [],
            )
            .unwrap();
            let tx = conn.transaction().unwrap();
            SqliteStore::delete_pipelines_cascade(&tx, &["pipe-1".to_string()], "default").unwrap();
            tx.commit().unwrap();
            let marked: i64 = conn
                .query_row("SELECT COUNT(*) FROM blob_gc_candidates", [], |r| r.get(0))
                .unwrap();
            assert_eq!(marked, 3, "三个引用面全部登记为候选");
        }
        let purged = store.purge_orphan_blobs().await.unwrap();
        assert_eq!(purged, 3, "级联删后无人引用，清扫全删");
    }

    /// 大值 state 字段 fixture：写入超过 blob 化阈值的字符串键，返回落库的
    /// blob_id（value_kind='blob_ref' 行的 value）。
    fn insert_big_state_field(
        store: &SqliteStore,
        pipeline_id: &str,
        key: &str,
        tag: &str,
    ) -> String {
        let mut fields = serde_json::Map::new();
        fields.insert(
            key.to_string(),
            serde_json::Value::String(format!(
                "{tag}{}",
                "x".repeat(STATE_BLOB_REF_THRESHOLD_BYTES)
            )),
        );
        store
            .upsert_state_fields(pipeline_id, "default", &fields)
            .unwrap();
        store
            .conn
            .lock()
            .query_row(
                "SELECT value FROM pipeline_state \
                 WHERE pipeline_id=?1 AND field_key=?2 AND tenant_id='default' \
                   AND value_kind='blob_ref'",
                rusqlite::params![pipeline_id, key],
                |r| r.get(0),
            )
            .unwrap()
    }

    fn candidate_count(store: &SqliteStore, blob_id: &str) -> i64 {
        store
            .conn
            .lock()
            .query_row(
                "SELECT COUNT(*) FROM blob_gc_candidates WHERE blob_id = ?1",
                rusqlite::params![blob_id],
                |r| r.get(0),
            )
            .unwrap()
    }

    /// set(null) 清空槽位：断掉的槽位引用登记孤儿候选（与覆写路径同一记账法）。
    #[tokio::test]
    async fn test_blob_gc_candidate_on_slot_null_delete() {
        let store = SqliteStore::open_memory().unwrap();
        // 清扫面要求账本引用回填已完成（空库/少量 trace 即时完成）。
        assert!(store.backfill_trace_blob_refs().await.unwrap());
        let old_blob = {
            let conn = store.conn.lock();
            store
                .write_slot_to_table_locked(
                    &conn,
                    "default",
                    "pipe-1",
                    0,
                    &json!({"role":"user","content":"a"}),
                    None,
                    None,
                    "2026-01-01T00:00:00+00:00",
                )
                .unwrap();
            conn.query_row(
                "SELECT blob_id FROM message_slots \
                 WHERE tenant_id='default' AND pipeline_id='pipe-1' AND seq=0",
                [],
                |r| r.get::<_, Option<String>>(0),
            )
            .unwrap()
            .expect("槽位全文 blob 必须存在")
        };
        store
            .apply_messages_ops_to_table(
                "pipe-1",
                "default",
                &[json!({"op":"set","seq":0,"msg":null})],
            )
            .unwrap();
        assert_eq!(
            candidate_count(&store, &old_blob),
            1,
            "set(null) 清槽位把旧 blob 登记为孤儿候选"
        );
        assert_eq!(
            store.purge_orphan_blobs().await.unwrap(),
            1,
            "断引用后清扫回收"
        );
    }

    /// delete_state_fields 删 blob_ref 行：断掉的引用登记孤儿候选。
    #[tokio::test]
    async fn test_blob_gc_candidate_on_delete_state_fields() {
        let store = SqliteStore::open_memory().unwrap();
        // 清扫面要求账本引用回填已完成（空库/少量 trace 即时完成）。
        assert!(store.backfill_trace_blob_refs().await.unwrap());
        let old_blob = insert_big_state_field(&store, "pipe-1", "k", "a");
        store
            .delete_state_fields("pipe-1", "default", &["k".to_string()])
            .unwrap();
        assert_eq!(
            candidate_count(&store, &old_blob),
            1,
            "删 blob_ref state 行把旧 blob 登记为孤儿候选"
        );
        assert_eq!(
            store.purge_orphan_blobs().await.unwrap(),
            1,
            "断引用后清扫回收"
        );
    }

    /// replace_pipeline_state 全删重建：被丢弃键与被覆盖键的旧 blob 引用登记候选；
    /// 重新持有的大值清候选（登记→清候选与覆写路径同一记账法）。
    #[tokio::test]
    async fn test_blob_gc_candidate_on_replace_state() {
        let store = SqliteStore::open_memory().unwrap();
        // 清扫面要求账本引用回填已完成（空库/少量 trace 即时完成）。
        assert!(store.backfill_trace_blob_refs().await.unwrap());
        let old1 = insert_big_state_field(&store, "pipe-1", "k1", "a");
        let old2 = insert_big_state_field(&store, "pipe-1", "k2", "b");
        // replace：k1 换新大值、k2 丢弃 → 两个旧 blob 都必须登记
        let mut fields = serde_json::Map::new();
        fields.insert(
            "k1".to_string(),
            serde_json::Value::String(format!("c{}", "y".repeat(STATE_BLOB_REF_THRESHOLD_BYTES))),
        );
        store
            .replace_pipeline_state("pipe-1", "default", &fields)
            .unwrap();
        assert_eq!(
            candidate_count(&store, &old1),
            1,
            "被覆盖键的旧 blob 登记候选"
        );
        assert_eq!(
            candidate_count(&store, &old2),
            1,
            "被丢弃键的旧 blob 登记候选"
        );
        // 新引用持有：新 blob 不留候选
        let new1: String = store
            .conn
            .lock()
            .query_row(
                "SELECT value FROM pipeline_state \
                 WHERE pipeline_id='pipe-1' AND field_key='k1' AND tenant_id='default' \
                   AND value_kind='blob_ref'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(candidate_count(&store, &new1), 0, "重新持有的 blob 清候选");
        assert_eq!(
            store.purge_orphan_blobs().await.unwrap(),
            2,
            "断引用清扫，新引用保留"
        );
    }

    /// 管道级联删补 pipeline_state blob_ref 面：state 大值的旧引用同批登记。
    #[tokio::test]
    async fn test_blob_gc_candidates_on_pipeline_cascade_state_blob_ref() {
        let store = SqliteStore::open_memory().unwrap();
        // 清扫面要求账本引用回填已完成（空库/少量 trace 即时完成）。
        assert!(store.backfill_trace_blob_refs().await.unwrap());
        let state_blob = insert_big_state_field(&store, "pipe-1", "big", "s");
        {
            let mut conn = store.conn.lock();
            let tx = conn.transaction().unwrap();
            SqliteStore::delete_pipelines_cascade(&tx, &["pipe-1".to_string()], "default").unwrap();
            tx.commit().unwrap();
        }
        assert_eq!(
            candidate_count(&store, &state_blob),
            1,
            "级联删把 state blob_ref 面登记为候选"
        );
        assert_eq!(
            store.purge_orphan_blobs().await.unwrap(),
            1,
            "断引用后清扫回收"
        );
    }

    /// 对账 fixture：插一个旧孤儿 blob（无任何引用，created_at 早于宽限期）。
    fn insert_old_orphan_blob(store: &SqliteStore, id: &str) {
        store
            .conn
            .lock()
            .execute(
                "INSERT INTO blobs (blob_id, mime_type, size_bytes, data, created_at) \
                 VALUES (?1, 'text/plain', 2, ?2, '2026-01-01T00:00:00+00:00')",
                rusqlite::params![id, b"{}".as_slice()],
            )
            .unwrap();
    }

    fn candidate_total(store: &SqliteStore) -> i64 {
        store
            .conn
            .lock()
            .query_row("SELECT COUNT(*) FROM blob_gc_candidates", [], |r| r.get(0))
            .unwrap()
    }

    /// 对账只登记不直删：过宽限期的孤儿收编进候选，删除走既有复核通路；
    /// 扫完后的空表续扫返回 0。
    #[tokio::test]
    async fn test_blob_gc_reconcile_registers_aged_orphans() {
        let store = SqliteStore::open_memory().unwrap();
        // 清扫面要求账本引用回填已完成（空库/少量 trace 即时完成）。
        assert!(store.backfill_trace_blob_refs().await.unwrap());
        insert_old_orphan_blob(&store, "b-old");
        let registered = store.reconcile_blob_gc_candidates().await.unwrap();
        assert_eq!(registered, 1, "过宽限期孤儿被对账收编");
        assert_eq!(candidate_total(&store), 1);
        assert_eq!(
            store.purge_orphan_blobs().await.unwrap(),
            1,
            "删除只发生在既有候选复核通路"
        );
        assert_eq!(
            store.reconcile_blob_gc_candidates().await.unwrap(),
            0,
            "空表续扫幂等返回 0"
        );
    }

    /// 对账不收编四面活引用：槽位/段本体+段成员/state blob_ref 全部豁免。
    #[tokio::test]
    async fn test_blob_gc_reconcile_skips_live_reference_faces() {
        let store = SqliteStore::open_memory().unwrap();
        {
            let conn = store.conn.lock();
            for (id, data) in [
                ("b-slot", br#"{"role":"user","content":"hi"}"#.as_slice()),
                ("b-members", br#"["b-m1"]"#.as_slice()),
                ("b-m1", br#"{"role":"user","content":"m1"}"#.as_slice()),
                ("b-state", br#"{}"#.as_slice()),
            ] {
                conn.execute(
                    "INSERT INTO blobs (blob_id, mime_type, size_bytes, data, created_at) \
                     VALUES (?1, 'text/plain', ?2, ?3, '2026-01-01T00:00:00+00:00')",
                    rusqlite::params![id, data.len() as i64, data],
                )
                .unwrap();
            }
            conn.execute(
                "INSERT INTO message_slots (tenant_id, pipeline_id, seq, message_id, blob_id, \
                 run_id, created_at) VALUES ('default','pipe-1',0,'m-1','b-slot',NULL, \
                 '2026-01-01T00:00:00+00:00')",
                [],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO message_segments (id, tenant_id, pipeline_id, base_seq, base_len, \
                 members_blob_id, visible_to, preview, created_at) \
                 VALUES ('seg-1','default','pipe-1',0,1,'b-members','',NULL, \
                 '2026-01-01T00:00:00+00:00')",
                [],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_state (pipeline_id, field_key, value, value_kind, \
                 tenant_id, updated_at) \
                 VALUES ('pipe-1','big','b-state','blob_ref','default', \
                 '2026-01-01T00:00:00+00:00')",
                [],
            )
            .unwrap();
        }
        assert_eq!(
            store.reconcile_blob_gc_candidates().await.unwrap(),
            0,
            "四面活引用全部豁免，对账零登记"
        );
        assert_eq!(candidate_total(&store), 0);
        assert_eq!(
            store.purge_orphan_blobs().await.unwrap(),
            0,
            "活引用不被清扫"
        );
    }

    /// 对账宽限期：created_at 未过窗口的新 blob 不收编（两阶段写入窗口保护）。
    #[tokio::test]
    async fn test_blob_gc_reconcile_grace_period() {
        let store = SqliteStore::open_memory().unwrap();
        let now = chrono::Utc::now().to_rfc3339();
        store
            .conn
            .lock()
            .execute(
                "INSERT INTO blobs (blob_id, mime_type, size_bytes, data, created_at) \
                 VALUES ('b-fresh', 'text/plain', 2, ?1, ?2)",
                rusqlite::params![b"{}".as_slice(), now],
            )
            .unwrap();
        assert_eq!(
            store.reconcile_blob_gc_candidates().await.unwrap(),
            0,
            "宽限期内的新孤儿不收编"
        );
        assert_eq!(candidate_total(&store), 0);
    }

    /// 对账批上限与幂等推进：单轮有界（批数 × 批大小）；跨轮重扫已登记窗口
    /// 零新登记，存量推进由复核删除把已收编 blob 移出扫描面后达成。
    #[tokio::test]
    async fn test_blob_gc_reconcile_batch_cap_and_resume() {
        let store = SqliteStore::open_memory().unwrap();
        // 清扫面要求账本引用回填已完成（空库/少量 trace 即时完成）。
        assert!(store.backfill_trace_blob_refs().await.unwrap());
        for id in ["b-1", "b-2", "b-3", "b-4", "b-5"] {
            insert_old_orphan_blob(&store, id);
        }
        let first = store
            .reconcile_blob_gc_candidates_bounded(2, 2)
            .await
            .unwrap();
        assert_eq!(first, 4, "两批上限：本轮只登记前 4 个");
        let repeat = store
            .reconcile_blob_gc_candidates_bounded(2, 2)
            .await
            .unwrap();
        assert_eq!(
            repeat, 0,
            "跨轮重扫已登记窗口：INSERT OR IGNORE 零新登记（预算不推进）"
        );
        assert_eq!(
            store.purge_orphan_blobs().await.unwrap(),
            4,
            "同 tick 复核删除已收编孤儿"
        );
        let rest = store
            .reconcile_blob_gc_candidates_bounded(2, 2)
            .await
            .unwrap();
        assert_eq!(rest, 1, "删除后窗口前进：短批收尾剩余孤儿");
        assert_eq!(
            candidate_total(&store),
            1,
            "候选表只存待复核项：已复核的 4 行随上一轮 purge 消费"
        );
        assert_eq!(store.purge_orphan_blobs().await.unwrap(), 1, "复核通路全删");
        assert_eq!(
            store
                .conn
                .lock()
                .query_row("SELECT COUNT(*) FROM blobs", [], |r| r.get::<_, i64>(0))
                .unwrap(),
            0,
            "五个孤儿全部物理删除"
        );
    }

    #[test]
    fn test_open_rejects_database_from_newer_kernel() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("newer.db");
        {
            let conn = rusqlite::Connection::open(&db_path).unwrap();
            conn.execute_batch("PRAGMA user_version = 99;").unwrap();
        }
        let err = match SqliteStore::open(db_path.to_str().unwrap()) {
            Err(e) => e,
            Ok(_) => panic!("新版本库必须被拒绝打开"),
        };
        let msg = err.to_string();
        assert!(
            msg.contains("schema 版本") && msg.contains("99"),
            "必须显式拒绝新版本库并带版本号: {msg}"
        );
    }

    #[test]
    fn test_open_file_store_idempotent_reopen() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("legacy.db");
        SqliteStore::open(db_path.to_str().unwrap()).unwrap();
        let store = SqliteStore::open(db_path.to_str().unwrap()).unwrap();
        let v: i64 = store
            .conn
            .lock()
            .query_row("PRAGMA user_version", [], |r| r.get(0))
            .unwrap();
        assert_eq!(v, SCHEMA_VERSION, "重开幂等，版本章不被回退");
    }

    #[test]
    fn test_parse_patch_type_unknown_degrades_to_state_update() {
        // 未知 patch_type 静默归 StateUpdate 是既有语义（新引擎写入方
        // 全部命中已知值），但必须留痕——抽取为独立函数后未知值 warn 可见；
        // 行为契约不变：未知值仍落 StateUpdate（不透传错误破坏冷恢复）。
        assert_eq!(
            parse_patch_type("state_update", "tool_1"),
            PatchType::StateUpdate
        );
        assert_eq!(
            parse_patch_type("route_signal", "tool_1"),
            PatchType::RouteSignal
        );
        assert_eq!(parse_patch_type("error", "tool_1"), PatchType::Error);
        assert_eq!(
            parse_patch_type("lifecycle", "tool_1"),
            PatchType::Lifecycle
        );
        assert_eq!(parse_patch_type("rollback", "tool_1"), PatchType::Rollback);
        assert_eq!(
            parse_patch_type("unknown_future_type", "tool_1"),
            PatchType::StateUpdate
        );
    }

    #[test]
    fn test_parse_run_status_known_and_unknown() {
        // 已知值逐一映射；未知值按 Running 处理（读取路径不可 fail）但契约
        // 是 warn 留痕（写入方新增状态必须登记），与 parse_patch_type 同标准。
        assert_eq!(parse_run_status("running", "r1"), RunStatus::Running);
        assert_eq!(parse_run_status("suspended", "r1"), RunStatus::Suspended);
        assert_eq!(parse_run_status("completed", "r1"), RunStatus::Completed);
        assert_eq!(parse_run_status("failed", "r1"), RunStatus::Failed);
        assert_eq!(parse_run_status("cancelled", "r1"), RunStatus::Cancelled);
        assert_eq!(
            parse_run_status("unknown_future_status", "r1"),
            RunStatus::Running
        );
    }

    #[test]
    fn test_extract_content_string() {
        // 字符串 content 原样透传
        assert_eq!(extract_content_string(&json!({"content": "你好"})), "你好");
        // 多 part：仅拼接 text/thinking，按出现顺序 \n 连接；其余 part 与
        // 非字符串 text 丢弃
        let multi = json!({"content": [
            {"type": "thinking", "text": "内心"},
            {"type": "text", "text": "正文一"},
            {"type": "text", "text": null},
            {"type": "tool_use", "id": "t1"},
            {"type": "text", "text": "正文二"}
        ]});
        assert_eq!(extract_content_string(&multi), "内心\n正文一\n正文二");
        // 性质：拼接段数 == text/thinking 且 text 为字符串的 part 数
        let kept: Vec<&serde_json::Value> = multi["content"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|p| {
                matches!(
                    p.get("type").and_then(|v| v.as_str()),
                    Some("text" | "thinking")
                ) && p.get("text").and_then(|v| v.as_str()).is_some()
            })
            .collect();
        let out = extract_content_string(&multi);
        assert_eq!(out.matches('\n').count(), kept.len() - 1);
        assert!(!out.contains("tool"));
        // 非 string/array 的 content 与缺失 content 均为空串
        assert_eq!(extract_content_string(&json!({"content": 42})), "");
        assert_eq!(extract_content_string(&json!({"role": "user"})), "");
    }

    #[test]
    fn test_open_memory() {
        let store = SqliteStore::open_memory().unwrap();
        // 验证表存在——运行开始簿记落 state 运行键
        store
            .record_run_start(
                "pipe_open_memory",
                "default",
                "test_run_1",
                "hash_abc",
                "2026-10-15T00:00:00+00:00",
            )
            .unwrap();
        let fields = store
            .load_pipeline_state("pipe_open_memory", "default")
            .unwrap();
        assert_eq!(
            fields.get("run_id").and_then(|v| v.as_str()),
            Some("test_run_1"),
            "簿记必须落库可读"
        );
    }

    /// 回归测试：delete_session 遇到 run_id 为 NULL 的 message_slots 行不抛错、
    /// 级联删除完整生效。
    ///
    /// 收集 run_ids 时 `row.get::<_, String>(0)` 遇 NULL 抛
    /// "Invalid column type Null" → 事务回滚 → 会话/消息/执行记录全部残留
    /// （DELETE /api/v1/sessions 返回 200 但啥也没删）。
    #[tokio::test]
    async fn test_delete_session_with_null_run_id_cascades() {
        let store = SqliteStore::open_memory().unwrap();
        let tid = "thread-delete-test";
        let pid = "pipeline-delete-test";
        let now = chrono::Utc::now().to_rfc3339();

        {
            let conn = store.conn.lock();
            conn.execute(
                "INSERT INTO sessions (thread_id, title, current_state, tenant_id, created_at, updated_at)                  VALUES (?1, ?2, 'active', 'default', ?3, ?3)",
                rusqlite::params![tid, "delete-test", now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_sessions (pipeline_id, thread_id, tenant_id, created_at)                  VALUES (?1, ?2, 'default', ?3)",
                rusqlite::params![pid, tid, now],
            )
            .unwrap();
            // run_id NULL 的流式占位消息（bug 触发行）
            conn.execute(
                "INSERT INTO message_slots (tenant_id, pipeline_id, seq, message_id, run_id, created_at)                  VALUES ('default', ?1, 1, 'm-null-run', NULL, ?2)",
                rusqlite::params![pid, now],
            )
            .unwrap();
            // 有 run_id 的消息 + 对应 trace（应被级联删除）
            conn.execute(
                "INSERT INTO message_slots (tenant_id, pipeline_id, seq, message_id, run_id, created_at)                  VALUES ('default', ?1, 2, 'm-with-run', 'run-del-1', ?2)",
                rusqlite::params![pid, now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO traces (trace_id, pipeline_id, seq, plugin_id, patch_type, patch_data, tenant_id, created_at) VALUES ('t1', 'pipeline-delete-test', 0, 'p', 'state_update', '{}', 'default', ?1)",
                rusqlite::params![now],
            )
            .unwrap();
        }

        // run_id 为 NULL 时不得抛 Invalid column type Null 导致事务回滚、全部残留
        store.delete_session(tid).await.unwrap();

        let conn = store.conn.lock();
        let count = |sql: &str| -> i64 { conn.query_row(sql, [], |r| r.get::<_, i64>(0)).unwrap() };
        assert_eq!(count("SELECT COUNT(*) FROM sessions"), 0, "sessions 应删除");
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_sessions"),
            0,
            "映射应删除"
        );
        assert_eq!(count("SELECT COUNT(*) FROM message_slots"), 0, "消息应删除");
        assert_eq!(count("SELECT COUNT(*) FROM traces"), 0, "traces 应删除");
    }

    /// 回归测试：delete_session 沿血缘 lineage.parent_pipeline_id 级联子任务链。
    ///
    /// 子任务管道出生落自环绑定（thread=自身 id，sessions 表无行），按 thread
    /// 清单级联收集不到——不补血缘就会整链残留（runs/state/绑定），管理页出
    /// 幽灵条目。断言：子/孙管道全部数据表清零，返回清单含根+全部后代，
    /// 无关会话的管道数据不受波及。
    #[tokio::test]
    async fn test_delete_session_cascades_lineage_subtasks() {
        let store = SqliteStore::open_memory().unwrap();
        let tid = "thread-lineage-main";
        let now = chrono::Utc::now().to_rfc3339();

        {
            let conn = store.conn.lock();
            // 根会话 + 主管道绑定
            conn.execute(
                "INSERT INTO sessions (thread_id, title, current_state, tenant_id, created_at, updated_at) \
                 VALUES (?1, 'main', 'active', 'default', ?2, ?2)",
                rusqlite::params![tid, now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_sessions (pipeline_id, thread_id, tenant_id, created_at) \
                 VALUES ('main-pipe', ?1, 'default', ?2)",
                rusqlite::params![tid, now],
            )
            .unwrap();
            // 子/孙管道：自环绑定（thread=自身 id，不指向任何会话行）
            for pid in ["sub-pipe", "grandchild-pipe"] {
                conn.execute(
                    "INSERT INTO pipeline_sessions (pipeline_id, thread_id, tenant_id, created_at) \
                     VALUES (?1, ?1, 'default', ?2)",
                    rusqlite::params![pid, now],
                )
                .unwrap();
            }
            // 血缘指针：grandchild -> sub -> main（子→父，JSON 编码标量）
            // 孙管道有完整执行数据（消息/state/checkpoint），应随会话整链删除
            conn.execute(
                "INSERT INTO message_slots (tenant_id, pipeline_id, seq, message_id, run_id, created_at) \
                 VALUES ('default', 'grandchild-pipe', 1, 'm-gc', 'run-gc', ?1)",
                rusqlite::params![now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_checkpoints (pipeline_id, tenant_id, step_no, state_json, created_at) \
                 VALUES ('grandchild-pipe', 'default', 1, '{}', ?1)",
                rusqlite::params![now],
            )
            .unwrap();
            // 无关会话 + 其管道（隔离对照：血缘链删除不得波及）
            conn.execute(
                "INSERT INTO sessions (thread_id, title, current_state, tenant_id, created_at, updated_at) \
                 VALUES ('thread-other', 'other', 'active', 'default', ?1, ?1)",
                rusqlite::params![now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_sessions (pipeline_id, thread_id, tenant_id, created_at) \
                 VALUES ('other-pipe', 'thread-other', 'default', ?1)",
                rusqlite::params![now],
            )
            .unwrap();
        }
        // 血缘行经真实写面落库（编码契约：field_value 为 JSON 标量）
        store
            .upsert_state_field(
                "sub-pipe",
                "default",
                "lineage.parent_pipeline_id",
                &serde_json::json!("main-pipe"),
            )
            .unwrap();
        store
            .upsert_state_field(
                "grandchild-pipe",
                "default",
                "lineage.parent_pipeline_id",
                &serde_json::json!("sub-pipe"),
            )
            .unwrap();
        store
            .upsert_state_field(
                "grandchild-pipe",
                "default",
                "task.id",
                &serde_json::json!("grandchild-pipe"),
            )
            .unwrap();

        let deleted = store.delete_session(tid).await.unwrap();
        assert_eq!(deleted.len(), 3, "应删根+子+孙三个管道");
        for pid in ["main-pipe", "sub-pipe", "grandchild-pipe"] {
            assert!(deleted.iter().any(|d| d == pid), "清单缺 {pid}");
        }

        let conn = store.conn.lock();
        let count = |sql: &str| -> i64 { conn.query_row(sql, [], |r| r.get::<_, i64>(0)).unwrap() };
        assert_eq!(count("SELECT COUNT(*) FROM sessions"), 1, "无关会话应保留");
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_sessions"),
            1,
            "仅无关管道绑定应保留"
        );
        assert_eq!(
            count("SELECT COUNT(*) FROM message_slots"),
            0,
            "孙管道消息应删除"
        );
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_state"),
            0,
            "子/孙管道 state 行应删除"
        );
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_checkpoints"),
            0,
            "孙管道 checkpoint 应删除"
        );
    }

    /// 回归测试：delete_session 在映射表无行时，经 sessions.pipeline_ids（JSON）
    /// 兜底收集照样级联清理；其他会话的管道数据不受波及。
    ///
    /// 正常输入（JSON 内两个管道 id）、边界（无 run_id 的占位消息行）与
    /// 隔离对照（第三管道归其他会话）三组断言共同锁定收集范围语义。
    #[tokio::test]
    async fn test_delete_session_collects_pipeline_ids_from_json_fallback() {
        let store = SqliteStore::open_memory().unwrap();
        let tid = "thread-json-fallback";
        let now = chrono::Utc::now().to_rfc3339();

        {
            let conn = store.conn.lock();
            // 会话行只带 pipeline_ids JSON，不写 pipeline_sessions 映射行（兜底唯一入口）
            conn.execute(
                "INSERT INTO sessions (thread_id, title, current_state, tenant_id, created_at, updated_at, pipeline_ids) \
                 VALUES (?1, ?2, 'active', 'default', ?3, ?3, ?4)",
                rusqlite::params![tid, "json-fallback", now, r#"["p-aaa","p-bbb"]"#],
            )
            .unwrap();
            // 兜底收集到的管道：有 run 的消息 → 应被级联删除
            conn.execute(
                "INSERT INTO message_slots (tenant_id, pipeline_id, seq, message_id, run_id, created_at) \
                 VALUES ('default', 'p-aaa', 1, 'm1', 'run-json-1', ?1)",
                rusqlite::params![now],
            )
            .unwrap();
            // 无 run_id 的流式占位行：跳过，不得抛错回滚
            conn.execute(
                "INSERT INTO message_slots (tenant_id, pipeline_id, seq, message_id, run_id, created_at) \
                 VALUES ('default', 'p-bbb', 1, 'm2-null', NULL, ?1)",
                rusqlite::params![now],
            )
            .unwrap();
            // 隔离对照：属于其他会话的管道，一个字节都不能少
            conn.execute(
                "INSERT INTO message_slots (tenant_id, pipeline_id, seq, message_id, run_id, created_at) \
                 VALUES ('default', 'p-other', 1, 'm3', 'run-json-keep', ?1)",
                rusqlite::params![now],
            )
            .unwrap();
        }

        store.delete_session(tid).await.unwrap();

        let conn = store.conn.lock();
        let count = |sql: &str| -> i64 { conn.query_row(sql, [], |r| r.get::<_, i64>(0)).unwrap() };
        assert_eq!(
            count("SELECT COUNT(*) FROM sessions"),
            0,
            "目标会话应删除（库中仅此一个会话）"
        );
        assert_eq!(
            count("SELECT COUNT(*) FROM message_slots"),
            1,
            "应只剩隔离对照消息"
        );
        assert_eq!(
            count("SELECT COUNT(*) FROM message_slots WHERE message_id = 'm3'"),
            1,
            "其他会话的消息不应误删"
        );
    }

    /// 回归测试：delete_session 级联必须覆盖 state 两表与 pending 输入队列
    /// （pipeline_state / pipeline_checkpoints / pipeline_pending_inputs）。
    ///
    /// 任务列表从 pipeline_state 的 `task.*` 键派生，pending 队列重启后被
    /// 消费续跑——任一残留都会让已删会话的任务以幽灵形态存活（重启也不
    /// 消失）。隔离对照：其他会话管道的同表行不得误删。
    #[tokio::test]
    async fn test_delete_session_cascades_state_and_pending_tables() {
        let store = SqliteStore::open_memory().unwrap();
        let tid = "thread-ghost-cascade";
        let now = chrono::Utc::now().to_rfc3339();

        {
            let conn = store.conn.lock();
            conn.execute(
                "INSERT INTO sessions (thread_id, title, current_state, tenant_id, created_at, updated_at) \
                 VALUES (?1, ?2, 'active', 'default', ?3, ?3)",
                rusqlite::params![tid, "ghost-cascade", now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_sessions (pipeline_id, thread_id, tenant_id, created_at) \
                 VALUES ('p-ghost', ?1, 'default', ?2)",
                rusqlite::params![tid, now],
            )
            .unwrap();
            // 隔离对照：属于其他会话的管道
            conn.execute(
                "INSERT INTO pipeline_sessions (pipeline_id, thread_id, tenant_id, created_at) \
                 VALUES ('p-keep', 'thread-other', 'default', ?1)",
                rusqlite::params![now],
            )
            .unwrap();
            // 目标管道：state 标量 + checkpoint 快照 + pending 输入各一行（应全删）
            conn.execute(
                "INSERT INTO pipeline_state (tenant_id, pipeline_id, field_key, value, value_kind, updated_at) \
                 VALUES ('default', 'p-ghost', 'task.status', 'running', 'str', ?1)",
                rusqlite::params![now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_checkpoints (tenant_id, pipeline_id, checkpoint_id, step_no, state_json, created_at) \
                 VALUES ('default', 'p-ghost', 'cp-ghost', 0, '{}', ?1)",
                rusqlite::params![now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_pending_inputs (id, pipeline_id, tenant_id, client_message_id, created_at, request) \
                 VALUES ('pin-ghost', 'p-ghost', 'default', '', ?2, ?1)",
                rusqlite::params![
                    format!(
                        "{{\"thread_id\":{}, \"user_id\":\"u1\", \"pipeline_id\":\"p-ghost\", \"content\":\"hi\", \"client_message_id\":\"\", \"source\":\"user\", \"execution_context\":null, \"state_overlay\":null, \"pipeline_config_id\":null}}",
                        serde_json::to_string(tid).unwrap()
                    ),
                    now
                ],
            )
            .unwrap();
            // 对照管道：同表各留一行（不应误删）
            conn.execute(
                "INSERT INTO pipeline_state (tenant_id, pipeline_id, field_key, value, value_kind, updated_at) \
                 VALUES ('default', 'p-keep', 'task.status', 'running', 'str', ?1)",
                rusqlite::params![now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_checkpoints (tenant_id, pipeline_id, checkpoint_id, step_no, state_json, created_at) \
                 VALUES ('default', 'p-keep', 'cp-keep', 0, '{}', ?1)",
                rusqlite::params![now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_pending_inputs (id, pipeline_id, tenant_id, client_message_id, created_at, request) \
                 VALUES ('pin-keep', 'p-keep', 'default', '', ?1, ?2)",
                rusqlite::params![
                    now,
                    "{\"thread_id\":\"thread-other\", \"user_id\":\"u1\", \"pipeline_id\":\"p-keep\", \"content\":\"hi\", \"client_message_id\":\"\", \"source\":\"user\", \"execution_context\":null, \"state_overlay\":null, \"pipeline_config_id\":null}"
                ],
            )
            .unwrap();
        }

        store.delete_session(tid).await.unwrap();

        let conn = store.conn.lock();
        let count = |sql: &str| -> i64 { conn.query_row(sql, [], |r| r.get::<_, i64>(0)).unwrap() };
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_state WHERE pipeline_id = 'p-ghost'"),
            0,
            "目标管道 state 应删除（任务面板幽灵行数据源）"
        );
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_checkpoints WHERE pipeline_id = 'p-ghost'"),
            0,
            "目标管道 checkpoint 应删除（冷读兜底会重建幽灵任务）"
        );
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_pending_inputs WHERE pipeline_id = 'p-ghost'"),
            0,
            "目标管道 pending 输入应删除（重启后被消费令任务复活）"
        );
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_state WHERE pipeline_id = 'p-keep'"),
            1,
            "其他会话管道 state 不应误删"
        );
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_checkpoints WHERE pipeline_id = 'p-keep'"),
            1,
            "其他会话管道 checkpoint 不应误删"
        );
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_pending_inputs WHERE pipeline_id = 'p-keep'"),
            1,
            "其他会话管道 pending 输入不应误删"
        );
    }

    /// 回归测试：删除后的写屏障——删除提交后，在途 run 的迟到写入
    /// （state/trace/checkpoint/消息/映射/pending）一律丢弃，不得把删掉的
    /// 管道重新写回库（2026-11-10 装机实证：删会话后在途 run 把整份 state
    /// 28 行整批复活，并继续派生新子管道）。
    #[tokio::test]
    async fn test_deleted_pipeline_write_barrier_blocks_resurrection() {
        let store = SqliteStore::open_memory().unwrap();
        let tid = "thread-write-barrier";
        let pid = "pipe-write-barrier";
        let now = chrono::Utc::now().to_rfc3339();
        {
            let conn = store.conn.lock();
            conn.execute(
                "INSERT INTO sessions (thread_id, title, current_state, tenant_id, created_at, updated_at) \
                 VALUES (?1, 'wb', 'active', 'default', ?2, ?2)",
                rusqlite::params![tid, now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_sessions (pipeline_id, thread_id, tenant_id, created_at) \
                 VALUES (?1, ?2, 'default', ?3)",
                rusqlite::params![pid, tid, now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_state (tenant_id, pipeline_id, field_key, value, value_kind, updated_at) \
                 VALUES ('default', ?1, 'task.status', 'running', 'str', ?2)",
                rusqlite::params![pid, now],
            )
            .unwrap();
        }
        store.delete_session(tid).await.unwrap();
        assert!(
            crate::deleted_pipelines::is_deleted(pid),
            "删除提交后必须登记墓碑"
        );

        // 模拟在途 run 的迟到写：全部应被屏障丢弃
        store
            .upsert_state_fields(
                pid,
                "default",
                &serde_json::json!({"task.status": "running", "run_status": "running"})
                    .as_object()
                    .unwrap()
                    .clone(),
            )
            .unwrap();
        store
            .append_trace(TraceEntry {
                trace_id: "trace-wb".into(),
                pipeline_id: pid.into(),
                seq: 0,
                plugin_id: "p".into(),
                patch_type: PatchType::StateUpdate,
                patch_data: json!({}),
                created_at: now.clone(),
            })
            .await
            .unwrap();
        store.save_checkpoint(pid, "default", 1).unwrap();
        store
            .apply_messages_ops_to_table(
                pid,
                "default",
                &[json!({"op": "set", "seq": 0, "msg": {"role": "user", "content": "迟到的消息"}})],
            )
            .unwrap();
        store
            .link_pipeline_session(pid, tid, "default")
            .await
            .unwrap();
        store
            .enqueue_pending_input(
                "default",
                &PendingInputRecord {
                    id: "pin-wb".into(),
                    tenant_id: "default".into(),
                    created_at: now.clone(),
                    request: DispatchRequest {
                        thread_id: tid.into(),
                        user_id: "u1".into(),
                        pipeline_id: pid.into(),
                        content: "迟到的排队消息".into(),
                        client_message_id: "cmid-wb".into(),
                        source: agentos_core::types::PendingInputSource::User,
                        execution_context: None,
                        state_overlay: None,
                        pipeline_config_id: None,
                    },
                },
            )
            .unwrap();

        // 区分度对照：屏障按 pipeline_id 生效，无关管道写入照常
        store
            .upsert_state_fields(
                "pipe-write-barrier-other",
                "default",
                &serde_json::json!({"task.status": "running"})
                    .as_object()
                    .unwrap()
                    .clone(),
            )
            .unwrap();

        let conn = store.conn.lock();
        let count = |sql: &str| -> i64 { conn.query_row(sql, [], |r| r.get::<_, i64>(0)).unwrap() };
        for (table, column) in [
            ("traces", "pipeline_id"),
            ("message_slots", "pipeline_id"),
            ("pipeline_state", "pipeline_id"),
            ("pipeline_checkpoints", "pipeline_id"),
            ("pipeline_pending_inputs", "pipeline_id"),
            ("pipeline_sessions", "pipeline_id"),
        ] {
            let sql = format!("SELECT COUNT(*) FROM {table} WHERE {column} = '{pid}'");
            assert_eq!(count(&sql), 0, "{table} 不得被迟到写入复活");
        }
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_state WHERE pipeline_id = 'pipe-write-barrier-other'"),
            1,
            "无关管道的写入不得被误丢（屏障按 id 生效）"
        );
    }

    /// 回归测试：删除前挂起——会话级联清单（含血缘后代）内所有 running run
    /// 置 suspended 并回传 run_id（调用方据此发停止信号），收窄"删后仍跑"
    /// 的窗口；数据面终态由删除墓碑写屏障兜底。
    #[tokio::test]
    async fn test_suspend_cascade_runs_suspends_all_running() {
        let store = SqliteStore::open_memory().unwrap();
        let tid = "thread-suspend-cascade";
        let now = chrono::Utc::now().to_rfc3339();
        {
            let conn = store.conn.lock();
            conn.execute(
                "INSERT INTO sessions (thread_id, title, current_state, tenant_id, created_at, updated_at) \
                 VALUES (?1, 'suspend', 'active', 'default', ?2, ?2)",
                rusqlite::params![tid, now],
            )
            .unwrap();
            for (pid, run_id) in [
                ("pipe-suspend-main", "run-suspend-main"),
                ("pipe-suspend-child", "run-suspend-child"),
            ] {
                conn.execute(
                    "INSERT INTO pipeline_sessions (pipeline_id, thread_id, tenant_id, created_at) \
                     VALUES (?1, ?2, 'default', ?3)",
                    rusqlite::params![pid, tid, now],
                )
                .unwrap();
                for (key, value) in [("run_id", run_id), ("run_status", "running")] {
                    conn.execute(
                        "INSERT INTO pipeline_state (tenant_id, pipeline_id, field_key, value, value_kind, updated_at) \
                         VALUES ('default', ?1, ?2, ?3, 'str', ?4)",
                        rusqlite::params![pid, key, value, now],
                    )
                    .unwrap();
                }
            }
        }
        // 子管道经血缘挂到主管道（级联清单必须沿血缘收口）
        store
            .upsert_state_field(
                "pipe-suspend-child",
                "default",
                "lineage.parent_pipeline_id",
                &serde_json::json!("pipe-suspend-main"),
            )
            .unwrap();

        let run_ids = store.suspend_cascade_runs(tid).await.unwrap();
        assert_eq!(
            run_ids.len(),
            2,
            "主管道与血缘子管道的 run 都要挂起: {run_ids:?}"
        );
        assert!(run_ids.contains(&"run-suspend-main".to_string()));
        assert!(run_ids.contains(&"run-suspend-child".to_string()));

        let conn = store.conn.lock();
        let count = |sql: &str| -> i64 { conn.query_row(sql, [], |r| r.get::<_, i64>(0)).unwrap() };
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_state WHERE field_key='run_status' AND value='suspended'"),
            2,
            "两条管道的运行状态都应置 suspended（llm 取消感知的权威信号）"
        );
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_state WHERE field_key='run_status' AND value='running'"),
            0
        );
    }

    /// 回归测试：session_exists 跨租户判定（thread_id 主键全局唯一），删除后
    /// 返回 false——派生创建闸门据此拒绝已删会话下的孤儿出生。
    #[tokio::test]
    async fn test_session_exists_is_tenant_agnostic() {
        let store = SqliteStore::open_memory().unwrap();
        let tid = "thread-exists-u";
        let now = chrono::Utc::now().to_rfc3339();
        {
            let conn = store.conn.lock();
            conn.execute(
                "INSERT INTO sessions (thread_id, title, current_state, tenant_id, created_at, updated_at) \
                 VALUES (?1, 'exists', 'active', 'u-tenant', ?2, ?2)",
                rusqlite::params![tid, now],
            )
            .unwrap();
        }
        // 无租户 scope（默认 default）也能查到 u-tenant 会话
        assert!(
            store.session_exists(tid).await.unwrap(),
            "跨租户会话必须可见"
        );
        assert!(!store.session_exists("thread-no-such").await.unwrap());
        // 删除按会话自身租户执行（删除过滤语义不变）
        let tenant =
            agentos_core::types::TenantContext::new("u-tenant".to_string(), tid.to_string());
        agentos_tenant::scope(tenant, async { store.delete_session(tid).await })
            .await
            .unwrap();
        assert!(
            !store.session_exists(tid).await.unwrap(),
            "删除后必须不可见"
        );
    }

    /// 回归测试：`task.owned.<id>` 持有的下级管道随会话/任务级联删除。
    ///
    /// review 等派生管道以 `lineage.root` 根形式出生（不挂父血缘），归属只靠
    /// 父管道的 `task.owned.<id>` 登记键——不展开持有引用就整条残留成孤儿。
    /// 区分度断言：未被任何被删管道持有的无关管道不得误删。
    #[tokio::test]
    async fn test_delete_session_cascades_owned_child_pipeline() {
        let store = SqliteStore::open_memory().unwrap();
        let tid = "thread-owned-child";
        let now = chrono::Utc::now().to_rfc3339();
        {
            let conn = store.conn.lock();
            conn.execute(
                "INSERT INTO sessions (thread_id, title, current_state, tenant_id, created_at, updated_at) \
                 VALUES (?1, 'owned', 'active', 'default', ?2, ?2)",
                rusqlite::params![tid, now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_sessions (pipeline_id, thread_id, tenant_id, created_at) \
                 VALUES ('pipe-owned-main', ?1, 'default', ?2)",
                rusqlite::params![tid, now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_state (tenant_id, pipeline_id, field_key, value, value_kind, updated_at) \
                 VALUES ('default', 'pipe-owned-review', 'lineage.root', 'true', 'bool', ?1)",
                rusqlite::params![now],
            )
            .unwrap();
            // 无关管道（同租户，不被持有，不得误删）
            conn.execute(
                "INSERT INTO pipeline_state (tenant_id, pipeline_id, field_key, value, value_kind, updated_at) \
                 VALUES ('default', 'pipe-owned-bystander', 'lineage.root', 'true', 'bool', ?1)",
                rusqlite::params![now],
            )
            .unwrap();
        }
        // 主管道持有复盘子管道（review 出生形态：根血缘 + 持有登记键）
        store
            .upsert_state_field(
                "pipe-owned-main",
                "default",
                "task.owned.pipe-owned-review.title",
                &serde_json::json!("复盘"),
            )
            .unwrap();

        let deleted = store.delete_session(tid).await.unwrap();
        assert!(
            deleted.contains(&"pipe-owned-review".to_string()),
            "持有登记的子管道应进删除清单: {deleted:?}"
        );

        let conn = store.conn.lock();
        let count = |sql: &str| -> i64 { conn.query_row(sql, [], |r| r.get::<_, i64>(0)).unwrap() };
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_state WHERE pipeline_id = 'pipe-owned-review'"),
            0,
            "复盘子管道 state 应随会话删除"
        );
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_state WHERE pipeline_id = 'pipe-owned-bystander'"),
            1,
            "未被持有的无关管道不得误删"
        );
    }

    /// 损坏库 open 的双相契约（单测内串行验证，env 变量进程级共享不可并行）：
    ///
    /// 默认 fail-closed：先备份现场（.corrupt-*），再返回明确错误中止启动——
    /// 错误信息必须含备份路径与恢复指引，绝不静默重建空库继续跑；
    /// 设 AGENTOS_DB_AUTO_REBUILD=1：备份现场后重建空库继续，新库可正常读写。
    #[tokio::test]
    async fn test_open_corrupt_db_fail_closed_by_default_and_rebuild_optin() {
        // 模拟损坏的 SQLite 文件：文件头不是 "SQLite format 3"（进程崩溃/磁盘异常场景）
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("agentos_kernel.db");
        std::fs::write(&db_path, vec![0xDE_u8; 8192]).unwrap();

        // ── 相位一：默认 fail-closed ──
        std::env::remove_var("AGENTOS_DB_AUTO_REBUILD");
        let err = match SqliteStore::open(db_path.to_str().unwrap()) {
            Err(e) => e,
            Ok(_) => panic!("默认路径损坏库必须 fail-closed 拒绝打开"),
        };
        let msg = err.to_string();
        assert!(
            msg.contains(".corrupt-"),
            "错误信息必须含备份现场路径前缀: {msg}"
        );
        assert!(
            msg.contains("AGENTOS_DB_AUTO_REBUILD"),
            "错误信息必须含恢复指引（重建开关）: {msg}"
        );

        // 损坏文件应被备份保留现场（agentos_kernel.db.corrupt-*），且原路径已撤位
        let backup_names: Vec<String> = std::fs::read_dir(dir.path())
            .unwrap()
            .filter_map(|e| e.ok())
            .map(|e| e.file_name().to_string_lossy().to_string())
            .filter(|n| n.starts_with("agentos_kernel.db.corrupt-"))
            .collect();
        assert!(
            !backup_names.is_empty(),
            "损坏文件应被备份保留现场，实际: {backup_names:?}"
        );

        // ── 相位二：显式选择自动重建（AGENTOS_DB_AUTO_REBUILD=1）──
        std::env::set_var("AGENTOS_DB_AUTO_REBUILD", "1");
        let store = SqliteStore::open(db_path.to_str().unwrap()).unwrap();
        std::env::remove_var("AGENTOS_DB_AUTO_REBUILD");

        store
            .record_run_start(
                "pipe_self_heal",
                "default",
                "run_self_heal",
                "hash_abc",
                "2026-10-15T00:00:00+00:00",
            )
            .unwrap();
        let run = store.get_run("run_self_heal").await.unwrap();
        assert_eq!(run.run_id, "run_self_heal");
    }

    /// 运行簿记事务体契约：upsert_state_fields_tx 在调用方事务内写入的运行键
    /// 事务内即可见，回滚则整批俱灭——证明批量簿记写在同一事务、不存在
    /// autocommit 半态窗口。
    #[test]
    fn test_run_bookkeeping_in_tx_writes_and_rolls_back_atomically() {
        let mut conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(&ddl_sql()).unwrap();

        let mut fields = serde_json::Map::new();
        fields.insert("run_id".to_string(), json!("run_tx"));
        fields.insert("run_status".to_string(), json!("running"));
        fields.insert(
            "run_started_at".to_string(),
            json!("2026-09-11T00:00:00+00:00"),
        );

        let count_sql = "SELECT COUNT(*) FROM pipeline_state \
             WHERE pipeline_id = 'pipe_tx' AND tenant_id = 'tenant-1'";
        {
            let tx = conn.transaction().unwrap();
            SqliteStore::upsert_state_fields_tx(&tx, "pipe_tx", "tenant-1", &fields, &[]).unwrap();
            let n: i64 = tx.query_row(count_sql, [], |r| r.get(0)).unwrap();
            assert_eq!(n, 3, "事务内三个运行键必须同时可见");
            tx.rollback().unwrap();
        }
        let n_after: i64 = conn.query_row(count_sql, [], |r| r.get(0)).unwrap();
        assert_eq!(n_after, 0, "回滚必须整批俱灭（同一事务写入）");
    }

    /// 正常库不应被误备份重建（自愈只针对损坏场景，健康库原样打开）。
    #[tokio::test]
    async fn test_open_healthy_db_no_backup() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("healthy.db");
        let store = SqliteStore::open(db_path.to_str().unwrap()).unwrap();
        store
            .record_run_start(
                "pipe_healthy",
                "default",
                "run_healthy",
                "hash_abc",
                "2026-10-15T00:00:00+00:00",
            )
            .unwrap();
        let run = store.get_run("run_healthy").await.unwrap();
        assert_eq!(run.run_id, "run_healthy");

        // 不应产生任何 .corrupt-* 备份文件
        let corrupt_files: Vec<String> = std::fs::read_dir(dir.path())
            .unwrap()
            .filter_map(|e| e.ok())
            .map(|e| e.file_name().to_string_lossy().to_string())
            .filter(|n| n.contains(".corrupt-"))
            .collect();
        assert!(
            corrupt_files.is_empty(),
            "健康库不应产生备份: {corrupt_files:?}"
        );
    }

    /// 任务删除语义：delete_pipeline 按 pipeline_id 级联清空
    /// traces/message_slots/pipeline_state/pipeline_checkpoints/
    /// pipeline_pending_inputs/pipeline_sessions，单事务；无记录时幂等返回 Ok。
    #[tokio::test]
    async fn test_delete_pipeline_cascades_all_data() {
        let store = SqliteStore::open_memory().unwrap();
        let pid = "pipeline-del-test";
        let now = chrono::Utc::now().to_rfc3339();

        {
            let conn = store.conn.lock();
            conn.execute(
                "INSERT INTO pipeline_sessions (pipeline_id, thread_id, tenant_id, created_at)                  VALUES (?1, ?2, 'default', ?3)",
                rusqlite::params![pid, "thread-del", now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO message_slots (tenant_id, pipeline_id, seq, message_id, run_id, created_at)                  VALUES ('default', ?1, 1, 'm-del-1', 'run-del-1', ?2)",
                rusqlite::params![pid, now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO traces (trace_id, pipeline_id, seq, plugin_id, patch_type, patch_data, tenant_id, created_at) VALUES ('t-del-1', 'pipeline-del-test', 0, 'p', 'state_update', '{}', 'default', ?1)",
                rusqlite::params![now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_state (tenant_id, pipeline_id, field_key, value, value_kind, updated_at) VALUES ('default', ?1, 'task.status', 'running', 'str', ?2)",
                rusqlite::params![pid, now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_checkpoints (tenant_id, pipeline_id, checkpoint_id, step_no, state_json, created_at)                  VALUES ('default', ?1, 'cp-1', 0, '{}', ?2)",
                rusqlite::params![pid, now],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO pipeline_pending_inputs (id, pipeline_id, tenant_id, client_message_id, created_at, request)                  VALUES ('pin-del-1', ?1, 'default', '', ?2, ?3)",
                rusqlite::params![
                    pid,
                    now,
                    format!(
                        "{{\"thread_id\":\"thread-del\", \"user_id\":\"u1\", \"pipeline_id\":{}, \"content\":\"hi\", \"client_message_id\":\"\", \"source\":\"user\", \"execution_context\":null, \"state_overlay\":null, \"pipeline_config_id\":null}}",
                        serde_json::to_string(pid).unwrap()
                    )
                ],
            )
            .unwrap();
        }

        store.delete_pipeline(pid).await.unwrap();

        let conn = store.conn.lock();
        let count = |sql: &str| -> i64 { conn.query_row(sql, [], |r| r.get::<_, i64>(0)).unwrap() };
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_sessions"),
            0,
            "映射应删除"
        );
        assert_eq!(count("SELECT COUNT(*) FROM message_slots"), 0, "消息应删除");
        assert_eq!(count("SELECT COUNT(*) FROM traces"), 0, "traces 应删除");
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_state"),
            0,
            "state 应删除"
        );
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_checkpoints"),
            0,
            "checkpoints 应删除"
        );
        assert_eq!(
            count("SELECT COUNT(*) FROM pipeline_pending_inputs"),
            0,
            "pending 输入应删除"
        );
    }

    /// 幂等：删除不存在的管道返回 Ok，且不影响其它管道数据。
    #[tokio::test]
    async fn test_delete_pipeline_idempotent_keeps_others() {
        let store = SqliteStore::open_memory().unwrap();
        let now = chrono::Utc::now().to_rfc3339();

        {
            let conn = store.conn.lock();
            conn.execute(
                "INSERT INTO pipeline_state (tenant_id, pipeline_id, field_key, value, value_kind, updated_at) VALUES ('default', 'other-pipeline', 'task.status', 'running', 'str', ?1)",
                rusqlite::params![now],
            )
            .unwrap();
        }

        store.delete_pipeline("no-such-pipeline").await.unwrap();

        let conn = store.conn.lock();
        let count: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM pipeline_state WHERE pipeline_id = 'other-pipeline'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(count, 1, "其它管道数据不应受影响");
    }

    #[tokio::test]
    async fn test_create_and_get_run() {
        let store = SqliteStore::open_memory().unwrap();
        store
            .record_run_start(
                "pipe_create_get",
                "default",
                "run_1",
                "config_hash_1",
                "2026-10-15T00:00:00+00:00",
            )
            .unwrap();

        let run = store.get_run("run_1").await.unwrap();
        assert_eq!(run.run_id, "run_1");
        assert_eq!(
            run.config_hash, "",
            "run_config_hash 已退役，投影恒空串（外形兼容）"
        );
        assert_eq!(run.tenant_id, "default");
        assert_eq!(run.status, RunStatus::Running);
        assert_eq!(run.current_branch, "main");
        assert_eq!(run.current_seq, 0);
        assert_eq!(
            run.pipeline_id.as_deref(),
            Some("pipe_create_get"),
            "投影携带反查所得管道"
        );
    }

    /// 统一管道管理查询：pipeline_state 运行键 × pipeline_sessions 联结合成
    /// （runs 表退役后每执行过的管道恰一条当前运行投影）。
    ///
    /// 覆盖：真实执行管道（带消息槽+会话映射）可查出且字段齐全；仅簿记、
    /// 无消息槽的管道同样出现（state 唯一真值，无需消息槽背书）；
    /// status 过滤生效；完成后 ended_at 可见。
    #[tokio::test]
    async fn test_list_pipelines_join() {
        let store = SqliteStore::open_memory().unwrap();
        store
            .record_run_start(
                "pipe_1",
                "default",
                "run_1",
                "hash_1",
                "2026-10-15T00:00:00+00:00",
            )
            .unwrap();
        store
            .link_pipeline_session("pipe_1", "thread_1", "default")
            .await
            .unwrap();
        store
            .apply_messages_ops_to_table(
                "pipe_1",
                "default",
                &[json!({
                    "op": "set",
                    "seq": 0,
                    "_run_id": "run_1",
                    "msg": {"role": "user", "content": "hi"},
                })],
            )
            .unwrap();

        // 仅簿记无消息槽：state 唯一真值下同样是一条当前运行投影
        store
            .record_run_start(
                "pipe_orphan",
                "default",
                "run_orphan",
                "hash_2",
                "2026-10-15T00:00:00+00:00",
            )
            .unwrap();

        let rows = store.list_pipelines_inner("default", None, 100).unwrap();
        assert_eq!(rows.len(), 2, "每执行过的管道恰一条投影，实际: {rows:?}");
        let r = rows
            .iter()
            .find(|r| r.pipeline_id.as_deref() == Some("pipe_1"))
            .expect("pipe_1 应出现");
        assert_eq!(r.run_id, "run_1");
        assert_eq!(
            r.thread_id.as_deref(),
            Some("thread_1"),
            "会话映射经 pipeline_sessions 联结"
        );
        assert_eq!(r.status, RunStatus::Running);
        assert!(r.ended_at.is_none());
        let orphan = rows
            .iter()
            .find(|r| r.pipeline_id.as_deref() == Some("pipe_orphan"))
            .expect("无消息槽的执行管道也应出现");
        assert_eq!(orphan.run_id, "run_orphan");
        assert_eq!(orphan.thread_id, None, "无会话映射 thread 为空");

        // status 过滤：completed 尚无为空；完成后可查到且 ended_at 就位
        let completed = store
            .list_pipelines_inner("default", Some("completed"), 100)
            .unwrap();
        assert!(completed.is_empty());
        store
            .set_run_status_projection("pipe_1", "default", RunStatus::Completed)
            .unwrap();
        let completed = store
            .list_pipelines_inner("default", Some("completed"), 100)
            .unwrap();
        assert_eq!(completed.len(), 1);
        assert_eq!(completed[0].pipeline_id.as_deref(), Some("pipe_1"));
        assert!(completed[0].ended_at.is_some());

        // 多租户隔离
        let other = store
            .list_pipelines_inner("other_tenant", None, 100)
            .unwrap();
        assert!(other.is_empty());
    }

    /// 回归（BUG-59）：仅有 run_status 簿记、缺 run_id / run_started_at 行的
    /// 管道（api 挂起/停止对未走 record_run_start 的管道单键写 run_status
    /// 投影），聚合列 MAX(run_id) 取 NULL——读取侧可空（缺失读作空串），
    /// 该管道照常列出，不得整列表报错。
    #[tokio::test]
    async fn test_list_pipelines_null_run_id_rows() {
        let store = SqliteStore::open_memory().unwrap();
        // 非终态（无 run_ended_at）与终态（补 run_ended_at）各一条，均无
        // run_id / run_started_at 行
        store
            .set_run_status_projection("pipe_norunid", "default", RunStatus::Suspended)
            .unwrap();
        store
            .set_run_status_projection("pipe_norunid_end", "default", RunStatus::Completed)
            .unwrap();

        let rows = store.list_pipelines_inner("default", None, 100).unwrap();
        assert_eq!(rows.len(), 2, "缺 run_id 行照常列出，实际: {rows:?}");
        let suspended = rows
            .iter()
            .find(|r| r.pipeline_id.as_deref() == Some("pipe_norunid"))
            .expect("仅 run_status 簿记的管道应出现");
        assert_eq!(suspended.run_id, "", "run_id 缺行读作空串（可空语义）");
        assert_eq!(suspended.status, RunStatus::Suspended);
        assert!(
            suspended.started_at.is_empty(),
            "run_started_at 缺行同读作空串"
        );
        assert!(suspended.ended_at.is_none());
        let completed = rows
            .iter()
            .find(|r| r.pipeline_id.as_deref() == Some("pipe_norunid_end"))
            .expect("终态无 run_id 管道应出现");
        assert_eq!(completed.run_id, "");
        assert_eq!(completed.status, RunStatus::Completed);
        assert!(completed.ended_at.is_some(), "run_ended_at 行在则照常读出");

        // status 过滤与租户隔离不受缺 run_id 行影响
        let filtered = store
            .list_pipelines_inner("default", Some("suspended"), 100)
            .unwrap();
        assert_eq!(filtered.len(), 1);
        assert_eq!(filtered[0].pipeline_id.as_deref(), Some("pipe_norunid"));
        assert!(store
            .list_pipelines_inner("other_tenant", None, 100)
            .unwrap()
            .is_empty());
    }

    #[tokio::test]
    async fn test_get_run_not_found() {
        let store = SqliteStore::open_memory().unwrap();
        let result = store.get_run("nonexistent").await;
        assert!(result.is_err());
    }

    #[tokio::test]
    async fn test_set_run_status_projection() {
        let store = SqliteStore::open_memory().unwrap();
        store
            .record_run_start(
                "pipe_2",
                "default",
                "run_2",
                "hash",
                "2026-10-15T00:00:00+00:00",
            )
            .unwrap();

        store
            .set_run_status_projection("pipe_2", "default", RunStatus::Suspended)
            .unwrap();
        let run = store.get_run("run_2").await.unwrap();
        assert_eq!(run.status, RunStatus::Suspended);
        assert!(run.ended_at.is_none(), "挂起非终态不补 run_ended_at");

        store
            .set_run_status_projection("pipe_2", "default", RunStatus::Completed)
            .unwrap();
        let run = store.get_run("run_2").await.unwrap();
        assert_eq!(run.status, RunStatus::Completed);
        assert!(run.ended_at.is_some(), "终态补 run_ended_at");
    }

    #[tokio::test]
    async fn test_store_and_get_blob() {
        let store = SqliteStore::open_memory().unwrap();
        let data = b"Hello, World!";
        let blob_id = store.store_blob(data, "text/plain").unwrap();

        // 元数据经 with_conn 直读 blobs 表验证
        let (mime_type, size_bytes): (String, i64) = store
            .with_conn(|c| {
                c.query_row(
                    "SELECT mime_type, size_bytes FROM blobs WHERE blob_id = ?1",
                    rusqlite::params![blob_id],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
            })
            .unwrap();
        assert_eq!(mime_type, "text/plain");
        assert_eq!(size_bytes, data.len() as i64);

        let loaded = store.get_blob(&blob_id).await.unwrap();
        assert_eq!(loaded, data);
    }

    #[tokio::test]
    async fn test_blob_dedup() {
        let store = SqliteStore::open_memory().unwrap();
        let data = b"same content";
        let id1 = store.store_blob(data, "text/plain").unwrap();
        let id2 = store.store_blob(data, "text/plain").unwrap();
        assert_eq!(id1, id2); // 相同内容应得到相同 blob_id
    }

    /// 验证 get_messages_by_pipeline 按 pipeline_id 隔离 + 游标分页。
    /// 这是修复"按 thread_id 查询跨会话混杂"的核心。
    #[tokio::test]
    async fn test_get_messages_by_pipeline_isolation_and_cursor() {
        use agentos_core::traits::MessageQueryOpts;
        let store = SqliteStore::open_memory().unwrap();

        // 管道 A：2 条（slots 播种，零兼容：读路径只走 message_slots）
        store.apply_messages_ops_to_table("pipeA", "default", &[
            serde_json::json!({"op": "set", "seq": 0, "msg": {"role": "user", "content": "a-u"}}),
            serde_json::json!({"op": "set", "seq": 1, "msg": {"role": "assistant", "content": "a-ai"}}),
        ]).unwrap();
        // 管道 B：2 条（不同 pipeline_id）
        store.apply_messages_ops_to_table("pipeB", "default", &[
            serde_json::json!({"op": "set", "seq": 0, "msg": {"role": "user", "content": "b-u"}}),
            serde_json::json!({"op": "set", "seq": 1, "msg": {"role": "assistant", "content": "b-ai"}}),
        ]).unwrap();

        // 隔离：查 pipeA 只返 A 的 2 条，不含 B
        let msgs_a = store
            .get_messages_by_pipeline("pipeA", MessageQueryOpts::default())
            .await
            .unwrap();
        assert_eq!(msgs_a.len(), 2);
        assert_eq!(msgs_a[0].role, "user");
        assert_eq!(msgs_a[0].content_preview.as_deref(), Some("a-u"));
        assert!(msgs_a
            .iter()
            .all(|m| m.pipeline_id.as_deref() == Some("pipeA")));

        // 游标：after_sequence=0 应只返 seq>0 的（即 a2）
        let after = store
            .get_messages_by_pipeline(
                "pipeA",
                MessageQueryOpts {
                    after_sequence: Some(0),
                    ..Default::default()
                },
            )
            .await
            .unwrap();
        assert_eq!(after.len(), 1);
        assert_eq!(after[0].content_preview.as_deref(), Some("a-ai"));

        // limit：限制 1 条
        let limited = store
            .get_messages_by_pipeline(
                "pipeA",
                MessageQueryOpts {
                    limit: Some(1),
                    ..Default::default()
                },
            )
            .await
            .unwrap();
        assert_eq!(limited.len(), 1);
    }

    /// 验证 session CRUD + pipeline_ids JSON 持久化 + upsert 更新。
    /// 会话是聚合管道引用的标签夹。
    #[tokio::test]
    async fn test_session_crud_and_pipeline_ids() {
        use agentos_core::traits::SessionListFilter;
        use agentos_core::types::SessionRecord;
        let store = SqliteStore::open_memory().unwrap();
        let now = chrono::Utc::now().to_rfc3339();

        // 创建会话：主管道 pid_main
        let s1 = SessionRecord {
            thread_id: "thread_1".to_string(),
            title: Some("会话一".to_string()),
            intent: Some("测试".to_string()),
            current_state: "active".to_string(),
            agent_id: Some("agentos".to_string()),
            active_pipeline_id: Some("pid_main".to_string()),
            pipeline_ids: vec!["pid_main".to_string()],
            metadata: Some(json!({ "session_type": "main_pipeline", "pinned": true })),
            created_at: now.clone(),
            updated_at: now.clone(),
            last_active_at: Some(now.clone()),
        };
        store.create_session(&s1).await.unwrap();

        // 读取：pipeline_ids JSON 正确反序列化
        let got = store.get_session("thread_1").await.unwrap().unwrap();
        assert_eq!(got.title.as_deref(), Some("会话一"));
        assert_eq!(got.pipeline_ids, vec!["pid_main".to_string()]);
        assert_eq!(got.active_pipeline_id.as_deref(), Some("pid_main"));
        assert_eq!(got.metadata.as_ref().unwrap()["pinned"], true);

        // upsert 更新：追加子管道 pid_sub，但 active 不动（不翻转既有 active 标记）
        let mut s1b = got.clone();
        s1b.pipeline_ids.push("pid_sub".to_string());
        s1b.updated_at = chrono::Utc::now().to_rfc3339();
        store.update_session(&s1b).await.unwrap();
        let got2 = store.get_session("thread_1").await.unwrap().unwrap();
        assert_eq!(got2.pipeline_ids, vec!["pid_main", "pid_sub"]);
        assert_eq!(
            got2.active_pipeline_id.as_deref(),
            Some("pid_main"),
            "子管道注册不应覆盖 active"
        );

        // 创建第二个会话（不同 session_type）
        let s2 = SessionRecord {
            thread_id: "thread_2".to_string(),
            title: None,
            intent: None,
            current_state: "active".to_string(),
            agent_id: None,
            active_pipeline_id: Some("pid2".to_string()),
            pipeline_ids: vec!["pid2".to_string()],
            metadata: Some(json!({ "session_type": "cli" })),
            created_at: now.clone(),
            updated_at: now.clone(),
            last_active_at: None,
        };
        store.create_session(&s2).await.unwrap();

        // list：按 session_type 过滤
        let main_only = store
            .list_sessions(SessionListFilter {
                session_type: Some("main_pipeline".to_string()),
                limit: Some(100),
            })
            .await
            .unwrap();
        assert_eq!(main_only.len(), 1);
        assert_eq!(main_only[0].thread_id, "thread_1");

        // list 全部（不过滤 session_type）
        let all = store
            .list_sessions(SessionListFilter::default())
            .await
            .unwrap();
        assert_eq!(all.len(), 2);

        // get 不存在的会话
        assert!(store.get_session("nonexistent").await.unwrap().is_none());

        // 删除会话：仅删标签夹行，幂等（删不存在的也 Ok）
        store.delete_session("thread_1").await.unwrap();
        assert!(
            store.get_session("thread_1").await.unwrap().is_none(),
            "删除后应查无记录"
        );
        assert_eq!(
            store
                .list_sessions(SessionListFilter::default())
                .await
                .unwrap()
                .len(),
            1,
            "只删了 thread_1，thread_2 应保留"
        );
        // 幂等：再删一次不报错
        store.delete_session("thread_1").await.unwrap();
    }

    /// 验证删除会话级联：主管道 + 子任务管道的 messages/traces/运行簿记全清，
    /// 映射表同步清理，且不误删其他会话数据。
    #[tokio::test]
    async fn test_delete_session_cascade_includes_sub_pipelines() {
        use agentos_core::types::SessionRecord;
        let store = SqliteStore::open_memory().unwrap();
        let now = chrono::Utc::now().to_rfc3339();

        // 会话 thread_1：主管道 pid_main + 子管道 pid_sub（不同 pipeline_id，同 thread_id）
        store
            .link_pipeline_session("pid_main", "thread_1", "default")
            .await
            .unwrap();
        store
            .link_pipeline_session("pid_sub", "thread_1", "default")
            .await
            .unwrap();
        let s1 = SessionRecord {
            thread_id: "thread_1".to_string(),
            title: None,
            intent: None,
            current_state: "active".to_string(),
            agent_id: None,
            active_pipeline_id: Some("pid_main".to_string()),
            pipeline_ids: vec!["pid_main".to_string()],
            metadata: None,
            created_at: now.clone(),
            updated_at: now.clone(),
            last_active_at: None,
        };
        store.create_session(&s1).await.unwrap();

        // 主管道数据：运行簿记 + 2 messages + 1 trace
        store
            .record_run_start(
                "pid_main",
                "default",
                "run_main",
                "h",
                "2026-10-15T00:00:00+00:00",
            )
            .unwrap();
        store.apply_messages_ops_to_table("pid_main", "default", &[
            serde_json::json!({"op": "set", "seq": 0, "msg": {"role": "user", "content": "u"}, "_run_id": "run_main"}),
            serde_json::json!({"op": "set", "seq": 1, "msg": {"role": "assistant", "content": "a"}, "_run_id": "run_main"}),
        ]).unwrap();
        store
            .append_trace(TraceEntry {
                trace_id: "t1".into(),
                pipeline_id: "pid_main".into(),
                seq: 0,
                plugin_id: "prepare".into(),
                patch_type: PatchType::StateUpdate,
                patch_data: json!({"k": "v"}),
                created_at: now.clone(),
            })
            .await
            .unwrap();

        // 子管道数据：运行簿记 + 1 message + 1 trace（独立 pipeline_id pid_sub）
        store
            .record_run_start(
                "pid_sub",
                "default",
                "run_sub",
                "h",
                "2026-10-15T00:00:00+00:00",
            )
            .unwrap();
        store.apply_messages_ops_to_table("pid_sub", "default", &[
            serde_json::json!({"op": "set", "seq": 0, "msg": {"role": "user", "content": "su"}, "_run_id": "run_sub"}),
        ]).unwrap();
        store
            .append_trace(TraceEntry {
                trace_id: "t2".into(),
                pipeline_id: "pid_sub".into(),
                seq: 0,
                plugin_id: "core".into(),
                patch_type: PatchType::StateUpdate,
                patch_data: json!({"k2": "v2"}),
                created_at: now.clone(),
            })
            .await
            .unwrap();

        // 另一会话 thread_2：数据应保留
        store
            .link_pipeline_session("pid_other", "thread_2", "default")
            .await
            .unwrap();
        let s2 = SessionRecord {
            thread_id: "thread_2".to_string(),
            title: None,
            intent: None,
            current_state: "active".to_string(),
            agent_id: None,
            active_pipeline_id: Some("pid_other".to_string()),
            pipeline_ids: vec!["pid_other".to_string()],
            metadata: None,
            created_at: now.clone(),
            updated_at: now.clone(),
            last_active_at: None,
        };
        store.create_session(&s2).await.unwrap();
        store
            .record_run_start(
                "pid_other",
                "default",
                "run_other",
                "h",
                "2026-10-15T00:00:00+00:00",
            )
            .unwrap();
        store.apply_messages_ops_to_table("pid_other", "default", &[
            serde_json::json!({"op": "set", "seq": 0, "msg": {"role": "user", "content": "ou"}, "_run_id": "run_other"}),
        ]).unwrap();

        // 删 thread_1：应级联清掉主管道 + 子管道全部数据
        store.delete_session("thread_1").await.unwrap();

        // thread_1 的数据应全部归零
        let pids = store
            .list_pipeline_ids_by_thread("thread_1", "default")
            .await
            .unwrap();
        assert!(pids.is_empty(), "映射表应已清理，无残留 pipeline_id");
        assert!(
            store.get_session("thread_1").await.unwrap().is_none(),
            "sessions 行应删除"
        );
        let main_msgs = store
            .get_messages_by_pipeline(
                "pid_main",
                agentos_core::traits::MessageQueryOpts::default(),
            )
            .await
            .unwrap();
        assert!(main_msgs.is_empty(), "主管道 messages 应清空");
        let sub_msgs = store
            .get_messages_by_pipeline("pid_sub", agentos_core::traits::MessageQueryOpts::default())
            .await
            .unwrap();
        assert!(sub_msgs.is_empty(), "子管道 messages 应清空");
        // 轨迹残留经 with_conn 直读 traces 表验证
        let residual: Vec<String> = store
            .with_conn(|c| {
                let mut stmt = c.prepare(
                    "SELECT pipeline_id FROM traces WHERE pipeline_id IN ('pid_main', 'pid_sub')",
                )?;
                let rows = stmt.query_map([], |r| r.get::<_, String>(0))?;
                rows.collect()
            })
            .unwrap();
        assert!(residual.is_empty(), "traces 应清空");

        // thread_2 数据应保留
        assert!(
            store.get_session("thread_2").await.unwrap().is_some(),
            "thread_2 应保留"
        );
        let other_msgs = store
            .get_messages_by_pipeline(
                "pid_other",
                agentos_core::traits::MessageQueryOpts::default(),
            )
            .await
            .unwrap();
        assert_eq!(other_msgs.len(), 1, "thread_2 的 messages 不应被误删");

        // 幂等：再删一次不报错
        store.delete_session("thread_1").await.unwrap();
    }

    /// 按管道唯一坐标反查所属会话 thread_id（chat.send_message 注入分支坐标解析）。
    /// 只查 pipeline_sessions：命中返回真实 thread、未命中 None（不做 sessions 回退）。
    #[tokio::test]
    async fn test_get_thread_id_by_pipeline() {
        let store = SqliteStore::open_memory().unwrap();
        store
            .link_pipeline_session("12hex_main", "thread-abc", "default")
            .await
            .unwrap();
        store
            .link_pipeline_session("12hex_sub", "thread-abc", "default")
            .await
            .unwrap();

        // 命中：主管道 / 子任务管道均解析回所属会话 thread
        assert_eq!(
            store.get_thread_id_by_pipeline("12hex_main").await.unwrap(),
            Some("thread-abc".to_string()),
            "主管道应解析出所属 thread"
        );
        assert_eq!(
            store.get_thread_id_by_pipeline("12hex_sub").await.unwrap(),
            Some("thread-abc".to_string()),
            "子任务管道应解析出所属 thread"
        );

        // 未命中：孤儿/伪造 id → None（调用方据此报协议错误），无 sessions 回退
        assert_eq!(
            store.get_thread_id_by_pipeline("orphan").await.unwrap(),
            None,
            "无映射的 pipeline_id 应返回 None"
        );

        // 边界：空串同样 None（不 panic、不误报）
        assert_eq!(
            store.get_thread_id_by_pipeline("").await.unwrap(),
            None,
            "空 pipeline_id 应返回 None"
        );
    }

    #[tokio::test]
    async fn test_append_trace_reads_back_in_seq_order() {
        let store = SqliteStore::open_memory().unwrap();

        // 追加 3 条 trace（构造方 seq 恒 0，存储层写入时自动分配 MAX(seq)+1）
        for i in 0..3u32 {
            let entry = TraceEntry {
                trace_id: format!("trace_{i}"),
                pipeline_id: "pipe_trace_seq".to_string(),
                seq: 0,
                plugin_id: format!("plugin_{i}"),
                patch_type: PatchType::StateUpdate,
                patch_data: json!({"key": format!("value_{}", i)}),
                created_at: chrono::Utc::now().to_rfc3339(),
            };
            store.append_trace(entry).await.unwrap();
        }

        // 落库行经 with_conn 直读验证：seq 自动分配 0/1/2（日志序），读取按 seq 升序
        let rows: Vec<(u32, String, String)> = store
            .with_conn(|c| {
                let mut stmt = c.prepare(
                    "SELECT seq, plugin_id, patch_data FROM traces \
                     WHERE pipeline_id = 'pipe_trace_seq' ORDER BY seq ASC",
                )?;
                let rows = stmt.query_map([], |r| {
                    Ok((
                        r.get::<_, u32>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                    ))
                })?;
                rows.collect()
            })
            .unwrap();
        assert_eq!(rows.len(), 3);
        let seqs: Vec<u32> = rows.iter().map(|r| r.0).collect();
        assert_eq!(seqs, vec![0, 1, 2], "seq 由存储层自动分配 MAX(seq)+1");
        assert_eq!(rows[0].1, "plugin_0");
        assert_eq!(rows[2].1, "plugin_2");
        let patch_1: serde_json::Value = serde_json::from_str(&rows[1].2).unwrap();
        assert_eq!(patch_1["key"], "value_1");
    }

    /// P0-5 关键验收：跨租户隔离。
    ///
    /// 租户 A 写入数据后，切换到租户 B 的 task_local 作用域：
    /// - get_run / get_messages 必须读不到 A 的数据（隔离生效）
    /// - 切回 A 作用域后仍可读到（数据未丢失）
    ///
    /// tenant_id 通过 task_local 隐式传递，StorageBackend trait 签名不变。
    #[tokio::test]
    async fn test_cross_tenant_isolation() {
        let store = SqliteStore::open_memory().unwrap();

        // 租户 A：创建 run + 追加消息
        let ctx_a = TenantContext::new("tenant_a", "session_a");
        agentos_tenant::scope(ctx_a, async {
            store
                .record_run_start(
                    "pid_a",
                    "tenant_a",
                    "run_a",
                    "hash_a",
                    "2026-10-15T00:00:00+00:00",
                )
                .unwrap();
            store
                .apply_messages_ops_to_table("pid_a", "tenant_a", &[
                    serde_json::json!({"op": "set", "seq": 0, "msg": {"role": "user", "content": "hi-a"}, "_run_id": "run_a"}),
                ])
                .unwrap();

            // 自身作用域内可读到
            let run = store.get_run("run_a").await.unwrap();
            assert_eq!(run.tenant_id, "tenant_a");
            let msgs = store.get_slot_messages_by_pipeline("pid_a", "tenant_a", agentos_core::traits::MessageQueryOpts::default()).unwrap();
            assert_eq!(msgs.len(), 1);
        })
        .await;

        // 切换到租户 B 的作用域：必须读不到 A 的数据
        let ctx_b = TenantContext::new("tenant_b", "session_b");
        agentos_tenant::scope(ctx_b, async {
            let run_result = store.get_run("run_a").await;
            assert!(
                run_result.is_err(),
                "tenant B must not see tenant A's run (isolation)"
            );
            let msgs = store
                .get_slot_messages_by_pipeline(
                    "pid_a",
                    "tenant_b",
                    agentos_core::traits::MessageQueryOpts::default(),
                )
                .unwrap();
            assert!(
                msgs.is_empty(),
                "tenant B must not see tenant A's messages (isolation)"
            );
        })
        .await;

        // 切回 A：数据仍在（未丢失）
        agentos_tenant::scope(TenantContext::new("tenant_a", "session_a"), async {
            let run = store.get_run("run_a").await.unwrap();
            assert_eq!(run.tenant_id, "tenant_a");
        })
        .await;
    }

    #[tokio::test]
    async fn test_session_cross_tenant_isolation() {
        use agentos_core::traits::SessionListFilter;
        let store = SqliteStore::open_memory().unwrap();
        let now = chrono::Utc::now().to_rfc3339();

        let mk = |tid: &str| SessionRecord {
            thread_id: tid.to_string(),
            title: Some("t".to_string()),
            intent: None,
            current_state: "active".to_string(),
            agent_id: None,
            active_pipeline_id: None,
            pipeline_ids: vec![],
            metadata: None,
            created_at: now.clone(),
            updated_at: now.clone(),
            last_active_at: None,
        };

        // 租户 A：建会话 thread_a
        agentos_tenant::scope(TenantContext::new("tenant_a", "s_a"), async {
            store.create_session(&mk("thread_a")).await.unwrap();
            assert!(store.get_session("thread_a").await.unwrap().is_some());
            assert_eq!(
                store
                    .list_sessions(SessionListFilter::default())
                    .await
                    .unwrap()
                    .len(),
                1
            );
        })
        .await;

        // 租户 B：读不到 A 的会话；list 为空；get 返回 None；delete 不影响 A
        agentos_tenant::scope(TenantContext::new("tenant_b", "s_b"), async {
            assert!(
                store.get_session("thread_a").await.unwrap().is_none(),
                "tenant B must not see tenant A's session"
            );
            assert!(
                store
                    .list_sessions(SessionListFilter::default())
                    .await
                    .unwrap()
                    .is_empty(),
                "tenant B must not list tenant A's sessions"
            );
            // B 尝试删 A 的会话：tenant 过滤下不应影响 A
            store.delete_session("thread_a").await.unwrap();
        })
        .await;

        // 切回 A：会话仍在（B 的删除被 tenant 过滤挡住）
        agentos_tenant::scope(TenantContext::new("tenant_a", "s_a"), async {
            assert!(
                store.get_session("thread_a").await.unwrap().is_some(),
                "tenant B's delete must not affect tenant A (isolation)"
            );
            // A 自己删自己的，成功
            store.delete_session("thread_a").await.unwrap();
            assert!(store.get_session("thread_a").await.unwrap().is_none());
        })
        .await;
    }

    // ── SQLite 连接 busy_timeout 防护契约（性能监测补强 T4）──────────────
    //
    // 内联于本 mod tests（不拆独立子模块文件）：llvm-cov 对两级嵌套测试
    // 子模块文件（store/tests/*.rs 形态）不产出 SF 度量面，kernel-diff-coverage
    // 会判度量面漂移 fail-loud；一级/内联测试行随本文件 SF 计量。

    /// 新开连接（内存库路径）busy_timeout 查回值 = 5000。
    #[test]
    fn open_memory_connection_has_busy_timeout() {
        let store = SqliteStore::open_memory().unwrap();
        let v: i64 = store
            .with_conn(|conn| conn.query_row("PRAGMA busy_timeout", [], |r| r.get(0)))
            .unwrap();
        assert_eq!(v, SQLITE_BUSY_TIMEOUT_MS);
        assert_eq!(v, 5000);
    }

    /// 新开连接（文件库路径，open_inner）busy_timeout 查回值 = 5000。
    #[test]
    fn open_file_connection_has_busy_timeout() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("busy_timeout.db");
        let store = SqliteStore::open(db_path.to_str().unwrap()).unwrap();
        let v: i64 = store
            .with_conn(|conn| conn.query_row("PRAGMA busy_timeout", [], |r| r.get(0)))
            .unwrap();
        assert_eq!(v, 5000);
    }

    /// 并发忙等行为：对手连接持写锁期间，本仓创建的连接写入应阻塞等待至对手
    /// 提交，而非立即报 SQLITE_BUSY。回归对照：去掉 init 的 busy_timeout 设置，
    /// 写入在对手持锁窗口内立即失败，本测试转红。
    #[test]
    fn write_waits_for_concurrent_writer_instead_of_busy_error() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("contention.db");
        let store = SqliteStore::open(db_path.to_str().unwrap()).unwrap();

        // 对手连接：自身 busy_timeout=0（立即模式），BEGIN IMMEDIATE 独占写锁——
        // 模拟另一进程/连接（备份快照、外部工具）持锁现场。
        let rival = Connection::open(&db_path).unwrap();
        rival
            .execute_batch("PRAGMA busy_timeout = 0; BEGIN IMMEDIATE;")
            .unwrap();

        // 本仓连接并发写入（DDL 写，恒需写锁）：持锁窗口 150ms << 5000ms 超时，
        // 应等待后成功；若防护缺失则立即 Err(SQLITE_BUSY)。
        let writer = std::thread::spawn(move || {
            store.with_conn(|conn| conn.execute_batch("CREATE TABLE busy_probe (x)"))
        });
        std::thread::sleep(std::time::Duration::from_millis(150));
        rival.execute_batch("COMMIT").unwrap();
        let result = writer.join().unwrap();
        // 裸断言（无消息参数）：多行 assert! 的消息区被 llvm-cov 映射到 panic
        // 分支，测试全绿也不执行，会在 diff coverage 度量面假红（见本 mod 头注释）。
        // 失败详情 = result 值本身（Err 即 SQLITE_BUSY 错误对象）。
        assert!(result.is_ok());
        // 写入真落地（等待后执行成功，不只是没报错）
        let committed: i64 = rival
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master WHERE name = 'busy_probe'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(committed, 1);
    }

    // ── 读连接池（读写分离，2026-12-04 读读互斥雪崩归因）────────────────
    //
    // 写连接保持 Arc<Mutex<Connection>> 单写者不变；SELECT 类读路径从读连接池
    // 取连接（WAL 下多连接并行读）。本节契约：读读不互斥（真并发双持有）、
    // 读连接忙等口径与写连接同规、连接归还即复用。

    /// 真并发断言：两个读任务同时各持池内一条不同连接。
    ///
    /// 假屏障同步：线程 1 持连接 1 打连接私有标（busy_timeout 是连接级
    /// busy_handler 状态，共享缓存模式下仍私有——cache_size 不行，它挂在共享
    /// 缓存的 BtShared 上跨连接可见），经 channel 通知 + Barrier 与主线程同步
    /// 后仍持连接不放。若读路径退化回单连接互斥（读读互斥），主线程此刻取
    /// 连接 2 必然排队，测试卡死在池取用上转红；取到后标值不同 = 物理上是
    /// 另一条连接。
    /// （裸断言：本 mod 头注释——多行 assert 消息区是 llvm-cov 假度量面。）
    #[test]
    fn read_pool_two_readers_hold_distinct_connections_concurrently() {
        let store = SqliteStore::open_memory().unwrap();
        let (held_tx, held_rx) = std::sync::mpsc::channel();
        let barrier = Arc::new(std::sync::Barrier::new(2));
        let holder = {
            let store = store.clone();
            let barrier = barrier.clone();
            std::thread::spawn(move || {
                let g1 = store.read_conn().unwrap();
                g1.execute_batch("PRAGMA busy_timeout = 7777").unwrap();
                held_tx.send(()).unwrap();
                barrier.wait();
                // g1 穿过屏障仍被持有：双持有窗口即真并发证明
            })
        };
        held_rx
            .recv_timeout(std::time::Duration::from_secs(5))
            .unwrap();
        let g2 = store.read_conn().unwrap();
        barrier.wait();
        holder.join().unwrap();
        let g2_busy: i64 = g2
            .query_row("PRAGMA busy_timeout", [], |r| r.get(0))
            .unwrap();
        assert!(g2_busy != 7777);
    }

    /// 读连接忙等口径与写连接同规（busy_timeout=5000）：读池连接由 manager
    /// init 统一设置；缺省 0 会在写事务持锁窗口立即 SQLITE_BUSY。回归对照：
    /// 去掉读池 manager 的 busy_timeout 设置，本测试查回 0 转红。
    #[test]
    fn read_connections_have_busy_timeout() {
        let store = SqliteStore::open_memory().unwrap();
        let g = store.read_conn().unwrap();
        let v: i64 = g
            .query_row("PRAGMA busy_timeout", [], |r| r.get(0))
            .unwrap();
        assert_eq!(v, SQLITE_BUSY_TIMEOUT_MS);
        assert_eq!(v, 5000);
    }

    /// 连接归还即复用：取用→释放→再取用成功且可查询（池回收路径由 guard
    /// Drop 承载，本测试守归还通道未被绕过）。
    #[test]
    fn read_pool_recycles_connection_after_drop() {
        let store = SqliteStore::open_memory().unwrap();
        drop(store.read_conn().unwrap());
        let g = store.read_conn().unwrap();
        let one: i64 = g.query_row("SELECT 1", [], |r| r.get(0)).unwrap();
        assert_eq!(one, 1);
    }

    /// 读池容量 env 旋钮（⑬ 线程/池裁定）：未设=默认 4（READ_POOL_SIZE 不动）；
    /// 显式正值生效且建池真生效（max_size 跟随）；0/非法回落默认（配置项非
    /// 开关 fail-soft）。同一 env 键的分支串单测试执行（同文件约定——env 是
    /// 进程全局态，拆两测试会并行互踩）。
    #[test]
    fn read_pool_size_env_defaults_and_overrides() {
        std::env::remove_var("AGENTOS_DB_READ_POOL_SIZE");
        assert_eq!(resolve_read_pool_size(), 4, "未设 = 默认 4（暂不动）");

        std::env::set_var("AGENTOS_DB_READ_POOL_SIZE", "8");
        assert_eq!(resolve_read_pool_size(), 8, "显式正值覆盖默认");

        // 建池真生效：env 命中 → 池 max_size 跟随（不是只改了解析函数）
        let store = SqliteStore::open_memory().unwrap();
        assert_eq!(
            store.read_pool.max_size(),
            8,
            "建池须消费解析值（max_size=8）"
        );

        std::env::set_var("AGENTOS_DB_READ_POOL_SIZE", "0");
        assert_eq!(resolve_read_pool_size(), 4, "0 回落默认（池容量 0 无意义）");

        std::env::set_var("AGENTOS_DB_READ_POOL_SIZE", "bogus");
        assert_eq!(resolve_read_pool_size(), 4, "非法值回落默认");

        std::env::remove_var("AGENTOS_DB_READ_POOL_SIZE");
        let store = SqliteStore::open_memory().unwrap();
        assert_eq!(
            store.read_pool.max_size(),
            READ_POOL_SIZE,
            "env 撤除后建池回落默认容量"
        );
    }

    /// DB 专用池线程 env 旋钮（⑬ 线程/池裁定）：未设=默认 4（WORKER_THREADS
    /// 不动）；显式正值生效；0/非法回落默认（fail-soft）。注意调大不增 SQLite
    /// 并行度（单写连接 Mutex 后串行）——解析行为为本测试面，线程数注入路径
    /// 由 spawn_with 既有测试覆盖。
    #[test]
    fn db_pool_worker_threads_env_defaults_and_overrides() {
        std::env::remove_var("AGENTOS_DB_POOL_THREADS");
        assert_eq!(
            resolve_db_pool_worker_threads(),
            4,
            "未设 = 默认 4（暂不动）"
        );

        std::env::set_var("AGENTOS_DB_POOL_THREADS", "6");
        assert_eq!(resolve_db_pool_worker_threads(), 6, "显式正值覆盖默认");

        std::env::set_var("AGENTOS_DB_POOL_THREADS", "0");
        assert_eq!(resolve_db_pool_worker_threads(), 4, "0 回落默认");

        std::env::set_var("AGENTOS_DB_POOL_THREADS", "not-a-number");
        assert_eq!(resolve_db_pool_worker_threads(), 4, "非法值回落默认");

        std::env::remove_var("AGENTOS_DB_POOL_THREADS");
    }

    #[test]
    fn test_delete_state_fields_db_semantics() {
        // pipeline-state.update delete_keys 的 DB 落点契约：
        // ① 删单/多键：主键 (pipeline_id, field_key, tenant_id) 精确删，行消失；
        // ② 幂等：删不存在的键不报错、不误删他键；
        // ③ 租户隔离：只删目标租户行，同 pid 其他租户行不动。
        let store = SqliteStore::open_memory().unwrap();
        let mut fields_a = serde_json::Map::new();
        fields_a.insert(
            "approval.tickets.t1".into(),
            serde_json::json!({"id": "t1"}),
        );
        fields_a.insert("task.status".into(), serde_json::json!("running"));
        store
            .upsert_state_fields("pipe_del_state_fields_test", "tenant_a", &fields_a)
            .unwrap();
        let mut fields_b = serde_json::Map::new();
        fields_b.insert(
            "approval.tickets.t1".into(),
            serde_json::json!({"id": "other_tenant"}),
        );
        store
            .upsert_state_fields("pipe_del_state_fields_test", "tenant_b", &fields_b)
            .unwrap();

        // 删多键（含混合存在/不存在的键）：返回实际删除的键列表
        let deleted = store
            .delete_state_fields(
                "pipe_del_state_fields_test",
                "tenant_a",
                &[
                    "approval.tickets.t1".to_string(),
                    "task.status".to_string(),
                    "never_existed".to_string(),
                ],
            )
            .unwrap();
        let mut sorted = deleted.clone();
        sorted.sort();
        assert_eq!(
            sorted,
            vec!["approval.tickets.t1".to_string(), "task.status".to_string()],
            "返回值只含实际删除的键（不存在的键幂等跳过，不是错误）"
        );

        // tenant_a 行全消失
        let a = store
            .load_pipeline_state("pipe_del_state_fields_test", "tenant_a")
            .unwrap();
        assert!(a.is_empty(), "tenant_a 被删键的 DB 行必须消失: {a:?}");
        // 租户隔离：tenant_b 同名键不受影响
        let b = store
            .load_pipeline_state("pipe_del_state_fields_test", "tenant_b")
            .unwrap();
        assert_eq!(
            b.get("approval.tickets.t1"),
            Some(&serde_json::json!({"id": "other_tenant"})),
            "其他租户同 pid 同名键不得被误删"
        );

        // 纯不存在键再删：幂等 Ok 且返回空列表
        let again = store
            .delete_state_fields(
                "pipe_del_state_fields_test",
                "tenant_a",
                &["task.status".to_string()],
            )
            .unwrap();
        assert!(again.is_empty(), "重复删除已消失的键 = 幂等空结果");
    }

    mod blob_readback_test;
    mod llm_usage_tenant_index;
    mod pending_input;
    mod pool_state_migration;
    mod query_planner_regression;
    mod read_and_checkpoints;
    mod runs_slots_segments;
    mod state_truth_reconcile;
    mod toolres_v2;
}
