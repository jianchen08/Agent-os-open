//! 垫片：上游的 `context` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - unified_exec::command_sessions 经 crate::context::world_state::CommandSession

#[path = "context/world_state.rs"]
pub mod world_state;
