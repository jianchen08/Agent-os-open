//! 上游 `otel/src/events/session_telemetry.rs` 的空操作版：埋点接口照上游，事件不落、指标不记。

use std::time::Duration;

use crate::metrics::MetricsError;
use crate::metrics::Result as MetricsResult;
use crate::metrics::Timer;
use crate::ToolDecisionSource;

#[derive(Debug, Clone, Default)]
pub struct SessionTelemetry;

impl SessionTelemetry {
    pub fn with_metrics(self, _metrics: crate::metrics::MetricsClient) -> Self {
        self
    }

    pub fn with_metrics_config(self, _config: crate::metrics::MetricsConfig) -> MetricsResult<Self> {
        Ok(self)
    }

    pub fn with_provider_metrics(self, _provider: &crate::provider::OtelProvider) -> Self {
        self
    }

    pub fn counter(&self, _name: &str, _inc: i64, _tags: &[(&str, &str)]) {}

    pub fn histogram(&self, _name: &str, _value: i64, _tags: &[(&str, &str)]) {}

    pub fn histogram_with_boundaries(&self, _name: &str, _value: i64, _boundaries: &[f64], _tags: &[(&str, &str)]) {}

    pub fn record_duration(&self, _name: &str, _duration: Duration, _tags: &[(&str, &str)]) {}

    pub fn start_timer(&self, _name: &str, _tags: &[(&str, &str)]) -> Result<Timer, MetricsError> {
        Err(MetricsError::ExporterDisabled)
    }

    pub fn tool_decision(&self, _source: ToolDecisionSource, _tool_name: &str) {}

    pub fn shutdown_metrics(&self) -> MetricsResult<()> {
        Ok(())
    }
}
