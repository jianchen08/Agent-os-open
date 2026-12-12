//! 垫片：上游的 `remote` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - environment 经 crate::remote::NoiseRendezvousEnvironmentConfig
//! - environment_bootstrap 经 crate::remote::NoiseRendezvousEnvironmentConfig
//! - server::transport 经 crate::remote::RegistryHarnessKeyValidator
//!
//! 上游是远程执行器的登记客户端：用环境注册表换 Noise rendezvous 材料。垫片不做网络请求：
//! 配置可构造并保留 Debug，连接提供器一律报「未实现」，注册表校验器只是占位类型。

use std::sync::Arc;

use codex_http_client::HttpClientFactory;

use crate::ExecServerError;
use crate::client_api::NoiseRendezvousConnectProvider;

#[derive(Clone, Default)]
pub struct NoiseRendezvousEnvironmentConfig {
    base_url: String,
    environment_id: String,
    auth_token: String,
    chatgpt_account_id: Option<String>,
}

impl std::fmt::Debug for NoiseRendezvousEnvironmentConfig {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("NoiseRendezvousEnvironmentConfig")
            .field("base_url", &"<redacted>")
            .field("environment_id", &self.environment_id)
            .field("auth_token", &"<redacted>")
            .finish()
    }
}

impl NoiseRendezvousEnvironmentConfig {
    pub(crate) fn new(
        base_url: String,
        environment_id: String,
        bearer_token: String,
        chatgpt_account_id: Option<String>,
    ) -> Result<Self, ExecServerError> {
        Ok(Self {
            base_url,
            environment_id,
            auth_token: bearer_token,
            chatgpt_account_id,
        })
    }

    pub(crate) fn into_connect_provider(
        self,
        _http_client_factory: HttpClientFactory,
    ) -> Result<Arc<dyn NoiseRendezvousConnectProvider>, ExecServerError> {
        Err(ExecServerError::EnvironmentRegistryConfig(
            "noise rendezvous is not built into this shim".to_string(),
        ))
    }
}

#[derive(Clone, Default)]
pub(crate) struct RegistryHarnessKeyValidator;
