//! # Lingxi Invoker — 插件调用器
//!
//! 按 host_type 透明分发调用，两种模式功能对等（差异只在执行目标）：
//! - InProcess: 经 NativePluginLoader 加载 cdylib，走 C-ABI
//! - Sidecar: 通过 MCP 客户端走 JSON-RPC（进程隔离）
//!
//! 两种路径对管道引擎透明——统一返回 `PluginResult`。
//! （原 Wasm 轨已按两轨终局决策关闭摘除。）
//!
//! ## 模块组织
//!
//! - `invoker`: PluginInvoker 实现——结构体、分发入口、sidecar 调用、空闲 GC
//! - `shared`: 两种 host_type 共用的逻辑（config 注入、PluginInput 构造）
//!

pub mod invoker;
pub mod shared;
pub mod verify;

/// Python sidecar venv 解释器缺失错误的结构化 code（`PluginError.code`）。
///
/// 语义 =「环境供给未完成」（装机首启待 uv_provision 插件供给 / dev 未建
/// venv），不是「插件真坏」——G2 复验预算豁免与逐轮重观测续跑的分类依据，
/// 消费方（api crate plugin_watcher）与本 crate 错误构造点
/// （invoker/host_acquire.rs）经本常量同源对齐。
pub const VENV_INTERPRETER_MISSING_CODE: &str = "VENV_INTERPRETER_MISSING";

/// venv 解释器缺失错误的 message 标记（同源构造于 host_acquire.rs）。
///
/// spawn 失败经退避/熔断账本包装后外层错误 code 换成
/// `HOST_SPAWN_BACKOFF`/`HOST_SPAWN_BREAKER_OPEN`，原 code 丢失只留
/// 「末次错误: …」文本——分类器以本标记兜底识别包装层。
pub const VENV_INTERPRETER_MISSING_MSG_MARKER: &str = "venv 解释器缺失";

pub use invoker::{
    builtin_group_host_dir, find_group_host_dir, find_venv_interpreter, is_cohost_member,
    is_plain_python_command, resolve_light_slot_capacity, HostProcSnapshot,
    LightSlotCapacityObservation, PluginInvokerImpl, PluginScopedRouter, SpawnBreakerNotice,
    SpawnRecoveredNotice,
};
