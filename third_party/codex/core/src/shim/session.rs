//! 垫片：上游的 `session` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools::runtimes::unified_exec 经 crate::session::command_approval::CommandApproval
//! - tools::runtimes::unified_exec::launch 经 crate::session::command_approval::CommandApproval
//! - tools::sandboxing 经 crate::session::command_approval::CommandApproval
//! - tools::sandboxing 经 crate::session::session::Session
//! - unified_exec 经 crate::session::session::Session
//! - unified_exec::async_watcher 经 crate::session::session::Session
//! - unified_exec::shell_snapshot 经 crate::session::session::Session
//! - tools::sandboxing 经 crate::session::step_context::StepContext
//! - unified_exec 经 crate::session::step_context::StepContext
//! - unified_exec::shell_snapshot 经 crate::session::step_context::StepContext
//! - tools 经 crate::session::turn_context::TurnContext
//! - tools::runtimes::unified_exec 经 crate::session::turn_context::TurnEnvironment
//! - tools::sandboxing 经 crate::session::turn_context::TurnEnvironment
//! - unified_exec 经 crate::session::turn_context::TurnContext
//! - unified_exec::async_watcher 经 crate::session::turn_context::TurnContext
//! - unified_exec::stdin_approval 经 crate::session::turn_context::TurnContext

#[path = "session/command_approval.rs"]
pub mod command_approval;
#[path = "session/session.rs"]
pub mod session;
#[path = "session/step_context.rs"]
pub mod step_context;
#[path = "session/turn_context.rs"]
pub mod turn_context;
