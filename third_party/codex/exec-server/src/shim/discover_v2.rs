//! 垫片：上游的 `discover_v2` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - fs_helper 经 crate::discover_v2::capability_discoveries::load_capability_discovery_batch
//! - fs_helper 经 crate::discover_v2::capability_locations::CapabilityLocation
//! - server::handler 经 crate::discover_v2::capability_manager::CapabilityManager
//! - server::processor 经 crate::discover_v2::capability_manager::CapabilityManager

#[path = "discover_v2/capability_discoveries.rs"]
pub mod capability_discoveries;
#[path = "discover_v2/capability_locations.rs"]
pub mod capability_locations;
#[path = "discover_v2/capability_manager.rs"]
pub mod capability_manager;
