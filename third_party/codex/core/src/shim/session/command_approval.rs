//! 垫片：上游的 `session::command_approval` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools::runtimes::unified_exec 经 crate::session::command_approval::CommandApproval
//! - tools::runtimes::unified_exec::launch 经 crate::session::command_approval::CommandApproval
//! - tools::sandboxing 经 crate::session::command_approval::CommandApproval
//!
//! 一次命令审批的生命周期句柄。上游负责把提案开始时间与发布令牌交给审批卡；
//! 本垫片没有审批卡，句柄为空。

use tokio_util::task::task_tracker::TaskTrackerToken;

/// 命令提案的审批句柄。
#[derive(Default)]
pub struct CommandApproval;

impl CommandApproval {
    /// 交出（提案开始时间戳毫秒, 事件发布令牌）。没有审批面时两者都没有。
    pub fn handoff(&mut self) -> Option<(i64, TaskTrackerToken)> {
        None
    }

    /// 审批失败收尾（例如启动失败后撤销待定提案）。
    pub async fn fail(&mut self) {}
}
