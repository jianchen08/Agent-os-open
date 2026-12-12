//! 垫片：上游的 `config` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - exec_policy 经 crate::config::Config
//! - tools::runtimes::unified_exec 经 crate::config::NetworkProxySpec::credential_broker_enabled
//! - tools::runtimes::unified_exec::snapshot_metrics 经 crate::config::Config
//! - unified_exec::shell_snapshot 经 crate::config::NetworkProxySpec
//! - unified_exec::stdin_approval 经 crate::config::NetworkProxySpec
//! - windows_sandbox 经 crate::config::Config
//! - windows_sandbox 经 crate::config::edit::ConfigEditsBuilder
//!
//! 配置聚合件。本仓只保留命令执行与沙箱侧实际读到的字段；配置装载、层级合并、
//! 权限目录等上游机制不带（由本仓配置面另行承载）。

use codex_config::ConfigLayerStack;
use codex_config::types::WindowsSandboxModeToml;
use codex_features::Features;
use codex_protocol::sandbox::effective_windows_sandbox_type;
use codex_sandboxing::SandboxType;
use codex_utils_absolute_path::AbsolutePathBuf;

pub use codex_protocol::models::PermissionProfileSnapshot;

#[path = "config/edit.rs"]
pub mod edit;

/// 一次执行所见的解析后配置（字段照保留文件实际读到的部分）。
pub struct Config {
    pub codex_home: AbsolutePathBuf,
    pub permissions: PermissionsConfig,
    pub features: Features,
    pub code_mode: CodeModeConfig,
    pub active_project: ProjectConfig,
    pub config_layer_stack: ConfigLayerStack,
}

impl Config {
    /// 本地生效的 Windows 沙箱后端（配置模式 + 本地偏好解析后的结果）。
    pub fn effective_local_windows_sandbox_type(&self) -> SandboxType {
        use crate::windows_sandbox::WindowsSandboxLevelExt;
        let level = codex_protocol::config_types::WindowsSandboxLevel::from_config(self);
        effective_windows_sandbox_type(self.permissions.windows_sandbox_type, level)
    }
}

/// 权限面的配置切片。
pub struct PermissionsConfig {
    /// 全局受管网络代理配置；沙箱标签、凭据代理判定都从这里读。
    pub network: Option<NetworkProxySpec>,
    pub windows_sandbox_mode: Option<WindowsSandboxModeToml>,
    pub windows_sandbox_type: SandboxType,
}

/// 受管网络代理的配置形态。本垫片只给判定入口，不装代理本体。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NetworkProxySpec;

impl NetworkProxySpec {
    pub fn enabled(&self) -> bool {
        false
    }

    pub fn credential_broker_enabled(&self) -> bool {
        false
    }

    pub fn configured_proxy_ports(&self) -> std::io::Result<Vec<u16>> {
        Ok(Vec::new())
    }

    pub fn allow_local_binding(&self) -> bool {
        false
    }
}

/// Code Mode 配置切片。
pub struct CodeModeConfig {
    pub disable_in_process_fallback: bool,
}

/// 当前项目配置切片。
pub struct ProjectConfig;

impl ProjectConfig {
    pub fn is_untrusted(&self) -> bool {
        false
    }
}
