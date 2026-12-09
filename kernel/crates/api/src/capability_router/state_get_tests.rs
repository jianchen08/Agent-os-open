// @feature: FP-0.2.一 插件协议 | @ci: rust-test
//! `pipeline-state.get`：按管道 id 取多行、按键取列的点查读面。
//!
//! 契约：出口与租户口径和 `list` 同源（同一个 `summarize_state`、调用上下文租户、
//! 查询带租户键）；registry 命中走内存、未命中才落库；两处皆无不出行不报错；
//! 存储读取次数 ∝ 请求的 id 数，与库内冷管道数无关。

use super::*;
use agentos_core::traits::StorageBackend;
use std::sync::atomic::{AtomicUsize, Ordering};

fn tenant_of(tag: &str) -> String {
    format!("tenant_state_get_{tag}_{}", uuid::Uuid::new_v4().simple())
}

/// 与生产同形的出口声明：任务域通配 + 血缘 / 会话坐标精确键。
fn export_lookup() -> ExportFieldsLookupFn {
    Arc::new(|| {
        let declared = [
            "task.status",
            "task.ws_meta",
            "lineage.parent_pipeline_id",
            "ws_meta",
        ]
        .map(String::from);
        ExportFields::from_declarations(&declared)
    })
}

fn router_with(store: Option<Arc<dyn StorageBackend>>) -> KernelCapabilityRouter {
    let router = KernelCapabilityRouter::with_metrics(MetricsAggregator::new())
        .with_export_fields_lookup(export_lookup());
    match store {
        Some(store) => router.with_store(store),
        None => router,
    }
}

async fn get(
    router: &KernelCapabilityRouter,
    tenant: &str,
    params: Value,
) -> Result<Value, McpError> {
    agentos_tenant::scope(
        agentos_core::types::TenantContext::new(tenant, "s"),
        router.handle("pipeline-state", "get", params),
    )
    .await
}

fn register(tenant: &str, pid: &str, state: Value) {
    agentos_session::pipeline_state_registry::global_registry().get_or_init(
        tenant,
        pid,
        "thread_get",
        "agentos",
        state,
    );
}

fn unregister(tenant: &str, pids: &[&str]) {
    let registry = agentos_session::pipeline_state_registry::global_registry();
    for pid in pids {
        registry.remove(tenant, pid);
    }
}

fn request(pids: &[&str]) -> Value {
    json!({"pipeline_ids": pids, "keys": ["task.status", "task.ws_meta", "lineage.parent_pipeline_id"]})
}

/// 在册管道走内存：无持久化装配（store 缺席）也照常出行——证明内存优先；
/// 按请求序出行、只带请求键（出口外与未请求的键都不进）、来源标 memory。
#[tokio::test]
async fn get_serves_registered_pipelines_from_memory_in_request_order() {
    let tenant = tenant_of("mem");
    let (p1, p2) = (
        format!("pipe_get_p1_{}", uuid::Uuid::new_v4().simple()),
        format!("pipe_get_p2_{}", uuid::Uuid::new_v4().simple()),
    );
    register(
        &tenant,
        &p1,
        json!({
            "pipeline_id": p1,
            "task.status": "running",
            "task.ws_meta": {"path": "/ws/p1"},
            "lineage.parent_pipeline_id": "root-1",
            "messages": [{"role": "user"}],
            "unrelated_secret": "must-not-leak",
        }),
    );
    register(
        &tenant,
        &p2,
        json!({"pipeline_id": p2, "task.status": "completed"}),
    );
    let router = router_with(None);

    let forward = get(&router, &tenant, request(&[&p1, &p2]))
        .await
        .expect("get 应成功");
    let reversed = get(&router, &tenant, request(&[&p2, &p1]))
        .await
        .expect("get 应成功");
    unregister(&tenant, &[&p1, &p2]);

    let p1_row = json!({
        "pipeline_id": p1,
        "source": "memory",
        "task.status": "running",
        "task.ws_meta": {"path": "/ws/p1"},
        "lineage.parent_pipeline_id": "root-1",
    });
    let p2_row = json!({"pipeline_id": p2, "source": "memory", "task.status": "completed"});
    assert_eq!(forward, json!([p1_row, p2_row]), "按请求序出行，只带请求键");
    assert_eq!(reversed, json!([p2_row, p1_row]), "请求序反过来行序跟着反");
}

/// 出口外的键如实缺席、不报错——与 list 同一个裁剪（内核基线键可取、
/// 插件未声明的键取不到）。
#[tokio::test]
async fn get_leaves_keys_outside_the_state_export_absent_without_error() {
    let tenant = tenant_of("export");
    let pid = format!("pipe_get_x_{}", uuid::Uuid::new_v4().simple());
    register(
        &tenant,
        &pid,
        json!({"pipeline_id": pid, "run_status": "running", "unrelated_secret": "leak"}),
    );
    let router = router_with(None);

    let rows = get(
        &router,
        &tenant,
        json!({"pipeline_ids": [pid], "keys": ["run_status", "unrelated_secret"]}),
    )
    .await
    .expect("出口外的键不报错");
    unregister(&tenant, &[&pid]);

    assert_eq!(
        rows,
        json!([{"pipeline_id": pid, "source": "memory", "run_status": "running"}]),
        "基线键照出，出口外的键缺席"
    );
}

/// 冷管道（registry 未命中）才落库：行来自 pipeline_state 表行（查询面不读
/// checkpoint，2026-12-04 口径），来源标 table。
#[tokio::test]
async fn get_reads_the_table_for_cold_pipelines() {
    let sqlite = Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    let store: Arc<dyn StorageBackend> = sqlite.clone();
    let tenant = tenant_of("cold");
    let pid = format!("pipe_get_c_{}", uuid::Uuid::new_v4().simple());
    store
        .upsert_state_fields(
            &pid,
            &tenant,
            json!({
                "task.status": "completed",
                "task.ws_meta": {"path": "/ws/cold"},
                "persisted_but_not_requested": "x",
                "unrelated_secret": "leak",
            })
            .as_object()
            .expect("对象"),
        )
        .await
        .expect("落库");
    let router = router_with(Some(store));

    let rows = get(&router, &tenant, request(&[&pid]))
        .await
        .expect("get 应成功");

    assert_eq!(
        rows,
        json!([{
            "pipeline_id": pid,
            "source": "table",
            "task.status": "completed",
            "task.ws_meta": {"path": "/ws/cold"},
        }]),
        "冷管道出表行：只带请求键，未请求与出口外的键不进"
    );
}

/// 内存行缺的请求键从表补齐（与 list 的「DB 任务域镜像补齐」同语义）；
/// 表里也没有的键如实缺席。两组区分度输入：表有该键 / 表无该键。
#[tokio::test]
async fn get_backfills_keys_missing_from_the_registered_row_from_the_table() {
    let sqlite = Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    let store: Arc<dyn StorageBackend> = sqlite.clone();
    let tenant = tenant_of("backfill");
    let (with_table, without_table) = (
        format!("pipe_get_b1_{}", uuid::Uuid::new_v4().simple()),
        format!("pipe_get_b2_{}", uuid::Uuid::new_v4().simple()),
    );
    for pid in [&with_table, &without_table] {
        register(
            &tenant,
            pid,
            json!({"pipeline_id": pid, "task.status": "running"}),
        );
    }
    store
        .upsert_state_fields(
            &with_table,
            &tenant,
            json!({"task.ws_meta": {"path": "/ws/b"}})
                .as_object()
                .expect("对象"),
        )
        .await
        .expect("落库");
    let router = router_with(Some(store.clone()));

    let rows = get(&router, &tenant, request(&[&with_table, &without_table]))
        .await
        .expect("get 应成功");
    unregister(&tenant, &[&with_table, &without_table]);

    assert_eq!(
        rows,
        json!([
            {
                "pipeline_id": with_table,
                "source": "memory",
                "task.status": "running",
                "task.ws_meta": {"path": "/ws/b"},
            },
            {"pipeline_id": without_table, "source": "memory", "task.status": "running"},
        ]),
        "缺的键从表补齐，表里也没有的键如实缺席"
    );
}

/// 他租户的 id 与不存在的 id 同样结果：都不出行、不报错（查询带租户键，
/// 他租户的数据不暴露）。
#[tokio::test]
async fn get_returns_nothing_for_foreign_tenant_and_unknown_ids_alike() {
    let sqlite = Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    let store: Arc<dyn StorageBackend> = sqlite.clone();
    let (tenant, other) = (tenant_of("mine"), tenant_of("other"));
    let (foreign_registered, foreign_cold, unknown) = (
        format!("pipe_get_f1_{}", uuid::Uuid::new_v4().simple()),
        format!("pipe_get_f2_{}", uuid::Uuid::new_v4().simple()),
        format!("pipe_get_f3_{}", uuid::Uuid::new_v4().simple()),
    );
    register(
        &other,
        &foreign_registered,
        json!({"pipeline_id": foreign_registered.clone(), "task.status": "running"}),
    );
    store
        .upsert_state_fields(
            &foreign_cold,
            &other,
            json!({"task.status": "completed"})
                .as_object()
                .expect("对象"),
        )
        .await
        .expect("落库");
    let router = router_with(Some(store));

    let rows = get(
        &router,
        &tenant,
        request(&[&foreign_registered, &foreign_cold, &unknown]),
    )
    .await
    .expect("他租户 id 与未知 id 不报错");
    unregister(&other, &[&foreign_registered]);

    assert_eq!(rows, json!([]), "三类 id 一律不出行");
}

/// 请求形态校验（类型不符显式拒绝，不静默降级）：缺字段 / 空数组 / 空串元素 /
/// 越上限。两组区分度输入：越界被拒、恰好上限放行。
#[tokio::test]
async fn get_validates_the_request_shape() {
    let tenant = tenant_of("shape");
    let router = router_with(None);

    for (params, fragment) in [
        (
            json!({"keys": ["task.status"]}),
            "需要 pipeline_ids 非空数组或 pipeline_id 非空字符串",
        ),
        (
            json!({"pipeline_ids": [pid_tag()], "pipeline_id": pid_tag(), "keys": ["task.status"]}),
            "二选一，不同时给",
        ),
        (
            json!({"pipeline_id": "", "keys": ["task.status"]}),
            "pipeline_id 必须是非空字符串",
        ),
        (
            json!({"pipeline_id": 7, "keys": ["task.status"]}),
            "pipeline_id 必须是非空字符串",
        ),
        (
            json!({"pipeline_ids": [pid_tag()], "keys": []}),
            "需要 keys 非空数组",
        ),
        (
            json!({"pipeline_ids": [pid_tag(), ""], "keys": ["task.status"]}),
            "pipeline_ids 元素必须是非空字符串",
        ),
        (
            json!({"pipeline_ids": [pid_tag()], "keys": ["task.status", 7]}),
            "keys 元素必须是非空字符串",
        ),
        (
            json!({"pipeline_ids": [pid_tag()], "keys": ["task.status", ""]}),
            "keys 元素必须是非空字符串",
        ),
        (
            json!({"pipeline_ids": too_many(KernelCapabilityRouter::STATE_GET_MAX_IDS + 1), "keys": ["task.status"]}),
            "pipeline_ids 超过上限",
        ),
        (
            json!({"pipeline_ids": [pid_tag()], "keys": too_many(KernelCapabilityRouter::STATE_GET_MAX_KEYS + 1)}),
            "keys 超过上限",
        ),
    ] {
        let err = get(&router, &tenant, params)
            .await
            .expect_err("畸形请求必须被拒");
        assert!(err.to_string().contains(fragment), "{err}");
    }

    let at_limit = json!({"pipeline_ids": too_many(KernelCapabilityRouter::STATE_GET_MAX_IDS), "keys": too_many(KernelCapabilityRouter::STATE_GET_MAX_KEYS)});
    assert_eq!(
        get(&router, &tenant, at_limit).await.expect("恰好上限放行"),
        json!([])
    );
}

/// 单 id 简写形：`pipeline_id`（单行点查的调用方用）与数组形同语义——内存行
/// 出行、行体一致。
#[tokio::test]
async fn get_accepts_the_singular_pipeline_id_form() {
    let tenant = tenant_of("single");
    let pid = format!("pipe_get_s_{}", uuid::Uuid::new_v4().simple());
    register(
        &tenant,
        &pid,
        json!({"pipeline_id": pid, "task.status": "running", "task.ws_meta": {"path": "/ws/s"}}),
    );
    let router = router_with(None);

    let rows = get(
        &router,
        &tenant,
        json!({"pipeline_id": pid, "keys": ["task.status", "task.ws_meta"]}),
    )
    .await
    .expect("单 id 形应成功");
    unregister(&tenant, &[&pid]);

    assert_eq!(
        rows,
        json!([{
            "pipeline_id": pid,
            "source": "memory",
            "task.status": "running",
            "task.ws_meta": {"path": "/ws/s"},
        }]),
        "单 id 形出行与数组形同语义"
    );
}

fn pid_tag() -> String {
    format!("pipe_get_tag_{}", uuid::Uuid::new_v4().simple())
}

fn too_many(n: usize) -> Vec<String> {
    (0..n).map(|i| format!("k{i}")).collect()
}

/// 计数型探针存储：转发冷读触点（checkpoint 计数应恒 0——查询面不读；表行计数
/// 为点查成本真值），其余方法以 unreachable! 桩实现——点查若触及其它存储面会
/// 在此炸出。
struct ReadCountingStore {
    inner: Arc<agentos_engine::SqliteStore>,
    checkpoint_reads: AtomicUsize,
    state_reads: AtomicUsize,
}

#[async_trait::async_trait]
impl StorageBackend for ReadCountingStore {
    async fn load_checkpoint_before_seq(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        seq_exclusive: i64,
    ) -> Result<Option<(i64, serde_json::Value)>, agentos_core::types::StorageError> {
        self.checkpoint_reads.fetch_add(1, Ordering::SeqCst);
        StorageBackend::load_checkpoint_before_seq(
            self.inner.as_ref(),
            pipeline_id,
            tenant_id,
            seq_exclusive,
        )
        .await
    }
    async fn load_pipeline_state(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
    ) -> Result<
        std::collections::HashMap<String, serde_json::Value>,
        agentos_core::types::StorageError,
    > {
        self.state_reads.fetch_add(1, Ordering::SeqCst);
        StorageBackend::load_pipeline_state(self.inner.as_ref(), pipeline_id, tenant_id).await
    }
    async fn upsert_state_fields(
        &self,
        _pipeline_id: &str,
        _tenant_id: &str,
        _fields: &serde_json::Map<String, serde_json::Value>,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 不写存储")
    }
    async fn get_run(
        &self,
        _run_id: &str,
    ) -> Result<agentos_core::types::RunRecord, agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn get_messages_by_pipeline(
        &self,
        _pipeline_id: &str,
        _opts: agentos_core::traits::MessageQueryOpts,
    ) -> Result<Vec<agentos_core::types::MessageRecord>, agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn get_blob(&self, _blob_id: &str) -> Result<Vec<u8>, agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn append_trace(
        &self,
        _entry: agentos_core::types::TraceEntry,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn store_blob(
        &self,
        _data: &[u8],
        _mime_type: &str,
    ) -> Result<String, agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn create_session(
        &self,
        _session: &agentos_core::types::SessionRecord,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn get_session(
        &self,
        _thread_id: &str,
    ) -> Result<Option<agentos_core::types::SessionRecord>, agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn list_sessions(
        &self,
        _filter: agentos_core::traits::SessionListFilter,
    ) -> Result<Vec<agentos_core::types::SessionRecord>, agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn update_session(
        &self,
        _session: &agentos_core::types::SessionRecord,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn delete_session(
        &self,
        _thread_id: &str,
    ) -> Result<Vec<String>, agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn link_pipeline_session(
        &self,
        _pipeline_id: &str,
        _thread_id: &str,
        _tenant_id: &str,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn list_pipeline_ids_by_thread(
        &self,
        _thread_id: &str,
        _tenant_id: &str,
    ) -> Result<Vec<String>, agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn get_step_traces_by_thread(
        &self,
        _thread_id: &str,
        _tenant_id: &str,
    ) -> Result<Vec<agentos_core::types::TraceEntry>, agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn get_step_traces_by_pipeline(
        &self,
        _pipeline_id: &str,
        _tenant_id: &str,
    ) -> Result<Vec<agentos_core::types::TraceEntry>, agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn create_user(
        &self,
        _user: &agentos_core::types::UserRecord,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn get_user_by_id(
        &self,
        _user_id: &str,
    ) -> Result<Option<agentos_core::types::UserRecord>, agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn get_user_by_username(
        &self,
        _username: &str,
    ) -> Result<Option<agentos_core::types::UserRecord>, agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn list_users(
        &self,
    ) -> Result<Vec<agentos_core::types::UserRecord>, agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn update_last_login(
        &self,
        _user_id: &str,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn update_user_password(
        &self,
        _user_id: &str,
        _password_hash: &str,
        _must_change_password: bool,
    ) -> Result<bool, agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
    async fn delete_user(&self, _user_id: &str) -> Result<bool, agentos_core::types::StorageError> {
        unreachable!("pipeline-state.get 只读 pipeline_state 表（查询面不读 checkpoint）")
    }
}

/// 成本与库内管道总数无关：库里有 N 条冷管道时，取两个 id 的存储读取次数不随 N
/// 变化，且钉住从实现推出的绝对上界——内存行缺键 ≤ 1 次表读 / id，冷管道恰好
/// 1 次表读 / id（2026-12-04 口径：查询面不读 checkpoint），内存行键齐 0 次。
#[tokio::test]
async fn get_storage_reads_do_not_scale_with_the_number_of_cold_pipelines() {
    // 从实现推出的读取上界：冷管道每个恰好 READS_PER_COLD_ID 次表读（checkpoint
    // 不读，计数恒 0）；内存行缺请求键至多 1 次表读（PARTIAL_MEMORY_ROWS 条这样
    // 的行）；键齐的内存行 0 次。
    const COLD_IDS: usize = 2;
    const READS_PER_COLD_ID: usize = 1;
    const PARTIAL_MEMORY_ROWS: usize = 1;
    for cold_population in [3usize, 40] {
        let sqlite = Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
        let tenant = tenant_of("cost");
        for i in 0..cold_population {
            StorageBackend::upsert_state_fields(
                sqlite.as_ref(),
                &format!("pipe_get_cold_{i}"),
                &tenant,
                json!({"task.status": "completed"})
                    .as_object()
                    .expect("对象"),
            )
            .await
            .expect("落库");
        }
        let probe = Arc::new(ReadCountingStore {
            inner: sqlite.clone(),
            checkpoint_reads: AtomicUsize::new(0),
            state_reads: AtomicUsize::new(0),
        });
        let (cold_a, cold_b) = ("pipe_get_cold_0", "pipe_get_cold_1");
        let complete = format!("pipe_get_mem_c_{}", uuid::Uuid::new_v4().simple());
        let partial = format!("pipe_get_mem_p_{}", uuid::Uuid::new_v4().simple());
        register(
            &tenant,
            &complete,
            json!({
                "pipeline_id": complete.clone(),
                "task.status": "running",
                "task.ws_meta": {"path": "/ws/c"},
                "lineage.parent_pipeline_id": "root",
            }),
        );
        register(
            &tenant,
            &partial,
            json!({"pipeline_id": partial.clone(), "task.status": "running"}),
        );
        let router = router_with(Some(probe.clone()));

        let rows = get(
            &router,
            &tenant,
            request(&[cold_a, cold_b, &complete, &partial]),
        )
        .await
        .expect("get 应成功");
        unregister(&tenant, &[&complete, &partial]);

        assert_eq!(rows.as_array().expect("数组").len(), 4, "四条管道四行");
        let checkpoint_reads = probe.checkpoint_reads.load(Ordering::SeqCst);
        let state_reads = probe.state_reads.load(Ordering::SeqCst);
        assert_eq!(
            checkpoint_reads, 0,
            "查询面不读 checkpoint（2026-12-04 口径，库内 {cold_population} 条冷管道也零读取）"
        );
        assert_eq!(
            state_reads,
            COLD_IDS + PARTIAL_MEMORY_ROWS,
            "库内 {cold_population} 条冷管道：冷管道各一次表读 + 缺键内存行一次补齐"
        );
        let total = checkpoint_reads + state_reads;
        assert!(
            total <= COLD_IDS * READS_PER_COLD_ID + PARTIAL_MEMORY_ROWS,
            "存储读取总数 {total} 不得越过实现推出的上界（与库内冷管道数无关）"
        );
    }
}

/// 耗时度量与 list 同款：每次调用记一个直方图样本（指标名独立）。
#[tokio::test]
async fn get_records_one_histogram_sample_per_call() {
    let agg = MetricsAggregator::new();
    let router = KernelCapabilityRouter::with_metrics(agg.clone())
        .with_export_fields_lookup(export_lookup());
    let tenant = tenant_of("metric");

    for _ in 0..2 {
        get(&router, &tenant, request(&[&pid_tag()]))
            .await
            .expect("get 应成功");
    }

    let views = agg.query(
        Some("kernel"),
        Some(KernelCapabilityRouter::GET_DURATION_METRIC),
        None,
        &Labels::new(),
    );
    assert_eq!(
        views
            .first()
            .and_then(|view| view.histogram.as_ref())
            .map(|h| h.count),
        Some(2),
        "两次调用两个样本"
    );
    let list_views = agg.query(
        Some("kernel"),
        Some(KernelCapabilityRouter::LIST_DURATION_METRIC),
        None,
        &Labels::new(),
    );
    assert!(
        list_views
            .first()
            .and_then(|view| view.histogram.as_ref())
            .map(|h| h.count)
            .unwrap_or(0)
            == 0,
        "get 不记到 list 的指标上"
    );
}
