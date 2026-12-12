//! 垫片：上游的 `tools::events` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools::runtimes::unified_exec::launch 经 crate::tools::events::{ToolEmitter, ToolEventCtx, ToolEventStage, ToolEventFailure}
//! - unified_exec::async_watcher / process_manager 同上
//!
//! 上游把命令执行的生命周期事件（Begin/Success/Failure）发给会话事件通道。本仓内核有
//! 自己的事件面，B0 先保签名、不发事件：发射器是空壳。

use codex_core_plugins::PluginCommandAttribution;
use codex_protocol::exec_output::ExecToolCallOutput;
use codex_protocol::items::ModelInvocationContext;
use codex_protocol::openai_models::CatalogModel;
use codex_protocol::protocol::ExecCommandSource;
use codex_protocol::sandbox::SandboxType;
use codex_utils_path_uri::PathUri;

use crate::session::session::Session;
use crate::session::turn_context::TurnContext;

/// 一次事件发布的上下文（字段照调用点实际读写的那些）。
#[derive(Clone, Copy)]
pub struct ToolEventCtx<'a> {
    _session: &'a Session,
    _turn: &'a TurnContext,
    _model_info: &'a CatalogModel,
    _call_id: &'a str,
    _turn_diff_tracker: Option<&'a ()>,
    pub sandbox_type: Option<SandboxType>,
    pub proposal_started_at_ms: Option<i64>,
    pub model_context: Option<&'a ModelInvocationContext>,
}

impl<'a> ToolEventCtx<'a> {
    pub fn new(
        session: &'a Session,
        turn: &'a TurnContext,
        model_info: &'a CatalogModel,
        call_id: &'a str,
        turn_diff_tracker: Option<&'a ()>,
    ) -> Self {
        Self {
            _session: session,
            _turn: turn,
            _model_info: model_info,
            _call_id: call_id,
            _turn_diff_tracker: turn_diff_tracker,
            sandbox_type: None,
            proposal_started_at_ms: None,
            model_context: None,
        }
    }
}

pub struct ToolEmitter;

impl ToolEmitter {
    pub fn unified_exec<C>(
        _command: C,
        _cwd: PathUri,
        _source: ExecCommandSource,
        _process_id: Option<String>,
        _plugin_attribution: Option<PluginCommandAttribution>,
    ) -> Self {
        Self
    }

    pub async fn begin(&self, _event_ctx: ToolEventCtx<'_>) {}

    pub async fn emit(&self, _event_ctx: ToolEventCtx<'_>, _stage: ToolEventStage) {}
}

pub enum ToolEventStage {
    Begin,
    Success {
        output: ExecToolCallOutput,
        applied_patch_delta: Option<()>,
    },
    Failure(ToolEventFailure),
}

pub enum ToolEventFailure {
    Message(String),
    Output(ExecToolCallOutput),
}
