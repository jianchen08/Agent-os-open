// @feature: FP-0.2.一 插件协议 | @ci: rust-test
//! initialize 声明面单测：build_declared_capabilities(true/false)、动态 namespace 派生、
//! 实时派生（缺陷E boot 竞态回归）。
//! 自 client.rs 拆出（文件长度闸 2026-12-11）；挂载：client.rs `mod tests` 内
//! `mod tests_declared_capabilities`。
use super::*;
use serde_json::json;

#[test]
fn test_declared_capabilities_when_router_present() {
    // router 存在时，声明全部标准能力（含 service-registry / tool-executor）。
    // logger / config-reader 已作为死能力删除（W-A8+M），不再声明。
    let caps = build_declared_capabilities(true);
    for ns in [
        "pipeline-executor",
        "tenant-context",
        "event-bus",
        "metrics",
        "tool-executor",
        "service-registry",
        "frontend",
    ] {
        assert!(
            caps.get(ns).is_some(),
            "build_declared_capabilities(true) 缺少 {ns}——sidecar 拿不到该 capability 句柄"
        );
    }
    for dead in ["logger", "config-reader"] {
        assert!(
            caps.get(dead).is_none(),
            "死能力 {dead} 不应再声明给 sidecar"
        );
    }
}

#[test]
fn test_declared_capabilities_when_no_router() {
    // 无 router 时声明空，sidecar 反调会被拒。
    let caps = build_declared_capabilities(false);
    assert!(caps.as_object().map(|o| o.is_empty()).unwrap_or(true));
}

/// 可变 namespace 集合的 mock router：模拟「注册发生在宿主握手之后」
/// （缺陷E boot 竞态：chat.send_message 晚于部分宿主 initialize）。
struct MutableNsRouter {
    namespaces: std::sync::Mutex<Vec<String>>,
}
#[async_trait::async_trait]
impl crate::capability::CapabilityRouter for MutableNsRouter {
    async fn handle(
        &self,
        _capability: &str,
        _method: &str,
        _params: Value,
    ) -> Result<Value, McpError> {
        Ok(json!({}))
    }
    fn known_namespaces(&self) -> Vec<String> {
        self.namespaces.lock().unwrap().clone()
    }
}

#[tokio::test]
async fn declared_capabilities_reflects_live_router_namespaces() {
    // 缺陷E（台账 R2）：声明面必须**实时**派生自 router——boot 竞态窗口
    // 里 chat 注册晚于握手，若声明面在客户端构造期定格，宿主重握手也拿
    // 不到 chat（重载刷新无从谈起）。实时派生下，注册后的 declared_
    // capabilities()（initialize 与 reload_member 共用）必含新 namespace。
    let router = Arc::new(MutableNsRouter {
        namespaces: std::sync::Mutex::new(vec!["pipeline-executor".to_string()]),
    });
    let client =
        McpClient::new_stdio("definitely_missing_cmd_e", vec![]).with_router(router.clone());
    let before = client.declared_capabilities();
    assert!(before.get("chat").is_none(), "前置：注册前声明面无 chat");

    router.namespaces.lock().unwrap().push("chat".to_string());

    let after = client.declared_capabilities();
    assert!(
        after.get("chat").is_some(),
        "注册后声明面必须实时含 chat（重载刷新声明面的前提）"
    );
    assert!(
        after.get("pipeline-executor").is_some(),
        "既有 namespace 保留"
    );
}

#[test]
fn test_declared_capabilities_from_dynamic_namespaces() {
    // 从 router 提供的动态 namespace 列表派生声明。
    // 这是 M2 的收口：initialize 声明与白名单统一到注册表单一来源。
    let namespaces = vec![
        "pipeline-executor".to_string(),
        "human-interaction".to_string(), // 注册表里动态加的，不在 STANDARD_CAPABILITIES
    ];
    let caps = build_declared_capabilities_from_namespaces(&namespaces);
    assert!(caps.get("pipeline-executor").is_some());
    assert!(
        caps.get("human-interaction").is_some(),
        "动态注册的 namespace 必须出现在 initialize 声明里"
    );
    assert_eq!(
        caps.as_object().map(|o| o.len()).unwrap_or(0),
        2,
        "声明数量应等于 namespace 数量"
    );
}
