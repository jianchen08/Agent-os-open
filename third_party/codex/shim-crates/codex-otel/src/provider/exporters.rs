//! 上游 `otel/src/provider/exporters.rs` 的空操作版：阻塞式 HTTP 服务不建任何导出器。

use std::error::Error;

use super::OtelProvider;

pub struct BlockingHttpService<'a> {
    pub environment: &'a str,
    pub name: &'a str,
    pub version: &'a str,
}

pub enum BlockingMetricsDestination<'a> {
    Statsig,
    OtlpJson(&'a str),
}

impl BlockingHttpService<'_> {
    pub fn traces(&self, _endpoint: &str) -> Result<OtelProvider, Box<dyn Error>> {
        Err("OTLP/HTTP trace exporter is not built into this shim".into())
    }

    pub fn metrics(&self, _destination: BlockingMetricsDestination<'_>) -> Result<Option<OtelProvider>, Box<dyn Error>> {
        Ok(None)
    }
}
