// @feature: FP-0.2.内核内存治理 A5 在飞 run 登记 | @ci: rust-test
//! 在飞 run 登记表（A5）：run 执行边界显式登记，空闲 GC 据此跳过「被在飞 run
//! 使用过的宿主成员」的卸载（延到 run 结束后的空闲拍）。
//!
//! 与 [`crate::task_activity`] 的分工：后者是诊断标签面（文档明确不参与控制
//! 流）；本表是控制面登记，只由 run 执行边界写入（engine `run_compiled` 的
//! RAII guard），读面是 invoker 的空闲 GC 门。进程级单例（同 task_activity /
//! RunSignalHub 理由：不进 AppState，跨 crate 可达、零体积增量）。

use std::collections::HashMap;
use std::sync::{Arc, OnceLock};

use parking_lot::RwLock;

/// 在飞 run 登记表：pipeline_id → 在飞 run 计数（同管道串行下恒 1，计数为
/// 并发/恢复路径的保守兜底，不依赖调用方保证串行）。
#[derive(Clone, Default)]
pub struct RunActivityRegistry {
    active: Arc<RwLock<HashMap<String, usize>>>,
}

impl RunActivityRegistry {
    /// 创建空登记表（测试/局部实例；生产用 [`global`]）。
    pub fn new() -> Self {
        Self::default()
    }

    /// 登记一次 run 开始；返回的 guard drop 即撤销（成功/Err/取消任何退出路径
    /// 都随 future drop 走 Drop，登记不残留）。空 pipeline_id 不登记（no-op）。
    pub fn begin(&self, pipeline_id: &str) -> RunActivityGuard {
        if !pipeline_id.is_empty() {
            *self
                .active
                .write()
                .entry(pipeline_id.to_string())
                .or_insert(0) += 1;
        }
        RunActivityGuard {
            registry: self.clone(),
            pipeline_id: pipeline_id.to_string(),
        }
    }

    /// 该管道是否有 run 在飞。
    pub fn is_active(&self, pipeline_id: &str) -> bool {
        self.active.read().contains_key(pipeline_id)
    }

    /// 在当前在飞管道集（诊断/测试读面，按 id 排序保证稳定）。
    pub fn active_pipelines(&self) -> Vec<String> {
        let mut ids: Vec<String> = self.active.read().keys().cloned().collect();
        ids.sort();
        ids
    }
}

/// run 在飞登记 guard（RAII）：drop 时计数 -1，归零即摘条目。
pub struct RunActivityGuard {
    registry: RunActivityRegistry,
    pipeline_id: String,
}

impl Drop for RunActivityGuard {
    fn drop(&mut self) {
        if self.pipeline_id.is_empty() {
            return;
        }
        let mut active = self.registry.active.write();
        if let Some(count) = active.get_mut(&self.pipeline_id) {
            *count = count.saturating_sub(1);
            if *count == 0 {
                active.remove(&self.pipeline_id);
            }
        }
    }
}

static GLOBAL: OnceLock<RunActivityRegistry> = OnceLock::new();

/// 进程级单例（engine 写、invoker 空闲 GC 读）。
pub fn global() -> &'static RunActivityRegistry {
    GLOBAL.get_or_init(RunActivityRegistry::new)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn begin_marks_active_and_drop_clears() {
        let registry = RunActivityRegistry::new();
        assert!(!registry.is_active("pipe-a"));
        let guard = registry.begin("pipe-a");
        assert!(registry.is_active("pipe-a"));
        assert_eq!(registry.active_pipelines(), vec!["pipe-a".to_string()]);
        drop(guard);
        assert!(!registry.is_active("pipe-a"), "guard drop 必须撤销登记");
        assert!(registry.active_pipelines().is_empty());
    }

    #[test]
    fn concurrent_runs_of_same_pipeline_need_all_guards_dropped() {
        let registry = RunActivityRegistry::new();
        let first = registry.begin("pipe-a");
        let second = registry.begin("pipe-a");
        drop(first);
        assert!(
            registry.is_active("pipe-a"),
            "仍有 run 在飞（计数 > 0）不得提前撤销"
        );
        assert_eq!(registry.active_pipelines(), vec!["pipe-a".to_string()]);
        drop(second);
        assert!(!registry.is_active("pipe-a"));
    }

    #[test]
    fn pipelines_are_independent_and_empty_id_is_noop() {
        let registry = RunActivityRegistry::new();
        let a = registry.begin("pipe-a");
        let b = registry.begin("pipe-b");
        let empty = registry.begin("");
        assert_eq!(
            registry.active_pipelines(),
            vec!["pipe-a".to_string(), "pipe-b".to_string()],
            "空 id 不得入表"
        );
        drop(a);
        assert!(!registry.is_active("pipe-a"));
        assert!(registry.is_active("pipe-b"), "其它管道登记不受影响");
        drop(b);
        drop(empty);
        assert!(!registry.is_active("pipe-b"));
    }
}
