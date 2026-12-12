//! 会话传输内核——channel/WS 内核化（ADR §7）。
// @feature: FP-0.2.八 多租户 | @ci: rust-test
//!
//! 承接 0.1 `src/channels/websocket/` 全部职责，Rust 重写。模块对应：
//! - [`connection_registry`]：user_id/thread_id → 连接，多端并存 + 配额超限踢旧
//!   （ADR 2026-10-01-multi-frontend-connection）
//! - [`auth`]：token 校验，握手拒绝码（4001）
//! - [`event_bus`]：FrontendEventBus，唯一出口 `push_to_*`，背压 + per-plugin 限流
//! - [`replay`]：per-thread 环形缓冲，断线重放 + 溢出 `resync_required`（B9 交互族不进重放）
//! - [`router`]：inbound `user_input`/`interaction_response`/`stop_generation` 路由
//! - [`resume`]：断线重连切活跃 pipeline sink + 离线事件重放
//!
//! [来源: docs/working/重要设计/插件能力统一模型设计.md §7]

pub mod auth;
pub mod connection_registry;
pub mod coordinator;
pub mod event_bus;
pub mod metrics;
pub mod pipeline_state_registry;
pub mod replay;
pub mod router;

pub use connection_registry::ConnectionRegistry;
pub use coordinator::SessionCoordinator;
pub use metrics::SessionMetrics;
pub use pipeline_state_registry::{global_registry, PipelineStateRegistry};

/// 出站消息投递抽象（ADR §7.2 唯一出口 push_to_* 的底层 sink）。
///
/// session crate 不直接依赖 axum，通过此 trait 抽象 WS 文本帧发送；
/// api crate 提供 axum `WebSocket` 的适配实现。便于测试用 mock sink 验证
/// 路由/重放/限流逻辑，无需真实 WS 连接。
#[async_trait::async_trait]
pub trait EventSink: Send + Sync {
    /// 异步发送一条文本消息，返回是否成功（失败 = 连接已断/发送超时）。
    async fn send_text(&self, text: &str) -> bool;

    /// 共享句柄投递（KE-4 续 #6，WP-C §4 #12）：扇出方以**同一份**帧文本
    /// 句柄投递多个连接，实现方可零拷贝入队（引用计数），N 连接扇出从「每
    /// 连接一份完整拷贝」降为一次分配 + N 次引用计数。默认回退
    /// [`Self::send_text`]（实现方按原语义拷贝，行为与开销同旧路径，测试
    /// mock 零改动）。字节预算/背压语义由实现方按与 `send_text` 同一闸承载。
    async fn send_shared(&self, text: &std::sync::Arc<str>) -> bool {
        self.send_text(text).await
    }

    /// 返回 sink 的唯一身份标识（连接注册表去重/超限踢旧 LRU 比较用）。
    fn id(&self) -> u64;

    /// 关闭底层连接。每 user 连接数超限踢最旧时必须调用——否则旧 socket
    /// 残留为幽灵连接（收不到事件也断不开），对端批量断连时才集中暴露。
    /// 默认空实现，测试 mock sink 无需实现。
    fn shutdown(&self) {}

    /// 以 4001 族关闭连接（鉴权类拒绝：用户→租户解析存储故障 fail-closed，
    /// K8 修订 ADR 2026-10-10）。与 [`EventSink::shutdown`]（超限踢旧，
    /// Close 4000 两段式）区分：4001 前端走 refreshToken → 重连自愈。
    /// 默认空实现，测试 mock sink 无需实现。
    fn shutdown_auth_reject(&self) {}

    /// 出站队列在飞帧数（堆栈级诊断面：消费端停滞积压观测）。
    /// 默认 None = 该 sink 不披露队列深度（测试 mock / 无队列实现）。
    fn pending_frames(&self) -> Option<usize> {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::EventSink;

    /// 不覆盖 shutdown 默认实现的最小 sink（验证默认空实现可安全调用）。
    struct BareSink;

    #[async_trait::async_trait]
    impl EventSink for BareSink {
        async fn send_text(&self, _text: &str) -> bool {
            true
        }
        fn id(&self) -> u64 {
            1
        }
    }

    #[tokio::test]
    async fn default_shutdown_is_safe_noop() {
        let sink = BareSink;
        sink.shutdown(); // 默认实现：测试 mock sink 无需释放真实连接
        sink.shutdown_auth_reject(); // 同上：鉴权类拒绝的默认空实现可安全调用
        assert!(sink.send_text("ping").await);
        assert_eq!(sink.id(), 1);
    }
}
