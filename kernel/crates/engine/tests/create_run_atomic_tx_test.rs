// @feature: FP-0.2.〇 存储账本 | @vision: V3 可嵌入 | @ci: rust-test
//! record_run_start 运行簿记回归（ADR 2026-09-18：runs/branches 退役，state 唯一真值；
//! ADR 2026-11-02-state-key-governance：run_config_hash 纯冗余退役）。
//!
//! 旧 create_run 的 runs/branches 双写已退役；运行开始簿记 = 单事务批量 upsert
//! pipeline_state 运行键（run_id / run_status='running' / run_started_at /
//! run_stop_reason=未署名空串）+ 同事务清上一轮逐 run 簿记——任一步失败整批
//! 回滚（upsert_state_fields 事务形态）。run_config_hash 零决策读点，已停写；
//! 投影处恒空串（RunRecord 外形兼容）。
//!
//! 行为断言（公开 API，真实依赖不 mock）：
//! - record_run_start 成功 → 运行键各恰好一行（标量编码 str 原文），
//!   run_config_hash 不落库；
//! - get_run 按 run_id 反查所属管道合成投影（status/created_at/config_hash=
//!   恒空串/pipeline_id；current_branch/current_seq 为退役后的恒定兼容值）；
//! - 同管道重复 record_run_start 覆盖为最新运行（每管道至多一条当前运行投影）；
//! - 新 run 起步不继承上一轮终点/署名/挂起归因，清键与运行键同事务，
//!   清键面只及本管道本轮运行键。

use agentos_core::traits::StorageBackend;
use agentos_core::types::RunStatus;
use agentos_engine::SqliteStore;

fn count(store: &SqliteStore, sql: &str) -> i64 {
    store
        .with_conn(|c| -> Result<i64, rusqlite::Error> { c.query_row(sql, [], |r| r.get(0)) })
        .expect("计数查询应成功")
}

/// 读表行标量原文（键行缺席 = None）。
fn state_scalar(
    store: &SqliteStore,
    pipeline_id: &str,
    tenant_id: &str,
    key: &str,
) -> Option<String> {
    use rusqlite::OptionalExtension;
    store
        .with_conn(|c| {
            c.query_row(
                "SELECT value FROM pipeline_state \
                 WHERE pipeline_id = ?1 AND tenant_id = ?2 AND field_key = ?3",
                rusqlite::params![pipeline_id, tenant_id, key],
                |r| r.get(0),
            )
            .optional()
        })
        .unwrap()
}

#[test]
fn record_run_start_writes_run_keys_atomically() {
    let store = SqliteStore::open_memory().unwrap();
    store
        .record_run_start(
            "pipe-ok",
            "tenant-1",
            "run-ok",
            "hash-1",
            "2026-10-15T00:00:00+00:00",
        )
        .unwrap();

    // 运行键各恰好一行，值按标量 str 原文落库（run_stop_reason = 未署名空串）
    for (key, expected) in [
        ("run_id", "run-ok"),
        ("run_status", "running"),
        ("run_stop_reason", ""),
    ] {
        let value: String = store
            .with_conn(|c| {
                c.query_row(
                    "SELECT value FROM pipeline_state \
                     WHERE pipeline_id = 'pipe-ok' AND tenant_id = 'tenant-1' AND field_key = ?1",
                    [key],
                    |r| r.get(0),
                )
            })
            .unwrap_or_else(|e| panic!("运行键 {key} 必须落库: {e}"));
        assert_eq!(value, expected, "运行键 {key} 的标量值必须为原文");
        assert_eq!(
            count(
                &store,
                &format!(
                    "SELECT COUNT(*) FROM pipeline_state \
                     WHERE pipeline_id = 'pipe-ok' AND tenant_id = 'tenant-1' AND field_key = '{key}'"
                )
            ),
            1,
            "运行键 {key} 必须恰好一行"
        );
    }
    assert_eq!(
        count(
            &store,
            "SELECT COUNT(*) FROM pipeline_state \
             WHERE pipeline_id = 'pipe-ok' AND tenant_id = 'tenant-1' AND field_key = 'run_started_at'"
        ),
        1,
        "run_started_at 必须随簿记同批落库"
    );
    assert_eq!(
        count(
            &store,
            "SELECT COUNT(*) FROM pipeline_state \
             WHERE pipeline_id = 'pipe-ok' AND tenant_id = 'tenant-1' AND field_key = 'run_config_hash'"
        ),
        0,
        "run_config_hash 已退役（ADR 2026-11-02-state-key-governance），不得落库"
    );
}

#[tokio::test]
async fn get_run_projects_run_bookkeeping_by_reverse_lookup() {
    let store = SqliteStore::open_memory().unwrap();
    store
        .record_run_start(
            "pipe-a",
            "tenant-a",
            "run-a",
            "hash-a",
            "2026-10-15T00:00:01+00:00",
        )
        .unwrap();

    // get_run 按 task_local 租户反查：必须在租户 a 的作用域内读
    let run = agentos_tenant::scope(
        agentos_core::types::TenantContext::new("tenant-a", "s"),
        StorageBackend::get_run(&store, "run-a"),
    )
    .await
    .unwrap();
    assert_eq!(run.run_id, "run-a");
    assert_eq!(
        run.config_hash, "",
        "run_config_hash 已退役，投影恒空串（RunRecord 外形兼容）"
    );
    assert_eq!(run.tenant_id, "tenant-a");
    assert!(
        matches!(run.status, RunStatus::Running),
        "簿记初始态 running"
    );
    assert_eq!(
        run.pipeline_id.as_deref(),
        Some("pipe-a"),
        "投影必须携带反查所得的所属管道"
    );
    assert!(
        !run.created_at.is_empty(),
        "created_at = state.run_started_at"
    );
    assert!(run.ended_at.is_none(), "未结束的运行无 ended_at");
    assert_eq!(run.current_branch, "main", "导航指针退役后的恒定兼容值");
    assert_eq!(run.current_seq, 0, "导航指针退役后的恒定兼容值");

    // 租户隔离：其他租户按同一 run_id 反查不得命中
    let hits = store
        .with_conn(|c| {
            c.query_row(
                "SELECT COUNT(*) FROM pipeline_state \
                 WHERE field_key = 'run_id' AND value = 'run-a' AND tenant_id = 'tenant-b'",
                [],
                |r| r.get::<_, i64>(0),
            )
        })
        .unwrap();
    assert_eq!(hits, 0, "run 簿记必须按租户隔离落库");
}

#[tokio::test]
async fn record_run_start_overwrites_to_latest_run_per_pipeline() {
    let store = SqliteStore::open_memory().unwrap();
    store
        .record_run_start(
            "pipe-x",
            "default",
            "run-old",
            "hash-old",
            "2026-10-15T00:00:02+00:00",
        )
        .unwrap();
    store
        .record_run_start(
            "pipe-x",
            "default",
            "run-new",
            "hash-new",
            "2026-10-15T00:00:03+00:00",
        )
        .unwrap();

    // 每管道至多一条当前运行投影：旧 run_id 被覆盖，反查只命中新 run
    assert!(
        StorageBackend::get_run(&store, "run-old").await.is_err(),
        "被覆盖的旧 run_id 反查必须 NotFound"
    );
    let runs = StorageBackend::list_runs_by_pipeline(&store, "pipe-x", "default")
        .await
        .unwrap();
    assert_eq!(runs.len(), 1, "每管道至多一条当前运行投影");
    assert_eq!(runs[0].run_id, "run-new");
    assert_eq!(runs[0].config_hash, "", "退役键投影恒空串");
}

/// 新 run 起步清上一轮结束簿记（装机 2026-11-25 实证：崩溃清扫后的续跑轮行
/// 同时带新一轮 run_started_at 与上一轮 run_ended_at / run_stop_reason）。
/// 链路：终态行（failed + run_stop_reason=crash_swept + run_ended_at 在位，
/// 由真实崩溃清扫写出）→ record_run_start → 运行投影与列表读出 running、
/// ended_at 为空、stop_reason 为空。
#[tokio::test]
async fn record_run_start_clears_previous_run_terminal_bookkeeping() {
    let store = SqliteStore::open_memory().unwrap();
    store
        .record_run_start(
            "pipe-relaunch",
            "default",
            "run-old",
            "h",
            "2026-11-25T00:55:00+00:00",
        )
        .unwrap();
    // 上一轮在飞时内核死亡：启动清扫标 failed + 补终点 + 崩溃署名
    assert_eq!(
        store.reap_orphan_runs().unwrap(),
        vec!["pipe-relaunch".to_string()]
    );
    let swept = state_scalar(&store, "pipe-relaunch", "default", "run_ended_at")
        .expect("崩溃清扫应补 run_ended_at");
    assert!(!swept.is_empty());
    assert_eq!(
        state_scalar(&store, "pipe-relaunch", "default", "run_stop_reason").as_deref(),
        Some("crash_swept")
    );

    // 续跑轮起步
    store
        .record_run_start(
            "pipe-relaunch",
            "default",
            "run-new",
            "h",
            "2026-11-25T00:57:16+00:00",
        )
        .unwrap();

    // 读面①：运行投影（pipeline-runs.list / get_run 的合成源）
    let runs = StorageBackend::list_runs_by_pipeline(&store, "pipe-relaunch", "default")
        .await
        .unwrap();
    assert_eq!(runs.len(), 1, "每管道至多一条当前运行投影");
    assert_eq!(runs[0].run_id, "run-new");
    assert!(matches!(runs[0].status, RunStatus::Running));
    assert!(
        runs[0].ended_at.is_none(),
        "新 run 未结束：上一轮 run_ended_at 不得残留"
    );
    assert_eq!(runs[0].created_at, "2026-11-25T00:57:16+00:00");
    // 读面②：/pipelines/runs 列表（「结束早于开始」负耗时的出口）
    let rows = store
        .list_pipelines_inner("default", Some("running"), 10)
        .unwrap();
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0].run_id, "run-new");
    assert!(rows[0].ended_at.is_none(), "列表出口不得带上一轮终点");
    // 读面③：表行标量——终点行真删（缺席 = 未结束）；停止原因在位且未署名
    // （不真删：冷读合并以表行覆盖 checkpoint 标量副本，行缺席会让
    // checkpoint 里的陈旧署名顶替复活）
    assert!(
        state_scalar(&store, "pipe-relaunch", "default", "run_ended_at").is_none(),
        "run_ended_at 行应真删"
    );
    assert_eq!(
        state_scalar(&store, "pipe-relaunch", "default", "run_stop_reason").as_deref(),
        Some(""),
        "运行中的 run 未署名"
    );
}

/// 对照输入：上一轮带排空挂起归因（suspended_reason）与真实失败归因
/// （非 crash_swept）——新 run 起步同样不继承：挂起归因行真删（键缺席 =
/// 非排空挂起），停止原因回未署名。
#[tokio::test]
async fn record_run_start_drops_prior_suspension_and_failure_attribution() {
    let store = SqliteStore::open_memory().unwrap();
    store
        .record_run_start(
            "pipe-retry",
            "default",
            "run-1",
            "h",
            "2026-11-25T01:00:00+00:00",
        )
        .unwrap();
    // G8 排空落挂起归因，随后本轮以真实归因收尾
    assert_eq!(
        store
            .suspend_running_runs("system/restart: manual")
            .unwrap(),
        1
    );
    store
        .set_run_status_projection("pipe-retry", "default", RunStatus::Failed)
        .unwrap();
    store
        .upsert_state_field(
            "pipe-retry",
            "default",
            "run_stop_reason",
            &serde_json::json!("llm_fail_loop"),
        )
        .unwrap();

    store
        .record_run_start(
            "pipe-retry",
            "default",
            "run-2",
            "h",
            "2026-11-25T01:05:00+00:00",
        )
        .unwrap();

    let runs = StorageBackend::list_runs_by_pipeline(&store, "pipe-retry", "default")
        .await
        .unwrap();
    assert_eq!(runs.len(), 1);
    assert_eq!(runs[0].run_id, "run-2");
    assert!(matches!(runs[0].status, RunStatus::Running));
    assert!(runs[0].ended_at.is_none(), "上一轮终点不得残留");
    assert!(
        state_scalar(&store, "pipe-retry", "default", "suspended_reason").is_none(),
        "上一轮排空挂起归因行应真删"
    );
    assert_eq!(
        state_scalar(&store, "pipe-retry", "default", "run_stop_reason").as_deref(),
        Some(""),
        "上一轮失败归因不得被读成本轮归因"
    );
}

/// 清键面只及本管道本轮的逐 run 簿记：他管道行、同 pipeline_id 他租户行的
/// 终点与署名原样，本管道非运行域键不归清键管。
#[tokio::test]
async fn record_run_start_clear_only_touches_own_run_bookkeeping() {
    let store = SqliteStore::open_memory().unwrap();
    for (pid, tenant, run_id) in [
        ("pipe-other", "default", "run-other"),
        ("pipe-mine", "tenant-b", "run-mine-b"),
        ("pipe-mine", "default", "run-mine-old"),
    ] {
        store
            .record_run_start(pid, tenant, run_id, "h", "2026-11-25T01:00:00+00:00")
            .unwrap();
    }
    // 三行一并被崩溃清扫：failed + run_ended_at + crash_swept
    assert_eq!(store.reap_orphan_runs().unwrap().len(), 3);
    store
        .upsert_state_field(
            "pipe-mine",
            "default",
            "task.status",
            &serde_json::json!("running"),
        )
        .unwrap();

    store
        .record_run_start(
            "pipe-mine",
            "default",
            "run-mine-new",
            "h",
            "2026-11-25T01:05:00+00:00",
        )
        .unwrap();

    assert_eq!(
        state_scalar(&store, "pipe-mine", "default", "run_status").as_deref(),
        Some("running")
    );
    assert!(
        state_scalar(&store, "pipe-mine", "default", "run_ended_at").is_none(),
        "本管道上一轮终点已清"
    );
    assert_eq!(
        state_scalar(&store, "pipe-mine", "default", "task.status").as_deref(),
        Some("running"),
        "非运行域键不归清键管"
    );
    for (pid, tenant) in [("pipe-other", "default"), ("pipe-mine", "tenant-b")] {
        let scope = format!("{tenant}/{pid}");
        assert_eq!(
            state_scalar(&store, pid, tenant, "run_status").as_deref(),
            Some("failed"),
            "{scope} 的状态不得被改写"
        );
        assert!(
            state_scalar(&store, pid, tenant, "run_ended_at").is_some_and(|s| !s.is_empty()),
            "{scope} 的终点行不得被清"
        );
        assert_eq!(
            state_scalar(&store, pid, tenant, "run_stop_reason").as_deref(),
            Some("crash_swept"),
            "{scope} 的署名不得被改写"
        );
    }
}

/// 清键与运行键写入同一事务：清键被拒（触发器拒绝 DELETE）则运行键整批回滚，
/// 不得留下「running + 上一轮终点」的半态（即本缺陷的行形态）。
#[test]
fn record_run_start_rolls_back_run_keys_when_clear_fails() {
    let store = SqliteStore::open_memory().unwrap();
    store
        .record_run_start(
            "pipe-tx",
            "default",
            "run-old",
            "h",
            "2026-11-25T00:55:00+00:00",
        )
        .unwrap();
    store.reap_orphan_runs().unwrap();
    store
        .with_conn(|c| {
            c.execute_batch(
                "CREATE TRIGGER block_clear BEFORE DELETE ON pipeline_state \
                 WHEN OLD.pipeline_id = 'pipe-tx' \
                 BEGIN SELECT RAISE(ABORT, 'clear blocked'); END",
            )
        })
        .unwrap();

    let err = store
        .record_run_start(
            "pipe-tx",
            "default",
            "run-new",
            "h",
            "2026-11-25T00:57:16+00:00",
        )
        .unwrap_err();

    assert!(
        err.to_string().contains("clear blocked"),
        "失败须来自清键面: {err}"
    );
    // 行仍是上一轮终态形态（运行键未半套落库）
    assert_eq!(
        state_scalar(&store, "pipe-tx", "default", "run_id").as_deref(),
        Some("run-old")
    );
    assert_eq!(
        state_scalar(&store, "pipe-tx", "default", "run_status").as_deref(),
        Some("failed")
    );
    assert!(state_scalar(&store, "pipe-tx", "default", "run_ended_at").is_some());

    // 解除拒绝后同一次簿记正常落库
    store
        .with_conn(|c| c.execute_batch("DROP TRIGGER block_clear"))
        .unwrap();
    store
        .record_run_start(
            "pipe-tx",
            "default",
            "run-new",
            "h",
            "2026-11-25T00:57:16+00:00",
        )
        .unwrap();
    assert_eq!(
        state_scalar(&store, "pipe-tx", "default", "run_status").as_deref(),
        Some("running")
    );
    assert!(
        state_scalar(&store, "pipe-tx", "default", "run_ended_at").is_none(),
        "清键成功后终点行消失"
    );
}
