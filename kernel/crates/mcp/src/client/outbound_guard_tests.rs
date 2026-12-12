//! 出网守卫单测（ip_address_blocked / is_outbound_url_allowed / ENV_GUARD 串行面）。
//! 自 client.rs 拆出（文件长度闸 2026-12-11）；挂载：client.rs `mod outbound_guard_tests`。
//! 尾部 connect 路径用例原在 `mod tests`，与守卫语义同簇，一并归位。
use super::*;

#[test]
fn test_private_and_special_ipv4_blocked() {
    for ip in [
        "10.0.0.1",
        "172.16.0.1",
        "172.31.255.255",
        "192.168.1.1",
        "169.254.169.254", // 云元数据
        "100.64.0.1",      // CGNAT
        "0.0.0.1",
        "224.0.0.1",
        "240.0.0.1",
    ] {
        let addr: std::net::IpAddr = ip.parse().unwrap();
        assert!(ip_address_blocked(addr, false), "应拦截 {ip}");
    }
}

#[test]
fn test_loopback_and_public_allowed() {
    let _guard = ENV_GUARD.lock().unwrap_or_else(|p| p.into_inner());
    let loopback: std::net::IpAddr = "127.0.0.1".parse().unwrap();
    assert!(!ip_address_blocked(loopback, false), "环回默认放行");
    assert!(ip_address_blocked(loopback, true), "加固模式禁环回");

    let v6_loopback: std::net::IpAddr = "::1".parse().unwrap();
    assert!(!ip_address_blocked(v6_loopback, false));

    for ip in ["8.8.8.8", "1.1.1.1", "223.5.5.5"] {
        let addr: std::net::IpAddr = ip.parse().unwrap();
        assert!(!ip_address_blocked(addr, false), "公网应放行 {ip}");
    }
}

#[test]
fn test_ipv6_special_blocked() {
    for ip in ["fc00::1", "fd12:3456::1", "fe80::1", "ff02::1", "::"] {
        let addr: std::net::IpAddr = ip.parse().unwrap();
        assert!(ip_address_blocked(addr, false), "应拦截 {ip}");
    }
}

#[test]
fn test_outbound_url_guard() {
    let _guard = ENV_GUARD.lock().unwrap_or_else(|p| p.into_inner());
    // 私网/元数据 → 拒绝
    assert!(is_outbound_url_allowed("http://192.168.1.5:8080/sse").is_err());
    assert!(is_outbound_url_allowed("http://10.0.0.2:3000").is_err());
    assert!(is_outbound_url_allowed("http://169.254.169.254/latest/meta-data").is_err());
    // 环回/localhost → 放行（本地 LLM 网关合法用例；localhost 解析到环回）
    assert!(is_outbound_url_allowed("http://127.0.0.1:11434").is_ok());
    assert!(is_outbound_url_allowed("http://localhost:11434").is_ok());
    // 公网 → 放行
    assert!(is_outbound_url_allowed("https://api.openai.com/v1").is_ok());
    // 非法 URL → fail-closed
    assert!(is_outbound_url_allowed("not-a-url").is_err());
}

/// 主机名解析成功且解析到禁止网段 → 拒绝（主机名分支的拦截路径）。
/// 用 /etc/hosts 级语义：`localtest.me` 之类公共 DNS 不可依赖，
/// 故用本机名 + 显式 IPv6 字面量替代，仅验证"解析成功即逐个校验"。
#[test]
fn test_outbound_url_guard_rejects_resolved_private_host() {
    // 字面 IPv6 私网/特殊段（走字面 IP 分支，与主机名分支同判据）
    for url in [
        "http://[fc00::1]:8080/sse",
        "http://[fe80::1]:8080",
        "http://[::]:8080",
        "http://[ff02::1]:8080",
    ] {
        assert!(
            is_outbound_url_allowed(url).is_err(),
            "IPv6 特殊段应拒绝: {url}"
        );
    }
    // 对照：IPv6 公网字面量放行
    assert!(is_outbound_url_allowed("http://[2001:4860:4860::8888]:443").is_ok());
}

/// 无 host 的 URL（file 协议 / 空 host）→ fail-closed 拒绝。
#[test]
fn test_outbound_url_guard_rejects_urls_without_host() {
    for url in ["file:///etc/passwd", "unix:///tmp/sock"] {
        assert!(
            is_outbound_url_allowed(url).is_err(),
            "无 host 的 URL 应拒绝: {url}"
        );
    }
}

/// 加固模式（AGENTOS_MCP_BLOCK_LOOPBACK=1）连环回一并拒绝——
/// 环境变量经进程 globals，故本用例串行化在自身内完成（设置-断言-恢复）。
#[test]
fn test_outbound_url_guard_block_loopback_env_hardens() {
    let _guard = ENV_GUARD.lock().unwrap_or_else(|p| p.into_inner());
    // 先确保未加固时环回放行（对照基线）
    std::env::remove_var("AGENTOS_MCP_BLOCK_LOOPBACK");
    assert!(is_outbound_url_allowed("http://127.0.0.1:11434").is_ok());

    std::env::set_var("AGENTOS_MCP_BLOCK_LOOPBACK", "1");
    assert!(
        is_outbound_url_allowed("http://127.0.0.1:11434").is_err(),
        "加固模式应禁环回"
    );
    assert!(
        is_outbound_url_allowed("http://[::1]:11434").is_err(),
        "加固模式应禁 IPv6 环回"
    );
    // 公网不受加固影响
    assert!(is_outbound_url_allowed("https://api.openai.com/v1").is_ok());

    std::env::remove_var("AGENTOS_MCP_BLOCK_LOOPBACK");
}

/// 出网守卫的 fail-closed 面：无 host 的 URL（如 file 形态）与解析失败
/// 主机名（不误伤内网私有 DNS → 放行）两条边界。
#[tokio::test]
async fn outbound_guard_rejects_hostless_url_and_allows_unresolvable() {
    let mut client = McpClient::new_http("file:///tmp/mcp.sock", HashMap::new(), None);
    let err = client.connect().await.unwrap_err();
    assert!(
        matches!(err, McpError::ConnectionFailed { .. }),
        "无 host 的 URL 必须拒连，实际 {err:?}"
    );
    // 解析失败的主机名：无法分类 → 放行（不误伤私有 DNS），随后的连接
    // 失败来自网络层而非守卫——断言不是"命中禁止网段"文案即可。
    let mut client = McpClient::new_http(
        "http://mcp-nonexistent-host.invalid:9/mcp",
        HashMap::new(),
        None,
    );
    match client.connect().await {
        Ok(()) => {}
        Err(McpError::ConnectionFailed { message }) => assert!(
            !message.contains("命中禁止网段"),
            "解析失败应按放行处理（不误判禁止网段），实际: {message}"
        ),
        Err(e) => panic!("预期连接层错误，实际 {e:?}"),
    }
}
