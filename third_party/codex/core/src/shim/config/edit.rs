//! 垫片：上游的 `config::edit` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - windows_sandbox 经 crate::config::edit::ConfigEditsBuilder
//!
//! 上游是配置文件的可撤销编辑。本仓不写上游配置文件：链式接口保留，落盘为空操作。

use std::path::Path;
use std::path::PathBuf;

#[derive(Clone, Debug, Default)]
pub struct ConfigEditsBuilder {
    codex_home: PathBuf,
    windows_sandbox_mode: Option<String>,
}

impl ConfigEditsBuilder {
    pub fn new(codex_home: &Path) -> Self {
        Self {
            codex_home: codex_home.to_path_buf(),
            windows_sandbox_mode: None,
        }
    }

    pub fn set_windows_sandbox_mode(mut self, mode: impl Into<String>) -> Self {
        self.windows_sandbox_mode = Some(mode.into());
        self
    }

    pub fn clear_legacy_windows_sandbox_keys(self) -> Self {
        self
    }

    /// 配置写入属本仓配置面；垫片不落盘。
    pub async fn apply(self) -> std::io::Result<()> {
        let Self {
            codex_home,
            windows_sandbox_mode,
        } = self;
        tracing::debug!(
            ?codex_home,
            ?windows_sandbox_mode,
            "config edits are not persisted by this shim"
        );
        Ok(())
    }
}
