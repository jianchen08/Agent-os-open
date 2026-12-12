//! 垫片：上游的 `state` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools::sandboxing 经 crate::state::SessionServices
//! - shell_snapshot 经 crate::StateDbHandle
//!
//! 会话级服务集合。上游有几十个服务；本仓只保留命令执行链路实际用到的五个，
//! 其余由本仓插件面另行承载。

use tokio::sync::Mutex;
use tokio::sync::watch;

use crate::tools::sandboxing::ApprovalStore;
use crate::unified_exec::UnifiedExecProcessManager;
use codex_otel::SessionTelemetry;

pub struct SessionServices {
    pub unified_exec_manager: UnifiedExecProcessManager,
    pub elicitations: ElicitationService,
    pub rollout_thread_trace: RolloutThreadTrace,
    pub tool_approvals: Mutex<ApprovalStore>,
    pub session_telemetry: SessionTelemetry,
}

/// 交互暂停信号的来源：工具结果通道与命令超时通道。
#[derive(Debug)]
pub struct ElicitationService {
    pub tool_results: watch::Sender<bool>,
    pub command_timeouts: watch::Sender<bool>,
}

impl Default for ElicitationService {
    fn default() -> Self {
        Self {
            tool_results: watch::channel(false).0,
            command_timeouts: watch::channel(false).0,
        }
    }
}

/// 线程追踪上下文。本垫片只留方法形态，不记轨迹。
#[derive(Debug, Default)]
pub struct RolloutThreadTrace;

impl RolloutThreadTrace {
    pub fn record_stdin_target(&self, _turn_id: &str, _call_id: &str, _target_call_id: &str) {}
}
