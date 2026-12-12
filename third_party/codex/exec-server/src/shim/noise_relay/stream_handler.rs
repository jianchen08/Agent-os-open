//! 垫片：上游的 `noise_relay::stream_handler` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - server::handler 经 crate::noise_relay::stream_handler::DirectNoiseAttachment
//! - server::processor 经 crate::noise_relay::stream_handler::DirectNoiseAttachment
//! - server::session_registry 经 crate::noise_relay::stream_handler::DirectNoiseAttachment
//!
//! 上游是「一条 Noise 流恰好一个所有者」的直接挂接记录。垫片保留字段形态（会话注册表读
//! harness_key / detached / disconnect），不建立真实挂接。

use std::sync::Weak;

use tokio::sync::watch;
use tokio_util::sync::CancellationToken;

use crate::noise_channel::NoiseChannelPublicKey;

#[derive(Clone)]
pub struct DirectNoiseAttachment {
    pub harness_key: NoiseChannelPublicKey,
    pub detached: CancellationToken,
    /// 中继持有发送端；这个句柄不能把已死的流撑活。
    pub disconnect: Weak<watch::Sender<bool>>,
}
