// @feature: FP-0.2.〇 运行簿记 | @vision: V4 可观测 | @ci: rust-test
//! run 簿记键（run_ended_at / run_stop_reason / suspended_reason）的 per-run 契约。
//!
//! 三键的唯一真值是 pipeline_state 表行；state 里的副本只是某一轮的快照：
//! - 真删型两键（run_ended_at / suspended_reason）不入档、不回流：新 run 起步
//!   真删表行后，冷读合并（最新 checkpoint 基线 + 表行逐键覆盖）不得被旧副本
//!   顶回上一轮终点与挂起归因；
//! - 本轮值：引擎终态映射点把本轮 run_stop_reason / run_ended_at 写回终态
//!   state（终态事件载荷与表行同值），state 里的上一轮副本一律被顶替。
//!   run_stop_reason 随收尾快照落档（表行起步落未署名空串压住冷读合并里的
//!   副本），因此仍会被恢复合并带回上一轮署名——靠终态写回顶替。

use std::collections::BTreeMap;
use std::path::Path;
use std::sync::Arc;

use agentos_core::traits::{PluginInvoker, StorageBackend};
use agentos_core::types::{
    LoopBody, PipelineConfig, PipelineStep, PluginContext, PluginError, PluginResult,
    TenantContext, ToolExecutionResult,
};
use agentos_engine::compiler::compile_pipeline;
use agentos_engine::{PipelineExecutor, SqliteStore};
use async_trait::async_trait;
use serde_json::{json, Value};

const TENANT: &str = "tenant-run-bookkeeping";
const DRAIN_REASON: &str = "system/restart: manual";
/// 新 run 起步被真删的两个簿记键（表行缺席 = 未发生）。
const TRUE_DELETED_KEYS: [&str; 2] = ["run_ended_at", "suspended_reason"];
const STALE_END: &str = "2020-01-01T00:00:00+00:00";

async fn table(store: &SqliteStore, pid: &str) -> BTreeMap<String, Value> {
    StorageBackend::load_pipeline_state(store, pid, TENANT)
        .await
        .expect("表行读取")
        .into_iter()
        .collect()
}

async fn start_run(store: &SqliteStore, pid: &str, run_id: &str, started_at: &str) {
    StorageBackend::record_run_start(store, pid, TENANT, run_id, "h", started_at)
        .await
        .expect("起步簿记");
}

/// 上一轮终态行：起步 → 排空（落挂起归因）→ 翻回 running → 启动清扫
/// （failed + crash_swept + 终点）。返回清扫后的表行——起步后仍会留在 run
/// state 里的那一份旧副本就长这样。排空/清扫是全库扫，调用方保证此刻库内
/// 只有本管道一行 running。
async fn seed_crash_swept_row(store: &SqliteStore, pid: &str) -> BTreeMap<String, Value> {
    start_run(store, pid, "run-1", "2026-11-25T00:50:00+00:00").await;
    StorageBackend::upsert_state_field(store, pid, TENANT, "task.status", &json!("running"))
        .await
        .expect("任务域键写入");
    assert_eq!(store.suspend_running_runs(DRAIN_REASON).expect("排空"), 1);
    StorageBackend::upsert_state_fields(
        store,
        pid,
        TENANT,
        json!({ "run_status": "running" })
            .as_object()
            .expect("对象"),
    )
    .await
    .expect("翻回 running");
    assert_eq!(
        store.reap_orphan_runs().expect("启动清扫"),
        vec![pid.to_string()]
    );
    let prior = table(store, pid).await;
    assert_eq!(prior.get("run_stop_reason"), Some(&json!("crash_swept")));
    assert_eq!(prior.get("suspended_reason"), Some(&json!(DRAIN_REASON)));
    assert!(prior.get("run_ended_at").is_some_and(|v| v.is_string()));
    prior
}

/// 冷读合并的等价读法（api merge_cold_state 的合并序）：最新 checkpoint 基线 +
/// 表行逐键覆盖，两路输入都是公开读面。
async fn cold_read(store: &SqliteStore, pid: &str) -> BTreeMap<String, Value> {
    let mut merged = StorageBackend::load_latest_checkpoint(store, pid, TENANT)
        .await
        .expect("读 checkpoint")
        .and_then(|(_, state)| state.as_object().cloned())
        .unwrap_or_default();
    for (k, v) in table(store, pid).await {
        merged.insert(k, v);
    }
    merged.into_iter().collect()
}

async fn latest_checkpoint(store: &SqliteStore, pid: &str) -> Value {
    StorageBackend::load_latest_checkpoint(store, pid, TENANT)
        .await
        .expect("读 checkpoint")
        .expect("checkpoint 在位")
        .1
}

/// checkpoint 不携带真删型簿记键（字符串与 null 两种值形态各验）。
/// 对照：run_stop_reason 随快照落档（表行起步空串压住它），插件域键与 ckpt
/// 水位照常落档。
#[tokio::test]
async fn checkpoint_strips_true_deleted_bookkeeping_keys_only() {
    let store = SqliteStore::open_memory().expect("open memory db");
    // 输入 a：新 run 起步后仍带着起步前旧副本的 state
    let prior = seed_crash_swept_row(&store, "pipe-rerun").await;
    start_run(&store, "pipe-rerun", "run-2", "2026-11-25T01:10:00+00:00").await;
    let stale_copy = Value::Object(prior.into_iter().collect());
    StorageBackend::save_checkpoint(&store, "pipe-rerun", TENANT, 9, &stale_copy)
        .await
        .expect("落 checkpoint");
    // 输入 b：首个 run 的 state，簿记键是任意标量（含 null 墓碑形态）
    let fresh = json!({
        "task.status": "running",
        "run_ended_at": "2026-11-25T02:00:00+00:00",
        "run_stop_reason": "",
        "suspended_reason": null,
    });
    StorageBackend::save_checkpoint(&store, "pipe-fresh", TENANT, 4, &fresh)
        .await
        .expect("落 checkpoint");

    let kept_stop_reason = [("pipe-rerun", "crash_swept"), ("pipe-fresh", "")];
    for (pid, stop_reason) in kept_stop_reason {
        let ckpt = latest_checkpoint(&store, pid).await;
        for key in TRUE_DELETED_KEYS {
            assert!(
                ckpt.get(key).is_none(),
                "{pid}: checkpoint 不得携带 {key}，实际 {}",
                ckpt.get(key).expect("上面已断言缺席")
            );
        }
        assert_eq!(
            ckpt.get("run_stop_reason"),
            Some(&json!(stop_reason)),
            "{pid}: run_stop_reason 随快照落档"
        );
        assert_eq!(ckpt["task.status"], "running", "{pid}: 插件域键照常落档");
        assert!(ckpt.get("ckpt_max_seq").is_some(), "{pid}: 水位照常落档");
    }
}

/// 新 run 起步后的冷读行只有本轮簿记：无终点、无挂起归因、停止原因未署名——
/// 即便最新 checkpoint 是起步后落的那份（旧副本仍在）。
/// 对照：不起新 run 的同一行，冷读原值保持（清键只随本管道的新 run 起步发生）。
#[tokio::test]
async fn cold_read_after_new_run_start_carries_only_current_run_bookkeeping() {
    let rerun = SqliteStore::open_memory().expect("open memory db");
    let prior = seed_crash_swept_row(&rerun, "pipe-cold").await;
    start_run(&rerun, "pipe-cold", "run-2", "2026-11-25T04:20:00+00:00").await;
    let stale_copy = Value::Object(prior.into_iter().collect());
    StorageBackend::save_checkpoint(&rerun, "pipe-cold", TENANT, 9, &stale_copy)
        .await
        .expect("落 checkpoint");
    let merged = cold_read(&rerun, "pipe-cold").await;
    assert_eq!(merged.get("run_status"), Some(&json!("running")));
    assert_eq!(
        merged.get("run_stop_reason"),
        Some(&json!("")),
        "运行中的 run 未署名（空串在位，不是上一轮署名）"
    );
    assert!(
        !merged.contains_key("run_ended_at"),
        "冷读行不得带上一轮终点，实际 {:?}",
        merged.get("run_ended_at")
    );
    assert!(
        !merged.contains_key("suspended_reason"),
        "冷读行不得带上一轮挂起归因，实际 {:?}",
        merged.get("suspended_reason")
    );

    // 对照另起一个库：排空/清扫是全库扫，不能与上一段的 running 行同库
    let untouched = SqliteStore::open_memory().expect("open memory db");
    let kept_prior = seed_crash_swept_row(&untouched, "pipe-kept").await;
    let kept_copy = Value::Object(kept_prior.into_iter().collect());
    StorageBackend::save_checkpoint(&untouched, "pipe-kept", TENANT, 9, &kept_copy)
        .await
        .expect("落 checkpoint");
    let kept = cold_read(&untouched, "pipe-kept").await;
    assert_eq!(kept.get("run_status"), Some(&json!("failed")));
    assert_eq!(kept.get("run_stop_reason"), Some(&json!("crash_swept")));
    assert_eq!(kept.get("suspended_reason"), Some(&json!(DRAIN_REASON)));
    assert!(
        kept.get("run_ended_at").is_some_and(|v| v.is_string()),
        "未起新 run：终点原值保持"
    );
}

// ── 引擎终态映射点写回本轮簿记 ──────────────────────────────────────────

/// 单步插件恒定返回同一批 state_updates 的替身。
struct FixedInvoker(PluginResult);

#[async_trait]
impl PluginInvoker for FixedInvoker {
    async fn invoke_pipeline_plugin<'a>(
        &self,
        _plugin_id: &str,
        _ctx: &PluginContext<'a>,
    ) -> Result<PluginResult, PluginError> {
        Ok(self.0.clone())
    }

    async fn invoke_tool(
        &self,
        _plugin_id: &str,
        _tool_name: &str,
        _inputs: &Value,
    ) -> Result<ToolExecutionResult, PluginError> {
        Ok(ToolExecutionResult::success(Value::Null))
    }

    async fn send_lifecycle_hook(
        &self,
        _plugin_id: &str,
        _hook: agentos_core::traits::LifecycleHook,
        _context: &agentos_core::traits::HookContext,
    ) -> Result<(), PluginError> {
        Ok(())
    }
}

fn one_step_pipeline() -> PipelineConfig {
    PipelineConfig {
        name: "run_bookkeeping".into(),
        loop_bodies: vec![LoopBody {
            id: "main".into(),
            steps: vec![PipelineStep {
                id: "only".into(),
                steps: vec!["pipeline_finish".into()],
                when: None,
                context: std::collections::HashMap::new(),
                routes: vec![],
                loop_config: None,
            }],
            while_cond: None,
            exit_routes: vec![],
            run_on_error: false,
        }],
        checkpoint: Default::default(),
        initial_state: std::collections::HashMap::new(),
        max_rounds: None,
    }
}

/// 跑一轮单步管道：`stale` 是初值里预埋的上一轮副本（模拟恢复合并带回的
/// 陈旧簿记），返回 (终态 state, 表行, 库句柄)。
async fn run_once(
    pid: &str,
    updates: Value,
    stale: Value,
) -> (Value, BTreeMap<String, Value>, Arc<SqliteStore>) {
    let store = Arc::new(SqliteStore::open_memory().expect("open memory db"));
    let invoker_result = PluginResult {
        state_updates: updates
            .as_object()
            .expect("state_updates 是对象")
            .iter()
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect(),
        ..PluginResult::default()
    };
    let executor = PipelineExecutor::new(
        Arc::new(FixedInvoker(invoker_result)) as Arc<dyn PluginInvoker>,
        Path::new(".").to_path_buf(),
        TenantContext::new(TENANT, "s"),
        vec!["pipeline_finish".to_string()],
        store.clone() as Arc<dyn StorageBackend>,
        format!("run-{pid}"),
    );
    let compiled = compile_pipeline(
        &one_step_pipeline(),
        &Default::default(),
        executor.plugin_ids(),
    )
    .expect("compile ok");
    let mut initial = json!({ "pipeline_id": pid, "message": "干活" });
    for (k, v) in stale.as_object().expect("对象") {
        initial[k.as_str()] = v.clone();
    }
    let final_state = executor
        .run_compiled(&compiled, initial)
        .await
        .expect("run ok");
    let rows = table(&store, pid).await;
    (final_state, rows, store)
}

/// 终态 state 的 run_stop_reason / run_ended_at 是本轮值（初值里的上一轮副本被
/// 顶替），表行终点与终态 state 同串（单值源）。
/// 三组有区分度输入：署名失败 / 未署名完成 / 用户停止。
#[tokio::test]
async fn terminal_state_and_table_carry_this_run_bookkeeping() {
    let stale = json!({
        "run_ended_at": STALE_END,
        "run_stop_reason": "crash_swept",
    });
    let cases: [(&str, Value, &str, &str); 3] = [
        (
            "pipe-signed",
            json!({ "ended": true, "router.stop_reason": "timeout" }),
            "failed",
            "timeout",
        ),
        ("pipe-unsigned", json!({ "ended": true }), "completed", ""),
        (
            "pipe-cancelled",
            json!({ "ended": true, "router.stop_reason": "user_requested" }),
            "cancelled",
            "user_requested",
        ),
    ];
    for (pid, updates, run_status, stop_reason) in cases {
        let (final_state, rows, _store) = run_once(pid, updates, stale.clone()).await;
        assert_eq!(final_state["run_status"], run_status, "{pid}: 终态映射");
        assert_eq!(
            final_state["run_stop_reason"], stop_reason,
            "{pid}: 终态 state 的署名是本轮值，不取初值里的上一轮副本"
        );
        let ended_at = final_state["run_ended_at"]
            .as_str()
            .unwrap_or_else(|| panic!("{pid}: 终态带本轮终点"));
        assert!(
            !ended_at.is_empty() && ended_at != STALE_END,
            "{pid}: 终点是本轮值，实际 {ended_at}"
        );
        assert_eq!(
            rows.get("run_status"),
            Some(&json!(run_status)),
            "{pid}: 表行运行状态"
        );
        assert_eq!(
            rows.get("run_ended_at"),
            Some(&json!(ended_at)),
            "{pid}: 表行终点与终态 state 同串"
        );
    }
}

/// 非终态（挂起）轮：不写终点（挂起不是结束），署名恒为未署名空串——初值里
/// 恢复合并带回的上一轮署名同样被顶替，与表行保持的起步空串同值。
#[tokio::test]
async fn suspended_run_writes_no_end_time_and_unsigned_stop_reason() {
    let (final_state, rows, _store) = run_once(
        "pipe-suspended",
        json!({ "suspended": true }),
        json!({ "run_stop_reason": "crash_swept" }),
    )
    .await;
    assert_eq!(final_state["run_status"], "suspended");
    assert_eq!(
        final_state["run_stop_reason"], "",
        "挂起轮署名是未署名空串，不得带上一轮署名"
    );
    assert!(
        final_state.get("run_ended_at").is_none(),
        "挂起轮不写终点，实际 {}",
        final_state["run_ended_at"]
    );
    assert_eq!(rows.get("run_status"), Some(&json!("suspended")));
    assert!(
        !rows.contains_key("run_ended_at"),
        "表行无终点，实际 {:?}",
        rows.get("run_ended_at")
    );
    assert_eq!(
        rows.get("run_stop_reason"),
        Some(&json!("")),
        "表行保持起步时的未署名空串"
    );
}

/// 收尾 checkpoint：终态 state 里本轮终点在场，落档时照样剥离真删型两键；
/// run_stop_reason 随快照落档。
#[tokio::test]
async fn run_end_checkpoint_strips_true_deleted_keys_keeps_stop_reason() {
    let pid = "pipe-ckpt";
    let (final_state, _rows, store) = run_once(pid, json!({ "ended": true }), json!({})).await;
    assert!(
        final_state["run_ended_at"].is_string(),
        "前置：终态 state 带本轮终点"
    );
    let ckpt = latest_checkpoint(store.as_ref(), pid).await;
    for key in TRUE_DELETED_KEYS {
        assert!(ckpt.get(key).is_none(), "收尾 checkpoint 不得携带 {key}");
    }
    assert_eq!(
        ckpt.get("run_stop_reason"),
        Some(&json!("")),
        "run_stop_reason 随收尾快照落档"
    );
}
