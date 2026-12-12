//! 垫片：上游的 `tools::executed_tool_calls` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools 经 executed_tool_calls::{ExecutedToolCalls, input_call_id, output_call_id, is_matching_tool_output}
//!
//! 上游维护已执行工具调用的索引并比对调用 ID。保留文件只 re-export 不调用：占位即可。

pub struct ExecutedToolCalls;

pub fn input_call_id() {}

pub fn output_call_id() {}

pub fn is_matching_tool_output() -> bool {
    false
}
