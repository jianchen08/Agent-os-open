//! 垫片：上游的 `tools::approvals` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools::sandboxing 经 super::approvals::ApprovalAction
//!
//! 审批动作与审批上下文。上游把审批决定、缓存键、Guardian 请求映射都放在这里；
//! 本垫片保留保留文件实际构造与读取的部分（动作、上下文、缓存键、Guardian 映射）。

use codex_protocol::models::AdditionalPermissionProfile;
use codex_protocol::models::SandboxPermissions;
use codex_protocol::protocol::ReviewDecision;
use codex_utils_path_uri::PathConvention;
use codex_utils_path_uri::PathUri;
use codex_utils_path_uri::LegacyAppPathString;

use crate::guardian::GuardianReviewContext;
use crate::tools::sandboxing::ExecApprovalRequirement;
use crate::tools::runtimes::unified_exec::UnifiedExecApprovalKey;

/// 一次可审批的动作。
#[derive(Clone, Debug)]
pub enum ApprovalAction {
    ExecCommand {
        id: String,
        environment_id: String,
        command: Vec<String>,
        hook_command: String,
        cwd: PathUri,
        sandbox_permissions: SandboxPermissions,
        additional_permissions: Option<AdditionalPermissionProfile>,
        justification: Option<String>,
        tty: bool,
        proposed_execpolicy_amendment: Option<codex_protocol::approvals::ExecPolicyAmendment>,
    },
    WriteStdin {
        id: String,
        approval_id: String,
        environment_id: String,
        process_id: i32,
        original_command: String,
        input: String,
        cwd: PathUri,
        tty: bool,
        sandbox_permissions: SandboxPermissions,
        additional_permissions: Option<AdditionalPermissionProfile>,
        additional_permissions_preapproved: bool,
    },
}

/// 审批缓存的键。命令按执行面事实去重；apply_patch 按文件逐条缓存。
#[derive(Clone, Debug, Eq, Hash, PartialEq, serde::Serialize)]
pub enum ApprovalCacheKey {
    ExecCommand(UnifiedExecApprovalKey),
    ApplyPatch(ApplyPatchApprovalKey),
}

#[derive(Clone, Debug, Eq, Hash, PartialEq, serde::Serialize)]
pub struct ApplyPatchApprovalKey {
    pub environment_id: String,
    pub path: PathUri,
}

impl ApprovalAction {
    pub fn cache_keys(&self) -> Vec<ApprovalCacheKey> {
        match self {
            Self::ExecCommand {
                environment_id,
                command,
                cwd,
                tty,
                sandbox_permissions,
                additional_permissions,
                ..
            } => vec![ApprovalCacheKey::ExecCommand(UnifiedExecApprovalKey {
                environment_id: environment_id.clone(),
                executable: None,
                command: command.clone(),
                cwd: cwd.clone(),
                tty: *tty,
                sandbox_permissions: *sandbox_permissions,
                additional_permissions: additional_permissions.clone(),
            })],
            Self::WriteStdin { .. } => Vec::new(),
        }
    }

    /// 把审批动作翻成 Guardian 复审请求。
    pub fn into_guardian_request(
        self,
        exec_command_cwd_convention: Option<PathConvention>,
    ) -> std::io::Result<GuardianApprovalRequest> {
        Ok(match self {
            Self::ExecCommand {
                id,
                environment_id,
                command,
                cwd,
                sandbox_permissions,
                additional_permissions,
                justification,
                tty,
                ..
            } => GuardianApprovalRequest::ExecCommand {
                id,
                environment_id,
                command,
                guardian_cwd: LegacyAppPathString::from_path_uri(
                    &cwd,
                    exec_command_cwd_convention.ok_or_else(|| {
                        std::io::Error::other("missing exec command cwd convention")
                    })?,
                )
                .map_err(std::io::Error::other)?,
                cwd,
                sandbox_permissions,
                additional_permissions,
                justification,
                tty,
            },
            Self::WriteStdin {
                id,
                approval_id,
                environment_id,
                process_id,
                original_command,
                input,
                cwd,
                tty,
                sandbox_permissions,
                additional_permissions,
                additional_permissions_preapproved: _,
            } => GuardianApprovalRequest::WriteStdin {
                id,
                approval_id,
                environment_id,
                process_id,
                original_command,
                input,
                cwd,
                tty,
                sandbox_permissions,
                additional_permissions,
            },
        })
    }
}

pub(crate) use crate::guardian::GuardianApprovalRequest;

/// 交给审批面的上下文。
#[derive(Clone, Debug)]
pub struct ApprovalContext {
    pub exec_requirement: Option<ExecApprovalRequirement>,
    pub review_context: GuardianReviewContext,
    pub cancellation_token: Option<tokio_util::sync::CancellationToken>,
    pub call_id: String,
    pub tool_name: codex_tools::ToolName,
    pub strict_auto_review: bool,
    pub approval_reason: Option<String>,
    pub retry_reason: Option<String>,
    pub network_approval_context: Option<codex_protocol::approvals::NetworkApprovalContext>,
}

/// 一次审批裁决。
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum ApprovalResolutionSource {
    Hook,
    Guardian,
    User,
}

#[derive(Clone, Debug)]
pub struct ApprovalResolution {
    pub decision: ReviewDecision,
    pub source: ApprovalResolutionSource,
    pub cancellation_reason: Option<String>,
}

impl ApprovalResolution {
    pub fn user(decision: ReviewDecision) -> Self {
        Self {
            decision,
            source: ApprovalResolutionSource::User,
            cancellation_reason: None,
        }
    }
}

/// 审批入口的占位：保留文件只读 `.result` 与重建 Guardian 复审上下文。
pub(crate) struct ApprovalResult;
