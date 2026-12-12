//! 上游 `otel/src/metrics/mod.rs` 的空操作版：客户端、配置、计时器都在，采集与导出不在。

pub(crate) mod client;
pub(crate) mod config;
pub(crate) mod error;
pub(crate) mod names;
pub(crate) mod tags;
pub(crate) mod timer;
pub(crate) mod validation;

use std::time::Duration;

pub use crate::metrics::client::MetricsClient;
pub use crate::metrics::config::MetricsConfig;
pub use crate::metrics::config::MetricsExporter;
pub use crate::metrics::error::MetricsError;
pub use crate::metrics::error::Result;
pub use crate::metrics::tags::ORIGINATOR_TAG;
pub use crate::metrics::tags::SessionMetricTagValues;
pub use crate::metrics::tags::bounded_originator_tag_value;
pub use crate::metrics::timer::Timer;
pub use names::*;

/// 进程级安装的指标客户端：垫片不采集，恒答「没有」。
pub fn global() -> Option<MetricsClient> {
    None
}

/// 上游 `buffered.rs` 的全局指标挂点：没有全局客户端，什么都不记。
pub fn record_global_operation(_kind: &str, _tags: &[(&str, &str)]) {}

/// 上游 `buffered.rs` 的全局时长挂点：没有全局客户端，什么都不记。
pub fn record_global_duration(_kind: &str, _duration: Duration, _tags: &[(&str, &str)]) {}
