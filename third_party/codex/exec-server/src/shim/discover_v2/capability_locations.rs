//! 垫片：上游的 `discover_v2::capability_locations` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - fs_helper 经 crate::discover_v2::capability_locations::CapabilityLocation
//! - server::processor 经 crate::discover_v2::capability_locations::CapabilityLocationRequest
//!
//! 上游把固定的 home/cache 根解析成能力位置。垫片保留类型与序列化形态（fs 请求里要传），
//! 不做解析。

use codex_utils_path_uri::PathUri;
use serde::Deserialize;
use serde::Serialize;

/// 执行器侧给出的固定路径（不是从沙箱 helper 的净化环境里读）。
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct CapabilityLocationRequest {
    pub codex_home: PathUri,
    pub user_home: Option<PathUri>,
    pub system_skills_root: Option<PathUri>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct CapabilityLocation {
    pub root: PathUri,
    pub standalone_root_id: Option<String>,
}
