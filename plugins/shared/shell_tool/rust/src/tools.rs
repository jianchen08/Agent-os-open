//! 两个工具（shell / write_stdin）的规格与处理器。
//!
//! 字段以 Codex `exec_command` / `write_stdin` 为底、按本仓取舍：
//! `command` → `cmd`、`working_dir` → `workdir`、`timeout` → `yield_time_ms`、
//! 进程句柄 → `session_id`。等待、轮询、写入、中断语义照 Codex 的处理器。

use std::sync::Arc;

use serde_json::{json, Value};

use crate::exec::{build_invocation, kill_prefix};
use crate::sessions::{SessionStore, MAX_SESSIONS};

pub const DEFAULT_SHELL_YIELD_MS: u64 = 10_000;
pub const MIN_SHELL_YIELD_MS: u64 = 250;
pub const MAX_SHELL_YIELD_MS: u64 = 30_000;
pub const WINDOWS_MIN_YIELD_MS: u64 = 10_000;
pub const DEFAULT_EMPTY_POLL_MS: u64 = 5_000;
pub const MAX_EMPTY_POLL_MS: u64 = 300_000;
pub const DEFAULT_WRITE_POLL_MS: u64 = 250;
pub const MAX_WRITE_POLL_MS: u64 = 30_000;
pub const DEFAULT_MAX_OUTPUT_TOKENS: usize = 10_000;

#[derive(Debug)]
pub enum ToolOutcome {
    Success(Value),
    Failure { error: String, error_code: String },
    UnknownTool(String),
}

impl ToolOutcome {
    fn failure(error: impl Into<String>, error_code: &str) -> Self {
        Self::Failure {
            error: error.into(),
            error_code: error_code.to_string(),
        }
    }
}

/// 工具面规格——与 plugin.json 的 `capabilities.tools` 同源同形。
pub fn tool_definitions() -> Value {
    json!([
        {
            "name": "shell",
            "description": "执行一条命令。在 yield_time_ms 内结束返回 exit_code 与全部输出；到上限仍在运行返回 session_id 与已捕获输出，进程不死，用 write_stdin 轮询/写入/中断。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "cmd": {"type": "string", "description": "要执行的命令原文"},
                    "workdir": {"type": "string", "description": "工作目录；缺省为会话工作空间（容器内缺省 /workspace）"},
                    "yield_time_ms": {
                        "type": "integer",
                        "description": "等待上限毫秒（缺省 10000，范围 250–30000；Windows 下限 10000）。到上限未结束返回 session_id，进程继续运行。",
                        "default": 10000,
                        "minimum": 250,
                        "maximum": 30000
                    },
                    "max_output_tokens": {"type": "integer", "description": "本次返回的输出 token 预算（缺省 10000）", "default": 10000},
                    "tty": {"type": "boolean", "description": "交互会话语义：tty=true 时 write_stdin 可写入 stdin", "default": false},
                    "login": {"type": "boolean", "description": "POSIX shell 是否以登录 shell 启动（bash/zsh/sh 生效）", "default": false},
                    "shell": {"type": "string", "description": "显式 shell 家族：bash|zsh|sh|pwsh|powershell|cmd；缺省由执行环境路由决定"}
                },
                "required": ["cmd"]
            },
            "outputSchema": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "integer"},
                    "output": {"type": "string"},
                    "exit_code": {"type": "integer"},
                    "original_token_count": {"type": "integer"},
                    "wall_time_ms": {"type": "integer"},
                    "status": {"type": "string", "enum": ["running", "completed"]}
                },
                "required": ["output", "status"]
            },
            "_meta": {"render": {"card": "terminal"}}
        },
        {
            "name": "write_stdin",
            "description": "操作由 shell 启动的会话：chars 为空是轮询（等满 yield_time_ms，进程退出提前返回）；chars 非空是写入，tty 会话写入 stdin，非 tty 会话上 ETX 触发中断、其余输入报错。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "integer", "description": "shell 工具返回的会话标识"},
                    "chars": {"type": "string", "description": "要写入的文本；空串 = 轮询", "default": ""},
                    "yield_time_ms": {"type": "integer", "description": "等待上限毫秒（空轮询缺省 5000、上限 300000；非空写入缺省 250、上限 30000）"},
                    "max_output_tokens": {"type": "integer", "description": "本次返回的输出 token 预算（缺省 10000）", "default": 10000}
                },
                "required": ["session_id"]
            },
            "outputSchema": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "integer"},
                    "output": {"type": "string"},
                    "exit_code": {"type": "integer"},
                    "original_token_count": {"type": "integer"},
                    "wall_time_ms": {"type": "integer"},
                    "status": {"type": "string", "enum": ["running", "completed"]}
                },
                "required": ["output", "status"]
            },
            "_meta": {"render": {"card": "terminal"}}
        }
    ])
}

pub async fn call_tool(store: &Arc<SessionStore>, name: &str, args: &Value) -> ToolOutcome {
    match name {
        "shell" => run_shell(store, args).await,
        "write_stdin" => run_write_stdin(store, args).await,
        other => ToolOutcome::UnknownTool(other.to_string()),
    }
}

async fn run_shell(store: &Arc<SessionStore>, args: &Value) -> ToolOutcome {
    let Some(command) = string_arg(args, "cmd")
        .map(str::trim)
        .filter(|c| !c.is_empty())
    else {
        return ToolOutcome::failure("cmd 不能为空", "MISSING_COMMAND");
    };
    let owner = owner_from_args(args);
    let container_id = string_arg(args, "_container_id");
    let container_workdir = string_arg(args, "_container_workdir");
    let exec_backend = args.get("_exec_backend").filter(|v| v.is_object());
    let workdir = match resolve_workdir(args, container_id, container_workdir) {
        Some(workdir) => workdir,
        None => {
            return ToolOutcome::failure(
                "workdir/workspace 未注入，拒绝在未锚定目录执行命令",
                "WORKSPACE_NOT_INJECTED",
            )
        }
    };
    let shell = string_arg(args, "shell");
    let profile = string_arg(args, "_execution_profile");
    let login = bool_arg(args, "login", false);
    let tty = bool_arg(args, "tty", false);
    let yield_ms = clamp_shell_yield(args.get("yield_time_ms"));
    let max_tokens = max_tokens_arg(args);

    let invocation = match build_invocation(
        command,
        shell,
        login,
        profile,
        container_id,
        exec_backend,
        container_workdir,
        Some(&workdir),
        cfg!(windows),
    ) {
        Ok(invocation) => invocation,
        Err(error) => return ToolOutcome::failure(error, "INVALID_SHELL"),
    };
    let kill_prefix = kill_prefix(container_id, exec_backend);

    let Some(session_id) = store.allocate() else {
        return ToolOutcome::failure(
            format!("并发会话已达上限 {MAX_SESSIONS}，先结束已有会话再试"),
            "TOO_MANY_SESSIONS",
        );
    };
    let session = match crate::sessions::Session::spawn(
        session_id,
        invocation.clone(),
        tty,
        owner,
        kill_prefix,
    )
    .await
    {
        Ok(session) => session,
        Err(error) => {
            return ToolOutcome::failure(format!("命令启动失败: {error}"), "SPAWN_FAILED")
        }
    };
    store.insert(Arc::clone(&session));
    let finished = session.wait_for(yield_ms).await;
    ToolOutcome::Success(session.render(finished, Some(max_tokens)))
}

async fn run_write_stdin(store: &Arc<SessionStore>, args: &Value) -> ToolOutcome {
    let session_id = match int_arg(args, "session_id") {
        Some(id) => id,
        None => return ToolOutcome::failure("session_id 必须是整数", "INVALID_SESSION_ID"),
    };
    let Some(session) = store.get(session_id) else {
        return ToolOutcome::failure(
            format!("会话不存在或已结束: {session_id}"),
            "SESSION_NOT_FOUND",
        );
    };
    let caller_owner = owner_from_args(args);
    if !owner_allowed(caller_owner.as_deref(), session.owner.as_deref()) {
        return ToolOutcome::failure(
            format!("会话 {session_id} 属于已标识的其他会话，越权访问被拒绝"),
            "SESSION_FORBIDDEN",
        );
    }
    let chars = args.get("chars").and_then(|v| v.as_str()).unwrap_or("");
    let max_tokens = max_tokens_arg(args);
    if chars.is_empty() {
        let yield_ms = clamp_poll_yield(args.get("yield_time_ms"), true);
        let finished = session.wait_for(yield_ms).await;
        return ToolOutcome::Success(session.render(finished, Some(max_tokens)));
    }
    if session.finished.load(std::sync::atomic::Ordering::SeqCst) {
        return ToolOutcome::failure(
            format!("会话 {session_id} 已结束，不能再写入"),
            "SESSION_EXITED",
        );
    }
    if !session.tty && chars != "\u{3}" {
        return ToolOutcome::failure(
            "当前会话不是 tty，非空写入只接受中断字符 ETX(\\x03)",
            "STDIN_NOT_TTY",
        );
    }
    if chars == "\u{3}" && !session.tty {
        session.terminate(true).await;
    } else if let Err(error) = session.write_stdin(chars).await {
        return ToolOutcome::failure(error, "STDIN_WRITE_FAILED");
    }
    let yield_ms = clamp_poll_yield(args.get("yield_time_ms"), false);
    let finished = session.wait_for(yield_ms).await;
    ToolOutcome::Success(session.render(finished, Some(max_tokens)))
}

fn resolve_workdir<'a>(
    args: &'a Value,
    container_id: Option<&'a str>,
    container_workdir: Option<&'a str>,
) -> Option<String> {
    if let Some(workdir) = string_arg(args, "workdir").filter(|w| !w.trim().is_empty()) {
        return Some(workdir.to_string());
    }
    if container_id.is_some() {
        if let Some(container_workdir) = container_workdir.filter(|w| !w.is_empty()) {
            return Some(container_workdir.to_string());
        }
        return Some("/workspace".to_string());
    }
    string_arg(args, "_workspace")
        .or_else(|| string_arg(args, "workspace"))
        .map(str::to_string)
}

/// 调用方会话身份（owner）。
///
/// 只认内核注入的身份键，身份的主承重面是 `_call_context`：内核 tool-executor
/// 在调用前剥离 args 级 `_owner`/`_call_context`，再把自己构造的 `_call_context`
/// 合入 args——顶层 `_owner`/`thread_id` 仅在内核显式注入时在场，会话身份
/// `thread_id` 平时落在 `_call_context` 里。`thread_id` 是会话级身份（后台命令
/// 跨轮次轮询须同属一个会话）；它缺席时（后台任务管道）回落 `pipeline_id`，
/// 任务之间互斥。
///
/// 不能用 `session_id`：本工具里它是进程会话号，shell 与 write_stdin 的取值不同；
/// workspace/project_root 是工作目录，不是身份。
pub fn owner_from_args(args: &Value) -> Option<String> {
    for key in ["_owner", "thread_id", "_thread_id"] {
        if let Some(owner) = identity_text(args.get(key)) {
            return Some(owner);
        }
    }
    let call_context = args.get("_call_context").and_then(Value::as_object);
    for key in ["thread_id", "pipeline_id"] {
        if let Some(owner) = call_context.and_then(|context| identity_text(context.get(key))) {
            return Some(owner);
        }
    }
    None
}

/// 身份键取值 → 非空文本；空白串与非整数标量（不构成身份）返回 None。
fn identity_text(value: Option<&Value>) -> Option<String> {
    let value = value?;
    if let Some(text) = value.as_str() {
        let text = text.trim();
        return (!text.is_empty()).then(|| text.to_string());
    }
    (value.as_i64().is_some() || value.as_u64().is_some()).then(|| value.to_string())
}

fn owner_allowed(caller: Option<&str>, session: Option<&str>) -> bool {
    match (caller, session) {
        (None, None) => true,
        (Some(caller), Some(session)) => caller == session,
        _ => false,
    }
}

fn string_arg<'a>(args: &'a Value, key: &str) -> Option<&'a str> {
    args.get(key)
        .and_then(|value| value.as_str())
        .map(str::trim)
        .filter(|value| !value.is_empty())
}

fn bool_arg(args: &Value, key: &str, default: bool) -> bool {
    args.get(key)
        .and_then(|value| value.as_bool())
        .unwrap_or(default)
}

fn int_arg(args: &Value, key: &str) -> Option<i64> {
    let value = args.get(key)?;
    if let Some(number) = value.as_i64() {
        return Some(number);
    }
    value.as_str()?.trim().parse().ok()
}

fn max_tokens_arg(args: &Value) -> usize {
    args.get("max_output_tokens")
        .and_then(|value| value.as_u64())
        .map(|value| value as usize)
        .unwrap_or(DEFAULT_MAX_OUTPUT_TOKENS)
        .max(1)
}

fn clamp_shell_yield(value: Option<&Value>) -> u64 {
    let mut yield_ms = value
        .and_then(|value| value.as_u64())
        .unwrap_or(DEFAULT_SHELL_YIELD_MS);
    if cfg!(windows) {
        yield_ms = yield_ms.max(WINDOWS_MIN_YIELD_MS);
    }
    yield_ms.clamp(MIN_SHELL_YIELD_MS, MAX_SHELL_YIELD_MS)
}

fn clamp_poll_yield(value: Option<&Value>, empty: bool) -> u64 {
    let default = if empty {
        DEFAULT_EMPTY_POLL_MS
    } else {
        DEFAULT_WRITE_POLL_MS
    };
    let maximum = if empty {
        MAX_EMPTY_POLL_MS
    } else {
        MAX_WRITE_POLL_MS
    };
    let yield_ms = value.and_then(|value| value.as_u64()).unwrap_or(default);
    yield_ms.clamp(250, maximum)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shell_requires_command() {
        let runtime = tokio::runtime::Runtime::new().unwrap();
        let store = Arc::new(SessionStore::new());
        let outcome = runtime.block_on(call_tool(&store, "shell", &json!({})));
        match outcome {
            ToolOutcome::Failure { error_code, .. } => assert_eq!(error_code, "MISSING_COMMAND"),
            other => panic!("unexpected: {other:?}"),
        }
    }

    #[test]
    fn shell_requires_anchored_workdir() {
        let runtime = tokio::runtime::Runtime::new().unwrap();
        let store = Arc::new(SessionStore::new());
        let outcome = runtime.block_on(call_tool(&store, "shell", &json!({"cmd": "echo hi"})));
        match outcome {
            ToolOutcome::Failure { error_code, .. } => {
                assert_eq!(error_code, "WORKSPACE_NOT_INJECTED")
            }
            other => panic!("unexpected: {other:?}"),
        }
    }

    #[test]
    fn write_stdin_rejects_unknown_session() {
        let runtime = tokio::runtime::Runtime::new().unwrap();
        let store = Arc::new(SessionStore::new());
        let outcome =
            runtime.block_on(call_tool(&store, "write_stdin", &json!({"session_id": 99})));
        match outcome {
            ToolOutcome::Failure { error_code, .. } => assert_eq!(error_code, "SESSION_NOT_FOUND"),
            other => panic!("unexpected: {other:?}"),
        }
    }

    #[test]
    fn owner_mismatch_is_rejected() {
        assert!(!owner_allowed(Some("a"), Some("b")));
        assert!(!owner_allowed(None, Some("b")));
        assert!(!owner_allowed(Some("a"), None));
        assert!(owner_allowed(None, None));
        assert!(owner_allowed(Some("a"), Some("a")));
    }

    #[test]
    fn owner_reads_kernel_call_context_thread() {
        // 内核 tool-executor 合入 args 的形状：thread_id 在 _call_context 里，顶层没有。
        let args = json!({"_call_context": {"thread_id": "sess-1", "pipeline_id": "pipe-1"}});
        assert_eq!(owner_from_args(&args).as_deref(), Some("sess-1"));
    }

    #[test]
    fn owner_falls_back_to_call_context_pipeline_without_thread() {
        // 后台任务管道无 thread_id：回落 pipeline_id（取值与 thread_id 有区分度）。
        let args = json!({"_call_context": {"thread_id": "", "pipeline_id": "pipe-9"}});
        assert_eq!(owner_from_args(&args).as_deref(), Some("pipe-9"));
        let args = json!({"_call_context": {"pipeline_id": "pipe-9"}});
        assert_eq!(owner_from_args(&args).as_deref(), Some("pipe-9"));
    }

    #[test]
    fn owner_absent_without_identity_keys() {
        assert_eq!(
            owner_from_args(&json!({"cmd": "echo hi", "session_id": 3})),
            None
        );
        // 有 _call_context 但不含身份键（空白 thread_id / 仅路由键）= 无身份
        let args =
            json!({"_call_context": {"call_id": "c1", "thread_id": "  ", "message_id": "m1"}});
        assert_eq!(owner_from_args(&args), None);
        assert_eq!(
            owner_from_args(&json!({"_call_context": "not-an-object"})),
            None
        );
    }

    #[test]
    fn owner_top_level_key_outranks_call_context() {
        let args = json!({"_owner": "owner-1", "_call_context": {"thread_id": "sess-1"}});
        assert_eq!(owner_from_args(&args).as_deref(), Some("owner-1"));
        // 整数身份键按文本归一
        assert_eq!(
            owner_from_args(&json!({"thread_id": 42})).as_deref(),
            Some("42")
        );
        assert_eq!(owner_from_args(&json!({"thread_id": true})), None);
    }

    #[test]
    fn write_stdin_rejects_other_caller_session() {
        // 会话属主 = 启动时的调用方身份；他会话凭顺序会话号轮询/中断一律拒绝。
        let runtime = tokio::runtime::Runtime::new().unwrap();
        let store = Arc::new(SessionStore::new());
        store.insert(crate::sessions::Session::detached_for_test(
            7,
            Some("sess-1".into()),
        ));
        let outcome = runtime.block_on(call_tool(
            &store,
            "write_stdin",
            &json!({"session_id": 7, "_call_context": {"thread_id": "sess-2"}}),
        ));
        match outcome {
            ToolOutcome::Failure { error_code, .. } => assert_eq!(error_code, "SESSION_FORBIDDEN"),
            other => panic!("unexpected: {other:?}"),
        }
    }

    #[test]
    fn write_stdin_allows_owner_and_rejects_unidentified_caller() {
        let runtime = tokio::runtime::Runtime::new().unwrap();
        let store = Arc::new(SessionStore::new());
        store.insert(crate::sessions::Session::detached_for_test(
            7,
            Some("sess-1".into()),
        ));
        let outcome = runtime.block_on(call_tool(
            &store,
            "write_stdin",
            &json!({"session_id": 7, "_call_context": {"thread_id": "sess-1"}}),
        ));
        assert!(
            matches!(outcome, ToolOutcome::Success(_)),
            "unexpected: {outcome:?}"
        );
        // 有属主的会话不接受无身份调用（注入身份缺席不得放行）
        let outcome = runtime.block_on(call_tool(&store, "write_stdin", &json!({"session_id": 7})));
        match outcome {
            ToolOutcome::Failure { error_code, .. } => assert_eq!(error_code, "SESSION_FORBIDDEN"),
            other => panic!("unexpected: {other:?}"),
        }
    }

    #[test]
    fn yield_clamps_follow_codex_constants() {
        assert_eq!(
            clamp_shell_yield(None),
            if cfg!(windows) { 10_000 } else { 10_000 }
        );
        assert_eq!(
            clamp_shell_yield(Some(&json!(1))),
            if cfg!(windows) { 10_000 } else { 250 }
        );
        assert_eq!(clamp_shell_yield(Some(&json!(999_999))), 30_000);
        assert_eq!(clamp_poll_yield(Some(&json!(999_999)), true), 300_000);
        assert_eq!(clamp_poll_yield(Some(&json!(999_999)), false), 30_000);
    }

    #[test]
    fn tool_definitions_cover_two_tools() {
        let definitions = tool_definitions();
        let names: Vec<&str> = definitions
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|tool| tool.get("name").and_then(|v| v.as_str()))
            .collect();
        assert_eq!(names, vec!["shell", "write_stdin"]);
        for tool in definitions.as_array().unwrap() {
            assert!(tool.get("inputSchema").is_some());
            assert!(tool.get("outputSchema").is_some());
            assert_eq!(tool["_meta"]["render"]["card"], "terminal");
        }
    }

    #[tokio::test]
    async fn shell_runs_echo_on_host_and_returns_exit_code() {
        let workspace = std::env::temp_dir();
        let store = Arc::new(SessionStore::new());
        let outcome = call_tool(
            &store,
            "shell",
            &json!({
                "cmd": "echo shell-tool-ok",
                "workspace": workspace.to_string_lossy(),
                "yield_time_ms": if cfg!(windows) { 10_000 } else { 3_000 }
            }),
        )
        .await;
        match outcome {
            ToolOutcome::Success(data) => {
                assert_eq!(data["status"], "completed");
                assert_eq!(data["exit_code"], 0);
                assert!(data["output"].as_str().unwrap().contains("shell-tool-ok"));
            }
            other => panic!("unexpected: {other:?}"),
        }
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn shell_returns_session_when_yield_is_exceeded_then_poll_completes() {
        let workspace = std::env::temp_dir();
        let store = Arc::new(SessionStore::new());
        let outcome = call_tool(
            &store,
            "shell",
            &json!({
                "cmd": "sleep 0.6; echo done",
                "workspace": workspace.to_string_lossy(),
                "yield_time_ms": 250
            }),
        )
        .await;
        let session_id = match outcome {
            ToolOutcome::Success(data) => {
                assert_eq!(data["status"], "running");
                data["session_id"].as_i64().unwrap()
            }
            other => panic!("unexpected: {other:?}"),
        };
        let polled = call_tool(
            &store,
            "write_stdin",
            &json!({"session_id": session_id, "yield_time_ms": 10_000}),
        )
        .await;
        match polled {
            ToolOutcome::Success(data) => {
                assert_eq!(data["status"], "completed");
                assert!(data["output"].as_str().unwrap().contains("done"));
            }
            other => panic!("unexpected: {other:?}"),
        }
    }

    #[tokio::test]
    async fn write_stdin_on_non_tty_rejects_plain_input() {
        let workspace = std::env::temp_dir();
        let store = Arc::new(SessionStore::new());
        let command = if cfg!(windows) {
            "ping -n 20 127.0.0.1 > nul"
        } else {
            "sleep 20"
        };
        let invocation = crate::exec::build_invocation(
            command,
            None,
            false,
            None,
            None,
            None,
            None,
            Some(&workspace.to_string_lossy()),
            cfg!(windows),
        )
        .unwrap();
        let session = crate::sessions::Session::spawn(1, invocation, false, None, None)
            .await
            .unwrap();
        store.insert(Arc::clone(&session));
        let rejected = call_tool(
            &store,
            "write_stdin",
            &json!({"session_id": 1, "chars": "y\n"}),
        )
        .await;
        match rejected {
            ToolOutcome::Failure { error_code, .. } => assert_eq!(error_code, "STDIN_NOT_TTY"),
            other => panic!("unexpected: {other:?}"),
        }
        session.terminate(false).await;
    }
}
