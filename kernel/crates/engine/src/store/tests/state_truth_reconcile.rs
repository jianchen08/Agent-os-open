// @feature: FP-0.2.〇 管道引擎 | @ci: rust-test
//! 启动对账（reconcile_state_truth_at_boot）测试：存量行身份键补齐 + legacy
//! 快照漂移 fail-loud（ADR 2026-12-04-state-single-truth-checkpoint-demote）。

use super::*;
use agentos_core::types::TenantContext;

/// legacy 形态直插（绕过新写面，模拟升级前旧库）：checkpoint 带 user_id /
/// context.*，表行只有 task.status（无身份键）。
fn seed_legacy_checkpoint(
    store: &SqliteStore,
    pipeline_id: &str,
    tenant_id: &str,
    state_json: &str,
) {
    store
        .conn
        .lock()
        .execute(
            "INSERT INTO pipeline_checkpoints \
             (checkpoint_id, pipeline_id, step_no, state_json, tenant_id, created_at) \
             VALUES (?1, ?2, 1, ?3, ?4, '2026-01-01T00:00:00Z')",
            rusqlite::params![
                format!("cp_{pipeline_id}_legacy"),
                pipeline_id,
                state_json,
                tenant_id
            ],
        )
        .unwrap();
}

/// 身份键补齐：表行缺身份键、checkpoint 与 pipeline_sessions 有据可依——
/// 五键全补；checkpoint 缺席的键（context.task_id）如实缺键不造值。
#[tokio::test]
async fn reconcile_backfills_identity_keys_from_sessions_and_checkpoint() {
    let store = SqliteStore::open_memory().unwrap();
    let pid = "pipe_legacy_ident";
    // 表行：仅任务域键（存量老管道形态）
    store
        .upsert_state_fields(
            pid,
            "t1",
            &json!({ "task.status": "completed", "task.goal": "g" })
                .as_object()
                .unwrap()
                .clone(),
        )
        .unwrap();
    // 会话映射：session_id 权威来源
    store
        .link_pipeline_session(pid, "thread-legacy-1", "t1")
        .await
        .unwrap();
    // legacy checkpoint：带 user_id / context.session_id / context.task_id
    seed_legacy_checkpoint(
        &store,
        pid,
        "t1",
        r#"{"user_id":"u-legacy","context.session_id":"thread-legacy-1","context.task_id":"task-9","system_message":"大值不迁移"}"#,
    );

    let report = store.reconcile_state_truth_at_boot().unwrap();
    assert_eq!(report.identity_backfilled_pipelines, 1, "报告：触达管道数");
    let row = store.load_pipeline_state(pid, "t1").unwrap();
    assert_eq!(
        row.get("session_id"),
        Some(&json!("thread-legacy-1")),
        "session_id ← pipeline_sessions"
    );
    assert_eq!(
        row.get("pipeline_id"),
        Some(&json!(pid)),
        "pipeline_id ← 自身"
    );
    assert_eq!(
        row.get("user_id"),
        Some(&json!("u-legacy")),
        "user_id ← checkpoint"
    );
    assert_eq!(
        row.get("context.task_id"),
        Some(&json!("task-9")),
        "context.task_id ← checkpoint"
    );
    assert!(
        !row.contains_key("system_message"),
        "大值执行态键不迁移（声明降级）"
    );
    // 幂等：再次对账零补齐（键已在位）
    let report2 = store.reconcile_state_truth_at_boot().unwrap();
    assert_eq!(report2.identity_backfilled_pipelines, 0, "幂等：不再补");
}

/// checkpoint-only 无行管道（过期幽灵数据）不造行；无 checkpoint 的缺键行
/// 只补 pipeline_id（会话映射缺位时 session_id 如实缺）。
#[test]
fn reconcile_skips_rowless_pipelines_and_never_invents_values() {
    let store = SqliteStore::open_memory().unwrap();
    // 幽灵：只有 checkpoint、无表行
    seed_legacy_checkpoint(
        &store,
        "pipe_ghost",
        "t1",
        r#"{"user_id":"u-ghost","session_id":"th-ghost"}"#,
    );
    // 缺键行：无 checkpoint、无会话映射
    store
        .upsert_state_field("pipe_no_src", "t1", "task.status", &json!("completed"))
        .unwrap();

    let report = store.reconcile_state_truth_at_boot().unwrap();
    // 幽灵管道不造行
    assert!(
        store
            .load_pipeline_state("pipe_ghost", "t1")
            .unwrap()
            .is_empty(),
        "checkpoint-only 无行管道不得被造出行"
    );
    // 缺源行只补 pipeline_id（唯一有据可依的身份键）
    let row = store.load_pipeline_state("pipe_no_src", "t1").unwrap();
    assert_eq!(row.get("pipeline_id"), Some(&json!("pipe_no_src")));
    assert!(!row.contains_key("session_id"), "无会话映射：如实缺键");
    assert!(!row.contains_key("user_id"), "无 checkpoint：如实缺键");
    assert_eq!(
        report.identity_keys_backfilled, 1,
        "只有 pipeline_id 一个键有据可依"
    );
}

/// legacy 漂移审计 fail-loud：checkpoint 有、表行无的键进报告（剥信封键 /
/// `_` 键 / VOLATILE_RUN_KEYS）；新格式快照（ckpt_truth_src 在场）不进审计。
#[test]
fn reconcile_reports_legacy_drift_and_skips_new_format_snapshots() {
    let store = SqliteStore::open_memory().unwrap();
    let pid = "pipe_drift";
    store
        .upsert_state_fields(
            pid,
            "t1",
            &json!({ "task.status": "completed" })
                .as_object()
                .unwrap()
                .clone(),
        )
        .unwrap();
    // legacy 快照：带三个表行缺席键（其一为信封键应豁免；`_` 键豁免）
    seed_legacy_checkpoint(
        &store,
        pid,
        "t1",
        r#"{"system_message":"SM","router.recent_tool_sigs":[],"tool_action_stats":{"bash":1},"ckpt_max_seq":3,"_private":"p"}"#,
    );

    let report = store.reconcile_state_truth_at_boot().unwrap();
    assert_eq!(
        report.legacy_drift_pipelines, 1,
        "legacy 漂移管道 fail-loud"
    );
    assert_eq!(report.drift_key_total, 3, "漂移键计数（信封/`_`键豁免）");
    assert!(
        report
            .drift_samples
            .iter()
            .any(|s| s.contains("system_message")),
        "样本含漂移键名"
    );

    // 新格式快照：ckpt_truth_src 在场 → 不进 legacy 审计（同源构造保证）。
    // 走正常写面拍更高 step 的快照（最新 = 新格式）。
    store.save_checkpoint(pid, "t1", 2).unwrap();
    let report2 = store.reconcile_state_truth_at_boot().unwrap();
    assert_eq!(
        report2.legacy_drift_pipelines, 0,
        "新格式快照不在 legacy 审计面（漂移由写面构造排除）"
    );
}

/// 身份键值域护栏：checkpoint 里的非字符串/超长值不迁移（塞行防护）。
#[test]
fn reconcile_rejects_non_scalar_or_oversized_identity_values() {
    let store = SqliteStore::open_memory().unwrap();
    let pid = "pipe_guard";
    store
        .upsert_state_field(pid, "t1", "task.status", &json!("completed"))
        .unwrap();
    seed_legacy_checkpoint(
        &store,
        pid,
        "t1",
        r#"{"user_id":12345,"context.task_id":"x"}"#,
    );

    store.reconcile_state_truth_at_boot().unwrap();
    let row = store.load_pipeline_state(pid, "t1").unwrap();
    assert!(
        !row.contains_key("user_id"),
        "非字符串身份值不迁移（fail-open 缺键优于脏值）"
    );
    assert_eq!(row.get("context.task_id"), Some(&json!("x")));
    // 租户隔离：他租户同名管道不受影响（对账按 (pipeline, tenant) 二元组走）
    let other = SqliteStore::open_memory().unwrap();
    other
        .upsert_state_fields(
            "pipe_guard",
            "t2",
            &json!({ "task.status": "completed", "session_id": "keep" })
                .as_object()
                .unwrap()
                .clone(),
        )
        .unwrap();
    let _ = other.reconcile_state_truth_at_boot().unwrap();
    assert_eq!(
        other
            .load_pipeline_state("pipe_guard", "t2")
            .unwrap()
            .get("session_id"),
        Some(&json!("keep")),
        "已有身份键不被覆盖"
    );
    let _ = TenantContext::new("t1", "th");
}

/// 游标轮转续审（KE-1 ③）：存量 > 一批时逐启动推进窗口、两批互不重复，轮完
/// 回卷复审；游标行随推进落库、随回卷删除。修复前每启动固定审键序同前
/// 200 行，尾部存量永远审不到。
#[test]
fn reconcile_audit_cursor_rotates_and_wraps_through_legacy_backlog() {
    let store = SqliteStore::open_memory().unwrap();
    let total = STATE_TRUTH_AUDIT_BATCH + 5;
    for i in 0..total {
        let pid = format!("pipe_rot_{i:03}");
        store
            .upsert_state_field(&pid, "t1", "task.status", &json!("completed"))
            .unwrap();
        seed_legacy_checkpoint(&store, &pid, "t1", r#"{"system_message":"x"}"#);
    }
    let audited_of = |r: &StateTruthReconcileReport| -> Vec<String> {
        let mut ids: Vec<String> = r
            .drift_samples
            .iter()
            .filter_map(|s| s.split("::").next().map(str::to_string))
            .collect();
        ids.sort();
        ids
    };
    let cursor_at = |store: &SqliteStore| -> Option<(String, String)> {
        store
            .conn
            .lock()
            .query_row(
                "SELECT last_pipeline_id, last_tenant_id FROM boot_audit_cursor WHERE id = 1",
                [],
                |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
            )
            .optional()
            .unwrap()
    };

    // 第一批：键序最前 200 个；其后仍有行 → 游标推进到本批末键。
    let r1 = store.reconcile_state_truth_at_boot().unwrap();
    assert_eq!(r1.legacy_scanned, STATE_TRUTH_AUDIT_BATCH, "每启动至多一批");
    let a1 = audited_of(&r1);
    assert_eq!(
        a1.len(),
        STATE_TRUTH_DRIFT_SAMPLE_MAX,
        "样本按批内顺序截上限"
    );
    assert_eq!(a1[0], "pipe_rot_000", "从头起批");
    assert_eq!(
        cursor_at(&store),
        Some(("pipe_rot_199".into(), "t1".into())),
        "游标落库 = 本批末键"
    );

    // 第二批：只审余量（游标其后续审，不重复首批）；尾部扫尽 → 回卷删游标。
    let r2 = store.reconcile_state_truth_at_boot().unwrap();
    assert_eq!(r2.legacy_scanned, 5, "游标推进：第二批只审余量");
    let a2 = audited_of(&r2);
    assert_eq!(
        a2,
        (200..205)
            .map(|i| format!("pipe_rot_{i:03}"))
            .collect::<Vec<_>>(),
        "第二批 = 键序末尾余量（修复前这 5 行永远审不到）"
    );
    assert_eq!(cursor_at(&store), None, "尾部扫尽回卷删游标");

    // 第三批：回卷后从头复审（与第一批同窗口、游标同落点，幂等复审）。
    let r3 = store.reconcile_state_truth_at_boot().unwrap();
    assert_eq!(r3.legacy_scanned, STATE_TRUTH_AUDIT_BATCH);
    assert_eq!(audited_of(&r3), a1, "回卷后复审窗口与首批一致");
    assert_eq!(
        cursor_at(&store),
        Some(("pipe_rot_199".into(), "t1".into())),
        "回卷首轮游标落点与首批一致"
    );
}
