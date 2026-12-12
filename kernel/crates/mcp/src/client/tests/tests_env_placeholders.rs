// @feature: FP-0.2.一 插件协议 | @ci: rust-test
//! resolve_env_placeholders 单测：进程环境占位、${VAR:-def}/${VAR-def} 语法、
//! .env overlay 回退与真实 .env 文件集成路径（GAP-4a）。
//! 自 client.rs 拆出（文件长度闸 2026-12-11）；挂载：client.rs `mod tests` 内
//! `mod tests_env_placeholders`。
use super::*;

#[test]
fn test_resolve_env_placeholders() {
    std::env::set_var("MCP_PH_TEST", "value123");
    assert_eq!(
        resolve_env_placeholders("Bearer ${MCP_PH_TEST}").unwrap(),
        "Bearer value123"
    );
    // 多占位 + 原文混排
    assert_eq!(
        resolve_env_placeholders("a${MCP_PH_TEST}b${MCP_PH_TEST}c").unwrap(),
        "avalue123bvalue123c"
    );
    // 无占位原样返回
    assert_eq!(resolve_env_placeholders("plain").unwrap(), "plain");
    std::env::remove_var("MCP_PH_TEST");
    // 未设置变量 → 报错
    assert!(resolve_env_placeholders("${MCP_PH_TEST_DEFINITELY_UNSET}").is_err());
}

#[test]
fn test_resolve_env_placeholders_default_syntax() {
    // ${VAR:-def}：未设置 → 用默认值
    std::env::remove_var("MCP_PH_OPT_UNSET");
    assert_eq!(
        resolve_env_placeholders("${MCP_PH_OPT_UNSET:-}").unwrap(),
        ""
    );
    assert_eq!(
        resolve_env_placeholders("k=${MCP_PH_OPT_UNSET:-fallback}").unwrap(),
        "k=fallback"
    );
    // ${VAR:-def}：已设置（非空）→ 用环境值
    std::env::set_var("MCP_PH_OPT_SET", "real");
    assert_eq!(
        resolve_env_placeholders("${MCP_PH_OPT_SET:-fallback}").unwrap(),
        "real"
    );
    // ${VAR:-def}：已设置但为空串 → 用默认值（shell ":-" 语义）
    std::env::set_var("MCP_PH_OPT_EMPTY", "");
    assert_eq!(
        resolve_env_placeholders("${MCP_PH_OPT_EMPTY:-fallback}").unwrap(),
        "fallback"
    );
    // ${VAR-def}：仅未设置才用默认；空串保留空串（shell "-" 语义）
    assert_eq!(
        resolve_env_placeholders("${MCP_PH_OPT_EMPTY-fallback}").unwrap(),
        ""
    );
    assert_eq!(
        resolve_env_placeholders("${MCP_PH_OPT_UNSET-fallback}").unwrap(),
        "fallback"
    );
    std::env::remove_var("MCP_PH_OPT_SET");
    std::env::remove_var("MCP_PH_OPT_EMPTY");
}

// ── GAP-4a：resolve_env_placeholders 的 .env overlay 回退 ──────────

#[test]
fn test_resolve_placeholders_overlay_fallback_when_env_missing() {
    // 进程环境未设置、overlay（.env 增量）有值 → 解析成功（mock overlay）
    std::env::remove_var("MCP_PH_OVERLAY_ONLY");
    let overlay = HashMap::from([("MCP_PH_OVERLAY_ONLY".to_string(), "from_dotenv".to_string())]);
    assert_eq!(
        resolve_env_placeholders_with("Bearer ${MCP_PH_OVERLAY_ONLY}", &overlay).unwrap(),
        "Bearer from_dotenv"
    );
    // 性质断言：多处占位混排时同规则成立
    assert_eq!(
        resolve_env_placeholders_with("a${MCP_PH_OVERLAY_ONLY}b", &overlay).unwrap(),
        "afrom_dotenvb"
    );
}

#[test]
fn test_resolve_placeholders_process_env_priority_over_overlay() {
    // 两者都有 → 进程环境优先（mock overlay）
    std::env::set_var("MCP_PH_BOTH", "from_process");
    let overlay = HashMap::from([("MCP_PH_BOTH".to_string(), "from_dotenv".to_string())]);
    assert_eq!(
        resolve_env_placeholders_with("${MCP_PH_BOTH}", &overlay).unwrap(),
        "from_process"
    );
    // 性质断言（优先级可逆）：进程环境删除后，同输入改取 overlay 值
    std::env::remove_var("MCP_PH_BOTH");
    assert_eq!(
        resolve_env_placeholders_with("${MCP_PH_BOTH}", &overlay).unwrap(),
        "from_dotenv"
    );
}

#[test]
fn test_resolve_placeholders_overlay_respects_default_syntax() {
    // ${VAR:-def}：进程环境与 overlay 均缺失 → 默认值；overlay 有值 →
    // overlay 值优先于默认值（查找顺序在默认值之前）
    std::env::remove_var("MCP_PH_DEF_VAR");
    let empty: HashMap<String, String> = HashMap::new();
    assert_eq!(
        resolve_env_placeholders_with("${MCP_PH_DEF_VAR:-fallback}", &empty).unwrap(),
        "fallback"
    );
    let overlay = HashMap::from([("MCP_PH_DEF_VAR".to_string(), "dotenv_val".to_string())]);
    assert_eq!(
        resolve_env_placeholders_with("${MCP_PH_DEF_VAR:-fallback}", &overlay).unwrap(),
        "dotenv_val"
    );
    // 无默认值语法：两处均缺失 → 仍走早失败（GAP-4a 不放松错误路径）
    assert!(resolve_env_placeholders_with("${MCP_PH_DEF_VAR}", &empty).is_err());
}

#[test]
fn test_resolve_placeholders_reads_project_dotenv_file() {
    // 真实文件依赖的集成路径（GAP-4a 主场景）：临时目录作用户空间根写 .env
    // （落点＝<USER_ROOT>/.env，ADR 2026-09-13-unified-user-root），
    // AGENTOS_CONFIG_ROOT 指向项目根 config 子目录（供 project_root 推导）。
    // 两个变量都是进程级全局，与 env_file::tests 共享互斥锁串行。
    let _guard = crate::env_file::tests::TEST_ENV_MUTEX
        .lock()
        .unwrap_or_else(|p| p.into_inner());
    let var = format!("MCP_DOTENV_IT_{}", Uuid::new_v4().simple());
    let tmp = std::env::temp_dir().join(format!("agentos_mcp_envit_{}", Uuid::new_v4().simple()));
    std::fs::create_dir_all(tmp.join("config")).unwrap();
    std::fs::write(tmp.join(".env"), format!("{var}=from_dotenv\n")).unwrap();

    // panic 安全地恢复两个进程级环境变量（断言失败也不能污染其他测试）
    struct RestoreEnv {
        config_root: Option<String>,
        user_root: Option<String>,
    }
    impl Drop for RestoreEnv {
        fn drop(&mut self) {
            match &self.config_root {
                Some(v) => std::env::set_var("AGENTOS_CONFIG_ROOT", v),
                None => std::env::remove_var("AGENTOS_CONFIG_ROOT"),
            }
            match &self.user_root {
                Some(v) => std::env::set_var(agentos_core::user_space::USER_ROOT_ENV, v),
                None => std::env::remove_var(agentos_core::user_space::USER_ROOT_ENV),
            }
        }
    }
    let _restore = RestoreEnv {
        config_root: std::env::var("AGENTOS_CONFIG_ROOT").ok(),
        user_root: std::env::var(agentos_core::user_space::USER_ROOT_ENV).ok(),
    };
    std::env::set_var("AGENTOS_CONFIG_ROOT", tmp.join("config"));
    // 钉住用户空间根＝该临时目录：.env 落点在此，且宿主机真实用户目录
    // 不参与断言（否则本用例会读到本机 %APPDATA% 下的 .env）
    std::env::set_var(agentos_core::user_space::USER_ROOT_ENV, &tmp);

    // 1) 进程环境缺失 → .env overlay 提供值（设置页填 key 免重启生效路径）
    std::env::remove_var(&var);
    assert_eq!(
        resolve_env_placeholders(&format!("Bearer ${{{var}}}")).unwrap(),
        "Bearer from_dotenv"
    );
    // 2) 两者都有 → 进程环境优先（真实 env_delta_overlay 语义：系统环境
    //    显式设置的变量不进 overlay，此处非 vacuous 断言）
    std::env::set_var(&var, "from_process");
    assert_eq!(
        resolve_env_placeholders(&format!("Bearer ${{{var}}}")).unwrap(),
        "Bearer from_process"
    );

    std::env::remove_var(&var);
    let _ = std::fs::remove_dir_all(&tmp);
}
