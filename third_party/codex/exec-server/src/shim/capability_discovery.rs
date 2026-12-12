//! 垫片：上游的 `capability_discovery` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - environment 经 crate::discover_capability_roots
//! - fs_helper 经 crate::discover_capability_roots
//! - server::file_system_handler 经 crate::discover_capability_roots
//!
//! 上游要读文件系统找技能与插件根。本仓两个工具不经过能力发现，垫片不碰磁盘：查询直接报错。

use std::fmt;

use crate::ExecutorFileSystem;
use crate::protocol::CapabilityRootsDiscoverParams;
use crate::protocol::CapabilityRootsDiscoverResponse;

#[derive(Debug)]
pub struct CapabilityDiscoveryError(String);

impl fmt::Display for CapabilityDiscoveryError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(&self.0)
    }
}

impl std::error::Error for CapabilityDiscoveryError {}

pub async fn discover_capability_roots(
    _file_system: &dyn ExecutorFileSystem,
    _params: CapabilityRootsDiscoverParams,
) -> Result<CapabilityRootsDiscoverResponse, CapabilityDiscoveryError> {
    Err(CapabilityDiscoveryError(
        "capability discovery is not built into this shim".to_string(),
    ))
}
