// @feature: FP-0.2.一 插件协议（发现面） | @ci: rust-test
//! G2 声明↔实现对照 CLI——内核检测模块的裁剪编译出料（工单 4ae21449 刀③）。
//!
//! 检测逻辑**零复刻**：对照函数（[`verify::declared_with_services`] /
//! [`verify::parse_actual_tools`] / [`verify::compare_tools`]）与内核 G2 注册闸
//! 是同一份 Rust 真源；spawn 走 [`agentos_mcp::client::McpClient`] stdio 传输
//! （与内核同一层）。开发期单插件随手验 / 打包链首全量预检（release_all.sh
//! preflight）都跑本 CLI——"打包先经 G2 检测"的落地件。
//!
//! 判定语义与内核 `g2_verify_and_sanitize` 同律（ADR 2026-11-18 分档）：
//! - `Missing` / `SchemaMismatch`（剥 description/title 后不等）→ `VIOLATION`
//!   行，exit 1——装机 G2 必拒注册；
//! - `Undeclared` / `DescriptiveDrift` → `NOTE` 行留痕不阻断；
//! - 非 sidecar / 无 tools+services 声明 → 跳过（与内核适用面同判）；
//! - spawn/tools-list 失败 → `OBSERVE-FAIL` 行计数（内核"观测失败≠判定失败"
//!   同语义，不阻断；summary 显数，环境缺 venv 时按行修环境）。
//!
//! 冒烟（smoke:true 工具样例调用）与配置注入属内核运行面，本 CLI 不做——
//! 只做声明对照。
//!
//! 用法：
//! ```text
//!   g2check --plugin <插件目录|插件id> [--plugin ...]   # 开发期随手验
//!   g2check --scan-root <plugins根>                     # 打包链首全量预检
//!   （可选）--timeout-secs N（默认 20）
//! ```
//! 裸 id 按 `<cwd>/plugins/shared/<id>` 解析；scan-root 展开 `<root>/shared/*`。

use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::Duration;

use agentos_core::traits::{HostType, PluginManifest};
use agentos_invoker::verify::{
    compare_tools, declared_with_services, parse_actual_tools, VerifyMismatch,
};
use agentos_mcp::client::McpClient;

fn main() -> ExitCode {
    let args = match parse_args(std::env::args().skip(1).collect()) {
        Ok(a) => a,
        Err(msg) => {
            eprintln!(
                "g2check: {msg}\n用法见模块 docstring（--plugin <目录|id> / --scan-root <根>）"
            );
            return ExitCode::from(2);
        }
    };
    let runtime = tokio::runtime::Runtime::new().expect("tokio runtime");
    let mut violations = 0usize;
    let mut notes = 0usize;
    let mut observe_fails = 0usize;
    let mut checked = 0usize;
    let mut skipped = 0usize;
    for dir in &args.plugin_dirs {
        let verdict = runtime.block_on(verify_one(dir, args.timeout_secs));
        for line in &verdict.lines {
            println!("{line}");
        }
        match verdict.kind {
            VerdictKind::Skipped => skipped += 1,
            VerdictKind::ObserveFail => observe_fails += 1,
            VerdictKind::Checked => {
                checked += 1;
                violations += verdict.violations;
                notes += verdict.notes;
            }
        }
    }
    println!(
        "g2check: checked={checked} skipped={skipped} observe_fail={observe_fails} \
         violations={violations} notes={notes}"
    );
    if violations > 0 {
        eprintln!("g2check: 结构性漂移——装机 G2 必拒注册（修复须双面同改，富面/正确面胜出）");
        return ExitCode::from(1);
    }
    ExitCode::SUCCESS
}

struct Args {
    plugin_dirs: Vec<PathBuf>,
    timeout_secs: u64,
}

fn parse_args(argv: Vec<String>) -> Result<Args, String> {
    let mut plugin_dirs: Vec<PathBuf> = Vec::new();
    let mut scan_root: Option<PathBuf> = None;
    let mut timeout_secs = 20u64;
    let mut it = argv.into_iter();
    while let Some(arg) = it.next() {
        match arg.as_str() {
            "--plugin" => {
                let v = it.next().ok_or("--plugin 缺值")?;
                let p = PathBuf::from(&v);
                if p.is_dir() {
                    plugin_dirs.push(p);
                } else {
                    // 裸 id：按 cwd 相对 plugins/shared/<id> 解析（仓根调用形态）
                    let bare = PathBuf::from("plugins").join("shared").join(&v);
                    if bare.is_dir() {
                        plugin_dirs.push(bare);
                    } else {
                        return Err(format!(
                            "--plugin {v}: 目录不存在（既非路径也非 plugins/shared/<id>）"
                        ));
                    }
                }
            }
            "--scan-root" => {
                let v = it.next().ok_or("--scan-root 缺值")?;
                scan_root = Some(PathBuf::from(v));
            }
            "--timeout-secs" => {
                let v = it.next().ok_or("--timeout-secs 缺值")?;
                timeout_secs = v.parse().map_err(|_| "--timeout-secs 需正整数")?;
            }
            _ => return Err(format!("未知参数: {arg}")),
        }
    }
    if let Some(root) = scan_root {
        let mut dirs: Vec<PathBuf> = std::fs::read_dir(root.join("shared"))
            .map_err(|e| format!("scan-root shared/ 不可读: {e}"))?
            .filter_map(|e| e.ok().map(|e| e.path()))
            .filter(|p| p.join("plugin.json").is_file())
            .collect();
        dirs.sort();
        plugin_dirs.extend(dirs);
    }
    if plugin_dirs.is_empty() {
        return Err("未指定插件（--plugin <目录|id> 或 --scan-root <plugins根>）".into());
    }
    Ok(Args {
        plugin_dirs,
        timeout_secs,
    })
}

#[derive(Debug, PartialEq)]
enum VerdictKind {
    Checked,
    Skipped,
    ObserveFail,
}

struct PluginVerdict {
    kind: VerdictKind,
    violations: usize,
    notes: usize,
    lines: Vec<String>,
}

/// 单插件验证：manifest 解析 → 适用面判定 → stdio spawn + tools/list → 内核
/// 真函数对照 → 分档行。spawn/观测失败按内核"观测失败≠判定失败"语义落
/// [`VerdictKind::ObserveFail`]，不阻断。
async fn verify_one(plugin_dir: &Path, timeout_secs: u64) -> PluginVerdict {
    let id = plugin_dir
        .file_name()
        .map(|s| s.to_string_lossy().to_string())
        .unwrap_or_else(|| plugin_dir.display().to_string());
    let mut lines = Vec::new();
    let manifest_src = match std::fs::read_to_string(plugin_dir.join("plugin.json")) {
        Ok(s) => s,
        Err(e) => {
            lines.push(format!("VIOLATION: plugin={id} plugin.json 不可读: {e}"));
            return PluginVerdict {
                kind: VerdictKind::Checked,
                violations: 1,
                notes: 0,
                lines,
            };
        }
    };
    let manifest: PluginManifest = match serde_json::from_str(&manifest_src) {
        Ok(m) => m,
        Err(e) => {
            // 坏 manifest 装机发现面直接跳过（连"跳过"都无人知晓）——比漂移更糟
            lines.push(format!("VIOLATION: plugin={id} plugin.json 不可解析: {e}"));
            return PluginVerdict {
                kind: VerdictKind::Checked,
                violations: 1,
                notes: 0,
                lines,
            };
        }
    };
    // 适用面 = g2_verify_and_sanitize 同判：仅 sidecar 且声明 tools/services
    if manifest.host_type != HostType::Sidecar
        || (manifest.capabilities.tools.is_empty() && manifest.capabilities.services.is_empty())
    {
        return PluginVerdict {
            kind: VerdictKind::Skipped,
            violations: 0,
            notes: 0,
            lines,
        };
    }
    let Some(entry) = parse_entry_command(plugin_dir, &manifest.entry) else {
        return PluginVerdict {
            kind: VerdictKind::Skipped,
            violations: 0,
            notes: 0,
            lines: vec![format!(
                "NOTE: plugin={id} entry 无法解析为可拉起命令，跳过: {}",
                manifest.entry
            )],
        };
    };
    let python_entry = matches!(entry, EntryCommand::Python { .. });
    let (cmd, spawn_args) = match entry {
        EntryCommand::Python { command, args } | EntryCommand::Binary { command, args } => {
            (command, args)
        }
    };

    let observed = tokio::time::timeout(Duration::from_secs(timeout_secs), async {
        let mut client = McpClient::new_stdio(cmd.clone(), spawn_args.clone())
            .with_working_dir(plugin_dir.to_path_buf())
            .with_plugin_id(manifest.id.clone());
        if python_entry {
            if let Some(sdk) = sdk_src_for(plugin_dir) {
                client = client.with_extra_env(vec![(
                    "PYTHONPATH".to_string(),
                    sdk.to_string_lossy().to_string(),
                )]);
            }
        }
        client.connect().await.map_err(|e| e.to_string())?;
        client
            .initialize(&serde_json::json!({}))
            .await
            .map_err(|e| e.to_string())?;
        let raw = client.list_tools().await.map_err(|e| e.to_string())?;
        let _ = client.kill().await;
        Ok::<serde_json::Value, String>(raw)
    })
    .await;
    let raw = match observed {
        Ok(Ok(raw)) => raw,
        Ok(Err(e)) => {
            return PluginVerdict {
                kind: VerdictKind::ObserveFail,
                violations: 0,
                notes: 0,
                lines: vec![format!("OBSERVE-FAIL: plugin={id} {e}")],
            };
        }
        Err(_) => {
            return PluginVerdict {
                kind: VerdictKind::ObserveFail,
                violations: 0,
                notes: 0,
                lines: vec![format!(
                    "OBSERVE-FAIL: plugin={id} 超时（{timeout_secs}s）——环境供给/首启慢属非判定失败"
                )],
            };
        }
    };

    let (actual, malformed) = parse_actual_tools(&raw);
    if malformed > 0 {
        lines.push(format!(
            "NOTE: plugin={id} tools/list 含 {malformed} 条坏条目（缺 name/非数组）"
        ));
    }
    let declared = declared_with_services(&manifest);
    let mut violations = 0usize;
    let mut notes = 0usize;
    for m in compare_tools(&declared, &actual) {
        match m {
            VerifyMismatch::Missing { name } => {
                violations += 1;
                lines.push(format!(
                    "VIOLATION: plugin={id} {name} Missing（声明有实现无——装机拒注册）"
                ));
            }
            VerifyMismatch::SchemaMismatch {
                name,
                declared,
                actual,
            } => {
                violations += 1;
                lines.push(format!(
                    "VIOLATION: plugin={id} {name} SchemaMismatch（结构性，装机拒注册）\n  declared: {}\n  actual:   {}",
                    compact(&declared),
                    compact(&actual),
                ));
            }
            VerifyMismatch::Undeclared { name } => {
                notes += 1;
                lines.push(format!(
                    "NOTE: plugin={id} {name} Undeclared（实际有声明无，不拒绝）"
                ));
            }
            VerifyMismatch::DescriptiveDrift {
                name,
                declared,
                actual,
            } => {
                notes += 1;
                lines.push(format!(
                    "NOTE: plugin={id} {name} DescriptiveDrift（仅描述性差异，不拒绝）\n  declared: {}\n  actual:   {}",
                    compact(&declared),
                    compact(&actual),
                ));
            }
        }
    }
    PluginVerdict {
        kind: VerdictKind::Checked,
        violations,
        notes,
        lines,
    }
}

/// entry 形态：仅裸 python（`python server.py` / `python3 xxx.py`）可独立
/// spawn——非 python 形态（native dll / 对象 entry）返回 None 跳过。
/// 裸 python 判定与 invoker::venv::is_plain_python_command 同律。
/// 入口解析：Python 解释器形态与二进制形态都归一为可直接拉起的命令。
/// 二进制只认绝对路径或插件目录内命中（与内核 `resolve_binary_entry` 同侧）；
/// 插件目录内找不到的相对入口视为不可校验，跳过而非假绿。
#[derive(Debug)]
enum EntryCommand {
    Python { command: String, args: Vec<String> },
    Binary { command: String, args: Vec<String> },
}

fn parse_entry_command(plugin_dir: &Path, entry: &str) -> Option<EntryCommand> {
    if let Some((cmd, args)) = parse_python_entry(entry) {
        return Some(EntryCommand::Python {
            command: resolve_interpreter(plugin_dir, &cmd),
            args,
        });
    }
    let mut tokens = entry.split_whitespace();
    let cmd = tokens.next()?;
    if cmd.is_empty() || cmd == "mcp:external" {
        return None;
    }
    let args: Vec<String> = tokens.map(String::from).collect();
    let path = Path::new(cmd);
    let candidate = if path.is_absolute() {
        path.to_path_buf()
    } else {
        plugin_dir.join(path)
    };
    if !candidate.is_file() {
        return None;
    }
    Some(EntryCommand::Binary {
        command: candidate.to_string_lossy().into_owned(),
        args,
    })
}

fn parse_python_entry(entry: &str) -> Option<(String, Vec<String>)> {
    let mut tokens = entry.split_whitespace();
    let cmd = tokens.next()?;
    if cmd.contains('\\') || cmd.contains('/') {
        return None;
    }
    let lower = cmd.to_ascii_lowercase();
    let name = lower
        .strip_suffix(".exe")
        .or_else(|| lower.strip_suffix(".bat"))
        .or_else(|| lower.strip_suffix(".cmd"))
        .unwrap_or(&lower);
    if !matches!(name, "python" | "python3") {
        return None;
    }
    Some((cmd.to_string(), tokens.map(String::from).collect()))
}

/// 解释器解析：插件自带 .venv 优先（Windows Scripts / Unix bin），否则裸命令
/// 交 PATH。venv 跳板原样跑（invoker/venv.rs 恒等透传契约，禁换真身）。
fn resolve_interpreter(plugin_dir: &Path, cmd: &str) -> String {
    let venv_python = if cfg!(windows) {
        plugin_dir.join(".venv").join("Scripts").join("python.exe")
    } else {
        plugin_dir.join(".venv").join("bin").join("python")
    };
    if venv_python.is_file() {
        return venv_python.to_string_lossy().to_string();
    }
    cmd.to_string()
}

/// SDK 源码路径：`<plugins根>/sdk/src`（agentos_plugin_sdk 包），经 PYTHONPATH
/// 供裸 python spawn 导入——与内核 spawn 的 PYTHONPATH 注入同律
/// （McpClient::with_extra_env 注释即此用法）。
fn sdk_src_for(plugin_dir: &Path) -> Option<PathBuf> {
    let root = plugin_dir.parent()?.parent()?; // <root>/shared/<id> → <root>
    let sdk = root.join("sdk").join("src");
    sdk.is_dir().then_some(sdk)
}

fn compact(v: &serde_json::Value) -> String {
    let s = serde_json::to_string(v).unwrap_or_default();
    if s.chars().count() > 200 {
        let cut: String = s.chars().take(200).collect();
        format!("{cut}…")
    } else {
        s
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn python_entry_parsed_and_non_python_rejected() {
        assert_eq!(
            parse_python_entry("python server.py"),
            Some(("python".into(), vec!["server.py".into()]))
        );
        assert_eq!(
            parse_python_entry("python3 -m pkg.server"),
            Some(("python3".into(), vec!["-m".into(), "pkg.server".into()]))
        );
        // 裸 python 判定不含路径分隔符（绝对路径 entry 是刻意选择）
        assert_eq!(parse_python_entry("C:/x/python.exe server.py"), None);
        assert_eq!(parse_python_entry("pipeline_tool_core_native.dll"), None);
        assert_eq!(parse_python_entry(""), None);
    }

    #[test]
    fn interpreter_prefers_plugin_venv() {
        let tmp = std::env::temp_dir().join("g2check_venv_test");
        let py_rel = if cfg!(windows) {
            Path::new(".venv").join("Scripts").join("python.exe")
        } else {
            Path::new(".venv").join("bin").join("python")
        };
        let full = tmp.join(&py_rel);
        std::fs::create_dir_all(full.parent().unwrap()).unwrap();
        std::fs::write(&full, b"").unwrap();
        assert_eq!(
            resolve_interpreter(&tmp, "python"),
            full.to_string_lossy().to_string()
        );
        let bare_dir = std::env::temp_dir().join("g2check_no_venv_test");
        std::fs::create_dir_all(&bare_dir).unwrap();
        assert_eq!(resolve_interpreter(&bare_dir, "python"), "python");
    }

    #[test]
    fn binary_entry_resolved_from_plugin_dir() {
        let dir = std::env::temp_dir().join("g2check_binary_entry_test");
        std::fs::create_dir_all(dir.join("bin")).unwrap();
        let entry_file = dir.join("bin").join("probe_tool");
        std::fs::write(&entry_file, b"").unwrap();
        let parsed = parse_entry_command(&dir, "bin/probe_tool --flag value");
        match parsed {
            Some(EntryCommand::Binary { command, args }) => {
                assert_eq!(Path::new(&command), entry_file.as_path());
                assert_eq!(args, vec!["--flag".to_string(), "value".to_string()]);
            }
            other => panic!("应解析为二进制入口，实际 {other:?}"),
        }
        // 插件目录内找不到的相对入口 → 不可校验（跳过，不假绿）
        assert!(parse_entry_command(&dir, "bin/missing_tool").is_none());
        // external MCP 占位与绝对路径不存在 → None
        assert!(parse_entry_command(&dir, "mcp:external").is_none());
        assert!(parse_entry_command(&dir, "/definitely/missing/entry").is_none());
    }

    #[test]
    fn python_entry_keeps_interpreter_resolution() {
        let dir = std::env::temp_dir().join("g2check_python_entry_test");
        std::fs::create_dir_all(&dir).unwrap();
        match parse_entry_command(&dir, "python server.py") {
            Some(EntryCommand::Python { command, args }) => {
                assert_eq!(command, "python");
                assert_eq!(args, vec!["server.py".to_string()]);
            }
            other => panic!("应解析为 Python 入口，实际 {other:?}"),
        }
    }

    #[test]
    fn sdk_src_inferred_from_layout() {
        // <root>/shared/<id> → <root>/sdk/src（存在性守卫内，须真实临时布局）
        let root = std::env::temp_dir().join("g2check_sdk_layout_test");
        std::fs::create_dir_all(root.join("sdk").join("src")).unwrap();
        std::fs::create_dir_all(root.join("shared").join("x")).unwrap();
        let plugin_dir = root.join("shared").join("x");
        let got = sdk_src_for(&plugin_dir);
        assert_eq!(got, Some(root.join("sdk").join("src")));
        // 非两层父布局（如直接传 shared/ 上层）→ None
        assert_eq!(sdk_src_for(&root), None);
    }
}
