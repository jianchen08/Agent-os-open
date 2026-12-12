pub(crate) mod hook_names;
pub(crate) use native_tool_review::review as review_native_tool_call;
pub(crate) mod runtimes;
pub(crate) mod sandboxing;
pub(crate) use user_messaging::record_confirmed_code_mode_send;

use std::borrow::Cow;

use crate::session::turn_context::TurnContext;
pub(crate) use approvals::ApprovalContext;
pub(crate) use approvals::ApprovalResolution;
pub(crate) use approvals::ApprovalResolutionSource;
use codex_features::Feature;
use codex_protocol::exec_output::ExecToolCallOutput;
use codex_protocol::openai_models::ModelInfo;
use codex_protocol::openai_models::ToolMode;
use codex_tools::CREATE_GOAL_TOOL_NAME;
use codex_tools::GET_GOAL_TOOL_NAME;
use codex_tools::GOALS_NAMESPACE;
use codex_tools::ToolName;
use codex_tools::UPDATE_GOAL_TOOL_NAME;
use codex_utils_output_truncation::TruncationPolicy;
use codex_utils_output_truncation::formatted_truncate_text;
use codex_utils_output_truncation::truncate_text;
pub(crate) use executed_tool_calls::ExecutedToolCalls;
pub(crate) use executed_tool_calls::input_call_id;
pub(crate) use executed_tool_calls::is_matching_tool_output;
pub(crate) use executed_tool_calls::output_call_id;
pub use multi_agent_tool::MULTI_AGENT_V2_NAMESPACE_DESCRIPTION;
pub use router::ToolRouter;

fn is_goal_tool(tool_name: &ToolName) -> bool {
    tool_name.namespace.as_deref() == Some(GOALS_NAMESPACE)
        && matches!(
            tool_name.name.as_str(),
            GET_GOAL_TOOL_NAME | CREATE_GOAL_TOOL_NAME | UPDATE_GOAL_TOOL_NAME
        )
}

/// Legacy boundaries such as hook payloads, telemetry tags, and Responses tool
/// names still require a single flattened string. Keep comparisons and sorting
/// on `ToolName` itself; use this only when crossing those boundaries.
pub(crate) fn flat_tool_name(tool_name: &ToolName) -> Cow<'_, str> {
    if tool_name.is_default_namespace() {
        return Cow::Borrowed(tool_name.name.as_str());
    }

    match tool_name.namespace.as_deref() {
        Some(namespace) => {
            let mut name = String::with_capacity(namespace.len() + tool_name.name.len());
            name.push_str(namespace);
            name.push_str(&tool_name.name);
            Cow::Owned(name)
        }
        None => Cow::Borrowed(tool_name.name.as_str()),
    }
}

pub(crate) fn requested_tool_mode(turn_context: &TurnContext, model_info: &ModelInfo) -> ToolMode {
    model_info.tool_mode.unwrap_or_else(|| {
        if turn_context.config.features.enabled(Feature::CodeModeOnly) {
            ToolMode::CodeModeOnly
        } else if turn_context.config.features.enabled(Feature::CodeMode) {
            ToolMode::CodeMode
        } else {
            ToolMode::Direct
        }
    })
}

pub(crate) fn effective_tool_mode(turn_context: &TurnContext, model_info: &ModelInfo) -> ToolMode {
    let requested_tool_mode = requested_tool_mode(turn_context, model_info);
    if !turn_context.code_mode_available
        && requested_tool_mode == ToolMode::CodeMode
        && !turn_context.config.code_mode.disable_in_process_fallback
    {
        ToolMode::Direct
    } else {
        requested_tool_mode
    }
}

/// Format the combined exec output for sending back to the model.
/// Includes exit code and duration metadata; truncates large bodies safely.
pub fn format_exec_output_for_model(
    exec_output: &ExecToolCallOutput,
    truncation_policy: TruncationPolicy,
) -> String {
    // round to 1 decimal place
    let duration_seconds = ((exec_output.duration.as_secs_f32()) * 10.0).round() / 10.0;

    let content = build_content_with_timeout(exec_output);

    let total_lines = content.lines().count();

    let formatted_output = truncate_text(&content, truncation_policy);

    let mut sections = Vec::new();

    sections.push(format!("Exit code: {}", exec_output.exit_code));
    sections.push(format!("Wall time: {duration_seconds} seconds"));
    if total_lines != formatted_output.lines().count() {
        sections.push(format!("Total output lines: {total_lines}"));
    }

    sections.push("Output:".to_string());
    sections.push(formatted_output);

    sections.join("\n")
}

pub fn format_exec_output_str(
    exec_output: &ExecToolCallOutput,
    truncation_policy: TruncationPolicy,
) -> String {
    let content = build_content_with_timeout(exec_output);

    // Truncate for model consumption before serialization.
    formatted_truncate_text(&content, truncation_policy)
}

/// Extracts exec output content and prepends a timeout message if the command timed out.
fn build_content_with_timeout(exec_output: &ExecToolCallOutput) -> String {
    if exec_output.timed_out {
        format!(
            "command timed out after {} milliseconds\n{}",
            exec_output.duration.as_millis(),
            exec_output.aggregated_output.text
        )
    } else {
        exec_output.aggregated_output.text.clone()
    }
}

// ---- 垫片接线：本仓生成，上游无此段（vendor_codex_stack.py 维护）----
#[path = "../shim/tools/approvals.rs"]
mod approvals;
#[path = "../shim/tools/context.rs"]
pub(crate) mod context;
#[path = "../shim/tools/events.rs"]
pub(crate) mod events;
#[path = "../shim/tools/executed_tool_calls.rs"]
mod executed_tool_calls;
#[path = "../shim/tools/handlers.rs"]
pub(crate) mod handlers;
#[path = "../shim/tools/multi_agent_tool.rs"]
mod multi_agent_tool;
#[path = "../shim/tools/native_tool_review.rs"]
mod native_tool_review;
#[path = "../shim/tools/network_approval.rs"]
pub(crate) mod network_approval;
#[path = "../shim/tools/orchestrator.rs"]
pub(crate) mod orchestrator;
#[path = "../shim/tools/router.rs"]
pub(crate) mod router;
#[path = "../shim/tools/user_messaging.rs"]
mod user_messaging;
