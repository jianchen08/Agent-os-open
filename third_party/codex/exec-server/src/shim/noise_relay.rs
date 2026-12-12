//! 垫片：上游的 `noise_relay` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - client_transport 经 crate::noise_relay::NoiseHarnessConnectionArgs
//! - server::transport 经 crate::noise_relay::MAX_NOISE_RELAY_WEBSOCKET_MESSAGE_SIZE
//! - server::transport 经 crate::noise_relay::admission::HandshakeBudget
//! - server::handler 经 crate::noise_relay::stream_handler::DirectNoiseAttachment
//! - server::processor 经 crate::noise_relay::stream_handler::DirectNoiseAttachment
//! - server::session_registry 经 crate::noise_relay::stream_handler::DirectNoiseAttachment
//!
//! 上游是 Noise 中继：把 rendezvous WebSocket 适配成 JSON-RPC 连接，带握手就绪信号。
//! 本仓只用本地执行器，垫片保留类型与配置，适配函数不实现（远程中继路径不可达）。

use tokio::sync::oneshot;
use tokio::time::Instant;
use tokio_tungstenite::tungstenite::protocol::WebSocketConfig;

use crate::ExecServerError;
use crate::connection::JsonRpcConnection;
use crate::noise_channel::NoiseChannelIdentity;
use crate::noise_channel::NoiseChannelPublicKey;

#[path = "noise_relay/admission.rs"]
pub mod admission;
#[path = "noise_relay/stream_handler.rs"]
pub mod stream_handler;

/// 一条中继记录的上限；WebSocket 两侧的帧与消息限制都取它（照上游）。
pub const MAX_NOISE_RELAY_WEBSOCKET_MESSAGE_SIZE: usize = 256 * 1024;

pub fn noise_relay_websocket_config() -> WebSocketConfig {
    WebSocketConfig::default()
        .max_frame_size(Some(MAX_NOISE_RELAY_WEBSOCKET_MESSAGE_SIZE))
        .max_message_size(Some(MAX_NOISE_RELAY_WEBSOCKET_MESSAGE_SIZE))
}

/// 绑定一条 harness WebSocket 需要的登记材料（照上游字段）。
pub struct NoiseHarnessConnectionArgs {
    pub connection_label: String,
    pub environment_id: String,
    pub executor_registration_id: String,
    pub identity: NoiseChannelIdentity,
    pub responder_public_key: NoiseChannelPublicKey,
    pub harness_key_authorization: String,
}

/// 一条 Noise 承载的 JSON-RPC 连接，外加「认证握手已就绪」的信号（照上游字段）。
pub struct NoiseHarnessConnection {
    pub connection: JsonRpcConnection,
    pub handshake_ready: oneshot::Receiver<Result<(), ExecServerError>>,
    pub stream_id: String,
    pub handshake_started: Instant,
}

pub fn noise_harness_connection_from_websocket_with_readiness<T>(
    _stream: T,
    _args: NoiseHarnessConnectionArgs,
) -> NoiseHarnessConnection {
    unimplemented!("noise relay is not built into this shim")
}
