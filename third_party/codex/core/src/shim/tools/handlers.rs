//! 垫片：上游的 `tools::handlers` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools::runtimes::unified_exec 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand
//! - tools::runtimes::unified_exec::launch 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand
//! - unified_exec 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand
//! - unified_exec::process_manager 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand
//! - unified_exec::shell_snapshot 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand
//!
//! 工具处理器族。上游这里还有参数解析、权限归一等公共件；本仓命令执行链路
//! 只用到「有效追加权限」这一形状。

use codex_protocol::models::AdditionalPermissionProfile;
use codex_protocol::models::SandboxPermissions;

#[path = "handlers/unified_exec.rs"]
pub mod unified_exec;

/// 一次调用实际生效的追加权限（与调用方声明分开保存）。
#[derive(Clone, Debug)]
pub struct EffectiveAdditionalPermissions {
    pub sandbox_permissions: SandboxPermissions,
    pub additional_permissions: Option<AdditionalPermissionProfile>,
    /// 调用方已预批准这些追加权限（无需再弹审批）。
    pub permissions_preapproved: bool,
}
