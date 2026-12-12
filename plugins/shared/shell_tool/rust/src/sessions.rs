//! 进程会话：spawn、输出采集、等待/轮询、写 stdin、中断、清理。
//!
//! 一个 `Session` 对应一次 `shell` 调用拉起的进程；跨 MCP 调用由
//! `SessionStore` 持有。常量照 Codex：并发 64 会话、输出 1 MiB、Windows
//! 首次等待下限 10 秒。

use std::collections::{BTreeMap, HashMap};
use std::process::ExitStatus;
use std::sync::atomic::{AtomicBool, AtomicI32, AtomicU32, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use codex_exec_server::ExecServerClient;
use codex_exec_server::RemoteExecServerConnectArgs;
use codex_exec_server_protocol::ExecParams;
use codex_exec_server_protocol::ProcessId;
use codex_exec_server_protocol::ProcessSignal;
use codex_exec_server_protocol::ReadParams;
use codex_exec_server_protocol::WriteStatus;
#[cfg(not(windows))]
use codex_file_system::FileSystemSandboxContext;
use codex_http_client::HttpClientFactory;
use codex_http_client::OutboundProxyPolicy;
#[cfg(not(windows))]
use codex_protocol::models::PermissionProfile;
use codex_utils_absolute_path::AbsolutePathBuf;
use codex_utils_path_uri::PathUri;
use serde_json::{json, Value};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWriteExt};
use tokio::process::{Child, ChildStdin, Command};
use tokio::sync::Mutex as AsyncMutex;

use crate::exec::{Invocation, KillPrefix, PID_PROBE_PREFIX};
use crate::output::{truncate_output, OutputBuffer, DEFAULT_MAX_OUTPUT_TOKENS};

pub const MAX_SESSIONS: usize = 64;
const NO_EXIT_CODE: i32 = i32::MIN;

pub struct RemoteProcess {
    client: Arc<ExecServerClient>,
    process_id: ProcessId,
}

pub struct Session {
    pub id: i64,
    pub tty: bool,
    pub owner: Option<String>,
    created: Instant,
    output: Mutex<OutputBuffer>,
    offset: AtomicU64,
    exit_code: AtomicI32,
    pub finished: AtomicBool,
    readers_done: AtomicUsize,
    child: AsyncMutex<Option<Child>>,
    stdin: AsyncMutex<Option<ChildStdin>>,
    remote: Option<RemoteProcess>,
    container_pid: AtomicU32,
    kill_prefix: Option<KillPrefix>,
}

impl Session {
    /// 拉进程并登记输出采集。`invocation` 已由 [`crate::exec`] 按后端翻译。
    pub async fn spawn(
        id: i64,
        invocation: Invocation,
        tty: bool,
        owner: Option<String>,
        kill_prefix: Option<KillPrefix>,
    ) -> std::io::Result<Arc<Self>> {
        if let Some(endpoint) = invocation.remote_endpoint.clone() {
            let remote = start_remote(&endpoint, &invocation, tty).await?;
            let session = Arc::new(Self {
                id,
                tty,
                owner,
                created: Instant::now(),
                output: Mutex::new(OutputBuffer::default()),
                offset: AtomicU64::new(0),
                exit_code: AtomicI32::new(NO_EXIT_CODE),
                finished: AtomicBool::new(false),
                readers_done: AtomicUsize::new(0),
                child: AsyncMutex::new(None),
                stdin: AsyncMutex::new(None),
                remote: Some(remote),
                container_pid: AtomicU32::new(0),
                kill_prefix,
            });
            spawn_remote_reader(Arc::clone(&session));
            return Ok(session);
        }
        let mut command_builder = Command::new(&invocation.program);
        command_builder.args(&invocation.args);
        if let Some(cwd) = &invocation.cwd {
            command_builder.current_dir(cwd);
        }
        command_builder
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .kill_on_drop(false);
        #[cfg(windows)]
        {
            command_builder.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
        }
        let mut child = command_builder.spawn()?;
        let stdin = child.stdin.take();
        let stdout = child.stdout.take();
        let stderr = child.stderr.take();
        let session = Arc::new(Self {
            id,
            tty,
            owner,
            created: Instant::now(),
            output: Mutex::new(OutputBuffer::default()),
            offset: AtomicU64::new(0),
            exit_code: AtomicI32::new(NO_EXIT_CODE),
            finished: AtomicBool::new(false),
            readers_done: AtomicUsize::new(0),
            child: AsyncMutex::new(Some(child)),
            stdin: AsyncMutex::new(stdin),
            remote: None,
            container_pid: AtomicU32::new(0),
            kill_prefix,
        });
        if let Some(stream) = stdout {
            let reader = Arc::clone(&session);
            tokio::spawn(async move {
                read_stream(stream, reader, invocation.pid_probe).await;
            });
        } else {
            session.readers_done.fetch_add(1, Ordering::SeqCst);
        }
        if let Some(stream) = stderr {
            let reader = Arc::clone(&session);
            tokio::spawn(async move {
                read_stream(stream, reader, false).await;
            });
        } else {
            session.readers_done.fetch_add(1, Ordering::SeqCst);
        }
        Ok(session)
    }

    /// 无进程的已登记会话（测试装配：身份校验面不依赖真实进程）。
    #[cfg(test)]
    pub(crate) fn detached_for_test(id: i64, owner: Option<String>) -> Arc<Self> {
        Arc::new(Self {
            id,
            tty: false,
            owner,
            created: Instant::now(),
            output: Mutex::new(OutputBuffer::default()),
            offset: AtomicU64::new(0),
            exit_code: AtomicI32::new(NO_EXIT_CODE),
            finished: AtomicBool::new(false),
            readers_done: AtomicUsize::new(0),
            child: AsyncMutex::new(None),
            stdin: AsyncMutex::new(None),
            remote: None,
            container_pid: AtomicU32::new(0),
            kill_prefix: None,
        })
    }

    /// 等待进程结束或到达等待上限；`true` = 已结束（输出已收尾）。
    pub async fn wait_for(&self, yield_ms: u64) -> bool {
        let deadline = Instant::now() + Duration::from_millis(yield_ms);
        loop {
            if self.finished.load(Ordering::SeqCst) {
                self.drain_readers().await;
                return true;
            }
            if self.poll_exit().await {
                self.finished.store(true, Ordering::SeqCst);
                self.drain_readers().await;
                return true;
            }
            if Instant::now() >= deadline {
                return false;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
    }

    async fn poll_exit(&self) -> bool {
        if self.remote.is_some() {
            // 远端退出由 reader 任务写入 finished/exit_code。
            return false;
        }
        let mut guard = self.child.lock().await;
        let Some(child) = guard.as_mut() else {
            return true;
        };
        match child.try_wait() {
            Ok(Some(status)) => {
                self.exit_code.store(exit_code_of(status), Ordering::SeqCst);
                true
            }
            Ok(None) => false,
            Err(_) => true,
        }
    }

    async fn drain_readers(&self) {
        for _ in 0..50 {
            if self.readers_done.load(Ordering::SeqCst) >= 2 {
                return;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }

    /// 渲染本次结果：输出只返回自上次读取以来的增量。
    pub fn render(&self, final_result: bool, max_tokens: Option<usize>) -> Value {
        let offset = self.offset.load(Ordering::SeqCst);
        let (delta, new_offset) = self
            .output
            .lock()
            .map(|buffer| buffer.read_delta(offset))
            .unwrap_or_default();
        self.offset.store(new_offset, Ordering::SeqCst);
        let (text, original_tokens) =
            truncate_output(&delta, max_tokens.unwrap_or(DEFAULT_MAX_OUTPUT_TOKENS));
        let mut data = json!({
            "session_id": self.id,
            "output": text,
            "status": if final_result { "completed" } else { "running" },
        });
        if let Some(count) = original_tokens {
            data["original_token_count"] = json!(count);
        }
        data["wall_time_ms"] = json!(self.created.elapsed().as_millis() as u64);
        if final_result {
            let code = self.exit_code.load(Ordering::SeqCst);
            if code != NO_EXIT_CODE {
                data["exit_code"] = json!(code);
            }
        }
        data
    }

    /// 写入 stdin；进程已退出/管道关闭时报结构化错误。
    pub async fn write_stdin(&self, chars: &str) -> Result<(), String> {
        if let Some(remote) = &self.remote {
            let write_id = format!("{}-{}", self.id, next_process_serial());
            return match remote
                .client
                .write(&remote.process_id, chars.as_bytes().to_vec(), write_id)
                .await
            {
                Ok(response) if response.status == WriteStatus::Accepted => Ok(()),
                Ok(response) => Err(format!("写入被拒: {:?}", response.status)),
                Err(error) => Err(format!("写入 stdin 失败: {error}")),
            };
        }
        let mut guard = self.stdin.lock().await;
        let Some(stdin) = guard.as_mut() else {
            return Err("stdin 已关闭".to_string());
        };
        stdin
            .write_all(chars.as_bytes())
            .await
            .map_err(|e| format!("写入 stdin 失败: {e}"))?;
        stdin
            .flush()
            .await
            .map_err(|e| format!("写入 stdin 失败: {e}"))
    }

    /// 终止会话：容器后端先杀容器内 pid，再收宿主侧客户端；本地后端直接杀子进程。
    pub async fn terminate(&self, interrupt: bool) {
        if let Some(remote) = &self.remote {
            if interrupt {
                let _ = remote
                    .client
                    .signal(&remote.process_id, ProcessSignal::Interrupt)
                    .await;
            }
            let _ = remote.client.terminate(&remote.process_id).await;
            self.finished.store(true, Ordering::SeqCst);
            return;
        }
        let pid = self.container_pid.load(Ordering::SeqCst);
        if let (Some(prefix), true) = (&self.kill_prefix, pid > 0) {
            let signal = if interrupt { "-INT" } else { "-KILL" };
            let mut command = Command::new(&prefix.program);
            command.args(&prefix.args);
            command.arg("kill");
            command.arg(signal);
            command.arg(pid.to_string());
            command
                .stdin(std::process::Stdio::null())
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null());
            if let Ok(mut killer) = command.spawn() {
                let _ = killer.wait().await;
            }
        }
        let mut guard = self.child.lock().await;
        if let Some(child) = guard.as_mut() {
            let _ = child.kill().await;
        }
        self.finished.store(true, Ordering::SeqCst);
    }

    fn push_output(&self, chunk: &[u8]) {
        if let Ok(mut buffer) = self.output.lock() {
            buffer.push(chunk);
        }
    }

    fn set_container_pid(&self, pid: u32) {
        self.container_pid.store(pid, Ordering::SeqCst);
    }
}

async fn start_remote(
    endpoint: &str,
    invocation: &Invocation,
    tty: bool,
) -> std::io::Result<RemoteProcess> {
    let client = ExecServerClient::connect_websocket(RemoteExecServerConnectArgs {
        websocket_url: endpoint.to_string(),
        client_name: "agentos-shell-tool".to_string(),
        connect_timeout: Duration::from_secs(10),
        initialize_timeout: Duration::from_secs(15),
        resume_session_id: None,
        http_client_factory: HttpClientFactory::new(OutboundProxyPolicy::ReqwestDefault),
    })
    .await
    .map_err(|error| std::io::Error::other(format!("连接执行器失败: {error}")))?;
    let cwd = invocation
        .cwd
        .as_deref()
        .ok_or_else(|| std::io::Error::other("sandbox_service 缺少工作目录"))?;
    let absolute = AbsolutePathBuf::try_from(std::path::PathBuf::from(cwd))
        .map_err(|error| std::io::Error::other(format!("工作目录不是绝对路径 {cwd}: {error}")))?;
    let cwd_uri = PathUri::from_abs_path(&absolute);
    // Windows 受限令牌档要执行器侧拉起提权/受限辅助二进制，本版尚未把该辅助链
    // 随插件分发落齐：先不携带 sandbox intent（执行器拒绝「无法强制的沙箱意图」），
    // 命令仍走执行器进程管理；沙箱强制在 B2 收口。POSIX 携带 workspace-write 意图，
    // 由执行器落 bwrap/seatbelt。
    #[cfg(windows)]
    let sandbox = None;
    #[cfg(not(windows))]
    let sandbox = Some(FileSystemSandboxContext::from_permission_profile(
        PermissionProfile::workspace_write(),
        cwd_uri.clone(),
    ));
    let mut argv = Vec::with_capacity(invocation.args.len() + 1);
    argv.push(invocation.program.clone());
    argv.extend(invocation.args.iter().cloned());
    let process_id = ProcessId::new(format!("shell-tool-{}", next_process_serial()));
    let env: HashMap<String, String> = std::env::vars().collect();
    let params = ExecParams {
        process_id: process_id.clone(),
        metadata: None,
        argv,
        cwd: cwd_uri,
        env_policy: None,
        shell_snapshot: None,
        env,
        tty,
        pipe_stdin: tty,
        arg0: None,
        sandbox,
        enforce_managed_network: false,
        managed_network: None,
        network_proxy: None,
    };
    client
        .exec(params)
        .await
        .map_err(|error| std::io::Error::other(format!("执行器启动进程失败: {error}")))?;
    Ok(RemoteProcess {
        client: Arc::new(client),
        process_id,
    })
}

fn next_process_serial() -> u64 {
    static NEXT: AtomicU64 = AtomicU64::new(1);
    NEXT.fetch_add(1, Ordering::Relaxed)
}

fn spawn_remote_reader(session: Arc<Session>) {
    let Some(remote) = session.remote.as_ref() else {
        return;
    };
    let client = Arc::clone(&remote.client);
    let process_id = remote.process_id.clone();
    tokio::spawn(async move {
        let mut after_seq: Option<u64> = None;
        loop {
            let response = client
                .read(ReadParams {
                    process_id: process_id.clone(),
                    after_seq,
                    max_bytes: None,
                    wait_ms: Some(200),
                })
                .await;
            match response {
                Ok(response) => {
                    for chunk in &response.chunks {
                        session.push_output(chunk.chunk.as_ref());
                    }
                    after_seq = Some(response.next_seq);
                    if response.exited {
                        // 退出标记可能与最后一段输出分帧到达：补一次非阻塞读把
                        // 尾部输出取净，再落完成态（否则 PowerShell 这类在退出时
                        // 才 flush stdout 的 shell 会丢最后一段）。
                        if let Ok(tail) = client
                            .read(ReadParams {
                                process_id: process_id.clone(),
                                after_seq,
                                max_bytes: None,
                                wait_ms: Some(0),
                            })
                            .await
                        {
                            for chunk in &tail.chunks {
                                session.push_output(chunk.chunk.as_ref());
                            }
                            after_seq = Some(tail.next_seq);
                        }
                        let code = response.exit_code.unwrap_or(-1);
                        session.exit_code.store(code, Ordering::SeqCst);
                        session.finished.store(true, Ordering::SeqCst);
                        break;
                    }
                }
                Err(error) => {
                    eprintln!("[shell_tool] 执行器读取失败: {error}");
                    session.finished.store(true, Ordering::SeqCst);
                    break;
                }
            }
        }
        session.readers_done.fetch_add(2, Ordering::SeqCst);
    });
}

async fn read_stream<R: AsyncRead + Unpin>(mut stream: R, session: Arc<Session>, probe: bool) {
    let mut probe_state = ProbeState::new(probe);
    let mut buffer = [0u8; 8192];
    loop {
        match stream.read(&mut buffer).await {
            Ok(0) => break,
            Ok(read) => {
                let (output, pid) = probe_state.filter(&buffer[..read]);
                if let Some(pid) = pid {
                    session.set_container_pid(pid);
                }
                if !output.is_empty() {
                    session.push_output(&output);
                }
            }
            Err(_) => break,
        }
    }
    session.readers_done.fetch_add(1, Ordering::SeqCst);
}

/// pid 探针过滤器：只处理首行；首行不是探针格式时原样吐出并停止探测。
struct ProbeState {
    active: bool,
    head: Vec<u8>,
}

impl ProbeState {
    fn new(active: bool) -> Self {
        Self {
            active,
            head: Vec::new(),
        }
    }

    fn filter(&mut self, chunk: &[u8]) -> (Vec<u8>, Option<u32>) {
        if !self.active {
            return (chunk.to_vec(), None);
        }
        self.head.extend_from_slice(chunk);
        let Some(position) = self.head.iter().position(|byte| *byte == b'\n') else {
            if self.head.len() > 4096 {
                self.active = false;
                return (std::mem::take(&mut self.head), None);
            }
            return (Vec::new(), None);
        };
        self.active = false;
        let line = self.head[..position].to_vec();
        let rest = self.head[position + 1..].to_vec();
        self.head.clear();
        let text = String::from_utf8_lossy(&line);
        if let Some(pid) = text
            .trim()
            .strip_prefix(PID_PROBE_PREFIX)
            .and_then(|v| v.parse::<u32>().ok())
        {
            return (rest, Some(pid));
        }
        let mut output = line;
        output.push(b'\n');
        output.extend_from_slice(&rest);
        (output, None)
    }
}

fn exit_code_of(status: ExitStatus) -> i32 {
    if let Some(code) = status.code() {
        return code;
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::ExitStatusExt;
        if let Some(signal) = status.signal() {
            return 128 + signal;
        }
    }
    -1
}

/// 会话登记表：并发上限 64，分配新 id 时清掉最旧的已结束会话。
#[derive(Default)]
pub struct SessionStore {
    inner: Mutex<StoreInner>,
}

#[derive(Default)]
struct StoreInner {
    sessions: BTreeMap<i64, Arc<Session>>,
    next_id: i64,
}

impl SessionStore {
    pub fn new() -> Self {
        Self {
            inner: Mutex::new(StoreInner {
                sessions: BTreeMap::new(),
                next_id: 1,
            }),
        }
    }

    pub fn allocate(&self) -> Option<i64> {
        let mut inner = self.inner.lock().ok()?;
        if inner.sessions.len() >= MAX_SESSIONS {
            let finished = inner
                .sessions
                .iter()
                .find(|(_, session)| session.finished.load(Ordering::SeqCst))
                .map(|(id, _)| *id);
            if let Some(id) = finished {
                inner.sessions.remove(&id);
            }
        }
        if inner.sessions.len() >= MAX_SESSIONS {
            return None;
        }
        let id = inner.next_id;
        inner.next_id += 1;
        Some(id)
    }

    pub fn insert(&self, session: Arc<Session>) {
        if let Ok(mut inner) = self.inner.lock() {
            inner.sessions.insert(session.id, session);
        }
    }

    pub fn get(&self, id: i64) -> Option<Arc<Session>> {
        self.inner.lock().ok()?.sessions.get(&id).cloned()
    }

    pub fn all(&self) -> Vec<Arc<Session>> {
        self.inner
            .lock()
            .map(|inner| inner.sessions.values().cloned().collect())
            .unwrap_or_default()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn probe_strips_pid_line_and_keeps_rest() {
        let mut probe = ProbeState::new(true);
        let (output, pid) = probe.filter(b"__AGENTOS_SHELL_PID__4242\nhello\n");
        assert_eq!(pid, Some(4242));
        assert_eq!(output, b"hello\n");
    }

    #[test]
    fn probe_passes_through_non_probe_first_line() {
        let mut probe = ProbeState::new(true);
        let (first, pid) = probe.filter(b"hello");
        assert_eq!(first, b"");
        assert_eq!(pid, None);
        let (second, pid) = probe.filter(b" world\nrest");
        assert_eq!(second, b"hello world\nrest");
        assert_eq!(pid, None);
    }

    #[test]
    fn probe_handles_split_pid_line() {
        let mut probe = ProbeState::new(true);
        let (first, pid) = probe.filter(b"__AGENTOS_SHELL_PID__");
        assert!(first.is_empty());
        assert_eq!(pid, None);
        let (second, pid) = probe.filter(b"99\nout");
        assert_eq!(pid, Some(99));
        assert_eq!(second, b"out");
    }

    #[test]
    fn store_evicts_finished_session_when_full() {
        let store = SessionStore::new();
        for id in 0..MAX_SESSIONS {
            store
                .inner
                .lock()
                .unwrap()
                .sessions
                .insert(id as i64, dummy_session(id as i64));
        }
        let first = store.get(0).unwrap();
        first.finished.store(true, Ordering::SeqCst);
        let id = store.allocate().expect("应当清出一个已结束会话");
        assert!(id > 0);
        assert!(store.get(0).is_none());
    }

    #[test]
    fn store_refuses_when_all_sessions_running() {
        let store = SessionStore::new();
        for id in 0..MAX_SESSIONS {
            store
                .inner
                .lock()
                .unwrap()
                .sessions
                .insert(id as i64, dummy_session(id as i64));
        }
        assert!(store.allocate().is_none());
    }

    fn dummy_session(id: i64) -> Arc<Session> {
        Session::detached_for_test(id, None)
    }
}
