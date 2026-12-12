//! Root of the `codex-core` library.

// Prevent accidental direct writes to stdout/stderr in library code. All
// user-visible output must go through the appropriate abstraction (e.g.,
// the TUI or the tracing stack).
#![deny(clippy::print_stdout, clippy::print_stderr)]

mod command_canonicalization;
pub mod exec_env;
mod exec_policy;
mod network_policy_decision;

mod sandbox_tags;
pub mod sandboxing;
mod unified_exec;
pub mod windows_sandbox;



pub(crate) mod safety;
pub mod shell;
pub(crate) mod shell_snapshot;
pub use state_db_bridge::StateDbHandle;
mod tools;




// ---- 垫片接线：本仓生成，上游无此段（vendor_codex_stack.py 维护）----
#[path = "shim/codex_thread.rs"]
mod codex_thread;
#[path = "shim/config.rs"]
pub mod config;
#[path = "shim/context.rs"]
pub mod context;
#[path = "shim/exec.rs"]
pub mod exec;
#[path = "shim/guardian.rs"]
mod guardian;
#[path = "shim/plugins.rs"]
pub(crate) mod plugins;
#[path = "shim/responses_metadata.rs"]
mod responses_metadata;
#[path = "shim/rollout.rs"]
mod rollout;
#[path = "shim/session.rs"]
pub(crate) mod session;
#[path = "shim/spawn.rs"]
pub mod spawn;
#[path = "shim/state.rs"]
mod state;
#[path = "shim/state_db_bridge.rs"]
pub(crate) mod state_db_bridge;
