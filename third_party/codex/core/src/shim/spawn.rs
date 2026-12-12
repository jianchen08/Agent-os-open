//! 垫片：上游的 `spawn` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - sandboxing 经 crate::spawn::CODEX_SANDBOX_ENV_VAR

/// Should be set when the process is spawned under a sandbox. Currently, the
/// value is "seatbelt" for macOS, but it may change in the future to
/// accommodate sandboxing configuration and other sandboxing mechanisms.
pub const CODEX_SANDBOX_ENV_VAR: &str = "CODEX_SANDBOX";

/// 网络被沙箱禁掉时给子进程的标记（上游 spawn.rs 的常量）。
pub const CODEX_SANDBOX_NETWORK_DISABLED_ENV_VAR: &str = "CODEX_SANDBOX_NETWORK_DISABLED";
