//! 上游 `otel/src/metrics/client.rs` 的空操作版：接口照上游，采集与上报全不做；
//! 名称与标签校验照上游（调用方看得到的错误口径不变）。

use std::time::Duration;

use opentelemetry_sdk::metrics::data::ResourceMetrics;

use super::config::MetricsConfig;
use super::error::MetricsError;
use super::error::Result;
use super::timer::Timer;
use super::validation::validate_metric_name;
use super::validation::validate_tag_key;
use super::validation::validate_tag_value;

#[derive(Clone, Debug, Default)]
pub struct MetricsClient;

fn validate(name: &str, tags: &[(&str, &str)]) -> Result<()> {
    validate_metric_name(name)?;
    for (key, value) in tags {
        validate_tag_key(key)?;
        validate_tag_value(value)?;
    }
    Ok(())
}

impl MetricsClient {
    /// Build a metrics client from configuration. 垫片不建导出器。
    pub fn new(_config: MetricsConfig) -> Result<Self> {
        Ok(Self)
    }

    pub fn counter(&self, name: &str, inc: i64, tags: &[(&str, &str)]) -> Result<()> {
        validate(name, tags)?;
        if inc < 0 {
            return Err(MetricsError::NegativeCounterIncrement {
                name: name.to_string(),
                inc,
            });
        }
        Ok(())
    }

    pub fn counter_with_analytics_consent(
        &self,
        name: &str,
        inc: i64,
        tags: &[(&str, &str)],
        _analytics_enabled: bool,
    ) -> Result<()> {
        self.counter(name, inc, tags)
    }

    pub fn counter_with_description(
        &self,
        name: &str,
        _description: &str,
        inc: i64,
        tags: &[(&str, &str)],
    ) -> Result<()> {
        self.counter(name, inc, tags)
    }

    pub fn histogram(&self, name: &str, _value: i64, tags: &[(&str, &str)]) -> Result<()> {
        validate(name, tags)
    }

    pub fn histogram_with_boundaries(
        &self,
        name: &str,
        value: i64,
        _boundaries: &[f64],
        tags: &[(&str, &str)],
    ) -> Result<()> {
        self.histogram(name, value, tags)
    }

    pub fn gauge(&self, name: &str, _value: i64, tags: &[(&str, &str)]) -> Result<()> {
        validate(name, tags)
    }

    pub fn gauge_with_description(
        &self,
        name: &str,
        _description: &str,
        value: i64,
        tags: &[(&str, &str)],
    ) -> Result<()> {
        self.gauge(name, value, tags)
    }

    pub fn register_observable_gauge_with_description(
        &self,
        name: &str,
        _description: &str,
        _observe: impl Fn() -> i64 + Send + Sync + 'static,
        tags: &[(&str, &str)],
    ) -> Result<()> {
        validate(name, tags)
    }

    pub fn record_duration(&self, name: &str, _duration: Duration, tags: &[(&str, &str)]) -> Result<()> {
        validate(name, tags)
    }

    pub fn record_duration_seconds_with_description(
        &self,
        name: &str,
        _description: &str,
        _duration: Duration,
        tags: &[(&str, &str)],
    ) -> Result<()> {
        validate(name, tags)
    }

    pub fn start_timer(&self, name: &str, tags: &[(&str, &str)]) -> std::result::Result<Timer, MetricsError> {
        Ok(Timer::new(name, tags, self))
    }

    /// 运行时指标快照：垫片没有快照读取器。
    pub fn snapshot(&self) -> Result<ResourceMetrics> {
        Err(MetricsError::RuntimeSnapshotUnavailable)
    }

    pub fn disable_global_recording(&self) {}

    pub fn flush(&self) -> Result<()> {
        Ok(())
    }

    pub fn shutdown(&self) -> Result<()> {
        Ok(())
    }
}
