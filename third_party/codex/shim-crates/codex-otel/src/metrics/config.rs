//! 上游 `otel/src/metrics/config.rs` 的空操作版：保留文件只拿它当构造参数传，配置项不落地。

#[derive(Clone, Debug, Default)]
pub struct MetricsConfig;

#[derive(Clone, Debug)]
pub enum MetricsExporter {
    InMemory,
    Otlp,
}
