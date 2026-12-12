//! 垫片：上游的 `plugins` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools::runtimes::unified_exec 经 crate::plugins::metrics::sidecar_for_command
//! - unified_exec::async_watcher 经 crate::plugins::metrics::finish_and_track_measurements
//! - unified_exec::process_manager 经 crate::plugins::metrics::finish_and_track_measurements

#[path = "plugins/metrics.rs"]
pub mod metrics;
