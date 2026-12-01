// @feature: FP-0.2.一 插件协议 | @ci: rust-test
//! `pipeline-state.update` → 运行中管道外部写信托盘投递（live_writes）。
//!
//! 契约：目标管道有 run 在飞（托盘已开窗）时，一次 update 的落库内容（upsert
//! 键 + 键删）原样投递到托盘；未开窗不缓存；投递按写者租户作用域落槽；
//! 落库失败不投（DB 先行）；无持久化装配时内存落点同样投递。

use super::*;
use agentos_core::traits::StorageBackend;

const WRITER: &str = "task_evaluate_tool";

fn tenant_of(tag: &str) -> String {
    format!("tenant_live_fwd_{tag}_{}", uuid::Uuid::new_v4().simple())
}

fn writer_lookup() -> StateWritesLookupFn {
    Arc::new(|plugin_id: &str| {
        if plugin_id == WRITER {
            vec!["task.*".to_string()]
        } else {
            Vec::new()
        }
    })
}

fn router_with_store(store: Arc<dyn StorageBackend>) -> KernelCapabilityRouter {
    KernelCapabilityRouter::with_metrics(MetricsAggregator::new())
        .with_store(store)
        .with_state_writes_lookup(writer_lookup())
}

async fn update(
    router: &KernelCapabilityRouter,
    tenant: &str,
    params: Value,
) -> Result<Value, McpError> {
    agentos_tenant::scope(
        agentos_core::types::TenantContext::new(tenant, "s"),
        router.handle("pipeline-state", "update", params),
    )
    .await
}

fn live(fields: Value, delete_keys: &[&str]) -> agentos_engine::live_writes::LiveWrite {
    agentos_engine::live_writes::LiveWrite {
        fields: fields.as_object().expect("fields 对象").clone(),
        delete_keys: delete_keys.iter().map(|k| k.to_string()).collect(),
    }
}

/// 目标管道 run 在飞：upsert 键与键删清单原样进托盘（供引擎步边界并入）。
#[tokio::test]
async fn update_for_running_pipeline_is_forwarded_to_live_mailbox() {
    let store: Arc<dyn StorageBackend> =
        Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    let router = router_with_store(store);
    let tenant = tenant_of("fwd");
    let pid = format!("pipe_fwd_{}", uuid::Uuid::new_v4().simple());
    let _window = agentos_engine::live_writes::LiveWriteWindow::open(&tenant, &pid);

    let fields = json!({"task.status": "completed", "task.ended_at": "2026-11-25T00:00:00Z"});
    let res = update(
        &router,
        &tenant,
        json!({
            "_plugin_id": WRITER,
            "pipeline_id": pid,
            "fields": fields,
            "delete_keys": ["task.error"],
        }),
    )
    .await
    .expect("update 应成功");

    assert_eq!(res["status"], "updated");
    assert_eq!(
        agentos_engine::live_writes::drain(&tenant, &pid),
        vec![live(fields, &["task.error"])],
        "落库内容原样投递，键序与值保持"
    );
}

/// 目标管道无 run 在飞：update 照常成功但不进托盘，事后开窗也不补出。
#[tokio::test]
async fn update_without_running_pipeline_is_not_cached() {
    let store: Arc<dyn StorageBackend> =
        Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    let router = router_with_store(store);
    let tenant = tenant_of("idle");
    let pid = format!("pipe_idle_{}", uuid::Uuid::new_v4().simple());

    update(
        &router,
        &tenant,
        json!({"_plugin_id": WRITER, "pipeline_id": pid, "fields": {"task.status": "completed"}}),
    )
    .await
    .expect("无 run 在飞时 update 照常成功");

    let _window = agentos_engine::live_writes::LiveWriteWindow::open(&tenant, &pid);
    assert!(
        agentos_engine::live_writes::drain(&tenant, &pid).is_empty(),
        "未开窗期间的写入不缓存（DB / registry 侧已生效）"
    );
    // 落库照常：后续 run 从 DB 恢复初始 state
    let stored = StorageBackend::load_pipeline_state(
        router
            .store
            .as_deref()
            .expect("router_with_store 已注 store"),
        &pid,
        &tenant,
    )
    .await
    .expect("state 查询成功");
    assert_eq!(stored.get("task.status"), Some(&json!("completed")));
}

/// 投递按写者的租户作用域落槽：甲租户的写入不会进乙租户同 id 管道的托盘。
#[tokio::test]
async fn update_lands_in_the_writer_tenant_slot_only() {
    let store: Arc<dyn StorageBackend> =
        Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    let router = router_with_store(store);
    let tenant_a = tenant_of("ta");
    let tenant_b = tenant_of("tb");
    let pid = format!("pipe_scope_{}", uuid::Uuid::new_v4().simple());
    let _window_b = agentos_engine::live_writes::LiveWriteWindow::open(&tenant_b, &pid);
    let _window_a = agentos_engine::live_writes::LiveWriteWindow::open(&tenant_a, &pid);

    update(
        &router,
        &tenant_a,
        json!({"_plugin_id": WRITER, "pipeline_id": pid, "fields": {"task.status": "failed"}}),
    )
    .await
    .expect("update 应成功");

    assert!(
        agentos_engine::live_writes::drain(&tenant_b, &pid).is_empty(),
        "乙租户托盘不得收到甲租户的写入"
    );
    assert_eq!(
        agentos_engine::live_writes::drain(&tenant_a, &pid),
        vec![live(json!({"task.status": "failed"}), &[])],
        "写入落在写者租户的托盘槽"
    );
}

/// 落库失败不投递（DB 先行）：库只读时 update 整体失败，托盘零内容——
/// 不出现「内存面已见、DB 未落」的分代态。
#[tokio::test]
async fn update_whose_persistence_fails_forwards_nothing() {
    let sqlite = Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    let router = router_with_store(sqlite.clone());
    let tenant = tenant_of("ro");
    let pid = format!("pipe_ro_{}", uuid::Uuid::new_v4().simple());
    let _window = agentos_engine::live_writes::LiveWriteWindow::open(&tenant, &pid);
    sqlite
        .with_conn(|conn| conn.execute_batch("PRAGMA query_only = 1;"))
        .expect("置只读");

    let err = update(
        &router,
        &tenant,
        json!({"_plugin_id": WRITER, "pipeline_id": pid, "fields": {"task.status": "completed"}}),
    )
    .await
    .expect_err("库只读时 update 必须失败");

    assert!(err.to_string().contains("持久化失败"), "{err}");
    assert!(
        agentos_engine::live_writes::drain(&tenant, &pid).is_empty(),
        "落库失败时托盘不得收到写入"
    );
}

/// 键删恒失败、其余照常的真库 + 路由器（目标管道 run 在飞，托盘已取空）。
/// 故障注入 = BEFORE DELETE 触发器 RAISE，只拦键删；upsert 走
/// INSERT … ON CONFLICT DO UPDATE，不触发删除触发器，照常落库。
async fn router_with_failing_deletes(
    tag: &str,
) -> (
    Arc<agentos_engine::SqliteStore>,
    KernelCapabilityRouter,
    String,
    String,
    agentos_engine::live_writes::LiveWriteWindow,
) {
    let sqlite = Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    let router = router_with_store(sqlite.clone());
    let tenant = tenant_of(tag);
    let pid = format!("pipe_{tag}_{}", uuid::Uuid::new_v4().simple());
    let window = agentos_engine::live_writes::LiveWriteWindow::open(&tenant, &pid);
    // 预置待删键（先于故障注入写入），取空托盘。
    update(
        &router,
        &tenant,
        json!({"_plugin_id": WRITER, "pipeline_id": pid, "fields": {"task.error": "boom"}}),
    )
    .await
    .expect("预置写入应成功");
    assert!(!agentos_engine::live_writes::drain(&tenant, &pid).is_empty());
    sqlite
        .with_conn(|conn| {
            conn.execute_batch(
                "CREATE TRIGGER fail_state_delete BEFORE DELETE ON pipeline_state
                 BEGIN SELECT RAISE(ABORT, 'injected delete failure'); END;",
            )
        })
        .expect("装故障触发器");
    (sqlite, router, tenant, pid, window)
}

/// 「upsert 成功而键删失败」：已落库的 upsert 照样投递托盘（DB 先行——落库
/// 成功的写入对运行中管道可见），未落库的键删不投；调用方照常收到错误。
#[tokio::test]
async fn update_whose_delete_fails_still_forwards_the_persisted_upsert() {
    let (sqlite, router, tenant, pid, _window) = router_with_failing_deletes("delfail").await;

    let err = update(
        &router,
        &tenant,
        json!({
            "_plugin_id": WRITER,
            "pipeline_id": pid,
            "fields": {"task.status": "completed"},
            "delete_keys": ["task.error"],
        }),
    )
    .await
    .expect_err("键删失败时 update 必须报错");

    assert!(err.to_string().contains("删除持久化失败"), "{err}");
    assert_eq!(
        agentos_engine::live_writes::drain(&tenant, &pid),
        vec![live(json!({"task.status": "completed"}), &[])],
        "已落库的 upsert 投递托盘，未落库的键删不投"
    );
    let stored = StorageBackend::load_pipeline_state(sqlite.as_ref(), &pid, &tenant)
        .await
        .expect("state 查询成功");
    assert_eq!(
        stored.get("task.status"),
        Some(&json!("completed")),
        "upsert 已落库"
    );
    assert_eq!(stored.get("task.error"), Some(&json!("boom")), "键删未生效");
}

/// 区分度对照：纯键删调用（无 upsert）失败时托盘零内容——没有已落库的写入可投。
#[tokio::test]
async fn update_whose_pure_delete_fails_forwards_nothing() {
    let (_sqlite, router, tenant, pid, _window) = router_with_failing_deletes("delpure").await;

    let err = update(
        &router,
        &tenant,
        json!({"_plugin_id": WRITER, "pipeline_id": pid, "delete_keys": ["task.error"]}),
    )
    .await
    .expect_err("键删失败时 update 必须报错");

    assert!(err.to_string().contains("删除持久化失败"), "{err}");
    assert!(
        agentos_engine::live_writes::drain(&tenant, &pid).is_empty(),
        "纯键删失败：无已落库写入，托盘零内容"
    );
}

/// 无持久化装配（store 缺席，内存即唯一落点）：投递同样生效。
#[tokio::test]
async fn update_without_store_still_forwards_to_live_mailbox() {
    let router = KernelCapabilityRouter::with_metrics(MetricsAggregator::new())
        .with_state_writes_lookup(writer_lookup());
    let tenant = tenant_of("nostore");
    let pid = format!("pipe_nostore_{}", uuid::Uuid::new_v4().simple());
    let _window = agentos_engine::live_writes::LiveWriteWindow::open(&tenant, &pid);

    update(
        &router,
        &tenant,
        json!({
            "_plugin_id": WRITER,
            "pipeline_id": pid,
            "fields": {"task.status": "stopped"},
            "delete_keys": ["task.error"],
        }),
    )
    .await
    .expect("update 应成功");

    assert_eq!(
        agentos_engine::live_writes::drain(&tenant, &pid),
        vec![live(json!({"task.status": "stopped"}), &["task.error"])],
    );
}
