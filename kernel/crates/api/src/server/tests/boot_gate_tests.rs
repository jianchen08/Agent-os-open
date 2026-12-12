// @feature: FP-0.2.一 插件协议 | @ci: rust-test
// ㊱ bind 先行的 readiness 门行为契约（WP-M 取舍 F，用户裁定 2026-12-11）：
// 未就绪一律 503 + Retry-After；promote 后原子透传真路由，门彻底退出请求路径。

use super::*;
use axum::routing::get;

/// 未升级的 boot 门：任意方法任意路径一律 503 + Retry-After（壳侧探测只认
/// 200，非 200 = 未就绪继续轮询；Retry-After 指引退避）。
#[tokio::test]
async fn gate_answers_503_with_retry_after_before_promotion() {
    let gate = BootGateRouter::default();
    for uri in ["/health", "/api/v1/schema", "/"] {
        let res = gate
            .clone()
            .oneshot(Request::builder().uri(uri).body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(
            res.status(),
            StatusCode::SERVICE_UNAVAILABLE,
            "未就绪请求必须 503: {uri}"
        );
        assert_eq!(
            res.headers()
                .get("retry-after")
                .and_then(|v| v.to_str().ok()),
            Some("2"),
            "Retry-After 指引退避间隔: {uri}"
        );
    }
}

/// promote 是原子换引用：同一 gate 实例升级前 503、升级后由真路由应答；
/// 真路由上线后门彻底退出请求路径（未命中的路径拿路由自身的 404，不再 503）。
#[tokio::test]
async fn gate_promotion_serves_real_router_and_exits_request_path() {
    let gate = BootGateRouter::default();
    let before = gate
        .clone()
        .oneshot(
            Request::builder()
                .uri("/health")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(before.status(), StatusCode::SERVICE_UNAVAILABLE);

    gate.upgrade(
        Router::new()
            .route("/health", get(|| async { "ok" }))
            .route("/api/v1/only-here", get(|| async { "here" })),
    );

    let after = gate
        .clone()
        .oneshot(
            Request::builder()
                .uri("/health")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(after.status(), StatusCode::OK, "升级后真路由接管 /health");
    let body = axum::body::to_bytes(after.into_body(), 64).await.unwrap();
    assert_eq!(&body[..], b"ok");

    let miss = gate
        .clone()
        .oneshot(
            Request::builder()
                .uri("/definitely-not-a-route")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(
        miss.status(),
        StatusCode::NOT_FOUND,
        "升级后未命中走真路由 404（门不再兜底 503）"
    );
}
