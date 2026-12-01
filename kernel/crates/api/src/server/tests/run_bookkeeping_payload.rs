// @feature: FP-0.2.〇 运行簿记 | @vision: V4 可观测 | @ci: rust-test
//! run 终态事件载荷的簿记键（run_stop_reason / run_ended_at）恒为本轮值。
//!
//! 冷恢复读的 pipeline_state 表里留着上一轮的簿记（崩溃清扫署名 + 旧终点 +
//! 排空归因）。它们不得回流成本轮 state 的影子——tasks 插件 task_failed 随写
//! 从载荷读 run_stop_reason / run_ended_at，读到的必须是**本轮**署名与终点。

use super::*;

/// 上一轮的终点字面值（只做「不等于」断言，防上一轮终点被当成本轮终点落进 task.ended_at）。
const STALE_END: &str = "2026-11-25T00:00:00+00:00";
const STALE_REASON: &str = "crash_swept";
const STALE_DRAIN: &str = "system/restart: manual";

/// 声明 domain_event 钩子的订阅插件（终态 run.* 事件的接收方）。
fn subscriber_manifest() -> agentos_core::traits::PluginManifest {
    serde_json::from_value(json!({
        "id": "trigger_sub", "name": "trigger_sub", "version": "1.0.0",
        "plugin_type": "system", "language": "python",
        "host_type": "sidecar", "entry": "",
        "capabilities": {"lifecycle_hooks": ["domain_event"]},
    }))
    .expect("valid manifest")
}

/// 表里留着上一轮的簿记：冷恢复（registry 未命中）读的就是这张表。
async fn seed_stale_run_bookkeeping(
    store: &Arc<dyn agentos_core::traits::StorageBackend>,
    pid: &str,
    tenant: &str,
) {
    agentos_core::traits::StorageBackend::upsert_state_fields(
        store.as_ref(),
        pid,
        tenant,
        json!({
            "run_id": "run-prev",
            "run_status": "failed",
            "run_stop_reason": STALE_REASON,
            "run_ended_at": STALE_END,
            "suspended_reason": STALE_DRAIN,
            "task.id": pid,
            "task.status": "running",
        })
        .as_object()
        .expect("对象"),
    )
    .await
    .expect("上一轮簿记写入");
}

/// 等订阅插件收到指定域事件，返回其 state 载荷（广播是 fire-and-forget）。
async fn wait_payload(invoker: &RecordingInvoker, event: &str) -> serde_json::Value {
    for _ in 0..50 {
        let hit = invoker
            .hooks
            .lock()
            .unwrap()
            .iter()
            .find(|(_, _, ctx)| ctx["event"] == json!(event))
            .map(|(_, _, ctx)| ctx["state"].clone());
        if let Some(payload) = hit {
            return payload;
        }
        tokio::time::sleep(std::time::Duration::from_millis(100)).await;
    }
    panic!("订阅插件未收到 {event} 事件");
}

async fn run_with_stale_rows(
    suffix: &str,
    stop_reason: Option<&str>,
) -> (
    serde_json::Value,
    std::collections::HashMap<String, serde_json::Value>,
) {
    let (state, invoker, store, _sqlite, _user_space_guard) = make_engine_state();
    state.manifests.write().await.push(subscriber_manifest());
    state
        .enabled_plugin_ids
        .write()
        .await
        .insert("trigger_sub".to_string());
    let tenant = format!("tenant_bk_{suffix}");
    let thread = format!("thread_bk_{suffix}");
    let pid = format!("pipe_bk_{suffix}");
    seed_stale_run_bookkeeping(&store, &pid, &tenant).await;

    let overlay = stop_reason
        .map(|reason| json!({ "router.stop_reason": reason }))
        .unwrap_or_else(|| json!({}));
    let outcome = agentos_tenant::scope(
        TenantContext::new(&tenant, &thread),
        process_via_engine(
            &state,
            &agentos_core::types::DispatchRequest {
                thread_id: thread.clone(),
                user_id: String::new(),
                pipeline_id: pid.clone(),
                content: "续跑".to_string(),
                client_message_id: String::new(),
                source: agentos_core::types::PendingInputSource::System,
                execution_context: None,
                state_overlay: Some(overlay),
                pipeline_config_id: None,
            },
            "agentos",
            "o1",
        ),
    )
    .await;
    let event = if outcome.failed {
        "run.failed"
    } else {
        "run.completed"
    };
    let payload = wait_payload(&invoker, event).await;
    let table = StorageBackend::load_pipeline_state(store.as_ref(), &pid, &tenant)
        .await
        .expect("表行读取");
    (payload, table)
}

/// 署名失败轮：载荷的 run_stop_reason 是本轮署名（不是表里上一轮的
/// crash_swept），run_ended_at 是本轮终点（不是上一轮终点），排空归因不带出；
/// 落表的簿记与载荷同值（订阅方与对账面读同一份事实）。
#[tokio::test]
async fn signed_failure_payload_carries_current_run_bookkeeping() {
    let (payload, table) = run_with_stale_rows("signed", Some("timeout")).await;

    assert_eq!(
        payload["run_stop_reason"], "timeout",
        "载荷署名必须是本轮的，不得是上一轮表行的影子: {payload}"
    );
    let ended_at = payload["run_ended_at"]
        .as_str()
        .expect("终态载荷带本轮终点");
    assert!(
        !ended_at.is_empty() && ended_at != STALE_END,
        "载荷终点必须是本轮的，实际 {ended_at}"
    );
    assert!(
        payload.get("suspended_reason").is_none(),
        "上一轮排空归因不得回流进本轮终态: {}",
        payload["suspended_reason"]
    );
    assert_eq!(
        table.get("run_stop_reason").and_then(|v| v.as_str()),
        Some("timeout"),
        "表行署名与载荷同值"
    );
    assert_eq!(
        table.get("run_ended_at").and_then(|v| v.as_str()),
        Some(ended_at),
        "表行终点与载荷同值（单值源）"
    );
}

/// 对照（未署名完成轮）：载荷署名是未署名空串，同样不被上一轮署名顶替；
/// 终点是本轮的。
#[tokio::test]
async fn unsigned_run_payload_does_not_inherit_prior_stop_reason() {
    let (payload, table) = run_with_stale_rows("unsigned", None).await;

    assert_eq!(
        payload["run_stop_reason"], "",
        "未署名轮的载荷署名是空串，不得继承上一轮署名: {payload}"
    );
    let ended_at = payload["run_ended_at"]
        .as_str()
        .expect("终态载荷带本轮终点");
    assert_ne!(ended_at, STALE_END, "载荷终点必须是本轮的");
    assert!(payload.get("suspended_reason").is_none());
    assert_eq!(
        table.get("run_stop_reason").and_then(|v| v.as_str()),
        Some(""),
        "表行署名与载荷同值"
    );
}
