//! 垫片 crate：上游的 `codex-otel`（OTLP / Statsig 遥测导出与埋点）已整个裁掉，这里承接保留文件对它的引用。
//! 上游没有此文件。接口形态照上游（保留文件逐字编得过），采集与导出全不做；
//! 指标名常量、标签校验、W3C trace context 传递这些纯函数件照上游逐字搬。

pub mod config;
pub(crate) mod events;
pub(crate) mod metrics;
pub(crate) mod provider;
pub(crate) mod trace_context;

use std::fmt;

use serde::Serialize;

pub use crate::config::OtelExporter;
pub use crate::config::OtelHttpProtocol;
pub use crate::config::StatsigMetricsSettings;
pub use crate::events::session_telemetry::SessionTelemetry;
pub use crate::metrics::MetricsClient;
pub use crate::metrics::MetricsConfig;
pub use crate::metrics::MetricsError;
pub use crate::metrics::MetricsExporter;
pub use crate::metrics::Result as MetricsResult;
pub use crate::metrics::Timer;
pub use crate::metrics::global;
pub use crate::metrics::names::*;
pub use crate::metrics::tags::ORIGINATOR_TAG;
pub use crate::metrics::tags::SessionMetricTagValues;
pub use crate::metrics::tags::bounded_originator_tag_value;
pub use crate::provider::BlockingHttpService;
pub use crate::provider::BlockingMetricsDestination;
pub use crate::provider::OtelProvider;
pub use crate::trace_context::SpanLink;
pub use crate::trace_context::context_from_w3c_trace_context;
pub use crate::trace_context::current_span_trace_id;
pub use crate::trace_context::current_span_w3c_trace_context;
pub use crate::trace_context::inject_span_w3c_trace_headers;
pub use crate::trace_context::set_parent_from_context;
pub use crate::trace_context::set_parent_from_w3c_trace_context;
pub use crate::trace_context::span_w3c_trace_context;
pub use crate::trace_context::traceparent_context_from_env;
pub use crate::trace_context::validate_tracestate_entries;
pub use crate::trace_context::validate_tracestate_member;
pub use crate::trace_context::w3c_trace_context_from_context;
pub use codex_utils_string::sanitize_metric_tag_value;

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ToolDecisionSource {
    AutomatedReviewer,
    Config,
    User,
}

impl fmt::Display for ToolDecisionSource {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(match self {
            Self::AutomatedReviewer => "automated_reviewer",
            Self::Config => "config",
            Self::User => "user",
        })
    }
}

/// Coarsens the authentication domain into the dimensions used by telemetry.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TelemetryAuthMode {
    ApiKey,
    Chatgpt,
}

impl fmt::Display for TelemetryAuthMode {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(match self {
            Self::ApiKey => "api_key",
            Self::Chatgpt => "chatgpt",
        })
    }
}

/// Install externally managed, non-Statsig process-global metrics. 垫片没有全局客户端，原样返回句柄。
pub fn install_global_metrics(metrics: MetricsClient) -> MetricsClient {
    metrics
}

/// Start a metrics timer using the globally installed metrics client. 垫片没有全局客户端。
pub fn start_global_timer(_name: &str, _tags: &[(&str, &str)]) -> MetricsResult<Timer> {
    Err(MetricsError::ExporterDisabled)
}

/// Returns the resolved Statsig metrics settings for the globally installed OTEL metrics client.
pub fn global_statsig_metrics_settings() -> Option<StatsigMetricsSettings> {
    None
}
