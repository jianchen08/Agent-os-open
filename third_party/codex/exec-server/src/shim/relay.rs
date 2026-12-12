//! 垫片：上游的 `relay` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - client_transport 经 crate::relay::HARNESS_KEY_VALIDATION_TIMEOUT
//! - server::transport 经 crate::relay::run_multiplexed_environment
//!
//! 上游是 rendezvous 中继的服务端多路复用。本仓只用本地执行器，垫片保留常量与类型：
//! 连接适配不实现（远程中继路径不可达），多路复用入口空转。

use std::time::Duration;

use crate::connection::JsonRpcConnection;
use crate::noise_channel::NoiseChannelIdentity;
use crate::noise_relay::admission::InboundAdmission;
use crate::remote::RegistryHarnessKeyValidator;

pub const HARNESS_KEY_VALIDATION_TIMEOUT: Duration = Duration::from_secs(10);

pub fn harness_connection_from_websocket<T>(_stream: T, _connection_label: String) -> JsonRpcConnection {
    unimplemented!("noise relay is not built into this shim")
}

pub async fn run_multiplexed_environment<T, H>(
    _stream: T,
    _handler: H,
    _environment_id: String,
    _executor_registration_id: String,
    _identity: NoiseChannelIdentity,
    _validator: RegistryHarnessKeyValidator,
    _admission: Option<InboundAdmission>,
) {
}
