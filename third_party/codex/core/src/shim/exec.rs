//! 垫片：上游的 `exec` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - sandboxing 经 crate::exec::ExecCapturePolicy / ExecExpiration / StdoutStream / capture_sandbox_request
//! - shell_snapshot::sandbox 经 crate::exec::ExecCapturePolicy
//! - tools::runtimes::unified_exec 经 crate::exec::ExecCapturePolicy / ExecExpiration
//! - unified_exec::async_watcher 经 crate::exec::MAX_EXEC_OUTPUT_DELTAS_PER_CALL
//!
//! 输出采集策略、超时形态、增量上限照上游 exec.rs 搬；执行本体（ExecParams、run_exec）不带，
//! 采集入口 `capture_sandbox_request` 保留签名，不实现。

use std::time::Duration;

use codex_protocol::protocol::Event;
use tokio::sync::mpsc::Sender;
use tokio_util::sync::CancellationToken;

/// 上游 exec.rs 的默认命令超时。
pub const DEFAULT_EXEC_COMMAND_TIMEOUT_MS: u64 = 10_000;

/// Limit the number of ExecCommandOutputDelta events emitted per exec call.
/// Aggregation still collects full output; only the live event stream is capped.
pub(crate) const MAX_EXEC_OUTPUT_DELTAS_PER_CALL: usize = 10_000;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum ExecCapturePolicy {
    /// Shell-like execs keep the historical output cap and timeout behavior.
    #[default]
    ShellTool,
    /// Trusted internal helpers can buffer the full child output in memory
    /// without the shell-oriented output cap or exec-expiration behavior.
    FullBuffer,
    /// Internal helpers that need complete output but must honor timeout and cancellation.
    FullBufferWithExpiration,
    /// Full-buffer helpers that honor expiration and suppress unredacted sandbox diagnostics.
    SensitiveFullBuffer,
}

/// 一次执行的超时/取消形态（照上游 exec.rs 的变体）。
#[derive(Clone, Debug)]
pub enum ExecExpiration {
    Timeout(Duration),
    DefaultTimeout,
    Cancellation(CancellationToken),
    TimeoutOrCancellation {
        timeout: Duration,
        cancellation: CancellationToken,
    },
}

impl ExecExpiration {
    /// 叠加上取消信号：默认超时变成「超时或取消」，已有取消的并入同一个令牌。
    pub(crate) fn with_cancellation(self, cancellation: CancellationToken) -> Self {
        match self {
            ExecExpiration::Timeout(timeout) => ExecExpiration::TimeoutOrCancellation {
                timeout,
                cancellation,
            },
            ExecExpiration::DefaultTimeout => ExecExpiration::TimeoutOrCancellation {
                timeout: Duration::from_millis(DEFAULT_EXEC_COMMAND_TIMEOUT_MS),
                cancellation,
            },
            ExecExpiration::Cancellation(existing) => {
                let child = existing.child_token();
                let token = child.clone();
                let watcher = cancellation.clone();
                tokio::spawn(async move {
                    watcher.cancelled().await;
                    token.cancel();
                });
                ExecExpiration::Cancellation(child)
            }
            ExecExpiration::TimeoutOrCancellation {
                timeout,
                cancellation: existing,
            } => {
                let child = existing.child_token();
                let token = child.clone();
                let watcher = cancellation.clone();
                tokio::spawn(async move {
                    watcher.cancelled().await;
                    token.cancel();
                });
                ExecExpiration::TimeoutOrCancellation {
                    timeout,
                    cancellation: child,
                }
            }
        }
    }
}

/// 采集执行输出时的 stdout 事件出口（照上游 exec.rs 的字段）。
#[derive(Clone, Debug)]
pub struct StdoutStream {
    pub sub_id: String,
    pub call_id: String,
    pub tx_event: Sender<Event>,
}

/// 采集一次沙箱内执行的输出。垫片不拉起进程：签名保留，调用即「未实现」。
pub async fn capture_sandbox_request<L, W, F>(
    _launch: L,
    _options: crate::sandboxing::ExecOptions,
    _workspace_roots: W,
    _filesystem_overrides: F,
    _stdout_stream: Option<StdoutStream>,
    _after_spawn: Option<Box<dyn FnOnce() + Send>>,
) -> codex_protocol::error::Result<codex_protocol::exec_output::ExecToolCallOutput> {
    unimplemented!("sandbox exec capture is not built into this shim")
}
