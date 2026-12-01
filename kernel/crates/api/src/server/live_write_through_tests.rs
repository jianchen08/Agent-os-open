// @feature: FP-0.2.一 插件协议 | @ci: rust-test
//! 外部写入写透全链路（live_writes × run 编排）：run 在飞期间经
//! `pipeline-state.update` 写入的键，同 run 的后续步骤投喂切片即可读到；
//! run 交回后到达的写入在收尾并入常驻快照；派发返回即关窗。

use super::engine_dispatch::process_via_engine;
use super::stage_exec::stage_finalize;
use super::*;
use agentos_core::traits::{PluginInvoker, PluginManifest};
use agentos_core::types::DispatchRequest;
use agentos_core::types::PendingInputSource;
use agentos_core::types::PluginContext;
use agentos_core::types::PluginError;
use agentos_core::types::PluginResult;
use agentos_core::types::ToolExecutionResult;
use agentos_mcp::CapabilityHandler as _;
use agentos_mcp::CapabilityRouter;
use serde_json::json;
use std::sync::Mutex;

const WRITER_PLUGIN: &str = "task_evaluate_tool";

fn coords(tag: &str) -> (String, String) {
    (
        format!("tenant_live_chain_{tag}_{}", uuid::Uuid::new_v4().simple()),
        format!("pipe_live_{tag}_{}", uuid::Uuid::new_v4().simple()),
    )
}

fn manifest(id: &str) -> PluginManifest {
    serde_json::from_value(json!({
        "id": id, "name": id, "version": "1.0.0",
        "plugin_type": "pipeline", "language": "python",
        "host_type": "sidecar", "entry": "x", "capabilities": {},
    }))
    .expect("valid manifest")
}

/// s1（ext_writer）执行期间经真实 capability 路由发一次 `pipeline-state.update`
/// （task_evaluate 外部终态写入的同形路径）；fed_reader 记录当时投喂 state 的
/// task.status。
struct ExternalWriteInvoker {
    router: Arc<crate::capability_router::KernelCapabilityRouter>,
    pipeline_id: String,
    observed: Mutex<Vec<serde_json::Value>>,
}

#[async_trait::async_trait]
impl PluginInvoker for ExternalWriteInvoker {
    async fn invoke_pipeline_plugin<'a>(
        &self,
        plugin_id: &str,
        ctx: &PluginContext<'a>,
    ) -> Result<PluginResult, PluginError> {
        match plugin_id {
            "ext_writer" => {
                let res = self
                    .router
                    .handle(
                        "pipeline-state",
                        "update",
                        json!({
                            "_plugin_id": WRITER_PLUGIN,
                            "pipeline_id": self.pipeline_id,
                            "fields": {"task.status": "completed"},
                        }),
                    )
                    .await;
                assert!(res.is_ok(), "run 在飞时的 update 应成功: {res:?}");
            }
            "fed_reader" => self.observed.lock().unwrap().push(
                ctx.state
                    .get("task.status")
                    .cloned()
                    .unwrap_or(serde_json::Value::Null),
            ),
            _ => {}
        }
        Ok(PluginResult::default())
    }

    async fn invoke_tool(
        &self,
        _plugin_id: &str,
        _tool_name: &str,
        _inputs: &serde_json::Value,
    ) -> Result<ToolExecutionResult, PluginError> {
        Ok(ToolExecutionResult::success(serde_json::Value::Null))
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

/// 写两步管道配置到临时根（s1 = `first`，s2 = fed_reader，单次体）。
fn write_two_step_config(root: &std::path::Path, name: &str, first: &str) {
    let cfg = root.join("config").join("pipelines");
    std::fs::create_dir_all(&cfg).unwrap();
    std::fs::write(
        cfg.join(format!("{name}.yaml")),
        format!(
            concat!(
                "name: {n}\nloop_bodies:\n  - id: main\n    steps:\n",
                "      - id: s1\n        steps:\n          - {f}\n",
                "      - id: s2\n        steps:\n          - fed_reader\n"
            ),
            n = name,
            f = first
        ),
    )
    .unwrap();
}

/// 全链路：run 在飞期间到达的 update 写入，同 run 下一步的投喂切片读到，
/// DB 同值；派发返回后托盘关窗（后续写入不再投递）。
#[tokio::test]
async fn process_via_engine_makes_in_flight_update_visible_to_next_step() {
    let (tenant, pid) = coords("chain");
    let root = std::env::temp_dir().join(format!("live_chain_{}", uuid::Uuid::new_v4().simple()));
    let _guard = crate::test_env::pin_user_root(&root);
    let name = format!("live_chain_{}", uuid::Uuid::new_v4().simple());
    write_two_step_config(&root, &name, "ext_writer");

    let sqlite = Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    let store: Arc<dyn StorageBackend> = sqlite.clone();
    let router = Arc::new(
        crate::capability_router::KernelCapabilityRouter::with_metrics(
            crate::metrics::MetricsAggregator::new(),
        )
        .with_store(store.clone())
        .with_state_writes_lookup(Arc::new(|plugin_id: &str| {
            if plugin_id == WRITER_PLUGIN {
                vec!["task.*".to_string()]
            } else {
                Vec::new()
            }
        })),
    );
    let invoker = Arc::new(ExternalWriteInvoker {
        router,
        pipeline_id: pid.clone(),
        observed: Mutex::new(Vec::new()),
    });
    let mut state = AppState::new();
    state.store = Some(store.clone());
    state.invoker = Some(invoker.clone());
    state.project_root = Some(root.clone());
    state.db = Some(sqlite.clone());
    state.manifests = Arc::new(tokio::sync::RwLock::new(vec![
        manifest("ext_writer"),
        manifest("fed_reader"),
    ]));
    // 出生登记：registry 热路径条目带 task.status 出生值（run 期间的陈旧值）
    let registry = agentos_session::pipeline_state_registry::global_registry();
    registry.get_or_init(
        &tenant,
        &pid,
        "thread_live",
        "agentos",
        json!({"pipeline_id": pid, "task.id": pid, "task.status": "running"}),
    );

    let outcome = agentos_tenant::scope(
        TenantContext::new(&tenant, "kernel"),
        process_via_engine(
            &state,
            &DispatchRequest {
                thread_id: "thread_live".to_string(),
                user_id: String::new(),
                pipeline_id: pid.clone(),
                content: "跑一步".to_string(),
                client_message_id: String::new(),
                source: PendingInputSource::System,
                execution_context: None,
                state_overlay: None,
                pipeline_config_id: Some(name.clone()),
            },
            "agentos",
            "m_live",
        ),
    )
    .await;
    assert!(!outcome.failed, "run 应正常结束: {}", outcome.content);

    assert_eq!(
        *invoker.observed.lock().unwrap(),
        vec![json!("completed")],
        "s1 执行期间的外部写入，s2 的投喂切片必须读到"
    );
    let stored = StorageBackend::load_pipeline_state(store.as_ref(), &pid, &tenant)
        .await
        .expect("state 查询成功");
    assert_eq!(
        stored.get("task.status"),
        Some(&json!("completed")),
        "DB 侧与内存面同值"
    );
    let late = agentos_engine::live_writes::LiveWrite {
        fields: [("task.status".to_string(), json!("stopped"))]
            .into_iter()
            .collect(),
        delete_keys: Vec::new(),
    };
    assert!(
        !agentos_engine::live_writes::push(&tenant, &pid, late),
        "派发返回即关窗：run 已不在飞，后续写入不进托盘"
    );
}

/// run 交回之后、常驻快照回写之前到达的写入并入快照（内存面不回吐比 DB
/// 更旧的值）；引擎独占键照拒；并入后托盘取空。
#[tokio::test]
async fn stage_finalize_merges_pending_writes_into_resident_snapshot() {
    let (tenant, pid) = coords("finalize");
    let registry = agentos_session::pipeline_state_registry::global_registry();
    registry.get_or_init(
        &tenant,
        &pid,
        "thread_live",
        "agentos",
        json!({"pipeline_id": pid, "task.status": "running"}),
    );
    let final_state = json!({
        "pipeline_id": pid,
        "suspended": true,
        "task.status": "running",
        "task.error": "stale",
    });
    let _window = agentos_engine::live_writes::LiveWriteWindow::open(&tenant, &pid);
    let mut fields = serde_json::Map::new();
    fields.insert("task.status".to_string(), json!("completed"));
    fields.insert("pipeline_id".to_string(), json!("other-pipeline"));
    let pending = agentos_engine::live_writes::LiveWrite {
        fields,
        delete_keys: vec!["task.error".to_string()],
    };
    assert!(agentos_engine::live_writes::push(&tenant, &pid, pending));

    let _ = stage_finalize(
        &final_state,
        None,
        &tenant,
        &pid,
        "thread_live",
        "agentos",
        "run_live",
    )
    .await;

    let snapshot = registry
        .get(&tenant, &pid)
        .expect("收尾后常驻条目在位")
        .read()
        .state
        .clone();
    assert_eq!(
        snapshot["task.status"], "completed",
        "收尾并入迟到的外部写入"
    );
    assert_eq!(snapshot["pipeline_id"], pid, "运行坐标不被外部写入改写");
    assert!(snapshot.get("task.error").is_none(), "键删随并入生效");
    assert!(
        agentos_engine::live_writes::drain(&tenant, &pid).is_empty(),
        "并入后托盘取空"
    );
    drop(_window);
    registry.remove(&tenant, &pid);
}

// ── no_dispatch 写透全链路 ─────────────────────────────────────────────

const REGISTERED_KEY: &str = "task.owned.rev-1.title";
const REGISTRAR_USER: &str = "u-live-registrar";

/// chat handler 构造用的派发器替身：no_dispatch 不派发，被调即判违规。
struct NoDispatchOnlyDispatcher;

#[async_trait::async_trait]
impl agentos_session::router::PipelineDispatcher for NoDispatchOnlyDispatcher {
    async fn dispatch_user_input(&self, _request: DispatchRequest) -> Result<(), String> {
        panic!("no_dispatch 不得派发")
    }
    async fn dispatch_interaction_response(
        &self,
        _thread_id: &str,
        _request_id: &str,
        _response: &serde_json::Value,
    ) -> Result<(), String> {
        Ok(())
    }
    async fn dispatch_stop(&self, _thread_id: &str, _pipeline_id: &str) -> Result<(), String> {
        Ok(())
    }
}

/// s1（registrar）执行期间向**运行中的本管道**写一个登记键；fed_reader 记录
/// 下一步投喂 state 里的该键。两条写道对照：
/// - `chat` 在场：经真实 chat handler 发 no_dispatch（review / task_submit 往运行中
///   任务管道登记子管道的同形路径）——落库后经托盘投递；
/// - `chat` 缺席：绕过投递面直接写 DB——只落库，不投托盘。
struct RegisteringInvoker {
    store: Arc<dyn StorageBackend>,
    chat: Option<Arc<crate::chat_send_handler::ChatSendHandler>>,
    pipeline_id: String,
    observed: Mutex<Vec<serde_json::Value>>,
}

#[async_trait::async_trait]
impl PluginInvoker for RegisteringInvoker {
    async fn invoke_pipeline_plugin<'a>(
        &self,
        plugin_id: &str,
        ctx: &PluginContext<'a>,
    ) -> Result<PluginResult, PluginError> {
        match plugin_id {
            "registrar" => {
                if let Some(chat) = &self.chat {
                    let res = chat
                        .handle(
                            "send_message",
                            json!({
                                "pipeline_id": self.pipeline_id,
                                "message": "登记复盘管道",
                                "user_id": REGISTRAR_USER,
                                "no_dispatch": true,
                                "state": {REGISTERED_KEY: "经 no_dispatch 登记"},
                            }),
                        )
                        .await;
                    assert!(res.is_ok(), "run 在飞时的 no_dispatch 登记应成功: {res:?}");
                } else {
                    self.store
                        .upsert_state_fields(
                            &self.pipeline_id,
                            &ctx.tenant.tenant_id,
                            json!({REGISTERED_KEY: "只写库"})
                                .as_object()
                                .expect("登记键对象"),
                        )
                        .await
                        .expect("直写库应成功");
                }
            }
            "fed_reader" => self.observed.lock().unwrap().push(
                ctx.state
                    .get(REGISTERED_KEY)
                    .cloned()
                    .unwrap_or(serde_json::Value::Null),
            ),
            _ => {}
        }
        Ok(PluginResult::default())
    }

    async fn invoke_tool(
        &self,
        _plugin_id: &str,
        _tool_name: &str,
        _inputs: &serde_json::Value,
    ) -> Result<ToolExecutionResult, PluginError> {
        Ok(ToolExecutionResult::success(serde_json::Value::Null))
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

/// 跑两步管道（s1 = registrar，s2 = fed_reader）并断言正常结束。
async fn run_registering_pipeline(
    sqlite: Arc<agentos_engine::SqliteStore>,
    invoker: Arc<RegisteringInvoker>,
    tenant: &str,
    pid: &str,
) {
    let root = std::env::temp_dir().join(format!("live_nd_{}", uuid::Uuid::new_v4().simple()));
    let _guard = crate::test_env::pin_user_root(&root);
    let name = format!("live_nd_{}", uuid::Uuid::new_v4().simple());
    write_two_step_config(&root, &name, "registrar");
    let mut state = AppState::new();
    state.store = Some(invoker.store.clone());
    state.invoker = Some(invoker.clone());
    state.project_root = Some(root.clone());
    state.db = Some(sqlite);
    state.manifests = Arc::new(tokio::sync::RwLock::new(vec![
        manifest("registrar"),
        manifest("fed_reader"),
    ]));

    let outcome = agentos_tenant::scope(
        TenantContext::new(tenant, "kernel"),
        process_via_engine(
            &state,
            &DispatchRequest {
                thread_id: "thread_live".to_string(),
                user_id: String::new(),
                pipeline_id: pid.to_string(),
                content: "跑一步".to_string(),
                client_message_id: String::new(),
                source: PendingInputSource::System,
                execution_context: None,
                state_overlay: None,
                pipeline_config_id: Some(name.clone()),
            },
            "agentos",
            "m_live",
        ),
    )
    .await;
    assert!(!outcome.failed, "run 应正常结束: {}", outcome.content);
}

/// 备齐 no_dispatch 的前提：目标管道的会话映射（坐标解析）与登记用户
/// （租户解析按库内真值，须与 run 同租户），再构造走真实 chat handler 的 invoker。
async fn registrar_setup(
    sqlite: Arc<agentos_engine::SqliteStore>,
    tenant: &str,
    pid: &str,
    via_chat: bool,
) -> RegisteringInvoker {
    let store: Arc<dyn StorageBackend> = sqlite.clone();
    store
        .link_pipeline_session(pid, "thread_live", tenant)
        .await
        .expect("会话映射");
    store
        .create_user(&agentos_core::types::UserRecord {
            user_id: REGISTRAR_USER.to_string(),
            username: "u-live-registrar".to_string(),
            password: String::new(),
            email: None,
            role: "user".to_string(),
            tenant_id: tenant.to_string(),
            created_at: "2026-11-25T00:00:00Z".to_string(),
            last_login_at: None,
            must_change_password: false,
        })
        .await
        .expect("登记用户");
    let chat = via_chat.then(|| {
        Arc::new(crate::chat_send_handler::ChatSendHandler::with_store(
            Arc::new(NoDispatchOnlyDispatcher),
            Some(store.clone()),
        ))
    });
    RegisteringInvoker {
        store,
        chat,
        pipeline_id: pid.to_string(),
        observed: Mutex::new(Vec::new()),
    }
}

async fn stored_field(
    store: &Arc<dyn StorageBackend>,
    tenant: &str,
    pid: &str,
) -> Option<serde_json::Value> {
    StorageBackend::load_pipeline_state(store.as_ref(), pid, tenant)
        .await
        .expect("state 查询成功")
        .remove(REGISTERED_KEY)
}

/// 运行中的管道，两步之间经 no_dispatch 登记 → 下一步投喂切片可见，DB 同值；
/// 派发返回即关窗。
#[tokio::test]
async fn process_via_engine_makes_in_flight_no_dispatch_visible_to_next_step() {
    let (tenant, pid) = coords("nodispatch");
    let sqlite = Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    let invoker = Arc::new(registrar_setup(sqlite.clone(), &tenant, &pid, true).await);
    let registry = agentos_session::pipeline_state_registry::global_registry();
    registry.get_or_init(
        &tenant,
        &pid,
        "thread_live",
        "agentos",
        json!({"pipeline_id": pid, "task.id": pid, "task.status": "running"}),
    );

    run_registering_pipeline(sqlite.clone(), invoker.clone(), &tenant, &pid).await;

    assert_eq!(
        *invoker.observed.lock().unwrap(),
        vec![json!("经 no_dispatch 登记")],
        "s1 执行期间的 no_dispatch 登记，s2 的投喂切片必须读到"
    );
    assert_eq!(
        stored_field(&invoker.store, &tenant, &pid).await,
        Some(json!("经 no_dispatch 登记")),
        "DB 侧与内存面同值"
    );
    let late = agentos_engine::live_writes::LiveWrite {
        fields: [(REGISTERED_KEY.to_string(), json!("迟到"))]
            .into_iter()
            .collect(),
        delete_keys: Vec::new(),
    };
    assert!(
        !agentos_engine::live_writes::push(&tenant, &pid, late),
        "派发返回即关窗：run 已不在飞，后续登记不进托盘"
    );
    registry.remove(&tenant, &pid);
}

/// 对照：只写库、不经投递面的写入对运行中工作态不可见（下一步投喂切片读
/// 不到），DB 侧照常落库——工作态只随托盘投递前进。
#[tokio::test]
async fn db_only_write_stays_invisible_to_the_running_pipeline() {
    let (tenant, pid) = coords("dbonly");
    let sqlite = Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    let invoker = Arc::new(registrar_setup(sqlite.clone(), &tenant, &pid, false).await);
    let registry = agentos_session::pipeline_state_registry::global_registry();
    registry.get_or_init(
        &tenant,
        &pid,
        "thread_live",
        "agentos",
        json!({"pipeline_id": pid, "task.id": pid, "task.status": "running"}),
    );

    run_registering_pipeline(sqlite.clone(), invoker.clone(), &tenant, &pid).await;

    assert_eq!(
        *invoker.observed.lock().unwrap(),
        vec![serde_json::Value::Null],
        "只写库不投托盘：下一步读不到"
    );
    assert_eq!(
        stored_field(&invoker.store, &tenant, &pid).await,
        Some(json!("只写库")),
        "DB 侧照常落库"
    );
    registry.remove(&tenant, &pid);
}
