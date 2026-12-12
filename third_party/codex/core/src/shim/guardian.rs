//! 垫片：上游的 `guardian` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools::runtimes::unified_exec 经 crate::guardian::GUARDIAN_REVIEW_TIMEOUT
//! - unified_exec::process_manager 经 crate::guardian::GuardianReviewContext
//! - tools::runtimes::unified_exec 经 crate::guardian::{GuardianNetworkAccessTrigger, routes_approval_policy_to_guardian}
//!
//! 自动复审（guardian）不带：时限照上游常量搬，复审上下文留空壳占位；网络访问触发件的
//! 字段照上游，路由判定恒不放行（没有复审器）。

use std::sync::Arc;
use std::time::Duration;

pub(crate) use codex_guardian_reviewer::GuardianApprovalRequest;
use codex_protocol::models::AdditionalPermissionProfile;
use codex_protocol::models::SandboxPermissions;
use codex_utils_path_uri::PathUri;

use crate::session::step_context::StepContext;

/// 上游 codex_guardian_reviewer::REVIEW_TIMEOUT：单次自动复核的时限。
pub(crate) const GUARDIAN_REVIEW_TIMEOUT: Duration = Duration::from_secs(90);

/// 复审请求的上下文。上游装的是模型、推理档位、环境快照一大套；本仓不带自动复审，只占个位。
#[derive(Clone, Debug, Default)]
pub(crate) struct GuardianReviewContext;

impl From<&Arc<StepContext>> for GuardianReviewContext {
    fn from(_step: &Arc<StepContext>) -> Self {
        Self
    }
}

/// 触发一次网络访问复审所需的事实（字段照上游 approval_request.rs）。
#[derive(Clone, Debug)]
pub struct GuardianNetworkAccessTrigger {
    pub call_id: String,
    pub tool_name: String,
    pub command: Vec<String>,
    pub cwd: PathUri,
    pub sandbox_permissions: SandboxPermissions,
    pub additional_permissions: Option<AdditionalPermissionProfile>,
    pub justification: Option<String>,
    pub tty: Option<bool>,
}

/// 审批策略是否路由到 guardian。垫片没有复审器：恒 false。
pub fn routes_approval_policy_to_guardian<P, R>(_policy: P, _reviewer: R) -> bool {
    false
}
