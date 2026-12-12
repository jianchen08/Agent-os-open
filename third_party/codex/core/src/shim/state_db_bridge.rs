//! 垫片：上游的 `state_db_bridge` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - shell_snapshot 经 crate::StateDbHandle

/// 状态库句柄：本仓不接上游的 rollout 状态库，指向垫片 crate 里的空壳。
pub type StateDbHandle = codex_rollout::state_db::StateDbHandle;
