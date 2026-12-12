//! 垫片：上游的 `tools::handlers::unified_exec::preparation` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools::runtimes::unified_exec 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand
//! - tools::runtimes::unified_exec::launch 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand
//! - unified_exec 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand
//! - unified_exec::process_manager 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand
//! - unified_exec::shell_snapshot 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand
//!
//! 命令参数的解析与权限归一。上游把 execpolicy 规则、dangerous-command 判定、
//! 权限目录都接在这里；本垫片只保留「已解析命令 + 预检审批要求」的形状：
//! 审批要求按当前审批策略与文件系统沙箱档取默认值，不读 execpolicy 规则库。

use std::time::Duration;

use codex_protocol::models::SandboxPermissions;
use codex_utils_path_uri::PathUri;

use crate::session::session::Session;
use crate::session::step_context::StepContext;
use crate::session::turn_context::TurnEnvironment;
use crate::tools::handlers::unified_exec::ResolvedCommand;
use crate::tools::handlers::EffectiveAdditionalPermissions;
use crate::tools::sandboxing::default_exec_approval_requirement;
use crate::tools::sandboxing::ApprovalAction;
use crate::tools::sandboxing::ExecApprovalRequirement;

/// 命令在预留进程之前的全部已知信息。
#[derive(Debug)]
pub struct PreparedExecCommand {
    pub turn_environment: TurnEnvironment,
    pub resolved: ResolvedCommand,
    pub hook_command: String,
    pub cwd: PathUri,
    pub permissions: EffectiveAdditionalPermissions,
    pub justification: Option<String>,
    pub prefix_rule: Option<Vec<String>>,
    pub tty: bool,
    pub yield_time_ms: u64,
    pub max_output_tokens: Option<usize>,
    pub completion_timeout: Option<Duration>,
}

impl PreparedExecCommand {
    /// 本次调用是否需要审批。垫片不读 execpolicy 规则库：按审批策略与
    /// 当前文件系统沙箱档给出默认要求。
    pub async fn approval_requirement(
        &self,
        _session: &Session,
        step: &StepContext,
    ) -> ExecApprovalRequirement {
        let approval_policy = step.settings.approval_policy();
        let profile = self.turn_environment.permission_profile();
        default_exec_approval_requirement(
            approval_policy,
            &profile.file_system_sandbox_policy(),
        )
    }

    pub fn approval_action(
        &self,
        call_id: &str,
        requirement: &ExecApprovalRequirement,
    ) -> ApprovalAction {
        ApprovalAction::ExecCommand {
            id: call_id.to_owned(),
            environment_id: self.turn_environment.selection.environment_id.clone(),
            command: self.resolved.command.clone(),
            hook_command: self.hook_command.clone(),
            cwd: self.cwd.clone(),
            sandbox_permissions: self.permissions.sandbox_permissions,
            additional_permissions: self.permissions.additional_permissions.clone(),
            justification: self.justification.clone(),
            tty: self.tty,
            proposed_execpolicy_amendment: requirement.proposed_execpolicy_amendment().cloned(),
        }
    }
}
