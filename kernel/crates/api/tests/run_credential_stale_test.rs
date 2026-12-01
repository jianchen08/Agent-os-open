// @feature: FP-0.2.〇 运行簿记 | @vision: V4 可观测 | @ci: rust-test
//! 新 run 起步清上一轮的审批挂起凭据（`suspend_request_id`）。
//!
//! 凭据标识的是**上一轮 run** 的一次审批挂起。上一轮未经 interaction.respond /
//! pipeline-executor.resume 清键就收束（如用户停止）时凭据留在表里；续跑轮起步
//! 不清它，运行投影会把陈旧凭据映射回 metadata.pending_interaction_request_id
//! ——续跑轮一旦停泊挂起（child_task_guard / DSL Wait），resume_pipeline 便误判
//! 「审批挂起在飞」只翻簿记不派发：无人收尾的幽灵 running，任务静默停摆。
//!
//! 路由器、存储与 resume_pipeline 裁决链全是真实实现，只把恢复派发换成记录
//! 替身（断言派发与否）。

use std::sync::{Arc, Mutex};

use agentos_core::traits::StorageBackend;
use agentos_mcp::CapabilityRouter;
use serde_json::json;

type Dispatched = Arc<Mutex<Vec<(String, String, String, Option<serde_json::Value>)>>>;

fn fields(body: serde_json::Value) -> serde_json::Map<String, serde_json::Value> {
    body.as_object().cloned().expect("对象")
}

/// 带内存库与恢复派发记录替身的路由器。
fn router_with_dispatch_sink(
    store: Arc<dyn StorageBackend>,
) -> (
    agentos_api::capability_router::KernelCapabilityRouter,
    Dispatched,
) {
    let dispatched: Dispatched = Arc::new(Mutex::new(Vec::new()));
    let sink = dispatched.clone();
    let router = agentos_api::capability_router::KernelCapabilityRouter::with_metrics(
        agentos_api::metrics::MetricsAggregator::new(),
    )
    .with_store(store)
    .with_pipeline_resumer(Arc::new(
        move |pipeline_id: String,
              thread_id: String,
              user_id: String,
              state_overlay: Option<serde_json::Value>| {
            let sink = sink.clone();
            Box::pin(async move {
                sink.lock()
                    .unwrap()
                    .push((pipeline_id, thread_id, user_id, state_overlay));
                Ok(())
            })
                as std::pin::Pin<Box<dyn std::future::Future<Output = Result<(), String>> + Send>>
        },
    ));
    (router, dispatched)
}

/// 上一轮审批挂起留下的凭据，不得让续跑轮的停泊挂起被误判为审批挂起在飞：
/// resume_pipeline 照常派发续跑轮，表里的陈旧凭据随续跑轮起步真删。
/// 对照：凭据属于**当前这一轮**的审批挂起时（挂起之后才落的凭据），裁决仍是
/// 只翻簿记不派发。
#[tokio::test]
async fn resume_pipeline_dispatches_continuation_for_parked_new_run() {
    let sqlite = Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
    let store: Arc<dyn StorageBackend> = sqlite.clone();
    let (router, dispatched) = router_with_dispatch_sink(store.clone());

    agentos_tenant::scope(
        agentos_core::types::TenantContext::new("tenant_stale_cred", "thread_stale_cred"),
        async {
            let tenant = agentos_tenant::current_or_default("default").tenant_id;
            let pid = "pipe_stale_cred";
            store
                .link_pipeline_session(pid, "thread_stale_cred", &tenant)
                .await
                .unwrap();

            // 上一轮：审批挂起（凭据 req_old）后被用户停止收束——凭据无人清
            store
                .record_run_start(pid, &tenant, "run_old", "h", "2026-10-15T00:00:00+00:00")
                .await
                .unwrap();
            sqlite
                .upsert_state_fields(
                    pid,
                    &tenant,
                    &fields(json!({
                        "run_status": "suspended",
                        "suspend_request_id": "req_old",
                        "task.submitted_by": "u_owner",
                    })),
                )
                .unwrap();
            sqlite
                .upsert_state_fields(
                    pid,
                    &tenant,
                    &fields(json!({
                        "run_status": "cancelled",
                        "run_ended_at": "2026-10-15T01:00:00+00:00",
                    })),
                )
                .unwrap();

            // 续跑轮起步后停泊挂起（child_task_guard / DSL Wait：本轮没有审批凭据）
            store
                .record_run_start(pid, &tenant, "run_new", "h", "2026-10-15T02:00:00+00:00")
                .await
                .unwrap();
            sqlite
                .upsert_state_fields(pid, &tenant, &fields(json!({ "run_status": "suspended" })))
                .unwrap();

            let resumed = router
                .handle(
                    "pipeline-executor",
                    "resume_pipeline",
                    json!({ "pipeline_id": pid }),
                )
                .await
                .unwrap();
            assert_eq!(
                resumed["dispatched"], true,
                "陈旧凭据不得让续跑轮的停泊挂起被误判为审批挂起在飞: {resumed}"
            );
            assert_eq!(
                dispatched.lock().unwrap().as_slice(),
                [(
                    pid.to_string(),
                    "thread_stale_cred".to_string(),
                    "u_owner".to_string(),
                    None
                )],
                "续跑轮经恢复派发链拉起（身份回落持久化属主）"
            );
            let row = sqlite.load_pipeline_state(pid, &tenant).unwrap();
            assert!(
                !row.contains_key("suspend_request_id"),
                "上一轮凭据随续跑轮起步真删，实际 {:?}",
                row.get("suspend_request_id")
            );

            // 对照：本轮的审批挂起凭据（挂起之后才落）照旧生效
            sqlite
                .upsert_state_fields(
                    pid,
                    &tenant,
                    &fields(json!({ "suspend_request_id": "req_current" })),
                )
                .unwrap();
            let flipped = router
                .handle(
                    "pipeline-executor",
                    "resume_pipeline",
                    json!({ "pipeline_id": pid }),
                )
                .await
                .unwrap();
            assert_eq!(
                flipped["dispatched"], false,
                "本轮审批挂起在飞：只翻簿记，真唤醒走 interaction.respond"
            );
            assert_eq!(dispatched.lock().unwrap().len(), 1, "对照分支不派发");
        },
    )
    .await;
}

/// 新 run 起步清凭据只发生在本管道的新 run 起步：不起步的行凭据原样（审批挂起
/// 中的 run 等待应答期间，凭据是 interaction.respond 的反查锚，不得被误清）。
#[test]
fn credential_of_untouched_pipeline_is_kept() {
    let store = Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
    let tenant = "tenant_cred_kept";
    store
        .record_run_start(
            "pipe_waiting",
            tenant,
            "run_w",
            "h",
            "2026-10-15T00:00:00+00:00",
        )
        .unwrap();
    store
        .upsert_state_fields(
            "pipe_waiting",
            tenant,
            &fields(json!({ "run_status": "suspended", "suspend_request_id": "req_live" })),
        )
        .unwrap();
    // 他管道起新 run
    store
        .record_run_start(
            "pipe_other",
            tenant,
            "run_o",
            "h",
            "2026-10-15T03:00:00+00:00",
        )
        .unwrap();

    let row = store.load_pipeline_state("pipe_waiting", tenant).unwrap();
    assert_eq!(
        row.get("suspend_request_id"),
        Some(&json!("req_live")),
        "未起新 run 的管道凭据不得被清"
    );
}
