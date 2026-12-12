// @feature: FP-PSLIST | @ci: rust-test
//! GET /api/v1/pipelines/state 加法式参数（FP-PSLIST）：紧凑投影 / ids 子集 /
//! updated_since 增量锚。全缺省 = 旧形态零变化。

use super::*;
use std::sync::atomic::{AtomicUsize, Ordering};

/// 带指定 export_fields 的测试 manifest（其余字段对齐 routes_http_handler_test
/// 的 base_manifest 形态）。
fn pslist_manifest(fields: &[&str]) -> PluginManifest {
    PluginManifest {
        force_include_tools: Vec::new(),
        state: None,
        id: "pslist_test_plugin".to_string(),
        name: "pslist 测试插件".to_string(),
        description: Some("测试插件".to_string()),
        version: "1.0.0".to_string(),
        plugin_type: PluginType::Tool,
        language: "python".to_string(),
        host_type: agentos_core::traits::HostType::Sidecar,
        host_group: None,
        entry: "python server.py".to_string(),
        capabilities: Default::default(),
        requires_services: vec![],
        permissions: Default::default(),
        priority: 100,
        mcp: None,
        lifecycle: None,
        native: None,
        restricted_capabilities: vec![],
        requires_content: None,
        invoke_entry: None,
        config_files: vec![],
        http_endpoints: vec![],
        ui_schema: None,
        contributes: None,
        enabled: None,
        activation: None,
        persistent_fields: vec![],
        export_fields: fields.iter().map(|s| s.to_string()).collect(),
        aux_venvs: Vec::new(),
        provides: None,
        visibility: Default::default(),
    }
}

async fn run_handler(state: AppState, query: PipelinesStateQuery) -> serde_json::Value {
    run_handler_result(state, query).await.unwrap()
}

/// 400 断言面：保留错误结果（非法 fields 键拒绝路径）。
async fn run_handler_result(
    state: AppState,
    query: PipelinesStateQuery,
) -> Result<serde_json::Value, ApiError> {
    pipelines_state_handler(
        axum::extract::State(state),
        axum::http::HeaderMap::new(),
        axum::extract::Query(query),
    )
    .await
    .map(|r| r.0)
}

fn item_of<'a>(resp: &'a serde_json::Value, pid: &str) -> &'a serde_json::Value {
    resp["items"]
        .as_array()
        .unwrap()
        .iter()
        .find(|i| i["pipeline_id"] == pid)
        .unwrap_or_else(|| panic!("响应缺管道 {pid}"))
}

/// 紧凑投影：`view=compact` 剔除四详情字段且存储层同步剔除；缺省请求保留全部
/// 字段（旧形态零变化）并带 `server_time` 锚。
#[tokio::test]
async fn compact_view_excludes_detail_fields_and_default_keeps_them() {
    let store = std::sync::Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
    let mut state = AppState::new();
    state.store = Some(store.clone() as std::sync::Arc<dyn StorageBackend>);
    state.db = Some(store.clone());
    *state.manifests.write().await = vec![pslist_manifest(&[
        "task.eval_summary",
        "task.description",
        "evaluation",
        "evaluation_history",
    ])];

    let pid = "pipe_pslist_compact";
    for (k, v) in [
        ("run_status", json!("completed")),
        ("task.description", json!("任务描述文本")),
        ("evaluation", json!("评估结论")),
        ("evaluation_history", json!([{"round": 1}])),
    ] {
        StorageBackend::upsert_state_field(store.as_ref(), pid, "default", k, &v)
            .await
            .unwrap();
    }
    // 超阈值 eval_summary（blob 形态）：紧凑视图下连存储层读取都不发生。
    StorageBackend::upsert_state_field(
        store.as_ref(),
        pid,
        "default",
        "task.eval_summary",
        &json!({"verdict": "pass", "log": "x".repeat(5000)}),
    )
    .await
    .unwrap();

    let default = run_handler(state.clone(), PipelinesStateQuery::default()).await;
    let row = item_of(&default, pid);
    assert_eq!(row["source"], "table", "冷兜底行形态不变");
    for k in [
        "task.description",
        "task.eval_summary",
        "evaluation",
        "evaluation_history",
    ] {
        assert!(row["state"].get(k).is_some(), "缺省视图保留 {k}");
    }
    assert!(
        default.get("server_time").is_some(),
        "响应级 server_time 增量锚（加法式顶层字段）"
    );
    assert!(
        row.get("updated_at").is_some(),
        "响应项带 updated_at 锚（加法式顶层字段）"
    );

    let compact = run_handler(
        state,
        PipelinesStateQuery {
            view: Some("compact".to_string()),
            ..Default::default()
        },
    )
    .await;
    let row = item_of(&compact, pid);
    for k in [
        "task.description",
        "task.eval_summary",
        "evaluation",
        "evaluation_history",
    ] {
        assert!(row["state"].get(k).is_none(), "compact 剔除 {k}");
    }
    assert_eq!(row["state"]["run_status"], "completed", "非剔除键原样保留");
}

/// 增量锚：`updated_since=早管道的 updated_at` 只返回晚写的管道；
/// `updated_at` 为 RFC3339。
#[tokio::test]
async fn updated_since_filters_items_by_table_row_anchor() {
    let store = std::sync::Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
    let mut state = AppState::new();
    state.store = Some(store.clone() as std::sync::Arc<dyn StorageBackend>);
    state.db = Some(store.clone());

    let early = "pipe_pslist_early";
    StorageBackend::upsert_state_field(
        store.as_ref(),
        early,
        "default",
        "run_status",
        &json!("completed"),
    )
    .await
    .unwrap();

    let first = run_handler(state.clone(), PipelinesStateQuery::default()).await;
    let anchor = item_of(&first, early)["updated_at"]
        .as_str()
        .expect("早管道应带 updated_at")
        .to_string();

    std::thread::sleep(std::time::Duration::from_millis(50));
    let late = "pipe_pslist_late";
    StorageBackend::upsert_state_field(
        store.as_ref(),
        late,
        "default",
        "run_status",
        &json!("completed"),
    )
    .await
    .unwrap();

    let resp = run_handler(
        state.clone(),
        PipelinesStateQuery {
            updated_since: Some(anchor.clone()),
            ..Default::default()
        },
    )
    .await;
    let pids: Vec<&str> = resp["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|i| i["pipeline_id"].as_str().unwrap())
        .collect();
    assert!(pids.contains(&late), "晚写管道应命中增量锚");
    assert!(
        !pids.contains(&early),
        "锚时刻前写的管道不命中（updated_at <= since 即过滤）"
    );

    // 字面形态差异（Z vs +00:00、小数秒位数）：时序比较按解析后时刻，
    // 不按字符串——Z 形态锚必须与 +00:00 形态行时间戳正确比较。
    let anchor_z = anchor.trim_end_matches("+00:00").to_string() + "Z";
    let resp_z = run_handler(
        state,
        PipelinesStateQuery {
            updated_since: Some(anchor_z),
            ..Default::default()
        },
    )
    .await;
    let pids_z: Vec<&str> = resp_z["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|i| i["pipeline_id"].as_str().unwrap())
        .collect();
    assert!(pids_z.contains(&late), "Z 形态锚：晚写管道仍命中");
    assert!(
        !pids_z.contains(&early),
        "Z 形态锚：早管道仍被过滤（形态差异不错判）"
    );
}

/// ids 子集：registry 内存行与 DB 冷行同受过滤，响应恰含点名管道。
#[tokio::test]
async fn ids_subset_filter_covers_memory_and_table_rows() {
    let store = std::sync::Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
    let mut state = AppState::new();
    state.store = Some(store.clone() as std::sync::Arc<dyn StorageBackend>);
    state.db = Some(store.clone());

    let reg = agentos_session::pipeline_state_registry::global_registry();
    let mem_pid = "pipe_pslist_mem_unique";
    reg.get_or_init(
        "default",
        mem_pid,
        "thread_pslist_mem",
        "agentos",
        json!({"run_status": "running"}),
    );
    let table_a = "pipe_pslist_tbl_a";
    let table_b = "pipe_pslist_tbl_b";
    for pid in [table_a, table_b] {
        StorageBackend::upsert_state_field(
            store.as_ref(),
            pid,
            "default",
            "run_status",
            &json!("completed"),
        )
        .await
        .unwrap();
    }

    let resp = run_handler(
        state,
        PipelinesStateQuery {
            ids: Some(format!("{table_a},{mem_pid}")),
            ..Default::default()
        },
    )
    .await;
    let pids: Vec<&str> = resp["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|i| i["pipeline_id"].as_str().unwrap())
        .collect();
    assert!(pids.contains(&table_a), "冷行命中 ids 子集");
    assert!(pids.contains(&mem_pid), "内存行命中 ids 子集");
    assert!(!pids.contains(&table_b), "未点名管道不出口");
    assert_eq!(
        pids.len(),
        2,
        "响应恰含点名管道（全局 registry 其他行被过滤）"
    );
    assert_eq!(item_of(&resp, mem_pid)["source"], "memory");
    assert_eq!(item_of(&resp, table_a)["source"], "table");
}

// ── fields 字段白名单投影（FP-PSLIST AC-5，加法式）─────────────────────

/// 白名单投影：内存行与 DB 冷行 state 只含白名单键；白名单外的已声明键
/// （task.goal）与白名单外键均不出口；信封字段（pipeline_id/thread_id/
/// source/updated_at）不变。`fields=run_status` 即「哪些在 running」的
/// 毫秒级回答形态（每个 state 都带运行状态真值键）。
#[tokio::test]
async fn fields_projection_returns_only_whitelisted_keys() {
    let store = std::sync::Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
    let mut state = AppState::new();
    state.store = Some(store.clone() as std::sync::Arc<dyn StorageBackend>);
    state.db = Some(store.clone());
    *state.manifests.write().await = vec![pslist_manifest(&["task.status", "task.goal"])];

    // 冷行：种 4 键（2 白名单内 + 1 白名单外已声明 + 1 基线键），白名单外
    // 已声明键不得出口也不得读取。
    let table_pid = "pipe_fields_tbl";
    for (k, v) in [
        ("run_status", json!("running")),
        ("task.status", json!("in_progress")),
        ("task.goal", json!("很长的目标全文")),
        ("title", json!("冷行管道")),
    ] {
        StorageBackend::upsert_state_field(store.as_ref(), table_pid, "default", k, &v)
            .await
            .unwrap();
    }
    // 内存热行：同面投影（registry 快照含白名单外键）。
    let reg = agentos_session::pipeline_state_registry::global_registry();
    let mem_pid = "pipe_fields_mem";
    reg.get_or_init(
        "default",
        mem_pid,
        "thread_fields_mem",
        "agentos",
        json!({"run_status": "running", "task.status": "in_progress", "task.goal": "内存全文"}),
    );

    let resp = run_handler(
        state,
        PipelinesStateQuery {
            fields: Some("run_status,task.status".to_string()),
            ..Default::default()
        },
    )
    .await;

    for pid in [table_pid, mem_pid] {
        let st = item_of(&resp, pid)["state"].as_object().unwrap();
        assert_eq!(st.len(), 2, "{pid} state 只含白名单键");
        assert!(st.contains_key("run_status"), "{pid} 缺 run_status");
        assert!(st.contains_key("task.status"), "{pid} 缺 task.status");
        assert!(!st.contains_key("task.goal"), "{pid} 白名单外已声明键泄漏");
        assert!(!st.contains_key("title"), "{pid} 白名单外基线键泄漏");
    }
    assert_eq!(
        item_of(&resp, table_pid)["state"]["run_status"],
        "running",
        "哪些在 running：run_status 值随白名单出口"
    );
    assert_eq!(item_of(&resp, table_pid)["source"], "table");
    assert_eq!(item_of(&resp, mem_pid)["source"], "memory");
    assert!(
        item_of(&resp, table_pid).get("updated_at").is_some(),
        "信封 updated_at 锚不因 fields 缺席"
    );
}

/// 非法键 400：fields 含出口键集（内核基线 ∪ manifest export_fields）之外的
/// 键 → 400 带原因与键名，不静默丢弃；合法键正常通过。
#[tokio::test]
async fn fields_invalid_key_rejected_with_400() {
    let store = std::sync::Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
    let mut state = AppState::new();
    state.store = Some(store.clone() as std::sync::Arc<dyn StorageBackend>);
    state.db = Some(store.clone());
    *state.manifests.write().await = vec![pslist_manifest(&["task.status"])];

    let err = run_handler_result(
        state.clone(),
        PipelinesStateQuery {
            fields: Some("run_status,secret_internal".to_string()),
            ..Default::default()
        },
    )
    .await
    .expect_err("出口键集外键必须 400");
    let msg = format!("{err}");
    assert!(
        msg.contains("secret_internal"),
        "400 原因须点名非法键: {msg}"
    );

    // 仅基线键（本 manifest 未声明）也可请求——基线键恒在出口键集内。
    let ok_pid = "pipe_fields_ok";
    StorageBackend::upsert_state_field(
        store.as_ref(),
        ok_pid,
        "default",
        "run_status",
        &json!("running"),
    )
    .await
    .unwrap();
    StorageBackend::upsert_state_field(store.as_ref(), ok_pid, "default", "title", &json!("T"))
        .await
        .unwrap();
    let resp = run_handler(
        state,
        PipelinesStateQuery {
            ids: Some(ok_pid.to_string()),
            fields: Some("run_status,title".to_string()),
            ..Default::default()
        },
    )
    .await;
    let st = item_of(&resp, ok_pid)["state"].as_object().unwrap();
    assert_eq!(st.len(), 2, "基线键白名单投影正常出口");
    assert!(st.contains_key("run_status") && st.contains_key("title"));
}

/// 空串 / 全分隔符 fields 视为未带（旧形态零变化）；全缺省响应保留白名单外
/// 已声明键（加法式基线复确认）。
#[tokio::test]
async fn fields_empty_string_treated_as_absent() {
    let store = std::sync::Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
    let mut state = AppState::new();
    state.store = Some(store.clone() as std::sync::Arc<dyn StorageBackend>);
    state.db = Some(store.clone());
    *state.manifests.write().await = vec![pslist_manifest(&["task.goal"])];

    let pid = "pipe_fields_empty";
    StorageBackend::upsert_state_field(
        store.as_ref(),
        pid,
        "default",
        "run_status",
        &json!("completed"),
    )
    .await
    .unwrap();
    StorageBackend::upsert_state_field(store.as_ref(), pid, "default", "task.goal", &json!("全文"))
        .await
        .unwrap();

    for raw in ["", " , ,"] {
        let resp = run_handler(
            state.clone(),
            PipelinesStateQuery {
                fields: Some(raw.to_string()),
                ..Default::default()
            },
        )
        .await;
        let st = item_of(&resp, pid)["state"].as_object().unwrap();
        assert!(
            st.contains_key("task.goal"),
            "fields={raw:?} 视为未带，全量形态"
        );
        assert!(
            st.contains_key("run_status"),
            "fields={raw:?} 基线键照常出口"
        );
    }
}

/// 与 view=compact 叠加 = 交集：compact 剔除仍生效（请求 compact 剔除键不
/// 400、不出口），白名单其余键照常投影。
#[tokio::test]
async fn fields_stacks_with_compact_view() {
    let store = std::sync::Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
    let mut state = AppState::new();
    state.store = Some(store.clone() as std::sync::Arc<dyn StorageBackend>);
    state.db = Some(store.clone());
    *state.manifests.write().await = vec![pslist_manifest(&["task.status", "task.eval_summary"])];

    let pid = "pipe_fields_cmp";
    for (k, v) in [
        ("run_status", json!("running")),
        ("task.status", json!("in_progress")),
        ("task.eval_summary", json!({"verdict": "pass"})),
    ] {
        StorageBackend::upsert_state_field(store.as_ref(), pid, "default", k, &v)
            .await
            .unwrap();
    }

    let resp = run_handler(
        state,
        PipelinesStateQuery {
            view: Some("compact".to_string()),
            fields: Some("run_status,task.eval_summary".to_string()),
            ..Default::default()
        },
    )
    .await;
    let st = item_of(&resp, pid)["state"].as_object().unwrap();
    assert!(
        !st.contains_key("task.eval_summary"),
        "compact 剔除键在叠加下仍不出口（交集语义）"
    );
    assert_eq!(st.len(), 1, "只剩 compact 之外的白名单键");
    assert_eq!(st.get("run_status"), Some(&json!("running")));
}

/// 与 ids / updated_since 叠加：子集过滤与增量锚在 fields 投影下照常生效。
#[tokio::test]
async fn fields_stacks_with_ids_and_updated_since() {
    let store = std::sync::Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
    let mut state = AppState::new();
    state.store = Some(store.clone() as std::sync::Arc<dyn StorageBackend>);
    state.db = Some(store.clone());
    *state.manifests.write().await = vec![pslist_manifest(&["task.status"])];

    let early = "pipe_fields_early";
    StorageBackend::upsert_state_field(
        store.as_ref(),
        early,
        "default",
        "run_status",
        &json!("completed"),
    )
    .await
    .unwrap();
    let first = run_handler(state.clone(), PipelinesStateQuery::default()).await;
    let anchor = item_of(&first, early)["updated_at"]
        .as_str()
        .unwrap()
        .to_string();

    std::thread::sleep(std::time::Duration::from_millis(50));
    let late = "pipe_fields_late";
    for (k, v) in [
        ("run_status", json!("running")),
        ("task.status", json!("in_progress")),
    ] {
        StorageBackend::upsert_state_field(store.as_ref(), late, "default", k, &v)
            .await
            .unwrap();
    }

    // ids 子集 + fields 投影
    let resp = run_handler(
        state.clone(),
        PipelinesStateQuery {
            ids: Some(late.to_string()),
            fields: Some("run_status,task.status".to_string()),
            ..Default::default()
        },
    )
    .await;
    let pids: Vec<&str> = resp["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|i| i["pipeline_id"].as_str().unwrap())
        .collect();
    assert_eq!(pids, vec![late], "ids 子集在 fields 下仍过滤");

    // updated_since 锚 + fields 投影
    let resp = run_handler(
        state,
        PipelinesStateQuery {
            updated_since: Some(anchor),
            fields: Some("run_status,task.status".to_string()),
            ..Default::default()
        },
    )
    .await;
    let pids: Vec<&str> = resp["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|i| i["pipeline_id"].as_str().unwrap())
        .collect();
    assert!(pids.contains(&late), "晚写管道命中增量锚");
    assert!(!pids.contains(&early), "锚前管道仍被过滤");
}

/// 计数型探针存储（fields 读取量性质断言）：记录集合式租户读的调用数、请求
/// 键集与返回键行总数，以及逐管道点查是否发生——fields 读面必须一条集合式
/// 查询拉回白名单键行，不得全量组装再裁剪。
struct FieldsCountingStore {
    inner: std::sync::Arc<agentos_engine::SqliteStore>,
    tenant_reads: AtomicUsize,
    tenant_rows_read: AtomicUsize,
    tenant_requested_keys: std::sync::Mutex<Vec<String>>,
    pid_key_reads: AtomicUsize,
    pid_full_reads: AtomicUsize,
}

impl FieldsCountingStore {
    fn new(inner: std::sync::Arc<agentos_engine::SqliteStore>) -> Self {
        Self {
            inner,
            tenant_reads: AtomicUsize::new(0),
            tenant_rows_read: AtomicUsize::new(0),
            tenant_requested_keys: std::sync::Mutex::new(Vec::new()),
            pid_key_reads: AtomicUsize::new(0),
            pid_full_reads: AtomicUsize::new(0),
        }
    }
}

#[async_trait::async_trait]
impl StorageBackend for FieldsCountingStore {
    async fn load_tenant_pipeline_state_keys(
        &self,
        tenant_id: &str,
        keys: &[String],
    ) -> Result<
        std::collections::HashMap<String, std::collections::HashMap<String, serde_json::Value>>,
        agentos_core::types::StorageError,
    > {
        self.tenant_reads.fetch_add(1, Ordering::SeqCst);
        self.tenant_requested_keys
            .lock()
            .unwrap()
            .extend(keys.iter().cloned());
        let got =
            StorageBackend::load_tenant_pipeline_state_keys(self.inner.as_ref(), tenant_id, keys)
                .await?;
        let rows: usize = got.values().map(|m| m.len()).sum();
        self.tenant_rows_read.fetch_add(rows, Ordering::SeqCst);
        Ok(got)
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
        self.pid_key_reads.fetch_add(1, Ordering::SeqCst);
        StorageBackend::load_pipeline_state_keys(self.inner.as_ref(), pipeline_id, tenant_id, keys)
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
        self.pid_full_reads.fetch_add(1, Ordering::SeqCst);
        StorageBackend::load_pipeline_state(self.inner.as_ref(), pipeline_id, tenant_id).await
    }
    async fn pipeline_state_updated_at(
        &self,
        tenant_id: &str,
    ) -> Result<std::collections::HashMap<String, String>, agentos_core::types::StorageError> {
        StorageBackend::pipeline_state_updated_at(self.inner.as_ref(), tenant_id).await
    }
    // 查询面不应触达的存储面：unreachable! 桩（一旦触发即测试炸出）。
    async fn get_run(
        &self,
        _run_id: &str,
    ) -> Result<agentos_core::types::RunRecord, agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不读 run")
    }
    async fn get_blob(&self, _blob_id: &str) -> Result<Vec<u8>, agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不读 blob")
    }
    async fn get_messages_by_pipeline(
        &self,
        _pipeline_id: &str,
        _opts: agentos_core::traits::MessageQueryOpts,
    ) -> Result<Vec<agentos_core::types::MessageRecord>, agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不读消息")
    }
    async fn append_trace(
        &self,
        _entry: agentos_core::types::TraceEntry,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不写 trace")
    }
    async fn store_blob(
        &self,
        _data: &[u8],
        _mime_type: &str,
    ) -> Result<String, agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不写 blob")
    }
    async fn create_session(
        &self,
        _session: &agentos_core::types::SessionRecord,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不写会话")
    }
    async fn get_session(
        &self,
        _thread_id: &str,
    ) -> Result<Option<agentos_core::types::SessionRecord>, agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不读会话")
    }
    async fn list_sessions(
        &self,
        _filter: agentos_core::traits::SessionListFilter,
    ) -> Result<Vec<agentos_core::types::SessionRecord>, agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不列会话")
    }
    async fn update_session(
        &self,
        _session: &agentos_core::types::SessionRecord,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不改会话")
    }
    async fn delete_session(
        &self,
        _thread_id: &str,
    ) -> Result<Vec<String>, agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不删会话")
    }
    async fn link_pipeline_session(
        &self,
        _pipeline_id: &str,
        _thread_id: &str,
        _tenant_id: &str,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不挂链")
    }
    async fn list_pipeline_ids_by_thread(
        &self,
        _thread_id: &str,
        _tenant_id: &str,
    ) -> Result<Vec<String>, agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不列管道")
    }
    async fn get_step_traces_by_thread(
        &self,
        _thread_id: &str,
        _tenant_id: &str,
    ) -> Result<Vec<agentos_core::types::TraceEntry>, agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不读 trace")
    }
    async fn create_user(
        &self,
        _user: &agentos_core::types::UserRecord,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不写用户")
    }
    async fn get_user_by_id(
        &self,
        _user_id: &str,
    ) -> Result<Option<agentos_core::types::UserRecord>, agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不读用户")
    }
    async fn get_user_by_username(
        &self,
        _username: &str,
    ) -> Result<Option<agentos_core::types::UserRecord>, agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不读用户")
    }
    async fn list_users(
        &self,
    ) -> Result<Vec<agentos_core::types::UserRecord>, agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不列用户")
    }
    async fn update_last_login(
        &self,
        _user_id: &str,
    ) -> Result<(), agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不改用户")
    }
    async fn update_user_password(
        &self,
        _user_id: &str,
        _password_hash: &str,
        _must_change_password: bool,
    ) -> Result<bool, agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不改口令")
    }
    async fn delete_user(&self, _user_id: &str) -> Result<bool, agentos_core::types::StorageError> {
        unreachable!("fields 投影查询面不删用户")
    }
}

/// message_count 合成键（FE-10 常驻索引字段）：fields 可点名——内存行经
/// `messages` 数组派生条数（数组本体不出口）；冷行 messages 不落 state 表行，
/// 如实缺键（与缺省形态一致）。
#[tokio::test]
async fn fields_message_count_synthesized_key_memory_derived_cold_absent() {
    let store = std::sync::Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
    let mut state = AppState::new();
    state.store = Some(store.clone() as std::sync::Arc<dyn StorageBackend>);
    state.db = Some(store.clone());
    *state.manifests.write().await = vec![pslist_manifest(&["task.status"])];

    let reg = agentos_session::pipeline_state_registry::global_registry();
    let mem_pid = "pipe_fields_msg_mem";
    reg.get_or_init(
        "default",
        mem_pid,
        "thread_fields_msg",
        "agentos",
        json!({"run_status": "running", "messages": [{"role": "user"}, {"role": "assistant"}]}),
    );
    let table_pid = "pipe_fields_msg_tbl";
    StorageBackend::upsert_state_field(
        store.as_ref(),
        table_pid,
        "default",
        "run_status",
        &json!("completed"),
    )
    .await
    .unwrap();

    let resp = run_handler(
        state,
        PipelinesStateQuery {
            ids: Some(format!("{mem_pid},{table_pid}")),
            fields: Some("run_status,message_count".to_string()),
            ..Default::default()
        },
    )
    .await;

    let mem = item_of(&resp, mem_pid)["state"].as_object().unwrap();
    assert_eq!(mem.get("message_count"), Some(&json!(2)), "内存行派生条数");
    assert!(!mem.contains_key("messages"), "messages 数组本体不出口");
    let cold = item_of(&resp, table_pid)["state"].as_object().unwrap();
    assert!(
        !cold.contains_key("message_count"),
        "冷行如实缺键（messages 不在 state 表行）"
    );
    assert_eq!(cold.get("run_status"), Some(&json!("completed")));
}

/// 读取量性质断言：2 管道 × 每管道 4 键（2 白名单内）下，fields=run_status,
/// task.status 的存储读取恰好是 1 次集合式租户读、请求键集 = 白名单、实际
/// 读取键行数 = 白名单键数 × 管道数（2×2=4），且零逐管道点查/全量读——
/// 「不经全量组装再裁剪」的读面证据。不断言耗时。
#[tokio::test]
async fn fields_projection_read_volume_is_set_based() {
    let raw = std::sync::Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
    for pid in ["pipe_fields_cnt_a", "pipe_fields_cnt_b"] {
        for (k, v) in [
            ("run_status", json!("running")),
            ("task.status", json!("in_progress")),
            ("task.goal", json!("大字段全文")),
            ("title", json!("标题")),
        ] {
            StorageBackend::upsert_state_field(raw.as_ref(), pid, "default", k, &v)
                .await
                .unwrap();
        }
    }
    let proxy = std::sync::Arc::new(FieldsCountingStore::new(raw.clone()));
    let mut state = AppState::new();
    state.store = Some(proxy.clone() as std::sync::Arc<dyn StorageBackend>);
    state.db = Some(raw);
    *state.manifests.write().await = vec![pslist_manifest(&["task.status", "task.goal"])];

    let resp = run_handler(
        state,
        PipelinesStateQuery {
            ids: Some("pipe_fields_cnt_a,pipe_fields_cnt_b".to_string()),
            fields: Some("run_status,task.status".to_string()),
            ..Default::default()
        },
    )
    .await;
    assert_eq!(resp["items"].as_array().unwrap().len(), 2);

    assert_eq!(
        proxy.tenant_reads.load(Ordering::SeqCst),
        1,
        "恰一次集合式租户读"
    );
    assert_eq!(
        proxy.tenant_rows_read.load(Ordering::SeqCst),
        4,
        "实际读取键行数 = 白名单键数 × 管道数（2×2），白名单外键不跨出存储层"
    );
    assert_eq!(
        *proxy.tenant_requested_keys.lock().unwrap(),
        vec!["run_status".to_string(), "task.status".to_string()],
        "存储层请求键集 = 白名单（无出口全集随行）"
    );
    assert_eq!(
        proxy.pid_key_reads.load(Ordering::SeqCst),
        0,
        "fields 读面零逐管道点查（N+1 消失）"
    );
    assert_eq!(
        proxy.pid_full_reads.load(Ordering::SeqCst),
        0,
        "fields 读面零全量读（不经全量组装）"
    );
}
