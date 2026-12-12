//! 插件启用层（L1 Enabled）+ 激活策略（L2 activation）。
//!
//! 安装触发模型（docs/working/重要设计/插件安装与触发模型设计.md）：
//! - L0 Installed：磁盘有包 + discover 扫到（loader 负责）
//! - L1 Enabled：本模块控制，disabled 的插件不进注册表出口
//! - L2 activation：eager/lazy/manual（loader 据此决定 load 时机）
//! - L3 Invoked：运行时调用（引擎/工具/HTTP/钩子）
//!
//! 数据源：`config/kernel/default_profile.yaml`。
//! 优先级：manifest 显式声明 > profile > defaults。

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::time::SystemTime;

use agentos_core::traits::ActivationPolicy;
use serde::Deserialize;

/// default_profile.yaml 的一个插件条目。
#[derive(Debug, Clone, Deserialize, Default)]
pub struct ProfileEntry {
    #[serde(default)]
    pub enabled: Option<bool>,
    #[serde(default)]
    pub activation: Option<ActivationPolicy>,
}

/// default_profile.yaml 的 defaults 段。
#[derive(Debug, Clone, Deserialize, Default)]
pub struct ProfileDefaults {
    #[serde(default)]
    pub enabled: Option<bool>,
    #[serde(default)]
    pub activation: Option<ActivationPolicy>,
}

/// default_profile.yaml 完整结构。
#[derive(Debug, Clone, Deserialize, Default)]
pub struct PluginProfile {
    #[serde(default)]
    pub version: u32,
    #[serde(default)]
    pub plugins: HashMap<String, ProfileEntry>,
    #[serde(default)]
    pub defaults: ProfileDefaults,
}

/// 插件启用状态查询器（L1 Enabled 层）。
///
/// 合并优先级：manifest > profile.plugins[id] > profile.defaults > 内置默认(enabled=true, lazy)。
/// 在内核启动期读 default_profile.yaml 构造，注册循环 + schema 聚合用它过滤。
#[derive(Debug, Clone, Default)]
pub struct PluginEnablement {
    profile: PluginProfile,
    /// profile 文件解析失败标记（K6）：损坏 = 启停配置不可信 → is_enabled
    /// 一律 false（保守全禁），由启动日志/报告暴露，运维修复后重启恢复。
    corrupted: bool,
}

impl PluginEnablement {
    /// 测试用：直接传入 profile 构造。
    pub fn with_profile(profile: PluginProfile) -> Self {
        Self {
            profile,
            corrupted: false,
        }
    }

    /// profile 是否因解析失败而进入保守全禁态（启动报告用）。
    pub fn is_corrupted(&self) -> bool {
        self.corrupted
    }

    /// 从 config_root 下的 `kernel/default_profile.yaml` 加载（缺失与损坏分化，K6）：
    /// - 文件缺失 → 空 profile（全部走默认：enabled=true, lazy。文档化引导默认，保留）；
    /// - 解析失败 → 空 profile + corrupted 标记：显式禁用过的插件不得借"回退默认
    ///   启用"静默复活——保守全禁（is_enabled 恒 false），warn + 启动报告可见。
    ///
    /// 落点用户空间优先（ADR 2026-09-13-unified-user-root）：启停开关经
    /// `PUT /plugins/{id}/enabled` 写到 `<USER_ROOT>/config/kernel/default_profile.yaml`，
    /// 加载侧读同一份——否则用户关掉的插件重启后又自己回来了。
    pub fn load(config_root: &Path) -> Self {
        Self::load_with_status(config_root).0
    }

    /// profile 文件的落点（用户空间优先，ADR 2026-09-13-unified-user-root）：
    /// 读（本模块）与写（PUT /plugins/{id}/enabled）共用同一解析器。
    pub fn profile_path(config_root: &Path) -> PathBuf {
        agentos_core::user_space::resolve_config_path(config_root, "kernel/default_profile.yaml")
            .unwrap_or_else(|| config_root.join("kernel").join("default_profile.yaml"))
    }

    /// [`Self::load`] 的带读取状态变体：`read_ok = false` 表示文件读失败
    /// （缺失/权限等）。缓存门据此决定是否缓存戳：稳定缺失态可复用，存在但
    /// 读失败不缓存（下一拍重试）。
    fn load_with_status(config_root: &Path) -> (Self, bool) {
        let path = Self::profile_path(config_root);
        match std::fs::read_to_string(&path) {
            Ok(raw) => match serde_yaml::from_str::<PluginProfile>(&raw) {
                Ok(p) => {
                    tracing::info!(
                        target: "plugin-enablement",
                        count = p.plugins.len(),
                        "default_profile.yaml loaded ({} plugins)",
                        p.plugins.len()
                    );
                    (
                        Self {
                            profile: p,
                            corrupted: false,
                        },
                        true,
                    )
                }
                Err(e) => {
                    tracing::warn!(
                        target: "plugin-enablement",
                        "failed to parse {}: {}, fail-closed: all plugins disabled until profile is fixed",
                        path.display(),
                        e
                    );
                    (
                        Self {
                            profile: PluginProfile::default(),
                            corrupted: true,
                        },
                        true,
                    )
                }
            },
            Err(_) => {
                tracing::debug!(
                    target: "plugin-enablement",
                    "no default_profile.yaml at {}, all plugins default to enabled+lazy",
                    path.display()
                );
                (Self::default(), false)
            }
        }
    }

    /// 查询某插件是否启用（L1）。
    ///
    /// 合并优先级：manifest_enabled > profile.plugins[id].enabled > defaults.enabled > true。
    /// manifest 显式 false 则禁用（插件自声明不参与）；显式 true 或缺省则看 profile。
    ///
    /// 例外（K6）：profile 损坏（corrupted）时恒 false——启停配置不可信，manifest
    /// 声明也无法作为放行依据（保守全禁，防显式禁用过的插件复活）。
    pub fn is_enabled(&self, plugin_id: &str, manifest_enabled: Option<bool>) -> bool {
        if self.corrupted {
            return false;
        }
        if let Some(b) = manifest_enabled {
            return b;
        }
        let entry = self.profile.plugins.get(plugin_id);
        entry
            .and_then(|e| e.enabled)
            .or(self.profile.defaults.enabled)
            .unwrap_or(true)
    }

    /// 查询某插件的激活策略（L2）。
    ///
    /// 合并优先级：manifest_activation > profile.plugins[id].activation > defaults.activation > Lazy。
    pub fn activation(
        &self,
        plugin_id: &str,
        manifest_activation: Option<ActivationPolicy>,
    ) -> ActivationPolicy {
        if let Some(manifest_activation) = manifest_activation {
            return manifest_activation;
        }
        let entry = self.profile.plugins.get(plugin_id);
        entry
            .and_then(|e| e.activation)
            .or(self.profile.defaults.activation)
            .unwrap_or_default()
    }
}

/// profile 文件读取戳：解析后的路径 + mtime + 字节长度。
///
/// `(path, modified, size)` 足以识别常规编辑器/写入工具的内容变更（正常写路径
/// 必 bump mtime；同 mtime 同 size 的原位改写属不可检测面）。路径入戳防
/// 用户空间文件出现/消失导致的落点切换被 mtime 巧合掩盖。
#[derive(Debug, Clone, PartialEq, Eq)]
struct ProfileStamp {
    path: PathBuf,
    modified: SystemTime,
    size: u64,
}

/// 取 profile 文件戳；文件缺失/不可 stat → None（缺失态复用，stat 仍逐拍）。
fn profile_stamp(path: &Path) -> Option<ProfileStamp> {
    let meta = std::fs::metadata(path).ok()?;
    Some(ProfileStamp {
        path: path.to_path_buf(),
        modified: meta.modified().ok()?,
        size: meta.len(),
    })
}

/// profile mtime 门控重读器（热发现每趟 sync 复用）：文件戳未变 → 复用上次
/// 读入结果，不重读不重解析；戳变/首读/上回读盘失败 → 重读并刷新戳。
///
/// 语义与逐趟 [`PluginEnablement::load`] 等价：运行期 PUT enabled 的写盘结果
/// 在下一拍可见（写盘必 bump mtime/size），缺失态仍按文档化默认（全启用）。
#[derive(Debug, Default)]
pub struct PluginEnablementCache {
    current: Option<PluginEnablement>,
    stamp: Option<ProfileStamp>,
    /// 上回读入时文件缺失（缺失态可复用，但文件出现必须重读）。
    known_missing: bool,
}

impl PluginEnablementCache {
    pub fn new() -> Self {
        Self::default()
    }

    /// 按文件戳门控取 profile：返回（当前启停配置, 本次是否重读）。
    ///
    /// 戳未变直接复用（含稳定的缺失态）；首读 / 戳变 / 上回读盘失败
    /// （存在但读不出）才读盘。
    pub fn load_if_changed(&mut self, config_root: &Path) -> (&PluginEnablement, bool) {
        let path = PluginEnablement::profile_path(config_root);
        let stamp = profile_stamp(&path);
        let unchanged = match self.current.as_ref() {
            Some(_) => match (&self.stamp, &stamp) {
                (Some(cached), Some(now)) => cached == now,
                (None, None) => self.known_missing,
                _ => false,
            },
            None => false,
        };
        if unchanged {
            return (self.current.as_ref().expect("在场"), false);
        }
        let (loaded, read_ok) = PluginEnablement::load_with_status(config_root);
        self.current = Some(loaded);
        self.known_missing = !read_ok && stamp.is_none();
        // 存在但读盘失败不缓存戳：下一拍重试（瞬时 I/O 故障后可自愈）。
        self.stamp = if read_ok || self.known_missing {
            stamp
        } else {
            None
        };
        (self.current.as_ref().expect("刚写入当前值"), true)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_manifest_enabled_overrides_profile() {
        let mut en = PluginEnablement::default();
        en.profile.plugins.insert(
            "p1".into(),
            ProfileEntry {
                enabled: Some(false),
                activation: None,
            },
        );
        // manifest 显式 true 覆盖 profile 的 false
        assert!(en.is_enabled("p1", Some(true)));
        // manifest 缺省 → 走 profile 的 false
        assert!(!en.is_enabled("p1", None));
    }

    #[test]
    fn test_defaults_apply_when_unlisted() {
        let mut en = PluginEnablement::default();
        en.profile.defaults = ProfileDefaults {
            enabled: Some(false),
            activation: None,
        };
        // 未在 profile 列出 + manifest 缺省 → 走 defaults false
        assert!(!en.is_enabled("unknown_plugin", None));
    }

    #[test]
    fn test_default_enabled_when_no_profile() {
        let en = PluginEnablement::default(); // 空 profile
        assert!(en.is_enabled("anything", None)); // 默认启用
        assert_eq!(en.activation("anything", None), ActivationPolicy::Lazy);
    }

    #[test]
    fn test_activation_merge() {
        let mut en = PluginEnablement::default();
        en.profile.plugins.insert(
            "p1".into(),
            ProfileEntry {
                enabled: None,
                activation: Some(ActivationPolicy::Eager),
            },
        );
        // manifest 缺省 → profile 的 Eager
        assert_eq!(en.activation("p1", None), ActivationPolicy::Eager);
        // manifest Manual 覆盖 profile
        assert_eq!(
            en.activation("p1", Some(ActivationPolicy::Manual)),
            ActivationPolicy::Manual
        );
    }

    #[test]
    fn test_load_from_yaml_string() {
        let yaml = "
version: 1
plugins:
  eager_plugin:
    enabled: true
    activation: eager
  disabled_plugin:
    enabled: false
defaults:
  enabled: true
  activation: lazy
";
        let profile: PluginProfile = serde_yaml::from_str(yaml).unwrap();
        assert_eq!(profile.plugins.len(), 2);
        assert_eq!(
            profile.plugins["eager_plugin"].activation,
            Some(ActivationPolicy::Eager)
        );
        assert!(!profile.plugins["disabled_plugin"].enabled.unwrap());
    }

    /// K6：profile 文件解析失败 → 保守全禁（is_enabled 恒 false，manifest
    /// 显式 true 也不放行）+ is_corrupted 可查（启动报告）。
    /// 显式禁用过的插件不得借"回退默认启用"静默复活。
    #[test]
    fn test_corrupted_profile_disables_everything() {
        let dir = tempfile::tempdir().unwrap();
        // load 走用户层优先解析：开发机 %APPDATA%/agentos/config/ 有真实
        // profile 时未钉桩会读到它（解析成功 → corrupted 恒 false），必须把
        // 用户配置层钉到临时目录内的空位，factory 损坏文件才会被读到。
        let _user = crate::test_env::UserRootGuard::set(&dir.path().join("user-config"));
        let plugins_cfg = dir.path().join("kernel");
        std::fs::create_dir_all(&plugins_cfg).unwrap();
        std::fs::write(
            plugins_cfg.join("default_profile.yaml"),
            "version: 1\nplugins: [broken\n",
        )
        .unwrap();

        let en = PluginEnablement::load(dir.path());
        assert!(en.is_corrupted(), "解析失败应标记 corrupted");
        assert!(
            !en.is_enabled("any_plugin", None),
            "保守全禁：缺省 manifest"
        );
        assert!(
            !en.is_enabled("any_plugin", Some(true)),
            "保守全禁：manifest 显式 true 也不放行（启停配置不可信）"
        );
        assert!(!en.is_enabled("any_plugin", Some(false)));
    }

    /// K6 对照：文件缺失（非损坏）→ 保留文档化默认（默认启用 + 非 corrupted）。
    #[test]
    fn test_missing_profile_keeps_default_enabled() {
        let dir = tempfile::tempdir().unwrap();
        // 同上：用户配置层钉空位，否则开发机真实 profile 会被当成「文件存在」。
        let _user = crate::test_env::UserRootGuard::set(&dir.path().join("user-config"));
        let en = PluginEnablement::load(dir.path());
        assert!(!en.is_corrupted(), "缺失不是损坏");
        assert!(
            en.is_enabled("any_plugin", None),
            "缺失 → 默认启用（文档化默认）"
        );
    }

    fn write_profile(dir: &Path, body: &str) {
        let kernel = dir.join("kernel");
        std::fs::create_dir_all(&kernel).unwrap();
        std::fs::write(kernel.join("default_profile.yaml"), body).unwrap();
    }

    /// mtime 缓存门：戳未变不重读（返回复用值）；写盘改变戳后重读生效。
    #[test]
    fn test_enablement_cache_reuses_unchanged_profile_and_reloads_on_change() {
        let dir = tempfile::tempdir().unwrap();
        let _user = crate::test_env::UserRootGuard::set(&dir.path().join("user-config"));
        write_profile(
            dir.path(),
            "version: 1\nplugins:\n  p1:\n    enabled: false\n",
        );

        let mut cache = PluginEnablementCache::new();
        let (first, reloaded) = cache.load_if_changed(dir.path());
        assert!(reloaded, "首读必须读盘");
        assert!(!first.is_enabled("p1", None), "盘上 profile 生效");

        // 未触碰文件：第二次调用不得重读（复用同一结果）。
        let (second, reloaded) = cache.load_if_changed(dir.path());
        assert!(!reloaded, "戳未变不得重读");
        assert!(!second.is_enabled("p1", None), "复用结果与首读一致");

        // 写盘（内容长度也变，保证戳必然变化）：下一拍重读并生效。
        write_profile(
            dir.path(),
            "version: 1\nplugins:\n  p1:\n    enabled: true\ndefaults:\n  enabled: true\n",
        );
        let (third, reloaded) = cache.load_if_changed(dir.path());
        assert!(reloaded, "戳变必须重读");
        assert!(third.is_enabled("p1", None), "新 profile 生效");
    }

    /// 缺失态：默认启用，且稳定缺失不重读（只逐拍 stat）；文件出现后立即可见。
    #[test]
    fn test_enablement_cache_missing_profile_defaults_and_picks_up_creation() {
        let dir = tempfile::tempdir().unwrap();
        let _user = crate::test_env::UserRootGuard::set(&dir.path().join("user-config"));

        let mut cache = PluginEnablementCache::new();
        let (first, reloaded) = cache.load_if_changed(dir.path());
        assert!(reloaded, "首读必须尝试");
        assert!(first.is_enabled("p1", None), "缺失 → 默认启用");

        // 缺失态稳定：stat 未变 → 不重读，仍返回默认结果。
        let (second, reloaded) = cache.load_if_changed(dir.path());
        assert!(!reloaded, "缺失态未变 → 不重读");
        assert!(second.is_enabled("p1", None));

        write_profile(
            dir.path(),
            "version: 1\nplugins:\n  p1:\n    enabled: false\n",
        );
        let (third, reloaded) = cache.load_if_changed(dir.path());
        assert!(reloaded, "文件出现必须读到");
        assert!(!third.is_enabled("p1", None), "新文件生效");
        // 读成功后戳入缓存：未变不再重读。
        let (_, reloaded) = cache.load_if_changed(dir.path());
        assert!(!reloaded, "读成功且戳未变 → 不重读");
    }

    /// 损坏态：fail-closed（全禁）与逐趟 load 语义一致；修复写盘后恢复。
    #[test]
    fn test_enablement_cache_corrupted_profile_fail_closed_until_fixed() {
        let dir = tempfile::tempdir().unwrap();
        let _user = crate::test_env::UserRootGuard::set(&dir.path().join("user-config"));
        write_profile(dir.path(), "version: 1\nplugins: [broken\n");

        let mut cache = PluginEnablementCache::new();
        let (first, reloaded) = cache.load_if_changed(dir.path());
        assert!(reloaded, "首读");
        assert!(first.is_corrupted(), "解析失败 → corrupted");
        assert!(
            !first.is_enabled("p1", Some(true)),
            "损坏态保守全禁（manifest 显式 true 也不放行）"
        );
        let (_, reloaded) = cache.load_if_changed(dir.path());
        assert!(!reloaded, "损坏文件戳未变 → 不重读（不刷警告日志）");

        write_profile(
            dir.path(),
            "version: 1\nplugins:\n  p1:\n    enabled: true\n",
        );
        let (fixed, reloaded) = cache.load_if_changed(dir.path());
        assert!(reloaded, "修复写盘后重读");
        assert!(!fixed.is_corrupted(), "修复后解除保守全禁");
        assert!(fixed.is_enabled("p1", None));
    }
}
