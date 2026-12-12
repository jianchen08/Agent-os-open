//! 上游 `otel/src/provider.rs` 的空操作版：不建导出器、不挂 tracing 层；接口形态照上游。

use std::error::Error;

use tracing::Metadata;

use crate::config::OtelSettings;
use crate::metrics::MetricsClient;
use crate::metrics::MetricsConfig;

pub use self::exporters::BlockingHttpService;
pub use self::exporters::BlockingMetricsDestination;

mod exporters;

#[derive(Debug, Default)]
pub struct OtelProvider {
    metrics: Option<MetricsClient>,
}

impl OtelProvider {
    pub fn shutdown(&self) {}

    pub fn try_new(_settings: &OtelSettings) -> Result<Option<Self>, Box<dyn Error>> {
        Ok(None)
    }

    pub fn try_new_for_process(_settings: &OtelSettings) -> Result<Option<Self>, Box<dyn Error>> {
        Ok(None)
    }

    pub fn try_new_http_traces(_settings: &OtelSettings) -> Result<Option<Self>, Box<dyn Error>> {
        Ok(None)
    }

    pub fn try_new_http_metrics(_settings: &OtelSettings) -> Result<Option<Self>, Box<dyn Error>> {
        Ok(None)
    }

    pub fn codex_export_filter(_meta: &Metadata<'_>) -> bool {
        false
    }

    pub fn log_export_filter(_meta: &Metadata<'_>) -> bool {
        false
    }

    pub fn trace_export_filter(_meta: &Metadata<'_>) -> bool {
        false
    }

    pub fn metrics(&self) -> Option<&MetricsClient> {
        self.metrics.as_ref()
    }

    pub fn metrics_from_config(&self, _config: MetricsConfig) -> Option<MetricsClient> {
        None
    }
}
