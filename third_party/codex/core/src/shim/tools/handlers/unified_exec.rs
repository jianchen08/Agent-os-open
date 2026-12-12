//! 垫片：上游的 `tools::handlers::unified_exec` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools::runtimes::unified_exec 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand
//! - tools::runtimes::unified_exec::launch 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand
//! - unified_exec 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand
//! - unified_exec::process_manager 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand
//! - unified_exec::shell_snapshot 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand

use crate::shell::ShellInvocation;

#[path = "unified_exec/preparation.rs"]
pub mod preparation;

/// 解析完成、尚未绑定进程的命令形态。
#[derive(Debug)]
pub struct ResolvedCommand {
    pub command: Vec<String>,
    pub shell: ShellInvocation,
}
