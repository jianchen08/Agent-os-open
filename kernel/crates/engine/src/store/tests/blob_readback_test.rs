// @feature: FP-0.2.〇 管道引擎 | @ci: rust-test
//! state 值 blob 引用读回（KE-1 ④大值读回对称）：超阈值字符串读回原文原值、
//! 非 JSON 内容不再降级为 blob 编号；悬空引用降级不变。

use super::*;
use serde_json::json;

const BIG: &str = "票据正文-";

/// 超阈值字符串值：写盘 blob 化后读回必须还原原文原值（修复前读回降级为
/// blob 编号——值丢成 id）。
#[test]
fn blob_ref_oversized_string_reads_back_original_text() {
    let store = SqliteStore::open_memory().unwrap();
    let pid = "pipe_blob_str";
    let big = format!("{BIG}{}", "x".repeat(5000));
    assert!(big.len() > STATE_BLOB_REF_THRESHOLD_BYTES);
    store
        .upsert_state_fields(
            pid,
            "t1",
            &json!({ "approval.ticket": big })
                .as_object()
                .unwrap()
                .clone(),
        )
        .unwrap();
    // 值确实走了 blob 面（否则本测试对读回分支无区分度）
    let blobs: i64 = store
        .conn
        .lock()
        .query_row("SELECT COUNT(*) FROM blobs", [], |r| r.get(0))
        .unwrap();
    assert_eq!(blobs, 1, "超阈值值本体入 blobs 表");
    let row = store.load_pipeline_state(pid, "t1").unwrap();
    assert_eq!(
        row.get("approval.ticket"),
        Some(&json!(big)),
        "读回=原文原值"
    );
}

/// 超阈值字符串值，正文本身是合法 JSON 文本（把 json.dumps 结果当字符串存的
/// 常见形态）：读回仍是字符串——类型不随 blob 化丢失。
#[test]
fn blob_ref_oversized_json_text_string_reads_back_as_string() {
    let store = SqliteStore::open_memory().unwrap();
    let pid = "pipe_blob_json_text";
    let doc_text = serde_json::to_string(&json!({ "body": "z".repeat(5000) })).unwrap();
    assert!(doc_text.len() > STATE_BLOB_REF_THRESHOLD_BYTES);
    store
        .upsert_state_fields(
            pid,
            "t1",
            &json!({ "approval.ticket": doc_text })
                .as_object()
                .unwrap()
                .clone(),
        )
        .unwrap();
    let row = store.load_pipeline_state(pid, "t1").unwrap();
    assert_eq!(
        row.get("approval.ticket"),
        Some(&json!(doc_text)),
        "读回=字符串原文，类型不变"
    );
}

/// 超阈值 JSON 文档值：读回保形（JSON 全文解析回原值，行为不变面）。
#[test]
fn blob_ref_json_document_reads_back_structurally_equal() {
    let store = SqliteStore::open_memory().unwrap();
    let pid = "pipe_blob_json";
    let doc = json!({ "payload": "y".repeat(5000), "nested": { "k": [1, 2, 3] } });
    store
        .upsert_state_fields(pid, "t1", &doc.as_object().unwrap().clone())
        .unwrap();
    let row = store.load_pipeline_state(pid, "t1").unwrap();
    assert_eq!(row.get("payload"), doc.get("payload"), "JSON blob 保形");
    assert_eq!(row.get("nested"), doc.get("nested"), "嵌套结构保形");
}

/// 悬空引用（blob 已被清理）：降级 blob_id 字符串不变（fail-loud 缺值）。
#[test]
fn blob_ref_dangling_degrades_to_blob_id() {
    let store = SqliteStore::open_memory().unwrap();
    let pid = "pipe_blob_dangling";
    store
        .conn
        .lock()
        .execute(
            "INSERT INTO pipeline_state (pipeline_id, field_key, value, value_kind, tenant_id, updated_at) \
             VALUES (?1, 'approval.ticket', 'blob_gone', 'blob_ref', 't1', '2026-01-01T00:00:00Z')",
            rusqlite::params![pid],
        )
        .unwrap();
    let row = store.load_pipeline_state(pid, "t1").unwrap();
    assert_eq!(
        row.get("approval.ticket"),
        Some(&json!("blob_gone")),
        "悬空降级为 blob_id（口径不变）"
    );
}
