//! 垫片：上游的 `discover_v2::capability_discoveries` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - fs_helper 经 crate::discover_v2::capability_discoveries::load_capability_discovery_batch
//!
//! 上游并发读各能力根、按响应预算归并。垫片不碰磁盘：批量加载直接回「不支持」。

use std::io;

use crate::discover_v2::capability_locations::CapabilityLocation;
use crate::local_file_system::LocalFileSystem;
use crate::protocol::DiscoverV2CapabilitiesResponse;

pub async fn load_capability_discovery_batch(
    _file_system: &LocalFileSystem,
    _locations: &[CapabilityLocation],
    _warnings: Vec<String>,
) -> io::Result<DiscoverV2CapabilitiesResponse> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "capability discovery is not built into this shim",
    ))
}
