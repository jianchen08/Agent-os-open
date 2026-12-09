//! # Lingxi Engine — 管道引擎（PipelineExecutor + SQLite 状态账本）
//!
//! 0.2 统一执行器：`PipelineExecutor`（pipeline_loop.rs）——按 YAML 配置调用插件、
//! 维护 state 一致性、记录变更（Append-Only Patch）。chat 与任务执行全部走
//! PipelineExecutor；capability 侧 suspend/resume 直接操作 runs 表
//! （见 kernel/crates/api/src/capability_router.rs）。
//!
//! ## 模块组织
//!
//! - `pipeline_loop`: PipelineExecutor——统一管道执行器（生产路径）
//! - `store`: SQLite 存储实现——runs/message_slots/blobs/traces/sessions 等 DDL + CRUD
//! - `deleted_pipelines`: 已删除管道墓碑——删除后的写屏障（防在途 run 回写孤儿）
//! - `live_writes`: 运行中管道的外部写信托盘——持久写面在步边界并入工作态
//! - `template`: 配置模板插值器——解析 `{{state.xxx}}` / `{{path:xxx}}` 表达式
//!
//! [来源: docs/0.2_rust_plugin_solution.md §3.6]
//! [来源: docs/working/adr_engine_design.md]
//! [来源: docs/tasks/task_06_pipeline_engine.md]

pub mod compiler;
pub mod condition;
pub mod deleted_pipelines;
pub mod live_writes;
pub mod metrics;
pub mod pipeline_loop;
pub mod round_events;
pub mod storage_factory;
pub mod store;
pub mod template;
pub mod transient;

pub use metrics::{EngineMetrics, EngineMetricsSnapshot};
pub use pipeline_loop::apply_messages_op_update;
pub use pipeline_loop::apply_slot_ops_to_array;
pub use pipeline_loop::trace_mirror_digest;
pub use pipeline_loop::PipelineExecutor;
pub use pipeline_loop::RUN_PLUGIN_ERRORS_KEY;
pub use round_events::{ConsumedPendingRecord, PendingConsumed, RoundEnd, RoundEvents, RoundStart};
pub use store::SqliteStore;
pub use store::VOLATILE_RUN_KEYS;
pub use transient::{global_registry, TransientStateRegistry};

/// 内核自有跨 run 键（state 真值面统一，ADR
/// 2026-12-04-state-single-truth-checkpoint-demote）：随步骤边界投影进
/// pipeline_state 表行的内核侧固定集——这些键由派发层组装、跨 run 消费
/// （resume 无透传轮的连续性兜底），此前只有 checkpoint 承载（无表行写面）。
/// - execution_context：执行上下文契约键（ADR 2026-08-28，会话级/消息级组装）；
/// - agent.id：执行身份契约键（ADR 2026-11-17）——HTTP chat / WS 路由的
///   agent_id 经 state_overlay 入内存态，旧持久面 = checkpoint 边车（不在
///   表行），快照切表行后断供；身份是管道持久语义（非 per-run 指令），
///   归内核契约键投影。
///
/// 插件语义键不走本表：谁写谁声明 persistent_fields（P1-4 声明化对称机制），
/// 内核对插件键零知识。
pub const KERNEL_PERSIST_STATE_KEYS: &[&str] = &["execution_context", "agent.id"];
