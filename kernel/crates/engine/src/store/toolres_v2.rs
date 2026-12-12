// @feature: FP-TOOLRES-V2 tool 消息 blob 存储格式 v2 | @ci: rust-test
//! tool 消息 blob 存储格式 v2（FP-TOOLRES-V2）：content 派生去重 + 读时回填。
//!
//! role=tool 且带 `tool_result` 信封的消息，content 是信封的确定性派生物
//! （成功形态 = [`derive_content_from_data`] 纯函数；失败形态 =
//! `"Error: " + (error ?? "unknown")` 固定拼串）。v2 把可确定性重导出的
//! content 从 blob 字节中去除，以顶层形态哨兵 [`CONTENT_FLAG_KEY`] 替代；
//! 读侧按哨兵回填，无哨兵直通（v1 盘面免迁移照读）。
//!
//! **等价性的构造性保证**：哨兵只在「当前构建派生输出 == 原文逐字节相等」时
//! 写入（[`encode_slot_message`]），同一构建读侧用同一函数回填
//! （[`decode_backfill_slot_message`]）→ 输出与 v1 逐字节等价；不命中即原样
//! 直通（fail-safe，宁可少省不可错存）。
//!
//! **身份与不变量**：`message_id` 仍按编码前 v1 原文计算（哨兵键不参与任何
//! 身份计算，见 `write_slot_to_table_locked`）；硬性不变量
//! `encode(decode(x)) == x`；非 tool 消息字节与 v1 一致（本模块不触碰）。
//!
//! 形态判定与 SDK `tool_result_protocol.serialize_for_content` /
//! tool_core `messages::serialize_for_content` 同口径（YAML 分支 serde_yaml
//! BTreeMap 键序，与写入侧现状一致）；双车道语义一致性由契约夹具
//! `plugins/sdk/tests/contracts/tool_result_messages.fixture.json` 的
//! `v2_roundtrip_vectors` 锚定（cargo 与 pytest 双车道同绿）。

use serde_json::Value;

/// 形态哨兵键（顶层单键）。`_` 前缀 = 插件内部标记命名空间（`compute_message_id`
/// 规范化本就剥离 `_` 前缀键，双保险不参与身份）；提案值 `_trcf`，硬约束只有
/// 不与既有键冲突 + 不参与身份计算（design.md §6.3）。
pub(super) const CONTENT_FLAG_KEY: &str = "_trcf";

/// 形态码：键直通（content == tool_result.data.content，data.content 为字符串）。
const FLAG_KEY_PASSTHROUGH: &str = "key";
/// 形态码：失败形态（content == "Error: " + (error ?? "unknown")）。
const FLAG_ERROR_FORM: &str = "err";
/// 形态码：YAML 派生（content == derive_content_from_data(data)）。
const FLAG_YAML_DERIVED: &str = "yaml";

/// 写侧编码钩子：role=tool 且带 `tool_result` 信封 → 三形态逐字比对 →
/// 命中则返回置哨兵去 content 本体的编码态，否则原样返回（fail-safe）。
///
/// 返回值只用于 blob 序列化（内容寻址字节），**不回写 op、不参与
/// message_id 计算**——调用方必须继续用原 `msg` 算身份。
///
/// 直通分支（逐条）：
/// - 非对象 / role != "tool"；
/// - `tool_result` 信封缺失或非对象；
/// - `content` 缺失或非字符串（无可去重的字符串本体）；
/// - 消息已带 [`CONTENT_FLAG_KEY`]（非本编码器产物，不覆盖、不叠加）；
/// - 三形态逐字比对全不命中（截断注记 / 合成标记 / legacy / 未来未知写方）。
pub(super) fn encode_slot_message(msg: &Value) -> Value {
    let Some(obj) = msg.as_object() else {
        return msg.clone();
    };
    if obj.get("role").and_then(|v| v.as_str()) != Some("tool") {
        return msg.clone();
    }
    let Some(envelope) = obj.get("tool_result").and_then(|v| v.as_object()) else {
        return msg.clone();
    };
    let Some(Value::String(content)) = obj.get("content") else {
        return msg.clone();
    };
    if obj.contains_key(CONTENT_FLAG_KEY) {
        return msg.clone();
    }
    let Some(flag) = classify_content_form(content, envelope) else {
        return msg.clone();
    };
    let mut encoded = obj.clone();
    encoded.remove("content");
    encoded.insert(CONTENT_FLAG_KEY.to_string(), Value::String(flag.into()));
    Value::Object(encoded)
}

/// 三形态判定（写侧逐字比对，顺序 = FP-TOOLRES-V2：键直通 → 失败形态 →
/// YAML 派生）。任一命中即该形态（命中即构造性可回填——判定条件本身就是
/// 读侧回填公式对 content 的逐字等式）；全不命中 → None（fail-safe 直通）。
fn classify_content_form(
    content: &str,
    envelope: &serde_json::Map<String, Value>,
) -> Option<&'static str> {
    // 键直通：data.content 为字符串且逐字相等。
    if let Some(Value::String(data_content)) = envelope.get("data").and_then(|d| d.get("content")) {
        if data_content == content {
            return Some(FLAG_KEY_PASSTHROUGH);
        }
    }
    // 失败形态："Error: " + (error ?? "unknown")（兜底口径与写侧双车道一致）。
    let error_fallback = format!(
        "Error: {}",
        envelope
            .get("error")
            .and_then(|v| v.as_str())
            .unwrap_or("unknown")
    );
    if error_fallback == content {
        return Some(FLAG_ERROR_FORM);
    }
    // YAML 派生：其余形态重跑 serialize_for_content 同款纯函数。
    let derived = derive_content_from_data(envelope.get("data").unwrap_or(&Value::Null));
    if derived == content {
        return Some(FLAG_YAML_DERIVED);
    }
    None
}

/// 数据载荷 → content 文本（与 tool_core `messages::serialize_for_content` +
/// 调用点兜底 `data.to_string()` 的**总行为**逐字对齐）：
/// null → 空串；字符串 → 原文；对象含字符串 `content` 键 → 该键原文
/// （ADR 2026-11-09-tool-result-content-verbatim）；其余 → serde_yaml 序列化
/// （BTreeMap 键序，与现状写入侧一致），序列化失败回落 JSON 字符串。
pub(super) fn derive_content_from_data(data: &Value) -> String {
    if data.is_null() {
        return String::new();
    }
    if let Value::String(text) = data {
        return text.clone();
    }
    if let Some(Value::String(text)) = data.get("content") {
        return text.clone();
    }
    serde_yaml::to_string(data).unwrap_or_else(|_| data.to_string())
}

/// 读侧回填：对 blob 解析出的消息 JSON 应用 v2 解码。
///
/// - 无 [`CONTENT_FLAG_KEY`] → v1 blob，原样直通（零回填零改写）；
/// - 有哨兵且 `content` 键**同时在场** → 非本编码器产物的形态，原样直通
///   （带 content 的 blob 以 content 为真值，哨兵键视同普通未知键透传）；
/// - 有哨兵且无 content → 按形态码回填 content 并摘除哨兵（v2 → v1 形态）；
/// - 有哨兵但信封缺失 / 形态码未知 / 回填数据形态不对 → Err（损坏），
///   调用方按既有损坏通道降级（槽位读降级空对象 + warn 聚合；段成员显式报错）。
pub(super) fn decode_backfill_slot_message(msg: Value) -> Result<Value, String> {
    let Some(obj) = msg.as_object() else {
        return Ok(msg);
    };
    let Some(Value::String(flag)) = obj.get(CONTENT_FLAG_KEY) else {
        return Ok(msg); // 无哨兵 = v1 原文直通
    };
    if obj.contains_key("content") {
        return Ok(msg); // 带 content 的哨兵形态非本编码器产物：直通
    }
    let Some(envelope) = obj.get("tool_result").and_then(|v| v.as_object()) else {
        return Err("tool_result v2 哨兵回填失败: tool_result 信封缺失".to_string());
    };
    let content = match flag.as_str() {
        FLAG_KEY_PASSTHROUGH => {
            let Some(Value::String(data_content)) =
                envelope.get("data").and_then(|d| d.get("content"))
            else {
                return Err(
                    "tool_result v2 哨兵回填失败: 键直通形态 data.content 缺失或非字符串"
                        .to_string(),
                );
            };
            data_content.clone()
        }
        FLAG_ERROR_FORM => format!(
            "Error: {}",
            envelope
                .get("error")
                .and_then(|v| v.as_str())
                .unwrap_or("unknown")
        ),
        FLAG_YAML_DERIVED => derive_content_from_data(envelope.get("data").unwrap_or(&Value::Null)),
        other => {
            return Err(format!("tool_result v2 哨兵回填失败: 未知形态码 {other}"));
        }
    };
    let mut restored = obj.clone();
    restored.insert("content".to_string(), Value::String(content));
    restored.remove(CONTENT_FLAG_KEY);
    Ok(Value::Object(restored))
}
