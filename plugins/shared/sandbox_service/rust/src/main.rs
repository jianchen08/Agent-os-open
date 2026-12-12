//! sandbox_service 二进制边车。
//!
//! 两种模式：
//! - 默认：MCP stdio 服务端，对内核暴露 `sandbox.capabilities` /
//!   `sandbox.endpoint` 两个服务（零工具）；启动时拉起同目录自身的
//!   `--exec-server` 子进程，读其 stdout 首行（执行器监听地址）后对内核报告。
//! - `--exec-server`：Codex 执行器薄入口，调 `codex_exec_server::run_main`
//!   在本地回环开 WebSocket 监听（缺省 `ws://127.0.0.1:0` 临时端口）。
//!
//! 沙箱本体是搬运的 Codex 执行器；本文件只做进程监督与协议接线，编排/沙箱
//! 变换全在执行器库内。

use std::process::Stdio;
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, Command};
use tokio::sync::Mutex;

const DEFAULT_PROTOCOL_VERSION: &str = "2024-11-05";
const DEFAULT_LISTEN_URL: &str = "ws://127.0.0.1:0";
const STARTUP_TIMEOUT: Duration = Duration::from_secs(60);

struct ExecServerState {
    endpoint: Option<String>,
    child: Option<Child>,
}

impl ExecServerState {
    fn available(&self) -> bool {
        self.endpoint.is_some()
    }
}

#[tokio::main(flavor = "multi_thread")]
async fn main() {
    let args: Vec<String> = std::env::args().collect();
    if args.iter().any(|arg| arg == "--exec-server") {
        run_exec_server(&args).await;
        return;
    }
    run_sidecar().await;
}

/// 执行器薄入口：Codex exec-server 原样运行。
async fn run_exec_server(args: &[String]) {
    let listen_url = arg_value(args, "--listen").unwrap_or_else(|| DEFAULT_LISTEN_URL.to_string());
    let exe = match std::env::current_exe() {
        Ok(exe) => exe,
        Err(error) => {
            eprintln!("[sandbox_service] 取自身路径失败: {error}");
            std::process::exit(1);
        }
    };
    let runtime_paths = match codex_exec_server::ExecServerRuntimeOptions::new(exe, None) {
        Ok(paths) => paths,
        Err(error) => {
            eprintln!("[sandbox_service] 执行器运行参数构造失败: {error}");
            std::process::exit(1);
        }
    };
    let http_client_factory = codex_http_client::HttpClientFactory::new(
        codex_http_client::OutboundProxyPolicy::ReqwestDefault,
    );
    if let Err(error) =
        codex_exec_server::run_main(&listen_url, runtime_paths, http_client_factory).await
    {
        eprintln!("[sandbox_service] 执行器退出: {error}");
        std::process::exit(1);
    }
}

fn arg_value(args: &[String], key: &str) -> Option<String> {
    let index = args.iter().position(|arg| arg == key)?;
    args.get(index + 1).cloned()
}

async fn run_sidecar() {
    let state = Arc::new(Mutex::new(ExecServerState {
        endpoint: None,
        child: None,
    }));
    if let Err(error) = start_exec_server(Arc::clone(&state)).await {
        eprintln!("[sandbox_service] 执行器启动失败（服务报不可用）: {error}");
    }

    let stdout = Arc::new(Mutex::new(tokio::io::stdout()));
    let mut lines = BufReader::new(tokio::io::stdin()).lines();
    loop {
        match lines.next_line().await {
            Ok(Some(line)) => {
                let line = line.trim();
                if line.is_empty() {
                    continue;
                }
                let request: Value = match serde_json::from_str(line) {
                    Ok(request) => request,
                    Err(error) => {
                        eprintln!("[sandbox_service] JSON-RPC 帧解析失败: {error}");
                        continue;
                    }
                };
                let id = request.get("id").cloned();
                let Some(method) = request
                    .get("method")
                    .and_then(|value| value.as_str())
                    .map(str::to_string)
                else {
                    continue;
                };
                if method == "notifications/on_unload" {
                    shutdown(Arc::clone(&state)).await;
                    std::process::exit(0);
                }
                let Some(id) = id else {
                    continue;
                };
                let params = request.get("params").cloned();
                let response = handle_request(&state, &method, params, id).await;
                if let Ok(mut frame) = serde_json::to_string(&response) {
                    frame.push('\n');
                    let mut writer = stdout.lock().await;
                    if writer.write_all(frame.as_bytes()).await.is_err() {
                        break;
                    }
                    let _ = writer.flush().await;
                }
            }
            Ok(None) => break,
            Err(error) => {
                eprintln!("[sandbox_service] stdin 读取失败: {error}");
                break;
            }
        }
    }
    shutdown(Arc::clone(&state)).await;
}

async fn start_exec_server(state: Arc<Mutex<ExecServerState>>) -> Result<(), String> {
    let exe = std::env::current_exe().map_err(|error| format!("取自身路径失败: {error}"))?;
    let mut command = Command::new(&exe);
    command
        .arg("--exec-server")
        .arg("--listen")
        .arg(DEFAULT_LISTEN_URL)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .kill_on_drop(true);
    #[cfg(windows)]
    {
        // 执行器进程不继承宿主控制台：否则 PowerShell 可能把输出写到控制台
        // 而不是管道，调用方读不到 stdout。
        command.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    let mut child = command
        .spawn()
        .map_err(|error| format!("拉起执行器失败: {error}"))?;
    let Some(stdout) = child.stdout.take() else {
        return Err("执行器 stdout 未接管".to_string());
    };
    let mut reader = BufReader::new(stdout);
    let mut first_line = String::new();
    let read = tokio::time::timeout(STARTUP_TIMEOUT, reader.read_line(&mut first_line)).await;
    let endpoint = match read {
        Ok(Ok(0)) => return Err("执行器启动即退出".to_string()),
        Ok(Ok(_)) => first_line.trim().to_string(),
        Ok(Err(error)) => return Err(format!("读执行器监听地址失败: {error}")),
        Err(_) => return Err("等待执行器监听地址超时".to_string()),
    };
    if !endpoint.starts_with("ws://") {
        return Err(format!("执行器首行非监听地址: {endpoint}"));
    }
    // 首行之后的 stdout 是执行器日志：持续排空防管道阻塞。
    tokio::spawn(async move {
        let mut rest = String::new();
        loop {
            rest.clear();
            match reader.read_line(&mut rest).await {
                Ok(0) | Err(_) => break,
                Ok(_) => eprintln!("[sandbox_service] exec-server: {}", rest.trim_end()),
            }
        }
    });
    let mut guard = state.lock().await;
    guard.endpoint = Some(endpoint.clone());
    guard.child = Some(child);
    Ok(())
}

async fn handle_request(
    state: &Arc<Mutex<ExecServerState>>,
    method: &str,
    params: Option<Value>,
    id: Value,
) -> Value {
    match method {
        "initialize" => {
            let protocol_version = params
                .as_ref()
                .and_then(|params| params.get("protocolVersion"))
                .and_then(|value| value.as_str())
                .unwrap_or(DEFAULT_PROTOCOL_VERSION);
            success(
                id,
                json!({
                    "protocolVersion": protocol_version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "sandbox_service", "version": "0.1.0"}
                }),
            )
        }
        "tools/list" => success(id, json!({"tools": service_definitions()})),
        "tools/call" => {
            let name = params
                .as_ref()
                .and_then(|params| params.get("name"))
                .and_then(|value| value.as_str())
                .unwrap_or_default();
            let payload = match name {
                "sandbox.capabilities" => sandbox_capabilities(state).await,
                "sandbox.endpoint" => sandbox_endpoint(state).await,
                other => {
                    return success(id, tool_error(format!("service not found: {other}")));
                }
            };
            success(
                id,
                json!({
                    "content": [{"type": "text", "text": serde_json::to_string(&payload).unwrap_or_default()}],
                    "isError": false
                }),
            )
        }
        "ping" => success(id, json!({})),
        other => json!({
            "jsonrpc": "2.0",
            "id": id,
            "error": {"code": -32601, "message": format!("method not found: {other}")}
        }),
    }
}

async fn sandbox_capabilities(state: &Arc<Mutex<ExecServerState>>) -> Value {
    let guard = state.lock().await;
    let available = guard.available();
    json!({
        "available": available,
        "executor": "codex-exec-server",
        "os": std::env::consts::OS,
        "backends": platform_backends(),
    })
}

async fn sandbox_endpoint(state: &Arc<Mutex<ExecServerState>>) -> Value {
    let guard = state.lock().await;
    match &guard.endpoint {
        Some(url) => json!({"url": url, "transport": "websocket"}),
        None => {
            json!({"success": false, "error": "执行器未启动", "error_code": "EXECUTOR_UNAVAILABLE"})
        }
    }
}

fn platform_backends() -> Value {
    if cfg!(windows) {
        json!([{
            "name": "restricted_token",
            "available": false,
            "reason": "受限令牌辅助二进制（codex-windows-sandbox-setup / codex-command-runner）随包分发与提权链未收口（B2 余项）"
        }])
    } else if cfg!(target_os = "macos") {
        json!([{"name": "seatbelt", "available": true}])
    } else {
        json!([{"name": "bwrap", "available": true}, {"name": "linux_native", "available": true}])
    }
}

fn success(id: Value, result: Value) -> Value {
    json!({"jsonrpc": "2.0", "id": id, "result": result})
}

/// 服务面规格：G2 用 tools/list 对照 manifest 声明面，服务必须出现在这里
/// （与 Python SDK 把 capabilities.services 注册为工具的口径一致）。manifest
/// 的 `capabilities.tools` 为空，故这些条目不会进 LLM 工具面。
fn service_definitions() -> Value {
    json!([
        {
            "name": "sandbox.capabilities",
            "description": "本机可用的沙箱后端与不可用原因",
            "inputSchema": {"type": "object", "properties": {}},
            "outputSchema": {
                "type": "object",
                "properties": {
                    "available": {"type": "boolean"},
                    "executor": {"type": "string"},
                    "os": {"type": "string"},
                    "backends": {"type": "array", "items": {"type": "object"}}
                }
            }
        },
        {
            "name": "sandbox.endpoint",
            "description": "执行器接入点（本地回环 WebSocket 地址）",
            "inputSchema": {"type": "object", "properties": {}},
            "outputSchema": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "transport": {"type": "string"}
                }
            }
        }
    ])
}

fn tool_error(message: String) -> Value {
    json!({
        "content": [{"type": "text", "text": serde_json::to_string(&json!({
            "success": false, "error": message, "error_code": "UNKNOWN_SERVICE"
        })).unwrap_or_default()}],
        "isError": true
    })
}

async fn shutdown(state: Arc<Mutex<ExecServerState>>) {
    let mut guard = state.lock().await;
    guard.endpoint = None;
    if let Some(child) = guard.child.as_mut() {
        let _ = child.kill().await;
    }
    guard.child = None;
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn arg_value_parses_listen_url() {
        let args = vec![
            "sandbox_service".to_string(),
            "--exec-server".to_string(),
            "--listen".to_string(),
            "ws://127.0.0.1:1234".to_string(),
        ];
        assert_eq!(
            arg_value(&args, "--listen").as_deref(),
            Some("ws://127.0.0.1:1234")
        );
        assert_eq!(arg_value(&args, "--missing"), None);
    }

    #[test]
    fn platform_backends_are_non_empty() {
        let backends = platform_backends();
        assert!(!backends.as_array().unwrap().is_empty());
    }

    #[tokio::test]
    async fn endpoint_reports_unavailable_before_executor_starts() {
        let state = Arc::new(Mutex::new(ExecServerState {
            endpoint: None,
            child: None,
        }));
        let payload = sandbox_endpoint(&state).await;
        assert_eq!(payload["error_code"], "EXECUTOR_UNAVAILABLE");
        let capabilities = sandbox_capabilities(&state).await;
        assert_eq!(capabilities["available"], false);
    }

    #[tokio::test]
    async fn endpoint_reports_url_when_started() {
        let state = Arc::new(Mutex::new(ExecServerState {
            endpoint: Some("ws://127.0.0.1:7777".to_string()),
            child: None,
        }));
        let payload = sandbox_endpoint(&state).await;
        assert_eq!(payload["url"], "ws://127.0.0.1:7777");
        assert_eq!(payload["transport"], "websocket");
    }

    #[tokio::test]
    async fn unknown_service_is_protocol_error() {
        let state = Arc::new(Mutex::new(ExecServerState {
            endpoint: None,
            child: None,
        }));
        let response = handle_request(
            &state,
            "tools/call",
            Some(json!({"name": "sandbox.nope"})),
            json!(1),
        )
        .await;
        assert_eq!(response["result"]["isError"], true);
    }

    #[tokio::test]
    async fn tools_list_exposes_services_for_g2() {
        let state = Arc::new(Mutex::new(ExecServerState {
            endpoint: None,
            child: None,
        }));
        let list = handle_request(&state, "tools/list", None, json!(1)).await;
        let names: Vec<&str> = list["result"]["tools"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|tool| tool.get("name").and_then(|value| value.as_str()))
            .collect();
        assert_eq!(names, vec!["sandbox.capabilities", "sandbox.endpoint"]);
        let init = handle_request(
            &state,
            "initialize",
            Some(json!({"protocolVersion": "2025-06-18"})),
            json!(2),
        )
        .await;
        assert_eq!(init["result"]["protocolVersion"], "2025-06-18");
        assert_eq!(init["result"]["serverInfo"]["name"], "sandbox_service");
    }
}
