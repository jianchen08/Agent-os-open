//! 垫片 crate：上游的 `codex-core-plugins` 已整个裁掉（插件度量与脚本归属），这里承接保留文件对它的引用。
//! 上游没有此文件。
//! - codex-core: PLUGIN_METRICS_OUTPUT_ENV_VAR、PluginCommandAttribution、PluginMetricsSidecar、strip_output_env

use std::collections::HashMap;

use codex_protocol::models::AdditionalPermissionProfile;

/// 上游常量照搬：环境变量名得与上游一致，清环境时才认得出来。
pub const PLUGIN_METRICS_OUTPUT_ENV_VAR: &str = "CODEX_PLUGIN_METRICS_OUTPUT";

/// 插件脚本命令的归属。本仓没有插件脚本，保留代码只把它当不透明值传递。
#[derive(Clone, Debug)]
pub struct PluginCommandAttribution {
    pub plugin_id: String,
    pub normalized_relative_path: String,
}

/// 插件命令的度量边车。本仓不带插件度量：没有构造口，方法都是空操作。
pub struct PluginMetricsSidecar;

impl PluginMetricsSidecar {
    pub fn install_output_env(&self, _env: &mut HashMap<String, String>) {}

    pub fn additional_permissions(&self) -> AdditionalPermissionProfile {
        AdditionalPermissionProfile::default()
    }
}

/// 上游 strip_output_env 逐字搬。
pub fn strip_output_env(env: &mut HashMap<String, String>) {
    if cfg!(windows) {
        env.retain(|key, _| !key.eq_ignore_ascii_case(PLUGIN_METRICS_OUTPUT_ENV_VAR));
    } else {
        env.remove(PLUGIN_METRICS_OUTPUT_ENV_VAR);
    }
}
