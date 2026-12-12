//! 垫片：上游的 `tools::network_approval` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools::runtimes::unified_exec 经 crate::tools::network_approval::NetworkApprovalSpec
//! - tools::sandboxing 经 crate::tools::network_approval::NetworkApprovalSpec
//! - unified_exec 经 crate::tools::network_approval::DeferredNetworkApproval
//! - unified_exec::process_manager 经 crate::tools::network_approval::DeferredNetworkApproval
//!
//! 受管网络访问的审批登记。上游按主机/协议登记待审请求、等待远端策略裁决并把结果
//! 变成取消令牌；本仓受管网络代理面另行承载，垫片保留「一次执行持有的延后审批句柄」
//! 形态与收尾入口，登记本体为空。

use codex_network_proxy::EnvironmentNetworkPolicy;
use codex_network_proxy::NetworkProxy;
use codex_network_proxy::RemoteCredentialMasking;
use codex_network_proxy::RemoteNetworkProxyLaunchConfig;
use codex_protocol::models::PermissionProfile;
use codex_tools::ToolName;
use codex_utils_path_uri::PathUri;
use tokio_util::sync::CancellationToken;

use crate::guardian::GuardianNetworkAccessTrigger;
use crate::session::turn_context::TurnContext;
use crate::session::turn_context::TurnEnvironment;
use crate::tools::sandboxing::ToolError;

/// 一次网络访问审批所需的事实（字段照调用点实际构造的那些）。
#[derive(Debug)]
pub struct NetworkApprovalSpec {
    pub network: Option<NetworkProxy>,
    pub trigger: GuardianNetworkAccessTrigger,
    /// 独立的类型化工具身份，Guardian 的展示名不参与判定。
    pub tool_name: ToolName,
    pub command: String,
    pub environment_id: String,
    pub permission_profile: PermissionProfile,
    pub network_policy: Option<EnvironmentNetworkPolicy>,
}

/// 进程启动后仍可观察的审批句柄。进程存活期间由执行方持有，退出后收尾。
#[derive(Clone, Debug)]
pub struct DeferredNetworkApproval {
    cancellation_token: CancellationToken,
}

impl DeferredNetworkApproval {
    pub fn cancellation_token(&self) -> CancellationToken {
        self.cancellation_token.clone()
    }

    pub fn is_cancelled(&self) -> bool {
        self.cancellation_token.is_cancelled()
    }

    /// 等待远端策略裁决排空。本垫片没有远端裁决：保持挂起。
    pub async fn remote_decisions_drained(&self) {
        std::future::pending().await
    }

    pub fn finish(&self) -> Result<(), ToolError> {
        Ok(())
    }
}

/// 收尾一次延后审批；没有句柄即无事可做。
pub fn finish_deferred_network_approval(
    deferred: Option<DeferredNetworkApproval>,
) -> Result<(), ToolError> {
    match deferred {
        Some(deferred) => deferred.finish(),
        None => Ok(()),
    }
}

/// 在远端执行器上拉起受管代理。本垫片不建网络代理：直接报不支持。
pub async fn remote_network_proxy_launch(
    _environment: &TurnEnvironment,
    _network: &NetworkProxy,
    _turn: &TurnContext,
) -> Result<(RemoteNetworkProxyLaunchConfig, RemoteCredentialMasking), ToolError> {
    Err(ToolError::Rejected(
        "remote managed network proxy launch is not built into this shim".to_string(),
    ))
}

/// 该环境是否允许把沙箱流量交给受管代理（保留给调用点的占位，未使用）。
pub fn network_policy_allows(_spec: &NetworkApprovalSpec, _cwd: &PathUri) -> bool {
    false
}
