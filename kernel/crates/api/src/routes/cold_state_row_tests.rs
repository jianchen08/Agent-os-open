// @feature: FP-0.2.一 插件协议（api 路由装配） | @ci: rust-test
//! cold_state_row 对外契约锁（Should#7 重构后防漂移）：checkpoint 基线 +
//! pipeline_state 表行覆盖的合并顺序、表行-only 基线、双空真孤儿不出口。
//! 两类 DB 故障路径维持返回 None 不变（调用方跳行），仅新增 warn 留痕。

use super::*;
use agentos_core::traits::StorageBackend;
use std::sync::Arc;

fn sqlite() -> Arc<agentos_engine::SqliteStore> {
    Arc::new(agentos_engine::SqliteStore::open_memory().unwrap())
}

/// 测试用出口键集：内核基线 ∪ 被断言键的最小声明面。
fn export_keys_for_tests() -> Vec<String> {
    crate::routes::state_export_keys(&ExportFields::from_declarations(&[
        "task.status".to_string(),
        "agent.id".to_string(),
    ]))
}

#[tokio::test]
async fn table_fields_override_stale_checkpoint_scalars() {
    let store = sqlite();
    let dyn_store: Arc<dyn StorageBackend> = store.clone();
    let ckpt = serde_json::json!({ "task.status": "pending", "agent.id": "agentos" });
    StorageBackend::save_checkpoint(dyn_store.as_ref(), "pipe-cold", "default", 3, &ckpt)
        .await
        .unwrap();
    // 出生字段已过期：表行最新值必须覆盖（completed 赢过 pending）
    StorageBackend::upsert_state_field(
        dyn_store.as_ref(),
        "pipe-cold",
        "default",
        "task.status",
        &serde_json::json!("completed"),
    )
    .await
    .unwrap();

    let row = cold_state_row(&dyn_store, "pipe-cold", "default", &export_keys_for_tests())
        .await
        .expect("有持久痕迹应出口");
    assert_eq!(
        row["task.status"], "completed",
        "表行最新值覆盖 checkpoint 过期值"
    );
    assert_eq!(
        row["agent.id"], "agentos",
        "checkpoint 独有字段保留（表未写不覆盖）"
    );
}

#[tokio::test]
async fn fields_only_without_checkpoint_still_emits_row() {
    // running 中任务 interval 未到无 checkpoint：只靠表行基线可见
    let store = sqlite();
    let dyn_store: Arc<dyn StorageBackend> = store.clone();
    StorageBackend::upsert_state_field(
        dyn_store.as_ref(),
        "pipe-cold-b",
        "default",
        "title",
        &serde_json::json!("刚提交的任务"),
    )
    .await
    .unwrap();

    let row = cold_state_row(
        &dyn_store,
        "pipe-cold-b",
        "default",
        &export_keys_for_tests(),
    )
    .await
    .expect("表行单独在场即出口");
    assert_eq!(row["title"], "刚提交的任务");
}

#[tokio::test]
async fn orphan_without_any_persisted_trace_returns_none() {
    let dyn_store: Arc<dyn StorageBackend> = sqlite();
    assert!(
        cold_state_row(
            &dyn_store,
            "pipe-orphan",
            "default",
            &export_keys_for_tests()
        )
        .await
        .is_none(),
        "checkpoint 与表行双空 = 真孤儿不出口"
    );
}

#[tokio::test]
async fn run_status_projection_missing_stays_missing() {
    // runs 退役收尾（ADR 2026-10-08）：读面不补写不伪造——运行簿记投影缺失
    // （崩溃/reap 形态）时冷行如实缺 run_status 键，谁终态谁随写（旧 runs
    // 表权威 overlay 的 fill-if-absent 已废）。
    let store = sqlite();
    let dyn_store: Arc<dyn StorageBackend> = store.clone();
    StorageBackend::upsert_state_field(
        dyn_store.as_ref(),
        "pipe-cold-rs",
        "default",
        "task.status",
        &serde_json::json!("running"),
    )
    .await
    .unwrap();

    let row = cold_state_row(
        &dyn_store,
        "pipe-cold-rs",
        "default",
        &export_keys_for_tests(),
    )
    .await
    .expect("有持久痕迹应出口");
    assert!(row.get("run_status").is_none(), "投影缺失不得伪造运行状态");
}

#[tokio::test]
async fn run_status_projection_passes_through_as_written() {
    // 表行 run_status 簿记键 = 投影真值，冷行原样出口（同组输入反差对照：
    // 在场即如实带出，缺失即如实缺键）。
    let store = sqlite();
    let dyn_store: Arc<dyn StorageBackend> = store.clone();
    StorageBackend::upsert_state_field(
        dyn_store.as_ref(),
        "pipe-cold-rs2",
        "default",
        "run_status",
        &serde_json::json!("completed"),
    )
    .await
    .unwrap();

    let row = cold_state_row(
        &dyn_store,
        "pipe-cold-rs2",
        "default",
        &export_keys_for_tests(),
    )
    .await
    .expect("有持久痕迹应出口");
    assert_eq!(
        row["run_status"], "completed",
        "投影在场的 run_status 原样出口"
    );
}

#[tokio::test]
async fn new_run_start_does_not_resurface_checkpoint_stop_reason() {
    // checkpoint 标量副本可带上一轮 run_stop_reason（冷恢复把表行簿记键并进
    // run state，随收尾快照落档）。新 run 起步后冷读合并不得复活该陈旧署名：
    // record_run_start 把表行 run_stop_reason 落未署名空串，压过 checkpoint
    // 副本（表行若真删，合并会让副本顶替复活——运行中行挂陈旧停止原因）。
    let store = sqlite();
    let dyn_store: Arc<dyn StorageBackend> = store.clone();
    StorageBackend::record_run_start(
        dyn_store.as_ref(),
        "pipe-cold-sr",
        "default",
        "run-old",
        "h",
        "2026-11-25T00:55:00+00:00",
    )
    .await
    .unwrap();
    // 崩溃清扫署名 crash_swept，收尾快照把该署名留进 checkpoint 副本
    assert_eq!(
        store.reap_orphan_runs().unwrap(),
        vec!["pipe-cold-sr".to_string()]
    );
    StorageBackend::save_checkpoint(
        dyn_store.as_ref(),
        "pipe-cold-sr",
        "default",
        9,
        &serde_json::json!({ "run_stop_reason": "crash_swept" }),
    )
    .await
    .unwrap();

    StorageBackend::record_run_start(
        dyn_store.as_ref(),
        "pipe-cold-sr",
        "default",
        "run-new",
        "h",
        "2026-11-25T00:57:16+00:00",
    )
    .await
    .unwrap();

    let row = cold_state_row(
        &dyn_store,
        "pipe-cold-sr",
        "default",
        &export_keys_for_tests(),
    )
    .await
    .expect("有持久痕迹应出口");
    assert_eq!(row["run_status"], "running", "新 run 起步后的冷行");
    assert_eq!(
        row["run_stop_reason"], "",
        "上一轮署名不得经 checkpoint 副本复活到新 run 行"
    );
}

/// 恢复路径清挂起归因走 Null upsert（ADR 2026-11-04 决策 2）：表里留 null
/// 墓碑行，冷读合并原样带出，基线出口出口的是**显式 Null**而不是键缺席——
/// 读方按「非 Null」判排空，按键在位判会把墓碑误读成排空挂起。
/// 对照：排空写入的字符串归因原样出口。
#[tokio::test]
async fn resume_cleared_suspension_reason_exits_as_explicit_null() {
    let store = sqlite();
    let dyn_store: Arc<dyn StorageBackend> = store.clone();
    let resumed = json!({
        "run_status": "suspended",
        "suspended_reason": null,
        "task.status": "running",
    });
    StorageBackend::upsert_state_fields(
        dyn_store.as_ref(),
        "pipe-resumed",
        "default",
        resumed.as_object().unwrap(),
    )
    .await
    .unwrap();

    let row = cold_state_row(
        &dyn_store,
        "pipe-resumed",
        "default",
        &export_keys_for_tests(),
    )
    .await
    .expect("有持久痕迹应出口");
    assert_eq!(row.get("run_status"), Some(&json!("suspended")));
    assert_eq!(
        row.get("suspended_reason"),
        Some(&serde_json::Value::Null),
        "null 墓碑在冷读行里是显式 Null，不是键缺席"
    );
    let summary = summarize_state(&row, &ExportFields::default());
    assert_eq!(
        summary.get("suspended_reason"),
        Some(&serde_json::Value::Null),
        "基线出口原样出口 Null"
    );

    StorageBackend::upsert_state_field(
        dyn_store.as_ref(),
        "pipe-resumed",
        "default",
        "suspended_reason",
        &json!("g8_manual_restart"),
    )
    .await
    .unwrap();
    let drained = cold_state_row(
        &dyn_store,
        "pipe-resumed",
        "default",
        &export_keys_for_tests(),
    )
    .await
    .expect("有持久痕迹应出口");
    assert_eq!(
        summarize_state(&drained, &ExportFields::default()).get("suspended_reason"),
        Some(&json!("g8_manual_restart"))
    );
}

/// 冷读列裁剪契约：仅出口键集跨出 store 层，未声明大字段被裁剪，
/// 表行覆盖与出口键合并语义保持不变。
#[tokio::test]
async fn cold_state_row_prunes_non_export_columns() {
    let store = sqlite();
    let dyn_store: Arc<dyn StorageBackend> = store.clone();
    let big = "X".repeat(64 * 1024);
    StorageBackend::save_checkpoint(
        dyn_store.as_ref(),
        "pipe-prune",
        "default",
        1,
        &serde_json::json!({ "tool_output_contracts": big, "task.status": "completed" }),
    )
    .await
    .unwrap();

    let row = cold_state_row(
        &dyn_store,
        "pipe-prune",
        "default",
        &export_keys_for_tests(),
    )
    .await
    .expect("有档应出口");
    assert_eq!(row["task.status"], "completed", "出口键照常合并出口");
    assert!(
        row.get("tool_output_contracts").is_none(),
        "未请求的大键不得出口（SQL 层裁剪下推）"
    );
}
