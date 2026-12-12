//! # Lingxi Plugin Loader — 插件加载器
//!
//! 负责从文件系统发现插件、解析 manifest、验证 Schema、按需实例化。
//! 遵循按需加载全局原则：首次调用时才启动进程，空闲超时自动卸载。
//!
//! ## 模块组织
//!
//! - `loader`: 插件加载器实现——双根扫描、manifest 解析校验、按需加载
//! - `registry`: 能力注册表 + 依赖解析器
//! - `capability_provider`: 把 manifest 的 provides.capabilities 注册成 CapabilityHandler（M4）
//! - `error`: 错误类型
//!
//! （模式包约定资源曾由 `mode_registry` 注册状态机承载，已退役：视图改按需
//! 聚合，见 ADR 2026-10-15-mode-registry-retirement 与 api/src/mode_view.rs。）
//!
//! [来源: docs/0.2_rust_plugin_solution.md §3.7]
//! [来源: docs/tasks/task_05_plugin_system.md]

pub mod capability_provider;
pub mod enablement;
pub mod error;
pub mod instance_config;
pub mod loader;
pub mod native_loader;
pub mod registry;

/// 测试期用户空间环境钉桩（用户空间用例跨模块共用同一把进程级锁）。
#[cfg(test)]
pub mod test_env;

pub use capability_provider::{
    register_provided_capabilities, CapabilityBridge, CapabilityRoute, McpBridge,
    ProvidedCapabilityHandler, VerificationGateLookup,
};
pub use enablement::{PluginEnablement, PluginEnablementCache, PluginProfile, ProfileEntry};
pub use error::LoaderError;
pub use instance_config::{
    boot_load_manifest_snapshot, build_load_manifest, load_instance_config, load_tier_manifest,
    publish_boot_load_manifest, resolve_instance_config_path, validate_boot_roots, BootGuardError,
    BootLoadManifest, InstanceConfig, InstanceConfigError, LoadedInstanceConfig, PluginLoadEntry,
    PluginTier, PluginTiers, TierManifestError, INSTANCE_CONFIG_ENV, INSTANCE_CONFIG_FILENAME,
    INSTANCE_CONFIG_SCHEMA, TIER_MANIFEST_FILENAME,
};
pub use loader::{
    collect_plugin_dirs, load_allowlist_file, AllowlistConfig, AllowlistEntry, AllowlistMode,
    PluginLoaderImpl, CAP_HOST_CSS, CAP_HOST_JS, DANGEROUS_FRONTEND_CAPS,
};
pub use native_loader::NativePluginLoader;
pub use registry::{
    output_schema_error, provides_methods_unbacked, resolve_requires_services,
    sort_manifests_topologically, CapabilityRegistryImpl, PluginScope, PluginScopeRegistry,
    ServiceDepError, ServiceSurface,
};
