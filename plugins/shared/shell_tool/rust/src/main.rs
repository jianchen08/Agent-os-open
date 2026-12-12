//! shell_tool 二进制边车入口：MCP stdio 服务端。
//!
//! 每个请求独立 task 分发（`write_stdin` 可在 `shell` 长跑期间到达）；stdout
//! 写入串行化。EOF 或 `notifications/on_unload` 时终止全部会话再退出。

mod exec;
mod mcp;
mod output;
mod sessions;
mod tools;

use std::sync::Arc;

use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::sync::Mutex;

use sessions::SessionStore;

#[tokio::main(flavor = "multi_thread")]
async fn main() {
    let store = Arc::new(SessionStore::new());
    let stdout = Arc::new(Mutex::new(tokio::io::stdout()));
    let mut lines = BufReader::new(tokio::io::stdin()).lines();
    loop {
        let line = match lines.next_line().await {
            Ok(Some(line)) => line,
            Ok(None) => break,
            Err(error) => {
                eprintln!("[shell_tool] stdin 读取失败: {error}");
                break;
            }
        };
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        let request: Value = match serde_json::from_str(line) {
            Ok(request) => request,
            Err(error) => {
                eprintln!("[shell_tool] JSON-RPC 帧解析失败: {error}");
                continue;
            }
        };
        dispatch(Arc::clone(&store), Arc::clone(&stdout), request);
    }
    shutdown_all(&store).await;
}

fn dispatch(store: Arc<SessionStore>, stdout: Arc<Mutex<tokio::io::Stdout>>, request: Value) {
    let id = request.get("id").cloned();
    let Some(method) = request
        .get("method")
        .and_then(|value| value.as_str())
        .map(str::to_string)
    else {
        return;
    };
    let params = request.get("params").cloned();
    let is_notification = id.is_none();

    if method == "notifications/on_unload" {
        tokio::spawn(async move {
            shutdown_all(&store).await;
            std::process::exit(0);
        });
        return;
    }
    if is_notification {
        return;
    }
    tokio::spawn(async move {
        let response = match method.as_str() {
            "initialize" => mcp::success_response(
                id.unwrap_or(Value::Null),
                mcp::initialize_result(params.as_ref()),
            ),
            "tools/list" => {
                mcp::success_response(id.unwrap_or(Value::Null), mcp::tools_list_result())
            }
            "tools/call" => {
                let arguments = params
                    .as_ref()
                    .and_then(|params| params.get("arguments"))
                    .cloned()
                    .unwrap_or_else(|| json!({}));
                let name = params
                    .as_ref()
                    .and_then(|params| params.get("name"))
                    .and_then(|value| value.as_str())
                    .unwrap_or_default()
                    .to_string();
                let outcome = tools::call_tool(&store, &name, &arguments).await;
                mcp::success_response(id.unwrap_or(Value::Null), mcp::tool_result(outcome))
            }
            "ping" => mcp::success_response(id.unwrap_or(Value::Null), json!({})),
            other => mcp::error_response(
                id.unwrap_or(Value::Null),
                -32601,
                &format!("method not found: {other}"),
            ),
        };
        if let Ok(mut frame) = serde_json::to_string(&response) {
            frame.push('\n');
            let mut stdout = stdout.lock().await;
            if let Err(error) = stdout.write_all(frame.as_bytes()).await {
                eprintln!("[shell_tool] stdout 写入失败: {error}");
            } else {
                let _ = stdout.flush().await;
            }
        }
    });
}

async fn shutdown_all(store: &Arc<SessionStore>) {
    for session in store.all() {
        session.terminate(false).await;
    }
}
