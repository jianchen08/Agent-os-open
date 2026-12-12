//! MCP stdio 协议层：JSON-RPC 单行帧、initialize / tools/list / tools/call。
//!
//! 线协议与返回信封同现行 SDK 约定：成功 `content[0].text` 是业务 JSON；
//! 业务失败仍走 `content`（`success:false` 信封），协议错误走 JSON-RPC error。

use serde_json::{json, Value};

use crate::tools::ToolOutcome;

pub const SERVER_NAME: &str = "shell_tool";
pub const SERVER_VERSION: &str = "0.1.0";
pub const DEFAULT_PROTOCOL_VERSION: &str = "2024-11-05";

pub fn initialize_result(params: Option<&Value>) -> Value {
    let protocol_version = params
        .and_then(|params| params.get("protocolVersion"))
        .and_then(|value| value.as_str())
        .unwrap_or(DEFAULT_PROTOCOL_VERSION);
    json!({
        "protocolVersion": protocol_version,
        "capabilities": {"tools": {}},
        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}
    })
}

pub fn tools_list_result() -> Value {
    json!({"tools": crate::tools::tool_definitions()})
}

/// 工具结果 → MCP CallToolResult。
pub fn tool_result(outcome: ToolOutcome) -> Value {
    match outcome {
        ToolOutcome::Success(data) => call_result(data, false),
        ToolOutcome::Failure { error, error_code } => call_result(
            json!({"success": false, "error": error, "error_code": error_code}),
            false,
        ),
        ToolOutcome::UnknownTool(name) => call_result(
            json!({"success": false, "error": format!("tool not found: {name}"), "error_code": "UNKNOWN_TOOL"}),
            true,
        ),
    }
}

fn call_result(data: Value, is_error: bool) -> Value {
    let text = serde_json::to_string(&data).unwrap_or_else(|_| "{}".to_string());
    json!({
        "content": [{"type": "text", "text": text}],
        "isError": is_error
    })
}

pub fn success_response(id: Value, result: Value) -> Value {
    json!({"jsonrpc": "2.0", "id": id, "result": result})
}

pub fn error_response(id: Value, code: i64, message: &str) -> Value {
    json!({"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": message}})
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn initialize_echoes_requested_protocol_version() {
        let result = initialize_result(Some(&json!({"protocolVersion": "2025-06-18"})));
        assert_eq!(result["protocolVersion"], "2025-06-18");
        assert_eq!(result["serverInfo"]["name"], "shell_tool");
        assert!(result["capabilities"]["tools"].is_object());
    }

    #[test]
    fn initialize_defaults_to_codex_era_protocol_version() {
        let result = initialize_result(None);
        assert_eq!(result["protocolVersion"], DEFAULT_PROTOCOL_VERSION);
    }

    #[test]
    fn tool_result_serializes_business_failure_without_is_error() {
        let result = tool_result(ToolOutcome::Failure {
            error: "boom".into(),
            error_code: "E".into(),
        });
        assert_eq!(result["isError"], false);
        let payload: Value =
            serde_json::from_str(result["content"][0]["text"].as_str().unwrap()).unwrap();
        assert_eq!(payload["success"], false);
        assert_eq!(payload["error_code"], "E");
    }

    #[test]
    fn unknown_tool_is_protocol_error_payload() {
        let result = tool_result(ToolOutcome::UnknownTool("nope".into()));
        assert_eq!(result["isError"], true);
        let payload: Value =
            serde_json::from_str(result["content"][0]["text"].as_str().unwrap()).unwrap();
        assert_eq!(payload["error_code"], "UNKNOWN_TOOL");
    }

    #[test]
    fn success_envelope_has_jsonrpc_shape() {
        let response = success_response(json!(1), json!({"ok": true}));
        assert_eq!(response["jsonrpc"], "2.0");
        assert_eq!(response["id"], 1);
        assert!(response.get("error").is_none());
    }
}
