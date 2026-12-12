//! 执行适配：shell 家族选择、命令包装、隔离后端 argv、工作目录映射。
//!
//! 语义照 Codex：显式 `shell` 优先；未给时按执行档选家族（`native-win` 走
//! pwsh → powershell → cmd，`linux-bash` 走 bash）；不做两种 shell 之间的
//! 命令翻译。后端包装与既有 Python `process_runtime` 逐例一致：
//! `host`、`docker`、`wsl_native`、`linux_native`；`mxc_native` 是一次性
//! 执行器请求协议，本版未接（B1 余项）。

use std::collections::HashSet;
use std::path::Path;

pub const PID_PROBE_PREFIX: &str = "__AGENTOS_SHELL_PID__";

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum BackendKind {
    Host,
    Docker,
    WslNative,
    LinuxNative,
    SandboxService,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Invocation {
    pub program: String,
    pub args: Vec<String>,
    pub cwd: Option<String>,
    /// 需要从 stdout 首行剥离 `__AGENTOS_SHELL_PID__<pid>` 探针。
    pub pid_probe: bool,
    /// 非空 = 经 Codex 执行器协议在该 WebSocket 地址执行，而非本地拉进程。
    pub remote_endpoint: Option<String>,
}

/// 容器内 pid 的杀灭前缀（`docker exec <cid>` / wsl 传输前缀）。
#[derive(Clone, Debug)]
pub struct KillPrefix {
    pub program: String,
    pub args: Vec<String>,
}

/// 按隔离后端给出杀灭容器内 pid 的命令前缀；本地/linux_native 无容器 pid。
pub fn kill_prefix(
    container_id: Option<&str>,
    exec_backend: Option<&serde_json::Value>,
) -> Option<KillPrefix> {
    let container_id = container_id?;
    match backend_kind(Some(container_id), exec_backend) {
        BackendKind::Docker => Some(KillPrefix {
            program: "docker".to_string(),
            args: vec!["exec".to_string(), container_id.to_string()],
        }),
        BackendKind::WslNative => {
            let backend = exec_backend.cloned().unwrap_or(serde_json::json!({}));
            let mut args = vec![
                "-d".to_string(),
                backend
                    .get("distro")
                    .and_then(|v| v.as_str())
                    .unwrap_or("Ubuntu")
                    .to_string(),
            ];
            if let Some(user) = backend
                .get("user")
                .and_then(|v| v.as_str())
                .filter(|u| !u.is_empty())
            {
                args.push("-u".to_string());
                args.push(user.to_string());
            }
            args.push("--exec".to_string());
            Some(KillPrefix {
                program: backend
                    .get("wsl_exe")
                    .and_then(|v| v.as_str())
                    .unwrap_or("wsl")
                    .to_string(),
                args,
            })
        }
        _ => None,
    }
}

/// 把隔离注入翻译成执行后端。
pub fn backend_kind(
    container_id: Option<&str>,
    exec_backend: Option<&serde_json::Value>,
) -> BackendKind {
    let backend = exec_backend
        .and_then(|v| v.get("backend"))
        .and_then(|v| v.as_str());
    match backend {
        Some("sandbox_service") if container_id.is_some() => BackendKind::SandboxService,
        Some("wsl_native") if container_id.is_some() => BackendKind::WslNative,
        Some("linux_native") if container_id.is_some() => BackendKind::LinuxNative,
        _ if container_id.is_some() => BackendKind::Docker,
        _ => BackendKind::Host,
    }
}

/// 按后端构造 argv。
///
/// - `command` 是 agent 给的命令原文；
/// - `container_workdir` 是 isolation_guard 注入的容器内工作目录；
/// - `is_windows` 只影响 host 后端的 shell 探测。
pub fn build_invocation(
    command: &str,
    shell: Option<&str>,
    login: bool,
    profile: Option<&str>,
    container_id: Option<&str>,
    exec_backend: Option<&serde_json::Value>,
    container_workdir: Option<&str>,
    workdir: Option<&str>,
    is_windows: bool,
) -> Result<Invocation, String> {
    match backend_kind(container_id, exec_backend) {
        BackendKind::SandboxService => {
            let endpoint = exec_backend
                .and_then(|value| value.get("endpoint"))
                .and_then(|value| value.as_str())
                .filter(|value| !value.is_empty())
                .ok_or_else(|| {
                    "sandbox_service 后端缺 endpoint（sandbox.endpoint 服务未提供）".to_string()
                })?
                .to_string();
            // 执行器侧的 Windows PowerShell stdout 捕获缺陷（B2 排查中）：
            // 未显式指定 shell 时沙箱路径先落 cmd（本地宿主路径仍按 native-win
            // 选 pwsh/powershell）。显式 shell 照用指定家族。
            #[cfg(windows)]
            let shell = shell.or(Some("cmd"));
            let shell = resolve_shell(shell, profile, is_windows)?;
            let mut invocation = host_invocation(command, &shell, login);
            invocation.cwd = workdir.or(container_workdir).map(str::to_string);
            invocation.remote_endpoint = Some(endpoint);
            Ok(invocation)
        }
        BackendKind::Host => {
            let shell = resolve_shell(shell, profile, is_windows)?;
            let mut invocation = host_invocation(command, &shell, login);
            invocation.cwd = workdir.map(str::to_string);
            Ok(invocation)
        }
        BackendKind::Docker => {
            let container_id = container_id.unwrap_or_default();
            let container_dir = container_workdir
                .filter(|w| w.starts_with('/'))
                .map(str::to_string)
                .or_else(|| workdir.filter(|w| w.starts_with('/')).map(str::to_string))
                .unwrap_or_else(|| "/workspace".to_string());
            let wrapped = container_wrapper(command, "sh", true);
            Ok(Invocation {
                program: "docker".to_string(),
                args: vec![
                    "exec".into(),
                    "-w".into(),
                    container_dir,
                    container_id.to_string(),
                    "sh".into(),
                    "-c".into(),
                    wrapped,
                ],
                cwd: None,
                pid_probe: true,
                remote_endpoint: None,
            })
        }
        BackendKind::WslNative => {
            let backend = exec_backend.cloned().unwrap_or(serde_json::json!({}));
            let container_id = container_id.unwrap_or_default();
            let container_dir = container_workdir.or(workdir);
            let mapped = map_wsl_workdir(&backend, container_dir);
            let mut args: Vec<String> = vec![
                backend
                    .get("wsl_exe")
                    .and_then(|v| v.as_str())
                    .unwrap_or("wsl")
                    .to_string(),
                "-d".into(),
                backend
                    .get("distro")
                    .and_then(|v| v.as_str())
                    .unwrap_or("Ubuntu")
                    .to_string(),
            ];
            if let Some(user) = backend
                .get("user")
                .and_then(|v| v.as_str())
                .filter(|u| !u.is_empty())
            {
                args.push("-u".into());
                args.push(user.to_string());
            }
            args.push("--cd".into());
            args.push(mapped);
            args.push("--exec".into());
            let runtime_env = wsl_runtime_env(&backend);
            if !runtime_env.is_empty() {
                args.push("env".into());
                args.extend(runtime_env);
            }
            if let Some(prefix) = backend.get("sandbox_cmd").and_then(|v| v.as_array()) {
                args.extend(prefix.iter().filter_map(|v| v.as_str()).map(str::to_string));
            }
            let _ = container_id;
            args.push("bash".into());
            args.push("-c".into());
            args.push(container_wrapper(command, "bash", true));
            Ok(Invocation {
                program: args.remove(0),
                args,
                cwd: None,
                pid_probe: true,
                remote_endpoint: None,
            })
        }
        BackendKind::LinuxNative => {
            let backend = exec_backend.cloned().unwrap_or(serde_json::json!({}));
            let mapped = map_linux_native_workdir(&backend, workdir.or(container_workdir));
            let mut args: Vec<String> = Vec::new();
            if let Some(prefix) = backend.get("sandbox_prefix").and_then(|v| v.as_array()) {
                args.extend(prefix.iter().filter_map(|v| v.as_str()).map(str::to_string));
            }
            args.push("--chdir".into());
            args.push(mapped);
            args.push("--".into());
            args.push("bash".into());
            args.push("-c".into());
            args.push(format!("set -o pipefail 2>/dev/null; {command}"));
            let program = args.remove(0);
            Ok(Invocation {
                program,
                args,
                cwd: None,
                pid_probe: false,
                remote_endpoint: None,
            })
        }
    }
}

fn host_invocation(command: &str, shell: &ShellChoice, login: bool) -> Invocation {
    // PowerShell 在管道模式下会把进度记录序列化成 CLIXML 写 stderr（`#< CLIXML`），
    // 混进合并输出会污染 agent 上下文。命令前置 SilentlyContinue 抑制进度记录，
    // 与 Codex 用 PTY 时的观感对齐。
    let ps_command = format!("$ProgressPreference='SilentlyContinue'; {command}");
    match shell {
        ShellChoice::Pwsh => Invocation {
            program: "pwsh".into(),
            args: vec![
                "-NoProfile".into(),
                "-NonInteractive".into(),
                "-EncodedCommand".into(),
                powershell_encoded(&ps_command),
            ],
            cwd: None,
            pid_probe: false,
            remote_endpoint: None,
        },
        ShellChoice::PowerShell => Invocation {
            program: "powershell".into(),
            args: vec![
                "-NoProfile".into(),
                "-NonInteractive".into(),
                "-EncodedCommand".into(),
                powershell_encoded(&ps_command),
            ],
            cwd: None,
            pid_probe: false,
            remote_endpoint: None,
        },
        ShellChoice::Cmd => Invocation {
            program: "cmd".into(),
            args: vec!["/d".into(), "/s".into(), "/c".into(), command.to_string()],
            cwd: None,
            pid_probe: false,
            remote_endpoint: None,
        },
        ShellChoice::Posix(name) => {
            let flag = if login { "-lc" } else { "-c" };
            Invocation {
                program: name.clone(),
                args: vec![flag.into(), command.to_string()],
                cwd: None,
                pid_probe: false,
                remote_endpoint: None,
            }
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum ShellChoice {
    Pwsh,
    PowerShell,
    Cmd,
    Posix(String),
}

fn resolve_shell(
    shell: Option<&str>,
    profile: Option<&str>,
    is_windows: bool,
) -> Result<ShellChoice, String> {
    let explicit = shell
        .map(|s| s.trim().to_ascii_lowercase())
        .filter(|s| !s.is_empty());
    match explicit.as_deref() {
        Some("pwsh") => Ok(ShellChoice::Pwsh),
        Some("powershell") | Some("powershell.exe") => Ok(ShellChoice::PowerShell),
        Some("cmd") => Ok(ShellChoice::Cmd),
        Some(name @ ("bash" | "zsh" | "sh")) => Ok(ShellChoice::Posix(name.to_string())),
        Some(other) => Err(format!(
            "不支持的 shell: {other}（可选 bash|zsh|sh|pwsh|powershell|cmd）"
        )),
        None => match profile {
            Some("native-win") => Ok(if which("pwsh").is_some() {
                ShellChoice::Pwsh
            } else if which("powershell").is_some() {
                ShellChoice::PowerShell
            } else {
                ShellChoice::Cmd
            }),
            Some("linux-bash") => Ok(ShellChoice::Posix("bash".into())),
            _ if is_windows => Ok(if which("pwsh").is_some() {
                ShellChoice::Pwsh
            } else if which("powershell").is_some() {
                ShellChoice::PowerShell
            } else {
                ShellChoice::Cmd
            }),
            _ => Ok(ShellChoice::Posix(if which("bash").is_some() {
                "bash".into()
            } else {
                "sh".into()
            })),
        },
    }
}

fn powershell_encoded(command: &str) -> String {
    use base64::Engine;
    let utf16: Vec<u8> = command
        .encode_utf16()
        .flat_map(|unit| unit.to_le_bytes())
        .collect();
    base64::engine::general_purpose::STANDARD.encode(utf16)
}

/// 容器/WSL 命令包装：先报 pid 再 exec，复合命令套内层 shell 保证控制操作符生效。
fn container_wrapper(command: &str, inner_shell: &str, probe_pid: bool) -> String {
    let probe = if probe_pid {
        format!("echo {PID_PROBE_PREFIX}$$; ")
    } else {
        String::new()
    };
    format!(
        "{probe}exec {inner_shell} -c {}",
        posix_quote(&format!("set -o pipefail 2>/dev/null; {command}"))
    )
}

/// POSIX 单引号引用（`'` → `'\''`）。
pub fn posix_quote(value: &str) -> String {
    format!("'{}'", value.replace('\'', "'\\''"))
}

fn map_wsl_workdir(backend: &serde_json::Value, workdir: Option<&str>) -> String {
    let workspace = backend
        .get("workspace_wsl")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let normalized = workdir.unwrap_or("").replace('\\', "/");
    if normalized.is_empty() || normalized == "/workspace" {
        return non_empty_or(workspace, "/workspace");
    }
    if let Some(rest) = normalized.strip_prefix("/workspace/") {
        return format!(
            "{}{}",
            non_empty_or(workspace, "/workspace"),
            format!("/{rest}")
        );
    }
    if let Some(index) = normalized.find("/mnt/") {
        return normalized[index..].to_string();
    }
    if normalized.starts_with('/') {
        normalized
    } else {
        non_empty_or(workspace, "/workspace")
    }
}

fn map_linux_native_workdir(backend: &serde_json::Value, workdir: Option<&str>) -> String {
    let workspace = backend
        .get("workspace")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let normalized = workdir.unwrap_or("").replace('\\', "/");
    if normalized.is_empty() || normalized == "/workspace" {
        return non_empty_or(workspace, "/workspace");
    }
    if let Some(rest) = normalized.strip_prefix("/workspace/") {
        return format!(
            "{}{}",
            non_empty_or(workspace, "/workspace"),
            format!("/{rest}")
        );
    }
    if normalized.starts_with('/') {
        normalized
    } else {
        non_empty_or(workspace, "/workspace")
    }
}

fn wsl_runtime_env(backend: &serde_json::Value) -> Vec<String> {
    let workspace = backend
        .get("workspace_wsl")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    if workspace.is_empty() {
        return Vec::new();
    }
    let runtime = format!("{}/.task_runtime", workspace.trim_end_matches('/'));
    vec![
        format!("XDG_CACHE_HOME={runtime}/cache"),
        format!("npm_config_cache={runtime}/npm-cache"),
        format!("PYTHONUSERBASE={runtime}/pyuser"),
    ]
}

fn non_empty_or(value: &str, fallback: &str) -> String {
    if value.is_empty() {
        fallback.to_string()
    } else {
        value.to_string()
    }
}

/// PATH×PATHEXT 探测（Windows）或 PATH 探测（Unix）。
pub fn which(program: &str) -> Option<String> {
    let path = std::env::var_os("PATH")?;
    if cfg!(windows) {
        let pathext = std::env::var("PATHEXT").unwrap_or_else(|_| ".COM;.EXE;.BAT;.CMD".into());
        let exts: Vec<String> = pathext
            .split(';')
            .filter(|s| !s.is_empty())
            .map(|s| s.to_ascii_lowercase())
            .collect();
        let has_ext = program
            .rsplit('.')
            .next()
            .map(|e| exts.contains(&format!(".{}", e.to_ascii_lowercase())))
            .unwrap_or(false);
        for dir in std::env::split_paths(&path) {
            let mut candidates: Vec<String> = Vec::new();
            if has_ext || program.contains('.') {
                candidates.push(program.to_string());
            }
            for ext in &exts {
                candidates.push(format!("{program}{ext}"));
            }
            let mut seen = HashSet::new();
            for candidate in candidates {
                if !seen.insert(candidate.clone()) {
                    continue;
                }
                let full = dir.join(&candidate);
                if full.is_file() {
                    return Some(full.to_string_lossy().into_owned());
                }
            }
        }
        None
    } else {
        for dir in std::env::split_paths(&path) {
            let full = Path::new(&dir).join(program);
            if full.is_file() {
                return Some(full.to_string_lossy().into_owned());
            }
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn backend(value: serde_json::Value) -> serde_json::Value {
        value
    }

    #[test]
    fn host_posix_wraps_with_requested_shell() {
        let invocation = build_invocation(
            "echo hi",
            Some("bash"),
            true,
            None,
            None,
            None,
            None,
            Some("/tmp"),
            false,
        )
        .unwrap();
        assert_eq!(invocation.program, "bash");
        assert_eq!(invocation.args, vec!["-lc", "echo hi"]);
        assert_eq!(invocation.cwd.as_deref(), Some("/tmp"));
        assert!(!invocation.pid_probe);
    }

    #[test]
    fn host_native_win_prefers_powershell_when_available() {
        let invocation = build_invocation(
            "Write-Output hi",
            None,
            false,
            Some("native-win"),
            None,
            None,
            None,
            None,
            true,
        )
        .unwrap();
        assert!(matches!(
            invocation.program.as_str(),
            "pwsh" | "powershell" | "cmd"
        ));
        if invocation.program != "cmd" {
            assert_eq!(invocation.args[0], "-NoProfile");
            assert_eq!(invocation.args[1], "-NonInteractive");
            assert_eq!(invocation.args[2], "-EncodedCommand");
        }
    }

    #[test]
    fn powershell_encoded_round_trips_utf16le() {
        use base64::Engine;
        let encoded = powershell_encoded("echo 中文");
        let bytes = base64::engine::general_purpose::STANDARD
            .decode(encoded)
            .unwrap();
        let units: Vec<u16> = bytes
            .chunks_exact(2)
            .map(|pair| u16::from_le_bytes([pair[0], pair[1]]))
            .collect();
        assert_eq!(String::from_utf16(&units).unwrap(), "echo 中文");
    }

    #[test]
    fn docker_backend_uses_container_workdir_and_pid_probe() {
        let invocation = build_invocation(
            "pwd",
            None,
            false,
            Some("linux-bash"),
            Some("cid-1"),
            None,
            None,
            None,
            false,
        )
        .unwrap();
        assert_eq!(invocation.program, "docker");
        assert_eq!(invocation.args[0], "exec");
        assert_eq!(invocation.args[1], "-w");
        assert_eq!(invocation.args[2], "/workspace");
        assert_eq!(invocation.args[3], "cid-1");
        assert_eq!(invocation.args[4], "sh");
        assert!(invocation.pid_probe);
        assert!(invocation.args[6].starts_with("echo __AGENTOS_SHELL_PID__$$; exec sh -c "));
    }

    #[test]
    fn docker_backend_keeps_posix_container_workdir() {
        let invocation = build_invocation(
            "pwd",
            None,
            false,
            None,
            Some("cid-1"),
            None,
            Some("/workspace/sub"),
            Some("D:/host/path"),
            false,
        )
        .unwrap();
        assert_eq!(invocation.args[2], "/workspace/sub");
    }

    #[test]
    fn wsl_backend_maps_workspace_and_injects_runtime_env() {
        let exec_backend = backend(serde_json::json!({
            "backend": "wsl_native",
            "distro": "Ubuntu-24.04",
            "user": "dev",
            "workspace_wsl": "/home/dev/ws",
            "sandbox_cmd": ["bwrap", "--ro-bind", "/", "/"]
        }));
        let invocation = build_invocation(
            "pwd",
            None,
            false,
            None,
            Some("cid-1"),
            Some(&exec_backend),
            Some("/workspace/sub"),
            None,
            false,
        )
        .unwrap();
        assert_eq!(invocation.program, "wsl");
        assert_eq!(invocation.args[0], "-d");
        assert_eq!(invocation.args[1], "Ubuntu-24.04");
        assert!(invocation.args.contains(&"-u".to_string()));
        assert!(invocation.args.contains(&"/home/dev/ws/sub".to_string()));
        assert!(invocation
            .args
            .contains(&"XDG_CACHE_HOME=/home/dev/ws/.task_runtime/cache".to_string()));
        assert!(invocation.args.contains(&"bwrap".to_string()));
        assert_eq!(
            invocation.args.last().map(String::as_str),
            Some(container_wrapper("pwd", "bash", true).as_str())
        );
    }

    #[test]
    fn linux_native_uses_sandbox_prefix_without_pid_probe() {
        let exec_backend = backend(serde_json::json!({
            "backend": "linux_native",
            "workspace": "/home/u/ws",
            "sandbox_prefix": ["bwrap", "--ro-bind", "/", "/"]
        }));
        let invocation = build_invocation(
            "pwd",
            None,
            false,
            None,
            Some("cid-1"),
            Some(&exec_backend),
            Some("/workspace"),
            None,
            false,
        )
        .unwrap();
        assert_eq!(invocation.program, "bwrap");
        assert!(invocation.args.contains(&"--chdir".to_string()));
        assert!(invocation.args.contains(&"/home/u/ws".to_string()));
        assert!(!invocation.pid_probe);
        assert!(!invocation.args.iter().any(|a| a.contains(PID_PROBE_PREFIX)));
    }

    #[test]
    fn sandbox_service_backend_builds_remote_invocation() {
        let exec_backend = serde_json::json!({
            "backend": "sandbox_service",
            "endpoint": "ws://127.0.0.1:5555"
        });
        let invocation = build_invocation(
            "pwd",
            Some("bash"),
            false,
            None,
            Some("env-1"),
            Some(&exec_backend),
            Some("/workspace"),
            None,
            false,
        )
        .unwrap();
        assert_eq!(
            invocation.remote_endpoint.as_deref(),
            Some("ws://127.0.0.1:5555")
        );
        assert_eq!(invocation.program, "bash");
        assert_eq!(invocation.cwd.as_deref(), Some("/workspace"));
        assert!(!invocation.pid_probe);
    }

    #[test]
    fn sandbox_service_backend_requires_endpoint() {
        let exec_backend = serde_json::json!({"backend": "sandbox_service"});
        let error = build_invocation(
            "pwd",
            None,
            false,
            None,
            Some("env-1"),
            Some(&exec_backend),
            None,
            None,
            false,
        )
        .unwrap_err();
        assert!(error.contains("缺 endpoint"));
    }

    #[test]
    fn unknown_shell_is_rejected() {
        let error = build_invocation(
            "x",
            Some("fish"),
            false,
            None,
            None,
            None,
            None,
            None,
            false,
        )
        .unwrap_err();
        assert!(error.contains("不支持的 shell"));
    }

    #[test]
    fn posix_quote_escapes_single_quotes() {
        assert_eq!(posix_quote("it's"), "'it'\\''s'");
    }
}
