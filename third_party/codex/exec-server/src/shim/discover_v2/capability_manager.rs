//! 垫片：上游的 `discover_v2::capability_manager` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - server::handler 经 crate::discover_v2::capability_manager::CapabilityManager
//! - server::processor 经 crate::discover_v2::capability_manager::CapabilityManager
//!
//! 上游缓存能力位置、做预热与重扫。垫片保留构造与调用形态：预热空转，查询报「不支持」。

use std::io;
use std::sync::Arc;

use codex_file_system::FileSystemSandboxContext;

use crate::discover_v2::capability_locations::CapabilityLocationRequest;
use crate::local_file_system::LocalFileSystem;
use crate::protocol::DiscoverV2CapabilitiesResponse;

pub struct CapabilityManager;

impl CapabilityManager {
    pub(crate) fn new(_file_system: LocalFileSystem) -> Arc<Self> {
        Arc::new(Self)
    }

    pub(crate) async fn seed_prewarmed_locations(&self, _request: CapabilityLocationRequest) -> io::Result<()> {
        Ok(())
    }

    pub(crate) async fn prewarm_locations(self: &Arc<Self>) -> io::Result<()> {
        Ok(())
    }

    pub(crate) async fn discover(
        &self,
        _sandbox: Option<FileSystemSandboxContext>,
        _force_reload: bool,
    ) -> io::Result<Arc<DiscoverV2CapabilitiesResponse>> {
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "capability discovery is not built into this shim",
        ))
    }
}
