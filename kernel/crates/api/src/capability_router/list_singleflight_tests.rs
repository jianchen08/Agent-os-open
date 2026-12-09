// @feature: FP-0.2.一 插件协议 | @ci: rust-test
//! pipeline-state.list / get 查询面：单飞合并 + checkpoint 解耦 + 性能回归。
//!
//! 契约（2026-12-04 装机聚合雪崩修复，口径 = 查询面不读 checkpoint）：
//! - 同租户并发 list 合并为一次聚合（单飞），其余调用共享结果（缓存命中/合并计数）；
//! - 查询面（list / get）冷行一律仅 pipeline_state 表行组装——checkpoint 读计数
//!   恒为 0，列表聚合耗时与 checkpoint 表体量完全解耦；
//! - 聚合性能回归：≥300 冷管道 + 每管道 50KB 级 checkpoint 行（另有 2MB 级单行），
//!   单次 list 聚合 <2s（release 本地实测 ~40ms 量级，见性能测试注释）。

use super::*;
use agentos_core::traits::StorageBackend;
use std::sync::atomic::{AtomicUsize, Ordering};

fn tenant_of(tag: &str) -> String {
    format!("tenant_sfl_{tag}_{}", uuid::Uuid::new_v4().simple())
}

/// 计数型探针存储：查询面只应有表行读 + 冷枚举；checkpoint 读（全量 / 列裁剪）
/// 一旦发生即计数——解耦断言据此判红绿。其余方法以 unreachable! 桩实现。
struct CheckpointCountingStore {
    inner: Arc<agentos_engine::SqliteStore>,
    checkpoint_reads: AtomicUsize,
    state_key_reads: AtomicUsize,
    cold_enums: AtomicUsize,
}

impl CheckpointCountingStore {
    fn new(inner: Arc<agentos_engine::SqliteStore>) -> Arc<Self> {
        Arc::new(Self {
            inner,
            checkpoint_reads: AtomicUsize::new(0),
            state_key_reads: AtomicUsize::new(0),
            cold_enums: AtomicUsize::new(0),
        })
    }
}

#[async_trait::async_trait]
impl StorageBackend for CheckpointCountingStore {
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
    async fn load_pipeline_state_keys(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        keys: &[String],
    ) -> Result<
        std::collections::HashMap<String, serde_json::Value>,
        agentos_core::types::StorageError,
    > {
        self.state_key_reads.fetch_add(1, Ordering::SeqCst);
        StorageBackend::load_pipeline_state_keys(self.inner.as_ref(), pipeline_id, tenant_id, keys)
            .await
    }
    async fn list_state_pipeline_ids(
        &self,
        tenant_id: &str,
    ) -> Result<Vec<(String, String)>, agentos_core::types::StorageError> {
        self.cold_enums.fetch_add(1, Ordering::SeqCst);
        StorageBackend::list_state_pipeline_ids(self.inner.as_ref(), tenant_id).await
    }
    async fn upsert_state_fields(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        fields: &serde_json::Map<String, serde_json::Value>,
    ) -> Result<(), agentos_core::types::StorageError> {
        StorageBackend::upsert_state_fields(self.inner.as_ref(), pipeline_id, tenant_id, fields)
            .await
    }
    async fn save_checkpoint(
        &self,
        pipeline_id: &str,
        tenant_id: &str,
        step_no: i64,
    ) -> Result<(), agentos_core::types::StorageError> {
        StorageBackend::save_checkpoint(self.inner.as_ref(), pipeline_id, tenant_id, step_no).await
    }
    // 以下为查询面不应触达的存储面：unreachable! 桩（一旦触发即测试炸出）。
    async fn get_run(
        &self,
        _run_id: &str,
    ) -> Result<agentos_core::types::RunRecord, agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn get_messages_by_pipeline(
        &self,
        _pipeline_id: &str,
        _opts: agentos_core::traits::MessageQueryOpts,
    ) -> Result<Vec<agentos_core::types::MessageRecord>, agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn get_blob(&self, _blob_id: &str) -> Result<Vec<u8>, agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn append_trace(
        &self,
        _entry: agentos_core::types::TraceEntry,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn store_blob(
        &self,
        _data: &[u8],
        _mime_type: &str,
    ) -> Result<String, agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn create_session(
        &self,
        _session: &agentos_core::types::SessionRecord,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn get_session(
        &self,
        _thread_id: &str,
    ) -> Result<Option<agentos_core::types::SessionRecord>, agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn list_sessions(
        &self,
        _filter: agentos_core::traits::SessionListFilter,
    ) -> Result<Vec<agentos_core::types::SessionRecord>, agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn update_session(
        &self,
        _session: &agentos_core::types::SessionRecord,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn delete_session(
        &self,
        _thread_id: &str,
    ) -> Result<Vec<String>, agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn link_pipeline_session(
        &self,
        _pipeline_id: &str,
        _thread_id: &str,
        _tenant_id: &str,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn list_pipeline_ids_by_thread(
        &self,
        _thread_id: &str,
        _tenant_id: &str,
    ) -> Result<Vec<String>, agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn get_step_traces_by_thread(
        &self,
        _thread_id: &str,
        _tenant_id: &str,
    ) -> Result<Vec<agentos_core::types::TraceEntry>, agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn get_step_traces_by_pipeline(
        &self,
        _pipeline_id: &str,
        _tenant_id: &str,
    ) -> Result<Vec<agentos_core::types::TraceEntry>, agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn create_user(
        &self,
        _user: &agentos_core::types::UserRecord,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn get_user_by_id(
        &self,
        _user_id: &str,
    ) -> Result<Option<agentos_core::types::UserRecord>, agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn get_user_by_username(
        &self,
        _username: &str,
    ) -> Result<Option<agentos_core::types::UserRecord>, agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn list_users(
        &self,
    ) -> Result<Vec<agentos_core::types::UserRecord>, agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn update_last_login(
        &self,
        _user_id: &str,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn update_user_password(
        &self,
        _user_id: &str,
        _password_hash: &str,
        _must_change_password: bool,
    ) -> Result<bool, agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
    async fn delete_user(&self, _user_id: &str) -> Result<bool, agentos_core::types::StorageError> {
        unreachable!("本卡查询面只读表行与冷枚举")
    }
}

// fixture / 断言辅助 ──────────────────────────────────────────────────

/// 与生产同形的出口声明：任务域通配 + 血缘/簿记精确键。
fn export_lookup() -> ExportFieldsLookupFn {
    Arc::new(|| {
        let declared = [
            "task.status",
            "task.goal",
            "task.ended_at",
            "task.ws_meta",
            "lineage.parent_pipeline_id",
            "run_ended_at",
            "agent.id",
        ]
        .map(String::from);
        crate::capability_router::ExportFields::from_declarations(&declared)
    })
}

fn counter_value(agg: &MetricsAggregator, metric: &str) -> u64 {
    let views = agg.query(Some("kernel"), Some(metric), None, &Labels::new());
    views
        .first()
        .and_then(|v| v.latest)
        .map(|f| f as u64)
        .unwrap_or(0)
}

fn list_histogram_count(agg: &MetricsAggregator) -> u64 {
    let views = agg.query(
        Some("kernel"),
        Some(KernelCapabilityRouter::LIST_DURATION_METRIC),
        None,
        &Labels::new(),
    );
    views
        .first()
        .and_then(|view| view.histogram.as_ref())
        .map(|histogram| histogram.count)
        .unwrap_or(0)
}

/// 装冷管道表行（含大 checkpoint 作为「不可被查询面触碰」的对照物）。
async fn seed_cold_pipeline(
    store: &CheckpointCountingStore,
    tenant: &str,
    pid: &str,
    run_status: &str,
    ckpt_pad_bytes: usize,
) {
    store
        .upsert_state_fields(
            pid,
            tenant,
            &json!({
                "run_status": run_status,
                "task.status": if run_status == "running" { "running" } else { run_status },
                "task.goal": format!("goal of {pid}"),
                "task.ws_meta": {"path": format!("/ws/{pid}")},
                "lineage.parent_pipeline_id": "root-1",
            })
            .as_object()
            .expect("对象")
            .clone(),
        )
        .await
        .expect("表行落库");
    // 大 checkpoint 对照物：pad 值超阈值走 blob 索引（表行小、blob 大），快照
    // （表行同源）落 pipeline_checkpoints 后仍是大 JSON 行——查询面解耦后不应
    // 被读（读一次即计数暴露）。新写面下快照 = 表行视图（ADR
    // 2026-12-04-state-single-truth-checkpoint-demote），不再携带
    // checkpoint-only 键（current_phase 等在表行无写面即无处可漂）。
    store
        .upsert_state_fields(
            pid,
            tenant,
            &json!({ "pad": "x".repeat(ckpt_pad_bytes) })
                .as_object()
                .expect("对象")
                .clone(),
        )
        .await
        .expect("pad 表行落库");
    store
        .save_checkpoint(pid, tenant, 3)
        .await
        .expect("checkpoint 落库");
}

async fn list_scoped(router: &KernelCapabilityRouter, tenant: &str) -> Result<Value, McpError> {
    agentos_tenant::scope(
        agentos_core::types::TenantContext::new(tenant, "th_sfl"),
        router.handle("pipeline-state", "list", json!({})),
    )
    .await
}

// 单飞合并 ──────────────────────────────────────────────────────────

/// N≥20 并发同租户 list：聚合只发生一次（冷枚举计数=1），其余调用共享结果；
/// checkpoint 读恒 0。耗时直方图只记 leader 一个样本，合并计数 = N-1。
#[tokio::test]
async fn concurrent_lists_single_flight_and_skip_checkpoint() {
    let tenant = tenant_of("flight");
    let sqlite = Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    let store = CheckpointCountingStore::new(sqlite);
    let pids: Vec<String> = (0..3)
        .map(|i| format!("pipe_sfl_{i}_{}", uuid::Uuid::new_v4().simple()))
        .collect();
    for pid in &pids {
        seed_cold_pipeline(&store, &tenant, pid, "completed", 8_000).await;
    }

    let agg = MetricsAggregator::new();
    let router = Arc::new(
        KernelCapabilityRouter::with_metrics(agg.clone())
            .with_store(store.clone() as Arc<dyn StorageBackend>)
            .with_export_fields_lookup(export_lookup()),
    );

    const N: usize = 20;
    let barrier = Arc::new(tokio::sync::Barrier::new(N));
    let mut handles = Vec::new();
    for _ in 0..N {
        let router = Arc::clone(&router);
        let barrier = Arc::clone(&barrier);
        let tenant = tenant.clone();
        handles.push(tokio::spawn(async move {
            barrier.wait().await;
            list_scoped(&router, &tenant).await.expect("list 应成功")
        }));
    }
    let results = futures_util::future::join_all(handles).await;
    for r in &results {
        r.as_ref().expect("list 不 panic");
    }
    let first = results[0].as_ref().unwrap();
    assert!(
        results.iter().all(|r| r.as_ref().unwrap() == first),
        "共享同一份聚合结果"
    );

    assert_eq!(
        store.cold_enums.load(Ordering::SeqCst),
        1,
        "N 并发同租户 list 单飞为一次聚合"
    );
    assert_eq!(
        store.checkpoint_reads.load(Ordering::SeqCst),
        0,
        "查询面不读 checkpoint（fixture 每管道带大 checkpoint 也不许碰）"
    );
    assert_eq!(
        store.state_key_reads.load(Ordering::SeqCst),
        pids.len(),
        "表行读 = 每冷管道一次键集点查"
    );
    let merged = counter_value(&agg, KernelCapabilityRouter::LIST_SINGLEFLIGHT_METRIC);
    let hits = counter_value(&agg, KernelCapabilityRouter::LIST_CACHE_HIT_METRIC);
    assert_eq!(
        merged + hits,
        (N - 1) as u64,
        "其余调用共享结果（合并或命中）"
    );
    assert_eq!(
        list_histogram_count(&agg),
        1,
        "耗时直方图只记 leader 一次真实聚合"
    );
}

/// 缓存键按租户隔离：异租户调用不共享条目（独立聚合），异租户管道不泄漏。
/// TTL 过期重算的时序推演在 pipeline_list_cache 模块测试（fake clock）。
#[tokio::test]
async fn cache_is_scoped_per_tenant() {
    let tenant = tenant_of("scope");
    let other = tenant_of("other");
    let sqlite = Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    let store = CheckpointCountingStore::new(sqlite);
    let pid = format!("pipe_scope_{}", uuid::Uuid::new_v4().simple());
    seed_cold_pipeline(&store, &tenant, &pid, "completed", 8_000).await;

    let router = KernelCapabilityRouter::with_metrics(MetricsAggregator::new())
        .with_store(store.clone() as Arc<dyn StorageBackend>)
        .with_export_fields_lookup(export_lookup());

    let _ = list_scoped(&router, &tenant).await.expect("本租户 list");
    // 异租户不共享缓存条目：独立聚合，且看不到本租户管道
    let other_rows = list_scoped(&router, &other).await.expect("异租户 list");
    assert!(
        !other_rows
            .as_array()
            .expect("数组")
            .iter()
            .any(|r| r.get("pipeline_id").and_then(|v| v.as_str()) == Some(pid.as_str())),
        "异租户不泄漏本租户冷管道"
    );
    assert!(
        store.cold_enums.load(Ordering::SeqCst) >= 2,
        "缓存键按租户隔离：异租户调用触发独立聚合"
    );
    assert_eq!(store.checkpoint_reads.load(Ordering::SeqCst), 0);
}

// checkpoint 解耦（行形态） ────────────────────────────────────────

/// list 冷行：终态与非终态冷行一律表行组装——run_status/task.* 齐全、
/// checkpoint-only 键（current_phase / 过期 task.status）不出现、来源标 table。
#[tokio::test]
async fn list_cold_rows_are_table_only_regardless_of_run_status() {
    let tenant = tenant_of("tableonly");
    let sqlite = Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    let store = CheckpointCountingStore::new(sqlite);
    let terminal = format!("pipe_done_{}", uuid::Uuid::new_v4().simple());
    let running = format!("pipe_run_{}", uuid::Uuid::new_v4().simple());
    seed_cold_pipeline(&store, &tenant, &terminal, "completed", 8_000).await;
    seed_cold_pipeline(&store, &tenant, &running, "running", 8_000).await;

    let router = KernelCapabilityRouter::with_metrics(MetricsAggregator::new())
        .with_store(store.clone() as Arc<dyn StorageBackend>)
        .with_export_fields_lookup(export_lookup());
    let rows = list_scoped(&router, &tenant).await.expect("list 应成功");
    let arr = rows.as_array().expect("数组");

    for (pid, run_status) in [(&terminal, "completed"), (&running, "running")] {
        let row = arr
            .iter()
            .find(|r| r.get("pipeline_id").and_then(|v| v.as_str()) == Some(&**pid))
            .unwrap_or_else(|| panic!("冷行应出口 {pid}"));
        assert_eq!(row["source"], "table");
        assert_eq!(row["run_status"], run_status, "表行簿记键如实出口");
        assert_eq!(
            row["task.status"], run_status,
            "task.* 取表行值（checkpoint 里的 stale 值不得出现）"
        );
        assert_eq!(row["task.goal"], format!("goal of {pid}"));
        assert!(
            row.get("current_phase").is_none(),
            "checkpoint-only 基线键不得出现——解耦的直接证据"
        );
    }
    assert_eq!(store.checkpoint_reads.load(Ordering::SeqCst), 0);
}

/// 功能迁移完整性（验收口径：摘除后功能由 state 表承载，零 checkpoint 行
/// fixture）：库中无任何 checkpoint 行时，冷管道照样可查、终态正确、不误报
/// pending——列表聚合的全部消费键由表行承载（出生键落表 + persistent_fields
/// 随写 + run 簿记 + update 写透）。
#[tokio::test]
async fn list_cold_pipeline_findable_and_terminal_correct_with_table_rows_only() {
    let tenant = tenant_of("tableonlynoc");
    let sqlite = Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    let store = CheckpointCountingStore::new(sqlite);
    let done = format!("pipe_noc_done_{}", uuid::Uuid::new_v4().simple());
    let stale = format!("pipe_noc_stale_{}", uuid::Uuid::new_v4().simple());
    // 已完成管道：完整表行（终态 + 结束时刻 + 出生键），全程不写 checkpoint
    store
        .upsert_state_fields(
            &done,
            &tenant,
            &json!({
                "run_status": "completed",
                "run_ended_at": "2026-12-04T10:00:00+00:00",
                "task.status": "completed",
                "task.ended_at": "2026-12-04T10:00:05+00:00",
                "task.goal": "写 hello.txt 并自动评估",
                "task.id": done,
                "task.ws_meta": {"path": "/ws/done"},
                "lineage.parent_pipeline_id": "root-1",
                "lineage.origin_session_id": "sess-1",
                "agent.id": "executor/general_agent",
            })
            .as_object()
            .expect("对象")
            .clone(),
        )
        .await
        .expect("落库");
    // 运行中管道（重启后未再轮的形态）：run_status=running + 投影 running
    store
        .upsert_state_fields(
            &stale,
            &tenant,
            &json!({
                "run_status": "running",
                "task.status": "running",
                "task.goal": "还在跑的活",
            })
            .as_object()
            .expect("对象")
            .clone(),
        )
        .await
        .expect("落库");

    let router = KernelCapabilityRouter::with_metrics(MetricsAggregator::new())
        .with_store(store.clone() as Arc<dyn StorageBackend>)
        .with_export_fields_lookup(export_lookup());
    let rows = list_scoped(&router, &tenant).await.expect("list 应成功");
    let arr = rows.as_array().expect("数组");
    assert_eq!(arr.len(), 2, "两条冷管道都出口（冷管道可查）");

    let done_row = arr
        .iter()
        .find(|r| r.get("pipeline_id").and_then(|v| v.as_str()) == Some(done.as_str()))
        .expect("已完成冷管道应出口");
    assert_eq!(done_row["source"], "table");
    assert_eq!(
        done_row["task.status"], "completed",
        "终态正确——不误报 pending（表行无 checkpoint 也不回退出生态）"
    );
    assert_eq!(done_row["task.goal"], "写 hello.txt 并自动评估");
    assert_eq!(done_row["run_status"], "completed");
    assert_eq!(done_row["task.ended_at"], "2026-12-04T10:00:05+00:00");
    assert_eq!(done_row["agent.id"], "executor/general_agent");
    assert_eq!(done_row["lineage.parent_pipeline_id"], "root-1");

    let stale_row = arr
        .iter()
        .find(|r| r.get("pipeline_id").and_then(|v| v.as_str()) == Some(stale.as_str()))
        .expect("运行中冷管道应出口");
    assert_eq!(stale_row["run_status"], "running", "在飞管道如实 running");
    assert_eq!(stale_row["task.status"], "running");
    assert_eq!(store.checkpoint_reads.load(Ordering::SeqCst), 0);
}

/// get 冷行同样解耦：点查只读表行（零 checkpoint 行 fixture——行为保持 +
/// checkpoint 读计数恒 0 双重断言）。
#[tokio::test]
async fn get_cold_rows_are_table_only() {
    let tenant = tenant_of("getcold");
    let sqlite = Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    let store = CheckpointCountingStore::new(sqlite);
    let pid = format!("pipe_getcold_{}", uuid::Uuid::new_v4().simple());
    // 零 checkpoint 行：完整表行（终态 + 出生键），全程不写 checkpoint
    store
        .upsert_state_fields(
            &pid,
            &tenant,
            &json!({
                "run_status": "completed",
                "task.status": "completed",
                "task.goal": format!("goal of {pid}"),
            })
            .as_object()
            .expect("对象")
            .clone(),
        )
        .await
        .expect("落库");

    let router = KernelCapabilityRouter::with_metrics(MetricsAggregator::new())
        .with_store(store.clone() as Arc<dyn StorageBackend>)
        .with_export_fields_lookup(export_lookup());
    let rows = agentos_tenant::scope(
        agentos_core::types::TenantContext::new(&tenant, "th_getcold"),
        router.handle(
            "pipeline-state",
            "get",
            json!({"pipeline_id": pid, "keys": ["task.status", "task.goal"]}),
        ),
    )
    .await
    .expect("get 应成功");
    assert_eq!(
        rows,
        json!([{
            "pipeline_id": pid,
            "source": "table",
            "task.status": "completed",
            "task.goal": format!("goal of {pid}"),
        }]),
        "get 冷行仅表行键"
    );
    assert_eq!(store.checkpoint_reads.load(Ordering::SeqCst), 0);
}

// 性能回归 ──────────────────────────────────────────────────────────

/// 聚合性能回归：≥300 冷管道、每管道带 50KB 级 checkpoint 行 + 一个 2MB 级单行，
/// 单次 list 聚合 <2s 且 checkpoint 读 =0（耗时与 checkpoint 表体量解耦）。
///
/// 实测（2026-12-04，Windows / 文件库 / release）：301 冷管道聚合 23.7ms
/// （--nocapture 输出），构成 = 1 次冷枚举 + 301 次表行键集点查，checkpoint
/// 行在场零读取。旧实现（逐管道 checkpoint + 表行合并）dev 构建即超阈值
/// （checkpoint 解析主导）。断言阈值 2s 给 dev 构建留足余量，防「读了
/// checkpoint 也勉强压线」的假绿。
#[tokio::test]
async fn list_aggregation_is_decoupled_from_checkpoint_volume() {
    let tenant = tenant_of("perf");
    let dir = tempfile::tempdir().expect("临时目录");
    let db_path = dir.path().join("perf_kernel.db");
    let sqlite = Arc::new(
        agentos_engine::SqliteStore::open(db_path.to_str().expect("UTF-8 路径"))
            .expect("开临时文件库"),
    );
    let store = CheckpointCountingStore::new(sqlite);

    const COLD_PIPELINES: usize = 300;
    const CKPT_PAD_BYTES: usize = 50 * 1024;
    for i in 0..COLD_PIPELINES {
        let pid = format!("pipe_perf_{i:03}_{}", uuid::Uuid::new_v4().simple());
        seed_cold_pipeline(&store, &tenant, &pid, "completed", CKPT_PAD_BYTES).await;
    }
    // 单个 2MB 级 checkpoint 行（事故形态：最大单行 5.9MB 的缩比对照物）
    let heavy = format!("pipe_perf_heavy_{}", uuid::Uuid::new_v4().simple());
    seed_cold_pipeline(&store, &tenant, &heavy, "failed", 2 * 1024 * 1024).await;

    let router = KernelCapabilityRouter::with_metrics(MetricsAggregator::new())
        .with_store(store.clone() as Arc<dyn StorageBackend>)
        .with_export_fields_lookup(export_lookup());

    let started = std::time::Instant::now();
    let rows = list_scoped(&router, &tenant).await.expect("list 应成功");
    let elapsed = started.elapsed();
    assert_eq!(
        rows.as_array().expect("数组").len(),
        COLD_PIPELINES + 1,
        "全部冷管道出口"
    );
    assert_eq!(
        store.checkpoint_reads.load(Ordering::SeqCst),
        0,
        "300+ 行 × 50KB~2MB checkpoint 在场，一次都不许读"
    );
    // 性能回归测试的功能性测量输出（--nocapture 可读；回归时据此对比）
    println!(
        "list 聚合实测：301 冷管道（含 2MB 级 checkpoint 行在场零读取）耗时 {elapsed:?}（阈值 2s）"
    );
    assert!(
        elapsed < std::time::Duration::from_secs(2),
        "聚合耗时须与 checkpoint 体量解耦（实测 {elapsed:?}，阈值 2s）"
    );
}
