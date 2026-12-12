//! 垫片：上游的 `session::turn_context` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools 经 crate::session::turn_context::TurnContext
//! - tools::runtimes::unified_exec 经 crate::session::turn_context::TurnEnvironment
//! - tools::sandboxing 经 crate::session::turn_context::TurnEnvironment
//! - unified_exec 经 crate::session::turn_context::TurnContext
//! - unified_exec::async_watcher 经 crate::session::turn_context::TurnContext
//! - unified_exec::stdin_approval 经 crate::session::turn_context::TurnContext
//!
//! 回合上下文与环境快照。上游的 TurnContext 还挂着历史、审批、插件、技能等几十个
//! 依赖；本仓只保留命令执行链路读到的字段。环境用 `codex_protocol` 的
//! `EnvironmentConfig` 真身（字段足够），这里只补归属壳。

use std::sync::Arc;

use codex_core_plugins::PluginCommandAttribution;
use codex_exec_server::Environment;
use codex_exec_server::ExecutorFileSystem;
use codex_file_system::FileSystemSandboxContext;
use codex_network_proxy::NetworkProxy;
use codex_protocol::config_types::ShellEnvironmentPolicy;
use codex_protocol::models::AdditionalPermissionProfile;
use codex_protocol::models::PermissionProfile;
use codex_protocol::protocol::AskForApproval;
use codex_protocol::protocol::EnvironmentConfig;
use codex_protocol::protocol::EnvironmentConfigState;
use codex_protocol::protocol::TurnEnvironmentSelection;
use codex_protocol::sandbox::SandboxOverride;
use codex_sandboxing::policy_transforms::effective_permission_profile;
use codex_utils_absolute_path::AbsolutePathBuf;
use codex_utils_path_uri::PathConvention;
use codex_utils_path_uri::PathUri;

use crate::config::Config;
use crate::shell::Shell;
use crate::shell_snapshot::ShellSnapshotFile;
use crate::shell_snapshot::ShellSnapshotSandbox;
use crate::tools::sandboxing::executor_windows_sandbox_selection;

/// 一次采样请求所在的回合（只保留保留文件实际读到的成员）。
pub struct TurnContext {
    pub sub_id: String,
    pub config: Arc<Config>,
    pub code_mode_available: bool,
}

impl TurnContext {
    pub fn approval_policy(&self) -> AskForApproval {
        AskForApproval::OnRequest
    }

    pub fn strict_auto_review_enabled(&self) -> bool {
        false
    }

    /// 本回合对某环境的追加授权。本垫片不承载实时授权流：没有授权。
    pub fn granted_permissions(
        &self,
        _environment_id: &str,
    ) -> Option<AdditionalPermissionProfile> {
        None
    }

    /// 对该权限档生效的网络代理。代理本体在本仓网络面，垫片不分发。
    pub fn network_for(&self, _profile: &PermissionProfile) -> Option<&NetworkProxy> {
        None
    }

    pub fn plugin_attribution_for_command(
        &self,
        _command: &[String],
        _cwd: &AbsolutePathBuf,
    ) -> Option<PluginCommandAttribution> {
        None
    }

    pub async fn plugin_attribution_for_executor_command(
        &self,
        _command: &[String],
        _cwd: &PathUri,
        _file_system: &dyn ExecutorFileSystem,
    ) -> Option<PluginCommandAttribution> {
        None
    }
}

/// 环境配置的来源：线程派生或属主提供。
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum EnvironmentConfigOrigin {
    Thread,
    Owner,
}

/// 环境快照的延迟捕获任务。本垫片不预热身快照：永远处于「尚未就绪」。
#[derive(Clone, Debug, Default)]
pub struct ShellSnapshotTask;

impl ShellSnapshotTask {
    pub fn peek(&self) -> Option<&Option<Arc<ShellSnapshotFile>>> {
        None
    }
}

/// 回合所选的一个执行环境。
#[derive(Clone)]
pub struct TurnEnvironment {
    pub selection: TurnEnvironmentSelection,
    pub shell: Option<Shell>,
    pub shell_snapshot: ShellSnapshotTask,
    pub shell_snapshot_v2_supported: bool,
    pub(crate) config_origin: EnvironmentConfigOrigin,
    pub(crate) executor_platform_os: Option<String>,
    pub(crate) user_home_dir: Option<PathUri>,
    pub(crate) temporary_directories: Option<Vec<PathUri>>,
    environment: Arc<Environment>,
}

impl std::fmt::Debug for TurnEnvironment {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("TurnEnvironment")
            .field("environment_id", &self.selection.environment_id)
            .field("environment", &self.environment)
            .field("cwd", &self.selection.cwd)
            .field("workspace_roots", &self.config().workspace_roots)
            .field("shell", &self.shell)
            .field("executor_platform_os", &self.executor_platform_os)
            .field("config", self.config())
            .field("config_origin", &self.config_origin)
            .finish_non_exhaustive()
    }
}

impl TurnEnvironment {
    pub fn new(
        selection: TurnEnvironmentSelection,
        config_origin: EnvironmentConfigOrigin,
        environment: Arc<Environment>,
        shell: Option<Shell>,
    ) -> Self {
        Self {
            selection,
            shell,
            shell_snapshot: ShellSnapshotTask,
            shell_snapshot_v2_supported: false,
            config_origin,
            executor_platform_os: None,
            user_home_dir: None,
            temporary_directories: None,
            environment,
        }
    }

    pub fn environment(&self) -> &Arc<Environment> {
        &self.environment
    }

    pub fn config(&self) -> &EnvironmentConfig {
        match &self.selection.config {
            EnvironmentConfigState::Ready(config) => config,
            _ => unreachable!("ready turn environments always carry resolved configuration"),
        }
    }

    pub fn shell_environment_policy(&self) -> &ShellEnvironmentPolicy {
        &self.config().shell_environment_policy
    }

    /// 捕获或复用 shell 快照。垫片不建快照：恒「没有快照」。
    pub async fn shell_snapshot(
        &self,
        _cwd: &AbsolutePathBuf,
        _command: &[String],
        _shell: &Shell,
        _config: &Config,
        _sandbox: Option<ShellSnapshotSandbox>,
    ) -> Option<Arc<ShellSnapshotFile>> {
        None
    }

    pub fn cwd(&self) -> &PathUri {
        &self.selection.cwd
    }

    pub fn workspace_roots(&self) -> &[PathUri] {
        &self.config().workspace_roots
    }

    pub fn permission_profile(&self) -> &PermissionProfile {
        self.config().permission_profile.permission_profile()
    }

    /// 把项目根物化进权限档（供需要完整路径集合的调用方使用）。
    pub fn permission_profile_with_workspace_roots(&self) -> PermissionProfile {
        self.permission_profile()
            .clone()
            .materialize_project_roots_with_path_uris(self.workspace_roots())
    }

    pub fn active_permission_profile(
        &self,
    ) -> Option<codex_protocol::models::ActivePermissionProfile> {
        self.config().permission_profile.active_permission_profile()
    }

    pub fn executor_path_convention(&self) -> Option<PathConvention> {
        if self.executor_platform_os.is_some() {
            return Some(PathConvention::native());
        }
        let shell = self.shell.as_ref()?;
        if shell
            .shell_path
            .to_string_lossy()
            .starts_with('/')
        {
            return Some(PathConvention::Posix);
        }
        Some(PathConvention::native())
    }

    pub fn has_denied_reads(&self) -> bool {
        self.permission_profile()
            .file_system_sandbox_policy()
            .has_denied_read_restrictions_for_convention(self.executor_path_convention())
    }

    /// 本环境本轮生效的沙箱上下文（叠加本环境的追加授权）。
    pub fn sandbox_context(
        &self,
        additional_permissions: Option<AdditionalPermissionProfile>,
    ) -> FileSystemSandboxContext {
        let config = self.config();
        let permissions = effective_permission_profile(
            self.permission_profile(),
            additional_permissions.as_ref(),
        );
        FileSystemSandboxContext {
            sandbox_override: SandboxOverride::NoOverride,
            permissions,
            cwd: self.cwd().clone(),
            workspace_roots: self.workspace_roots().to_vec(),
            user_home_dir: self.user_home_dir.clone(),
            temporary_directories: self.temporary_directories.clone(),
            windows_sandbox_selection: executor_windows_sandbox_selection(
                config.windows_sandbox_type,
                config.windows_sandbox_level,
                self.cwd(),
            ),
            windows_sandbox_proxy_settings_mode: None,
            use_legacy_landlock: config.use_legacy_landlock,
        }
    }
}

/// 一次采样请求捕获的环境集合。
#[derive(Clone, Default)]
pub struct TurnEnvironmentSnapshot {
    environments: Vec<TurnEnvironment>,
}

impl TurnEnvironmentSnapshot {
    pub fn new(environments: Vec<TurnEnvironment>) -> Self {
        Self { environments }
    }

    pub fn turn_environments(&self) -> std::slice::Iter<'_, TurnEnvironment> {
        self.environments.iter()
    }
}
