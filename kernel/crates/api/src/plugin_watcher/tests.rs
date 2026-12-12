// @feature: FP-0.2.一 插件协议 | @ci: rust-test
// 由 plugin_watcher.rs 的主 #[cfg(test)] 测试块体平移而来（保留私有项访问）。

use super::*;
use agentos_core::traits::{CapabilityRegistry, HookContext, LifecycleHook};
use agentos_core::types::{PluginContext, PluginResult, ToolExecutionResult};
use async_trait::async_trait;
use serde_json::json;

/// 用 JSON 反序列化构造测试 manifest（省去手写全部字段；未给字段走 serde default）。
fn mk_manifest(id: &str, plugin_type: &str, tools: &[&str], http: bool) -> PluginManifest {
    let tools_json: Vec<_> = tools
        .iter()
        .map(|t| json!({ "name": t, "description": t }))
        .collect();
    let caps = if tools.is_empty() {
        json!({})
    } else {
        json!({ "tools": tools_json })
    };
    let http_eps = if http {
        json!([{
            "route_id": "r", "method": "GET",
            "path": format!("/ext/{}/foo", id),
            "auth": "none", "handler_capability": "http.handle",
        }])
    } else {
        json!([])
    };
    let v = json!({
        "id": id, "name": id, "version": "1.0.0",
        "plugin_type": plugin_type, "language": "rust",
        "host_type": "sidecar", "entry": "x",
        "capabilities": caps,
        "http_endpoints": http_eps,
    });
    serde_json::from_value(v).expect("valid manifest")
}

/// 构造 light 合宿成员 manifest（host_group="light"，模拟被装箱进 group:light:N）。
fn mk_manifest_light(id: &str, tools: &[&str]) -> PluginManifest {
    let mut m = mk_manifest(id, "tool", tools, false);
    m.host_group = Some("light".to_string());
    m
}

/// 测试用 PluginInvoker：仅 discover_new_plugins / list_plugin_tools 有意义，
/// 其余方法不可达。（仿 invoker.rs 的 MockLoader 风格手写，仓库无 mockall。）
struct MockInvoker {
    manifests: Vec<PluginManifest>,
    fail: bool,
    /// G2：list_plugin_tools 的可编程响应（plugin_id → tools/list 原始 JSON）。
    /// 缺省 = 返回空工具列表（等价"声明有实际无"——测试中显式给）。
    list_tools: std::collections::HashMap<String, serde_json::Value>,
    /// 置 true 时 list_plugin_tools 返回错误（模拟 spawn/上报失败）。
    list_tools_fail: bool,
    /// 置 true 时 list_plugin_tools 返回 venv 解释器缺失错误（模拟首启
    /// uv_provision 插件供给未完成；code/message 与 invoker 实产错误同字面量）。
    venv_missing_fail: bool,
    /// 按 id 观测失败（boot 扇出失败隔离测试：只对这些 id 返回 Err）。
    fail_ids: std::collections::HashSet<String>,
    /// list_plugin_tools 应答前注入延迟 ms（boot 扇出并行时序测试；0 = 不延迟）。
    delay_ms: u64,
    /// 前 N 次调用失败后恢复成功（模拟瞬态观测失败，测重试路径）。
    list_tools_fail_times: usize,
    /// list_plugin_tools 调用计数（断言重试次数）。
    list_calls: std::sync::atomic::AtomicUsize,
    /// 置 true 时 invoke_tool 返回 Err（模拟冒烟调用异常）。
    invoke_tool_fail: bool,
    /// 冒烟 invoke_tool 的调用计数（断言未声明 smoke 的工具不被冒烟）。
    invoke_calls: std::sync::atomic::AtomicUsize,
    /// B15-R1：force_unload（宿主驱逐）调用记录（plugin_id 按序）——watcher
    /// 检测到代码变更后"驱逐宿主"这一可观察副作用的落点。
    force_unloads: std::sync::Mutex<Vec<String>>,
    /// K1：可编程内容指纹（plugin_id → 指纹）。缺省 = 不支持（`None`，不进
    /// 账本）；测试据此模拟"源码面字节未变/已变"。
    content_fingerprints: std::collections::HashMap<String, u64>,
}

#[async_trait]
impl PluginInvoker for MockInvoker {
    async fn invoke_pipeline_plugin<'a>(
        &self,
        _plugin_id: &str,
        _ctx: &PluginContext<'a>,
    ) -> Result<PluginResult, PluginError> {
        unimplemented!("sync 不走 invoke 路径")
    }
    async fn invoke_tool(
        &self,
        _plugin_id: &str,
        _tool_name: &str,
        _inputs: &serde_json::Value,
    ) -> Result<ToolExecutionResult, PluginError> {
        self.invoke_calls
            .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        if self.invoke_tool_fail {
            return Err(PluginError {
                message: "invoke_tool boom".into(),
                code: None,
                source: None,
            });
        }
        Ok(ToolExecutionResult::success(serde_json::json!({})))
    }
    async fn send_lifecycle_hook(
        &self,
        _plugin_id: &str,
        _hook: LifecycleHook,
        _context: &HookContext,
    ) -> Result<(), PluginError> {
        unimplemented!("sync 不走 hook 路径")
    }
    async fn discover_new_plugins(&self) -> Result<Vec<PluginManifest>, PluginError> {
        if self.fail {
            Err(PluginError {
                message: "discover boom".into(),
                code: None,
                source: None,
            })
        } else {
            Ok(self.manifests.clone())
        }
    }
    async fn list_plugin_tools(&self, plugin_id: &str) -> Result<serde_json::Value, PluginError> {
        let calls = self
            .list_calls
            .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        if self.delay_ms > 0 {
            tokio::time::sleep(std::time::Duration::from_millis(self.delay_ms)).await;
        }
        if self.venv_missing_fail {
            return Err(PluginError {
                message: format!(
                    "插件 {plugin_id} 的 venv 解释器缺失（插件目录 /tmp/p 的 \
                     .venv/Scripts/python.exe 与 .venv/bin/python 均不存在）"
                ),
                code: Some("VENV_INTERPRETER_MISSING".to_string()),
                source: Some("plugin-invoker".to_string()),
            });
        }
        if self.list_tools_fail
            || self.fail_ids.contains(plugin_id)
            || calls < self.list_tools_fail_times
        {
            return Err(PluginError {
                message: "list_tools boom".into(),
                code: None,
                source: None,
            });
        }
        Ok(self
            .list_tools
            .get(plugin_id)
            .cloned()
            .unwrap_or(serde_json::json!({ "tools": [] })))
    }
    async fn force_unload(&self, plugin_id: &str) -> Result<(), PluginError> {
        self.force_unloads
            .lock()
            .unwrap()
            .push(plugin_id.to_string());
        Ok(())
    }
    fn plugin_content_fingerprint(&self, manifest: &PluginManifest) -> Option<u64> {
        self.content_fingerprints.get(&manifest.id).copied()
    }
}

impl MockInvoker {
    /// 构造并**自动回填与 manifest 一致的上报**（G2 默认一致——漂移场景测试
    /// 再显式覆盖 `list_tools` 或置 `list_tools_fail`）。
    fn new(manifests: Vec<PluginManifest>) -> Self {
        let mut list_tools = std::collections::HashMap::new();
        for m in &manifests {
            list_tools.insert(
                m.id.clone(),
                json!({ "tools": m.capabilities.tools.iter().map(|t| {
                        json!({"name": t.name, "description": t.description})
                    }).collect::<Vec<_>>() }),
            );
        }
        Self {
            manifests,
            fail: false,
            list_tools,
            list_tools_fail: false,
            venv_missing_fail: false,
            fail_ids: std::collections::HashSet::new(),
            delay_ms: 0,
            list_tools_fail_times: 0,
            list_calls: std::sync::atomic::AtomicUsize::new(0),
            invoke_tool_fail: false,
            invoke_calls: std::sync::atomic::AtomicUsize::new(0),
            force_unloads: std::sync::Mutex::new(Vec::new()),
            content_fingerprints: std::collections::HashMap::new(),
        }
    }
}

#[tokio::test]
async fn sync_once_discovers_and_applies() {
    let invoker = MockInvoker::new(vec![
        mk_manifest("a", "tool", &["ta"], false),
        mk_manifest("b", "tool", &["tb"], false),
    ]);
    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    let mut known = HashSet::new();
    let report = sync_once_with_store(
        &invoker,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert_eq!(report.new_plugin_ids.len(), 2);
    assert_eq!(report.tools_registered, 2);
    assert_eq!(known.len(), 2);
    assert_eq!(registry_arc.list_tools().len(), 2);
}

#[tokio::test]
async fn sync_once_idempotent_across_calls() {
    let invoker = MockInvoker::new(vec![mk_manifest("a", "tool", &["ta"], false)]);
    let scopes = PluginScopeRegistry::new();
    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let mut known = HashSet::new();
    let first = sync_once_with_store(
        &invoker,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert_eq!(first.tools_registered, 1);
    let second = sync_once_with_store(
        &invoker,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert!(second.is_empty());
}

#[tokio::test]
async fn sync_once_propagates_discover_error() {
    let invoker = MockInvoker {
        manifests: vec![],
        fail: true,
        list_tools: std::collections::HashMap::new(),
        list_tools_fail: false,
        venv_missing_fail: false,
        fail_ids: std::collections::HashSet::new(),
        delay_ms: 0,
        list_tools_fail_times: 0,
        list_calls: std::sync::atomic::AtomicUsize::new(0),
        invoke_tool_fail: false,
        invoke_calls: std::sync::atomic::AtomicUsize::new(0),
        force_unloads: std::sync::Mutex::new(Vec::new()),
        content_fingerprints: std::collections::HashMap::new(),
    };
    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    let mut known = HashSet::new();
    let err = sync_once_with_store(
        &invoker,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap_err();
    assert!(err.message.contains("boom"));
    assert!(known.is_empty());
    assert!(registry_arc.list_tools().is_empty());
}

#[test]
fn apply_empty_manifests_noop() {
    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    let mut known = HashSet::new();
    let report = apply_discovered_plugins(&[], &mut known, &registry_arc, &scopes);
    assert!(report.new_plugin_ids.is_empty());
    assert_eq!(report.tools_registered, 0);
    assert_eq!(report.http_routes_registered, 0);
    assert!(known.is_empty());
    assert!(registry_arc.list_tools().is_empty());
}

#[test]
fn apply_registers_new_tool_plugin_and_updates_known() {
    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    let mut known = HashSet::new();
    let m = mk_manifest("p1", "tool", &["t1", "t2"], false);
    let report =
        apply_discovered_plugins(std::slice::from_ref(&m), &mut known, &registry_arc, &scopes);
    assert_eq!(report.new_plugin_ids, vec!["p1".to_string()]);
    assert_eq!(report.tools_registered, 2);
    assert!(known.contains("p1"));
    let p1_tools: Vec<_> = registry_arc
        .list_tools()
        .into_iter()
        .filter(|t| t.plugin_id == "p1")
        .collect();
    assert_eq!(p1_tools.len(), 2);
}

#[test]
fn apply_is_idempotent() {
    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    let mut known = HashSet::new();
    let m = mk_manifest("p1", "tool", &["t1"], false);
    let first =
        apply_discovered_plugins(std::slice::from_ref(&m), &mut known, &registry_arc, &scopes);
    assert_eq!(first.tools_registered, 1);
    // 第二次：p1 已知，应跳过。
    let second =
        apply_discovered_plugins(std::slice::from_ref(&m), &mut known, &registry_arc, &scopes);
    assert!(second.new_plugin_ids.is_empty());
    assert_eq!(second.tools_registered, 0);
}

#[test]
fn apply_skips_known_plugin() {
    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    let mut known = HashSet::from(["p1".to_string()]);
    let m = mk_manifest("p1", "tool", &["t1"], false);
    let report =
        apply_discovered_plugins(std::slice::from_ref(&m), &mut known, &registry_arc, &scopes);
    assert!(report.new_plugin_ids.is_empty());
    assert_eq!(report.tools_registered, 0);
    assert!(registry_arc.list_tools().is_empty());
}

#[test]
fn apply_registers_http_endpoints_for_new_plugin() {
    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    let mut known = HashSet::new();
    let m = mk_manifest("p1", "tool", &["t1"], true); // 带 /ext/p1/foo GET
    let report =
        apply_discovered_plugins(std::slice::from_ref(&m), &mut known, &registry_arc, &scopes);
    assert_eq!(report.new_plugin_ids, vec!["p1".to_string()]);
    // http_endpoints 写进 registry → /ext/* catch-all 的 find_http_route 能查到（无需重启）。
    assert!(registry_arc.find_http_route("/ext/p1/foo", "GET").is_some());
    assert_eq!(report.http_routes_registered, 1);
    // tools 仍注册。
    assert_eq!(report.tools_registered, 1);
}

/// G2 sync_once 标准装配（CD-K 测试去重 2026-12-10）：空 registry/known +
/// 全默认出口（无 store / 无 hysteresis / 无 enablement），用例只保留自己的
/// invoker 形态与断言。返回 (报告, registry_arc, known)。
async fn sync_once_default(
    invoker: &MockInvoker,
    scopes: &PluginScopeRegistry,
) -> (
    SyncReport,
    std::sync::Arc<CapabilityRegistryImpl>,
    HashSet<String>,
) {
    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let mut known = HashSet::new();
    let report = sync_once_with_store(
        invoker,
        &registry_arc,
        scopes,
        &mut known,
        &mut None,
        None,
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    (report, registry_arc, known)
}

/// G2：新插件上报与声明一致 → 全部注册，drifted_plugins 为空。
#[tokio::test]
async fn sync_once_consistent_plugin_registers_all_tools() {
    let invoker = MockInvoker::new(vec![mk_manifest("p1", "tool", &["t1", "t2"], false)]);
    let scopes = PluginScopeRegistry::new();
    let (report, registry_arc, _known) = sync_once_default(&invoker, &scopes).await;
    assert_eq!(report.tools_registered, 2);
    assert!(report.drifted_plugins.is_empty());
    assert_eq!(registry_arc.list_tools().len(), 2);
}

/// G2：新插件声明有、实际无（missing）→ 漂移工具判拒（声明 schema 保留在
/// 工具面，调用显式失败），其余能力照常注册。
#[tokio::test]
async fn sync_once_drifted_tool_is_rejected_from_registration() {
    let mut invoker = MockInvoker::new(vec![mk_manifest("p1", "tool", &["t1", "ghost"], false)]);
    let scopes = PluginScopeRegistry::new();
    // 覆盖上报：只报 t1（ghost 声明有实际无 → missing 漂移）
    invoker.list_tools.insert(
        "p1".into(),
        json!({ "tools": [{"name": "t1", "description": "t1"}] }),
    );
    let (report, registry_arc, _known) = sync_once_default(&invoker, &scopes).await;
    assert_eq!(
        report.drifted_plugins,
        vec!["p1".to_string()],
        "漂移插件报告可见"
    );
    assert_eq!(
        report.tools_registered, 2,
        "声明工具全部注册（ghost 为失败桩，调用显式失败；t1 照常）"
    );
    let mut names: Vec<String> = registry_arc
        .list_tools()
        .into_iter()
        .map(|t| t.name)
        .collect();
    names.sort();
    assert_eq!(names, vec!["ghost".to_string(), "t1".to_string()]);
}

/// G2：观测失败（list_tools 报错）≠ 判定失败——按声明注册不净化，
/// 注册流程继续不阻断（drifted_plugins 不含该插件，账本另标记
/// verify_incomplete 待复验）。
#[tokio::test]
async fn sync_once_verify_failure_does_not_block_install() {
    let mut invoker = MockInvoker::new(vec![mk_manifest("p1", "tool", &["t1"], false)]);
    let scopes = PluginScopeRegistry::new();
    invoker.list_tools_fail = true;
    let (report, registry_arc, _known) = sync_once_default(&invoker, &scopes).await;
    assert!(
        !report.drifted_plugins.contains(&"p1".to_string()),
        "观测失败不是漂移：不进 drift 报告（账本标记 verify_incomplete）"
    );
    assert_eq!(
        report.tools_registered, 1,
        "观测失败：按声明注册，不净化工具"
    );
    assert_eq!(registry_arc.list_tools().len(), 1);
}

/// G2：校验失败 lenient（灰度回退）→ 保留声明工具（旧行为）。
#[tokio::test]
async fn sync_once_verify_failure_lenient_keeps_tools() {
    let mut invoker = MockInvoker::new(vec![mk_manifest("p1", "tool", &["t1"], false)]);
    let scopes = PluginScopeRegistry::new();
    invoker.list_tools_fail = true;
    let (report, registry_arc, _known) = sync_once_default(&invoker, &scopes).await;
    assert!(report.drifted_plugins.is_empty());
    assert_eq!(
        report.tools_registered, 1,
        "lenient：校验失败仍按声明注册（warn）"
    );
    assert_eq!(registry_arc.list_tools().len(), 1);
}

#[test]
fn apply_multiple_new_mixed() {
    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    let mut known = HashSet::new();
    let m1 = mk_manifest("p1", "tool", &["t1"], false);
    let m2 = mk_manifest("p2", "tool", &["t2"], true);
    let m3 = mk_manifest("p3", "pipeline", &[], false);
    let all = vec![m1, m2, m3];
    let report = apply_discovered_plugins(&all, &mut known, &registry_arc, &scopes);
    assert_eq!(report.new_plugin_ids.len(), 3);
    // p1/p2 各 1 tool；p3 是 pipeline，其 capabilities.tools 不注册 → 共 2。
    assert_eq!(report.tools_registered, 2);
    // 仅 p2 带 http_endpoints（1 条端点），写进 registry 后 catch-all 立即转发。
    assert_eq!(report.http_routes_registered, 1);
    assert!(registry_arc.find_http_route("/ext/p2/foo", "GET").is_some());
    assert_eq!(known.len(), 3);
}

// ── A3：cdylib 集合变更检测 / 自动重启开关 ─────────────────

/// 构造指定 host_type 的 manifest。
fn mk_manifest_host(id: &str, host_type: &str) -> PluginManifest {
    let v = json!({
        "id": id, "name": id, "version": "1.0.0",
        "plugin_type": "tool", "language": "rust",
        "host_type": host_type, "entry": "x",
        "capabilities": {},
    });
    serde_json::from_value(v).expect("valid manifest")
}

/// 首轮只建基线：启动期已存在的 cdylib 插件不误判为新增。
#[test]
fn diff_first_round_establishes_baseline() {
    let all = vec![mk_manifest_host("native_a", "in_process")];
    let mut known: Option<HashSet<String>> = None;
    assert_eq!(diff_cdylib_change(&all, &mut known), None);
    assert_eq!(known, Some(HashSet::from(["native_a".to_string()])));
}

/// 显式基线（with_initial_cdylib_ids 路径）：首轮即可 diff 出新增。
#[tokio::test]
async fn sync_once_with_explicit_baseline_detects_addition() {
    let invoker = MockInvoker::new(vec![mk_manifest_host("native_a", "in_process")]);
    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    let mut known = HashSet::new();
    let mut known_cdylib = Some(HashSet::new()); // boot 期无 cdylib
    let report = sync_once_with_store(
        &invoker,
        &registry_arc,
        &scopes,
        &mut known,
        &mut known_cdylib,
        None,
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert_eq!(
        report.cdylib_change,
        Some(CdylibChange {
            added: vec!["native_a".to_string()],
            removed: vec![],
        })
    );
}

/// 新增 + 消失都算变更；sidecar 插件进出不算。
#[test]
fn diff_detects_addition_and_removal_ignoring_sidecar() {
    let mut known: Option<HashSet<String>> = None;
    // 基线：native_a + sidecar_x
    let base = vec![
        mk_manifest_host("native_a", "in_process"),
        mk_manifest_host("sidecar_x", "sidecar"),
    ];
    assert_eq!(diff_cdylib_change(&base, &mut known), None);
    // 本轮：native_a 消失、native_b 新增、sidecar_x→sidecar_y（sidecar 不算）
    let next = vec![
        mk_manifest_host("native_b", "in_process"),
        mk_manifest_host("sidecar_y", "sidecar"),
    ];
    assert_eq!(
        diff_cdylib_change(&next, &mut known),
        Some(CdylibChange {
            added: vec!["native_b".to_string()],
            removed: vec!["native_a".to_string()],
        })
    );
    // 集合稳定 → 无变更
    assert_eq!(diff_cdylib_change(&next, &mut known), None);
}

/// 开关解析：未设/非 "0" → 开；仅 "0"（含空白）→ 关。
#[test]
fn auto_restart_env_switch_parsing() {
    assert!(auto_restart_env_enabled(None));
    assert!(auto_restart_env_enabled(Some("1".to_string())));
    assert!(auto_restart_env_enabled(Some("yes".to_string())));
    assert!(!auto_restart_env_enabled(Some("0".to_string())));
    assert!(!auto_restart_env_enabled(Some(" 0 ".to_string())));
}

/// 热发现注册的新插件并入 L1 启用集合（thread_fields / domain_event 面随热发现生效）。
#[tokio::test]
async fn merge_report_extends_enabled_ids() {
    let enabled = Arc::new(tokio::sync::RwLock::new(HashSet::new()));
    let mut report = SyncReport::default();
    merge_report_into_enabled_ids(&report, &enabled).await;
    assert!(enabled.read().await.is_empty(), "空报告不动集合");

    report.new_plugin_ids = vec!["hot_new".to_string()];
    merge_report_into_enabled_ids(&report, &enabled).await;
    assert!(enabled.read().await.contains("hot_new"));
}

/// 触发决策：enabled + hook → 调用；enabled=false / 无 hook → 不调用。
#[test]
fn restart_trigger_respects_switch_and_hook() {
    use std::sync::atomic::AtomicBool;
    let change = CdylibChange {
        added: vec!["native_a".to_string()],
        removed: vec![],
    };
    let fired = Arc::new(AtomicBool::new(false));
    let flag = Arc::clone(&fired);
    let hook: Arc<dyn Fn() + Send + Sync> = Arc::new(move || flag.store(true, Ordering::Relaxed));

    // enabled + hook → 触发
    assert!(trigger_cdylib_restart_if_enabled(
        &change,
        &Some(Arc::clone(&hook)),
        true
    ));
    assert!(fired.load(Ordering::Relaxed));

    // 开关关 → 不触发
    fired.store(false, Ordering::Relaxed);
    assert!(!trigger_cdylib_restart_if_enabled(
        &change,
        &Some(Arc::clone(&hook)),
        false
    ));
    assert!(!fired.load(Ordering::Relaxed));

    // 无 hook → 不触发（诚实降级，只记日志）
    assert!(!trigger_cdylib_restart_if_enabled(&change, &None, true));
}

// ── GAP-6：既有插件 manifest 变更 → 重注册 ──────────────────────

fn hash_map() -> std::collections::HashMap<String, u64> {
    std::collections::HashMap::new()
}

#[tokio::test]
async fn sync_reregisters_plugin_on_manifest_change() {
    use agentos_core::traits::CapabilityRegistry;

    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    let store: ManifestsStore = std::sync::Arc::new(tokio::sync::RwLock::new(Vec::new()));
    let mut known = HashSet::new();
    let mut hashes = hash_map();

    // 首轮：v1 manifest（工具 t_old）
    let inv1 = MockInvoker::new(vec![mk_manifest("chg", "tool", &["t_old"], false)]);
    sync_once_with_store(
        &inv1,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        Some(&store),
        &mut hashes,
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert!(registry_arc.get_tool("t_old").is_some());

    // 次轮：manifest 变更（工具 t_old → t_new）
    let inv2 = MockInvoker::new(vec![mk_manifest("chg", "tool", &["t_new"], false)]);
    let report = sync_once_with_store(
        &inv2,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        Some(&store),
        &mut hashes,
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();

    assert_eq!(report.changed_plugin_ids, vec!["chg".to_string()]);
    // 新 schema 生效、旧工具摘除（scope revoke → guard drop 真撤销）
    assert!(registry_arc.get_tool("t_new").is_some(), "新工具应注册");
    assert!(
        registry_arc.get_tool("t_old").is_none(),
        "旧工具应随 revoke 摘除"
    );
    // manifests store 更新为新 manifest
    let guard = store.read().await;
    let m = guard
        .iter()
        .find(|x| x.id == "chg")
        .expect("store 应含 chg");
    assert!(m.capabilities.tools.iter().any(|t| t.name == "t_new"));
    drop(guard);

    // 第三轮：同 manifest 再同步 → 无变更（幂等，不重复重注册）
    let report3 = sync_once_with_store(
        &inv2,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        Some(&store),
        &mut hashes,
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert!(report3.changed_plugin_ids.is_empty(), "未变更不得重注册");
}

#[tokio::test]
async fn sync_http_endpoints_refreshed_on_change() {
    use agentos_core::traits::CapabilityRegistry;

    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    let mut known = HashSet::new();
    let mut hashes = hash_map();

    let inv1 = MockInvoker::new(vec![mk_manifest("epc", "tool", &["t"], true)]);
    sync_once_with_store(
        &inv1,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    let route_before = registry_arc
        .find_http_route("/ext/epc/foo", "GET")
        .expect("首轮应注册 http 路由");

    // 变更后路由描述重建（同 path 不同 handler 也能换）
    let inv2 = MockInvoker::new(vec![mk_manifest("epc", "tool", &["t2"], true)]);
    sync_once_with_store(
        &inv2,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    let route_after = registry_arc
        .find_http_route("/ext/epc/foo", "GET")
        .expect("变更后路由应仍在");
    let _ = (route_before, route_after);
    assert!(registry_arc.get_tool("t2").is_some());
}

// ── manifest 指纹确定性（omnisearch 假变更回归）───────────────────

/// omnisearch 同款场景：mcp endpoint env 含 8 个键（HashMap 迭代顺序随机源）。
fn mk_manifest_with_env(id: &str) -> PluginManifest {
    let v = serde_json::json!({
        "id": id, "name": id, "version": "1.0.0",
        "plugin_type": "tool", "language": "external",
        "host_type": "sidecar", "entry": "mcp:external",
        "mcp": { "transport": "stdio", "endpoint": {
            "command": "x", "args": [],
            "env": {
                "K1": "v1", "K2": "v2", "K3": "v3", "K4": "v4",
                "K5": "v5", "K6": "v6", "K7": "v7", "K8": "v8",
            }
        } },
        "capabilities": { "tools": [ { "name": "t1", "description": "d" } ] },
    });
    serde_json::from_value(v).expect("valid manifest")
}

#[test]
fn manifest_fingerprint_stable_across_reparse_with_multi_key_env() {
    // HashMap 字段（McpEndpoint.env）每次反序列化迭代顺序随机。若指纹依赖
    // 序列化键序，同一内容解析两次会得到不同指纹 → watcher 每轮误判"变更"
    // 重注册（omnisearch 每 5s 一次假变更就是这个）。多次迭代抵掉哈希顺序
    // 偶然一致的极小概率，保证回归测试必 Red。
    for _ in 0..20 {
        let a: PluginManifest = mk_manifest_with_env("fp_env");
        let b: PluginManifest = mk_manifest_with_env("fp_env");
        assert_eq!(
            manifest_fingerprint(&a),
            manifest_fingerprint(&b),
            "同一内容的 manifest 指纹必须稳定（与解析次数/轮询轮次无关）"
        );
    }
}

#[test]
fn notify_event_relevant_only_fires_for_plugin_json_and_new_dirs() {
    use notify::event::{CreateKind, DataChange, ModifyKind, RemoveKind};
    use notify::EventKind;
    use std::path::PathBuf;

    let p = |s: &str| PathBuf::from(s);
    let modify = EventKind::Modify(ModifyKind::Data(DataChange::Any));
    // plugin.json 的 增/改 是 watcher 主路径（manifest 变更 → 重注册）
    assert!(notify_event_relevant(
        modify,
        &[p("/plugins/tools/bash/plugin.json")]
    ));
    assert!(notify_event_relevant(
        EventKind::Create(CreateKind::File),
        &[p("/plugins/tools/newtool/plugin.json")]
    ));
    // 新目录 = 新插件根（tools/<name>/ 嵌套），触发扫描
    assert!(notify_event_relevant(
        EventKind::Create(CreateKind::Folder),
        &[p("/plugins/tools/newtool")]
    ));
    // 运行时产物不许触发：llm_core/logs/payload_diag 缓存、普通源码、编辑器临时文件
    assert!(!notify_event_relevant(
        modify,
        &[p(
            "/plugins/pipeline/core/llm_core/logs/payload_diag/1786__x.json"
        )]
    ));
    assert!(!notify_event_relevant(
        modify,
        &[p("/plugins/tools/bash/tool.py")]
    ));
    assert!(!notify_event_relevant(
        EventKind::Create(CreateKind::File),
        &[p("/plugins/tools/bash/.bash_tool.swp")]
    ));
    // 无关事件类型（Remove/Rename）不触发
    assert!(!notify_event_relevant(
        EventKind::Remove(RemoveKind::File),
        &[p("/plugins/tools/bash/plugin.json")]
    ));
}

// ── Phase 0：注册闸——G2 公共化 / disabled 过滤 / 依赖拒绝 ──────────────

/// G2 spawn 失败处置开关：默认严格（fail-closed），仅 "0" 置 lenient。
/// enablement 过滤纯函数：disabled 跳过并计数，保留序不变。
#[test]
fn filter_enabled_skips_disabled_and_counts() {
    let all = vec![
        mk_manifest("a", "tool", &["t_a"], false),
        mk_manifest("b", "tool", &["t_b"], false),
        mk_manifest("c", "tool", &["t_c"], false),
    ];
    let (kept, skipped) = filter_enabled_manifests(&all, |id, default| {
        if id == "b" {
            false
        } else {
            default.unwrap_or(true)
        }
    });
    assert_eq!(skipped, 1);
    let ids: Vec<&str> = kept.iter().map(|m| m.id.as_str()).collect();
    assert_eq!(ids, vec!["a", "c"]);
}

#[tokio::test]
async fn g2_verify_consistent_returns_unchanged() {
    let invoker = MockInvoker::new(vec![mk_manifest("p1", "tool", &["t1", "t2"], false)]);
    let m = mk_manifest("p1", "tool", &["t1", "t2"], false);
    let out = g2_verify_and_sanitize(&invoker, m).await;
    assert!(!out.drift && !out.spawn_failed);
    assert!(out.rejected_tools.is_empty());
    assert_eq!(out.manifest.capabilities.tools.len(), 2);
}

#[tokio::test]
async fn g2_observe_fail_increments_counter_once() {
    // 卡9 计数器：观测失败终态（重试穷尽）→ mcp.tools_list_observe_fail_total
    // 递增。计数器是进程级静态（同二进制并行测试共享），断言只能取「至少 +1」
    // 的竞态容忍口径；「恰 1 次/终态」语义由实现单点保证——inc 只在
    // g2_verify_and_sanitize 的 Err 分支（重试穷尽后）发生且每次恰 fetch_add(1)。
    let mut invoker = MockInvoker::new(vec![mk_manifest("p1", "tool", &["t1"], false)]);
    invoker.list_tools_fail = true;
    let before = crate::plugin_watcher::g2_tools_list_observe_fail_total();
    let m = mk_manifest("p1", "tool", &["t1"], false);
    let out = g2_verify_and_sanitize(&invoker, m).await;
    assert!(out.spawn_failed, "探测通道故障应标记 spawn_failed");
    assert!(
        crate::plugin_watcher::g2_tools_list_observe_fail_total() > before,
        "观测失败终态应使计数递增"
    );
}

#[tokio::test]
async fn g2_malformed_entries_increment_counter_by_entry_count() {
    // 卡9 计数器：tools/list 可用但含坏条目 → mcp.tools_list_malformed_total
    // 按条目数递增（与观测失败分键——通道级 vs 数据级两种语义）。进程级静态
    // 并行共享 → 竞态容忍口径取「至少 +2」（本测试喂 2 个坏条目）。
    let mut invoker = MockInvoker::new(vec![mk_manifest("p1", "tool", &["t1"], false)]);
    invoker.list_tools.insert(
        "p1".into(),
        json!({ "tools": [
            { "name": "t1", "description": "ok" },
            { "description": "缺 name" },
            { "name": 42, "description": "name 非字符串" },
        ]}),
    );
    let before = crate::plugin_watcher::tools_list_malformed_total();
    let m = mk_manifest("p1", "tool", &["t1"], false);
    let out = g2_verify_and_sanitize(&invoker, m).await;
    assert!(!out.spawn_failed);
    assert!(
        crate::plugin_watcher::tools_list_malformed_total() >= before + 2,
        "两个坏条目应各计 1（好条目不计）"
    );
}

#[test]
fn tools_list_counter_keys_are_distinct() {
    // 多实例分键：观测失败与 malformed 是两个独立计数键——纯解析不触任何键
    //（计数只在 g2_verify_and_sanitize 消费点发生），两键互不串扰。
    let before_fail = crate::plugin_watcher::g2_tools_list_observe_fail_total();
    let before_malformed = crate::plugin_watcher::tools_list_malformed_total();
    let (actual, malformed) = agentos_invoker::verify::parse_actual_tools(&json!({}));
    assert!(actual.is_empty());
    assert_eq!(malformed, 1, "缺 tools 键 = 1 个 malformed（parse 层语义）");
    assert_eq!(
        crate::plugin_watcher::g2_tools_list_observe_fail_total(),
        before_fail,
        "纯解析不触观测失败键"
    );
    assert_eq!(
        crate::plugin_watcher::tools_list_malformed_total(),
        before_malformed,
        "parse_actual_tools 本身不计数（计数在 g2 消费点）"
    );
}

#[tokio::test]
async fn g2_verify_light_member_namespaced_names_not_drift() {
    // 合宿成员上报的工具名带 "{plugin_id}." 前缀（宿主按 §4.2 命名空间注册）：
    // G2 对照声明（裸名）前必须归一化前缀，否则 100% 误判 missing 漂移剔光工具
    // （08-31 实测：三 SDK-only 插件入 light 组后 task_manage/memory 全被剔除）。
    let mut invoker = MockInvoker::new(vec![mk_manifest_light(
        "task_manage_tool",
        &["task_manage"],
    )]);
    invoker.list_tools.insert(
        "task_manage_tool".into(),
        json!({ "tools": [{"name": "task_manage_tool.task_manage", "description": "任务管理"}] }),
    );
    let m = mk_manifest_light("task_manage_tool", &["task_manage"]);
    let out = g2_verify_and_sanitize(&invoker, m).await;
    assert!(!out.drift, "带命名空间前缀的上报不应判漂移");
    assert!(
        out.rejected_tools.is_empty(),
        "light 成员前缀归一后无剔除——工具不得被误杀"
    );
    assert_eq!(out.manifest.capabilities.tools.len(), 1);
}

#[tokio::test]
async fn g2_verify_drift_keeps_declared_schema_and_arms_stub() {
    // 漂移工具不再从 manifest 剔除（ADR 2026-11-12）：声明 schema 保留在工具面
    // （失败桩），工具名记入 rejected_tools 并武装 stub_armed。
    let mut invoker = MockInvoker::new(vec![mk_manifest("p1", "tool", &["t1", "ghost"], false)]);
    invoker.list_tools.insert(
        "p1".into(),
        json!({ "tools": [{"name": "t1", "description": "t1"}] }),
    );
    let m = mk_manifest("p1", "tool", &["t1", "ghost"], false);
    let out = g2_verify_and_sanitize(&invoker, m).await;
    assert!(out.drift);
    assert_eq!(out.rejected_tools, vec!["ghost".to_string()]);
    let names: Vec<String> = out
        .manifest
        .capabilities
        .tools
        .iter()
        .map(|t| t.name.clone())
        .collect();
    assert_eq!(
        names,
        vec!["t1".to_string(), "ghost".to_string()],
        "声明 schema 原样保留（失败桩），工具数组不缩水"
    );
    assert!(out.stub_armed, "漂移判定须武装调用显式失败闸");
}

#[tokio::test]
async fn g2_verify_schema_mismatch_keeps_declared_schema() {
    // SchemaMismatch 类漂移（BUG-5 实测形态）：声明了 input_schema 且与上报
    // 逐字不一致 → 工具记入 rejected_tools（调用显式失败），声明 schema 保留
    // 在工具面（ADR 2026-11-12）；未漂移工具照常。
    let v = json!({
        "id": "p1", "name": "p1", "version": "1.0.0",
        "plugin_type": "tool", "language": "rust",
        "host_type": "sidecar", "entry": "x",
        "capabilities": { "tools": [
            { "name": "t1", "description": "t1",
              "input_schema": { "type": "object",
                                "properties": { "a": { "type": "string" } } } },
            { "name": "t2", "description": "t2" },
        ]},
    });
    let m: PluginManifest = serde_json::from_value(v).expect("valid manifest");
    let mut invoker = MockInvoker::new(vec![m.clone()]);
    invoker.list_tools.insert(
        "p1".into(),
        json!({ "tools": [
            { "name": "t1", "description": "t1",
              "inputSchema": { "type": "object",
                               "properties": { "a": { "type": "string" },
                                               "timeout": { "type": "number" } } } },
            { "name": "t2", "description": "t2" },
        ]}),
    );
    let out = g2_verify_and_sanitize(&invoker, m).await;
    assert!(out.drift);
    assert_eq!(
        out.rejected_tools,
        vec!["t1".to_string()],
        "schema 漂移工具被拒（调用显式失败）"
    );
    let names: Vec<String> = out
        .manifest
        .capabilities
        .tools
        .iter()
        .map(|t| t.name.clone())
        .collect();
    assert_eq!(
        names,
        vec!["t1".to_string(), "t2".to_string()],
        "声明 schema 原样保留（t1 仍在工具面，作为失败桩）"
    );
    assert!(out.stub_armed);
}

#[tokio::test]
async fn g2_verify_spawn_fail_keeps_declared_tools() {
    // 观测失败≠判定失败：重试后仍 spawn/list 失败 → 保留声明注册
    // （spawn_failed 供账本标记校验未完成），不再净化工具。
    let mut invoker = MockInvoker::new(vec![mk_manifest("p1", "tool", &["t1", "t2"], false)]);
    invoker.list_tools_fail = true;
    let m = mk_manifest("p1", "tool", &["t1", "t2"], false);
    let out = g2_verify_and_sanitize(&invoker, m).await;
    assert!(out.spawn_failed && !out.drift);
    assert_eq!(
        out.manifest.capabilities.tools.len(),
        2,
        "观测失败：声明注册原样保留"
    );
    assert!(out.rejected_tools.is_empty(), "观测失败无权拒工具");
}

#[tokio::test]
async fn g2_verify_observation_fail_retries_then_passes() {
    // 瞬态观测失败（首探失败，重试成功）→ 正常走比对路径，不产生 spawn_failed。
    let mut invoker = MockInvoker::new(vec![mk_manifest("p1", "tool", &["t1"], false)]);
    invoker.list_tools_fail_times = 1; // 首次 Err，重试 Ok
    invoker.list_tools.insert(
        "p1".into(),
        json!({ "tools": [{"name": "t1", "description": "t1"}] }),
    );
    let m = mk_manifest("p1", "tool", &["t1"], false);
    let out = g2_verify_and_sanitize(&invoker, m).await;
    assert!(!out.spawn_failed && !out.drift, "重试即过，不误杀");
    assert_eq!(out.manifest.capabilities.tools.len(), 1);
}

// ── Phase 3 #1：boot 主路径 G2 存量校验并行化（g2_boot_verify_all）──────

/// boot 校验混装面：G2 覆盖（ok/漂移/观测失败）与非覆盖（禁用/合宿/native）各一。
fn boot_fixture() -> Vec<PluginManifest> {
    let mut disabled = mk_manifest("disabled1", "tool", &["td"], false);
    disabled.enabled = Some(false);
    let mut native = mk_manifest("native1", "tool", &["tn"], false);
    native.host_type = agentos_core::traits::HostType::InProcess;
    vec![
        mk_manifest("ok1", "tool", &["t1"], false),
        mk_manifest("drift1", "tool", &["t1", "ghost"], false),
        disabled,
        mk_manifest_light("light1", &["tl"]),
        native,
        mk_manifest("dead1", "tool", &["td_"], false),
    ]
}

/// 构造与 fixture 配套的 mock：drift1 只上报 t1（ghost 漂移），dead1 恒观测失败。
fn make_boot_invoker() -> MockInvoker {
    let mut inv = MockInvoker::new(boot_fixture());
    inv.list_tools.insert(
        "drift1".into(),
        json!({ "tools": [{"name": "t1", "description": "t1"}] }),
    );
    inv.fail_ids.insert("dead1".into());
    inv
}

/// 跑一轮 boot 校验，返回（汇总, 各插件账本 g2 一致性态, 注册表工具名集）。
async fn run_boot_verify(
    concurrency: usize,
) -> (
    super::G2BootSummary,
    std::collections::HashMap<String, String>,
    std::collections::HashSet<String>,
) {
    let invoker = Arc::new(make_boot_invoker());
    let ledger = crate::contract::ContractLedger::new();
    let registry = Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    let enablement = PluginEnablement::default();
    let manifests = boot_fixture();
    let inv_dyn: Arc<dyn PluginInvoker> = invoker;
    let summary = super::g2_boot_verify_all(
        inv_dyn,
        &manifests,
        &enablement,
        &ledger,
        &registry,
        &scopes,
        &std::collections::HashSet::new(),
        concurrency,
    )
    .await;
    let states = ledger
        .snapshot()
        .into_iter()
        .map(|s| (s.plugin_id, s.gates.g2_consistency))
        .collect();
    let tool_names = registry.list_tools().into_iter().map(|t| t.name).collect();
    (summary, states, tool_names)
}

/// 串行语义不变锚：concurrency=1 与 concurrency=8 的汇总/账本/注册表逐项一致，
/// 且各插件账本状态与原串行循环语义一一对应（ok/sanitized/not_covered/
/// verify_incomplete）；漂移工具保留声明 schema 在工具面（ghost 同样注册，
/// 作为失败桩，调用由账本拦截——ADR 2026-11-12）。
#[tokio::test]
async fn g2_boot_verify_semantics_invariant_across_concurrency() {
    let (s1, states1, tools1) = run_boot_verify(1).await;
    let (s8, states8, tools8) = run_boot_verify(8).await;
    assert_eq!(s1.verified, s8.verified, "verified 并行度不变量");
    assert_eq!(s1.drifted, s8.drifted, "drifted 并行度不变量");
    assert_eq!(
        s1.spawn_failed, s8.spawn_failed,
        "spawn_failed 并行度不变量"
    );
    let inc1: Vec<_> = s1.observe_incomplete.iter().map(|m| m.id.clone()).collect();
    let inc8: Vec<_> = s8.observe_incomplete.iter().map(|m| m.id.clone()).collect();
    assert_eq!(inc1, inc8, "观测失败清单并行度不变量");

    assert_eq!(
        (s1.verified, s1.drifted, s1.spawn_failed),
        (1, 1, 1),
        "混装面计数：ok1 过闸 / drift1 判定漂移 / dead1 观测失败"
    );
    assert_eq!(inc1, vec!["dead1".to_string()]);
    for id in ["ok1", "drift1", "disabled1", "light1", "native1", "dead1"] {
        assert_eq!(
            states1.get(id),
            states8.get(id),
            "账本状态并行度不变量: {id}"
        );
    }
    assert_eq!(states1.get("ok1").map(String::as_str), Some("ok"));
    assert_eq!(
        states1.get("drift1").map(String::as_str),
        Some("sanitized"),
        "漂移判定留痕 sanitized（拒绝工具已降级失败桩）"
    );
    assert_eq!(
        states1.get("dead1").map(String::as_str),
        Some("verify_incomplete"),
        "观测失败 ≠ 判定失败：账本标校验未完成"
    );
    assert_eq!(
        states1.get("disabled1").map(String::as_str),
        Some("not_covered")
    );
    assert_eq!(
        states1.get("light1").map(String::as_str),
        Some("not_covered"),
        "合宿成员跳过 boot 个体探测（时序窗口误剔防线）"
    );
    assert_eq!(
        states1.get("native1").map(String::as_str),
        Some("not_covered")
    );
    assert_eq!(tools1, tools8, "注册表工具集并行度不变量");
    assert_eq!(
        tools1,
        ["t1".to_string(), "ghost".to_string()]
            .into_iter()
            .collect::<std::collections::HashSet<_>>(),
        "ok1 与 drift1 的声明工具都注册：ghost 作为失败桩保留在工具面（调用由账本拦截）"
    );
}

/// 失败隔离 + 并行时序（延迟注入 150ms/插件，禁零延迟）：单宿主恒败不拖死整组
/// （其余 5 个照常收口）；6 路并发总时长≈最慢单探（≪串行 900ms），2 路并发
/// ≥3 波次（并行度上界真实生效）。
#[tokio::test]
async fn g2_boot_verify_probe_overlaps_and_isolates_failures() {
    let ids = ["b1", "b2", "b3", "b4", "b5", "b6"];
    let make_manifests = || {
        ids.iter()
            .map(|id| mk_manifest(id, "tool", &["tx"], false))
            .collect::<Vec<_>>()
    };
    let run = |concurrency: usize| async move {
        let mut inv = MockInvoker::new(make_manifests());
        inv.delay_ms = 150;
        let inv_dyn: Arc<dyn PluginInvoker> = Arc::new(inv);
        let ledger = crate::contract::ContractLedger::new();
        let registry = Arc::new(CapabilityRegistryImpl::new());
        let scopes = PluginScopeRegistry::new();
        let enablement = PluginEnablement::default();
        let manifests = make_manifests();
        let started = std::time::Instant::now();
        let summary = super::g2_boot_verify_all(
            inv_dyn,
            &manifests,
            &enablement,
            &ledger,
            &registry,
            &scopes,
            &std::collections::HashSet::new(),
            concurrency,
        )
        .await;
        (started.elapsed(), summary)
    };
    let (wide_elapsed, wide) = run(6).await;
    let (narrow_elapsed, narrow) = run(2).await;

    // 失败隔离：全部成功收口（verified=6），零观测失败。
    assert_eq!(
        (wide.verified, wide.drifted, wide.spawn_failed),
        (6, 0, 0),
        "全成功面计数"
    );
    // 并行重叠：6 路并发 ≈ 单波 150ms（≪串行 6×150=900ms）；性质下界 ≥ 波长
    // 证明延迟真实注入未被吞。
    assert!(
        wide_elapsed >= std::time::Duration::from_millis(140),
        "延迟必须真实生效（实际 {wide_elapsed:?}）"
    );
    assert!(
        wide_elapsed < std::time::Duration::from_millis(600),
        "6 路并发必须重叠推进（实际 {wide_elapsed:?}；串行 ≥900ms）"
    );
    // 并行度上界真实生效：2 路并发至少走 3 波（≥3×150=450ms，留余量下界 300ms）。
    assert!(
        narrow_elapsed >= std::time::Duration::from_millis(300),
        "2 路并发必须呈波次推进（实际 {narrow_elapsed:?}）"
    );
    assert_eq!(
        (narrow.verified, narrow.spawn_failed),
        (6, 0),
        "窄并发同样全量收口"
    );
}

/// ── T4/R-2 层 2：缓存已验证集免 spawn 复验 ──────────────────────────
/// 缓存一致态（种子未变）boot：skip 集内插件零观测（mock list_tools 调用计数
/// 为 0）、账本登记 cache_verified、不进 observe_incomplete（30s 复验链零产生）；
/// 集外插件照常探测（复验预算留给漂移回退件）。
#[tokio::test]
async fn g2_boot_verify_cache_verified_ids_skip_spawn_observation() {
    let invoker = Arc::new(make_boot_invoker());
    let ledger = crate::contract::ContractLedger::new();
    let registry = Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    let enablement = PluginEnablement::default();
    let manifests = boot_fixture();
    let skip: std::collections::HashSet<String> = ["ok1", "drift1", "dead1"]
        .into_iter()
        .map(String::from)
        .collect();
    let inv_dyn: Arc<dyn PluginInvoker> = invoker.clone();
    let summary = super::g2_boot_verify_all(
        inv_dyn,
        &manifests,
        &enablement,
        &ledger,
        &registry,
        &scopes,
        &skip,
        4,
    )
    .await;
    // 全覆盖面（ok1/drift1/dead1）都在 skip 集 → 零探测、零复验清单
    assert_eq!(
        (summary.verified, summary.drifted, summary.spawn_failed),
        (0, 0, 0),
        "缓存一致态：零 spawn 观测"
    );
    assert_eq!(summary.cache_skipped, 3, "免验数=skip 集与覆盖面交集");
    assert!(
        summary.observe_incomplete.is_empty(),
        "免验件不进复验清单（30s 复验链零产生）"
    );
    assert_eq!(
        invoker
            .list_calls
            .load(std::sync::atomic::Ordering::Relaxed),
        0,
        "skip 集内插件零 tools/list 观测调用"
    );
    let states: std::collections::HashMap<String, String> = ledger
        .snapshot()
        .into_iter()
        .map(|s| (s.plugin_id, s.gates.g2_consistency))
        .collect();
    for id in ["ok1", "drift1", "dead1"] {
        assert_eq!(
            states.get(id).map(String::as_str),
            Some("cache_verified"),
            "{id} 账本如实登记缓存已验证（区别于 not_covered）"
        );
    }
}

/// ── K1：G2 boot 复验内容指纹账本（plugin_verify_ledger）────────────────
/// G2 目标三件：ok1 声明↔实现一致（可验证）/ drift1 少报 ghost（判定漂移）/
/// dead1 恒观测失败。
fn ledger_fixture() -> Vec<PluginManifest> {
    vec![
        mk_manifest("ok1", "tool", &["t1"], false),
        mk_manifest("drift1", "tool", &["t1", "ghost"], false),
        mk_manifest("dead1", "tool", &["td_"], false),
    ]
}

/// 构造 K1 面 mock：ok1 上报一致、drift1 少报 ghost、dead1 恒失败；内容指纹按
/// `fps` 注入（缺省 = 不支持 `None` → 不进账本、每轮照常复验）。
fn ledger_invoker(fps: &[(&str, u64)]) -> MockInvoker {
    let mut inv = MockInvoker::new(ledger_fixture());
    inv.list_tools.insert(
        "drift1".into(),
        json!({ "tools": [{"name": "t1", "description": "t1"}] }),
    );
    inv.fail_ids.insert("dead1".into());
    for (id, fp) in fps {
        inv.content_fingerprints.insert((*id).to_string(), *fp);
    }
    inv
}

/// 跑一轮 K1 面 boot 校验（无缓存 skip 集），返回（汇总, 契约态, tools/list
/// 调用数——每次传入全新 mock，故计数即本轮探测数）。
async fn run_ledger_boot(
    inv: MockInvoker,
) -> (
    super::G2BootSummary,
    std::collections::HashMap<String, String>,
    usize,
) {
    let inv = Arc::new(inv);
    let ledger = crate::contract::ContractLedger::new();
    let registry = Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    let enablement = PluginEnablement::default();
    let manifests = ledger_fixture();
    let inv_dyn: Arc<dyn PluginInvoker> = inv.clone();
    let summary = super::g2_boot_verify_all(
        inv_dyn,
        &manifests,
        &enablement,
        &ledger,
        &registry,
        &scopes,
        &std::collections::HashSet::new(),
        4,
    )
    .await;
    let states = ledger
        .snapshot()
        .into_iter()
        .map(|s| (s.plugin_id, s.gates.g2_consistency))
        .collect();
    let calls = inv.list_calls.load(std::sync::atomic::Ordering::Relaxed);
    (summary, states, calls)
}

/// 钉住账本落点并在用例结束（含 panic 展开）复位——thread-local 覆盖，避免
/// 残留在同线程后续用例上。
struct LedgerPathGuard;

impl Drop for LedgerPathGuard {
    fn drop(&mut self) {
        crate::plugin_verify_ledger::set_test_path_override(None);
    }
}

/// 账本三段语义：首轮全量复验并入账（只有 verified 入账）→ 指纹未变免 spawn
/// （cache_skipped 计入、契约态 cache_verified）→ 指纹变化重验并刷新账本。
#[tokio::test]
async fn g2_boot_verify_ledger_skips_unchanged_and_reprobes_on_change() {
    let tmp = tempfile::tempdir().unwrap();
    let ledger_path = tmp
        .path()
        .join("data")
        .join(crate::plugin_verify_ledger::LEDGER_FILENAME);
    // 账本落点经单测专用覆盖钉住（用户空间 env 是进程全局态，并行用例不可靠）。
    crate::plugin_verify_ledger::set_test_path_override(Some(ledger_path.clone()));
    let _path_guard = LedgerPathGuard;

    // 第一轮：空账本 → 全量探测；ok1 判定 verified 入账，漂移/失败两件不入账。
    let (s1, states1, calls1) = run_ledger_boot(ledger_invoker(&[("ok1", 7)])).await;
    assert_eq!(
        (s1.verified, s1.drifted, s1.spawn_failed, s1.cache_skipped),
        (1, 1, 1, 0),
        "空账本 = 全量复验"
    );
    assert_eq!(
        calls1, 5,
        "三件全部 spawn 探测（dead1 观测失败含 2 次退避重试）"
    );
    assert_eq!(states1.get("ok1").map(String::as_str), Some("ok"));
    let written = std::fs::read_to_string(&ledger_path).expect("首轮落盘账本");
    assert!(
        written.contains("ok1"),
        "判定 verified 的插件入账: {written}"
    );
    assert!(
        !written.contains("drift1") && !written.contains("dead1"),
        "漂移/观测失败不入账: {written}"
    );

    // 第二轮：ok1 指纹未变 → 免 spawn；漂移/失败两件照常复验（复验预算不受影响）。
    let (s2, states2, calls2) = run_ledger_boot(ledger_invoker(&[("ok1", 7)])).await;
    assert_eq!(s2.cache_skipped, 1, "指纹未变 → 免 spawn 复验");
    assert_eq!(
        (s2.verified, s2.drifted, s2.spawn_failed),
        (0, 1, 1),
        "免验件不重复判定，其余照常收口"
    );
    assert_eq!(calls2, 4, "只有漂移/失败两件被探测（dead1 含退避重试）");
    assert_eq!(
        states2.get("ok1").map(String::as_str),
        Some("cache_verified"),
        "免验件如实登记 cache_verified（区别于 not_covered）"
    );

    // 第三轮：ok1 源码面变化（指纹 7→8）→ 必须重验，账本刷新为新指纹。
    let (s3, _, calls3) = run_ledger_boot(ledger_invoker(&[("ok1", 8)])).await;
    assert_eq!(s3.cache_skipped, 0, "指纹变化 → 重验");
    assert_eq!(s3.verified, 1);
    assert_eq!(calls3, 5, "三件重新全部探测");
    let rewritten = std::fs::read_to_string(&ledger_path).expect("第三轮落盘账本");
    assert!(
        rewritten.contains(":0000000000000008"),
        "账本刷新为新一轮指纹: {rewritten}"
    );
}

/// 零声明 external MCP（一行接入形态）：entry=mcp:external + 空 capabilities。
fn mk_manifest_dynamic_mcp(id: &str) -> PluginManifest {
    let v = json!({
        "id": id, "name": id, "version": "1.0.0",
        "plugin_type": "tool", "language": "external",
        "host_type": "sidecar", "entry": "mcp:external",
        "capabilities": {},
    });
    serde_json::from_value(v).unwrap()
}

/// 带声明的 external MCP（静态模式）：行为应与既有声明式插件一致。
fn mk_manifest_external_mcp(id: &str, tools: &[&str]) -> PluginManifest {
    let tools_json: Vec<_> = tools
        .iter()
        .map(|t| json!({ "name": t, "description": t }))
        .collect();
    let v = json!({
        "id": id, "name": id, "version": "1.0.0",
        "plugin_type": "tool", "language": "external",
        "host_type": "sidecar", "entry": "mcp:external",
        "capabilities": { "tools": tools_json },
    });
    serde_json::from_value(v).unwrap()
}

#[tokio::test]
async fn g2_dynamic_mcp_adopts_observed_tools() {
    // 一行接入：零声明 external MCP → 观测即声明，tools/list 全量回填 manifest
    // （多工具服务免抄 schema，第三方 inputSchema 原样保留）。
    let mut invoker = MockInvoker::new(vec![mk_manifest_dynamic_mcp("fs_mcp")]);
    invoker.list_tools.insert(
        "fs_mcp".into(),
        json!({
            "tools": [
                {"name": "read_file", "description": "读文件",
                 "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
                {"name": "write_file", "description": "写文件",
                 "inputSchema": {"type": "object"}},
            ]
        }),
    );
    let out = g2_verify_and_sanitize(&invoker, mk_manifest_dynamic_mcp("fs_mcp")).await;
    assert!(!out.drift && !out.spawn_failed, "导入不是漂移也不是失败");
    assert!(out.rejected_tools.is_empty());
    let tools = &out.manifest.capabilities.tools;
    assert_eq!(tools.len(), 2, "观测到的工具应全量导入");
    let read = tools.iter().find(|t| t.name == "read_file").unwrap();
    assert_eq!(read.description.as_deref(), Some("读文件"));
    let schema = read
        .input_schema
        .as_ref()
        .expect("inputSchema 应随导入回填");
    assert_eq!(
        schema["required"][0], "path",
        "第三方 schema 结构原样保留（泛性：非空对象任意形状）"
    );
}

#[tokio::test]
async fn g2_dynamic_mcp_spawn_fail_stays_empty_and_flags() {
    // 观测失败：manifest 保持零声明 + spawn_failed（resync 零工具自愈会重试）。
    let mut invoker = MockInvoker::new(vec![mk_manifest_dynamic_mcp("down_mcp")]);
    invoker.list_tools_fail = true;
    let out = g2_verify_and_sanitize(&invoker, mk_manifest_dynamic_mcp("down_mcp")).await;
    assert!(out.spawn_failed && !out.drift);
    assert!(
        out.manifest.capabilities.tools.is_empty(),
        "观测失败不伪造工具声明"
    );
}

#[tokio::test]
async fn g2_external_mcp_with_declared_tools_still_detects_drift() {
    // 静态模式保持：有声明的 external MCP 仍走 drift 对照——声明即契约不松动，
    // 一行接入只对零声明形态生效；漂移工具判拒但声明 schema 保留在工具面。
    let mut invoker = MockInvoker::new(vec![mk_manifest_external_mcp(
        "static_mcp",
        &["t1", "ghost"],
    )]);
    invoker.list_tools.insert(
        "static_mcp".into(),
        json!({
            "tools": [{"name": "t1", "description": "t1", "inputSchema": {"type": "object"}}]
        }),
    );
    let out = g2_verify_and_sanitize(
        &invoker,
        mk_manifest_external_mcp("static_mcp", &["t1", "ghost"]),
    )
    .await;
    assert!(out.drift);
    assert_eq!(out.rejected_tools, vec!["ghost".to_string()]);
    assert_eq!(
        out.manifest.capabilities.tools.len(),
        2,
        "声明 schema 原样保留（ghost 在面但调用显式失败）"
    );
    assert!(out.stub_armed);
}

/// services-only（无 tools）插件：不 spawn 校验，原样返回（若被调用会因
/// list_tools_fail 炸——应被跳过）。
#[tokio::test]
async fn g2_verify_skips_services_only_plugin() {
    let mut invoker = MockInvoker::new(vec![mk_manifest("s", "system", &[], false)]);
    invoker.list_tools_fail = true;
    let m = mk_manifest("s", "system", &[], false);
    let out = g2_verify_and_sanitize(&invoker, m).await;
    assert!(!out.spawn_failed && !out.drift);
    assert!(out.manifest.capabilities.tools.is_empty());
}

/// InProcess（cdylib）tool 插件：无 describe 通道，不做 G2（若被调用会因
/// list_tools_fail 炸——应被跳过）。
#[tokio::test]
async fn g2_verify_skips_in_process_plugin() {
    let mut invoker = MockInvoker::new(vec![mk_manifest_host("nativeish", "in_process")]);
    invoker.list_tools_fail = true;
    let m = mk_manifest_host("nativeish", "in_process");
    let out = g2_verify_and_sanitize(&invoker, m).await;
    assert!(!out.spawn_failed && !out.drift);
}

/// 注册闸 L1：disabled 插件在热发现路径不进注册表。
#[tokio::test]
async fn sync_skips_disabled_plugin_in_hot_discovery() {
    use agentos_plugin_loader::{PluginEnablement, PluginProfile, ProfileEntry};
    let mut plugins = std::collections::HashMap::new();
    plugins.insert(
        "b".to_string(),
        ProfileEntry {
            enabled: Some(false),
            activation: None,
        },
    );
    let enablement = PluginEnablement::with_profile(PluginProfile {
        version: 1,
        plugins,
        defaults: Default::default(),
    });
    let invoker = MockInvoker::new(vec![
        mk_manifest("a", "tool", &["t_a"], false),
        mk_manifest("b", "tool", &["t_b"], false),
        mk_manifest("c", "tool", &["t_c"], false),
    ]);
    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    let mut known = HashSet::new();
    let report = sync_once_with_store(
        &invoker,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        Some(&enablement),
        None,
    )
    .await
    .unwrap();
    assert_eq!(report.skipped_disabled, 1, "b 被 profile 禁用");
    let ids: Vec<String> = registry_arc
        .list_tools()
        .iter()
        .map(|t| t.plugin_id.clone())
        .collect();
    assert!(!ids.contains(&"b".to_string()), "disabled 插件不进注册表");
    assert!(ids.contains(&"a".to_string()) && ids.contains(&"c".to_string()));
}

/// 回归锚：disabled 插件不进注册表，但 manifest 必须进 manifests store——
/// 否则 PUT /plugins/{id}/enabled 查不到 manifest，启用静默不注册。store =
/// "磁盘上已发现"全集，与 boot 全量注入语义对齐（e2e 见
/// tests/e2e_02/test_07_plugin_lifecycle_e2e.py）。
#[tokio::test]
async fn sync_disabled_plugin_manifest_still_enters_store() {
    use agentos_plugin_loader::{PluginEnablement, PluginProfile, ProfileEntry};
    let mut plugins = std::collections::HashMap::new();
    let scopes = PluginScopeRegistry::new();
    plugins.insert(
        "b".to_string(),
        ProfileEntry {
            enabled: Some(false),
            activation: None,
        },
    );
    let enablement = PluginEnablement::with_profile(PluginProfile {
        version: 1,
        plugins,
        defaults: Default::default(),
    });
    let invoker = MockInvoker::new(vec![
        mk_manifest("a", "tool", &["t_a"], false),
        mk_manifest("b", "tool", &["t_b"], false),
    ]);
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let store: ManifestsStore = Arc::new(RwLock::new(Vec::new()));
    let mut known = HashSet::new();
    sync_once_with_store(
        &invoker,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        Some(&store),
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        Some(&enablement),
        None,
    )
    .await
    .unwrap();

    let store_ids: Vec<String> = store.read().await.iter().map(|m| m.id.clone()).collect();
    assert!(
        store_ids.contains(&"a".to_string()) && store_ids.contains(&"b".to_string()),
        "disabled 插件 manifest 也须进 store（PUT enabled 的查找源），实际: {store_ids:?}"
    );
    assert!(
        registry_arc.list_tools().iter().all(|t| t.plugin_id != "b"),
        "disabled 插件不得注册进 LLM 面"
    );
}

/// 回归锚：store-only（disabled、从未注册）插件目录消失 → store 条目
/// 同样摘除——否则卸载判定只看 known_ids，disabled 卸载留幽灵条目、
/// 插件列表永远显示已删插件。
#[tokio::test]
async fn sync_uninstalls_store_only_disabled_plugin() {
    use agentos_plugin_loader::{PluginEnablement, PluginProfile, ProfileEntry};
    let mut plugins = std::collections::HashMap::new();
    let scopes = PluginScopeRegistry::new();
    plugins.insert(
        "b".to_string(),
        ProfileEntry {
            enabled: Some(false),
            activation: None,
        },
    );
    let enablement = PluginEnablement::with_profile(PluginProfile {
        version: 1,
        plugins,
        defaults: Default::default(),
    });
    let invoker = MockInvoker::new(vec![mk_manifest("b", "tool", &["t_b"], false)]);
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let store: ManifestsStore = Arc::new(RwLock::new(Vec::new()));
    let mut known = HashSet::new();
    sync_once_with_store(
        &invoker,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        Some(&store),
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        Some(&enablement),
        None,
    )
    .await
    .unwrap();
    assert!(known.is_empty(), "disabled 插件不注册，known 应为空");
    assert!(store.read().await.iter().any(|m| m.id == "b"));

    // 目录消失（discover 集不再含 b）→ store 条目须摘除（修复点：
    // pre_registered = known_ids ∪ store）。
    let invoker2 = MockInvoker::new(vec![]);
    let report = sync_once_with_store(
        &invoker2,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        Some(&store),
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        Some(&enablement),
        None,
    )
    .await
    .unwrap();
    assert_eq!(report.uninstalled, vec!["b".to_string()]);
    assert!(
        store.read().await.iter().all(|m| m.id != "b"),
        "disabled store-only 插件卸载后不得残留幽灵条目"
    );
}

/// 注册闸服务依赖（服务唯一轴）：新插件 requires_services 无人提供 → 整插件拒绝注册。
#[tokio::test]
async fn sync_rejects_new_plugin_with_missing_required_dep() {
    let mut m = mk_manifest("dep_app", "tool", &["t_a"], false);
    let scopes = PluginScopeRegistry::new();
    m.requires_services = vec!["ghost.read".to_string()];
    let invoker = MockInvoker::new(vec![m]);
    let (report, registry_arc, known) = sync_once_default(&invoker, &scopes).await;
    assert_eq!(report.dependency_rejected, vec!["dep_app".to_string()]);
    assert!(report.new_plugin_ids.is_empty(), "依赖缺失的插件不注册");
    assert!(registry_arc.list_tools().is_empty());
    assert!(known.is_empty());
}

/// 卸载语义（P1）：目录消失 → 摘下能力；依赖者（requires_services 无人提供）
/// 一并级联摘下；服务提供者回归 → 下轮自动重注册（自愈）。
#[tokio::test]
async fn sync_uninstalls_removed_plugin_and_cascades_dependents() {
    // 提供者 p 提供 x.m；消费者 c 依赖 x.m（round1 双双注册）。
    let scopes = PluginScopeRegistry::new();
    let p: PluginManifest = serde_json::from_value(json!({
        "id": "p", "name": "p", "version": "1.0.0",
        "plugin_type": "tool", "language": "python", "host_type": "sidecar",
        "entry": "python server.py",
        "capabilities": { "services": [{ "name": "x.m" }] },
    }))
    .unwrap();
    let mut c = mk_manifest("c", "tool", &["tc"], false);
    c.requires_services = vec!["x.m".to_string()];

    let r1 = {
        let inv = MockInvoker::new(vec![p.clone(), c.clone()]);
        let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
        let mut known = HashSet::new();
        let report = sync_once_with_store(
            &inv,
            &registry_arc,
            &scopes,
            &mut known,
            &mut None,
            None,
            &mut HashMap::new(),
            &mut HashMap::new(),
            &mut HashMap::new(),
            None,
            None,
            None,
        )
        .await
        .unwrap();
        assert_eq!(report.new_plugin_ids.len(), 2, "round1 全注册");
        assert_eq!(registry_arc.list_tools().len(), 1, "c 的工具 tc 注册");
        (registry_arc, known)
    };
    let (registry_arc, mut known) = r1;

    // 次轮：p 目录从磁盘消失（discover 只剩 c）→ p 卸载 + c 依赖级联摘下。
    let inv2 = MockInvoker::new(vec![c.clone()]);
    let r2 = sync_once_with_store(
        &inv2,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert_eq!(r2.uninstalled, vec!["p".to_string()]);
    assert_eq!(r2.cascade_uninstalled, vec!["c".to_string()]);
    assert!(
        registry_arc.list_tools().is_empty(),
        "依赖者 c 的能力也一并摘下"
    );
    assert!(!known.contains("p") && !known.contains("c"));

    // 提供者回归 → 下轮自动重注册（含消费者，自愈）。
    let inv3 = MockInvoker::new(vec![p.clone(), c.clone()]);
    let r3 = sync_once_with_store(
        &inv3,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert_eq!(r3.new_plugin_ids.len(), 2, "服务回归自动重注册");
    assert_eq!(registry_arc.list_tools().len(), 1, "c 的工具 tc 重新注册");
}

/// 卸载语义（P1）：无依赖者的插件被卸载 → 只摘自身能力，不波及其它插件。
#[tokio::test]
async fn sync_uninstall_isolated_plugin_leaves_others() {
    let inv1 = MockInvoker::new(vec![
        mk_manifest("a", "tool", &["ta"], false),
        mk_manifest("b", "tool", &["tb"], false),
    ]);
    let scopes = PluginScopeRegistry::new();
    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let mut known = HashSet::new();
    let r1 = sync_once_with_store(
        &inv1,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert_eq!(r1.new_plugin_ids.len(), 2);

    // 只删 a 的目录：b 无 requires_services → 不受牵连。
    let inv2 = MockInvoker::new(vec![mk_manifest("b", "tool", &["tb"], false)]);
    let r2 = sync_once_with_store(
        &inv2,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert_eq!(r2.uninstalled, vec!["a".to_string()]);
    assert!(r2.cascade_uninstalled.is_empty());
    let ids: Vec<String> = registry_arc
        .list_tools()
        .iter()
        .map(|t| t.plugin_id.clone())
        .collect();
    assert_eq!(ids, vec!["b".to_string()], "b 不受牵连");
    assert!(!known.contains("a"));
    assert!(known.contains("b"));
}

// ── Phase 1-C5b：注册闸冒烟样例跑（smoke:true 逐能力放行） ──────────────

fn mk_manifest_smoke(id: &str, tool: &str, smoke: bool) -> PluginManifest {
    let v = serde_json::json!({
        "id": id, "name": id, "version": "1.0.0",
        "plugin_type": "tool", "language": "rust",
        "host_type": "sidecar", "entry": "x",
        "capabilities": { "tools": [
            { "name": tool, "description": tool, "smoke": smoke,
              "input_schema": {"type": "object", "properties": {"a": {"type": "string"}}} }
        ] },
    });
    serde_json::from_value(v).expect("valid manifest")
}

fn assert_input_schema_ok(schema: serde_json::Value) -> serde_json::Value {
    // 与 mk_manifest_smoke 的 input_schema 完全一致，避免 G2 schema 误漂移
    serde_json::json!({
        "tools": [ { "name": schema["tools"][0]["name"], "description": "d",
                     "inputSchema": {"type": "object", "properties": {"a": {"type": "string"}}} } ]
    })
}

#[test]
fn sample_from_schema_fills_typed_properties() {
    let schema = serde_json::json!({
        "type": "object",
        "properties": {
            "n": {"type": "number"},
            "s": {"type": "string"},
            "e": {"type": "string", "enum": ["fast", "slow"]},
            "b": {"type": "boolean"},
            "a": {"type": "array", "items": {"type": "string"}},
            "o": {"type": "object", "properties": {"k": {"type": "integer"}}}
        }
    });
    let sample = sample_value_from_schema(&schema);
    assert_eq!(sample["n"], serde_json::json!(0));
    assert_eq!(sample["s"], serde_json::json!(""));
    assert_eq!(sample["e"], serde_json::json!("fast"), "enum 取首项");
    assert_eq!(sample["b"], serde_json::json!(false));
    assert_eq!(sample["a"], serde_json::json!([]));
    assert_eq!(sample["o"]["k"], serde_json::json!(0), "嵌套对象递归填值");
}

#[tokio::test]
async fn smoke_failure_rejects_the_tool() {
    let mut invoker = MockInvoker::new(vec![mk_manifest_smoke("p1", "t_smoke", true)]);
    invoker.list_tools = std::collections::HashMap::from([(
        "p1".into(),
        assert_input_schema_ok(json!({"tools":[{ "name": "t_smoke" }]})),
    )]);
    invoker.invoke_tool_fail = true;
    let out = g2_verify_and_sanitize(&invoker, mk_manifest_smoke("p1", "t_smoke", true)).await;
    assert!(out.smoke_failed, "冒烟失败须标记");
    assert_eq!(
        out.manifest.capabilities.tools.len(),
        1,
        "冒烟失败的工具声明 schema 仍保留在工具面（失败桩）"
    );
    assert!(out.rejected_tools.contains(&"t_smoke".to_string()));
    assert!(out.stub_armed, "冒烟拒绝同样武装调用失败闸");
}

#[tokio::test]
async fn smoke_success_keeps_the_tool() {
    let mut invoker = MockInvoker::new(vec![mk_manifest_smoke("p1", "t_smoke", true)]);
    invoker.list_tools = std::collections::HashMap::from([(
        "p1".into(),
        assert_input_schema_ok(json!({"tools":[{ "name": "t_smoke" }]})),
    )]);
    let out = g2_verify_and_sanitize(&invoker, mk_manifest_smoke("p1", "t_smoke", true)).await;
    assert!(!out.smoke_failed);
    assert_eq!(out.manifest.capabilities.tools.len(), 1, "冒烟成功则保留");
    assert_eq!(
        invoker
            .invoke_calls
            .load(std::sync::atomic::Ordering::Relaxed),
        1
    );
}

#[tokio::test]
async fn smoke_not_run_without_optin() {
    let mut invoker = MockInvoker::new(vec![mk_manifest_smoke("p1", "t_no_smoke", false)]);
    invoker.list_tools = std::collections::HashMap::from([(
        "p1".into(),
        assert_input_schema_ok(json!({"tools":[{ "name": "t_no_smoke" }]})),
    )]);
    let _ = g2_verify_and_sanitize(&invoker, mk_manifest_smoke("p1", "t_no_smoke", false)).await;
    assert_eq!(
        invoker
            .invoke_calls
            .load(std::sync::atomic::Ordering::Relaxed),
        0,
        "未声明 smoke:true 的工具不被冒烟（避免注册期副作用）"
    );
}

/// output_schema 声明合法性（声明即校验）：畸形声明 → 该工具调用被拒
/// （记入 rejected_tools），声明 schema 保留在工具面（失败桩），不再等到
/// tool_core 运行时才暴露。
#[tokio::test]
async fn malformed_output_schema_rejected_at_registration() {
    let v = serde_json::json!({
        "id": "p1", "name": "p1", "version": "1.0.0",
        "plugin_type": "tool", "language": "rust",
        "host_type": "sidecar", "entry": "x",
        "capabilities": { "tools": [
            { "name": "t_bad", "description": "d",
              "output_schema": {"type": "object", "properties": "oops"} },
            { "name": "t_ok", "description": "d",
              "output_schema": {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]} }
        ] },
    });
    let m: PluginManifest = serde_json::from_value(v).unwrap();
    let invoker = MockInvoker::new(vec![m.clone()]);
    let out = g2_verify_and_sanitize(&invoker, m).await;
    assert!(
        out.rejected_tools.contains(&"t_bad".to_string()),
        "畸形 output_schema 的工具必须被拒"
    );
    assert_eq!(
        out.manifest.capabilities.tools.len(),
        2,
        "声明 schema 原样保留（t_bad 在面但调用显式失败）"
    );
    assert_eq!(out.manifest.capabilities.tools[0].name, "t_bad");
    assert!(out.stub_armed);
}

// ── G2 复验闭环：声明 schema 保留不被下轮 sync 误动 / manifest 编辑绕不过 G2 / 代码修复恢复 ──

/// 回归锚（工具面稳定）：漂移工具保留声明 schema 在注册表（失败桩），下轮
/// sync 未变更不得误判、不得改变工具面；manifest 编辑仍走 G2 复验，声明
/// schema 继续保留（ADR 2026-11-12）。
#[tokio::test]
async fn sync_keeps_declared_stub_and_ledger_sanitized() {
    // 首轮：声明 [t1, ghost]，实现只报 t1 → ghost 判拒（失败桩），声明原样注册
    let mut inv1 = MockInvoker::new(vec![mk_manifest("d1", "tool", &["t1", "ghost"], false)]);
    inv1.list_tools.insert(
        "d1".into(),
        json!({ "tools": [{"name": "t1", "description": "t1"}] }),
    );
    let scopes = PluginScopeRegistry::new();
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let store: ManifestsStore = Arc::new(RwLock::new(Vec::new()));
    let ledger = Arc::new(crate::contract::ContractLedger::new());
    let mut known = HashSet::new();
    let mut hashes = HashMap::new();
    let mut code_hashes = HashMap::new();
    let r1 = sync_once_with_store(
        &inv1,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        Some(&store),
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        None,
        None,
        Some(&ledger),
    )
    .await
    .unwrap();
    assert_eq!(r1.drifted_plugins, vec!["d1".to_string()]);
    assert!(
        registry_arc.get_tool("ghost").is_some(),
        "漂移工具仍按声明注册（schema 保留在工具面，调用显式失败）"
    );
    assert!(registry_arc.get_tool("t1").is_some(), "未漂移工具照常注册");
    assert_eq!(
        ledger.rejected_tool_names(),
        vec![("d1".to_string(), "ghost".to_string())],
        "账本记拒调工具：调用侧据此显式失败"
    );

    // 次轮：磁盘无任何变化——不得误判变更、工具面稳定、拒调清单保持
    let r2 = sync_once_with_store(
        &inv1,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        Some(&store),
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        None,
        None,
        Some(&ledger),
    )
    .await
    .unwrap();
    assert!(r2.changed_plugin_ids.is_empty(), "未变更不得重注册");
    assert!(
        registry_arc.get_tool("ghost").is_some(),
        "工具面不随 sync 轮次缩水"
    );
    assert_eq!(
        ledger.rejected_tool_names(),
        vec![("d1".to_string(), "ghost".to_string())],
        "拒调清单不因无变更轮次漂移"
    );
    // store 保持磁盘声明真相；账本 sanitized 证据保留
    let store_tools: Vec<String> = store
        .read()
        .await
        .iter()
        .find(|m| m.id == "d1")
        .expect("store 应含 d1")
        .capabilities
        .tools
        .iter()
        .map(|t| t.name.clone())
        .collect();
    assert_eq!(store_tools, vec!["t1".to_string(), "ghost".to_string()]);
    let st = ledger.get("d1").expect("账本应含 d1");
    assert_eq!(st.gates.g2_consistency, "sanitized");

    // 第三轮：manifest 编辑（name 变更 → 声明指纹变化）但仍漂移 → 走 G2 复验，
    // ghost 仍判拒但声明 schema 保留——manifest 编辑不得改变工具面数组
    let mut m3 = mk_manifest("d1", "tool", &["t1", "ghost"], false);
    m3.name = "d1-edited".into();
    let mut inv3 = MockInvoker::new(vec![m3]);
    inv3.list_tools.insert(
        "d1".into(),
        json!({ "tools": [{"name": "t1", "description": "t1"}] }),
    );
    let r3 = sync_once_with_store(
        &inv3,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        Some(&store),
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        None,
        None,
        Some(&ledger),
    )
    .await
    .unwrap();
    assert_eq!(
        r3.changed_plugin_ids,
        vec!["d1".to_string()],
        "声明变更须触发复验重注册"
    );
    assert!(
        registry_arc.get_tool("ghost").is_some(),
        "manifest 编辑后声明 schema 仍在工具面（失败桩）"
    );
    assert_eq!(r3.drifted_plugins, vec!["d1".to_string()], "复验漂移可见");
}

/// 回归锚（修复后恢复）：G2 判拒的工具（声明 schema 保留在面、调用显式失败），
/// 实现修复（代码指纹变化、manifest 未动）后由 watcher 复验自动解除失败桩——
/// 不再要求 manifest 再改或重启内核。
#[tokio::test]
async fn sync_revalidates_on_code_change_and_restores_fixed_tool() {
    let scopes = PluginScopeRegistry::new();
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let mut known = HashSet::new();
    let mut hashes = HashMap::new();
    let mut code_hashes = HashMap::new();
    let mut code_fp_streaks = HashMap::new();
    let ledger = crate::contract::ContractLedger::new();

    // 两个内容不同的目录（文件名不同 → 指纹必异），模拟"修复前/后"的代码；
    // stage 记录当前指向，resolver 模拟 loader 的目录解析。
    let dir_old = tempfile::tempdir().unwrap();
    std::fs::write(dir_old.path().join("impl_old.py"), b"v1").unwrap();
    let dir_new = tempfile::tempdir().unwrap();
    std::fs::write(dir_new.path().join("impl_new.py"), b"v2").unwrap();
    let stage = Arc::new(parking_lot::RwLock::new(dir_old.path().to_path_buf()));
    let resolver: Arc<CodeDirResolver> = {
        let stage = stage.clone();
        Arc::new(move |_id: &str| Some(stage.read().clone()))
    };

    // 首轮：声明 [t1, t2]，实现只报 t1 → t2 判拒（声明 schema 保留在面，调用显式失败）
    let mut inv1 = MockInvoker::new(vec![mk_manifest("fix1", "tool", &["t1", "t2"], false)]);
    inv1.list_tools.insert(
        "fix1".into(),
        json!({ "tools": [{"name": "t1", "description": "t1"}] }),
    );
    let r1 = sync_once_with_store_hyst(
        &inv1,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        &mut code_fp_streaks,
        Some(&resolver),
        None,
        Some(&ledger),
    )
    .await
    .unwrap();
    assert_eq!(r1.drifted_plugins, vec!["fix1".to_string()]);
    assert!(
        registry_arc.get_tool("t2").is_some(),
        "t2 首轮按声明注册（失败桩），工具面不缩水"
    );
    assert_eq!(
        ledger.rejected_tool_names(),
        vec![("fix1".to_string(), "t2".to_string())],
        "t2 调用由账本显式拦截"
    );
    assert!(
        inv1.force_unloads.lock().unwrap().is_empty(),
        "基线轮零驱逐"
    );

    // 次轮：实现修复（上报恢复 t1+t2），manifest 未动，仅代码指纹变化。
    // F17 迟滞契约：单次翻转只记候选（幻影防护），本轮零动作。
    *stage.write() = dir_new.path().to_path_buf();
    let inv2 = MockInvoker::new(vec![mk_manifest("fix1", "tool", &["t1", "t2"], false)]);
    let r2 = sync_once_with_store_hyst(
        &inv2,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        &mut code_fp_streaks,
        Some(&resolver),
        None,
        Some(&ledger),
    )
    .await
    .unwrap();
    assert!(
        r2.changed_plugin_ids.is_empty() && inv2.force_unloads.lock().unwrap().is_empty(),
        "单次翻转=候选确认期，不得触发复验/驱逐（F17 幻影防护）"
    );

    // 确认轮：编辑保持（第二次同向确认）——此时触发复验重注册 + 驱逐。
    let inv2b = MockInvoker::new(vec![mk_manifest("fix1", "tool", &["t1", "t2"], false)]);
    let r2b = sync_once_with_store_hyst(
        &inv2b,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        &mut code_fp_streaks,
        Some(&resolver),
        None,
        Some(&ledger),
    )
    .await
    .unwrap();
    assert_eq!(
        r2b.changed_plugin_ids,
        vec!["fix1".to_string()],
        "连续确认后代码指纹变化须触发复验重注册"
    );
    assert_eq!(
        *inv2b.force_unloads.lock().unwrap(),
        vec!["fix1".to_string()],
        "B15-R1：g2 插件代码变更同样驱逐宿主（进程侧新代码不依赖调用时 pull）"
    );
    assert!(
        registry_arc.get_tool("t2").is_some(),
        "修复后的工具经复验解除失败桩（声明 schema 一直在面），无需 manifest 变更或重启"
    );
    assert!(
        ledger.rejected_tool_names().is_empty(),
        "复验通过后拒调清单清空（调用自动放行）"
    );
    let st = ledger.get("fix1").expect("复验后账本应有记录");
    assert_eq!(
        st.gates.g2_consistency, "ok",
        "复验通过即清除净化状态: {:?}",
        st.gates.g2_consistency
    );
    assert!(st.gates.reverified_ts.is_some(), "显式复验通过必留痕");

    // 第三轮：代码/声明都不再变 → 不重验（幂等，不重复 spawn 复核）
    let r3 = sync_once_with_store_hyst(
        &inv2,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        &mut code_fp_streaks,
        Some(&resolver),
        None,
        Some(&ledger),
    )
    .await
    .unwrap();
    assert!(r3.changed_plugin_ids.is_empty(), "未变更不得重注册");
    assert_eq!(
        inv2b.force_unloads.lock().unwrap().len(),
        1,
        "未编辑周期零重复驱逐"
    );
}

// ── BUG-51：观测失败（verify_incomplete）插件的自动复验、预算与终态 ─────────

/// BUG-51：观测失败插件（账本 verify_incomplete）每轮 sync 自动复验——无需等
/// 声明/代码指纹变化；观测恢复即转正（账本 ok + 复验时间戳）。
#[tokio::test]
async fn sync_reverifies_verify_incomplete_plugin_and_promotes_on_recovery() {
    let scopes = PluginScopeRegistry::new();
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let mut known = HashSet::new();
    let mut hashes = HashMap::new();
    let mut code_hashes = HashMap::new();
    let ledger = crate::contract::ContractLedger::new();

    // 首轮：新插件观测失败 → 声明注册 + 账本 verify_incomplete（BUG-51 原状）
    let mut inv1 = MockInvoker::new(vec![mk_manifest("h1", "tool", &["t1"], false)]);
    inv1.list_tools_fail = true;
    let r1 = sync_once_with_store(
        &inv1,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        None,
        None,
        Some(&ledger),
    )
    .await
    .unwrap();
    assert_eq!(r1.tools_registered, 1, "观测失败仍按声明注册（注册面不变）");
    assert_eq!(
        ledger.get("h1").expect("账本应有 h1").gates.g2_consistency,
        "verify_incomplete",
        "账本标记校验未完成"
    );

    // 次轮：spawn/上报恢复，声明与代码指纹均未变 → 仍须复验并转正
    let inv2 = MockInvoker::new(vec![mk_manifest("h1", "tool", &["t1"], false)]);
    let r2 = sync_once_with_store(
        &inv2,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        None,
        None,
        Some(&ledger),
    )
    .await
    .unwrap();
    assert!(
        inv2.list_calls.load(std::sync::atomic::Ordering::Relaxed) > 0,
        "无指纹变化也必须复验 verify_incomplete 插件"
    );
    let st = ledger.get("h1").expect("账本应有 h1");
    assert_eq!(st.gates.g2_consistency, "ok", "观测恢复即转正");
    assert!(st.gates.reverified_ts.is_some(), "转正必留复验时间戳");
    assert_eq!(
        r2.changed_plugin_ids,
        vec!["h1".to_string()],
        "复验重注册走 GAP-6 通道"
    );
}

/// BUG-51：复验预算上限——连续 N 轮复验观测失败后落终态 verify_failed
/// （plugins API 可见原因），且不再逐轮自动重验；代码变更（用户动手修）
/// 重置预算重开复验，修复成功即转正。
#[tokio::test]
async fn verify_incomplete_reverify_budget_expires_to_verify_failed_terminal() {
    let scopes = PluginScopeRegistry::new();
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let mut known = HashSet::new();
    let mut hashes = HashMap::new();
    let mut code_hashes = HashMap::new();
    // F17 迟滞候选表（跨轮持久）：用户修复信号需连续两次同向确认。
    let mut code_fp_streaks = HashMap::new();
    let ledger = crate::contract::ContractLedger::new();
    // 连击账目必须跨轮持久（同一 HashMap 贯穿全部轮次，预算才可累积）
    let mut obs_fail_streaks = HashMap::new();

    // 代码目录 staging（仿 sync_revalidates_on_code_change_and_restores_fixed_tool）
    let dir_old = tempfile::tempdir().unwrap();
    std::fs::write(dir_old.path().join("impl_old.py"), b"v1").unwrap();
    let dir_new = tempfile::tempdir().unwrap();
    std::fs::write(dir_new.path().join("impl_new.py"), b"v2").unwrap();
    let stage = Arc::new(parking_lot::RwLock::new(dir_old.path().to_path_buf()));
    let resolver: Arc<CodeDirResolver> = {
        let stage = stage.clone();
        Arc::new(move |_id: &str| Some(stage.read().clone()))
    };

    // 首轮：新插件观测失败 → 声明注册 + verify_incomplete
    let mut inv_fail = MockInvoker::new(vec![mk_manifest("h2", "tool", &["t1"], false)]);
    inv_fail.list_tools_fail = true;
    sync_once_with_store_hyst(
        &inv_fail,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut obs_fail_streaks,
        &mut code_fp_streaks,
        Some(&resolver),
        None,
        Some(&ledger),
    )
    .await
    .unwrap();
    assert_eq!(
        ledger.get("h2").expect("账本应有 h2").gates.g2_consistency,
        "verify_incomplete"
    );

    // 连续复验失败至预算上限（首轮注册失败不计入复验预算）
    for _ in 0..g2_reverify_max_consecutive_fails() {
        sync_once_with_store_hyst(
            &inv_fail,
            &registry_arc,
            &scopes,
            &mut known,
            &mut None,
            None,
            &mut hashes,
            &mut code_hashes,
            &mut obs_fail_streaks,
            &mut code_fp_streaks,
            Some(&resolver),
            None,
            Some(&ledger),
        )
        .await
        .unwrap();
    }
    let st = ledger.get("h2").expect("账本应有 h2");
    assert_eq!(st.gates.g2_consistency, "verify_failed", "预算超限落终态");
    assert!(
        st.gates.last_error.expect("终态必带原因").contains("复验"),
        "用户可见原因要说明复验失败"
    );

    // 预算耗尽：不再逐轮自动重验（list_calls 零增长）
    let calls_before = inv_fail
        .list_calls
        .load(std::sync::atomic::Ordering::Relaxed);
    sync_once_with_store_hyst(
        &inv_fail,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut obs_fail_streaks,
        &mut code_fp_streaks,
        Some(&resolver),
        None,
        Some(&ledger),
    )
    .await
    .unwrap();
    assert_eq!(
        inv_fail
            .list_calls
            .load(std::sync::atomic::Ordering::Relaxed),
        calls_before,
        "终态后停止单插件自动重验"
    );

    // 用户修复（代码指纹变化）→ 预算重置 → 本轮复验成功 → 转正。
    // F17 迟滞契约：单次翻转=候选确认期（预算未重置，终态继续跳过复验）；
    // 第二次同向确认才认变更。
    *stage.write() = dir_new.path().to_path_buf();
    let inv_ok = MockInvoker::new(vec![mk_manifest("h2", "tool", &["t1"], false)]);
    sync_once_with_store_hyst(
        &inv_ok,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut obs_fail_streaks,
        &mut code_fp_streaks,
        Some(&resolver),
        None,
        Some(&ledger),
    )
    .await
    .unwrap();
    sync_once_with_store_hyst(
        &inv_ok,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut obs_fail_streaks,
        &mut code_fp_streaks,
        Some(&resolver),
        None,
        Some(&ledger),
    )
    .await
    .unwrap();
    let st = ledger.get("h2").expect("账本应有 h2");
    assert_eq!(st.gates.g2_consistency, "ok", "修复后复验通过即转正");
    assert!(st.gates.reverified_ts.is_some(), "转正必留复验时间戳");
}

// ── 首启 venv 供给时序缝（2026-11-26 r297 实证；内核构建退役后供给主体 =
// uv_provision 插件，ADR 2026-11-28-plugin-uv-provision-decouple-kernel D2）──
// 全新覆盖安装首启：sidecar 的 venv 解释器缺失，G2 boot 观测失败挂
// verify_incomplete；uv_provision 插件构建（落用户空间 plugin-venvs/）需数分钟。
// watcher 逐轮复验的连击预算（默认 3 轮）在供给完成前烧完 → 落 verify_failed
// 终态停止自动重验；而终态唯一重开触发（声明/代码指纹变化）对 venv 供给永不
// 成立（供给不触碰插件文件）→ 门禁 503 死锁到手动重启。venv 解释器缺失 =
// 「供给未完成」的自愈态，不是「插件真坏」：此类观测失败必须豁免复验预算，
// watcher 逐轮重观测，venv 就绪即自动复验转正解除门禁。

/// venv 缺失类观测失败不烧复验预算：超预算轮次账本保持 verify_incomplete
/// （不落 verify_failed 终态），供给完成后下一轮复验自动发生并转正（门禁解除）。
#[tokio::test(start_paused = true)]
async fn venv_missing_observe_failure_keeps_reverify_alive_until_provision_recovers() {
    let scopes = PluginScopeRegistry::new();
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let mut known = HashSet::new();
    let mut hashes = HashMap::new();
    let mut code_hashes = HashMap::new();
    let mut code_fp_streaks = HashMap::new();
    let ledger = crate::contract::ContractLedger::new();
    // 连击账目跨轮持久（同一 HashMap 贯穿全部轮次，预算判定才真实）
    let mut obs_fail_streaks = HashMap::new();

    // 首轮：新插件注册，观测失败 = venv 解释器缺失（uv_provision 供给未完成）
    let mut inv_venv_missing = MockInvoker::new(vec![mk_manifest("vp1", "tool", &["t1"], false)]);
    inv_venv_missing.venv_missing_fail = true;
    sync_once_with_store_hyst(
        &inv_venv_missing,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut obs_fail_streaks,
        &mut code_fp_streaks,
        None,
        None,
        Some(&ledger),
    )
    .await
    .unwrap();
    assert_eq!(
        ledger
            .get("vp1")
            .expect("账本应有 vp1")
            .gates
            .g2_consistency,
        "verify_incomplete",
        "venv 缺失观测失败照旧挂校验未完成（门禁拦截语义不变）"
    );

    // 供给完成前：连续超过预算上限的轮次，仍逐轮重观测、不落终态
    let rounds = g2_reverify_max_consecutive_fails() + 2;
    for round in 1..=rounds {
        sync_once_with_store_hyst(
            &inv_venv_missing,
            &registry_arc,
            &scopes,
            &mut known,
            &mut None,
            None,
            &mut hashes,
            &mut code_hashes,
            &mut obs_fail_streaks,
            &mut code_fp_streaks,
            None,
            None,
            Some(&ledger),
        )
        .await
        .unwrap();
        let st = ledger.get("vp1").expect("账本应有 vp1");
        assert_ne!(
            st.gates.g2_consistency, "verify_failed",
            "第 {round} 轮：venv 缺失类失败不得烧预算落终态（装机首启时序缝）"
        );
    }

    // venv 供给完成（观测恢复）：下一轮复验必须真实发生并转正——门禁解除
    let inv_ready = MockInvoker::new(vec![mk_manifest("vp1", "tool", &["t1"], false)]);
    sync_once_with_store_hyst(
        &inv_ready,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut obs_fail_streaks,
        &mut code_fp_streaks,
        None,
        None,
        Some(&ledger),
    )
    .await
    .unwrap();
    assert!(
        inv_ready
            .list_calls
            .load(std::sync::atomic::Ordering::Relaxed)
            > 0,
        "venv 供给完成后必须发生真实复验观测"
    );
    let st = ledger.get("vp1").expect("账本应有 vp1");
    assert_eq!(
        st.gates.g2_consistency, "ok",
        "复验通过即转正（G2 门禁解除）"
    );
    assert!(st.gates.reverified_ts.is_some(), "转正必留复验时间戳");
}

/// 分类器三口径：直败结构化 code 命中；spawn 退避/熔断包装错误（外层 code
/// 已换成 HOST_SPAWN_BACKOFF/BREAKER_OPEN、原错误内嵌「末次错误:」文本）经
/// message 标记命中；无关观测失败不误判（预算照烧语义不变）。
#[test]
fn observe_failure_awaiting_provision_classifies_only_venv_missing() {
    let classify = |code: Option<&str>, message: &str| {
        super::observe_failure_awaiting_provision(&PluginError {
            message: message.to_string(),
            code: code.map(|c| c.to_string()),
            source: None,
        })
    };
    // 直败：结构化 code
    assert!(classify(
        Some(agentos_invoker::VENV_INTERPRETER_MISSING_CODE),
        "任意文本（分类以 code 为准）"
    ));
    // 包装层：code 丢失，message 内嵌标记（模拟「宿主 … spawn 退避中 …；
    // 末次错误: 插件 x 的 venv 解释器缺失…」）
    assert!(classify(
        Some("HOST_SPAWN_BACKOFF"),
        "宿主 plugin:x spawn 退避中（2.7s 后可重试）；末次错误: 插件 x 的 venv 解释器缺失（…）"
    ));
    assert!(classify(
        Some("HOST_SPAWN_BREAKER_OPEN"),
        "宿主 plugin:x 连续 spawn 失败已熔断…末次错误: 插件 x 的 venv 解释器缺失（…）"
    ));
    // 无关错误：不误判（复验预算照烧，终态语义保持）
    assert!(!classify(None, "list_tools boom"));
    assert!(!classify(
        Some("PYPROJECT_MISSING"),
        "插件 x 缺 pyproject.toml"
    ));
    // 防拟合：code 正确但 message 标记缺席、message 命中但 code 无关——
    // 双口径是「或」不是「且」，各自独立命中
    assert!(classify(
        None,
        agentos_invoker::VENV_INTERPRETER_MISSING_MSG_MARKER
    ));
}

/// G2 观测失败分类落 outcome：venv 缺失错误 → observe_awaiting_provision=true
/// （预算豁免依据）；非 venv 观测失败 → false（照旧烧预算落终态）。
#[tokio::test(start_paused = true)]
async fn g2_outcome_marks_awaiting_provision_only_for_venv_missing_failure() {
    let manifest = mk_manifest("vp2", "tool", &["t1"], false);
    let mut inv_venv = MockInvoker::new(vec![manifest.clone()]);
    inv_venv.venv_missing_fail = true;
    let outcome = super::g2_verify_and_sanitize(&inv_venv, manifest.clone()).await;
    assert!(outcome.spawn_failed, "venv 缺失 = 观测失败");
    assert!(
        outcome.observe_awaiting_provision,
        "venv 缺失观测失败必须标记供给未完成（预算豁免依据）"
    );

    let mut inv_generic = MockInvoker::new(vec![manifest.clone()]);
    inv_generic.list_tools_fail = true;
    let outcome = super::g2_verify_and_sanitize(&inv_generic, manifest).await;
    assert!(outcome.spawn_failed, "通用观测失败照旧");
    assert!(
        !outcome.observe_awaiting_provision,
        "非 venv 观测失败不得误标供给未完成（终态语义保持）"
    );
}

/// venv 检查语义·可用面（内核构建退役后的检查者角色，ADR
/// 2026-11-28-plugin-uv-provision-decouple-kernel D2）：venv 解释器可用 =
/// enable 进面——工具注册进表面、账本 ok、零待供给标记、不入调用拦截名单。
#[tokio::test(start_paused = true)]
async fn venv_check_available_enables_plugin_into_surface() {
    let scopes = PluginScopeRegistry::new();
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let mut known = HashSet::new();
    let mut hashes = HashMap::new();
    let mut code_hashes = HashMap::new();
    let mut obs_fail_streaks = HashMap::new();
    let mut code_fp_streaks = HashMap::new();
    let ledger = crate::contract::ContractLedger::new();

    let inv = MockInvoker::new(vec![mk_manifest("chk_ok", "tool", &["t1"], false)]);
    super::sync_once_with_store_hyst(
        &inv,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut obs_fail_streaks,
        &mut code_fp_streaks,
        None,
        None,
        Some(&ledger),
    )
    .await
    .unwrap();

    assert!(
        registry_arc
            .list_tools()
            .iter()
            .any(|t| t.plugin_id == "chk_ok" && t.name == "t1"),
        "venv 可用 = enable 进面：工具必须注册进表面"
    );
    let st = ledger.get("chk_ok").expect("账本应有 chk_ok");
    assert_eq!(st.gates.g2_consistency, "ok", "可用插件账本转正");
    assert_eq!(
        st.gates.awaiting_provision, None,
        "可用面不得携带待供给标记"
    );
    assert!(st.gates.last_error.is_none(), "可用面零缺因");
    assert!(
        !ledger
            .verify_pending_plugin_ids()
            .contains(&"chk_ok".to_string()),
        "可用插件不入调用拦截名单"
    );
}

/// venv 检查语义·不可用面：venv 解释器缺失 = disabled 态——声明注册保留但
/// 调用进拦截名单，插件状态上报缺因（last_error 指明 venv 缺失与供给主体）+
/// 待供给标记（awaiting_provision，供 uv_provision 插件消费决定构建）。
#[tokio::test(start_paused = true)]
async fn venv_check_unavailable_intercepts_and_reports_state() {
    let scopes = PluginScopeRegistry::new();
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let mut known = HashSet::new();
    let mut hashes = HashMap::new();
    let mut code_hashes = HashMap::new();
    let mut obs_fail_streaks = HashMap::new();
    let mut code_fp_streaks = HashMap::new();
    let ledger = crate::contract::ContractLedger::new();

    let mut inv = MockInvoker::new(vec![mk_manifest("chk_dn", "tool", &["t1"], false)]);
    inv.venv_missing_fail = true;
    super::sync_once_with_store_hyst(
        &inv,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut obs_fail_streaks,
        &mut code_fp_streaks,
        None,
        None,
        Some(&ledger),
    )
    .await
    .unwrap();

    let st = ledger.get("chk_dn").expect("账本应有 chk_dn");
    assert_eq!(
        st.gates.g2_consistency, "verify_incomplete",
        "不可用 = 校验未完成态（声明注册保留、调用拦截的 disabled 形态）"
    );
    assert_eq!(
        st.gates.awaiting_provision,
        Some(true),
        "不可用面必须携带待供给标记（uv_provision 构建输入信号）"
    );
    let reason = st.gates.last_error.as_deref().expect("缺因必上报");
    assert!(
        reason.contains("venv 解释器缺失") && reason.contains("uv_provision"),
        "缺因须指明 venv 缺失与供给主体，实际: {reason}"
    );
    assert!(
        ledger
            .verify_pending_plugin_ids()
            .contains(&"chk_dn".to_string()),
        "不可用插件必须进调用拦截名单（disabled 的运行期形态）"
    );
}

/// 合宿成员观测域化（BUG-51 验证链）：本成员带前缀剥前缀保留、他组前缀条目
/// 剔除、裸名保留。健康成员经宿主聚合上报对照后可落 ok（转正链路不失真）。
#[test]
fn member_scoped_actual_tools_keeps_own_and_bare_drops_peers() {
    let actual = vec![
        act("mem1.t1"),
        act("mem1.dot.name"),
        act("peer_mem.other"),
        act("plain_tool"),
    ];
    let scoped = member_scoped_actual_tools(actual, "mem1");
    let names: Vec<&str> = scoped.iter().map(|t| t.name.as_str()).collect();
    assert_eq!(
        names,
        vec!["t1", "dot.name", "plain_tool"],
        "本成员前缀剥掉保留（工具名可含点）；他组前缀剔除；裸名保留"
    );
}

fn act(name: &str) -> agentos_invoker::verify::ActualTool {
    agentos_invoker::verify::ActualTool {
        name: name.to_string(),
        description: None,
        input_schema: json!({"type": "object"}),
    }
}

/// BUG-51 验证链：light 合宿成员经宿主聚合上报（本成员带前缀 + 他组条目）
/// → 成员域化对照干净 → 账本 ok（而非恒 drift），声明工具照常注册。
#[tokio::test]
async fn sync_cohost_member_scoped_verify_lands_ok_not_drift() {
    let scopes = PluginScopeRegistry::new();
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let mut known = HashSet::new();
    let mut hashes = HashMap::new();
    let mut code_hashes = HashMap::new();
    let ledger = crate::contract::ContractLedger::new();

    let mut inv = MockInvoker::new(vec![mk_manifest_light("mem1", &["t1"])]);
    inv.list_tools.insert(
        "mem1".into(),
        json!({ "tools": [
            {"name": "mem1.t1", "description": "t1"},
            {"name": "peer_mem.other", "description": "other"}
        ]}),
    );
    let r = sync_once_with_store(
        &inv,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        None,
        None,
        Some(&ledger),
    )
    .await
    .unwrap();
    assert!(
        r.drifted_plugins.is_empty(),
        "他组成员工具不得计入本成员漂移: {:?}",
        r.drifted_plugins
    );
    assert!(registry_arc.get_tool("t1").is_some(), "声明工具照常注册");
    let st = ledger.get("mem1").expect("账本应登记 mem1");
    assert_eq!(
        st.gates.g2_consistency, "ok",
        "成员域化对照干净 → ok（观测成功可落 ok，转正链路成立）"
    );
}

/// 代码指纹解析缺省臂：无解析器 / 解析不到目录 → 指纹恒 0（复验退化为仅声明
/// 指纹驱动，不误触发）。
#[test]
fn current_code_fp_defaults_to_zero_without_resolver_or_dir() {
    let m = mk_manifest("x1", "tool", &["t"], false);
    assert_eq!(current_code_fp(None, &m), 0, "无解析器 → 0");
    let no_dir: Arc<CodeDirResolver> = Arc::new(|_id: &str| None);
    assert_eq!(current_code_fp(Some(&no_dir), &m), 0, "目录不可得 → 0");
}

/// boot 注册插件锚点：known 预置（boot 已注册）、指纹基线空（watcher 刚启动）
/// → 首轮 sync 只建基线不动作；声明编辑后正常触发复验重注册。
#[tokio::test]
async fn sync_boot_plugin_first_sync_establishes_baseline_without_action() {
    let scopes = PluginScopeRegistry::new();
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let mut known: HashSet<String> = ["boot1".to_string()].into_iter().collect();
    let mut hashes = HashMap::new();
    let mut code_hashes = HashMap::new();

    // 首轮：boot 插件建基线，不重注册
    let inv1 = MockInvoker::new(vec![mk_manifest("boot1", "tool", &["t"], false)]);
    let r1 = sync_once_with_store(
        &inv1,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert!(
        r1.changed_plugin_ids.is_empty() && r1.new_plugin_ids.is_empty(),
        "boot 插件首轮只建基线"
    );

    // 次轮（同 manifest）：基线生效，不动作
    let r2 = sync_once_with_store(
        &inv1,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert!(r2.changed_plugin_ids.is_empty());

    // 第三轮（声明编辑）：触发复验重注册
    let inv3 = MockInvoker::new(vec![mk_manifest("boot1", "tool", &["t2"], false)]);
    let r3 = sync_once_with_store(
        &inv3,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert_eq!(r3.changed_plugin_ids, vec!["boot1".to_string()]);
    assert!(registry_arc.get_tool("t2").is_some(), "新声明工具注册");
    assert!(registry_arc.get_tool("t").is_none(), "旧声明工具摘除");
}

// ── B15-R1：代码指纹检测覆盖全量 sidecar，变化即驱逐宿主 ──────────────────

/// 零工具 light 合宿成员（pipeline 插件形态）——B15 失灵人群：
/// `capabilities` 空，此前被 g2_applicable 闸排除在代码指纹检测外。
fn mk_manifest_light_pipeline(id: &str) -> PluginManifest {
    let v = json!({
        "id": id, "name": id, "version": "1.0.0",
        "plugin_type": "pipeline", "language": "python",
        "host_type": "sidecar", "entry": "python plugin.py",
        "host_group": "light",
        "invoke_entry": "execute",
        "capabilities": {},
    });
    serde_json::from_value(v).expect("valid manifest")
}

/// B15-R1 行为锚（报告 §四 R1 / §六 复现的进程内形态）：
/// 零工具 light 成员 .py 修改 → **无需任何调用** → 一个轮询周期（sync）内
/// 指纹变化 → 宿主被驱逐（下个调用者按新码重建）；未编辑周期零驱逐
/// （回归红线：防指纹抖动引发 respawn 风暴）。
#[tokio::test]
async fn sync_evicts_zero_tool_light_sidecar_on_code_change() {
    let scopes = PluginScopeRegistry::new();
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    // boot 已注册形态（生产：watcher 以 boot manifests 为 initial_ids 启动）——
    // 首轮 sync 走 GAP-6 无基线臂建基线，此后每轮比对。
    let mut known: HashSet<String> = ["conv_mode".to_string()].into_iter().collect();
    let mut hashes = HashMap::new();
    let mut code_hashes = HashMap::new();
    // F17 迟滞候选表（跨轮持久——本测试经 hyst 变体驱动多轮确认）。
    let mut code_fp_streaks = HashMap::new();

    // 两份指纹必然相异的"代码"（不同文件名，免 mtime 粒度抖动），stage 切换
    // 模拟 .py 编辑；真实目录 + 真实指纹函数（关键路径不走 mock）。
    let dir_v1 = tempfile::tempdir().unwrap();
    std::fs::write(dir_v1.path().join("impl_v1.py"), b"v1").unwrap();
    let dir_v2 = tempfile::tempdir().unwrap();
    std::fs::write(dir_v2.path().join("impl_v2.py"), b"v2").unwrap();
    let stage = Arc::new(parking_lot::RwLock::new(dir_v1.path().to_path_buf()));
    let resolver: Arc<CodeDirResolver> = {
        let stage = stage.clone();
        Arc::new(move |_id: &str| Some(stage.read().clone()))
    };

    let m = mk_manifest_light_pipeline("conv_mode");

    // 轮询周期 1：基线轮——建基线，零驱逐
    let inv1 = MockInvoker::new(vec![m.clone()]);
    let r1 = sync_once_with_store_hyst(
        &inv1,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        &mut code_fp_streaks,
        Some(&resolver),
        None,
        None,
    )
    .await
    .unwrap();
    assert!(r1.changed_plugin_ids.is_empty(), "基线轮只建基线不动作");
    assert!(
        inv1.force_unloads.lock().unwrap().is_empty(),
        "基线轮零驱逐"
    );

    // 轮询周期 2：.py 编辑落地（stage → v2），期间**零调用**。
    // F17 迟滞契约：单次翻转只记候选（幻影防护——瞬时 I/O 失败同形态），
    // 连续第二次确认才驱逐。
    *stage.write() = dir_v2.path().to_path_buf();
    let inv2 = MockInvoker::new(vec![m.clone()]);
    sync_once_with_store_hyst(
        &inv2,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        &mut code_fp_streaks,
        Some(&resolver),
        None,
        None,
    )
    .await
    .unwrap();
    assert!(
        inv2.force_unloads.lock().unwrap().is_empty(),
        "单次翻转=候选确认期，不得驱逐（F17 幻影防护）"
    );

    // 轮询周期 3：编辑保持（第二次确认）——此时驱逐（下个调用者拿新代码）。
    let inv2b = MockInvoker::new(vec![m.clone()]);
    sync_once_with_store_hyst(
        &inv2b,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        &mut code_fp_streaks,
        Some(&resolver),
        None,
        None,
    )
    .await
    .unwrap();
    assert_eq!(
        *inv2b.force_unloads.lock().unwrap(),
        vec!["conv_mode".to_string()],
        "连续确认后零调用下代码变更必须驱逐宿主（下个调用者拿新代码）"
    );
    assert_eq!(
        inv2b.list_calls.load(std::sync::atomic::Ordering::Relaxed),
        0,
        "零工具插件不得触发 G2 探测（检测全程零调用）"
    );
    assert_eq!(
        inv2b
            .invoke_calls
            .load(std::sync::atomic::Ordering::Relaxed),
        0,
        "检测全程零工具调用"
    );

    // 轮询周期 4：代码不再变——零驱逐（幂等，不重复 respawn）
    let inv3 = MockInvoker::new(vec![m]);
    let r3 = sync_once_with_store_hyst(
        &inv3,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        &mut code_fp_streaks,
        Some(&resolver),
        None,
        None,
    )
    .await
    .unwrap();
    assert!(
        inv3.force_unloads.lock().unwrap().is_empty(),
        "未编辑周期零误驱逐（防 respawn 风暴）"
    );
    assert!(r3.changed_plugin_ids.is_empty(), "未编辑周期零重注册");
}

/// 有界等待谓词成立（真实 tokio 时钟，10ms 步长轮询）——时序断言禁零延迟 mock。
async fn wait_until(deadline: Duration, mut pred: impl FnMut() -> bool) {
    let start = std::time::Instant::now();
    while !pred() {
        assert!(
            start.elapsed() < deadline,
            "等待谓词超时（{}ms）：时序不变量被破坏",
            deadline.as_millis()
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
}

/// B15-R1 端到端（报告 §六 复现的轮询周期形态）：零工具 light 成员 .py 修改
/// → 不发任何调用 → watcher **轮询周期内**驱逐宿主；随后未编辑周期零重复驱逐。
/// 真实 tokio 时钟 + 可注入扫描周期（50ms 轮询 / 10ms 防抖）断言时序不变量。
#[tokio::test]
async fn watcher_poll_cycle_evicts_zero_tool_light_member_without_any_call() {
    let plugins_dir = tempfile::tempdir().unwrap();
    let dir_v1 = tempfile::tempdir().unwrap();
    std::fs::write(dir_v1.path().join("impl_v1.py"), b"v1").unwrap();
    let dir_v2 = tempfile::tempdir().unwrap();
    std::fs::write(dir_v2.path().join("impl_v2.py"), b"v2").unwrap();
    let stage = Arc::new(parking_lot::RwLock::new(dir_v1.path().to_path_buf()));
    let resolver: Arc<CodeDirResolver> = {
        let stage = stage.clone();
        Arc::new(move |_id: &str| Some(stage.read().clone()))
    };

    let invoker = Arc::new(MockInvoker::new(vec![mk_manifest_light_pipeline(
        "conv_mode",
    )]));
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let handle = PluginWatcher::new(
        plugins_dir.path().to_path_buf(),
        invoker.clone(),
        registry_arc,
        HashSet::from(["conv_mode".to_string()]), // boot 已注册
    )
    .with_code_dir_resolver(resolver)
    .with_debounce(Duration::from_millis(10))
    .with_poll_interval(Duration::from_millis(50))
    .spawn();

    // 不变量 ①：基线轮（首个轮询周期）完成 → 零驱逐
    wait_until(Duration::from_secs(5), || {
        handle.sync_count.load(std::sync::atomic::Ordering::Relaxed) >= 1
    })
    .await;
    assert!(
        invoker.force_unloads.lock().unwrap().is_empty(),
        "基线轮零驱逐"
    );

    // 不变量 ②：编辑 .py（stage → v2）→ 零调用 → 有界轮询周期内驱逐
    *stage.write() = dir_v2.path().to_path_buf();
    wait_until(Duration::from_secs(5), || {
        !invoker.force_unloads.lock().unwrap().is_empty()
    })
    .await;
    assert_eq!(
        invoker.force_unloads.lock().unwrap().as_slice(),
        ["conv_mode".to_string()],
        "轮询周期内必须驱逐宿主（无需任何调用）"
    );
    assert_eq!(
        invoker
            .list_calls
            .load(std::sync::atomic::Ordering::Relaxed),
        0,
        "检测全程零 G2 探测调用"
    );
    assert_eq!(
        invoker
            .invoke_calls
            .load(std::sync::atomic::Ordering::Relaxed),
        0,
        "检测全程零工具调用"
    );

    // 不变量 ③：继续轮询 ≥2 个完整周期（代码不变）→ 不重复驱逐
    let cycles_at_evict = handle.sync_count.load(std::sync::atomic::Ordering::Relaxed);
    wait_until(Duration::from_secs(5), || {
        handle.sync_count.load(std::sync::atomic::Ordering::Relaxed) >= cycles_at_evict + 2
    })
    .await;
    assert_eq!(
        invoker.force_unloads.lock().unwrap().len(),
        1,
        "未编辑周期零重复驱逐（防 respawn 风暴）"
    );
}

#[tokio::test]
async fn dynamic_import_fuse_stops_reobservation_after_max_fails() {
    // 远端不可达的 external MCP：观测永远失败。连击达
    // DYNAMIC_IMPORT_MAX_CONSECUTIVE_FAILS 后 sync 不再触发补观测
    // （list_plugin_tools 零新增调用）；编辑 plugin.json（声明指纹变化）
    // 重置预算后恢复一轮观测。
    let mut m = mk_manifest("hub", "tool", &[], false);
    m.entry = "mcp:external".to_string();
    let mut invoker = MockInvoker::new(vec![m.clone()]);
    invoker.list_tools_fail = true;
    let scopes = PluginScopeRegistry::new();
    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let mut known = HashSet::new();
    let mut hashes = HashMap::new();
    let mut obs_fail = HashMap::new();
    let calls = |inv: &MockInvoker| inv.list_calls.load(std::sync::atomic::Ordering::Relaxed);

    // 第 1 轮走新插件注册闸（失败不计连击）；第 2..=6 轮走 GAP-6 补观测，
    // 每轮失败连击 +1，第 6 轮末达上限 5。
    for _ in 0..6 {
        sync_once_with_store(
            &invoker,
            &registry_arc,
            &scopes,
            &mut known,
            &mut None,
            None,
            &mut hashes,
            &mut HashMap::new(),
            &mut obs_fail,
            None,
            None,
            None,
        )
        .await
        .unwrap();
    }
    assert_eq!(obs_fail.get("hub"), Some(&5), "连击记账达熔断上限");
    let calls_at_fuse = calls(&invoker);

    // 熔断生效：后续 sync 零观测调用（不再 spawn 尝试）
    sync_once_with_store(
        &invoker,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut HashMap::new(),
        &mut obs_fail,
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert_eq!(
        calls(&invoker),
        calls_at_fuse,
        "熔断后零观测调用（不再 spawn 尝试）"
    );

    // 编辑 plugin.json（声明指纹变化）→ 预算重置，恢复一轮观测并重新记账
    m.version = "1.0.1".to_string();
    invoker.manifests = vec![m];
    sync_once_with_store(
        &invoker,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut HashMap::new(),
        &mut obs_fail,
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert!(
        calls(&invoker) > calls_at_fuse,
        "声明变更重置预算后恢复观测"
    );
    assert_eq!(obs_fail.get("hub"), Some(&1), "重置后连击从 1 重计");
}

/// Tier2 根必须进 notify 监听集合（ADR 2026-11-07 分级单副本：env 载体承载
/// boot 解析值）——Tier2 根装卸不靠 60s 轮询兜底，双根待遇一致。
#[test]
fn watch_roots_includes_tier2_plugin_root() {
    // 环境变量是进程全局态：与其它读 tier2 env 的用例互斥。
    static LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());
    let _lock = LOCK.lock().unwrap_or_else(|e| e.into_inner());

    const TIER2_ENV: &str = "AGENTOS_PLUGIN_TIER2_ROOT";
    let tier1 = std::path::PathBuf::from("/plugins/shared");
    let original_tier2 = std::env::var(TIER2_ENV).ok();
    let tmp = tempfile::tempdir().unwrap();

    // ① Tier2 根已交付 → Tier1 + Tier2 双监听
    let tier2 = tmp.path().join("user-root/plugins");
    std::env::set_var(TIER2_ENV, &tier2);
    let roots = watch_roots(&tier1);
    assert_eq!(roots.len(), 2, "Tier1 根 + Tier2 根: {roots:?}");
    assert!(roots.contains(&tier1));
    assert!(
        roots.contains(&tier2),
        "Tier2 根必须在监听集合内: {roots:?}"
    );

    // ② Tier2 与 Tier1 同路径时去重（同路径重复 watch 无意义）
    std::env::set_var(TIER2_ENV, &tier1);
    let overlapped = watch_roots(&tier1);
    assert_eq!(
        overlapped.len(),
        1,
        "与 Tier1 根同路径时应去重: {overlapped:?}"
    );

    // ③ Tier2 未交付/空白 = 仅 Tier1 根
    std::env::remove_var(TIER2_ENV);
    assert_eq!(watch_roots(&tier1), vec![tier1.clone()]);
    std::env::set_var(TIER2_ENV, "   ");
    assert_eq!(watch_roots(&tier1), vec![tier1.clone()], "空白值视同未交付");

    match original_tier2 {
        Some(v) => std::env::set_var(TIER2_ENV, v),
        None => std::env::remove_var(TIER2_ENV),
    }
}

// ── builder 装配面：注入句柄逐项生效（配置对象构造即可观察，无需真跑 watcher） ──

/// `PluginWatcher::new` 的默认装配与各 `with_*` 注入点：每个注入点落位到对应
/// 字段（builder 漏接线会让生产装配静默丢能力，例如 profile 重读根丢失 →
/// 运行期 PUT enabled 不再即时可见）。
#[test]
fn watcher_builders_place_every_injection() {
    let invoker: Arc<dyn PluginInvoker> = Arc::new(MockInvoker::new(vec![]));
    let registry = Arc::new(CapabilityRegistryImpl::new());
    let scopes = Arc::new(PluginScopeRegistry::new());
    let store: ManifestsStore = Arc::new(RwLock::new(Vec::new()));
    let ledger = Arc::new(crate::contract::ContractLedger::new());
    let enabled = Arc::new(tokio::sync::RwLock::new(HashSet::new()));
    let code_dirs: Arc<CodeDirResolver> = Arc::new(|_id: &str| None);
    let root = std::path::PathBuf::from("cfg_root");

    let w = PluginWatcher::new(
        std::path::PathBuf::from("plugins"),
        invoker,
        registry,
        HashSet::from(["boot_id".to_string()]),
    )
    .with_scopes(scopes.clone())
    .with_code_dir_resolver(code_dirs)
    .with_initial_cdylib_ids(HashSet::from(["native_a".to_string()]))
    .with_restart_hook(Arc::new(|| {}))
    .with_manifests_store(store.clone())
    .with_profile_reload(root.clone())
    .with_contract_states(ledger)
    .with_enabled_ids(enabled.clone())
    .with_debounce(Duration::from_millis(7))
    .with_poll_interval(Duration::from_millis(11));

    assert!(Arc::ptr_eq(&w.scopes, &scopes), "scope 表须原样注入");
    assert_eq!(w.known_ids, HashSet::from(["boot_id".to_string()]));
    assert_eq!(
        w.known_cdylib,
        Some(HashSet::from(["native_a".to_string()])),
        "cdylib 基线须注入（否则首轮只建基线不 diff）"
    );
    assert!(w.restart_hook.is_some(), "重启回调须注入");
    assert!(w.code_dirs.is_some(), "代码目录解析器须注入");
    assert!(
        w.manifests_store
            .as_ref()
            .is_some_and(|s| Arc::ptr_eq(s, &store)),
        "manifest 共享 store 须原样注入"
    );
    assert_eq!(w.profile_reload_root.as_deref(), Some(root.as_path()));
    assert!(w.contract_states.is_some(), "契约账本须注入");
    assert!(
        w.enabled_ids
            .as_ref()
            .is_some_and(|s| Arc::ptr_eq(s, &enabled)),
        "启用集合共享句柄须原样注入"
    );
    assert_eq!(w.debounce, Duration::from_millis(7));
    assert_eq!(w.poll_interval, Duration::from_millis(11));
}

/// `with_enablement` 快照注入（非重读路径）：profile 显式 disabled 的判定
/// 生效，且 manifest 自带 enabled 声明优先（合并优先级 = manifest > profile）。
#[test]
fn watcher_with_enablement_snapshot_filters_disabled() {
    use agentos_plugin_loader::{PluginEnablement, PluginProfile};
    let profile: PluginProfile = serde_yaml::from_str(
        "version: 1
plugins:
  off_plugin:
    enabled: false
",
    )
    .expect("测试 profile 应可反序列化");
    let invoker: Arc<dyn PluginInvoker> = Arc::new(MockInvoker::new(vec![]));
    let w = PluginWatcher::new(
        std::path::PathBuf::from("plugins"),
        invoker,
        Arc::new(CapabilityRegistryImpl::new()),
        HashSet::new(),
    )
    .with_enablement(PluginEnablement::with_profile(profile));
    let enablement = w.enablement.as_ref().expect("快照注入须落位");
    assert!(
        !enablement.is_enabled("off_plugin", None),
        "profile 显式 disabled 须让插件不可启用"
    );
    assert!(
        enablement.is_enabled("off_plugin", Some(true)),
        "manifest 自带 enabled 声明优先级高于 profile"
    );
}

/// KE-2 ③-a 热发现 × profile 重读端到端锚：watcher 每趟按文件戳门控取
/// enablement——profile 禁用时插件不注册；写盘启用后下一拍注册（戳变即
/// 重读）；之后未写盘的多拍保持注册（未变复用结果不改变语义）。
#[tokio::test]
async fn watcher_profile_reload_follows_disk_stamp_changes() {
    let config_root = tempfile::tempdir().unwrap();
    let plugins_dir = tempfile::tempdir().unwrap();
    // 钉用户配置层：profile 解析的落点不得是开发机真实用户目录。
    let _user = crate::test_env::pin_user_config_dir(&config_root.path().join("user-config"));
    let kernel_cfg = config_root.path().join("kernel");
    std::fs::create_dir_all(&kernel_cfg).unwrap();
    let profile_path = kernel_cfg.join("default_profile.yaml");
    std::fs::write(
        &profile_path,
        "version: 1\nplugins:\n  toggle:\n    enabled: false\n",
    )
    .unwrap();

    let invoker = Arc::new(MockInvoker::new(vec![mk_manifest(
        "toggle",
        "tool",
        &["t_toggle"],
        false,
    )]));
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let handle = PluginWatcher::new(
        plugins_dir.path().to_path_buf(),
        invoker,
        registry_arc.clone(),
        HashSet::new(),
    )
    .with_profile_reload(config_root.path().to_path_buf())
    .with_debounce(Duration::from_millis(10))
    .with_poll_interval(Duration::from_millis(50))
    .spawn();

    let registered = |registry: &CapabilityRegistryImpl, id: &str| {
        registry.list_tools().iter().any(|t| t.plugin_id == id)
    };

    // 第一拍：盘上 profile 禁用 → 不注册。
    wait_until(Duration::from_secs(5), || {
        handle.sync_count.load(std::sync::atomic::Ordering::Relaxed) >= 1
    })
    .await;
    assert!(
        !registered(&registry_arc, "toggle"),
        "disabled 插件不得进注册表"
    );

    // 写盘启用（内容长度也变，保证文件戳必变）→ 下一拍读新 profile 并注册。
    std::fs::write(
        &profile_path,
        "version: 1\nplugins:\n  toggle:\n    enabled: true\ndefaults:\n  enabled: true\n",
    )
    .unwrap();
    wait_until(Duration::from_secs(5), || {
        registered(&registry_arc, "toggle")
    })
    .await;

    // 后续多拍（profile 不再写盘）：注册面保持，未变复用不得改变语义。
    let at = handle.sync_count.load(std::sync::atomic::Ordering::Relaxed);
    wait_until(Duration::from_secs(5), || {
        handle.sync_count.load(std::sync::atomic::Ordering::Relaxed) >= at + 2
    })
    .await;
    assert!(
        registered(&registry_arc, "toggle"),
        "profile 未变期间已注册插件保持"
    );
}

// ── 诊断留痕：告警/信息路径必须真求值（挂采集订阅，无订阅者时宏体不执行） ──

/// cdylib 集合变更的三种决策路径都要有可观测留痕：
/// ① 开关关闭 → warn（需人工重启）；② 有 hook → info + 回调触发；③ 无 hook → warn。
#[test]
fn cdylib_restart_paths_emit_diagnostics() {
    let (guard, logs) = crate::test_env::capture_logs();
    let _ = &guard;
    let change = CdylibChange {
        added: vec!["new_native".to_string()],
        removed: vec!["gone_native".to_string()],
    };

    assert!(
        !trigger_cdylib_restart_if_enabled(&change, &None, false),
        "开关关闭不触发"
    );
    let fired = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let flag = Arc::clone(&fired);
    let hook: Arc<dyn Fn() + Send + Sync> =
        Arc::new(move || flag.store(true, std::sync::atomic::Ordering::Relaxed));
    assert!(
        trigger_cdylib_restart_if_enabled(&change, &Some(hook), true),
        "开关开 + 有 hook 触发"
    );
    assert!(fired.load(std::sync::atomic::Ordering::Relaxed));
    assert!(
        !trigger_cdylib_restart_if_enabled(&change, &None, true),
        "无 hook 不触发（诚实降级）"
    );

    let text = logs.text();
    assert!(
        text.contains("auto-restart disabled"),
        "开关关闭须留痕可诊断: {text}"
    );
    assert!(
        text.contains("triggering G8 graceful restart"),
        "触发重启须留痕: {text}"
    );
    assert!(
        text.contains("no restart hook wired"),
        "无 hook 降级须留痕: {text}"
    );
    assert!(text.contains("new_native") && text.contains("gone_native"));
}

/// 代码变更驱逐失败（invoker.force_unload 报错）→ warn 留痕且不中断复验
/// （调用时拉取检测兜底是既定降级，不得因驱逐失败放弃重注册）。
#[tokio::test]
async fn reverify_host_evict_failure_is_warned_and_continues() {
    let (guard, logs) = crate::test_env::capture_logs();
    let _ = &guard;
    struct EvictFailInvoker {
        inner: MockInvoker,
    }
    #[async_trait]
    impl PluginInvoker for EvictFailInvoker {
        async fn invoke_pipeline_plugin<'a>(
            &self,
            p: &str,
            c: &PluginContext<'a>,
        ) -> Result<PluginResult, PluginError> {
            self.inner.invoke_pipeline_plugin(p, c).await
        }
        async fn invoke_tool(
            &self,
            p: &str,
            t: &str,
            i: &serde_json::Value,
        ) -> Result<ToolExecutionResult, PluginError> {
            self.inner.invoke_tool(p, t, i).await
        }
        async fn send_lifecycle_hook(
            &self,
            p: &str,
            h: LifecycleHook,
            c: &HookContext,
        ) -> Result<(), PluginError> {
            self.inner.send_lifecycle_hook(p, h, c).await
        }
        async fn discover_new_plugins(&self) -> Result<Vec<PluginManifest>, PluginError> {
            self.inner.discover_new_plugins().await
        }
        async fn list_plugin_tools(&self, p: &str) -> Result<serde_json::Value, PluginError> {
            self.inner.list_plugin_tools(p).await
        }
        async fn force_unload(&self, _plugin_id: &str) -> Result<(), PluginError> {
            Err(PluginError {
                message: "kill refused".into(),
                code: None,
                source: None,
            })
        }
    }

    let m = mk_manifest_light_pipeline("evict_fail");
    // 两份指纹必然相异的"代码"（不同文件名，免 mtime 粒度抖动）：代码指纹只含
    // 「文件名+mtime」，同名文件在 Windows 粗时钟刻度内先后写出 mtime 相同，
    // code_changed 恒 false，驱逐分支整段被跳过。
    let v1 = tempfile::tempdir().unwrap();
    std::fs::write(v1.path().join("impl_v1.py"), b"v1").unwrap();
    let v2 = tempfile::tempdir().unwrap();
    std::fs::write(v2.path().join("impl_v2.py"), b"v2").unwrap();
    let stage = Arc::new(parking_lot::RwLock::new(v1.path().to_path_buf()));
    let resolver: Arc<CodeDirResolver> = {
        let stage = stage.clone();
        Arc::new(move |_id: &str| Some(stage.read().clone()))
    };

    let invoker: EvictFailInvoker = EvictFailInvoker {
        inner: MockInvoker::new(vec![m.clone()]),
    };
    let scopes = PluginScopeRegistry::new();
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let mut known = HashSet::from(["evict_fail".to_string()]);
    let mut code_hashes = HashMap::new();
    let mut code_fp_streaks = HashMap::new();
    let mut hashes = HashMap::new();

    // 基线轮
    sync_once_with_store_hyst(
        &invoker,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        &mut code_fp_streaks,
        Some(&resolver),
        None,
        None,
    )
    .await
    .unwrap();

    // 代码变更 → 驱逐失败（warn）+ 复验继续。
    // F17 迟滞契约：单次翻转=候选确认期（零动作），第二次同向确认才驱逐+复验。
    *stage.write() = v2.path().to_path_buf();
    sync_once_with_store_hyst(
        &invoker,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        &mut code_fp_streaks,
        Some(&resolver),
        None,
        None,
    )
    .await
    .unwrap();
    let r = sync_once_with_store_hyst(
        &invoker,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut code_hashes,
        &mut HashMap::new(),
        &mut code_fp_streaks,
        Some(&resolver),
        None,
        None,
    )
    .await
    .unwrap();
    let text = logs.text();
    assert!(
        text.contains("宿主驱逐失败"),
        "驱逐失败必须 warn 留痕: {text}"
    );
    assert_eq!(
        r.changed_plugin_ids,
        vec!["evict_fail".to_string()],
        "驱逐失败不得中断复验记账"
    );
}

/// 卸载连带（依赖者因提供者消失被一并摘下）须留痕：fail-closed 摘能力是
/// 运维可见事件，静默会让"插件还在目录里却没注册"变成悬案。
#[tokio::test]
async fn uninstall_cascade_emits_diagnostics() {
    let (guard, logs) = crate::test_env::capture_logs();
    let _ = &guard;
    let p: PluginManifest = serde_json::from_value(json!({
        "id": "prov_x", "name": "prov_x", "version": "1.0.0",
        "plugin_type": "tool", "language": "python", "host_type": "sidecar",
        "entry": "python server.py",
        "capabilities": { "services": [{ "name": "x.svc" }] },
    }))
    .unwrap();
    let mut c = mk_manifest("dep_c", "tool", &["tc"], false);
    c.requires_services = vec!["x.svc".to_string()];

    let scopes = PluginScopeRegistry::new();
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let mut known = HashSet::new();
    let mut hashes = HashMap::new();
    let store: ManifestsStore = Arc::new(RwLock::new(Vec::new()));

    // 第 1 轮：p + c 双双注册
    {
        let inv = MockInvoker::new(vec![p.clone(), c.clone()]);
        let r1 = sync_once_with_store(
            &inv,
            &registry_arc,
            &scopes,
            &mut known,
            &mut None,
            Some(&store),
            &mut hashes,
            &mut HashMap::new(),
            &mut HashMap::new(),
            None,
            None,
            None,
        )
        .await
        .unwrap();
        assert_eq!(r1.new_plugin_ids.len(), 2, "首轮两插件都注册");
    }

    // 第 2 轮：p 从磁盘消失 → c 因服务无提供者被连带摘下
    let inv2 = MockInvoker::new(vec![c.clone()]);
    let r2 = sync_once_with_store(
        &inv2,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        Some(&store),
        &mut hashes,
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();

    let text = logs.text();
    assert_eq!(r2.uninstalled, vec!["prov_x".to_string()]);
    assert_eq!(r2.cascade_uninstalled, vec!["dep_c".to_string()]);
    assert!(
        text.contains("依赖的服务已无提供者"),
        "连带摘除须留痕: {text}"
    );
    assert!(
        text.contains("卸载语义：目录消失插件已摘下能力"),
        "卸载留痕须含连带清单: {text}"
    );
}

/// 畸形 output_schema 的拒绝动作必须留痕（注册闸 fail-closed 的审计面）。
#[tokio::test]
async fn malformed_output_schema_rejection_emits_diagnostics() {
    let (guard, logs) = crate::test_env::capture_logs();
    let _ = &guard;
    let m: PluginManifest = serde_json::from_value(json!({
        "id": "p_bad_out", "name": "p_bad_out", "version": "1.0.0",
        "plugin_type": "tool", "language": "python", "host_type": "sidecar",
        "entry": "python server.py",
        "capabilities": { "tools": [
            { "name": "t_bad", "description": "d",
              "output_schema": {"type": "object", "properties": "oops"} }
        ] },
    }))
    .unwrap();
    let invoker = MockInvoker::new(vec![m.clone()]);
    let out = g2_verify_and_sanitize(&invoker, m).await;

    let text = logs.text();
    assert!(out.rejected_tools.contains(&"t_bad".to_string()));
    assert!(
        text.contains("output_schema 声明不合法"),
        "拒绝原因须留痕: {text}"
    );
}

/// 冒烟失败与被拒两分支各留痕（smoke:true 是插件显式投保的注册期体检）。
#[tokio::test]
async fn smoke_rejection_emits_diagnostics() {
    let (guard, logs) = crate::test_env::capture_logs();
    let _ = &guard;
    let mut invoker = MockInvoker::new(vec![mk_manifest_smoke("p_smoke_log", "t_s", true)]);
    invoker.list_tools = std::collections::HashMap::from([(
        "p_smoke_log".into(),
        assert_input_schema_ok(json!({"tools":[{ "name": "t_s" }]})),
    )]);
    invoker.invoke_tool_fail = true;
    let out = g2_verify_and_sanitize(&invoker, mk_manifest_smoke("p_smoke_log", "t_s", true)).await;

    let text = logs.text();
    assert!(out.smoke_failed);
    assert!(
        text.contains("冒烟：调用异常，拒绝该工具"),
        "冒烟异常须留痕: {text}"
    );

    // 工具返回 success=false（非异常）→ 另一分支留痕
    let (guard2, logs2) = crate::test_env::capture_logs();
    let _ = &guard2;
    struct FailResultInvoker;
    #[async_trait]
    impl PluginInvoker for FailResultInvoker {
        async fn invoke_pipeline_plugin<'a>(
            &self,
            _p: &str,
            _c: &PluginContext<'a>,
        ) -> Result<PluginResult, PluginError> {
            unimplemented!("冒烟不走管道调用")
        }
        async fn invoke_tool(
            &self,
            _p: &str,
            _t: &str,
            _i: &serde_json::Value,
        ) -> Result<ToolExecutionResult, PluginError> {
            Ok(ToolExecutionResult::failure("declared capability missing"))
        }
        async fn send_lifecycle_hook(
            &self,
            _p: &str,
            _h: LifecycleHook,
            _c: &HookContext,
        ) -> Result<(), PluginError> {
            unimplemented!("冒烟不走 hook")
        }
        async fn list_plugin_tools(&self, _p: &str) -> Result<serde_json::Value, PluginError> {
            Ok(assert_input_schema_ok(json!({"tools":[{ "name": "t_s" }]})))
        }
    }
    let out2 = g2_verify_and_sanitize(
        &FailResultInvoker,
        mk_manifest_smoke("p_smoke_log", "t_s", true),
    )
    .await;
    let text2 = logs2.text();
    assert!(out2.smoke_failed);
    assert!(
        text2.contains("冒烟：调用返回失败，拒绝该工具"),
        "冒烟返回失败须留痕: {text2}"
    );
}

/// 服务面公告与实际工具不一致（provides 有、工具无）→ warn + drift + 名单上报。
#[tokio::test]
async fn provides_without_backing_tool_is_flagged() {
    let (guard, logs) = crate::test_env::capture_logs();
    let _ = &guard;
    let m: PluginManifest = serde_json::from_value(json!({
        "id": "p_prov", "name": "p_prov", "version": "1.0.0",
        "plugin_type": "tool", "language": "python", "host_type": "sidecar",
        "entry": "python server.py",
        "capabilities": {
            "tools": [{ "name": "declared_only", "description": "d" }],
            "services": [{ "name": "ghost_svc" }]
        },
        "provides": { "capabilities": [{ "namespace": "ghost_svc", "methods": ["status"] }] }
    }))
    .unwrap();
    let mut invoker = MockInvoker::new(vec![m.clone()]);
    invoker.list_tools = std::collections::HashMap::from([(
        "p_prov".into(),
        json!({ "tools": [{"name": "declared_only", "description": "d"}] }),
    )]);
    let out = g2_verify_and_sanitize(&invoker, m).await;

    let text = logs.text();
    assert!(out.drift, "服务公告无工具背书必须判 drift");
    assert_eq!(
        out.rejected_tools,
        vec!["ghost_svc".to_string(), "ghost_svc.status".to_string()],
        "未回铺服务名与缺失服务声明都进拒绝清单（消费侧可见）"
    );
    assert!(
        !out.stub_armed,
        "服务名不是声明工具：无工具可桩，账本保持 drift 而非 sanitized"
    );
    assert!(
        text.contains("公告的服务没有对应已声明工具"),
        "未背书服务须留痕: {text}"
    );
}

/// G2 观测失败 → 保留声明注册 + spawn_failed 标记，且留痕说明"观测失败≠判定失败"。
#[tokio::test]
async fn g2_observe_failure_is_warned_and_keeps_declaration() {
    let (guard, logs) = crate::test_env::capture_logs();
    let _ = &guard;
    let m = mk_manifest("p_obs_fail", "tool", &["t_keep"], false);
    let mut invoker = MockInvoker::new(vec![m.clone()]);
    invoker.list_tools_fail = true;
    let out = g2_verify_and_sanitize(&invoker, m).await;

    let text = logs.text();
    assert!(out.spawn_failed, "观测失败须标记（账本待复验）");
    assert_eq!(out.manifest.capabilities.tools.len(), 1, "声明工具保留");
    assert!(!out.drift, "观测失败不得判漂移");
    assert!(
        text.contains("观测失败（spawn/tools-list）"),
        "重试退避须留痕: {text}"
    );
    assert!(
        text.contains("保留声明注册，待复验"),
        "终局降级须留痕: {text}"
    );
}

/// 动态 MCP 零声明观测导入成功 → 留痕（一行接入的可见证据）。
#[tokio::test]
async fn dynamic_mcp_import_emits_diagnostics() {
    let (guard, logs) = crate::test_env::capture_logs();
    let _ = &guard;
    let mut invoker = MockInvoker::new(vec![mk_manifest_dynamic_mcp("hub_x")]);
    invoker.list_tools.insert(
        "hub_x".into(),
        json!({ "tools": [{"name": "remote_t", "description": "d",
                           "inputSchema": {"type": "object"}}] }),
    );
    let out = g2_verify_and_sanitize(&invoker, mk_manifest_dynamic_mcp("hub_x")).await;

    let text = logs.text();
    assert_eq!(out.manifest.capabilities.tools.len(), 1, "观测即声明");
    assert!(
        text.contains("观测导入 tools/list 全量工具"),
        "导入须留痕: {text}"
    );
}

/// G2 复验漂移（声明与实际不一致）→ warn + drifted_plugins + 失败桩重注册
/// （声明 schema 保留在工具面）。
#[tokio::test]
async fn reverify_drift_emits_diagnostics_and_reregisters_stub() {
    let (guard, logs) = crate::test_env::capture_logs();
    let _ = &guard;
    let m = mk_manifest("drift_p", "tool", &["t1", "t2"], false);
    let mut inv1 = MockInvoker::new(vec![m.clone()]);
    inv1.list_tools.insert(
        "drift_p".into(),
        json!({ "tools": [{"name": "t1", "description": "t1"},
                          {"name": "t2", "description": "t2"}] }),
    );
    let scopes = PluginScopeRegistry::new();
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let mut known = HashSet::new();
    let mut hashes = HashMap::new();

    // 首轮建立基线与注册
    sync_once_with_store(
        &inv1,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert_eq!(registry_arc.list_tools().len(), 2);

    // 第二轮：声明变更（触发复验）+ 实现只剩 t1（漂移）→ t2 判拒后按声明重注册
    // （失败桩，schema 保留在工具面）
    let mut m2 = m;
    m2.version = "1.0.1".to_string();
    let mut inv2 = MockInvoker::new(vec![m2]);
    inv2.list_tools.insert(
        "drift_p".into(),
        json!({ "tools": [{"name": "t1", "description": "t1"}] }),
    );
    let r2 = sync_once_with_store(
        &inv2,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();

    let text = logs.text();
    assert_eq!(r2.drifted_plugins, vec!["drift_p".to_string()]);
    assert!(
        text.contains("相关工具降级为失败桩后重注册"),
        "漂移处置须留痕: {text}"
    );
    assert_eq!(
        registry_arc.list_tools().len(),
        2,
        "声明 schema 保留在工具面（t2 为失败桩，调用由账本拦截）"
    );
}

/// 未声明暴露（实际比声明多）→ 留痕但不拒绝注册（其余能力照常）。
#[tokio::test]
async fn reverify_undeclared_exposure_is_warned_without_rejection() {
    let (guard, logs) = crate::test_env::capture_logs();
    let _ = &guard;
    let m = mk_manifest("extra_p", "tool", &["t_declared"], false);
    let mut inv1 = MockInvoker::new(vec![m.clone()]);
    inv1.list_tools.insert(
        "extra_p".into(),
        json!({ "tools": [{"name": "t_declared", "description": "t_declared"}] }),
    );
    let scopes = PluginScopeRegistry::new();
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let mut known = HashSet::new();
    let mut hashes = HashMap::new();
    sync_once_with_store(
        &inv1,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();

    // 第二轮：声明变更触发复验 + 实现多暴露一个未声明工具 → undeclared（不拒绝注册）
    let mut m2 = m;
    m2.version = "1.0.1".to_string();
    let mut inv2 = MockInvoker::new(vec![m2]);
    inv2.list_tools.insert(
        "extra_p".into(),
        json!({ "tools": [{"name": "t_declared", "description": "t_declared"},
                          {"name": "t_extra", "description": "t_extra"}] }),
    );
    let r2 = sync_once_with_store(
        &inv2,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        None,
        &mut hashes,
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();

    let text = logs.text();
    assert!(
        !r2.changed_plugin_ids.is_empty(),
        "声明变更须触发复验重注册"
    );
    assert!(
        text.contains("存在未声明暴露的工具（不拒绝注册）"),
        "未声明暴露须留痕: {text}"
    );
    assert!(
        registry_arc.get_tool("t_declared").is_some(),
        "已声明工具保留注册"
    );
    assert!(
        registry_arc.get_tool("t_extra").is_none(),
        "未声明工具不进注册面（声明即契约）"
    );
}

/// 动态 MCP 连击达熔断上限的跨越告警（只在跨越时告警一次）。
#[tokio::test]
async fn dynamic_import_fuse_crossing_is_warned_once() {
    let (guard, logs) = crate::test_env::capture_logs();
    let _ = &guard;
    let mut m = mk_manifest("hub_fuse_log", "tool", &[], false);
    m.entry = "mcp:external".to_string();
    let mut invoker = MockInvoker::new(vec![m]);
    invoker.list_tools_fail = true;
    let scopes = PluginScopeRegistry::new();
    let registry_arc = Arc::new(CapabilityRegistryImpl::new());
    let mut known = HashSet::new();
    let mut hashes = HashMap::new();
    let mut obs_fail = HashMap::new();
    for _ in 0..6 {
        sync_once_with_store(
            &invoker,
            &registry_arc,
            &scopes,
            &mut known,
            &mut None,
            None,
            &mut hashes,
            &mut HashMap::new(),
            &mut obs_fail,
            None,
            None,
            None,
        )
        .await
        .unwrap();
    }
    let text = logs.text();
    assert_eq!(obs_fail.get("hub_fuse_log"), Some(&5));
    // 进程级共享采集缓冲下并发用例日志互见：按本用例独有的插件标识限定行计数，
    // 只断言「该插件跨上限只告警一次」（避免逐轮刷日志），不要求缓冲里仅此一条。
    let fuse_lines = text
        .lines()
        .filter(|l| l.contains("连续观测失败达上限") && l.contains("hub_fuse_log"))
        .count();
    assert_eq!(
        fuse_lines, 1,
        "跨越上限只告警一次（避免逐轮刷日志）: {text}"
    );
}

// ── 双源同 id（模式包 repo 份 + 用户份）：用户赢贯通 60s 重验证路径 ────────

/// 写一个带 tools + http 端点的模式包（生产 mode_* 形态：sidecar + 合宿成员外
/// 的普通 sidecar），repo 根与用户根各写一份同 id 同内容。
fn write_full_mode_package(root: &Path, mode_id: &str) {
    let dir = root.join("modes").join(mode_id);
    std::fs::create_dir_all(&dir).unwrap();
    let manifest = json!({
        "id": mode_id, "name": mode_id, "version": "1.0.0",
        "plugin_type": "tool", "language": "python",
        "host_type": "sidecar", "entry": "python -m plugin",
        "capabilities": { "tools": [
            { "name": "mode_tool", "description": "mode_tool" }
        ]},
        "http_endpoints": [{
            "route_id": "r", "method": "GET",
            "path": format!("/ext/{}/foo", mode_id),
            "auth": "none", "handler_capability": "http.handle",
        }],
    });
    std::fs::write(dir.join("plugin.json"), manifest.to_string()).unwrap();
}

/// loader 背书 invoker：discover_new_plugins 委托真实 PluginLoaderImpl（双根
/// 扫描 + 平版包内优先裁决走生产代码，本测试不做发现层替身）；root_paths 逐
/// 轮按预置序列轮转——复现热路径 collect_plugin_roots 曾有的 HashSet 序不稳
/// 定（双源同 id 胜者翻转的机制；2026-11-08 起根序已定化 + 平版包内优先，
/// 本测试锁的是「任序下胜者恒稳定」的端到端契约）。
struct DualRootInvoker {
    loader: std::sync::Arc<agentos_plugin_loader::PluginLoaderImpl>,
    /// 每轮 discover 使用的 root_paths（按调用次序取；耗尽后停在最后一组）。
    root_sequences: std::sync::Mutex<Vec<Vec<String>>>,
    discover_calls: std::sync::atomic::AtomicUsize,
    /// force_unload（宿主驱逐/swap 回退段）调用记录。
    force_unloads: std::sync::Mutex<Vec<String>>,
}

#[async_trait]
impl PluginInvoker for DualRootInvoker {
    async fn invoke_pipeline_plugin<'a>(
        &self,
        _plugin_id: &str,
        _ctx: &PluginContext<'a>,
    ) -> Result<PluginResult, PluginError> {
        unimplemented!("双源同 id 场景不走管道调用")
    }
    async fn invoke_tool(
        &self,
        _plugin_id: &str,
        _tool_name: &str,
        _inputs: &serde_json::Value,
    ) -> Result<ToolExecutionResult, PluginError> {
        Ok(ToolExecutionResult::success(serde_json::json!({})))
    }
    async fn send_lifecycle_hook(
        &self,
        _plugin_id: &str,
        _hook: LifecycleHook,
        _context: &HookContext,
    ) -> Result<(), PluginError> {
        Ok(())
    }
    async fn discover_new_plugins(&self) -> Result<Vec<PluginManifest>, PluginError> {
        // 取本轮 root_paths 后立即放锁（guard 不得跨 await——async_trait 要求 Send）。
        let roots: Vec<String> = {
            let call = self
                .discover_calls
                .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
            let seq = self.root_sequences.lock().unwrap();
            let idx = call.min(seq.len().saturating_sub(1));
            seq[idx].clone()
        };
        let root_refs: Vec<&str> = roots.iter().map(|s| s.as_str()).collect();
        use agentos_core::traits::PluginLoader as _;
        self.loader.discover(&root_refs).await
    }
    async fn list_plugin_tools(&self, _plugin_id: &str) -> Result<serde_json::Value, PluginError> {
        // 与两份磁盘声明一致（同内容双源）——G2 无漂移。
        Ok(json!({ "tools": [{ "name": "mode_tool", "description": "mode_tool" }] }))
    }
    async fn force_unload(&self, plugin_id: &str) -> Result<(), PluginError> {
        self.force_unloads
            .lock()
            .unwrap()
            .push(plugin_id.to_string());
        Ok(())
    }
}

/// 双源同 id 场景（平版）：60s 重验证逐轮把 root_paths 序翻转（模拟热路径
/// HashSet 序不稳定），胜者必须恒稳定在**包内份**（平版包内优先，扫描序无关）
/// ——路由恒可达、零复验驱逐（无 swap）。朴素 last-wins 下第二轮胜者翻面 →
/// 源码目录翻转 → 代码指纹必变 → 复验驱逐 + 路由 revoke/re-register（/ext
/// 间歇 503 的机制链）；平版落用户份则首装有 venv 供给窗（用户副本按
/// provision 契约排除 .venv，包内副本带 venv 交付——2026-11-08 装机实证）。
#[tokio::test]
async fn dual_source_same_id_builtin_wins_no_swap_routes_alive_across_syncs() {
    let builtin = tempfile::tempdir().unwrap();
    let user = tempfile::tempdir().unwrap();
    write_full_mode_package(builtin.path(), "mode_x");
    write_full_mode_package(user.path(), "mode_x");

    let loader = std::sync::Arc::new(agentos_plugin_loader::PluginLoaderImpl::new(
        builtin.path(),
        Some(user.path().to_path_buf()),
    ));
    let builtin_modes = builtin.path().join("modes").to_string_lossy().to_string();
    let user_modes = user.path().join("modes").to_string_lossy().to_string();
    let invoker = DualRootInvoker {
        loader: loader.clone(),
        root_sequences: std::sync::Mutex::new(vec![
            vec![builtin_modes.clone(), user_modes.clone()],
            vec![user_modes, builtin_modes],
        ]),
        discover_calls: std::sync::atomic::AtomicUsize::new(0),
        force_unloads: std::sync::Mutex::new(Vec::new()),
    };

    let registry = Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    // 生产装配形态：代码目录解析 = loader 发现缓存（胜者目录）——胜者翻转时
    // 代码指纹随之变化，正是复验驱逐的触发源。
    let code_dirs: Arc<CodeDirResolver> = Arc::new({
        let loader = loader.clone();
        move |id: &str| {
            use agentos_core::traits::PluginLoader as _;
            loader.get_plugin_dir(id).map(std::path::PathBuf::from)
        }
    });

    let mut known = HashSet::new();
    let mut known_cdylib = None;
    let mut known_hashes = HashMap::new();
    let mut known_code = HashMap::new();
    let mut known_streaks = HashMap::new();

    // 第 1 轮（boot 后首轮）：注册 + 落基线。
    let r1 = sync_once_with_store(
        &invoker,
        &registry,
        &scopes,
        &mut known,
        &mut known_cdylib,
        None,
        &mut known_hashes,
        &mut known_code,
        &mut known_streaks,
        Some(&code_dirs),
        None,
        None,
    )
    .await
    .unwrap();
    assert!(r1.new_plugin_ids.contains(&"mode_x".to_string()));
    assert!(
        registry
            .list_http_routes()
            .iter()
            .any(|d| d.plugin_id == "mode_x"),
        "首轮注册后 /ext 路由必须在册"
    );
    let route_count = registry.list_http_routes().len();

    // 第 2 轮（60s 后，root_paths 序翻转）：胜者必须稳定在用户份——零复验、
    // 零驱逐、路由恒在。
    let r2 = sync_once_with_store(
        &invoker,
        &registry,
        &scopes,
        &mut known,
        &mut known_cdylib,
        None,
        &mut known_hashes,
        &mut known_code,
        &mut known_streaks,
        Some(&code_dirs),
        None,
        None,
    )
    .await
    .unwrap();
    assert!(
        r2.changed_plugin_ids.is_empty(),
        "双源同 id 不得触发复验重注册（胜者翻转 = 目录翻转 = 驱逐循环）: {:?}",
        r2.changed_plugin_ids
    );
    assert!(
        invoker.force_unloads.lock().unwrap().is_empty(),
        "不得驱逐宿主（swap）: {:?}",
        invoker.force_unloads.lock().unwrap()
    );
    let routes_now = registry.list_http_routes();
    assert!(
        routes_now.iter().any(|d| d.plugin_id == "mode_x"),
        "路由必须恒可达"
    );
    assert_eq!(
        routes_now.len(),
        route_count,
        "路由表不得被 revoke/re-register 洗牌"
    );
    // 胜者稳定在包内份（平版包内优先）：源码目录落在 builtin 根（代码指纹
    // 不再振荡；用户副本按 provision 契约无 venv，包内副本带 venv 交付）。
    let dir = {
        use agentos_core::traits::PluginLoader as _;
        loader.get_plugin_dir("mode_x").unwrap()
    };
    assert!(
        std::path::Path::new(&dir).starts_with(builtin.path()),
        "源码目录必须稳定在包内根，got: {dir}"
    );
}

#[tokio::test]
async fn sync_rebuilds_declared_stop_reason_vocabulary() {
    // 停机词声明化（ADR 2026-10-15）集成链：manifest capabilities.stop_reasons
    // 声明 → sync 收束全量重建 core 声明注册表 → from_control_state 折算
    // Failed；插件从发现集消失（卸载）后下一轮重建摘词，回退 Completed 兜底。
    // 测试尾部空重建自清算，不向同二进制并行测试泄漏词汇。
    let word = "decl_chain_sync_word";
    let signed = json!({ "router.stop_reason": word });
    let manifest: PluginManifest = serde_json::from_value(json!({
        "id": "stop_signer", "name": "stop_signer", "version": "1.0.0",
        "plugin_type": "tool", "language": "rust",
        "host_type": "sidecar", "entry": "x",
        "capabilities": { "stop_reasons": [word] },
    }))
    .expect("valid manifest");
    let invoker = MockInvoker::new(vec![manifest]);
    let registry_arc = std::sync::Arc::new(CapabilityRegistryImpl::new());
    let scopes = PluginScopeRegistry::new();
    let store: ManifestsStore = Arc::new(RwLock::new(Vec::new()));
    let mut known = HashSet::new();
    sync_once_with_store(
        &invoker,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        Some(&store),
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    // 词表是进程级全局（LazyLock<RwLock>），同二进制并行兄弟测试的 sync
    // 全量重建可在本测断言窗口内清掉本词（llvm-cov 满批实测一次）——被清
    // 则重跑自身 sync 重进词表，有界重试而非裸断言。
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
    loop {
        match agentos_core::types::RunStatus::from_control_state(&signed) {
            agentos_core::types::RunStatus::Failed => break,
            _ if std::time::Instant::now() < deadline => {
                sync_once_with_store(
                    &invoker,
                    &registry_arc,
                    &scopes,
                    &mut known,
                    &mut None,
                    Some(&store),
                    &mut HashMap::new(),
                    &mut HashMap::new(),
                    &mut HashMap::new(),
                    None,
                    None,
                    None,
                )
                .await
                .unwrap();
                tokio::time::sleep(std::time::Duration::from_millis(50)).await;
            }
            other => panic!("sync 收束后声明词须进 core 词表并折算 Failed，got {other:?}"),
        }
    }
    // 卸载路径：发现集清空 → 重建摘词 → 兜底 Completed（无残留）
    let empty_invoker = MockInvoker::new(vec![]);
    sync_once_with_store(
        &empty_invoker,
        &registry_arc,
        &scopes,
        &mut known,
        &mut None,
        Some(&store),
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert_eq!(
        agentos_core::types::RunStatus::from_control_state(&signed),
        agentos_core::types::RunStatus::Completed,
        "卸载后重建摘词，署名回退缺省兜底"
    );
    // 双跑自清算：兄弟测试的全量重建可能在我们断言后又写入其词集——此处
    // 空重建兜底归零（返回值仅计数，无观察面）
    agentos_core::types::RunStatus::refresh_declared_stop_reasons([]);
    agentos_core::types::RunStatus::refresh_declared_stop_reasons([]);
}

// ── 卡2a：复验预算阈值可配（默认 3）──

#[test]
fn fail_threshold_parses_default_override_invalid_and_zero() {
    // 缺省 = 3（2026-10-17 事故口径：连续 3 轮观测失败即判定不可用）
    assert_eq!(parse_fail_threshold(None), 3);
    assert_eq!(parse_fail_threshold(Some("")), 3);
    // 显式覆盖生效
    assert_eq!(parse_fail_threshold(Some("7")), 7);
    assert_eq!(parse_fail_threshold(Some(" 2 ")), 2);
    // 非法与零/负值不妥协，回默认
    assert_eq!(parse_fail_threshold(Some("abc")), 3);
    assert_eq!(parse_fail_threshold(Some("0")), 3);
    assert_eq!(parse_fail_threshold(Some("-1")), 3);
}

// ── 卡3：verify_failed 跨线通知 ──

#[tokio::test]
async fn verify_failed_crossing_notifies_once_until_recovered() {
    let ledger = crate::contract::ContractLedger::new();
    let m = mk_manifest("vf_plugin", "tool", &["t1"], false);
    let notices = Arc::new(parking_lot::Mutex::new(Vec::<(String, Vec<String>)>::new()));
    let notifier: crate::plugin_notices::UnavailableNotifier = {
        let sink = notices.clone();
        Arc::new(move |n: &crate::plugin_notices::PluginUnavailableNotice| {
            sink.lock().push((n.kind.clone(), n.members.clone()));
        })
    };
    let mut notified = HashSet::new();

    // 未到终态（not_covered）：不通知
    ledger.upsert(crate::contract::PluginContractState::derived(
        &m, true, None,
    ));
    notify_verify_failed_crossings(
        Some(&ledger),
        Some(&notifier),
        &mut notified,
        &["vf_plugin".to_string()],
        None,
    )
    .await;
    assert!(notices.lock().is_empty(), "未跨线不得通知");

    // 落终态 → 恰好一次（重复轮不刷屏）
    ledger.upsert(crate::contract::PluginContractState::verify_failed(
        &m,
        true,
        "预算超限".to_string(),
    ));
    for _ in 0..3 {
        notify_verify_failed_crossings(
            Some(&ledger),
            Some(&notifier),
            &mut notified,
            &["vf_plugin".to_string()],
            None,
        )
        .await;
    }
    assert_eq!(notices.lock().len(), 1, "跨线只报一次");

    // 转正（复验 ok——账本唯一清除口；弱信号 not_covered 因粘滞清不掉终态）
    // → 清账 → 再跨线可再报
    let ok_outcome = crate::plugin_watcher::G2VerifyOutcome {
        manifest: m.clone(),
        rejected_tools: Vec::new(),
        drift: false,
        soft_drift: false,
        spawn_failed: false,
        observe_awaiting_provision: false,
        smoke_failed: false,
        stub_armed: false,
    };
    ledger.upsert(crate::contract::PluginContractState::derived(
        &m,
        true,
        Some(&ok_outcome),
    ));
    notify_verify_failed_crossings(
        Some(&ledger),
        Some(&notifier),
        &mut notified,
        &["vf_plugin".to_string()],
        None,
    )
    .await;
    ledger.upsert(crate::contract::PluginContractState::verify_failed(
        &m,
        true,
        "再次超限".to_string(),
    ));
    notify_verify_failed_crossings(
        Some(&ledger),
        Some(&notifier),
        &mut notified,
        &["vf_plugin".to_string()],
        None,
    )
    .await;
    assert_eq!(notices.lock().len(), 2, "转正后再跨线可再报");

    // 未接线（无账本/无通知器）：no-op 不 panic
    notify_verify_failed_crossings(
        None,
        Some(&notifier),
        &mut notified,
        &["x".to_string()],
        None,
    )
    .await;
    notify_verify_failed_crossings(Some(&ledger), None, &mut notified, &["x".to_string()], None)
        .await;
}

// ── F17：代码指纹迟滞（幻影防护）纯函数核 ──────────────────────────────────

use super::code_change_confirmed;

/// 单次翻转只记候选不触发；回到基线撤销候选；再次偏离重新计数。
#[test]
fn code_change_hysteresis_single_flip_does_not_fire() {
    let mut streaks = HashMap::new();
    // 基线 100：翻转 200 → 候选（连击 1）不触发
    assert!(!code_change_confirmed(Some(100), 200, &mut streaks, "p", 2));
    assert_eq!(streaks.get("p"), Some(&(200, 1)));
    // 回到基线（幻影自愈）→ 候选撤销
    assert!(!code_change_confirmed(Some(100), 100, &mut streaks, "p", 2));
    assert!(!streaks.contains_key("p"), "回到基线必须撤销候选");
    // 再次偏离 → 连击从 1 重新起算，仍不触发
    assert!(!code_change_confirmed(Some(100), 300, &mut streaks, "p", 2));
    assert_eq!(streaks.get("p"), Some(&(300, 1)));
}

/// 连续两次同向翻转 → 第二次触发；触发后回到基线再翻转，重新走确认窗。
#[test]
fn code_change_hysteresis_double_flip_fires_once() {
    let mut streaks = HashMap::new();
    assert!(!code_change_confirmed(Some(100), 200, &mut streaks, "p", 2));
    assert!(code_change_confirmed(Some(100), 200, &mut streaks, "p", 2));
    // 触发后基线由复验面更新为 200 → 回到基线清候选
    assert!(!code_change_confirmed(Some(200), 200, &mut streaks, "p", 2));
    assert!(!streaks.contains_key("p"));
}

/// 振荡序列（A→B→A→B）永不累计连击 → 永不触发（respawn 风暴免疫）。
#[test]
fn code_change_hysteresis_oscillation_never_fires() {
    let mut streaks = HashMap::new();
    for cur in [200u64, 100, 200, 100, 200, 100] {
        assert!(
            !code_change_confirmed(Some(100), cur, &mut streaks, "p", 2),
            "振荡序列第 {cur} 拍不得触发"
        );
    }
}

/// confirmations=1/0 = 旧行为（单样本翻转立即触发）；基线缺失不判变更。
#[test]
fn code_change_hysteresis_respects_legacy_confirmations() {
    let mut streaks = HashMap::new();
    assert!(code_change_confirmed(Some(100), 200, &mut streaks, "p", 1));
    assert!(!streaks.contains_key("p"), "旧语义不留候选");
    assert!(code_change_confirmed(Some(100), 200, &mut streaks, "q", 0));
    // 基线缺失（新插件首轮）：不判变更且不残留候选
    let mut streaks2 = HashMap::new();
    streaks2.insert("p".to_string(), (999, 5));
    assert!(!code_change_confirmed(None, 200, &mut streaks2, "p", 2));
    assert!(!streaks2.contains_key("p"), "基线缺失撤销候选");
}

// ── 同步冷却（1c 风暴降噪）纯函数表 ─────────────────────────────────

/// 连续无变化轮次 → 冷却窗 ×2 指数退避；首轮（streak=0）= 基值。
#[test]
fn sync_cooldown_backs_off_exponentially_from_base() {
    let base = Duration::from_millis(1000);
    let max = Duration::from_secs(60);
    assert_eq!(sync_cooldown_for(0, base, max), base, "有变化轮 = 基值");
    assert_eq!(
        sync_cooldown_for(1, base, max),
        Duration::from_millis(2000),
        "1 轮无变化 = ×2"
    );
    assert_eq!(
        sync_cooldown_for(2, base, max),
        Duration::from_millis(4000),
        "2 轮无变化 = ×4"
    );
}

/// 退避封顶 = max（生产传轮询间隔）：无变化期零额外延迟、不吞轮询节奏。
#[test]
fn sync_cooldown_caps_at_max() {
    let base = Duration::from_millis(1000);
    let max = Duration::from_secs(60);
    assert_eq!(
        sync_cooldown_for(6, base, max),
        max,
        "退避达上限（1000×64 封顶到 60s）"
    );
    assert_eq!(
        sync_cooldown_for(30, base, max),
        max,
        "超长空闲（指数溢出防护）恒 = max"
    );
    // max < base 的病态配置也封在 max（冷却永不超轮询间隔）
    assert_eq!(
        sync_cooldown_for(0, Duration::from_secs(5), Duration::from_millis(500)),
        Duration::from_millis(500)
    );
}

/// 无变化轮判定（退避依据）：任一变更面非空即有变化；全空 = 无变化。
#[test]
fn report_has_changes_covers_all_change_surfaces() {
    let mut r = SyncReport::default();
    assert!(!report_has_changes(&r), "全空报告 = 无变化轮");
    r.new_plugin_ids.push("p".into());
    assert!(report_has_changes(&r));
    let mut r2 = SyncReport::default();
    r2.changed_plugin_ids.push("p".into());
    assert!(report_has_changes(&r2), "GAP-6 变更重注册也算有变化");
    let mut r3 = SyncReport::default();
    r3.uninstalled.push("p".into());
    assert!(report_has_changes(&r3), "卸载也算有变化");
    let r4 = SyncReport {
        cdylib_change: Some(CdylibChange {
            added: vec!["p".into()],
            removed: vec![],
        }),
        ..SyncReport::default()
    };
    assert!(report_has_changes(&r4), "cdylib 集合变更也算有变化");
}
