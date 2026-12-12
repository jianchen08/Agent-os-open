//! 垫片：上游的 `tools::orchestrator` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - unified_exec::process_manager 经 crate::tools::orchestrator::ToolOrchestrator
//!
//! 工具执行的编排器。上游负责「审批 → 选沙箱 → 失败升权重试」整条环；本垫片只保留
//! 单次尝试：按环境权限选沙箱后执行一次。审批与沙箱拒绝后的升权重试不在垫片内
//! （审批面与网络审批面的承载另议），调用方据此拿到的仍是「按当前权限跑一次」的语义。

use codex_protocol::sandbox::SandboxOverride;
use codex_sandboxing::SandboxManager;
use codex_sandboxing::SandboxSelection;
use codex_sandboxing::SandboxablePreference;
use codex_utils_path_uri::PathConvention;

use crate::tools::network_approval::DeferredNetworkApproval;
use crate::tools::sandboxing::SandboxAttempt;
use crate::tools::sandboxing::ToolCtx;
use crate::tools::sandboxing::ToolError;
use crate::tools::sandboxing::ToolRuntime;

pub(crate) struct ToolOrchestrator;

pub(crate) struct OrchestratorRunResult<Out> {
    pub output: Out,
    pub deferred_network_approval: Option<DeferredNetworkApproval>,
}

impl ToolOrchestrator {
    pub fn new() -> Self {
        Self
    }

    pub async fn run<Rq, Out, T>(
        &mut self,
        tool: &mut T,
        req: &Rq,
        tool_ctx: &ToolCtx,
    ) -> Result<OrchestratorRunResult<Out>, ToolError>
    where
        T: ToolRuntime<Rq, Out>,
    {
        let environment = tool.turn_environment(req);
        let manager = SandboxManager::new()
            .with_executor_path_convention(
                environment
                    .executor_path_convention()
                    .unwrap_or(PathConvention::Posix),
            );
        let config = environment.config();
        let sandbox_type = manager.select_initial(
            environment.permission_profile(),
            SandboxablePreference::Auto,
            config.windows_sandbox_type,
            /*has_managed_network_requirements*/ false,
        );
        let attempt = SandboxAttempt {
            sandbox_override: SandboxOverride::NoOverride,
            local_selection: SandboxSelection::Explicit(sandbox_type),
            sandbox_requested: sandbox_type != codex_sandboxing::SandboxType::None,
            permissions: environment.permission_profile(),
            exec_server_permissions: environment.permission_profile(),
            enforce_managed_network: false,
            manager: &manager,
            sandbox_cwd: environment.cwd(),
            workspace_roots: environment.workspace_roots(),
            sandbox_exe: None,
            use_legacy_landlock: config.use_legacy_landlock,
            windows_sandbox_type: config.windows_sandbox_type,
            windows_sandbox_level: config.windows_sandbox_level,
            network_denial_cancellation_token: None,
            network_proxy: None,
        };
        let output = tool.run(req, &attempt, tool_ctx).await?;
        Ok(OrchestratorRunResult {
            output,
            deferred_network_approval: None,
        })
    }
}
