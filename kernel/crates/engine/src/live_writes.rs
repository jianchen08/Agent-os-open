// @feature: FP-0.2.〇 管道引擎与插件执行模型 | @ci: rust-test
//! 运行中管道的外部写信托盘（进程级内存信箱）。
//!
//! ## 为什么需要
//!
//! 管道运行期间工作态只由引擎在步骤边界经插件 state_updates 推进；持久写面
//! （`pipeline-state.update`）的写入此前只落 `pipeline_state` 表与 state
//! registry，对运行中循环不可见——读自己管道的插件只能绕去全库聚合读面。
//!
//! 托盘把这类外部写入在步骤边界并入工作态：插件按 manifest `state.reads`
//! 声明经引擎切片投喂即可读到，不需要任何读面。
//!
//! ## 语义
//!
//! - 信箱键 = (tenant_id, pipeline_id)；窗口由 run 编排方在构造初始 state
//!   之前打开（[`LiveWriteWindow::open`]），守卫 drop 即关闭。
//! - 窗口未开时 [`push`] 返回 false：写入照常落库与 registry，后续 run 从
//!   它们恢复初始 state，不经托盘。
//! - 引擎在步骤边界 [`drain`]（取空即止），经 [`apply`] 并入工作态；
//!   [`apply`] 拒绝引擎独占键（[`ENGINE_OWNED_KEYS`]）。
//! - 纯内存、随进程生命周期：落库是 update 写面自身的职责，托盘不持久化。

use std::collections::{HashMap, VecDeque};

use parking_lot::RwLock;
use serde_json::Value;
use tracing::warn;

/// 引擎独占键：工作态上不接受外部写入。
///
/// - `messages`：op 管理的消息队列，裸替换会使内存与 message_slots 失配；
/// - `pipeline_id`：运行坐标，改动会把本 run 的全部落库与事件归到别的管道。
///
/// 命中的键不并入工作态（DB / registry 侧照常生效），warn 留痕。
const ENGINE_OWNED_KEYS: &[&str] = &["messages", "pipeline_id"];

/// 一次外部写入（与 `pipeline-state.update` 一次调用的落库内容同形）。
#[derive(Debug, Clone, Default, PartialEq)]
pub struct LiveWrite {
    /// upsert 的顶层平键。
    pub fields: serde_json::Map<String, Value>,
    /// 键真删清单。
    pub delete_keys: Vec<String>,
}

/// 信箱表：tenant_id → pipeline_id → 待并入写入（FIFO）。
type Mailbox = HashMap<String, HashMap<String, VecDeque<LiveWrite>>>;

static MAILBOX: std::sync::OnceLock<RwLock<Mailbox>> = std::sync::OnceLock::new();

fn mailbox() -> &'static RwLock<Mailbox> {
    MAILBOX.get_or_init(|| RwLock::new(HashMap::new()))
}

/// 指定管道是否已开窗（存在信箱槽位）。
///
/// 开窗与关窗都原子地建/删槽位（[`LiveWriteWindow`]），槽位在位即窗口在开
/// ——读预检再加写复查只会引入「复查分支不可达」的死防御面，`push` 单写锁
/// 一次判定。
pub fn push(tenant_id: &str, pipeline_id: &str, write: LiveWrite) -> bool {
    mailbox()
        .write()
        .get_mut(tenant_id)
        .and_then(|t| t.get_mut(pipeline_id))
        .map(|queue| {
            queue.push_back(write);
            true
        })
        .unwrap_or(false)
}

/// 取走指定管道的全部待并入写入（FIFO）；未开窗或已取空返回空 Vec。
pub fn drain(tenant_id: &str, pipeline_id: &str) -> Vec<LiveWrite> {
    {
        let box_ = mailbox().read();
        match box_.get(tenant_id).and_then(|t| t.get(pipeline_id)) {
            Some(queue) if !queue.is_empty() => {}
            _ => return Vec::new(),
        }
    }
    let mut box_ = mailbox().write();
    box_.get_mut(tenant_id)
        .and_then(|t| t.get_mut(pipeline_id))
        .map(|queue| queue.drain(..).collect())
        .unwrap_or_default()
}

/// 把取走的写入按序并入一份 state，返回实际改动的键数。
///
/// 单次写入先 upsert 后键删（与 update 写面的执行序一致：同键两清则以删除
/// 为准）。每个键改动前先调 `before_write(state, key)`——引擎借此做首触
/// 实录，外部写入因此进当步轨迹。state 非对象时不改动。
pub fn apply(
    state: &mut Value,
    writes: Vec<LiveWrite>,
    mut before_write: impl FnMut(&Value, &str),
) -> usize {
    if !state.is_object() {
        return 0;
    }
    let mut changed = 0usize;
    for write in writes {
        for (key, value) in write.fields {
            if refuse(&key) {
                continue;
            }
            before_write(state, &key);
            if let Some(obj) = state.as_object_mut() {
                obj.insert(key, value);
                changed += 1;
            }
        }
        for key in write.delete_keys {
            if refuse(&key) {
                continue;
            }
            before_write(state, &key);
            changed += usize::from(
                state
                    .as_object_mut()
                    .is_some_and(|obj| obj.remove(&key).is_some()),
            );
        }
    }
    changed
}

fn refuse(key: &str) -> bool {
    if ENGINE_OWNED_KEYS.contains(&key) {
        warn!(
            key = %key,
            "外部写入触及引擎独占键，未并入运行中工作态（DB/registry 侧照常生效）"
        );
        return true;
    }
    false
}

/// 已开窗的 run 托盘守卫：drop 即关窗并丢弃未并入的写入。
///
/// 未并入即丢弃是安全的：这些写入在 DB 与 registry 侧已生效，run 已结束，
/// 后续 run 从它们恢复初始 state。
pub struct LiveWriteWindow {
    tenant_id: Option<String>,
    pipeline_id: String,
}

impl LiveWriteWindow {
    /// 为一条即将运行的管道开窗（须早于初始 state 的构造）。任一坐标为空
    /// 即空守卫：不建信箱槽位，[`push`] 恒返回 false。
    ///
    /// 同键重复开窗以后开者为准（先开者的 drop 会关掉后开者的槽位）；
    /// 同一管道同一时刻只有一个 run，正常不会发生。
    pub fn open(tenant_id: &str, pipeline_id: &str) -> Self {
        if tenant_id.is_empty() || pipeline_id.is_empty() {
            return Self {
                tenant_id: None,
                pipeline_id: pipeline_id.to_string(),
            };
        }
        mailbox()
            .write()
            .entry(tenant_id.to_string())
            .or_default()
            .entry(pipeline_id.to_string())
            .or_default();
        Self {
            tenant_id: Some(tenant_id.to_string()),
            pipeline_id: pipeline_id.to_string(),
        }
    }
}

impl Drop for LiveWriteWindow {
    fn drop(&mut self) {
        let Some(tenant_id) = &self.tenant_id else {
            return;
        };
        let mut box_ = mailbox().write();
        let Some(tenants) = box_.get_mut(tenant_id) else {
            return;
        };
        tenants.remove(&self.pipeline_id);
        if tenants.is_empty() {
            box_.remove(tenant_id);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// 信箱是进程级单例：每个用例用自己的租户坐标，避免共享状态互相污染。
    fn coords(tag: &str) -> (String, String) {
        (format!("live_writes_{tag}"), format!("pipe_{tag}"))
    }

    fn write(k: &str, v: &str) -> LiveWrite {
        let mut fields = serde_json::Map::new();
        fields.insert(k.to_string(), json!(v));
        LiveWrite {
            fields,
            delete_keys: Vec::new(),
        }
    }

    #[test]
    fn push_without_window_is_dropped_and_never_cached() {
        let (tenant, pid) = coords("closed");
        assert!(!push(&tenant, &pid, write("task.status", "completed")));
        // 事后开窗不得补出先前被拒的写入（窗口未开 = 不缓存）
        let window = LiveWriteWindow::open(&tenant, &pid);
        assert!(drain(&tenant, &pid).is_empty());
        drop(window);
    }

    #[test]
    fn open_then_push_drains_in_fifo_order_until_window_drops() {
        let (tenant, pid) = coords("fifo");
        let window = LiveWriteWindow::open(&tenant, &pid);
        assert!(push(&tenant, &pid, write("k", "first")));
        assert!(push(&tenant, &pid, write("k", "second")));
        let drained = drain(&tenant, &pid);
        assert_eq!(
            drained,
            vec![write("k", "first"), write("k", "second")],
            "FIFO：先投递的先并入"
        );
        assert!(drain(&tenant, &pid).is_empty(), "取空即止");
        // 取空后窗口仍开：后续写入照常可投
        assert!(push(&tenant, &pid, write("k", "third")));
        drop(window);
        assert!(!push(&tenant, &pid, write("k", "late")), "关窗后拒收");
        assert!(
            drain(&tenant, &pid).is_empty(),
            "关窗丢弃未并入写入，槽位已移除"
        );
    }

    #[test]
    fn mailbox_is_keyed_by_both_tenant_and_pipeline() {
        let (tenant_a, pid) = coords("tenant");
        let tenant_b = format!("{tenant_a}_other");
        let other_pid = format!("{pid}_other");
        let window = LiveWriteWindow::open(&tenant_a, &pid);
        assert!(push(&tenant_a, &pid, write("k", "a")));
        assert!(drain(&tenant_b, &pid).is_empty(), "异租户取不到");
        assert!(drain(&tenant_a, &other_pid).is_empty(), "异管道取不到");
        assert!(!push(&tenant_b, &pid, write("k", "b")), "异租户未开窗");
        assert_eq!(drain(&tenant_a, &pid), vec![write("k", "a")]);
        drop(window);
    }

    #[test]
    fn empty_coordinates_open_a_noop_window() {
        let window = LiveWriteWindow::open("", "pipe_empty");
        assert!(!push("", "pipe_empty", write("k", "v")));
        drop(window);
    }

    #[test]
    fn stale_guard_drop_after_slot_taken_is_noop() {
        // 同键重复开窗以后开者为准（模块文档）：先开者的 drop 关掉共用槽位后，
        // 后开者的 drop 面对已不存在的租户槽——幂等早退，不 panic 不复活槽位。
        let (tenant, pid) = coords("stale_guard");
        let first = LiveWriteWindow::open(&tenant, &pid);
        let second = LiveWriteWindow::open(&tenant, &pid);
        drop(first);
        drop(second);
        assert!(
            !mailbox().read().contains_key(&tenant),
            "两守卫全关后信箱不残留租户槽"
        );
    }

    #[test]
    fn closing_window_removes_empty_tenant_slot() {
        let (tenant, pid) = coords("prune");
        drop(LiveWriteWindow::open(&tenant, &pid));
        assert!(
            !mailbox().read().contains_key(&tenant),
            "租户下无管道时整槽移除，信箱不随历史管道增长"
        );
    }

    #[test]
    fn apply_upserts_then_deletes_and_reports_before_each_write() {
        let mut state = json!({"task.status": "running", "task.error": "boom", "keep": 1});
        let mut touched: Vec<String> = Vec::new();
        let mut seen_before: Vec<Value> = Vec::new();
        let live = LiveWrite {
            fields: [
                ("a".to_string(), json!(1)),
                ("task.error".to_string(), json!(null)),
            ]
            .into_iter()
            .collect(),
            delete_keys: vec!["task.error".to_string(), "absent".to_string()],
        };
        let changed = apply(&mut state, vec![live], |s, key| {
            touched.push(key.to_string());
            seen_before.push(s.get(key).cloned().unwrap_or(Value::Null));
        });
        assert_eq!(changed, 3, "两个 upsert 与一个有效删除计入；删缺席键不计入");
        assert_eq!(state, json!({"task.status": "running", "keep": 1, "a": 1}));
        assert_eq!(
            touched,
            vec!["a", "task.error", "task.error", "absent"],
            "每个键改动前都先通知（含最终缺席的删除）"
        );
        assert_eq!(
            seen_before,
            vec![Value::Null, json!("boom"), json!(null), Value::Null],
            "通知时读到的是写前值（首触实录依据）"
        );
    }

    #[test]
    fn apply_refuses_engine_owned_keys_and_keeps_the_rest() {
        let mut state = json!({"pipeline_id": "p1", "task.status": "running"});
        let mut owned = serde_json::Map::new();
        owned.insert("pipeline_id".to_string(), json!("p2"));
        owned.insert("messages".to_string(), json!([{"role": "user"}]));
        owned.insert("task.status".to_string(), json!("completed"));
        let live = LiveWrite {
            fields: owned,
            delete_keys: vec!["pipeline_id".to_string(), "messages".to_string()],
        };
        let changed = apply(&mut state, vec![live], |_, _| {});
        assert_eq!(changed, 1, "只有 task.status 并入");
        assert_eq!(
            state,
            json!({"pipeline_id": "p1", "task.status": "completed"}),
            "运行坐标不被改写，消息队列不被裸替换"
        );
    }

    #[test]
    fn apply_on_non_object_state_is_a_noop() {
        let mut state = json!("not-an-object");
        assert_eq!(apply(&mut state, vec![write("k", "v")], |_, _| {}), 0);
        assert_eq!(state, json!("not-an-object"));
    }

    #[test]
    fn apply_processes_writes_in_order_so_later_write_wins() {
        let mut state = json!({"k": "old"});
        let changed = apply(
            &mut state,
            vec![write("k", "first"), write("k", "second")],
            |_, _| {},
        );
        assert_eq!(changed, 2);
        assert_eq!(state, json!({"k": "second"}), "同键后写覆盖先写");
    }
}
