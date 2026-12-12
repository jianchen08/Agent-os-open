//! 垫片：上游的 `session::step_context` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools::sandboxing 经 crate::session::step_context::StepContext
//! - unified_exec 经 crate::session::step_context::StepContext
//! - unified_exec::shell_snapshot 经 crate::session::step_context::StepContext
//!
//! 一次采样请求的作用域状态。上游字段几十个（扩展数据、MCP 绑定、实时会话等）；
//! 本仓只保留命令执行链路读到的成员。

use std::sync::Arc;

use codex_otel::SessionTelemetry;
use codex_protocol::config_types::ApprovalsReviewer;
use codex_protocol::items::ModelInvocationContext;
use codex_protocol::openai_models::CatalogModel;
use codex_protocol::protocol::AskForApproval;
use tokio_util::sync::CancellationToken;

use crate::session::turn_context::TurnContext;
use crate::session::turn_context::TurnEnvironmentSnapshot;
use crate::tools::router::ToolRouter;

/// 本次请求冻结的模型与审批设置。
#[derive(Clone, Debug)]
pub struct ResolvedStepSettings {
    pub model_info: Arc<CatalogModel>,
    pub approval_policy: AskForApproval,
    pub approvals_reviewer: ApprovalsReviewer,
}

impl ResolvedStepSettings {
    pub fn approval_policy(&self) -> AskForApproval {
        self.approval_policy.clone()
    }

    pub fn approvals_reviewer(&self) -> ApprovalsReviewer {
        self.approvals_reviewer
    }
}

pub struct StepContext {
    pub turn: Arc<TurnContext>,
    pub settings: Arc<ResolvedStepSettings>,
    pub session_telemetry: SessionTelemetry,
    pub turn_cancellation: CancellationToken,
    pub environments: TurnEnvironmentSnapshot,
    pub tool_router: Arc<ToolRouter>,
}

impl StepContext {
    pub fn model_context(&self) -> ModelInvocationContext {
        ModelInvocationContext {
            model_slug: self.settings.model_info.slug.clone(),
            reasoning_effort: None,
        }
    }
}
