// @feature: FP-0.2.〇 管道引擎 | @ci: rust-test
//! state 值 blob 引用重建（读回与写盘对称）。
//!
//! 写盘侧（[`super::SqliteStore`] 的 `encode_state_value_with_blob_tx`）把超
//! 阈值值的 JSON 全文（类型随值保留）写入 blobs 表，读回侧解析即得原值。
//! 解析失败只来自旧写盘格式的存量 blob（字符串原文直存）：按内容原值返回
//! （非损坏，不告警）；blob 缺失（悬空/已被 GC）才是异常，由调用方降级
//! blob_id 并 warn 留痕。

/// blob 内容 → state 值：JSON 解析成功按原值返回；失败 = 旧写盘格式的字符串
/// 原文，按内容原值返回（[`super::decode_state_value`] 的 "str" 分支口径）。
pub(super) fn rebuild_blob_ref_value(bytes: &[u8]) -> serde_json::Value {
    match serde_json::from_slice::<serde_json::Value>(bytes) {
        Ok(v) => v,
        // 非 JSON = 旧格式字符串原文。state 字符串恒为合法 UTF-8，
        // lossy 只兜外部损坏面，不另设告警。
        Err(_) => serde_json::Value::String(String::from_utf8_lossy(bytes).into_owned()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// JSON 文档 blob：解析回原值（对象保形）。
    #[test]
    fn json_document_blob_restores_value() {
        let v = rebuild_blob_ref_value(br#"{"a":1,"b":["x",2]}"#);
        assert_eq!(v, serde_json::json!({"a":1,"b":["x",2]}));
    }

    /// 非 JSON blob = 字符串原文原值返回（写读对称的核心分支）。
    #[test]
    fn non_json_blob_returns_raw_text() {
        let v = rebuild_blob_ref_value("审批票据正文：超过四千字节的纯文本……".as_bytes());
        assert_eq!(
            v,
            serde_json::Value::String("审批票据正文：超过四千字节的纯文本……".to_string())
        );
    }
}
