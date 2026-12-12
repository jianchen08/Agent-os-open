//! 垫片：上游的 `tools::native_tool_review` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools 经 native_tool_review::review as review_native_tool_call
//!
//! 上游是模型驱动的工具调用复审。本仓不带这一层，保留文件只 re-export 不调用：给个空入口。

pub fn review() {}
