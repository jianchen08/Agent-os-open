//! 垫片：上游的 `responses_metadata` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - sandbox_tags 经 crate::responses_metadata::CodexResponsesMetadata
//!
//! 上游是随 Responses 请求带出的模型/MCP 元数据标签袋。垫片保留两个被写入的槽位。

#[derive(Clone, Debug, Default)]
pub struct CodexResponsesMetadata {
    pub sandbox: Option<String>,
    pub sandbox_mode: Option<String>,
}
