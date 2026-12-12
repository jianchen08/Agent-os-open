//! 垫片：上游的 `tools::context` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - unified_exec::oneshot 经 crate::tools::context::ExecCommandToolOutput
//! - unified_exec::process_manager 经 crate::tools::context::ExecCommandToolOutput
//!
//! 上游是工具上下文的汇总件（工具结果、事件上下文）。本仓只留命令执行返回值这一个件：
//! 字段与派生照上游；把结果渲染成响应项的那一半（ToolOutput 实现）不带。

use std::time::Duration;

use codex_utils_output_truncation::TruncationPolicy;
use codex_utils_path_uri::PathUri;

use crate::unified_exec::output::CapturedStream;

/// 命令执行工具的结果：模型适配前的原始输出与呈现所需的元数据。
#[derive(Debug, Clone, PartialEq)]
pub struct ExecCommandToolOutput {
    pub event_call_id: String,
    pub chunk_id: String,
    pub wall_time: Duration,
    /// 采集时保留的输出（模型截断之前）。
    pub(crate) raw_output: CapturedStream,
    pub truncation_policy: TruncationPolicy,
    pub max_output_tokens: Option<usize>,
    pub process_id: Option<i32>,
    pub exit_code: Option<i32>,
    pub original_token_count: Option<usize>,
    pub hook_command: Option<String>,
    /// 实际执行目录，留给 PostToolUse；与采集所在回合无关。
    pub tool_cwd: Option<PathUri>,
}
