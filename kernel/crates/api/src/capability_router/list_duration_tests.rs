// @feature: FP-0.2.一 插件协议 | @ci: rust-test
//! `pipeline-state.list` 耗时度量：每次调用记一个直方图样本（修复前后同一
//! 指标对比）；越过慢调用阈值另发带行数构成的结构化告警。

use super::*;
use agentos_core::traits::StorageBackend;
use std::time::Duration;

#[derive(Clone)]
struct SharedBuf(Arc<std::sync::Mutex<Vec<u8>>>);

impl<'a> tracing_subscriber::fmt::MakeWriter<'a> for SharedBuf {
    type Writer = SharedBuf;

    fn make_writer(&'a self) -> Self::Writer {
        self.clone()
    }
}

impl std::io::Write for SharedBuf {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        self.0.lock().unwrap().extend_from_slice(buf);
        Ok(buf.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

/// 安装捕获日志的 subscriber（线程局部：current_thread 运行时下被测调用与
/// 用例同线程）。
fn capture_logs() -> (SharedBuf, impl Drop) {
    let buf = SharedBuf(Arc::new(std::sync::Mutex::new(Vec::new())));
    let subscriber = tracing_subscriber::fmt()
        .with_ansi(false)
        .with_writer(buf.clone())
        .finish();
    let guard = tracing::subscriber::set_default(subscriber);
    (buf, guard)
}

fn log_text(buf: &SharedBuf) -> String {
    String::from_utf8(buf.0.lock().unwrap().clone()).expect("日志为 UTF-8")
}

fn list_histogram_count(agg: &MetricsAggregator) -> u64 {
    let views = agg.query(
        Some("kernel"),
        Some(KernelCapabilityRouter::LIST_DURATION_METRIC),
        None,
        &Labels::new(),
    );
    views
        .first()
        .and_then(|view| view.histogram.as_ref())
        .map(|histogram| histogram.count)
        .unwrap_or(0)
}

fn router_with_metrics() -> (KernelCapabilityRouter, MetricsAggregator) {
    let agg = MetricsAggregator::new();
    let store: Arc<dyn StorageBackend> =
        Arc::new(agentos_engine::SqliteStore::open_memory().expect("open_memory"));
    (
        KernelCapabilityRouter::with_metrics(agg.clone()).with_store(store),
        agg,
    )
}

/// 直方图样本 = leader 真实聚合成本（2026-12-04 单飞+缓存口径）：两次调用一次
/// 聚合，第二调用命中缓存只记缓存计数；正常耗时不发慢调用告警。
#[tokio::test]
async fn list_leader_records_histogram_and_hit_records_counter() {
    let (router, agg) = router_with_metrics();
    let (buf, _guard) = capture_logs();

    for _ in 0..2 {
        router
            .handle("pipeline-state", "list", json!({}))
            .await
            .expect("list 应成功");
    }

    assert_eq!(
        list_histogram_count(&agg),
        1,
        "两次调用一次聚合：直方图只记 leader 样本（命中不稀释聚合成本）"
    );
    let hits = agg
        .query(
            Some("kernel"),
            Some(KernelCapabilityRouter::LIST_CACHE_HIT_METRIC),
            None,
            &Labels::new(),
        )
        .first()
        .and_then(|v| v.latest)
        .unwrap_or(0.0);
    assert_eq!(hits, 1.0, "命中路径记缓存命中计数");
    let log = log_text(&buf);
    assert!(
        !log.contains("pipeline-state.list 慢调用"),
        "毫秒级调用不得告警，实际日志：{log}"
    );
}

/// 越过阈值的调用发结构化告警：耗时与行数构成（内存行 / 冷行）可检索。
#[tokio::test]
async fn slow_list_warns_with_row_breakdown() {
    let (router, agg) = router_with_metrics();
    let (buf, _guard) = capture_logs();

    router.record_list_duration(Duration::from_millis(2690), 240, 15);

    let log = log_text(&buf);
    assert!(
        log.contains("pipeline-state.list 慢调用"),
        "慢调用必须 warn 留痕，实际日志：{log}"
    );
    for field in [
        "elapsed_ms=2690",
        "rows=240",
        "memory_rows=15",
        "cold_rows=225",
    ] {
        assert!(log.contains(field), "告警缺字段 {field}，实际日志：{log}");
    }
    assert_eq!(list_histogram_count(&agg), 1, "慢调用同样记直方图样本");
}

/// 阈值边界：恰好之下不发告警（与上一用例构成有区分度的两组输入）。
#[tokio::test]
async fn list_just_below_threshold_does_not_warn() {
    let (router, agg) = router_with_metrics();
    let (buf, _guard) = capture_logs();

    router.record_list_duration(Duration::from_millis(999), 240, 15);

    let log = log_text(&buf);
    assert!(
        !log.contains("pipeline-state.list 慢调用"),
        "阈值之下不得告警，实际日志：{log}"
    );
    assert_eq!(list_histogram_count(&agg), 1, "未告警的调用照样记样本");
}
