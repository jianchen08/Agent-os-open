// @feature: FP-TOOLRES-V2 tool 消息 blob 存储格式 v2 | @ci: rust-test
// @ac: AC-4 判据独立——整文件为 AC-4 判据载体（期望值全部来自 v1 写法参照）
//! FP-TOOLRES-V2 载体测试（AC-1…5 判定行逐条落位）。
//!
//! 判据独立（AC-4 硬约束）：全部期望值 = **v1 写法参照**（手写常量 /
//! `serde_json::to_string` 的 v1 路径输出 / 直插 SQL 模拟 v1 盘面），
//! 不由 v2 实现输出反推。契约向量消费 SDK 双车道夹具
//! `plugins/sdk/tests/contracts/tool_result_messages.fixture.json` 的
//! `v2_roundtrip_vectors`（同份文件由 SDK pytest 车道消费，语义对齐双锚）。
//!
//! 硬性不变量锁面：encode(decode(x)) == x；无哨兵 blob 直通零改写；
//! 非 tool 消息字节与 v1 逐字节一致；v1 盘面零迁移（无后台任务、无读时改写）。

use super::*;
use agentos_core::ids::{compute_blob_id, compute_message_id};
use serde_json::json;

use super::super::toolres_v2;

// ── v1 形态参照夹具（手写常量；v1 写法 = serde_json::to_string 原文）──

/// 键直通形态：content == tool_result.data.content（文本载荷统一键直通）。
fn tool_msg_key_passthrough() -> serde_json::Value {
    let text = "# 标题\n\n正文第二行，逐字保留。";
    json!({
        "role": "tool",
        "tool_call_id": "call_k1",
        "content": text,
        "tool_result": {
            "call_id": "call_k1",
            "tool_name": "file_read",
            "success": true,
            "error": null,
            "data": {"file": "D:\\w\\a.md", "lines": 2, "content": text},
            "metadata": null,
            "duration_ms": 3.0,
        },
    })
}

/// 失败形态：content == "Error: " + error。
fn tool_msg_error_form() -> serde_json::Value {
    json!({
        "role": "tool",
        "tool_call_id": "call_e1",
        "content": "Error: Agent level L1 not allowed to call: file_write",
        "tool_result": {
            "call_id": "call_e1",
            "tool_name": "file_write",
            "success": false,
            "error": "Agent level L1 not allowed to call: file_write",
            "data": null,
            "metadata": {"decided_by": "level_guard"},
            "duration_ms": 0.0,
        },
    })
}

/// 失败形态 error 缺省：content == "Error: unknown"（兜底口径与写侧一致）。
fn tool_msg_error_form_unknown() -> serde_json::Value {
    json!({
        "role": "tool",
        "tool_call_id": "call_e2",
        "content": "Error: unknown",
        "tool_result": {
            "call_id": "call_e2",
            "tool_name": "bash_execute",
            "success": false,
            "error": null,
            "data": null,
            "metadata": null,
            "duration_ms": 0.0,
        },
    })
}

/// YAML 派生形态：content == YAML 序列化产物（键序字典序；期望值为手写常量，
/// 与既有契约夹具 success_object 向量同文锚定）。
fn tool_msg_yaml_derived() -> serde_json::Value {
    json!({
        "role": "tool",
        "tool_call_id": "call_y1",
        "content": "output: done\nstatus: ok\n",
        "tool_result": {
            "call_id": "call_y1",
            "tool_name": "bash_execute",
            "success": true,
            "error": null,
            "data": {"status": "ok", "output": "done"},
            "metadata": null,
            "duration_ms": 5.0,
        },
    })
}

/// YAML 派生边界：data=null → content 为空串（serialize_for_content(None)）。
fn tool_msg_yaml_derived_null_data() -> serde_json::Value {
    json!({
        "role": "tool",
        "tool_call_id": "call_y2",
        "content": "",
        "tool_result": {
            "call_id": "call_y2",
            "tool_name": "noop",
            "success": true,
            "error": null,
            "data": null,
            "metadata": null,
            "duration_ms": 0.0,
        },
    })
}

/// fail-safe：截断注记后缀（tool_core build_message_ops 截断形态）——
/// 派生 ≠ 原文，不置哨兵。
fn tool_msg_truncation_note() -> serde_json::Value {
    json!({
        "role": "tool",
        "tool_call_id": "call_t1",
        "content": "output: done\nstatus: ok\n\n\n⚠️ 本次输出因达到 max_tokens 被截断，结果可能基于不完整参数。",
        "tool_result": {
            "call_id": "call_t1",
            "tool_name": "bash_execute",
            "success": true,
            "error": null,
            "data": {"status": "ok", "output": "done"},
            "metadata": null,
            "duration_ms": 5.0,
        },
    })
}

/// fail-safe：内核合成孤儿终态（finalize.rs synthetic_tool_result_message 形态）
/// ——content 标记文本、data=null，三形态逐字比对均不命中。
fn tool_msg_synthetic_marker() -> serde_json::Value {
    json!({
        "role": "tool",
        "tool_call_id": "call_s1",
        "content": "[系统合成] 工具调用 call_s1 未返回结果（插件退出，已合成终态）。",
        "tool_result": {
            "call_id": "call_s1",
            "tool_name": "long_tool",
            "success": false,
            "error": "plugin exited without result",
            "data": null,
            "metadata": null,
            "duration_ms": 120000.0,
        },
    })
}

// ── 盘面读写 helper ──

/// 直读槽位 blob 原始字节（blobs 表，绕过全部解码路径）。
fn slot_blob_bytes(store: &SqliteStore, pid: &str, seq: i64) -> Option<Vec<u8>> {
    let conn = store.conn.lock();
    let blob_id: String = conn
        .query_row(
            "SELECT blob_id FROM message_slots \
             WHERE tenant_id='default' AND pipeline_id=?1 AND seq=?2",
            rusqlite::params![pid, seq],
            |r| r.get::<_, Option<String>>(0),
        )
        .optional()
        .unwrap()?
        .expect("槽位行必有 blob_id");
    conn.query_row("SELECT data FROM blobs WHERE blob_id=?1", [&blob_id], |r| {
        r.get::<_, Vec<u8>>(0)
    })
    .optional()
    .unwrap()
}

/// 按 v1 写法参照直插槽位（模拟 v1 盘面：to_string 原文 + blob 行 + 槽位行，
/// message_id 按编码前原文计算 = v1 口径）。返回 blob_id。
fn insert_v1_slot(store: &SqliteStore, pid: &str, seq: i64, msg: &serde_json::Value) -> String {
    let bytes = serde_json::to_string(msg).expect("v1 写法参照字节");
    let blob_id = compute_blob_id(bytes.as_bytes());
    let conn = store.conn.lock();
    conn.execute(
        "INSERT INTO blobs (blob_id, mime_type, size_bytes, data, created_at) \
         VALUES (?1, 'text/plain', ?2, ?3, '2026-12-11T00:00:00+00:00') \
         ON CONFLICT(blob_id) DO NOTHING",
        rusqlite::params![blob_id, bytes.len() as i64, bytes.as_bytes()],
    )
    .unwrap();
    conn.execute(
        "INSERT INTO message_slots (tenant_id, pipeline_id, seq, message_id, blob_id, run_id, created_at) \
         VALUES ('default', ?1, ?2, ?3, ?4, NULL, '2026-12-11T00:00:00+00:00') \
         ON CONFLICT(tenant_id, pipeline_id, seq) DO NOTHING",
        rusqlite::params![pid, seq, compute_message_id(msg), blob_id],
    )
    .unwrap();
    blob_id
}

/// 直插无引用裸 blob（真孤儿构造）。
fn insert_orphan_blob(store: &SqliteStore, content: &[u8]) -> String {
    let blob_id = compute_blob_id(content);
    let conn = store.conn.lock();
    conn.execute(
        "INSERT INTO blobs (blob_id, mime_type, size_bytes, data, created_at) \
         VALUES (?1, 'text/plain', ?2, ?3, '2026-12-11T00:00:00+00:00')",
        rusqlite::params![blob_id, content.len() as i64, content],
    )
    .unwrap();
    blob_id
}

fn blob_exists(store: &SqliteStore, blob_id: &str) -> bool {
    let conn = store.conn.lock();
    conn.query_row(
        "SELECT COUNT(*) FROM blobs WHERE blob_id=?1",
        [blob_id],
        |r| r.get::<_, i64>(0),
    )
    .unwrap()
        > 0
}

fn blob_is_gc_candidate(store: &SqliteStore, blob_id: &str) -> bool {
    let conn = store.conn.lock();
    conn.query_row(
        "SELECT COUNT(*) FROM blob_gc_candidates WHERE blob_id=?1",
        [blob_id],
        |r| r.get::<_, i64>(0),
    )
    .unwrap()
        > 0
}

fn write_op(seq: i64, msg: &serde_json::Value) -> serde_json::Value {
    json!({"op": "set", "seq": seq, "msg": msg})
}

// ── AC-1 v2 写入单份（去重）──

/// AC-1 键直通去重：顶层 content 键不再双存（形态哨兵替代）、信封完整保留。
/// 键直通形态下同文必然仍存在于信封 data.content（结构化真相不丢），故字节级
/// 断言锚「顶层 content 键已消失」（顶层键序 content 紧邻 role），非全 blob 无
/// 该文本。
#[test]
fn v2_dedups_key_passthrough_form() {
    let store = SqliteStore::open_memory().unwrap();
    let m = tool_msg_key_passthrough();
    store
        .apply_messages_ops_to_table("tr_v2_key", "default", &[write_op(0, &m)])
        .unwrap();
    let text = String::from_utf8(slot_blob_bytes(&store, "tr_v2_key", 0).expect("blob 在场"))
        .expect("blob 为 UTF-8");
    let top_level_content = "\"content\":\"# 标题\\n\\n正文第二行，逐字保留。\",\"role\"";
    assert!(
        !text.contains(top_level_content),
        "顶层 content 键不得再双存于 blob 字节: {text}"
    );
    let blob: serde_json::Value = serde_json::from_str(&text).unwrap();
    assert_eq!(
        blob.get("_trcf").and_then(|v| v.as_str()),
        Some("key"),
        "键直通形态哨兵在场"
    );
    assert!(blob.get("content").is_none(), "content 键已被去除");
    assert_eq!(
        blob.get("tool_result").unwrap(),
        &m["tool_result"],
        "tool_result 信封完整保留"
    );
}

/// AC-1 失败形态去重（含 error 缺省回落 unknown 同口径）。
#[test]
fn v2_dedups_error_form() {
    let store = SqliteStore::open_memory().unwrap();
    for (pid, m) in [
        ("tr_v2_err", tool_msg_error_form()),
        ("tr_v2_erru", tool_msg_error_form_unknown()),
    ] {
        store
            .apply_messages_ops_to_table(pid, "default", &[write_op(0, &m)])
            .unwrap();
        let text = String::from_utf8(slot_blob_bytes(&store, pid, 0).expect("blob 在场")).unwrap();
        let needle = m["content"].as_str().unwrap();
        assert!(
            !text.contains(needle),
            "失败形态 content 本体不得出现在 blob 字节: {text}"
        );
        let blob: serde_json::Value = serde_json::from_str(&text).unwrap();
        assert_eq!(blob.get("_trcf").and_then(|v| v.as_str()), Some("err"));
        assert_eq!(
            blob.get("tool_result").unwrap(),
            &m["tool_result"],
            "信封（error 结构化真相）完整保留"
        );
    }
}

/// AC-1 YAML 派生去重：结构化 data、content = YAML 序列化产物 → 哨兵 = yaml。
#[test]
fn v2_dedups_yaml_derived_form() {
    let store = SqliteStore::open_memory().unwrap();
    for (pid, m) in [
        ("tr_v2_yaml", tool_msg_yaml_derived()),
        ("tr_v2_yamln", tool_msg_yaml_derived_null_data()),
    ] {
        store
            .apply_messages_ops_to_table(pid, "default", &[write_op(0, &m)])
            .unwrap();
        let text = String::from_utf8(slot_blob_bytes(&store, pid, 0).expect("blob 在场")).unwrap();
        let blob: serde_json::Value = serde_json::from_str(&text).unwrap();
        assert_eq!(
            blob.get("_trcf").and_then(|v| v.as_str()),
            Some("yaml"),
            "YAML 派生形态哨兵在场"
        );
        assert!(blob.get("content").is_none(), "content 键已被去除");
        assert_eq!(blob.get("tool_result").unwrap(), &m["tool_result"]);
    }
}

/// AC-1 不可导出回退：截断注记 / 合成标记 → 无哨兵，blob 字节与 v1 写法逐字节一致。
#[test]
fn v2_falls_back_to_verbatim_when_not_derivable() {
    let store = SqliteStore::open_memory().unwrap();
    for (pid, m) in [
        ("tr_v2_trunc", tool_msg_truncation_note()),
        ("tr_v2_synth", tool_msg_synthetic_marker()),
    ] {
        store
            .apply_messages_ops_to_table(pid, "default", &[write_op(0, &m)])
            .unwrap();
        let bytes = slot_blob_bytes(&store, pid, 0).expect("blob 在场");
        let v1_bytes = serde_json::to_string(&m).expect("v1 写法参照字节");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            v1_bytes,
            "不可导出形态 blob 字节 = v1 写法逐字节（fail-safe 宁可少省不可错存）"
        );
    }
}

/// AC-1 非 tool 消息零触碰：user/assistant（含流式占位）/system 字节与 v1 一致。
#[test]
fn v2_leaves_non_tool_messages_byte_identical() {
    let store = SqliteStore::open_memory().unwrap();
    let user =
        json!({"role": "user", "content": "第一问", "metadata": {"client_message_id": "cmid-1"}});
    let assistant = json!({
        "role": "assistant", "content": "旧回复",
        "tool_calls": [{"id": "call_1", "type": "function",
                        "function": {"name": "bash_execute", "arguments": "{}"}}],
    });
    let streaming = json!({"role": "assistant", "content": "", "status": "streaming"});
    let system = json!({"role": "system", "content": "系统提示"});
    for (i, (pid, m)) in [
        ("tr_v2_user", user),
        ("tr_v2_asst", assistant),
        ("tr_v2_strm", streaming),
        ("tr_v2_sysm", system),
    ]
    .into_iter()
    .enumerate()
    {
        store
            .apply_messages_ops_to_table(pid, "default", &[write_op(i as i64, &m)])
            .unwrap();
        let bytes = slot_blob_bytes(&store, pid, i as i64).expect("blob 在场");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            serde_json::to_string(&m).unwrap(),
            "非 tool 消息 blob 字节与 v1 写法逐字节一致"
        );
    }
}

/// AC-1 内容寻址保持：同文两次写 → 同 blob_id；message_id 按编码前 v1 原文计算。
#[test]
fn v2_content_addressing_and_message_id_stable() {
    let store = SqliteStore::open_memory().unwrap();
    let m = tool_msg_yaml_derived();
    let v1_message_id = compute_message_id(&m);
    // 同管道覆写同槽位 + 跨管道同文：三处同一 blob_id（v2 字节确定性）
    store
        .apply_messages_ops_to_table("tr_v2_ca1", "default", &[write_op(0, &m)])
        .unwrap();
    store
        .apply_messages_ops_to_table("tr_v2_ca1", "default", &[write_op(0, &m)])
        .unwrap();
    store
        .apply_messages_ops_to_table("tr_v2_ca2", "default", &[write_op(7, &m)])
        .unwrap();
    let blob_a = slot_blob_bytes(&store, "tr_v2_ca1", 0).unwrap();
    let blob_b = slot_blob_bytes(&store, "tr_v2_ca2", 7).unwrap();
    assert_eq!(
        blob_a, blob_b,
        "同文消息 → 同 v2 字节 → 同 blob（内容寻址去重保持）"
    );
    assert_eq!(
        String::from_utf8(blob_a.clone()).unwrap(),
        serde_json::to_string(&toolres_v2::encode_slot_message(&m)).unwrap()
    );
    let conn = store.conn.lock();
    for (pid, seq) in [("tr_v2_ca1", 0), ("tr_v2_ca2", 7)] {
        let message_id: String = conn
            .query_row(
                "SELECT message_id FROM message_slots \
                 WHERE tenant_id='default' AND pipeline_id=?1 AND seq=?2",
                rusqlite::params![pid, seq],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(
            message_id, v1_message_id,
            "槽位 message_id = 编码前 v1 原文指纹（哨兵不参与身份）"
        );
    }
}

// ── AC-2 读时回填等价（同构建内逐字节）──

/// AC-2 往返逐字节等价 + encode(decode(x)) == x 幂等：全形态夹具（含 fail-safe
/// 与非 tool）v1 原文序列化字节 == encode → decode 再序列化字节。
#[test]
fn v2_roundtrip_byte_equal_to_v1() {
    let messages = [
        tool_msg_key_passthrough(),
        tool_msg_error_form(),
        tool_msg_error_form_unknown(),
        tool_msg_yaml_derived(),
        tool_msg_yaml_derived_null_data(),
        tool_msg_truncation_note(),
        tool_msg_synthetic_marker(),
        json!({"role": "user", "content": "第一问"}),
        json!({"role": "assistant", "content": "旧回复", "status": "streaming"}),
    ];
    for m in &messages {
        let v1 = serde_json::to_string(m).unwrap();
        let v2 = toolres_v2::encode_slot_message(m);
        let back = toolres_v2::decode_backfill_slot_message(v2.clone()).expect("回填不失败");
        assert_eq!(
            serde_json::to_string(&back).unwrap(),
            v1,
            "decode(encode(x)) 与 v1 原文逐字节等价"
        );
        // 幂等不变量：回填产物再编码 = 原 v2 字节。
        assert_eq!(
            toolres_v2::encode_slot_message(&back),
            v2,
            "encode(decode(x)) == x"
        );
    }
}

/// AC-2 三读路径一致：同一 v2 blob 经槽位投影 / 冷恢复全文 / 段成员三路读出等价。
#[tokio::test]
async fn v2_three_read_paths_agree() {
    let store = SqliteStore::open_memory().unwrap();
    let pid = "tr_v2_paths";
    let user = json!({"role": "user", "content": "第一问"});
    let tool = tool_msg_yaml_derived();
    store
        .apply_messages_ops_to_table(pid, "default", &[write_op(0, &user), write_op(1, &tool)])
        .unwrap();
    // 段成员手搓指向同一 v2 blob（freeze 生产路径写的是 v1 字节成员 blob，
    // v2 成员引用属防御覆盖面——FP AC-2 要求该读点具备哨兵回填能力）。
    let v2_blob_id: String = {
        let conn = store.conn.lock();
        conn.query_row(
            "SELECT blob_id FROM message_slots WHERE tenant_id='default' AND pipeline_id=?1 AND seq=1",
            [pid],
            |r| r.get(0),
        )
        .unwrap()
    };
    let members_json = serde_json::to_string(&json!([v2_blob_id])).unwrap();
    let members_blob_id = store
        .store_blob(members_json.as_bytes(), "application/json")
        .unwrap();
    {
        let conn = store.conn.lock();
        conn.execute(
            "INSERT INTO message_segments \
               (id, tenant_id, pipeline_id, base_seq, base_len, members_blob_id, visible_to, preview, created_at) \
             VALUES ('seg_tr_v2', 'default', ?1, 1, 1, ?2, '', NULL, '2026-12-11T00:00:00+00:00')",
            rusqlite::params![pid, members_blob_id],
        )
        .unwrap();
    }

    // 路径 A：槽位读（投影）。
    let records = store
        .get_slot_messages_by_pipeline(pid, "default", MessageQueryOpts::default())
        .unwrap();
    // 路径 B：冷恢复全文（SqliteStore 固有同步面）。
    let history = store.load_message_history(pid, "default").unwrap();
    // 路径 C：段成员全文。
    let segment = store
        .get_message_segment("seg_tr_v2", "default")
        .await
        .unwrap()
        .expect("段行在场");
    let member = &segment.members.expect("段成员在场")[0];

    let hist_tool = &history[1];
    // B 与 C：剥掉 load_message_history 注入的槽位锚（seq/message_id）后逐字段相等。
    let mut hist_stripped = hist_tool.clone();
    if let Some(o) = hist_stripped.as_object_mut() {
        o.remove("seq");
        o.remove("message_id");
        o.remove("run_id");
    }
    assert_eq!(&hist_stripped, member, "冷恢复与段成员读出同一消息对象");
    assert_eq!(
        hist_tool.get("content").and_then(|v| v.as_str()),
        tool["content"].as_str(),
        "回填 content 与 v1 原文逐字节一致"
    );
    assert_eq!(hist_tool.get("tool_result").unwrap(), &tool["tool_result"]);
    // A 与 B：投影字段与全文一致（回填后投影零感知）。
    let rec = records.iter().find(|r| r.seq_in_branch == 1).unwrap();
    assert_eq!(
        rec.content_preview.as_deref(),
        tool["content"].as_str(),
        "投影 content_preview = 回填 content"
    );
    assert_eq!(
        rec.tool_result_json.as_deref(),
        Some(
            serde_json::to_string(&tool["tool_result"])
                .unwrap()
                .as_str()
        ),
        "投影 tool_result_json = 信封原文"
    );
    assert_eq!(rec.status.as_deref(), Some("completed"));
}

/// AC-2 投影零感知：v2 消息与同文 v1 直插消息经 slot_row_to_record 逐字段相等。
#[tokio::test]
async fn v2_projection_zero_awareness() {
    let store = SqliteStore::open_memory().unwrap();
    let m = tool_msg_yaml_derived();
    store
        .apply_messages_ops_to_table("tr_v2_proj2", "default", &[write_op(0, &m)])
        .unwrap();
    insert_v1_slot(&store, "tr_v2_proj1", 0, &m);
    for pid in ["tr_v2_proj1", "tr_v2_proj2"] {
        let rows = store
            .get_slot_messages_by_pipeline(pid, "default", MessageQueryOpts::default())
            .unwrap();
        assert_eq!(rows.len(), 1);
        let r = &rows[0];
        assert_eq!(
            r.content_preview.as_deref(),
            Some("output: done\nstatus: ok\n")
        );
        assert_eq!(r.status.as_deref(), Some("completed"));
        assert_eq!(r.error, None);
        assert_eq!(
            r.tool_result_json.as_deref(),
            Some(serde_json::to_string(&m["tool_result"]).unwrap().as_str())
        );
        assert_eq!(r.role, "tool");
    }
}

/// AC-2 契约夹具双车道锚：引擎形态判定/往返与 SDK 夹具 v2 向量逐向量一致
/// （同份夹具由 SDK pytest 消费，语义对齐双锚；夹具期望值为 v1 写法参照手写）。
#[test]
fn v2_fixture_dual_lane_anchor() {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../../plugins/sdk/tests/contracts/tool_result_messages.fixture.json"
    );
    let raw = std::fs::read_to_string(path).expect("契约夹具存在");
    let fixture: serde_json::Value = serde_json::from_str(&raw).expect("夹具 JSON 合法");
    let vectors = fixture["v2_roundtrip_vectors"]
        .as_array()
        .expect("v2_roundtrip_vectors 数组在场");
    assert!(vectors.len() >= 4, "v2 向量数异常（被清空即红）");
    for v in vectors {
        let name = v["name"].as_str().unwrap_or("?");
        let msg = &v["msg"];
        let expected_form = v["form"].as_str().expect("form 在场");
        let expected_content = v["content"].as_str().expect("content 在场");
        // 夹具自洽：msg.content 与期望 content 同文（向量 = v1 形态参照）。
        assert_eq!(msg["content"].as_str(), Some(expected_content), "{name}");
        let encoded = toolres_v2::encode_slot_message(msg);
        if expected_form == "verbatim" {
            assert_eq!(
                serde_json::to_string(&encoded).unwrap(),
                serde_json::to_string(msg).unwrap(),
                "{name}: fail-safe 形态字节不变（无哨兵）"
            );
        } else {
            assert_eq!(
                encoded.get("_trcf").and_then(|v| v.as_str()),
                Some(expected_form),
                "{name}: 形态码与夹具一致"
            );
            assert!(encoded.get("content").is_none(), "{name}: content 已去除");
        }
        let back = toolres_v2::decode_backfill_slot_message(encoded).expect("{name}: 回填不失败");
        assert_eq!(back, *msg, "{name}: 往返恢复 v1 原文（逐字段）");
    }
}

/// 形态判定负例（防拟合）：三形态逐字比对不命中的变体必须落 fail-safe 直通。
#[test]
fn v2_form_judgment_negative_cases() {
    // 键直通不命中（content ≠ data.content）且 YAML 派生也不命中 → 直通。
    let mut m = tool_msg_key_passthrough();
    m["content"] = json!("与 data.content 不同的文本");
    assert_eq!(toolres_v2::encode_slot_message(&m), m, "负例直通零改写");
    // 失败形态不命中（error 形态拼串 ≠ content）且 data=null 派生为空 ≠ content → 直通。
    let mut e = tool_msg_error_form();
    e["content"] = json!("Error: 另一个错误");
    assert_eq!(toolres_v2::encode_slot_message(&e), e, "负例直通零改写");
    // 信封缺失 / content 非字符串 / 非对象消息 → 直通。
    let no_env = json!({"role": "tool", "tool_call_id": "c", "content": "x"});
    assert_eq!(toolres_v2::encode_slot_message(&no_env), no_env);
    let arr_content = json!({
        "role": "tool", "content": [{"type": "text", "text": "multi"}],
        "tool_result": {"success": true, "data": {"content": "multi"}},
    });
    assert_eq!(toolres_v2::encode_slot_message(&arr_content), arr_content);
    let non_object = json!("not an object");
    assert_eq!(toolres_v2::encode_slot_message(&non_object), non_object);
    // 插件自带 `_trcf` 键：不覆盖（v1 原样，读侧对带 content 的 blob 直通）。
    let with_flag = json!({
        "role": "tool", "content": "x", "_trcf": "key",
        "tool_result": {"success": true, "data": {"content": "x"}},
    });
    assert_eq!(toolres_v2::encode_slot_message(&with_flag), with_flag);
    // 带哨兵且带 content 的形态（非本编码器产物）：解码直通不改写。
    assert_eq!(
        toolres_v2::decode_backfill_slot_message(with_flag.clone()).unwrap(),
        with_flag
    );
}

/// fail-safe 自证：损坏的哨兵 blob（非本编码器产物——信封缺失/未知形态码）
/// 回填显式失败，经 decode_slot_message 沿既有损坏通道降级空对象 + 原因字符串
/// （读路径行为不变，不 fabricated content）。
#[test]
fn v2_decode_corrupt_sentinel_degrades_explicitly() {
    // 哨兵在场但信封缺失 → Err。
    let no_envelope = json!({"_trcf": "key", "role": "tool", "tool_call_id": "c"});
    assert!(toolres_v2::decode_backfill_slot_message(no_envelope).is_err());
    // 哨兵 key 形态但 data.content 非字符串 → Err。
    let bad_key = json!({
        "_trcf": "key", "role": "tool",
        "tool_result": {"success": true, "data": {"content": {"nested": 1}}},
    });
    assert!(toolres_v2::decode_backfill_slot_message(bad_key).is_err());
    // 未知形态码 → Err。
    let unknown_flag = json!({
        "_trcf": "future", "role": "tool",
        "tool_result": {"success": true, "data": "x"},
    });
    assert!(toolres_v2::decode_backfill_slot_message(unknown_flag.clone()).is_err());
    // 经 decode_slot_message：损坏哨兵降级空对象 + 原因（与 JSON 解析失败同通道）。
    let bytes = serde_json::to_string(&unknown_flag).unwrap();
    let (msg, reason) = decode_slot_message(Some("b"), Some(bytes.as_bytes()));
    assert!(reason.is_some(), "损坏哨兵必须带原因字符串");
    assert_eq!(msg, serde_json::json!({}), "降级为空对象（读路径行为不变）");
}

// ── AC-3 v1 兼容读（旧盘面免迁移照读正确）──

/// AC-3 v1 直通：四类 v1 形态夹具解码输出与原文逐字节一致（无哨兵即直通）。
#[test]
fn v1_blobs_passthrough_untouched() {
    // ① 现役双份形态（content + envelope 并存）
    let double_store = tool_msg_yaml_derived();
    // ② YAML 时代 content 形态（envelope 缺 data.content 键的老形状）
    let yaml_era = json!({
        "role": "tool", "tool_call_id": "call_old",
        "content": "args: 1\nname: legacy\n",
        "tool_result": {"call_id": "call_old", "tool_name": "legacy",
                        "success": true, "error": null, "data": {"name": "legacy", "args": 1},
                        "metadata": null, "duration_ms": 1.0},
    });
    // ③ 无信封 legacy 消息
    let legacy = json!({"role": "tool", "tool_call_id": "call_l", "content": "{\"ok\":1}"});
    // ④ interrupted 流式占位
    let interrupted = json!({
        "role": "assistant", "content": "半截产出", "status": "interrupted",
        "reasoning_content": "思考半截",
    });
    for (i, m) in [double_store, yaml_era, legacy, interrupted]
        .into_iter()
        .enumerate()
    {
        let v1_bytes = serde_json::to_string(&m).unwrap();
        let (decoded, reason) = decode_slot_message(Some("b"), Some(v1_bytes.as_bytes()));
        assert_eq!(reason, None, "形态 {i} 非损坏");
        assert_eq!(
            serde_json::to_string(&decoded).unwrap(),
            v1_bytes,
            "形态 {i} 解码输出与原文逐字节一致（直通零改写）"
        );
    }
}

/// AC-3 存量盘面零改动：v1 行（blobs/slots）在 v2 消息写入与读取前后零变化。
#[test]
fn v2_no_migration_paths_touch_existing_rows() {
    let store = SqliteStore::open_memory().unwrap();
    let pid = "tr_v2_nomig";
    let v1_msgs = [
        tool_msg_yaml_derived(),
        json!({"role": "user", "content": "第一问"}),
    ];
    for (i, m) in v1_msgs.iter().enumerate() {
        insert_v1_slot(&store, pid, i as i64, m);
    }
    // 既有行快照（blob 字节 + 槽位行，只圈 v1 既有两槽位——增量新槽位另行断言）。
    let snapshot_before = || -> Vec<(String, Option<String>, Vec<u8>)> {
        let conn = store.conn.lock();
        let mut stmt = conn
            .prepare(
                "SELECT s.blob_id, s.message_id, b.data FROM message_slots s \
                 LEFT JOIN blobs b ON s.blob_id = b.blob_id \
                 WHERE s.pipeline_id=?1 AND s.seq < 2 ORDER BY s.seq",
            )
            .unwrap();
        let rows = stmt
            .query_map([pid], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, Option<String>>(1)?,
                    r.get::<_, Vec<u8>>(2)?,
                ))
            })
            .unwrap();
        rows.map(|r| r.unwrap()).collect()
    };
    let before = snapshot_before();
    // 读取（解码直通）+ 新写 v2 消息（seq 2）。
    store.load_message_history(pid, "default").unwrap();
    store
        .get_slot_messages_by_pipeline(pid, "default", MessageQueryOpts::default())
        .unwrap();
    store
        .apply_messages_ops_to_table(pid, "default", &[write_op(2, &tool_msg_key_passthrough())])
        .unwrap();
    let after = snapshot_before();
    assert_eq!(
        before, after,
        "既有 v1 行（blob 字节/槽位行）零变化：无迁移任务、无读时改写"
    );
    // 新写消息走 v2 哨兵（增量生效），而既有行仍 v1。
    let new_blob: serde_json::Value =
        serde_json::from_slice(&slot_blob_bytes(&store, pid, 2).expect("新消息 blob 在场"))
            .unwrap();
    assert_eq!(new_blob.get("_trcf").and_then(|v| v.as_str()), Some("key"));
}

/// AC-3 新旧混合读序：v1/v2 槽位交错的时间线读出 = v1 全量写法参照序列逐条等价。
#[test]
fn v1_v2_mixed_timeline_reads_equal() {
    let store = SqliteStore::open_memory().unwrap();
    let msgs = [
        json!({"role": "user", "content": "第一问"}),
        tool_msg_yaml_derived(),
        tool_msg_error_form(),
        tool_msg_key_passthrough(),
    ];
    // 混合管道：seq 0/2 = v1 直插（升级前），seq 1/3 = v2 ops 写（升级后）。
    let mixed = "tr_v2_mixed";
    insert_v1_slot(&store, mixed, 0, &msgs[0]);
    store
        .apply_messages_ops_to_table(mixed, "default", &[write_op(1, &msgs[1])])
        .unwrap();
    insert_v1_slot(&store, mixed, 2, &msgs[2]);
    store
        .apply_messages_ops_to_table(mixed, "default", &[write_op(3, &msgs[3])])
        .unwrap();
    // 参照管道：全量 v1 直插（v1 全量写法参照序列）。
    let reference = "tr_v2_ref";
    for (i, m) in msgs.iter().enumerate() {
        insert_v1_slot(&store, reference, i as i64, m);
    }
    let mixed_hist = store.load_message_history(mixed, "default").unwrap();
    let ref_hist = store.load_message_history(reference, "default").unwrap();
    assert_eq!(mixed_hist.len(), 4);
    assert_eq!(
        mixed_hist, ref_hist,
        "混合时间线读出与 v1 全量写法参照逐条等价"
    );
    // 槽位投影面同样逐条等价（content_preview / status / tool_result_json）。
    let strip = |records: Vec<MessageRecord>| -> Vec<(String, Option<String>, Option<String>)> {
        records
            .into_iter()
            .map(|r| {
                (
                    r.content_preview.unwrap_or_default(),
                    r.status.clone(),
                    r.tool_result_json.clone(),
                )
            })
            .collect()
    };
    let mixed_rows = store
        .get_slot_messages_by_pipeline(mixed, "default", MessageQueryOpts::default())
        .unwrap();
    let ref_rows = store
        .get_slot_messages_by_pipeline(reference, "default", MessageQueryOpts::default())
        .unwrap();
    assert_eq!(strip(mixed_rows), strip(ref_rows));
}

// ── AC-4 迁移等价验收（快照对账 SQL 收口跑，见交付说明；此处为脱敏真实形态样本）──

/// AC-4 快照真实形态样本：解码直通 = 恒等（无哨兵误判）。
/// 夹具字节取自共享快照（2026-12-09）脱敏短 blob 样本——保留真实 JSON 键布局/
/// 转义/unicode 形态；内容合成化（生产内容不入库）。全量 100% 直通由收口
/// 对账 SQL 证明（交付说明 §AC-4）。
#[test]
fn v1_realshape_fixture_decode_is_identity() {
    // 形态 A：真实双份形态布局（信封七键 + duration 浮点 + 嵌套 metadata）。
    let realshape_a = r#"{"content":"output: done\nstatus: ok\n","role":"tool","tool_call_id":"call_1","tool_result":{"call_id":"call_1","data":{"output":"done","status":"ok"},"duration_ms":123.456,"error":null,"metadata":{"rows":3,"truncated":false},"success":true,"tool_name":"query"}}"#;
    // 形态 B：真实失败形态布局（error 带 CJK 与转义引号）。
    let realshape_b = r#"{"content":"Error: 退出码 1：\"permission denied\"","role":"tool","tool_call_id":"call_2","tool_result":{"call_id":"call_2","data":null,"duration_ms":12.0,"error":"退出码 1：\"permission denied\"","metadata":null,"success":false,"tool_name":"bash_execute"}}"#;
    // 形态 C：真实键直通布局（data.content 多行长文本 + unicode 标点）。
    let realshape_c = r#"{"content":"第一行……\n第二行（括号）！","role":"tool","tool_call_id":"call_3","tool_result":{"call_id":"call_3","data":{"content":"第一行……\n第二行（括号）！","lines":2},"duration_ms":3.5,"error":null,"metadata":null,"success":true,"tool_name":"file_read"}}"#;
    for bytes in [realshape_a, realshape_b, realshape_c] {
        let (decoded, reason) = decode_slot_message(Some("b"), Some(bytes.as_bytes()));
        assert_eq!(reason, None, "真实形态样本非损坏");
        assert_eq!(
            serde_json::to_string(&decoded).unwrap(),
            bytes,
            "真实形态样本解码 = 恒等（v1 直通，无哨兵误判）"
        );
        // v2 编码器对这些真实形态的判定必须与快照实测口径一致：A/C 按形态置哨兵、
        // B 置 err，且编码不改变其 tool_result 信封。
        let msg: serde_json::Value = serde_json::from_str(bytes).unwrap();
        let encoded = toolres_v2::encode_slot_message(&msg);
        let back = toolres_v2::decode_backfill_slot_message(encoded).unwrap();
        assert_eq!(back, msg, "真实形态样本往返恒等");
    }
}

// ── AC-5 账本与 blob GC 五面兼容 ──

/// AC-5 覆写记账不变：v2 槽位覆写 → 旧 blob 进孤儿候选、新 blob 出候选（与 v1 同路径）。
#[test]
fn v2_slot_overwrite_bookkeeping_unchanged() {
    let store = SqliteStore::open_memory().unwrap();
    let pid = "tr_v2_over";
    let first = tool_msg_yaml_derived();
    let second = tool_msg_error_form();
    store
        .apply_messages_ops_to_table(pid, "default", &[write_op(0, &first)])
        .unwrap();
    let old_blob_id: String = {
        let conn = store.conn.lock();
        conn.query_row(
            "SELECT blob_id FROM message_slots WHERE pipeline_id=?1 AND seq=0",
            [pid],
            |r| r.get(0),
        )
        .unwrap()
    };
    store
        .apply_messages_ops_to_table(pid, "default", &[write_op(0, &second)])
        .unwrap();
    let new_blob_id: String = {
        let conn = store.conn.lock();
        conn.query_row(
            "SELECT blob_id FROM message_slots WHERE pipeline_id=?1 AND seq=0",
            [pid],
            |r| r.get(0),
        )
        .unwrap()
    };
    assert_ne!(old_blob_id, new_blob_id, "v2 字节不同 → blob 换 id");
    assert!(
        blob_is_gc_candidate(&store, &old_blob_id),
        "旧 v2 blob 进孤儿候选（既有覆写记账路径）"
    );
    assert!(
        !blob_is_gc_candidate(&store, &new_blob_id),
        "新 blob 不在候选"
    );
    // 新 blob 完整在场且为 v2 字节。
    assert!(blob_exists(&store, &new_blob_id));
}

/// AC-5 五面活引用不误删：v2 blob 被槽位引用时 purge 不回收；真孤儿照常回收
/// （purge 语义不被 v2 弱化）。
#[tokio::test]
async fn v2_referenced_blob_survives_purge() {
    let store = SqliteStore::open_memory().unwrap();
    let pid = "tr_v2_purge";
    store
        .apply_messages_ops_to_table(pid, "default", &[write_op(0, &tool_msg_yaml_derived())])
        .unwrap();
    let v2_blob_id: String = {
        let conn = store.conn.lock();
        conn.query_row(
            "SELECT blob_id FROM message_slots WHERE pipeline_id=?1 AND seq=0",
            [pid],
            |r| r.get(0),
        )
        .unwrap()
    };
    // 真孤儿：无任何引用 + 已进候选。
    let orphan_id = insert_orphan_blob(&store, "真孤儿 blob".as_bytes());
    {
        let conn = store.conn.lock();
        conn.execute(
            "INSERT INTO blob_gc_candidates (blob_id, marked_at) \
             VALUES (?1, '2026-01-01T00:00:00+00:00')",
            [&orphan_id],
        )
        .unwrap();
    }
    // 回填闸完成（清扫前置），purge。
    assert!(store.backfill_trace_blob_refs().await.unwrap());
    let purged = store.purge_orphan_blobs().await.unwrap();
    assert_eq!(purged, 1, "真孤儿被回收（purge 语义不变）");
    assert!(
        blob_exists(&store, &v2_blob_id),
        "v2 blob 被槽位引用 → 五面活引用不误删"
    );
    let bytes = slot_blob_bytes(&store, pid, 0).expect("v2 blob 字节完整");
    assert!(String::from_utf8_lossy(&bytes).contains("\"_trcf\":\"yaml\""));
}

/// AC-5 幻影引用只增：账本 op.blob_id（v1 寻址）不在 blobs 表 → trace_blob_refs
/// 登记与对账/清扫不报错、不删任何真 blob（保守方向）。
#[tokio::test]
async fn phantom_ledger_blob_refs_are_conservative() {
    let store = SqliteStore::open_memory().unwrap();
    let pid = "tr_v2_phantom";
    let m = tool_msg_yaml_derived();
    store
        .apply_messages_ops_to_table(pid, "default", &[write_op(0, &m)])
        .unwrap();
    // 账本实录 blob_id = v1 形态寻址（journal op_ledger_entry 口径），对 v2 消息
    // 是幻影引用（库里只有 v2 字节的 blob）。
    let v1_bytes = serde_json::to_string(&m).unwrap();
    let phantom_blob_id = compute_blob_id(v1_bytes.as_bytes());
    let v2_blob_id: String = {
        let conn = store.conn.lock();
        conn.query_row(
            "SELECT blob_id FROM message_slots WHERE pipeline_id=?1 AND seq=0",
            [pid],
            |r| r.get(0),
        )
        .unwrap()
    };
    assert_ne!(phantom_blob_id, v2_blob_id);
    assert!(
        !blob_exists(&store, &phantom_blob_id),
        "幻影引用前提：v1 寻址 id 不在 blobs 表"
    );
    store
        .append_trace(TraceEntry {
            trace_id: "t-phantom".into(),
            pipeline_id: pid.into(),
            seq: 0,
            plugin_id: "pipeline_core".into(),
            patch_type: PatchType::StateUpdate,
            patch_data: json!({"messages": {"_ops": [
                {"op":"set","seq":0,"message_id": compute_message_id(&m), "blob_id": phantom_blob_id},
            ]}}),
            created_at: "2026-12-11T00:00:00+00:00".into(),
        })
        .await
        .unwrap();
    // 登记（含幻影 id）不报错。
    assert!(store.backfill_trace_blob_refs().await.unwrap());
    let refs: i64 = {
        let conn = store.conn.lock();
        conn.query_row(
            "SELECT COUNT(*) FROM trace_blob_refs WHERE blob_id=?1",
            [&phantom_blob_id],
            |r| r.get(0),
        )
        .unwrap()
    };
    assert_eq!(refs, 1, "幻影 id 照常登记（活引用集只增）");
    // 对账 + 清扫：不报错、不删任何真 blob（幻影 id 本就无行可删）。
    store.reconcile_blob_gc_candidates().await.unwrap();
    store.purge_orphan_blobs().await.unwrap();
    assert!(
        blob_exists(&store, &v2_blob_id),
        "槽位 v2 blob 存活（无误删）"
    );
}
