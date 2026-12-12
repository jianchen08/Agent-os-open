//! 垫片：上游的 `noise_channel` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - client::refresh 经 crate::NoiseChannelPublicKey
//! - client_api 经 crate::NoiseChannelIdentity
//! - client_transport 经 crate::NoiseChannelPublicKey
//! - environment 经 crate::NoiseChannelIdentity
//! - server::transport 经 crate::noise_channel::NoiseChannelIdentity
//!
//! 上游是混合密钥（X25519 + ML-KEM-768）的 Noise 信道。垫片不做密钥运算：身份可以构造、
//! 公钥是空材料，真正的噪声握手不在这里发生。

use std::fmt;

use serde::Deserialize;
use serde::Serialize;

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct NoiseChannelPublicKey {}

#[derive(Clone, Debug, Default)]
pub struct NoiseChannelIdentity;

#[derive(Debug)]
pub struct NoiseChannelError;

impl fmt::Display for NoiseChannelError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("noise channel is not built into this shim")
    }
}

impl std::error::Error for NoiseChannelError {}

impl NoiseChannelIdentity {
    pub fn generate() -> Result<Self, NoiseChannelError> {
        Ok(Self)
    }

    pub fn public_key(&self) -> NoiseChannelPublicKey {
        NoiseChannelPublicKey::default()
    }
}
