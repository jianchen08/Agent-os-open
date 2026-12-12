//! 垫片：上游的 `session::session` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools::sandboxing 经 crate::session::session::Session
//! - unified_exec 经 crate::session::session::Session
//! - unified_exec::async_watcher 经 crate::session::session::Session
//! - unified_exec::shell_snapshot 经 crate::session::session::Session
//!
//! 会话壳：身份、事件出口、审批入口、服务集合。上游会话还挂着历史、插件、MCP、
//! 模型管理器等几十个依赖；本仓只保留命令执行链路读到的成员。
//! 审批入口在本垫片内 fail-closed：没有交互审批面，请求一律拒绝。

use std::sync::Arc;
use std::time::Duration;

use codex_features::Feature;
use codex_features::Features;
use codex_protocol::protocol::EventMsg;
use codex_protocol::protocol::ReviewDecision;
use codex_protocol::SessionId;
use codex_protocol::ThreadId;
use codex_sandboxing::WindowsSandboxProxySettingsMode;
use tokio::sync::watch;

use crate::session::command_approval::CommandApproval;
use crate::session::turn_context::TurnContext;
use crate::shell::Shell;
use crate::state::SessionServices;
use crate::tools::sandboxing::ApprovalAction;
use crate::tools::sandboxing::ToolError;
use crate::tools::ApprovalContext;

/// 审批的最终结果。垫片只保留调用方读取的 `result`。
#[must_use]
pub struct ApprovalResult {
    pub result: Result<ReviewDecision, ToolError>,
    pub cancellation_reason: Option<String>,
}

/// 钩子注册表。本仓钩子由插件面承载；这里只给审批时限查询。
#[derive(Debug, Default, Clone)]
pub struct Hooks;

impl Hooks {
    pub fn max_permission_request_timeout(&self) -> Duration {
        Duration::ZERO
    }
}

pub struct Session {
    pub thread_id: ThreadId,
    pub services: SessionServices,
    pub windows_sandbox_proxy_settings_mode: WindowsSandboxProxySettingsMode,
    session_id: SessionId,
    user_shell: Arc<Shell>,
    features: Features,
    hooks: Arc<Hooks>,
    elicitation_pause: watch::Sender<bool>,
}

impl Session {
    pub fn thread_id(&self) -> ThreadId {
        self.thread_id
    }

    pub fn session_id(&self) -> SessionId {
        self.session_id
    }

    pub fn user_shell(&self) -> Arc<Shell> {
        Arc::clone(&self.user_shell)
    }

    pub fn enabled(&self, feature: Feature) -> bool {
        self.features.enabled(feature)
    }

    pub fn features(&self) -> &Features {
        &self.features
    }

    pub fn hooks(&self) -> Arc<Hooks> {
        Arc::clone(&self.hooks)
    }

    pub async fn send_event(&self, _turn_context: &TurnContext, _msg: EventMsg) {}

    pub fn subscribe_elicitation_pause_state(&self) -> watch::Receiver<bool> {
        self.elicitation_pause.subscribe()
    }

    /// 交互审批入口。本垫片没有审批面：fail-closed。
    pub async fn request_approval(
        self: &Arc<Self>,
        _action: ApprovalAction,
        _context: ApprovalContext,
        _command_approval: Option<&mut CommandApproval>,
    ) -> ApprovalResult {
        ApprovalResult {
            result: Err(ToolError::Rejected(
                "interactive approval is not built into this shim".to_string(),
            )),
            cancellation_reason: None,
        }
    }
}
