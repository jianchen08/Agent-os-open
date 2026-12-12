//! 垫片：上游的 `noise_relay::admission` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - server::transport 经 crate::noise_relay::admission::HandshakeBudget
//! - server::transport 经 crate::noise_relay::admission::InboundAdmission
//!
//! 上游在 Noise 中继入口做握手准入（预算、授权通知、关停信号）。垫片保留字段形态，
//! 不实现准入逻辑；远程中继路径不可达。

use std::sync::Arc;

use tokio::sync::Notify;
use tokio_util::sync::CancellationToken;

#[derive(Default)]
pub struct HandshakeBudget;

pub struct InboundAdmission {
    pub budget: Arc<HandshakeBudget>,
    pub authorized: Arc<Notify>,
    pub shutdown: CancellationToken,
}
