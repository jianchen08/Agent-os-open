// @feature: FP-0.2.〇 管道引擎与插件执行模型 | @ci: rust-test
//! 外部写信托盘并入工作态：步边界可见性 / 体出口路由 / 步门 / 轨迹与投影 /
//! 引擎独占键 / 并行 for-each（父步边界统一并入）。

use super::*;
use crate::live_writes::{LiveWrite, LiveWriteWindow};
use agentos_core::types::{RouteAction, RouteNext};

const TENANT: &str = "tenant_live_writes";

fn unique_pid(tag: &str) -> String {
    format!("pipe_lw_{tag}_{}", uuid::Uuid::new_v4().simple())
}

/// 投喂 state 的观测快照：终态相关键 + 运行坐标 + 消息队列 + 全部 `ext.` 键。
fn observe(state: &serde_json::Value) -> serde_json::Value {
    let mut snapshot = serde_json::Map::new();
    for key in ["task.status", "task.error", "pipeline_id", "messages"] {
        let value = state.get(key).cloned().unwrap_or(serde_json::Value::Null);
        snapshot.insert(key.to_string(), value);
    }
    if let Some(obj) = state.as_object() {
        for (key, value) in obj {
            if key.starts_with("ext.") {
                snapshot.insert(key.clone(), value.clone());
            }
        }
    }
    serde_json::Value::Object(snapshot)
}

/// `ext_writer`：可选的一次性写入（`write`，取走即不再投）+ 可选的逐调用
/// 写入（`per_call`：每次调用投一条 `ext.call.<序号>`）。全部插件调用记录
/// 当时投喂 state 的观测快照。
struct LiveWriteInvoker {
    pipeline_id: String,
    write: Mutex<Option<LiveWrite>>,
    per_call: bool,
    writer_calls: AtomicUsize,
    observed: Mutex<Vec<(String, serde_json::Value)>>,
}

impl LiveWriteInvoker {
    fn new(pipeline_id: &str, write: Option<LiveWrite>) -> Self {
        Self {
            pipeline_id: pipeline_id.to_string(),
            write: Mutex::new(write),
            per_call: false,
            writer_calls: AtomicUsize::new(0),
            observed: Mutex::new(Vec::new()),
        }
    }

    fn per_call(pipeline_id: &str) -> Self {
        Self {
            per_call: true,
            ..Self::new(pipeline_id, None)
        }
    }

    fn observed_for(&self, plugin_id: &str) -> Vec<serde_json::Value> {
        self.observed
            .lock()
            .unwrap()
            .iter()
            .filter(|(id, _)| id == plugin_id)
            .map(|(_, snapshot)| snapshot.clone())
            .collect()
    }
}

#[async_trait]
impl PluginInvoker for LiveWriteInvoker {
    async fn invoke_pipeline_plugin<'a>(
        &self,
        plugin_id: &str,
        ctx: &PluginContext<'a>,
    ) -> Result<PluginResult, PluginError> {
        self.observed
            .lock()
            .unwrap()
            .push((plugin_id.to_string(), observe(ctx.state)));
        if plugin_id != "ext_writer" {
            return Ok(PluginResult::default());
        }
        let one_shot = self.write.lock().unwrap().take();
        if let Some(write) = one_shot {
            assert!(
                crate::live_writes::push(TENANT, &self.pipeline_id, write),
                "run 进行中信箱必须开着"
            );
        }
        if self.per_call {
            let n = self.writer_calls.fetch_add(1, Ordering::SeqCst) + 1;
            let mut fields = serde_json::Map::new();
            fields.insert(format!("ext.call.{n}"), json!(true));
            let write = LiveWrite {
                fields,
                delete_keys: Vec::new(),
            };
            assert!(crate::live_writes::push(TENANT, &self.pipeline_id, write));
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

fn step(id: &str, item: StepItem) -> PipelineStep {
    PipelineStep {
        id: id.to_string(),
        steps: vec![item],
        when: None,
        context: HashMap::new(),
        routes: vec![],
        loop_config: None,
    }
}

fn end_when_completed() -> Route {
    Route {
        when: "task.status == 'completed'".into(),
        then: RouteAction {
            next: RouteNext::End,
            set: HashMap::new(),
        },
    }
}

fn initial_state(pid: &str) -> serde_json::Value {
    json!({
        "pipeline_id": pid,
        "task.id": pid,
        "task.status": "running",
        "task.error": "boom",
    })
}

fn compile(
    executor: &PipelineExecutor,
    config: &PipelineConfig,
) -> crate::compiler::CompiledPipeline {
    compile_pipeline(config, &StepLibrary::default(), executor.plugin_ids())
        .expect("compile should succeed")
}

fn upsert(k: &str, v: &str) -> LiveWrite {
    let mut fields = serde_json::Map::new();
    fields.insert(k.to_string(), json!(v));
    LiveWrite {
        fields,
        delete_keys: Vec::new(),
    }
}

fn single_body(steps: Vec<PipelineStep>) -> PipelineConfig {
    PipelineConfig {
        name: "live".into(),
        loop_bodies: vec![LoopBody {
            id: "main".into(),
            steps,
            while_cond: None,
            exit_routes: vec![],
            run_on_error: false,
        }],
        checkpoint: Default::default(),
        initial_state: HashMap::new(),
        max_rounds: None,
    }
}

/// 循环体（`while: 'True'`）：s1 = ext_writer，s2 = reader。每迭代的收束走
/// 步骤级路由（生产 post 步的 `next:` 即此形态）：s2 步末 task.status 为
/// completed 即 end。执行器轮数上限由用例设 3（对照组靠它收场）。
fn looping_config() -> PipelineConfig {
    let reader = PipelineStep {
        routes: vec![end_when_completed()],
        ..step("s2", StepItem::Bare("reader".into()))
    };
    PipelineConfig {
        name: "live_loop".into(),
        loop_bodies: vec![LoopBody {
            id: "main".into(),
            steps: vec![step("s1", StepItem::Bare("ext_writer".into())), reader],
            while_cond: Some("True".into()),
            exit_routes: vec![],
            run_on_error: false,
        }],
        checkpoint: Default::default(),
        initial_state: HashMap::new(),
        max_rounds: None,
    }
}

fn plugin_ids() -> [String; 2] {
    ["ext_writer", "reader"].map(String::from)
}

fn null_executor(invoker: Arc<LiveWriteInvoker>) -> PipelineExecutor {
    PipelineExecutor::new(
        invoker,
        PathBuf::from("."),
        TenantContext::new(TENANT, "s"),
        plugin_ids(),
        Arc::new(NullStorage::default()),
        "run_live",
    )
}

/// 步内到达的外部写入：同迭代下一步即读到，下一步的步骤级路由同迭代收束，
/// 终态随 final_state 交回。对照组（不投递）读不到、路由不命中、耗尽轮数。
#[tokio::test]
async fn write_during_step_is_fed_to_next_step_and_ends_loop_same_iteration() {
    for (tag, write, expect_ok) in [
        ("fed", Some(upsert("task.status", "completed")), true),
        ("ctrl", None, false),
    ] {
        let pid = unique_pid(tag);
        let invoker = Arc::new(LiveWriteInvoker::new(&pid, write));
        let executor = null_executor(invoker.clone()).with_max_rounds(3);
        let compiled = compile(&executor, &looping_config());
        let _window = LiveWriteWindow::open(TENANT, &pid);

        let outcome = executor.run_compiled(&compiled, initial_state(&pid)).await;

        let reader = invoker.observed_for("reader");
        if expect_ok {
            let final_state = outcome.expect("外部终态当轮收束，run 应正常结束");
            let before = json!({
                "pipeline_id": pid,
                "task.status": "running",
                "task.error": "boom",
                "messages": null,
            });
            let after = json!({
                "pipeline_id": pid,
                "task.status": "completed",
                "task.error": "boom",
                "messages": null,
            });
            assert_eq!(invoker.observed_for("ext_writer"), vec![before]);
            assert_eq!(
                reader,
                vec![after],
                "写入落在 s1 执行期间：同迭代的 s2 投喂切片必须读到"
            );
            assert_eq!(final_state["task.status"], "completed");
        } else {
            assert!(
                outcome.is_err(),
                "对照组无终态：耗尽轮数上限（3）后 run 报错收场"
            );
            assert_eq!(reader.len(), 3, "对照组跑满轮数上限");
            assert!(
                reader
                    .iter()
                    .all(|snapshot| snapshot["task.status"] == "running"),
                "对照组全程读不到终态: {reader:?}"
            );
        }
    }
}

/// 写入落在带路由的那一步自己的执行期间（其后同迭代无其它步骤）：步末并入
/// 先于步路由求值，路由同迭代命中，不等下一轮的终态判定插件。
#[tokio::test]
async fn write_in_routed_step_is_visible_to_its_own_step_routes() {
    let pid = unique_pid("route");
    let write = upsert("task.status", "completed");
    let invoker = Arc::new(LiveWriteInvoker::new(&pid, Some(write)));
    let executor = null_executor(invoker.clone());
    let mut config = looping_config();
    let routed = PipelineStep {
        routes: vec![end_when_completed()],
        ..step("s1", StepItem::Bare("ext_writer".into()))
    };
    config.loop_bodies[0].steps = vec![routed];
    let compiled = compile(&executor, &config);
    let _window = LiveWriteWindow::open(TENANT, &pid);

    let final_state = executor
        .run_compiled(&compiled, initial_state(&pid))
        .await
        .expect("步路由同迭代命中，run 应正常结束");

    assert_eq!(
        invoker.observed_for("ext_writer").len(),
        1,
        "路由命中后不再起下一轮"
    );
    assert_eq!(final_state["task.status"], "completed");
}

/// 步门求值前并入：s1 写入，带 `when` 门的 s2 同迭代放行；对照组整步跳过。
#[tokio::test]
async fn write_during_step_satisfies_next_step_gate() {
    for (tag, write, expect_ran) in [
        ("gate", Some(upsert("task.status", "completed")), true),
        ("gate_ctrl", None, false),
    ] {
        let pid = unique_pid(tag);
        let invoker = Arc::new(LiveWriteInvoker::new(&pid, write));
        let executor = null_executor(invoker.clone());
        let config = single_body(vec![
            step("s1", StepItem::Bare("ext_writer".into())),
            step(
                "s2",
                StepItem::Gated {
                    name: "reader".into(),
                    when: Some("task.status == 'completed'".into()),
                    inputs: HashMap::new(),
                },
            ),
        ]);
        let compiled = compile(&executor, &config);
        let _window = LiveWriteWindow::open(TENANT, &pid);

        executor
            .run_compiled(&compiled, initial_state(&pid))
            .await
            .expect("单次体 run 应正常结束");

        let reader = invoker.observed_for("reader");
        if expect_ran {
            assert_eq!(reader.len(), 1, "门在并入之后求值：同迭代放行且仅执行一次");
            assert_eq!(reader[0]["task.status"], "completed");
        } else {
            assert!(reader.is_empty(), "对照组门为假：整步跳过");
        }
    }
}

/// 键删与引擎独占键：`task.error` 被外部真删；`pipeline_id` / `messages` 的
/// 外部写入不并入工作态，同批其余键照常并入。
#[tokio::test]
async fn delete_reaches_working_state_while_engine_owned_keys_are_refused() {
    let pid = unique_pid("owned");
    let mut live = upsert("task.status", "completed");
    live.fields
        .insert("pipeline_id".to_string(), json!("other-pipeline"));
    live.fields.insert(
        "messages".to_string(),
        json!([{"role": "user", "content": "forged"}]),
    );
    live.delete_keys.push("task.error".to_string());
    live.delete_keys.push("pipeline_id".to_string());
    let invoker = Arc::new(LiveWriteInvoker::new(&pid, Some(live)));
    let executor = null_executor(invoker.clone());
    let config = single_body(vec![
        step("s1", StepItem::Bare("ext_writer".into())),
        step("s2", StepItem::Bare("reader".into())),
    ]);
    let compiled = compile(&executor, &config);
    let _window = LiveWriteWindow::open(TENANT, &pid);

    let final_state = executor
        .run_compiled(&compiled, initial_state(&pid))
        .await
        .expect("单次体 run 应正常结束");

    let expected = json!({
        "pipeline_id": pid,
        "task.status": "completed",
        "task.error": null,
        "messages": null,
    });
    assert_eq!(
        invoker.observed_for("reader"),
        vec![expected],
        "运行坐标不被改写、消息队列不被裸替换、被删键从投喂切片消失"
    );
    assert_eq!(final_state["pipeline_id"], pid);
    assert!(final_state.get("task.error").is_none());
}

/// 真实 SqliteStore：并入的写入进当步轨迹（凡变更必可追溯），且步后投影
/// 写出的是并入后的新值（不把陈旧值回写覆盖 DB）。
#[tokio::test]
async fn applied_write_is_traced_in_step_and_projected_after_merge() {
    let pid = unique_pid("store");
    let write = upsert("task.status", "completed");
    let invoker = Arc::new(LiveWriteInvoker::new(&pid, Some(write)));
    let sqlite = Arc::new(crate::SqliteStore::open_memory().expect("open_memory"));
    let executor = PipelineExecutor::new(
        invoker.clone(),
        PathBuf::from("."),
        TenantContext::new(TENANT, "s"),
        plugin_ids(),
        sqlite.clone(),
        "run_live_store",
    )
    .with_persistent_fields(["task.status"].map(String::from));
    let compiled = compile(&executor, &looping_config());
    let _window = LiveWriteWindow::open(TENANT, &pid);

    // 轨迹行按调用方租户作用域落库（与生产派发同形）：run 须在租户 scope 内。
    let tenant = TenantContext::new(TENANT, "s");
    let run = executor.run_compiled(&compiled, initial_state(&pid));
    agentos_tenant::scope(tenant, run)
        .await
        .expect("外部终态当轮收束");

    let traces = StorageBackend::get_step_traces_by_pipeline(sqlite.as_ref(), &pid, TENANT)
        .await
        .expect("traces 查询成功");
    let s1_diffs: Vec<&serde_json::Value> = traces
        .iter()
        .filter(|entry| entry.plugin_id == "s1")
        .map(|entry| &entry.patch_data)
        .collect();
    assert!(
        s1_diffs
            .iter()
            .any(|diff| diff["task.status"] == "completed"),
        "外部写入并入 s1 窗口，须见于 s1 轨迹: {s1_diffs:?}"
    );
    let projected = StorageBackend::load_pipeline_state(sqlite.as_ref(), &pid, TENANT)
        .await
        .expect("state 查询成功");
    assert_eq!(
        projected.get("task.status"),
        Some(&json!("completed")),
        "步后投影写并入后的值"
    );
}

/// 并行 for-each：迭代执行器不各自并入，各迭代投递的写入由父执行器在该步
/// 边界统一并入——下一步的投喂切片同时读到全部迭代的写入。
#[tokio::test]
async fn for_each_iteration_writes_merge_at_parent_step_boundary() {
    let pid = unique_pid("foreach");
    let invoker = Arc::new(LiveWriteInvoker::per_call(&pid));
    let executor = PipelineExecutor::new(
        invoker.clone(),
        PathBuf::from("."),
        TenantContext::new(TENANT, "s"),
        plugin_ids(),
        Arc::new(NullStorage::default()),
        "run_live_foreach",
    );
    let mut for_each = step("batch", StepItem::Bare("ext_writer".into()));
    for_each.loop_config = Some(LoopConfig {
        enabled: true,
        max_iterations: -1,
        over: Some("state.items".into()),
        as_iter: Some("item".into()),
        ..Default::default()
    });
    let config = single_body(vec![
        for_each,
        step("after", StepItem::Bare("reader".into())),
    ]);
    let compiled = compile(&executor, &config);
    let _window = LiveWriteWindow::open(TENANT, &pid);

    let initial = json!({"pipeline_id": pid, "items": ["a", "b", "c"]});
    let final_state = executor
        .run_compiled(&compiled, initial)
        .await
        .expect("单次体 run 应正常结束");

    assert_eq!(
        invoker.observed_for("ext_writer").len(),
        3,
        "三个元素各一次迭代"
    );
    let reader = invoker.observed_for("reader");
    assert_eq!(reader.len(), 1);
    for n in 1..=3 {
        let key = format!("ext.call.{n}");
        assert_eq!(
            final_state[&key],
            json!(true),
            "第 {n} 条迭代写入并入工作态"
        );
        assert_eq!(reader[0][&key], json!(true), "下一步投喂切片读到第 {n} 条");
    }
}

/// 迭代执行器不并入（父步边界统一并入）：depth > 0 的执行器直调并入入口是
/// 幂等空转——信箱不被消费，写入留待父边界。
#[test]
fn iteration_executor_leaves_mailbox_untouched() {
    let pid = unique_pid("depth");
    let mut executor = null_executor(Arc::new(LiveWriteInvoker::new(&pid, None)));
    executor.iteration_depth = 1;
    let _window = LiveWriteWindow::open(TENANT, &pid);
    assert!(crate::live_writes::push(
        TENANT,
        &pid,
        upsert("ext.depth", "v")
    ));

    let mut state = json!({ "pipeline_id": pid });
    executor.apply_live_writes(&mut state);

    assert!(state.get("ext.depth").is_none(), "迭代执行器不并入工作态");
    assert_eq!(
        crate::live_writes::drain(TENANT, &pid).len(),
        1,
        "信箱未被消费：写入留待父执行器在步边界并入"
    );
}

/// 并入观测日志是 debug! 级：字段求值只在订阅户开启时发生。挂最小 DEBUG
/// 订阅户直调并入入口——日志字段求值路径被执行，并入语义不受订阅户影响。
#[test]
fn merge_log_fields_evaluate_under_debug_subscriber() {
    struct DebugOn;
    impl tracing::Subscriber for DebugOn {
        fn enabled(&self, _meta: &tracing::Metadata<'_>) -> bool {
            true
        }
        fn new_span(&self, _span: &tracing::span::Attributes<'_>) -> tracing::span::Id {
            tracing::span::Id::from_u64(1)
        }
        fn record(&self, _span: &tracing::span::Id, _values: &tracing::span::Record<'_>) {}
        fn record_follows_from(&self, _span: &tracing::span::Id, _follows: &tracing::span::Id) {}
        fn event(&self, _event: &tracing::Event<'_>) {}
        fn enter(&self, _id: &tracing::span::Id) {}
        fn exit(&self, _id: &tracing::span::Id) {}
    }

    let pid = unique_pid("log");
    let executor = null_executor(Arc::new(LiveWriteInvoker::new(&pid, None)));
    let _window = LiveWriteWindow::open(TENANT, &pid);
    assert!(crate::live_writes::push(
        TENANT,
        &pid,
        upsert("ext.log", "v")
    ));

    let mut state = json!({ "pipeline_id": pid });
    tracing::subscriber::with_default(DebugOn, || executor.apply_live_writes(&mut state));

    assert_eq!(state["ext.log"], json!("v"), "并入语义不受订阅户影响");
    assert!(
        crate::live_writes::drain(TENANT, &pid).is_empty(),
        "并入入口已取空信箱"
    );
}
