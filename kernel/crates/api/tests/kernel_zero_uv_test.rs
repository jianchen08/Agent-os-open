// @feature: FP-0.2.一 插件协议 venv 供给归层 uv 插件（刀2 内核检查化硬门） | @ci: rust-test
//! 内核 uv 进程调用零残留断言（刀2 验收硬门）。
//!
//! 内核 venv 构建路径退役（ADR 2026-11-28-plugin-uv-provision-decouple-kernel
//! 决策 D2）：venv 供给唯一主体 = uv_provision 插件（刀1），内核只保留
//! 「venv 解释器可用性检查」。本测试把任务书硬门
//! `grep -rn "uv" kernel/crates/api/src/venv_provision.rs` 检查化：
//! ① `venv_provision.rs` 不在位（整体退役，无文件级残留面）；
//! ② `kernel/crates/**/*.rs` 注释剥离后零 uv 进程调用字面量
//!    （`Command` spawn uv / `uv.exe` / uv 专属 env 注入）。
//!
//! 禁令边界：只禁**进程调用面**字面量。用户指引文案（invoker 修复指引中的
//! `uv venv ...` 命令建议）与注释/文档提及属契约叙述，不在禁令内——注释在
//! 扫描前剥离。已注明的扫描器局限：raw string（`r#"…"#`）按普通字符串处理
//! （仓内现状无含禁令词的 raw string）；与 env 键登记门禁
//! （scripts/check_env_key_registry.py）同类的保守漏报方向，永不误红。

use std::collections::VecDeque;
use std::path::{Path, PathBuf};

/// uv 进程调用面禁令字面量（非注释代码中不得出现）。
/// 锁定类：spawn uv（`Command::new("uv")` 及 const 包装形态）、`uv.exe`
/// 直接拉起、`UV_PROJECT_ENVIRONMENT`（uv 专属 env 注入，构建路径唯一消费面）。
const FORBIDDEN: &[&str] = &[
    "Command::new(\"uv\")",
    "Command::new(UV_",
    "uv.exe",
    "UV_PROJECT_ENVIRONMENT",
];

/// kernel/ 根（CARGO_MANIFEST_DIR = kernel/crates/api）。
fn kernel_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../")
        .canonicalize()
        .expect("kernel 根必在")
}

/// 收集 kernel/crates 下全部 .rs 源文件（src + tests），排除本断言文件自身
/// （禁令模式以代码字面量形态存在于本文件，自匹配=自指假红）。
fn collect_rs_sources() -> Vec<PathBuf> {
    let self_path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests/kernel_zero_uv_test.rs")
        .canonicalize()
        .expect("本测试文件必在");
    let mut out = Vec::new();
    let mut queue = VecDeque::new();
    queue.push_back(kernel_root().join("crates"));
    while let Some(dir) = queue.pop_front() {
        let entries = match std::fs::read_dir(&dir) {
            Ok(e) => e,
            Err(_) => continue,
        };
        for entry in entries.flatten() {
            let path = entry.path();
            if path.is_dir() {
                queue.push_back(path);
            } else if path.extension().is_some_and(|ext| ext == "rs") {
                let canonical = path.canonicalize().unwrap_or(path);
                if canonical != self_path {
                    out.push(canonical);
                }
            }
        }
    }
    out.sort();
    out
}

/// 注释剥离（保守状态机）：`//` 行注释（含 `///` doc）与 `/* */` 块注释整体
/// 移除；字符串字面量内的 `//` 与 `'` char 字面量内的引号不触发注释态；
/// `'` 后非转义且非立闭形态按 lifetime 处理（不改变状态）。
fn strip_comments(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut chars = text.chars().peekable();
    let mut in_string = false;
    let mut in_line_comment = false;
    let mut in_block_comment = 0usize; // 嵌套深度（Rust 块注释可嵌套）
    while let Some(c) = chars.next() {
        if in_line_comment {
            if c == '\n' {
                in_line_comment = false;
                out.push(c);
            }
            continue;
        }
        if in_block_comment > 0 {
            if c == '*' && chars.peek() == Some(&'/') {
                chars.next();
                in_block_comment -= 1;
            } else if c == '/' && chars.peek() == Some(&'*') {
                chars.next();
                in_block_comment += 1;
            }
            continue;
        }
        if in_string {
            if c == '\\' {
                chars.next(); // 跳过转义任一字符
            } else if c == '"' {
                in_string = false;
            }
            out.push(c);
            continue;
        }
        match c {
            '"' => {
                in_string = true;
                out.push(c);
            }
            '\'' => {
                // char 字面量（含 '\n'/'\\' 转义与 '"'" 形态）vs lifetime：
                // 立闭（xy'）或转义（\x…'）形态消费整个字面量；其余按
                // lifetime 透传单引号（不进任何字面量态）。
                let next1 = chars.peek().copied();
                let is_char = match next1 {
                    Some('\\') => true,
                    Some(_) => {
                        // 向前看两格：第二格是闭引号 → char 字面量
                        let mut iter = chars.clone();
                        iter.next();
                        iter.peek() == Some(&'\'')
                    }
                    None => false,
                };
                if is_char {
                    out.push(c);
                    if next1 == Some('\\') {
                        out.push(chars.next().unwrap()); // 转义符
                        if let Some(esc) = chars.next() {
                            out.push(esc); // 被转义字符
                        }
                    } else if let Some(lit) = chars.next() {
                        out.push(lit); // 字面字符
                    }
                    // 闭引号
                    if let Some(q) = chars.next() {
                        out.push(q);
                    }
                } else {
                    out.push(c);
                }
            }
            '/' if chars.peek() == Some(&'/') => {
                chars.next();
                in_line_comment = true;
            }
            '/' if chars.peek() == Some(&'*') => {
                chars.next();
                in_block_comment += 1;
            }
            _ => out.push(c),
        }
    }
    out
}

/// ① venv_provision.rs 不在位（整体退役——文件级残留面归零）。
#[test]
fn venv_provision_module_is_retired() {
    let retired = kernel_root().join("crates/api/src/venv_provision.rs");
    assert!(
        !retired.exists(),
        "venv_provision.rs 必须整体退役（内核构建路径已归 uv_provision 插件），实存: {}",
        retired.display()
    );
}

/// ② kernel/crates 全部源码注释剥离后零 uv 进程调用字面量（验收硬门本体）。
#[test]
fn kernel_sources_contain_no_uv_process_invocation() {
    let sources = collect_rs_sources();
    assert!(
        sources.len() > 50,
        "扫描面必须覆盖 kernel/crates 全量源码（实测 {} 个文件，采集逻辑失效防护）",
        sources.len()
    );
    let mut violations: Vec<String> = Vec::new();
    for path in &sources {
        let text = std::fs::read_to_string(path)
            .unwrap_or_else(|e| panic!("读 {} 失败: {e}", path.display()));
        let stripped = strip_comments(&text);
        for pattern in FORBIDDEN {
            if stripped.contains(pattern) {
                let line = stripped
                    .lines()
                    .position(|l| l.contains(pattern))
                    .map(|n| n + 1)
                    .unwrap_or(0);
                violations.push(format!(
                    "{}:{line} 含 uv 进程调用字面量 {pattern:?}",
                    path.display()
                ));
            }
        }
    }
    assert!(
        violations.is_empty(),
        "内核源码零 uv 进程调用残留（D2 硬门）被违反:\n{}",
        violations.join("\n")
    );
}

/// 扫描器自检（防拟合）：剥离器对字面量内 `//`、char 字面量、注释内禁令词
/// 三形态的行为必须与文档口径一致——字面量与代码保留、注释移除。
#[test]
fn comment_stripper_keeps_strings_and_char_literals_drops_comments() {
    // 字符串内 `//` 不是注释（URL 形态保留）
    let src = r#"let url = "http://x/a";"#;
    assert_eq!(strip_comments(src), src);
    // char 字面量 `'"'` 不打开字符串态（后续真注释仍被剥）
    let src = r#"if val.contains('"') { } // trailing "uv.exe" note"#;
    assert_eq!(strip_comments(src), r#"if val.contains('"') { } "#);
    // 注释内禁令词被剥（invoker venv.rs 文档注释提及 UV_PROJECT_ENVIRONMENT 的现状形态）
    let src = "/// 中间层——UV_PROJECT_ENVIRONMENT 重定向的原生落点形态。\nfn f() {}";
    assert_eq!(strip_comments(src), "\nfn f() {}");
    // lifetime 不吞后续代码
    let src = "fn f<'a>(x: &'a str) -> &'a str { x }";
    assert_eq!(strip_comments(src), src);
    // 块注释（含嵌套）整体移除
    let src = "fn a() {} /* outer /* inner */ still */ fn b() {}";
    assert_eq!(strip_comments(src), "fn a() {}  fn b() {}");
}

/// 禁令清单自身防漂移：扫描真实树时至少覆盖到 invoker 与 api 两个已知
/// 高密度目录（防止 collect 逻辑静默退化为空集假绿——与 >50 文件断言互补）。
#[test]
fn scan_covers_invoker_and_api_trees() {
    let sources = collect_rs_sources();
    let has = |seg: &str| sources.iter().any(|p| p.to_string_lossy().contains(seg));
    assert!(
        has("crates\\invoker") || has("crates/invoker"),
        "invoker 树必须在扫描面内"
    );
    assert!(
        has("crates\\api") || has("crates/api"),
        "api 树必须在扫描面内"
    );
}
