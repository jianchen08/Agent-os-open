mod arg0_exec_helper;
mod client;
mod client_api;
mod client_error;
mod client_telemetry;
mod client_transport;
mod connection;
mod environment;
mod environment_bootstrap;
mod environment_config;
mod environment_provider;
mod environment_toml;
mod fs_helper;
mod local_process;
mod network_policy_decisions;
mod process;
mod process_sandbox;
mod process_telemetry;
mod remote_file_system;
mod remote_process;
mod resolved_capability;
mod rpc;
mod rpc_server_requests;
mod rpc_timing;
mod runtime_options;
#[cfg(any(target_os = "linux", target_os = "macos", target_os = "windows"))]
mod sandbox_integrity;
mod sandbox_selection;
mod server;
#[cfg(unix)]
mod shell_snapshot;
#[cfg(unix)]
mod shell_snapshot_file;
#[cfg(unix)]
mod shell_snapshot_process;
mod telemetry;
mod trace_context;

// Shared limits for inbound executor messages across all transports.
mod client_inbound_request_limit;

use codex_exec_server_protocol as protocol;

/// Process-local opt-in for tying a remote executor to its parent's stdin pipe.
pub const CODEX_EXEC_SERVER_EXIT_ON_STDIN_CLOSE_ENV_VAR: &str =
    "CODEX_EXEC_SERVER_EXIT_ON_STDIN_CLOSE";

pub use arg0_exec_helper::CODEX_ARG0_EXEC_HELPER_ARG1;
pub use capability_discovery::discover_capability_roots;
pub use client::ExecServerClient;
pub use client::ExecServerError;
pub use client::http_client::HttpResponseBodyStream;
pub use client_api::ExecServerClientConnectOptions;
pub use client_api::HttpClient;
pub use client_api::NoiseRendezvousConnectProvider;
pub use client_api::RemoteExecServerConnectArgs;
pub use codex_exec_server_protocol::ProcessId;
pub use codex_file_system::CopyOptions;
pub use codex_file_system::CreateDirectoryOptions;
pub use codex_file_system::ExecutorFileSystem;
pub use codex_file_system::ExecutorFileSystemFuture;
pub use codex_file_system::FILE_READ_CHUNK_SIZE;
pub use codex_file_system::FileMetadata;
pub use codex_file_system::FileSystemReadStream;
pub use codex_file_system::FileSystemResult;
pub use codex_file_system::FileSystemSandboxContext;
pub use codex_file_system::GetMetadataOptions;
pub use codex_file_system::ReadDirectoryEntry;
pub use codex_file_system::ReadFileOptions;
pub use codex_file_system::RemoveOptions;
pub use codex_file_system::WalkOptions;
pub use codex_file_system::WalkOutcome;
pub use codex_file_system::WindowsSandboxSelection;
pub use codex_file_system::WriteFileOptions;
pub use environment::ConnectionAttemptOutcome;
pub use environment::Environment;
pub use environment::EnvironmentConnectionState;
pub use environment::EnvironmentManager;
pub use environment::EnvironmentObservedStatus;
pub use environment::LOCAL_ENVIRONMENT_ID;
pub use environment::RemoteEnvironmentOptions;
pub use environment_provider::DefaultEnvironmentProvider;
pub use environment_provider::EnvironmentProvider;
pub use environment_provider::EnvironmentProviderFuture;
pub use local_file_system::LOCAL_FS;
pub use local_file_system::LocalFileSystem;
pub use noise_channel::NoiseChannelIdentity;
pub use noise_channel::NoiseChannelPublicKey;
pub use process::ExecBackend;
pub use process::ExecBackendFuture;
pub use process::ExecProcess;
pub use process::ExecProcessEvent;
pub use process::ExecProcessEventReceiver;
pub use process::ExecProcessFuture;
pub use process::ExecStartOptions;
pub use process::StartedExecProcess;
pub use protocol::CapabilityRootsDiscoverParams;
pub use protocol::CapabilityRootsDiscoverResponse;
pub use protocol::DiscoverV2CapabilitiesRequest;
pub use protocol::DiscoverV2CapabilitiesResponse;
pub use protocol::EnvironmentConfigReadParams;
pub use protocol::EnvironmentConfigReadResponse;
pub use protocol::EnvironmentInfo;
pub use protocol::ExecEnvPolicy;
pub use protocol::ExecMetadata;
pub use protocol::ExecOutputStream;
pub use protocol::ExecParams;
pub use protocol::HttpRequestParams;
pub use protocol::HttpRequestResponse;
pub use protocol::ProcessSignal;
pub use protocol::ReadResponse;
pub use protocol::ShellInfo;
pub use protocol::ShellSnapshotRequest;
pub use protocol::WriteStatus;
pub use runtime_options::ExecServerRuntimeOptions;
pub use server::run_main;
pub use telemetry::ExecServerTelemetry;

#[cfg(any(target_os = "linux", target_os = "macos", target_os = "windows"))]
pub use sandbox_integrity::run_integrity_checks;

#[cfg(not(any(target_os = "linux", target_os = "macos", target_os = "windows")))]
pub async fn run_integrity_checks(_request: codex_sandboxing::SandboxIntegrityRequest<'_>) {}

// ---- 垫片接线：本仓生成，上游无此段（vendor_codex_stack.py 维护）----
#[path = "shim/capability_discovery.rs"]
mod capability_discovery;
#[path = "shim/discover_v2.rs"]
mod discover_v2;
#[path = "shim/local_file_system.rs"]
mod local_file_system;
#[path = "shim/noise_channel.rs"]
mod noise_channel;
#[path = "shim/noise_relay.rs"]
mod noise_relay;
#[path = "shim/relay.rs"]
mod relay;
#[path = "shim/remote.rs"]
mod remote;
#[path = "shim/sandboxed_file_system.rs"]
mod sandboxed_file_system;
