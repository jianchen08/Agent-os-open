// @feature: FP-0.2.〇 运行簿记 | @vision: V4 可观测 | @ci: rust-test
//! 独立验收（任务书 V-B）：新 run 起步清上一轮逐 run 簿记。
//!
//! 造数只走公开写面（record_run_start / suspend_running_runs / reap_orphan_runs /
//! upsert_*），断言只走公开读面（运行投影 / /pipelines/runs 列表 / 表行读法），
//! 不复用实现方测试的夹具。四组有区分度输入：
//! - a) 终态行（failed + crash_swept + 终点 + 排空归因在位）→ 新 run 起步 → 读面
//!   全部不残留；
//! - b) 挂起行（suspended + 排空归因在位、无终点）→ 新 run 起步 → 同样不残留；
//! - c) 对照组：同一终态/挂起行**不**起新 run，只做读、他管道的新 run、本管道
//!   无关键写入 → 原值保持（清键只发生在本管道的新 run 起步）；
//! - d) 读面形状：/pipelines/runs 的 ended_at 为空且不序列化；冷读合并不被
//!   checkpoint 旧副本顶替。
//!
//! 另含事务性与写屏障两条同刀行为：清键被拒时整批回滚；已删除管道起步是空操作。

use std::collections::BTreeMap;

use agentos_core::traits::StorageBackend;
use agentos_core::types::{RunRecord, RunStatus, StorageError};
use agentos_engine::SqliteStore;
use rusqlite::OptionalExtension;
use serde_json::{json, Value};

const TENANT: &str = "tenant-accept-b";
const DRAIN_REASON: &str = "system/restart: manual";

/// 上一轮在飞 → G8 排空（落挂起归因）→ 恢复路径只翻投影 → 内核死亡后被启动
/// 清扫：终态行同时带 run_ended_at / run_stop_reason=crash_swept /
/// suspended_reason。返回清扫写出的终点（真实时钟，只做相等断言）。
async fn seed_crash_swept_after_drain(store: &SqliteStore, pid: &str, run_id: &str) -> String {
    start_run(store, pid, run_id, "2026-11-25T00:50:00+00:00")
        .await
        .expect("上一轮起步簿记");
    // 非运行域键：证明清键面不触及任务域
    StorageBackend::upsert_state_field(store, pid, TENANT, "task.status", &json!("running"))
        .await
        .expect("任务域键写入");
    assert_eq!(
        store.suspend_running_runs(DRAIN_REASON).expect("排空"),
        1,
        "前置：恰有一条 running 行被排空"
    );
    assert_eq!(
        text(&table(store, pid).await, "run_status"),
        Some("suspended"),
        "前置：排空后行是 suspended"
    );
    // 恢复路径只翻 run_status 投影、不触归因的形态：行回到 running
    let running = json!({ "run_status": "running" });
    StorageBackend::upsert_state_fields(store, pid, TENANT, running.as_object().expect("对象"))
        .await
        .expect("翻回 running");
    assert_eq!(
        store.reap_orphan_runs().expect("启动清扫"),
        vec![pid.to_string()],
        "前置：本管道被启动清扫"
    );
    let row = run_row(store, pid).await;
    assert_eq!(row.status, RunStatus::Failed, "前置：终态 failed");
    assert_eq!(row.run_id, run_id, "前置：仍是上一轮的 run");
    let fields = table(store, pid).await;
    assert_eq!(
        text(&fields, "run_stop_reason"),
        Some("crash_swept"),
        "前置：崩溃署名在位"
    );
    assert_eq!(
        text(&fields, "suspended_reason"),
        Some(DRAIN_REASON),
        "前置：排空挂起归因在位"
    );
    assert!(
        raw_row(store, pid, "run_ended_at").is_some(),
        "前置：终点行在位"
    );
    row.ended_at.expect("前置：清扫补写了终点")
}

async fn start_run(
    store: &SqliteStore,
    pid: &str,
    run_id: &str,
    started_at: &str,
) -> Result<(), StorageError> {
    StorageBackend::record_run_start(store, pid, TENANT, run_id, "h", started_at).await
}

async fn run_row(store: &SqliteStore, pid: &str) -> RunRecord {
    let mut rows = StorageBackend::list_runs_by_pipeline(store, pid, TENANT)
        .await
        .expect("运行投影读取");
    assert_eq!(rows.len(), 1, "每管道至多一条当前运行投影");
    rows.remove(0)
}

/// 表行读面（冷恢复与冷读合并取表行用的是同一公开读方法）。
async fn table(store: &SqliteStore, pid: &str) -> BTreeMap<String, Value> {
    StorageBackend::load_pipeline_state(store, pid, TENANT)
        .await
        .expect("表行读取")
        .into_iter()
        .collect()
}

/// 字符串标量：键缺席或非字符串 = None（键缺席与空串可区分）。
fn text<'a>(fields: &'a BTreeMap<String, Value>, key: &str) -> Option<&'a str> {
    fields.get(key).and_then(Value::as_str)
}

/// 表行原样 (value, value_kind)；行不存在 = None（区分真删与墓碑行）。
fn raw_row(store: &SqliteStore, pid: &str, key: &str) -> Option<(String, String)> {
    store
        .with_conn(|c| {
            c.query_row(
                "SELECT value, value_kind FROM pipeline_state \
                 WHERE pipeline_id = ?1 AND tenant_id = ?2 AND field_key = ?3",
                rusqlite::params![pid, TENANT, key],
                |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
            )
            .optional()
        })
        .expect("表行查询")
}

/// 按 agentos_api::routes::merge_cold_state 的文档化合并序等价复算（该函数是
/// api crate 内部可见，engine 集成测试调不到）：最新 checkpoint 为基线，表行
/// 逐键覆盖。两路输入取自与它相同的公开读方法。
async fn cold_merge_equivalent(store: &SqliteStore, pid: &str) -> BTreeMap<String, Value> {
    let ckpt = StorageBackend::load_latest_checkpoint(store, pid, TENANT)
        .await
        .expect("读 checkpoint");
    let mut merged = ckpt
        .and_then(|(_, state)| state.as_object().cloned())
        .unwrap_or_default();
    for (k, v) in StorageBackend::load_pipeline_state(store, pid, TENANT)
        .await
        .expect("表行读取")
    {
        merged.insert(k, v);
    }
    merged.into_iter().collect()
}

/// 新 run 行的读面形状：running、无终点、未署名、无挂起归因；终点与归因是
/// 真删（无墓碑行），停止原因是未署名空串行；任务域键不动。
async fn assert_fresh_run_row(store: &SqliteStore, pid: &str, run_id: &str, started_at: &str) {
    let row = run_row(store, pid).await;
    assert_eq!(row.run_id, run_id, "读面是新一轮的 run");
    assert_eq!(row.status, RunStatus::Running, "读面 running");
    assert_eq!(row.created_at, started_at, "起点是调用方传入的那一串");
    assert!(
        row.ended_at.is_none(),
        "新 run 未结束：上一轮终点不得残留，实际 {:?}",
        row.ended_at
    );

    let fields = table(store, pid).await;
    assert_eq!(text(&fields, "run_status"), Some("running"));
    assert_eq!(
        text(&fields, "run_stop_reason"),
        Some(""),
        "运行中的 run 未署名（空串在位，不是上一轮署名）"
    );
    assert!(
        !fields.contains_key("run_ended_at"),
        "上一轮终点键不得残留，实际 {:?}",
        fields.get("run_ended_at")
    );
    assert!(
        !fields.contains_key("suspended_reason"),
        "上一轮挂起归因不得残留，实际 {:?}",
        fields.get("suspended_reason")
    );
    assert_eq!(
        raw_row(store, pid, "run_ended_at"),
        None,
        "终点是真删：不留空串/null 墓碑行"
    );
    assert_eq!(
        raw_row(store, pid, "suspended_reason"),
        None,
        "挂起归因是真删：不留 null 墓碑行"
    );
    assert_eq!(
        raw_row(store, pid, "run_stop_reason"),
        Some((String::new(), "str".to_string())),
        "停止原因不是真删：未署名空串标量行在位"
    );
    assert_eq!(
        text(&fields, "task.status"),
        Some("running"),
        "非运行域键不在清键面"
    );
}

/// a) 终态行起新 run：读面全部不残留。
#[tokio::test]
async fn terminal_row_new_run_inherits_no_prior_bookkeeping() {
    let store = SqliteStore::open_memory().expect("open memory db");
    let pid = "pipe-terminal";
    let swept_at = seed_crash_swept_after_drain(&store, pid, "run-1").await;
    assert!(!swept_at.is_empty());

    start_run(&store, pid, "run-2", "2026-11-25T01:10:00+00:00")
        .await
        .expect("续跑轮起步簿记");

    assert_fresh_run_row(&store, pid, "run-2", "2026-11-25T01:10:00+00:00").await;
    // 按 run_id 反查的读面（pipeline-executor.get_run_status）同样无终点
    let by_id = agentos_tenant::scope(
        agentos_core::types::TenantContext::new(TENANT, "s"),
        StorageBackend::get_run(&store, "run-2"),
    )
    .await
    .expect("按 run_id 反查");
    assert!(by_id.ended_at.is_none(), "反查读面无终点");
    let serialized = serde_json::to_value(&by_id).expect("序列化");
    assert!(
        serialized.get("ended_at").is_none(),
        "未结束不序列化 ended_at: {serialized}"
    );
}

/// b) 挂起行起新 run：归因在位（字符串 / 既有恢复路径留下的 null 墓碑两种
/// 形态）都不残留，且原本就缺席的终点不会被写出。
#[tokio::test]
async fn suspended_row_new_run_inherits_no_suspension_attribution() {
    let store = SqliteStore::open_memory().expect("open memory db");
    let pid = "pipe-drained";

    // b1：排空归因为字符串
    start_run(&store, pid, "run-1", "2026-11-25T02:00:00+00:00")
        .await
        .expect("起步簿记");
    StorageBackend::upsert_state_field(&store, pid, TENANT, "task.status", &json!("running"))
        .await
        .expect("任务域键写入");
    assert_eq!(
        store
            .suspend_running_runs("memory watermark self-heal")
            .expect("排空"),
        1
    );
    let before = table(&store, pid).await;
    assert_eq!(text(&before, "run_status"), Some("suspended"));
    assert_eq!(
        text(&before, "suspended_reason"),
        Some("memory watermark self-heal")
    );
    assert!(!before.contains_key("run_ended_at"), "挂起非终态本就无终点");

    start_run(&store, pid, "run-2", "2026-11-25T02:05:00+00:00")
        .await
        .expect("续跑轮起步簿记");
    assert_fresh_run_row(&store, pid, "run-2", "2026-11-25T02:05:00+00:00").await;

    // b2：归因是既有恢复路径留下的 null 墓碑行
    assert_eq!(store.suspend_running_runs(DRAIN_REASON).expect("再排空"), 1);
    let resume_cleared = json!({ "suspended_reason": null, "suspend_request_id": null });
    StorageBackend::upsert_state_fields(
        &store,
        pid,
        TENANT,
        resume_cleared.as_object().expect("对象"),
    )
    .await
    .expect("既有恢复路径的清键形态");
    assert_eq!(
        raw_row(&store, pid, "suspended_reason").map(|(_, kind)| kind),
        Some("null".to_string()),
        "前置：null 墓碑行在位"
    );

    start_run(&store, pid, "run-3", "2026-11-25T02:10:00+00:00")
        .await
        .expect("再次起步簿记");
    assert_fresh_run_row(&store, pid, "run-3", "2026-11-25T02:10:00+00:00").await;
    // 之后的排空仍把归因写成字符串标量
    assert_eq!(
        store.suspend_running_runs(DRAIN_REASON).expect("三次排空"),
        1
    );
    assert_eq!(
        raw_row(&store, pid, "suspended_reason"),
        Some((DRAIN_REASON.to_string(), "str".to_string())),
        "再排空写回字符串归因"
    );
}

/// c) 对照组：不起新 run 的终态行与挂起行，经过读面、他管道的新 run、本管道
/// 无关键写入之后原值保持。
#[tokio::test]
async fn without_new_run_start_prior_bookkeeping_is_kept() {
    let store = SqliteStore::open_memory().expect("open memory db");
    let swept_at = seed_crash_swept_after_drain(&store, "pipe-terminal", "run-t1").await;

    // 挂起对照行（排空是全库清扫：此时库内只有它一条 running）
    start_run(
        &store,
        "pipe-drained",
        "run-d1",
        "2026-11-25T03:00:00+00:00",
    )
    .await
    .expect("起步簿记");
    assert_eq!(store.suspend_running_runs(DRAIN_REASON).expect("排空"), 1);

    // 他管道起新 run + 本管道写一个非运行域键 + 读面各读一遍
    start_run(
        &store,
        "pipe-bystander",
        "run-b2",
        "2026-11-25T03:05:00+00:00",
    )
    .await
    .expect("他管道起步簿记");
    let _ = run_row(&store, "pipe-terminal").await;
    let _ = table(&store, "pipe-terminal").await;
    let _ = raw_row(&store, "pipe-terminal", "run_ended_at");
    let _ = StorageBackend::list_pipelines(&store, TENANT, None, 10)
        .await
        .expect("列表读取");
    StorageBackend::upsert_state_field(
        &store,
        "pipe-terminal",
        TENANT,
        "task.status",
        &json!("running"),
    )
    .await
    .expect("非运行域键写入");

    let terminal = run_row(&store, "pipe-terminal").await;
    assert_eq!(terminal.run_id, "run-t1");
    assert_eq!(terminal.status, RunStatus::Failed);
    assert_eq!(
        terminal.ended_at.as_deref(),
        Some(swept_at.as_str()),
        "未起新 run：终点原值保持"
    );
    let terminal_fields = table(&store, "pipe-terminal").await;
    assert_eq!(
        text(&terminal_fields, "run_stop_reason"),
        Some("crash_swept")
    );
    assert_eq!(
        text(&terminal_fields, "suspended_reason"),
        Some(DRAIN_REASON)
    );

    // 挂起行：仍 suspended + 归因在位（boot 自动恢复据此识别排空任务）
    let drained = run_row(&store, "pipe-drained").await;
    assert_eq!(drained.status, RunStatus::Suspended);
    assert!(drained.ended_at.is_none());
    let drained_fields = table(&store, "pipe-drained").await;
    assert_eq!(
        text(&drained_fields, "suspended_reason"),
        Some(DRAIN_REASON),
        "未恢复的排空行归因不得被清"
    );
}

/// d) 读面形状：/pipelines/runs 列表的 ended_at 为空且不序列化。
#[tokio::test]
async fn fresh_row_runs_list_has_no_ended_at() {
    let store = SqliteStore::open_memory().expect("open memory db");
    let pid = "pipe-shape";
    seed_crash_swept_after_drain(&store, pid, "run-1").await;
    start_run(&store, pid, "run-2", "2026-11-25T04:00:00+00:00")
        .await
        .expect("续跑轮起步簿记");

    // 读面①：/pipelines/runs（trait 包装）
    let all = StorageBackend::list_pipelines(&store, TENANT, None, 10)
        .await
        .expect("列表读取");
    let row = all
        .iter()
        .find(|r| r.pipeline_id.as_deref() == Some(pid))
        .expect("本管道在列表中");
    assert!(matches!(row.status, RunStatus::Running));
    assert!(row.ended_at.is_none(), "列表出口不得带上一轮终点");
    let serialized = serde_json::to_value(row).expect("序列化");
    assert!(
        serialized.get("ended_at").is_none(),
        "未结束不序列化 ended_at: {serialized}"
    );
    // 读面②：同步读法 + 状态过滤（终态过滤不得再命中本管道）
    let running = store
        .list_pipelines_inner(TENANT, Some("running"), 10)
        .expect("同步列表读取");
    assert!(
        running
            .iter()
            .any(|r| r.pipeline_id.as_deref() == Some(pid) && r.ended_at.is_none()),
        "running 过滤命中且无终点"
    );
    let failed = store
        .list_pipelines_inner(TENANT, Some("failed"), 10)
        .expect("同步列表读取");
    assert!(
        !failed.iter().any(|r| r.pipeline_id.as_deref() == Some(pid)),
        "failed 过滤不得命中新 run 行"
    );
}

/// d) 冷读合并：checkpoint 不带簿记键时，合并行只有表行那一份（无终点、
/// 未署名、无挂起归因）。
#[tokio::test]
async fn cold_merge_without_stale_copy_carries_no_prior_bookkeeping() {
    let store = SqliteStore::open_memory().expect("open memory db");
    let pid = "pipe-cold-clean";
    seed_crash_swept_after_drain(&store, pid, "run-1").await;
    start_run(&store, pid, "run-2", "2026-11-25T04:05:00+00:00")
        .await
        .expect("续跑轮起步簿记");
    StorageBackend::save_checkpoint(&store, pid, TENANT, 3, &json!({ "task.status": "running" }))
        .await
        .expect("落 checkpoint");

    let merged = cold_merge_equivalent(&store, pid).await;
    assert_eq!(text(&merged, "run_status"), Some("running"));
    assert_eq!(text(&merged, "run_stop_reason"), Some(""));
    assert!(!merged.contains_key("run_ended_at"));
    assert!(!merged.contains_key("suspended_reason"));
}

/// d) 冷读合并里 `run_stop_reason` 不被 checkpoint 旧署名顶替：表行的未署名
/// 空串压过副本（实现方为该键不真删的理由，这里独立复核）。
#[tokio::test]
async fn cold_merge_keeps_unsigned_stop_reason_over_stale_checkpoint_copy() {
    let store = SqliteStore::open_memory().expect("open memory db");
    let pid = "pipe-cold-sr";
    seed_crash_swept_after_drain(&store, pid, "run-1").await;
    let recovered_at_dispatch = table(&store, pid).await;
    start_run(&store, pid, "run-2", "2026-11-25T04:10:00+00:00")
        .await
        .expect("续跑轮起步簿记");
    let snapshot = Value::Object(recovered_at_dispatch.clone().into_iter().collect());
    StorageBackend::save_checkpoint(&store, pid, TENANT, 9, &snapshot)
        .await
        .expect("落 checkpoint");
    let (_, ckpt) = StorageBackend::load_latest_checkpoint(&store, pid, TENANT)
        .await
        .expect("读 checkpoint")
        .expect("checkpoint 在位");
    assert_eq!(
        ckpt.get("run_stop_reason").and_then(Value::as_str),
        Some("crash_swept"),
        "前置：快照里带着上一轮署名副本"
    );

    let merged = cold_merge_equivalent(&store, pid).await;
    assert_eq!(text(&merged, "run_status"), Some("running"));
    assert_eq!(
        text(&merged, "run_stop_reason"),
        Some(""),
        "上一轮署名不得经 checkpoint 副本复活到新 run 行"
    );
}

/// 冷读合并里 `run_ended_at` 不被 checkpoint 旧副本顶替。
///
/// 缺陷复现件（验收 V-B 的期望，当前不成立，默认不跑）：真删终点后表行缺席，
/// 合并序是「checkpoint 基线 → 表行逐键覆盖」，缺席的表行压不住快照里的
/// 上一轮终点副本——冷读行带着旧终点与 running 并存。
#[tokio::test]
#[ignore = "验收 V-B 缺陷复现件（当前失败）：冷读合并复活真删的 run_ended_at。单独跑 --ignored"]
async fn cold_merge_does_not_resurrect_deleted_end_time_from_checkpoint_copy() {
    let store = SqliteStore::open_memory().expect("open memory db");
    let pid = "pipe-cold-end";
    seed_crash_swept_after_drain(&store, pid, "run-1").await;
    // 快照须在起步之后落：存的是起步后仍留在 run state 里的那一份
    let recovered_at_dispatch = table(&store, pid).await;
    start_run(&store, pid, "run-2", "2026-11-25T04:20:00+00:00")
        .await
        .expect("续跑轮起步簿记");
    let snapshot = Value::Object(recovered_at_dispatch.clone().into_iter().collect());
    StorageBackend::save_checkpoint(&store, pid, TENANT, 9, &snapshot)
        .await
        .expect("落 checkpoint");

    let merged = cold_merge_equivalent(&store, pid).await;
    assert_eq!(
        text(&merged, "run_ended_at"),
        None,
        "冷读合并行不得带上一轮终点，实际 {:?}",
        merged.get("run_ended_at")
    );
}

/// 冷读合并里 `suspended_reason` 不被 checkpoint 旧副本顶替（同上，缺陷复现件）。
#[tokio::test]
#[ignore = "验收 V-B 缺陷复现件（当前失败）：冷读合并复活真删的 suspended_reason。单独跑 --ignored"]
async fn cold_merge_does_not_resurrect_deleted_suspension_attribution_from_checkpoint_copy() {
    let store = SqliteStore::open_memory().expect("open memory db");
    let pid = "pipe-cold-susp";
    seed_crash_swept_after_drain(&store, pid, "run-1").await;
    let recovered_at_dispatch = table(&store, pid).await;
    start_run(&store, pid, "run-2", "2026-11-25T04:30:00+00:00")
        .await
        .expect("续跑轮起步簿记");
    let snapshot = Value::Object(recovered_at_dispatch.clone().into_iter().collect());
    StorageBackend::save_checkpoint(&store, pid, TENANT, 9, &snapshot)
        .await
        .expect("落 checkpoint");

    let merged = cold_merge_equivalent(&store, pid).await;
    assert_eq!(
        text(&merged, "suspended_reason"),
        None,
        "冷读合并行不得带上一轮挂起归因，实际 {:?}",
        merged.get("suspended_reason")
    );
}

/// 事务性：清键被拒（只拦第二个清键）时整批回滚——运行键不翻、已执行的第一
/// 个清键也不留；解除后同一次簿记正常落库。
#[tokio::test]
async fn failed_clear_rolls_back_run_keys_and_earlier_clear() {
    let store = SqliteStore::open_memory().expect("open memory db");
    let pid = "pipe-tx";
    let swept_at = seed_crash_swept_after_drain(&store, pid, "run-1").await;
    store
        .with_conn(|c| {
            c.execute_batch(
                "CREATE TRIGGER block_second_clear BEFORE DELETE ON pipeline_state \
                 WHEN OLD.pipeline_id = 'pipe-tx' AND OLD.field_key = 'suspended_reason' \
                 BEGIN SELECT RAISE(ABORT, 'second clear blocked'); END",
            )
        })
        .expect("建触发器");

    let err = start_run(&store, pid, "run-2", "2026-11-25T05:00:00+00:00")
        .await
        .expect_err("清键被拒必须报错");
    assert!(
        err.to_string().contains("second clear blocked"),
        "失败须来自清键面: {err}"
    );

    // 整批回滚：行仍是上一轮终态形态
    let row = run_row(&store, pid).await;
    assert_eq!(row.run_id, "run-1", "运行键未半套落库");
    assert_eq!(row.status, RunStatus::Failed);
    assert_eq!(row.ended_at.as_deref(), Some(swept_at.as_str()));
    let fields = table(&store, pid).await;
    assert_eq!(text(&fields, "run_stop_reason"), Some("crash_swept"));
    assert!(
        raw_row(&store, pid, "run_ended_at").is_some(),
        "第一个清键已在本事务内执行过，必须随整批回滚"
    );
    assert!(raw_row(&store, pid, "suspended_reason").is_some());

    store
        .with_conn(|c| c.execute_batch("DROP TRIGGER block_second_clear"))
        .expect("删触发器");
    start_run(&store, pid, "run-2", "2026-11-25T05:00:00+00:00")
        .await
        .expect("解除拒绝后起步簿记");
    assert_fresh_run_row(&store, pid, "run-2", "2026-11-25T05:00:00+00:00").await;
}

/// 写屏障：已删除管道的新 run 起步是空操作（不报错、不翻运行键、不清任何行）。
#[tokio::test]
async fn deleted_pipeline_new_run_is_noop_and_clears_nothing() {
    let store = SqliteStore::open_memory().expect("open memory db");
    let pid = "pipe-deleted";
    let swept_at = seed_crash_swept_after_drain(&store, pid, "run-1").await;
    agentos_engine::deleted_pipelines::mark_deleted(pid);

    start_run(&store, pid, "run-2", "2026-11-25T05:10:00+00:00")
        .await
        .expect("写屏障语义是丢弃写入、不报错");

    let row = run_row(&store, pid).await;
    assert_eq!(row.run_id, "run-1");
    assert_eq!(row.status, RunStatus::Failed);
    assert_eq!(row.ended_at.as_deref(), Some(swept_at.as_str()));
    let fields = table(&store, pid).await;
    assert_eq!(text(&fields, "run_stop_reason"), Some("crash_swept"));
    assert_eq!(text(&fields, "suspended_reason"), Some(DRAIN_REASON));
    agentos_engine::deleted_pipelines::unmark_deleted(pid);
}
