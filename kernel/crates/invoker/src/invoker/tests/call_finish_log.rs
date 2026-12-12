// @feature: FP-0.2.一 invoker | @ci: rust-test
//! 调用结束行（KE-2 测量钩子）与权限留痕降级的日志契约：
//! 每次调用恰好一条 INFO `Plugin call finished`（含 plugin_id/kind/name/
//! duration_ms/payload_bytes/success + 权限四标志 + enforced=false），取消路径
//! 补 `cancelled=true`；逐调用的 `Plugin permission declaration` 降为 debug。
//!
//! 捕获走本 crate 既有进程级全局缓冲（`captured_events`，tests.rs）——先安装
//! 再断言（callsite interest 按全局 default 注册一次），断言用本用例唯一的
//! plugin_id 过滤（并行用例共享同一缓冲）。

use super::*;

/// 取本用例 plugin_id 的全部结束行（`Plugin call finished`）。
fn finished_lines(plugin_id: &str) -> Vec<String> {
    captured_events()
        .lock()
        .unwrap()
        .iter()
        .filter(|e| {
            e.contains("Plugin call finished") && e.contains(&format!("plugin_id={plugin_id}"))
        })
        .cloned()
        .collect()
}

/// 指定级别 + plugin_id 的权限留痕行数（`Plugin permission declaration`）。
fn count_permission_lines(level: &str, plugin_id: &str) -> usize {
    captured_events()
        .lock()
        .unwrap()
        .iter()
        .filter(|e| {
            e.starts_with(&format!("[{level}]"))
                && e.contains("Plugin permission declaration")
                && e.contains(&format!("plugin_id=\"{plugin_id}\""))
        })
        .count()
}

#[tokio::test]
async fn hook_call_logs_one_finish_line_and_permission_line_drops_to_debug() {
    // 组合插件早退路径：finish(0, true) 照发——"每调用一条结束行"不因早退缺席。
    let _ = captured_events(); // 先安装全局捕获（interest 按全局 default 注册）
    let loader = Arc::new(MockLoader::new());
    loader.add_manifest(hook_manifest("hook_comp", PluginType::Composite));
    let invoker = PluginInvokerImpl::new(loader);
    let ctx = HookContext::new();

    invoker
        .send_lifecycle_hook("hook_comp", LifecycleHook::OnLoad, &ctx)
        .await
        .expect("composite hook ok");

    // 结束行恰一条 INFO，字段齐（kind/name/payload/success + 权限四标志）。
    let lines = finished_lines("hook_comp");
    let buf_len = captured_events().lock().unwrap().len();
    assert_eq!(
        lines.len(),
        1,
        "每次调用恰好一条结束行: {lines:?}（缓冲总行数 {buf_len}）"
    );
    let line = &lines[0];
    assert!(line.starts_with("[INFO]"), "结束行应为 INFO: {line}");
    for needle in [
        "kind=\"hook\"",
        "name=on_load",
        "payload_bytes=0",
        "success=true",
        "network=false",
        "filesystem=false",
        "env_vars=false",
        "system_calls=false",
        "enforced=false",
    ] {
        assert!(line.contains(needle), "结束行缺字段 {needle}: {line}");
    }
    // duration_ms 在面（真值 ≥ 0，占位断言防字段名漂移）。
    assert!(line.contains("duration_ms="), "{line}");
    // 权限留痕降 debug：INFO 级零条，DEBUG 级恰一条（全局缓冲内本用例 id 唯一）。
    assert_eq!(
        count_permission_lines("INFO", "hook_comp"),
        0,
        "逐调用权限留痕不得再打 INFO"
    );
    assert_eq!(count_permission_lines("DEBUG", "hook_comp"), 1);
    // 姊妹行（联网 host 清单）同样降 debug；本用例无网络声明 = 不出现。
    let net_info = captured_events()
        .lock()
        .unwrap()
        .iter()
        .filter(|e| {
            e.starts_with("[INFO]")
                && e.contains("Plugin declared network")
                && e.contains("hook_comp")
        })
        .count();
    assert_eq!(net_info, 0, "联网声明行不得再打 INFO");
}

#[tokio::test]
async fn native_hook_failure_path_still_finishes_with_success_true_and_network_hosts_field() {
    // 非原生钩子：send_hook_via_execute 失败仅 warn（fire-and-forget），
    // 结束行照发且 success=true；声明联网的插件 hosts 字段进结束行（INFO 级
    // 留痕由 debug 降级后的 hosts 字段承接，审计不丢）。
    let _ = captured_events();
    let loader = Arc::new(MockLoader::new());
    let mut manifest = hook_manifest("hook_net", PluginType::Tool);
    manifest.permissions.network.allowed_hosts = vec!["example.com".to_string()];
    loader.add_manifest(manifest);
    let invoker = PluginInvokerImpl::new(loader);
    let ctx = HookContext::new();

    invoker
        .send_lifecycle_hook("hook_net", LifecycleHook::OnUnload, &ctx)
        .await
        .expect("hook ok（投递失败不阻断）");

    let lines = finished_lines("hook_net");
    let buf_len = captured_events().lock().unwrap().len();
    assert_eq!(lines.len(), 1, "{lines:?}（缓冲总行数 {buf_len}）");
    let line = &lines[0];
    assert!(line.contains("kind=\"hook\""), "{line}");
    assert!(line.contains("name=on_unload"), "{line}");
    assert!(line.contains("success=true"), "{line}");
    assert!(line.contains("network=true"), "{line}");
    assert!(line.contains("hosts="), "联网声明须带 hosts 字段: {line}");
    // host 清单本身只在 debug 留痕行出现。
    let net_info = captured_events()
        .lock()
        .unwrap()
        .iter()
        .filter(|e| {
            e.starts_with("[INFO]")
                && e.contains("Plugin declared network")
                && e.contains("hook_net")
        })
        .count();
    let net_debug = captured_events()
        .lock()
        .unwrap()
        .iter()
        .filter(|e| {
            e.starts_with("[DEBUG]")
                && e.contains("Plugin declared network")
                && e.contains("hook_net")
        })
        .count();
    assert_eq!(net_info, 0, "联网声明行不得再打 INFO");
    assert_eq!(net_debug, 1, "联网声明行应可在 debug 级可见");
}

/// 取消路径：守卫未 finish 即 drop → 恰一条 `cancelled=true` 结束行（无
/// success/payload 字段）——WP-H/WP-I 的"起点=结束行−duration_ms"在取消路径
/// 仍有锚。
#[tokio::test]
async fn dropped_guard_emits_cancelled_finish_line_exactly_once() {
    let _ = captured_events();
    let guard = CallFinishGuard::new(
        "cancel_me",
        "tool",
        "file_read".to_string(),
        PermissionTrace {
            network: false,
            filesystem: true,
            env_vars: false,
            system_calls: false,
            hosts: None,
        },
    );
    drop(guard); // 未 finish：模拟调用 future 被丢弃

    let lines = finished_lines("cancel_me");
    let buf_len = captured_events().lock().unwrap().len();
    assert_eq!(lines.len(), 1, "{lines:?}（缓冲总行数 {buf_len}）");
    assert!(lines[0].starts_with("[INFO]"), "{lines:?}");
    for needle in [
        "cancelled=true",
        "kind=\"tool\"",
        "name=file_read",
        "filesystem=true",
    ] {
        assert!(
            lines[0].contains(needle),
            "取消行缺字段 {needle}: {lines:?}"
        );
    }
    assert!(
        !lines[0].contains("success="),
        "取消行不带 success: {lines:?}"
    );
    assert!(
        !lines[0].contains("payload_bytes="),
        "取消行不带 payload: {lines:?}"
    );
}

/// 正常 finish 后 drop 不再补发（done 标记）：一次调用恒一条。
#[tokio::test]
async fn finished_guard_drop_does_not_double_emit() {
    let _ = captured_events();
    let guard = CallFinishGuard::new(
        "done_once",
        "pipeline",
        "task.remind".to_string(),
        PermissionTrace {
            network: false,
            filesystem: false,
            env_vars: false,
            system_calls: false,
            hosts: None,
        },
    );
    guard.finish(42, true);

    let lines = finished_lines("done_once");
    let buf_len = captured_events().lock().unwrap().len();
    assert_eq!(lines.len(), 1, "{lines:?}（缓冲总行数 {buf_len}）");
    assert!(lines[0].contains("payload_bytes=42"), "{lines:?}");
    assert!(lines[0].contains("success=true"), "{lines:?}");
    assert!(lines[0].contains("name=task.remind"), "{lines:?}");
    assert!(!lines[0].contains("cancelled="), "{lines:?}");
}

/// 精简 manifest（钩子路径够用；非声明字段走缺省）。
fn hook_manifest(id: &str, plugin_type: PluginType) -> PluginManifest {
    PluginManifest {
        restricted_capabilities: Vec::new(),
        force_include_tools: Vec::new(),
        state: None,
        id: id.to_string(),
        name: id.to_string(),
        description: None,
        version: "1.0.0".to_string(),
        plugin_type,
        language: "yaml".to_string(),
        host_type: HostType::InProcess,
        host_group: None,
        entry: String::new(),
        capabilities: Default::default(),
        requires_services: vec![],
        permissions: Default::default(),
        priority: 100,
        mcp: None,
        lifecycle: None,
        native: None,
        requires_content: None,
        invoke_entry: None,
        config_files: vec![],
        http_endpoints: vec![],
        ui_schema: None,
        contributes: None,
        enabled: None,
        activation: None,
        provides: None,
        visibility: Default::default(),
        persistent_fields: vec![],
        aux_venvs: Vec::new(),
        export_fields: vec![],
    }
}
