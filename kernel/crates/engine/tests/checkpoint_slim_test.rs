// @feature: FP-0.2.〇 管道引擎 | @vision: V3 可嵌入 | @ci: rust-test
//! checkpoint 真值面统一验收测试（ADR
//! 2026-12-04-state-single-truth-checkpoint-demote）：
//!
//! save_checkpoint 快照源 = **pipeline_state 表当前内容**（同事务同源），不再取
//! 引擎内存 state——「checkpoint 内容 ⊆ 表行内容」不变量由构造保证，本文件按
//! 持久形态断言该不变量（写侧 SQL 直读 + 读侧回退专用读法 + legacy 零兼容）。
//!
//! 断言方式：
//! - 写侧：经 trait `save_checkpoint` 落档后，直接 SQL 读
//!   `pipeline_checkpoints.state_json`（经公开的 `SqliteStore::with_conn` 出口）
//!   验证持久形态：无 messages、有 ckpt_max_seq / ckpt_truth_src 信封键、
//!   每个内容键都在表行且同值（⊆ 不变量）、大值经 blob 索引回建全文；
//! - 同源证明：拍快照后改表行 → 新快照反映新值（内存态无从进入）；
//! - 读侧：`load_checkpoint_before_seq`（回退/分支唯一读法）返回同样瘦身；
//! - 零兼容：库里手工塞入含 messages 的旧格式 checkpoint，回退读法 load 也
//!   必须剥离。

use agentos_core::traits::StorageBackend;
use agentos_engine::SqliteStore;
use serde_json::{json, Value};

/// 表行播种（含一个超阈值大值：走 blob 索引，行存引用、快照回建全文）。
async fn seed_table_row(store: &SqliteStore, pipeline_id: &str) {
    let fields = json!({
        "pipeline_id": pipeline_id,
        "turn_count": 3,
        "system_message": "你是灵汐",
        "big_contract": { "pad": "x".repeat(16_000) },
    })
    .as_object()
    .unwrap()
    .clone();
    StorageBackend::upsert_state_fields(store, pipeline_id, "default", &fields)
        .await
        .unwrap();
}

/// 直接 SQL 读某 pipeline 最新 checkpoint 的 state_json 原文。
fn raw_state_json(store: &SqliteStore, pipeline_id: &str) -> String {
    store
        .with_conn(|c| -> Result<String, rusqlite::Error> {
            c.query_row(
                "SELECT state_json FROM pipeline_checkpoints \
                 WHERE pipeline_id = ?1 AND tenant_id = 'default' \
                 ORDER BY step_no DESC LIMIT 1",
                rusqlite::params![pipeline_id],
                |r| r.get::<_, String>(0),
            )
        })
        .expect("读 pipeline_checkpoints.state_json 应成功")
}

/// checkpoint 信封键（非 state 内容，不参与 ⊆ 断言）。
const ENVELOPE_KEYS: &[&str] = &["ckpt_max_seq", "ckpt_truth_src"];

/// 核心不变量：快照内容 ⊆ 表行内容（逐键同值），信封键齐备，messages 不入档，
/// 大值经 blob 索引在快照中回建全文。
#[tokio::test]
async fn checkpoint_snapshot_is_subset_of_table_row_same_source() {
    let store = SqliteStore::open_memory().unwrap();
    let backend: &dyn StorageBackend = &store;

    seed_table_row(&store, "p_ckpt").await;
    // 消息槽播种：水位 = message_slots 最大 seq（表行同源，不取内存 messages）。
    store
        .apply_messages_ops_to_table(
            "p_ckpt",
            "default",
            &[
                json!({"op": "set", "seq": 0, "msg": {"role": "user", "content": "CKPT_MSG_q1"}}),
                json!({"op": "set", "seq": 4, "msg": {"role": "user", "content": "CKPT_MSG_q2"}}),
            ],
        )
        .unwrap();
    backend
        .save_checkpoint("p_ckpt", "default", 5)
        .await
        .unwrap();

    let raw = raw_state_json(&store, "p_ckpt");
    let saved: Value = serde_json::from_str(&raw).unwrap();

    // 信封键：水位 = message_slots 最大 seq（4）；来源标记 = table_row。
    assert_eq!(
        saved.get("ckpt_max_seq").and_then(|v| v.as_u64()),
        Some(4),
        "ckpt_max_seq 水位应取自 message_slots 表，实际：{raw}"
    );
    assert_eq!(
        saved.get("ckpt_truth_src").and_then(|v| v.as_str()),
        Some("table_row"),
        "新格式快照必须携带表行来源标记，实际：{raw}"
    );

    // messages 不入档（全文只在 message_slots ⨝ blobs）
    assert!(
        saved.get("messages").is_none() && !raw.contains("CKPT_MSG_"),
        "checkpoint 不应含 messages 全文，实际：{raw}"
    );

    // ★ ⊆ 不变量：快照每个内容键在表行存在且同值（大值 blob 引用在快照侧
    // 回建为全文，与表行读面解码值一致）。
    let row = store.load_pipeline_state("p_ckpt", "default").unwrap();
    for (k, v) in saved.as_object().unwrap() {
        if ENVELOPE_KEYS.contains(&k.as_str()) {
            continue;
        }
        let row_val = row
            .get(k)
            .unwrap_or_else(|| panic!("不变量破坏：快照键 {k} 不在表行"));
        assert_eq!(v, row_val, "快照键 {k} 与表行值不一致（同源破坏）");
    }
    // 大值：快照持有全文（16KB pad），表行侧经 blob 引用解码出同值。
    assert_eq!(
        saved["big_contract"]["pad"].as_str().map(str::len),
        Some(16_000),
        "大值经 blob 索引应在快照中回建全文"
    );

    // 同源证明：改表行 → 新快照反映新值（内存 final_state 无从进入）。
    StorageBackend::upsert_state_field(&store, "p_ckpt", "default", "turn_count", &json!(9))
        .await
        .unwrap();
    backend
        .save_checkpoint("p_ckpt", "default", 6)
        .await
        .unwrap();
    let raw2 = raw_state_json(&store, "p_ckpt");
    let saved2: Value = serde_json::from_str(&raw2).unwrap();
    assert_eq!(
        saved2.get("turn_count").and_then(|v| v.as_u64()),
        Some(9),
        "新快照必须反映表行新值（同源快照，非内存态）"
    );
}

/// per-run 易变键剥离（GAP-3 延续）：表行里的易变键不入档——快照是表行的
/// 真子集视图（⊆ 单向包含，不含易变键）。
#[tokio::test]
async fn checkpoint_snapshot_strips_volatile_run_keys() {
    let store = SqliteStore::open_memory().unwrap();
    let backend: &dyn StorageBackend = &store;

    // 测试直接把易变键写进表行（生产写面经 recover 合并剥离，测试绕道验证
    // 落档点剥离仍在位）。
    let fields = json!({
        "pipeline_id": "p_volatile",
        "ended": true,
        "run_status": "completed",
        "run_id": "run-x",
        "business": "kept",
    })
    .as_object()
    .unwrap()
    .clone();
    StorageBackend::upsert_state_fields(&store, "p_volatile", "default", &fields)
        .await
        .unwrap();
    backend
        .save_checkpoint("p_volatile", "default", 1)
        .await
        .unwrap();

    let raw = raw_state_json(&store, "p_volatile");
    let saved: Value = serde_json::from_str(&raw).unwrap();
    assert!(saved.get("ended").is_none(), "ended 不入档：{raw}");
    assert!(
        saved.get("run_status").is_none(),
        "run_status 不入档：{raw}"
    );
    assert!(saved.get("run_id").is_none(), "run_id 不入档：{raw}");
    assert_eq!(
        saved.get("business").and_then(|v| v.as_str()),
        Some("kept"),
        "非易变键照常入档"
    );
}

/// 零兼容：库里已有的旧格式全量 checkpoint（含 messages），回退专用读法
/// （load_checkpoint_before_seq）load 后一律剥离。
///
/// 双格式兼容被明确禁止（零兼容原则）：不做"识别旧格式并读出 messages"，
/// 而是无条件 `remove("messages")`——旧数据直接丢弃，需要时清库重跑。
#[tokio::test]
async fn legacy_full_checkpoint_load_strips_messages_unconditionally() {
    let store = SqliteStore::open_memory().unwrap();
    let backend: &dyn StorageBackend = &store;

    // 手工模拟旧格式：直接把含 messages 全文的 state 塞进 pipeline_checkpoints
    // （绕过 save_checkpoint，构造"升级前留下的旧 checkpoint"；带水位使其可被
    // 回退读法选中）。
    let legacy = json!({
        "pipeline_id": "p_legacy",
        "turn_count": 3,
        "ckpt_max_seq": 1,
        "messages": [
            { "seq": 0, "role": "user", "content": "CKPT_MSG_q1" },
            { "seq": 1, "role": "assistant", "content": "CKPT_MSG_a1" },
        ]
    });
    store
        .with_conn(|c| -> Result<usize, rusqlite::Error> {
            c.execute(
                "INSERT INTO pipeline_checkpoints \
                 (checkpoint_id, pipeline_id, step_no, state_json, tenant_id, created_at) \
                 VALUES ('cp_p_legacy_1', 'p_legacy', 1, ?1, 'default', ?2)",
                rusqlite::params![
                    serde_json::to_string(&legacy).unwrap(),
                    chrono::Utc::now().to_rfc3339()
                ],
            )
        })
        .expect("塞入旧格式 checkpoint 应成功");

    let (_, loaded) = backend
        .load_checkpoint_before_seq("p_legacy", "default", 2)
        .await
        .unwrap()
        .expect("旧 checkpoint 应能经回退读法 load");
    assert!(
        loaded.get("messages").is_none(),
        "零兼容：load 后一律 remove(messages)，不做旧格式识别，实际：{loaded}"
    );
    assert_eq!(
        loaded.get("turn_count").and_then(|v| v.as_u64()),
        Some(3),
        "旧 checkpoint 的标量仍应可用"
    );
}
