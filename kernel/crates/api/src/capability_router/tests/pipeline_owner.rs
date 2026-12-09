// @feature: FP-0.2.一 插件协议 | @ci: rust-test
//! `pipeline-executor.resume_pipeline` 身份解析：调用链完全无身份时按目标管道
//! 坐标（映射行租户 + 属主）取派发身份（ADR
//! docs/decisions/2026-12-08-interface-call-identity-from-target-pipeline.md）。
//!
//! 测试体独立成件（tests.rs 已超触碰拆分线，只留一行 mod 声明）。

use super::*;
use agentos_core::traits::StorageBackend;
use std::sync::{Arc, Mutex};

/// 恢复派发记录桩：捕获每次续跑派发的 (pipeline, thread, user, overlay)。
fn router_with_resumer(
    store: Arc<dyn StorageBackend>,
) -> (KernelCapabilityRouter, Arc<DispatchedResumes>) {
    let dispatched: Arc<DispatchedResumes> = Arc::new(Mutex::new(Vec::new()));
    let sink = dispatched.clone();
    let router = KernelCapabilityRouter::with_metrics(MetricsAggregator::new())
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
                    as std::pin::Pin<
                        Box<dyn std::future::Future<Output = Result<(), String>> + Send>,
                    >
            },
        ));
    (router, dispatched)
}

/// 管道夹具：映射行（租户 = `tenant`）+ 会话行（可选属主）+ 一条挂起 run
/// （同租户；经 suspend_pipeline 翻 Suspended，与审批挂起同形）。
async fn seed_suspended_pipeline(
    router: &KernelCapabilityRouter,
    store: &Arc<dyn StorageBackend>,
    pipeline_id: &str,
    thread: &str,
    tenant: &str,
    session_owner: Option<&str>,
) {
    let scope_ctx = agentos_core::types::TenantContext::new(tenant.to_string(), thread.to_string());
    let (pid, thread, owner) = (
        pipeline_id.to_string(),
        thread.to_string(),
        session_owner.map(str::to_string),
    );
    let store = store.clone();
    agentos_tenant::scope(scope_ctx, async move {
        store
            .record_run_start(
                &pid,
                tenant,
                &format!("run_{pid}"),
                "h",
                "2026-12-08T00:00:00+00:00",
            )
            .await
            .unwrap();
        store
            .link_pipeline_session(&pid, &thread, tenant)
            .await
            .unwrap();
        if let Some(owner) = owner.as_deref() {
            store
                .create_session(&agentos_core::types::SessionRecord {
                    thread_id: thread,
                    title: None,
                    intent: None,
                    current_state: "active".to_string(),
                    agent_id: None,
                    active_pipeline_id: Some(pid.clone()),
                    pipeline_ids: vec![pid.clone()],
                    metadata: Some(serde_json::json!({"user_id": owner})),
                    created_at: "2026-12-08T00:00:00Z".to_string(),
                    updated_at: "2026-12-08T00:00:00Z".to_string(),
                    last_active_at: None,
                })
                .await
                .unwrap();
        }
        router
            .handle(
                "pipeline-executor",
                "suspend_pipeline",
                serde_json::json!({"pipeline_id": pid}),
            )
            .await
            .unwrap();
    })
    .await;
}

/// 无身份续跑按目标属主派发：内核二源各自独立可达（会话属主优先于身份键），
/// 业务域键（`task.submitted_by`）不参与解析。调用不在任何执行上下文里，
/// 管道数据住在私有租户。
#[tokio::test]
async fn resume_without_identity_dispatches_as_target_owner() {
    let cases: [(&str, &str); 2] = [("session", "u_session_owner"), ("state", "u_state_owner")];
    for (source, owner) in cases {
        let store: Arc<dyn StorageBackend> =
            Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
        let (router, dispatched) = router_with_resumer(store.clone());
        let (pid, thread, tenant) = (
            format!("pipe_resume_{source}"),
            format!("thread-resume-{source}"),
            format!("t_private_{source}"),
        );
        let session_owner = (source == "session").then_some(owner);
        seed_suspended_pipeline(&router, &store, &pid, &thread, &tenant, session_owner).await;
        // 同步种下任务域键作为干扰项：内核不得读它、更不得顶掉内核属主
        let mut fields = serde_json::Map::new();
        fields.insert(
            "task.submitted_by".to_string(),
            serde_json::json!("u_task_ignored"),
        );
        if source == "state" {
            fields.insert("user_id".to_string(), serde_json::json!(owner));
        }
        store
            .upsert_state_fields(&pid, &tenant, &fields)
            .await
            .unwrap();

        // 后台发起（触发器定时器 / HTTP 面回传）：不在任何执行上下文里
        let r = router
            .handle(
                "pipeline-executor",
                "resume_pipeline",
                serde_json::json!({"pipeline_id": pid}),
            )
            .await
            .unwrap_or_else(|e| panic!("{source}: 无身份续跑应按目标属主派发，实际 {e}"));
        assert_eq!(r["dispatched"], true, "{source}");
        assert_eq!(
            dispatched.lock().unwrap().as_slice(),
            [(pid.clone(), thread.clone(), owner.to_string(), None)],
            "{source}: 以目标属主身份派发"
        );
    }
}

/// 仅有业务域键（`task.submitted_by`）、无内核属主：resume_pipeline 拒绝派发且零派发。
#[tokio::test]
async fn resume_without_identity_rejects_task_domain_key_only() {
    let store: Arc<dyn StorageBackend> =
        Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
    let (router, dispatched) = router_with_resumer(store.clone());
    seed_suspended_pipeline(
        &router,
        &store,
        "pipe_task_only",
        "thread-task-only",
        "t_private_task_only",
        None,
    )
    .await;
    let mut fields = serde_json::Map::new();
    fields.insert(
        "task.submitted_by".to_string(),
        serde_json::json!("u_task_only"),
    );
    store
        .upsert_state_fields("pipe_task_only", "t_private_task_only", &fields)
        .await
        .unwrap();

    let err = router
        .handle(
            "pipeline-executor",
            "resume_pipeline",
            serde_json::json!({"pipeline_id": "pipe_task_only"}),
        )
        .await
        .expect_err("仅有任务域键、无内核属主必须拒绝");
    let text = err.to_string();
    let why = format!("拒绝文案应指向身份缺失，实际 {text}");
    assert!(text.contains("未携带用户身份"), "{why}");
    assert!(dispatched.lock().unwrap().is_empty(), "拒绝不得派发");
}

/// 后台发起的续跑：run 簿记按管道自身租户查。按调用上下文回落的 default
/// 租户查不到在飞 run，会在旧 run 仍执行时叠出第二轮。
#[tokio::test]
async fn resume_contextless_detects_running_run_under_pipeline_tenant() {
    let store: Arc<dyn StorageBackend> =
        Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
    let (router, dispatched) = router_with_resumer(store.clone());
    let tenant = "t_private_running";
    store
        .record_run_start(
            "pipe_running",
            tenant,
            "run_live",
            "h",
            "2026-12-08T00:00:00+00:00",
        )
        .await
        .unwrap();
    store
        .link_pipeline_session("pipe_running", "thread-running", tenant)
        .await
        .unwrap();

    let r = router
        .handle(
            "pipeline-executor",
            "resume_pipeline",
            serde_json::json!({"pipeline_id": "pipe_running"}),
        )
        .await
        .unwrap_or_else(|e| panic!("在飞 run 的续跑应幂等空转，实际 {e}"));
    assert_eq!(r["dispatched"], false, "在飞 run：幂等空转不重复派发");
    assert_eq!(r["run_id"], "run_live");
    assert!(dispatched.lock().unwrap().is_empty(), "不得叠出第二轮");
}

/// 坐标/属主解析的存储读失败是错误不是"无属主"：显式上抛（文案区分租户读与
/// 属主读），零派发。后台发起（无执行上下文）的调用才走映射行租户读。
#[tokio::test]
async fn resume_contextless_storage_errors_are_reported() {
    use crate::capability_router::pipeline_owner::test_support::{Fault, FaultStore};
    let cases: [(Fault, &str); 3] = [
        (Fault::PipelineTenantRead, "解析管道租户失败"),
        (Fault::OwnerStateRead, "解析管道属主失败"),
        (Fault::SessionRead, "解析管道属主失败"),
    ];
    for (fault, expected) in cases {
        let inner = Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
        let seed: Arc<dyn StorageBackend> = inner.clone();
        let (seed_router, _) = router_with_resumer(seed.clone());
        seed_suspended_pipeline(
            &seed_router,
            &seed,
            "pipe_err",
            "thread-err",
            "t_private_err",
            None,
        )
        .await;
        let store: Arc<dyn StorageBackend> = Arc::new(FaultStore {
            inner: inner.clone(),
            fault,
        });
        let (router, dispatched) = router_with_resumer(store);
        let err = router
            .handle(
                "pipeline-executor",
                "resume_pipeline",
                serde_json::json!({"pipeline_id": "pipe_err"}),
            )
            .await
            .expect_err("存储读失败必须上抛");
        assert!(
            err.to_string().contains(expected),
            "{fault:?}: 错误应指向解析失败面，实际 {err}"
        );
        assert!(
            dispatched.lock().unwrap().is_empty(),
            "{fault:?}: 失败路径不得派发"
        );
    }
}

/// 优先级不倒挂：执行上下文注入身份不被目标属主覆盖。
#[tokio::test]
async fn resume_injected_identity_wins_over_target_owner() {
    let store: Arc<dyn StorageBackend> =
        Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
    let (router, dispatched) = router_with_resumer(store.clone());
    seed_suspended_pipeline(
        &router,
        &store,
        "pipe_prio",
        "thread-prio",
        "t_private_prio",
        Some("u_session_owner"),
    )
    .await;
    let mut scope_ctx = agentos_core::types::TenantContext::new(
        "t_private_prio".to_string(),
        "thread-prio".to_string(),
    );
    scope_ctx.user_id = Some("u_injected".to_string());
    let r = agentos_tenant::scope(
        scope_ctx,
        router.handle(
            "pipeline-executor",
            "resume_pipeline",
            serde_json::json!({"pipeline_id": "pipe_prio"}),
        ),
    )
    .await
    .unwrap();
    assert_eq!(r["dispatched"], true);
    assert_eq!(
        dispatched.lock().unwrap().as_slice(),
        [(
            "pipe_prio".to_string(),
            "thread-prio".to_string(),
            "u_injected".to_string(),
            None
        )],
        "注入身份优先于目标属主"
    );
}
