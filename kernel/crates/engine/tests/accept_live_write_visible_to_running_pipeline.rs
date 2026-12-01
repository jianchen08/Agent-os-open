// @feature: FP-0.2.〇 管道引擎 | @vision: V3 可嵌入 | @ci: rust-test
//! 独立验收（任务书 C）：运行中管道的外部写信托盘。
//!
//! 两步循环管道 first → second。外部写入方任务在某个插件调用内被唤醒，其后
//! 第一个真正挂起点是步末的探针投影写（存储线程池往返）——该挂起点在本步
//! 步末并入之后、下一步起步之前，current_thread 运行时下写入确定地落在
//! 「两步之间」。无计时等待；写入落在哪一步由步轨迹的首触实录佐证。
//!
//! - 1) 两步之间经投递面写入 → 下一步插件读到新值；
//! - 2) 对照：同一键只写库、不经投递面 → 工作态不变；
//! - 4) 键删除形态（含同键先 upsert 后删）同样并入工作态；
//! - 另：窗口未开时投递被拒不并入；run 交回后才到的写入留在托盘不丢。

use std::collections::HashMap;
use std::path::Path;
use std::sync::atomic::{AtomicI32, Ordering};
use std::sync::{Arc, Mutex};

use agentos_core::traits::{PluginInvoker, StorageBackend};
use agentos_core::types::{
    LoopBody, PipelineConfig, PipelineStep, PluginContext, PluginError, PluginResult, StepLibrary,
    ToolExecutionResult,
};
use agentos_engine::compiler::compile_pipeline;
use agentos_engine::live_writes::{LiveWrite, LiveWriteWindow};
use agentos_engine::{PipelineExecutor, SqliteStore};
use async_trait::async_trait;
use serde_json::{json, Value};

const TENANT: &str = "tenant-accept-c";
const FIRST: &str = "first";
const SECOND: &str = "second";

/// 探针键：登记为 persistent_field，使每步步末（并入之后）必有一次投影写。
const PROBE_KEY: &str = "probe.tick";

/// 投影写放慢：保证写入方得到调度的那个挂起点一定真的挂起（写入方被唤醒
/// 后到挂起点之间主任务不抢跑），与计时无关。
const SLOW_PROBE_TRIGGER: &str = "CREATE TRIGGER slow_probe BEFORE UPDATE ON pipeline_state \
     WHEN NEW.field_key = 'probe.tick' \
     BEGIN \
       SELECT max(x) FROM ( \
         WITH RECURSIVE c(x) AS (VALUES(1) UNION ALL SELECT x + 1 FROM c WHERE x < 200000) \
         SELECT x FROM c); \
     END";

const WRITER_PENDING: i32 = 0;
const WRITER_DELIVERED: i32 = 1;
const WRITER_REFUSED: i32 = 2;
const WRITER_DB_ONLY: i32 = 3;

/// 两步之间发生的一次写入。
enum BetweenSteps {
    /// 经投递面（pipeline-state.update 落库后的投递同形）。
    Deliver(LiveWrite),
    /// 对照：同一键只写库，不经投递面。
    DbOnly { key: String, value: Value },
}

/// 外部写入方：被唤醒后执行一次动作，结果记在 outcome。
struct Writer {
    action: BetweenSteps,
    go: tokio::sync::Notify,
    outcome: AtomicI32,
}

impl Writer {
    fn delivering(write: LiveWrite) -> Arc<Self> {
        Arc::new(Self {
            action: BetweenSteps::Deliver(write),
            go: tokio::sync::Notify::new(),
            outcome: AtomicI32::new(WRITER_PENDING),
        })
    }

    fn db_only(key: &str, value: Value) -> Arc<Self> {
        Arc::new(Self {
            action: BetweenSteps::DbOnly {
                key: key.to_string(),
                value,
            },
            go: tokio::sync::Notify::new(),
            outcome: AtomicI32::new(WRITER_PENDING),
        })
    }

    fn outcome(&self) -> i32 {
        self.outcome.load(Ordering::SeqCst)
    }
}

async fn external_writer(store: Arc<SqliteStore>, writer: Arc<Writer>, pid: String) {
    writer.go.notified().await;
    let outcome = match &writer.action {
        BetweenSteps::Deliver(write) => {
            if agentos_engine::live_writes::push(TENANT, &pid, write.clone()) {
                WRITER_DELIVERED
            } else {
                WRITER_REFUSED
            }
        }
        BetweenSteps::DbOnly { key, value } => {
            StorageBackend::upsert_state_field(store.as_ref(), &pid, TENANT, key, value)
                .await
                .expect("只写库的对照写入");
            WRITER_DB_ONLY
        }
    };
    writer.outcome.store(outcome, Ordering::SeqCst);
}

/// 脚本化插件：记录每次调用所见的工作态；在指定调用处唤醒外部写入方（唤醒后
/// 不再挂起）；second 步第 2 次调用写 ended 收束（共两轮）。
struct ProbeInvoker {
    writer: Arc<Writer>,
    /// (插件, 第几次调用) 处唤醒外部写入方。
    signal_at: (&'static str, usize),
    calls: Mutex<HashMap<String, usize>>,
    /// (插件, 第几次调用, 所见 task.status；键缺席记 Null)。
    seen_status: Mutex<Vec<(String, usize, Value)>>,
    /// (插件, 第几次调用, 所见 task.error；None = 键缺席)。
    seen_error: Mutex<Vec<(String, usize, Option<Value>)>>,
}

impl ProbeInvoker {
    fn new(writer: Arc<Writer>, signal_at: (&'static str, usize)) -> Arc<Self> {
        Arc::new(Self {
            writer,
            signal_at,
            calls: Mutex::new(HashMap::new()),
            seen_status: Mutex::new(Vec::new()),
            seen_error: Mutex::new(Vec::new()),
        })
    }

    fn status_seen(&self, plugin: &str, call: usize) -> Value {
        self.seen_status
            .lock()
            .expect("seen_status lock")
            .iter()
            .find(|(p, n, _)| p == plugin && *n == call)
            .map(|(_, _, v)| v.clone())
            .expect("该次调用必须发生过")
    }

    fn error_seen(&self, plugin: &str, call: usize) -> Option<Value> {
        self.seen_error
            .lock()
            .expect("seen_error lock")
            .iter()
            .find(|(p, n, _)| p == plugin && *n == call)
            .and_then(|(_, _, v)| v.clone())
    }
}

#[async_trait]
impl PluginInvoker for ProbeInvoker {
    async fn invoke_pipeline_plugin<'a>(
        &self,
        plugin_id: &str,
        ctx: &PluginContext<'a>,
    ) -> Result<PluginResult, PluginError> {
        let call = {
            let mut calls = self.calls.lock().expect("calls lock");
            let n = calls.entry(plugin_id.to_string()).or_insert(0);
            *n += 1;
            *n
        };
        let status = ctx.state.get("task.status").cloned().unwrap_or(Value::Null);
        let error = ctx.state.get("task.error").cloned();
        self.seen_status.lock().expect("seen_status lock").push((
            plugin_id.to_string(),
            call,
            status,
        ));
        self.seen_error
            .lock()
            .expect("seen_error lock")
            .push((plugin_id.to_string(), call, error));
        if plugin_id == self.signal_at.0 && call == self.signal_at.1 {
            self.writer.go.notify_one();
        }
        let mut result = PluginResult::default();
        if plugin_id == SECOND && call >= 2 {
            result
                .state_updates
                .insert("ended".to_string(), json!(true));
        }
        Ok(result)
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

fn step(id: &str, plugin: &str) -> PipelineStep {
    PipelineStep {
        id: id.into(),
        when: None,
        steps: vec![plugin.into()],
        context: HashMap::new(),
        routes: vec![],
        loop_config: None,
    }
}

fn two_step_config() -> PipelineConfig {
    PipelineConfig {
        name: "accept_live_writes".into(),
        loop_bodies: vec![LoopBody {
            id: "main".into(),
            // 步 id 不得与插件 id 同名（同名会被编译器判成 composite 自引用）
            steps: vec![step("observe_first", FIRST), step("observe_second", SECOND)],
            while_cond: Some("True".into()),
            exit_routes: vec![],
            run_on_error: false,
        }],
        checkpoint: Default::default(),
        initial_state: HashMap::new(),
        max_rounds: None,
    }
}

/// 跑两轮 first → second。初始工作态：task.status=running + 探针键 + `extra`。
async fn run_two_rounds(
    store: Arc<SqliteStore>,
    invoker: Arc<ProbeInvoker>,
    pid: &str,
    extra: Value,
) -> Value {
    // 探针行预先在位：每次投影都走 UPDATE 路径（触发放慢）
    StorageBackend::upsert_state_field(store.as_ref(), pid, TENANT, PROBE_KEY, &json!(0))
        .await
        .expect("探针行预置");
    store
        .with_conn(|c| c.execute_batch(SLOW_PROBE_TRIGGER))
        .expect("建放慢触发器");
    let mut initial = json!({ "pipeline_id": pid, "task.status": "running" });
    initial
        .as_object_mut()
        .expect("初始工作态是对象")
        .insert(PROBE_KEY.to_string(), json!(0));
    if let (Some(obj), Some(extra)) = (initial.as_object_mut(), extra.as_object()) {
        for (k, v) in extra {
            obj.insert(k.clone(), v.clone());
        }
    }
    let executor = PipelineExecutor::new(
        Arc::clone(&invoker) as Arc<dyn PluginInvoker>,
        Path::new(".").to_path_buf(),
        agentos_core::types::TenantContext::new(TENANT, "s"),
        vec![FIRST.to_string(), SECOND.to_string()],
        store,
        "run-accept-c",
    )
    .with_persistent_fields([PROBE_KEY.to_string()]);
    let compiled = compile_pipeline(
        &two_step_config(),
        &StepLibrary::default(),
        executor.plugin_ids(),
    )
    .expect("compile ok");
    executor
        .run_compiled(&compiled, initial)
        .await
        .expect("run ok")
}

struct Harness {
    store: Arc<SqliteStore>,
    invoker: Arc<ProbeInvoker>,
    writer: Arc<Writer>,
    /// 只为持有：窗口随 Harness drop 才关。
    _window: Option<LiveWriteWindow>,
    writer_task: Option<tokio::task::JoinHandle<()>>,
}

/// 开窗 + 起外部写入方任务（写入在 first 步第 1 次调用内被唤醒）。
async fn harness_with_window(pid: &'static str, writer: Arc<Writer>) -> Harness {
    let window = LiveWriteWindow::open(TENANT, pid);
    Harness::spawn(pid, writer, Some(window), (FIRST, 1)).await
}

impl Harness {
    async fn spawn(
        pid: &'static str,
        writer: Arc<Writer>,
        window: Option<LiveWriteWindow>,
        signal_at: (&'static str, usize),
    ) -> Self {
        let store = Arc::new(SqliteStore::open_memory().expect("open memory db"));
        let invoker = ProbeInvoker::new(Arc::clone(&writer), signal_at);
        let writer_task = Some(tokio::spawn(external_writer(
            Arc::clone(&store),
            Arc::clone(&writer),
            pid.to_string(),
        )));
        Self {
            store,
            invoker,
            writer,
            _window: window,
            writer_task,
        }
    }

    /// 等写入方任务结束。不在此关窗：关窗会丢弃未并入的写入，托盘断言须在
    /// 此之前做；窗口随 Harness drop 才关。
    async fn join_writer(&mut self) {
        if let Some(task) = self.writer_task.take() {
            task.await.expect("写入方任务");
        }
    }

    fn status_seen(&self, plugin: &str, call: usize) -> Value {
        self.invoker.status_seen(plugin, call)
    }

    fn error_seen(&self, plugin: &str, call: usize) -> Option<Value> {
        self.invoker.error_seen(plugin, call)
    }

    /// 步轨迹里触及 `key` 的步（步轨迹的 plugin_id = 步 id，按落库序）。
    fn steps_whose_trace_touches(&self, pid: &str, key: &str) -> Vec<String> {
        self.store
            .with_conn(|c| {
                let mut stmt = c.prepare(
                    "SELECT plugin_id, patch_data FROM traces \
                     WHERE pipeline_id = ?1 ORDER BY seq",
                )?;
                let rows = stmt.query_map([pid], |r| {
                    Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
                })?;
                let mut touched = Vec::new();
                for row in rows {
                    let (step_id, patch) = row?;
                    let patch: Value = serde_json::from_str(&patch).unwrap_or(Value::Null);
                    if patch.get(key).is_some() {
                        touched.push(step_id);
                    }
                }
                Ok::<_, rusqlite::Error>(touched)
            })
            .expect("读步轨迹")
    }

    async fn db_scalar(&self, pid: &str, key: &str) -> Option<String> {
        StorageBackend::load_pipeline_state(self.store.as_ref(), pid, TENANT)
            .await
            .expect("表行读取")
            .get(key)
            .and_then(Value::as_str)
            .map(str::to_string)
    }
}

fn upsert(key: &str, value: Value) -> LiveWrite {
    LiveWrite {
        fields: [(key.to_string(), value)].into_iter().collect(),
        delete_keys: Vec::new(),
    }
}

/// 1) 两步之间经投递面写入 task.status=completed → 下一步插件读到新值，且
/// 首触实录落在下一步（起步并入），不是上一步顺手并的。
#[tokio::test]
async fn delivered_write_between_steps_is_visible_to_next_step() {
    const PID: &str = "pipe-accept-deliver";
    let mut h = harness_with_window(
        PID,
        Writer::delivering(upsert("task.status", json!("completed"))),
    )
    .await;

    let final_state =
        run_two_rounds(Arc::clone(&h.store), Arc::clone(&h.invoker), PID, json!({})).await;
    h.join_writer().await;

    assert_eq!(
        h.writer.outcome(),
        WRITER_DELIVERED,
        "run 在飞期间投递被接收"
    );
    assert_eq!(
        h.status_seen(FIRST, 1),
        json!("running"),
        "第一步读到起步时的值"
    );
    assert_eq!(
        h.status_seen(SECOND, 1),
        json!("completed"),
        "两步之间投递的写入：下一步插件读到新值"
    );
    assert_eq!(
        h.status_seen(FIRST, 2),
        json!("completed"),
        "并入后持续可见"
    );
    assert_eq!(h.status_seen(SECOND, 2), json!("completed"));
    assert_eq!(
        final_state.get("task.status"),
        Some(&json!("completed")),
        "收尾工作态带并入后的值"
    );
    assert_eq!(
        h.steps_whose_trace_touches(PID, "task.status"),
        vec!["observe_second".to_string()],
        "首触实录落在下一步（observe_second）：写入是在两步之间到达、由起步并入的"
    );
    assert!(
        agentos_engine::live_writes::drain(TENANT, PID).is_empty(),
        "托盘已取空"
    );
}

/// 2) 对照：同一键只写库、不经投递面 → 工作态不变（库里已是新值，工作态没有
/// 读库兜底）。
#[tokio::test]
async fn db_only_write_between_steps_leaves_working_state_untouched() {
    const PID: &str = "pipe-accept-db-only";
    let mut h = harness_with_window(PID, Writer::db_only("task.status", json!("completed"))).await;

    let final_state =
        run_two_rounds(Arc::clone(&h.store), Arc::clone(&h.invoker), PID, json!({})).await;
    h.join_writer().await;

    assert_eq!(h.writer.outcome(), WRITER_DB_ONLY, "对照写入已执行");
    assert_eq!(
        h.status_seen(SECOND, 1),
        json!("running"),
        "不经投递面：下一步插件读到的仍是工作态旧值"
    );
    assert_eq!(h.status_seen(FIRST, 2), json!("running"));
    assert_eq!(
        final_state.get("task.status"),
        Some(&json!("running")),
        "收尾工作态未被库里的值改写"
    );
    assert_eq!(
        h.db_scalar(PID, "task.status").await.as_deref(),
        Some("completed"),
        "前置成立：库里确实是新值"
    );
}

/// 4) 键删除形态：两步之间投递键删 → 下一步插件读不到该键。
#[tokio::test]
async fn delivered_key_deletion_between_steps_removes_key_from_working_state() {
    const PID: &str = "pipe-accept-delete";
    let write = LiveWrite {
        fields: serde_json::Map::new(),
        delete_keys: vec!["task.error".to_string()],
    };
    let mut h = harness_with_window(PID, Writer::delivering(write.clone())).await;

    let final_state = run_two_rounds(
        Arc::clone(&h.store),
        Arc::clone(&h.invoker),
        PID,
        json!({ "task.error": "boom" }),
    )
    .await;
    h.join_writer().await;

    assert_eq!(h.writer.outcome(), WRITER_DELIVERED);
    assert_eq!(
        h.error_seen(FIRST, 1),
        Some(json!("boom")),
        "第一步时键还在"
    );
    assert_eq!(
        h.error_seen(SECOND, 1),
        None,
        "两步之间投递的键删：下一步插件读不到该键"
    );
    assert_eq!(h.error_seen(FIRST, 2), None, "并入后持续缺席");
    assert!(final_state.get("task.error").is_none(), "收尾工作态无该键");
    assert_eq!(
        h.steps_whose_trace_touches(PID, "task.status"),
        Vec::<String>::new(),
        "对照：未触及的键不出现在任何步轨迹"
    );
    assert_eq!(
        agentos_engine::live_writes::drain(TENANT, PID),
        Vec::<LiveWrite>::new(),
        "托盘已取空"
    );
}

/// 4) 同一次写入里先 upsert 后删同键 → 以删除为准。
#[tokio::test]
async fn same_key_upsert_then_delete_in_one_write_ends_deleted() {
    const PID: &str = "pipe-accept-upsert-delete";
    let write = LiveWrite {
        fields: [("task.error".to_string(), json!("replaced"))]
            .into_iter()
            .collect(),
        delete_keys: vec!["task.error".to_string()],
    };
    let mut h = harness_with_window(PID, Writer::delivering(write)).await;

    let final_state = run_two_rounds(
        Arc::clone(&h.store),
        Arc::clone(&h.invoker),
        PID,
        json!({ "task.error": "boom" }),
    )
    .await;
    h.join_writer().await;

    assert_eq!(h.writer.outcome(), WRITER_DELIVERED);
    assert_eq!(h.error_seen(SECOND, 1), None, "删除为准，不残留替换值");
    assert!(final_state.get("task.error").is_none());
}

/// 窗口未开：投递被拒，工作态不变（无 run 在飞即不投）。
#[tokio::test]
async fn delivery_without_open_window_is_refused_and_invisible() {
    const PID: &str = "pipe-accept-closed";
    let mut h = Harness::spawn(
        PID,
        Writer::delivering(upsert("task.status", json!("completed"))),
        None,
        (FIRST, 1),
    )
    .await;

    let final_state =
        run_two_rounds(Arc::clone(&h.store), Arc::clone(&h.invoker), PID, json!({})).await;
    h.join_writer().await;

    assert_eq!(h.writer.outcome(), WRITER_REFUSED, "未开窗投递返回 false");
    assert_eq!(h.status_seen(SECOND, 1), json!("running"));
    assert_eq!(final_state.get("task.status"), Some(&json!("running")));
    assert!(
        agentos_engine::live_writes::drain(TENANT, PID).is_empty(),
        "被拒的写入不缓存"
    );
}

/// run 交回后才到的写入不丢：末步之后没有步骤边界，写入留在托盘等编排方收尾
/// 并入（收尾工作态不带它）。
#[tokio::test]
async fn write_arriving_after_last_step_stays_in_tray_for_orchestrator() {
    const PID: &str = "pipe-accept-late";
    let write = upsert("task.status", json!("completed"));
    let mut h = Harness::spawn(
        PID,
        Writer::delivering(write.clone()),
        Some(LiveWriteWindow::open(TENANT, PID)),
        (SECOND, 2),
    )
    .await;

    let final_state =
        run_two_rounds(Arc::clone(&h.store), Arc::clone(&h.invoker), PID, json!({})).await;
    h.join_writer().await;

    assert_eq!(h.writer.outcome(), WRITER_DELIVERED);
    assert_eq!(
        final_state.get("task.status"),
        Some(&json!("running")),
        "收尾工作态不带 run 交回后才到的写入"
    );
    assert_eq!(
        agentos_engine::live_writes::drain(TENANT, PID),
        vec![write],
        "写入留在托盘，取走恰一次"
    );
}
