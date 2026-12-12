use super::*;

use agentos_core::types::UserRecord;
// load_config 为 trait 方法（boot 路径已改走 loader 固有 discover_boot_cached，
// main.rs 不再整体导入 PluginLoader trait）——本测试文件用例局部导入。
use agentos_core::traits::PluginLoader as _;

use super::boot_env::{
    budget_exceeded, collect_fast_triggered, drain_activity_busy, effective_sample_threshold_mb,
    hard_limit_drain_threshold_mb, resolve_admin_password, resolve_collect_fast_secs,
    resolve_commit_retention_ratio, resolve_commit_rss_warn_ratio, resolve_drain_quiet_secs,
    resolve_host_est_commit_mb, resolve_mem_budget_mb, resolve_mem_hard_limit_mb,
    resolve_retention_floor_mb, retention_breach, worker_threads_for_tier, worker_threads_from,
    PressureAlertEdge, RetentionAction, RetentionGuardState,
};
use super::plugin_boot::discover_plugin_roots;

/// 日志目录解析·dev 态不变：CWD 可写 → 恒为相对 `logs`
///（现状路径逐位不变，用户根即使可用也不参与）。
#[test]
fn log_dir_dev_stays_cwd_relative() {
    assert_eq!(resolve_log_dir(true, None), PathBuf::from("logs"));
    let user = tempfile::tempdir().unwrap();
    assert_eq!(
        resolve_log_dir(true, Some(user.path())),
        PathBuf::from("logs"),
        "dev 态用户根不参与解析"
    );
}

/// 日志目录解析·只读 CWD 态落用户空间：目录在解析时确保创建，
/// 返回绝对路径（性质：用户根为其前缀）。
#[test]
fn log_dir_readonly_cwd_falls_to_user_space() {
    let user = tempfile::tempdir().unwrap();
    let resolved = resolve_log_dir(false, Some(user.path()));
    assert_eq!(resolved, user.path().join("logs"));
    assert!(resolved.is_absolute(), "用户空间落点必须是绝对路径");
    assert!(resolved.is_dir(), "解析时必须确保日志目录已创建");
}

/// 日志目录解析·用户根不可用 → 回落相对 `logs`（不劣于现状：构建失败
/// 走既有 stdout 降级），绝不 panic。
#[test]
fn log_dir_without_user_root_degrades_to_cwd_relative() {
    assert_eq!(resolve_log_dir(false, None), PathBuf::from("logs"));
}

/// 目录可写探测（自 venv_provision 平移，随模块退役迁入 bin 启动环境面）：
/// 真实临时目录可写为真；以文件为父的伪目录（create_dir_all 必败）为假——
/// 两平台同一代码路径的真实 IO 判据。
#[test]
fn is_dir_writable_probes_real_io() {
    let tmp = tempfile::tempdir().unwrap();
    assert!(
        boot_env::is_dir_writable(tmp.path()),
        "真实可写目录必须判真"
    );
    let blocker = tmp.path().join("blocker");
    std::fs::write(&blocker, b"").unwrap();
    assert!(
        !boot_env::is_dir_writable(&blocker.join("sub")),
        "建目录失败的路径必须判不可写"
    );
}

/// 管理员初始口令解析（D1）：AGENTOS_ADMIN_PASSWORD 设置时原样生效；
/// 未设置时生成随机口令——绝不等于任何硬编码值，且每次生成互不相同
/// （性质断言）。两个分支串在一个测试内执行：环境变量是进程全局态，
/// 拆两个测试会互相竞争。
#[test]
fn admin_password_env_overrides_and_random_fallback() {
    std::env::remove_var("AGENTOS_ADMIN_PASSWORD");
    let (random1, generated1) = resolve_admin_password();
    let (random2, generated2) = resolve_admin_password();
    assert!(generated1 && generated2, "未设置环境变量必须走随机生成");
    assert!(random1.len() >= 24, "随机口令须满足长度下限（128 bit hex）");
    assert_ne!(random1, random2, "两次生成必须互不相同（随机性）");
    std::env::set_var("AGENTOS_ADMIN_PASSWORD", "custom-secret-pw");
    let (explicit, generated) = resolve_admin_password();
    assert!(!generated, "显式环境变量不算生成");
    assert_eq!(explicit, "custom-secret-pw");
    std::env::remove_var("AGENTOS_ADMIN_PASSWORD");
}

/// 监听地址解析（D12）：默认 127.0.0.1；AGENTOS_BIND 显式生效；
/// 弃用别名 AGENTOS_KERNEL_HOST 过渡期仍被采纳。
#[test]
fn bind_host_default_is_loopback() {
    for k in ["AGENTOS_BIND", "AGENTOS_KERNEL_HOST"] {
        std::env::remove_var(k);
    }
    assert_eq!(resolve_bind_host(), "127.0.0.1", "默认必须绑定回环地址");
    std::env::set_var("AGENTOS_BIND", "0.0.0.0");
    assert_eq!(
        resolve_bind_host(),
        "0.0.0.0",
        "AGENTOS_BIND 显式开启外网可达"
    );
    std::env::remove_var("AGENTOS_BIND");
    std::env::set_var("AGENTOS_KERNEL_HOST", "192.168.1.9");
    assert_eq!(resolve_bind_host(), "192.168.1.9", "弃用别名过渡期生效");
    std::env::remove_var("AGENTOS_KERNEL_HOST");
}

/// 模式种子对账挂点（设计稿 §2）：出厂种子在 → 副本播种进用户根并落账本；
/// 出厂种子缺席（存量部署）→ no-op 且不建用户目录。真实临时目录，不 mock。
#[test]
fn reconcile_mode_seeds_at_boot_seeds_before_plugin_scan() {
    let tmp = tempfile::tempdir().unwrap();
    let plugins_dir = tmp.path().join("plugins/shared");
    let seed = plugins_dir.join("modes/mode_coding");
    std::fs::create_dir_all(&seed).unwrap();
    std::fs::write(
        seed.join("plugin.json"),
        r#"{"id":"mode_coding","version":"0.1.0"}"#,
    )
    .unwrap();
    std::fs::write(seed.join("profile.yaml"), "chain: v1\n").unwrap();
    let user_root = tmp.path().join("user-root");

    // 生产形态：挂点收用户插件根（<USER_ROOT>/plugins），副本落其下 modes/
    reconcile_mode_seeds_at_boot(&plugins_dir, Some(&user_root.join("plugins")));
    // 播种发生在插件扫描之前：discover 之前用户副本与账本已在盘上
    assert_eq!(
        std::fs::read_to_string(user_root.join("plugins/modes/mode_coding/profile.yaml")).unwrap(),
        "chain: v1\n"
    );
    assert!(user_root.join("plugins/modes/.seeds.json").is_file());

    // 出厂种子缺席 → no-op，不建用户 modes 目录
    let user_root2 = tmp.path().join("user-root-2");
    let empty_plugins = tmp.path().join("plugins-empty");
    std::fs::create_dir_all(&empty_plugins).unwrap();
    reconcile_mode_seeds_at_boot(&empty_plugins, Some(&user_root2));
    assert!(!user_root2.join("plugins/modes").exists());

    // 用户空间不可用（None）→ no-op 不 panic
    reconcile_mode_seeds_at_boot(&plugins_dir, None);
}

/// 启动扫描根（分级双根·启动侧）：Tier1 根与 Tier2 根的插件父目录都必须进
/// root_paths——模式包 `modes/<id>/plugin.json` 二级嵌套只有父目录根扫得到。
#[test]
fn collect_boot_plugin_roots_includes_user_root_parents() {
    let tmp = tempfile::tempdir().unwrap();
    let tier1 = tmp.path().join("plugins/shared");
    let repo_mode = tier1.join("modes/mode_coding");
    std::fs::create_dir_all(&repo_mode).unwrap();
    std::fs::write(repo_mode.join("plugin.json"), r#"{"id":"mode_coding"}"#).unwrap();
    let tier2 = tmp.path().join("user-root/plugins");
    let user_mode = tier2.join("modes/mode_coding");
    std::fs::create_dir_all(&user_mode).unwrap();
    std::fs::write(user_mode.join("plugin.json"), r#"{"id":"mode_coding"}"#).unwrap();

    let roots = collect_boot_plugin_roots(&tier1, Some(&tier2));
    let repo_parent = tier1.join("modes").to_string_lossy().to_string();
    let user_parent = tier2.join("modes").to_string_lossy().to_string();
    assert!(
        roots.contains(&repo_parent),
        "Tier1 根模式包父目录必须在扫描根: {roots:?}"
    );
    assert!(
        roots.contains(&user_parent),
        "Tier2 根模式包父目录必须在扫描根: {roots:?}"
    );

    // Tier2 根缺席 = 仅 Tier1 根，不建目录不报错。
    let only = collect_boot_plugin_roots(&tier1, None);
    assert_eq!(only.len(), 1);
    assert_eq!(only[0], repo_parent);

    // dev 退化配置（Tier2 根与 Tier1 根同指）= 单根，不重复产出同一扫描根。
    let degenerate = collect_boot_plugin_roots(&tier1, Some(&tier1));
    assert_eq!(
        degenerate,
        vec![repo_parent.clone()],
        "同指根去重: {degenerate:?}"
    );
}

/// git 化挂点（设计稿 §2.2）：对账后确保用户仓就绪 + 播种变更自动提交一笔；
/// 重复引导零操作（对账幂等 → 无第二笔提交）。真实临时目录 + 真实 git。
#[test]
fn boot_initializes_user_repo_and_commits_seed_reconciliation() {
    use agentos_core::user_space::USER_ROOT_ENV;
    let _lock = user_space_env_lock();
    let tmp = tempfile::tempdir().unwrap();
    let plugins_dir = tmp.path().join("plugins/shared");
    let seed = plugins_dir.join("modes/mode_git");
    std::fs::create_dir_all(&seed).unwrap();
    std::fs::write(
        seed.join("plugin.json"),
        r#"{"id":"mode_git","version":"1.0.0"}"#,
    )
    .unwrap();
    std::fs::write(seed.join("profile.yaml"), "chain: v1\n").unwrap();
    let user_root = tmp.path().join("user-root");
    struct RootGuard(Option<String>);
    impl Drop for RootGuard {
        fn drop(&mut self) {
            match self.0.take() {
                Some(v) => std::env::set_var(USER_ROOT_ENV, v),
                None => std::env::remove_var(USER_ROOT_ENV),
            }
        }
    }
    let _guard = RootGuard(std::env::var(USER_ROOT_ENV).ok());
    std::env::set_var(USER_ROOT_ENV, &user_root);

    // 首次引导：播种 → 建仓 → 联动提交一笔
    let outcomes = reconcile_mode_seeds_at_boot(&plugins_dir, Some(&user_root.join("plugins")));
    init_user_repo_at_boot();
    assert!(user_root.join(".git").exists());
    assert!(user_root.join(".gitignore").is_file());
    commit_seed_reconciliation_at_boot(&outcomes);

    let head = |args: &[&str]| {
        let out = std::process::Command::new("git")
            .arg("-C")
            .arg(&user_root)
            .args(args)
            .output()
            .unwrap();
        assert!(out.status.success());
        String::from_utf8_lossy(&out.stdout).trim().to_string()
    };
    let count = head(&["rev-list", "--count", "HEAD"]);
    assert_eq!(count, "1", "联动提交恰好一笔");
    let subject = head(&["log", "-1", "--format=%s"]);
    assert!(subject.starts_with("seed: reconcile "));
    let tracked = head(&["ls-files"]);
    assert!(tracked.contains("plugins/modes/mode_git/profile.yaml"));
    assert!(tracked.contains("plugins/modes/.seeds.json"));

    // 重复引导：对账全 Current → 不再产生提交（幂等零操作）
    let rerun = reconcile_mode_seeds_at_boot(&plugins_dir, Some(&user_root.join("plugins")));
    init_user_repo_at_boot();
    commit_seed_reconciliation_at_boot(&rerun);
    let count = head(&["rev-list", "--count", "HEAD"]);
    assert_eq!(count, "1", "重复引导零新增提交");
}

/// P0-1：build_plugin_loader 接入 config_root 后，load_config 返回非空（含 models 节）。
///
/// 回归保护：若有人移除 `.with_config_root(config_root)`，此测试会失败——
/// 因为 loader 的 config_root 为 None 时 load_config 恒返回空 `{}`。
///
/// 环境变量是进程全局态：读写 `AGENTOS_USER_*` 的用例互斥执行。
///
/// 同二进制内 `build_plugin_loader_wires_config_root`（钉桩用户根）与
/// `user_plugins_dir_env_first_then_data_dir`（断言分区解析）都读这些变量，
/// 并行跑会互相踩（实测整套 workspace 连跑时偶发失败）。
fn user_space_env_lock() -> std::sync::MutexGuard<'static, ()> {
    static LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());
    LOCK.lock().unwrap_or_else(|e| e.into_inner())
}

/// 用户根钉到本用例的 config_dir：`load_config` 经 `apply_user_config_overlay`
/// 做**用户层优先整体替换**（ADR 2026-09-13-unified-user-root），若用户层恰好存在
/// 同路径文件（开发机的 `%APPDATA%/agentos/config/models/llm.yaml`），factory 的
/// 用例夹具会被整个顶掉，断言依赖环境。钉桩保证只读本用例自己写的文件。
#[tokio::test]
// 刻意持 std Mutex 跨 await：锁串行化的正是进程全局 AGENTOS_USER_*，
// 必须覆盖 load_config 的整个生命周期（测试独占语义）。
#[allow(clippy::await_holding_lock)]
async fn build_plugin_loader_wires_config_root() {
    let plugins_dir = tempfile::tempdir().unwrap();
    let config_dir = tempfile::tempdir().unwrap();

    // 隔离用户空间：本用例自带 config_dir 即用户配置层根，无残留文件
    struct UserRootGuard {
        _lock: std::sync::MutexGuard<'static, ()>,
        root: Option<String>,
        cfg: Option<String>,
    }
    impl Drop for UserRootGuard {
        fn drop(&mut self) {
            match self.root.take() {
                Some(v) => std::env::set_var(agentos_core::user_space::USER_ROOT_ENV, v),
                None => std::env::remove_var(agentos_core::user_space::USER_ROOT_ENV),
            }
            match self.cfg.take() {
                Some(v) => std::env::set_var(agentos_core::user_space::USER_CONFIG_DIR_ENV, v),
                None => std::env::remove_var(agentos_core::user_space::USER_CONFIG_DIR_ENV),
            }
        }
    }
    let user_root = tempfile::tempdir().unwrap();
    let _user_guard = UserRootGuard {
        _lock: user_space_env_lock(),
        root: std::env::var(agentos_core::user_space::USER_ROOT_ENV).ok(),
        cfg: std::env::var(agentos_core::user_space::USER_CONFIG_DIR_ENV).ok(),
    };
    std::env::set_var(agentos_core::user_space::USER_ROOT_ENV, user_root.path());
    std::env::set_var(
        agentos_core::user_space::USER_CONFIG_DIR_ENV,
        user_root.path().join("config"),
    );

    // 构造与真实 config/ 同构的最小结构：config/models/llm.yaml
    let models_dir = config_dir.path().join("models");
    std::fs::create_dir_all(&models_dir).unwrap();
    std::fs::write(
        models_dir.join("llm.yaml"),
        "models:\n  glm-5.2:\n    provider: zhipu_coding\nproviders:\n  zhipu_coding:\n    type: openai\n",
    )
    .unwrap();

    let loader = build_plugin_loader(plugins_dir.path(), None, config_dir.path());

    let config = loader.load_config().await.expect("load_config 应成功");
    let obj = config
        .as_object()
        .expect("load_config 应返回对象，而非空 {{}}");

    // P0-1 验收：非空 + 含 models 节（对应 config_files 映射 models 的插件）
    assert!(
        !obj.is_empty(),
        "config_root 接入后 load_config 不应返回空 {{}}（P0-1 bug 回归）"
    );
    assert!(
        obj.contains_key("models"),
        "应含 models 节（config/models/llm.yaml 经 collect_yaml_configs 递归收录）"
    );

    // 递归结构验证：models.llm 应是 llm.yaml 的解析结果
    let models = obj
        .get("models")
        .and_then(|v| v.as_object())
        .expect("models 节应为对象");
    assert!(
        models.contains_key("llm"),
        "models 节下应含 llm.yaml 的解析结果"
    );
    let llm = models.get("llm").and_then(|v| v.as_object()).unwrap();
    assert!(llm.contains_key("providers"), "llm.yaml 内容应含 providers");
}

/// 档位 → worker 线程数映射（原则 P2 资源参数自适应）：手机档
/// min(核数,4) 收窄、桌面/云不收窄（None = 不设 worker_threads，tokio
/// 默认 = 核数）；探测不可得（cores=0）不产零 worker。性质：worker 数
/// ≥1 且 ≤ max(核数,1)。
#[test]
fn worker_threads_distinct_by_tier() {
    use agentos_core::device_profile::DeviceTier;
    // 手机档：核数富余时收到上界 4；核数少于上界时 = 核数（≤ cores）。
    assert_eq!(worker_threads_for_tier(DeviceTier::Phone, 16), Some(4));
    assert_eq!(worker_threads_for_tier(DeviceTier::Phone, 8), Some(4));
    assert_eq!(worker_threads_for_tier(DeviceTier::Phone, 2), Some(2));
    assert_eq!(
        worker_threads_for_tier(DeviceTier::Phone, 0),
        Some(1),
        "核数探测不可得不得产出零 worker"
    );
    // 桌面/云：维持现状（None = tokio 默认），与手机档有区分度。
    assert_eq!(worker_threads_for_tier(DeviceTier::Desktop, 16), None);
    assert_eq!(worker_threads_for_tier(DeviceTier::Cloud, 16), None);
    // 性质：全核数域上 1 ≤ n ≤ max(cores,1)。
    for cores in 1u32..=64 {
        if let Some(n) = worker_threads_for_tier(DeviceTier::Phone, cores) {
            assert!(
                n >= 1 && n <= cores.max(1) as usize,
                "cores={cores} 越界: {n}"
            );
        }
    }
}

/// worker 线程数解析序：env 显式钉值 > 档位派生（host_key 同构三级序）；
/// 非法/非正值按缺席回落档位派生。
#[test]
fn worker_threads_env_overrides_beat_tier() {
    use agentos_core::device_profile::DeviceTier;
    assert_eq!(
        worker_threads_from(Some("2"), DeviceTier::Phone, 8),
        Some(2),
        "env 钉值压过手机档派生的 4"
    );
    assert_eq!(
        worker_threads_from(Some("6"), DeviceTier::Desktop, 16),
        Some(6),
        "env 钉值对桌面档（默认 None）同样生效"
    );
    for bad in ["not-a-number", "0", ""] {
        assert_eq!(
            worker_threads_from(Some(bad), DeviceTier::Phone, 8),
            Some(4),
            "非法值 {bad:?} 回落档位派生"
        );
    }
}

/// worker 线程数生产解析链（真依赖）：env 未钉值 = 注入式解析同参结果；
/// 钉值生效后还原。环境变量进程全局态，分支串在一个测试内执行。
#[test]
fn resolve_worker_threads_reads_env_and_tier() {
    std::env::remove_var("AGENTOS_WORKER_THREADS");
    let tier = agentos_core::device_profile::detect_device_tier();
    let cores = agentos_core::device_profile::probe_cores();
    assert_eq!(
        resolve_worker_threads(),
        worker_threads_from(None, tier, cores),
        "未钉值 = 按当前档位派生"
    );

    std::env::set_var("AGENTOS_WORKER_THREADS", "3");
    assert_eq!(resolve_worker_threads(), Some(3), "生产链 env 钉值生效");

    std::env::remove_var("AGENTOS_WORKER_THREADS");
}

/// blocking 池保活行为锚（commit 爆涨主修的语义面）：保活窗内空闲
/// worker 被复用。线程存活 ⇒ 其 mimalloc 堆滞留属主手中不进废弃池
/// ——这正是压 abandoned 悬空 commit 的机制；若回归为「每任务新建
/// 线程/线程即用即毁」，本例必红。默认 600s 由
/// thread_keep_alive_env_defaults_and_overrides 钉死，此处用显式
/// 长窗验证池复用语义本身。
#[test]
fn blocking_pool_reuses_worker_within_keep_alive_window() {
    let rt = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .thread_keep_alive(std::time::Duration::from_secs(60))
        .build()
        .expect("构建测试 runtime");
    let mut ids = Vec::new();
    rt.block_on(async {
        for _ in 0..8 {
            ids.push(
                tokio::task::spawn_blocking(|| std::thread::current().id())
                    .await
                    .expect("spawn_blocking 不应 panic"),
            );
        }
    });
    // 回归判据=distinct worker 数有界：线程即用即毁回归 → 8 任务 8 个
    // distinct id；健康池复用 → 恒 1。容差 2 是对 tokio 调度的让步
    // （池无「同线程复用」的文档契约，2026-11-06 CI 慢机实证逐任务同线程
    // 断言偶发假红）——但 2 << 8，回归检测力不受损。
    let distinct: std::collections::HashSet<_> = ids.iter().collect();
    assert!(
        distinct.len() <= 2,
        "保活窗内连续任务应复用少量 worker（got {ids:?}），线程即用即毁=废弃堆生成器回归"
    );
}

/// 同锚反面：空闲超窗后 worker 被退役、后续任务换新线程——保活不是
/// 「永不回收」，窗必须真实生效。短窗（100ms）+ 10 倍窗距观察退役。
#[test]
fn blocking_pool_retires_worker_after_keep_alive_window() {
    let rt = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .thread_keep_alive(std::time::Duration::from_millis(100))
        .build()
        .expect("构建测试 runtime");
    let (id1, id2) = rt.block_on(async {
        let id1 = tokio::task::spawn_blocking(|| std::thread::current().id())
            .await
            .expect("spawn_blocking 不应 panic");
        tokio::time::sleep(std::time::Duration::from_millis(1000)).await;
        let id2 = tokio::task::spawn_blocking(|| std::thread::current().id())
            .await
            .expect("spawn_blocking 不应 panic");
        (id1, id2)
    });
    assert_ne!(
        id1, id2,
        "空闲超保活窗后 worker 应退役（新任务换新线程），窗未生效=线程滞留堆滞留回归"
    );
}

/// 水位配置：**默认 None（关闭）**；显式正值启用；0/非法值=关闭；
/// 启用时 _MIN 缺省 10。环境变量进程全局态，分支串单测试执行。
#[test]
fn watermark_env_defaults_and_overrides() {
    std::env::remove_var("AGENTOS_MEM_WATERMARK_MB");
    std::env::remove_var("AGENTOS_MEM_WATERMARK_MIN");
    assert_eq!(resolve_watermark_config(), None, "未设置=默认关闭");

    std::env::set_var("AGENTOS_MEM_WATERMARK_MB", "500");
    std::env::set_var("AGENTOS_MEM_WATERMARK_MIN", "3");
    assert_eq!(resolve_watermark_config(), Some((500, 3)));

    // _MIN 未设/非法/非正：启用状态下回落默认 10（一维非法不拖累另一维）
    std::env::remove_var("AGENTOS_MEM_WATERMARK_MIN");
    assert_eq!(resolve_watermark_config(), Some((500, 10)));

    std::env::set_var("AGENTOS_MEM_WATERMARK_MB", "0");
    std::env::set_var("AGENTOS_MEM_WATERMARK_MIN", "0");
    assert_eq!(resolve_watermark_config(), None, "0=显式关闭");

    std::env::set_var("AGENTOS_MEM_WATERMARK_MB", "bogus");
    assert_eq!(resolve_watermark_config(), None, "非法值=关闭");

    std::env::remove_var("AGENTOS_MEM_WATERMARK_MB");
    std::env::remove_var("AGENTOS_MEM_WATERMARK_MIN");
}

/// 水位判定（纯函数）三组：正常（低于阈值不触发）、临界（恰等于阈值不算
/// "超"；单次尖峰后回落不触发——连续性被打断）、持续超限（连续窗口全超
/// 触发）。另覆盖：长样本只看最近 consecutive 个（性质：判定只依赖尾部
/// 窗口）、样本不足不判、阈值升高翻转结果。
#[test]
fn watermark_breach_requires_sustained_strict_exceedance() {
    // 正常：全部低于阈值
    assert!(!watermark_breach(&[100, 200, 299], 300, 3));
    // 临界：恰好等于阈值不算超（严格大于）
    assert!(!watermark_breach(&[300, 300, 300], 300, 3));
    // 临界：尖峰后回落，连续性打断不触发（回落落在尾部窗口内）
    assert!(!watermark_breach(&[400, 400, 200, 400, 400], 300, 3));
    // 持续超限：恰好 consecutive 个全超 → 触发
    assert!(watermark_breach(&[301, 500, 900], 300, 3));
    // 性质：判定只依赖尾部 consecutive 窗口——前缀任意不影响结果
    assert!(watermark_breach(&[200, 301, 500, 900], 300, 3));
    assert!(!watermark_breach(&[900, 900, 900, 900, 200], 300, 3));
    // 样本不足 consecutive 个不判
    assert!(!watermark_breach(&[900], 300, 3));
    // consecutive = 0 防御（不判）
    assert!(!watermark_breach(&[900, 900], 300, 0));
    // 阈值升高翻转结果（单调性）
    assert!(!watermark_breach(&[301, 500, 900], 900, 3));
}

/// 硬限配置：**默认 None（不挂 Job）**；显式正值启用；0/非法值=关闭。
/// 环境变量进程全局态，分支串单测试执行（同文件约定）。
#[test]
fn mem_hard_limit_env_defaults_and_overrides() {
    std::env::remove_var("AGENTOS_MEM_HARD_LIMIT_MB");
    assert_eq!(resolve_mem_hard_limit_mb(), None, "未设置=默认关闭");

    std::env::set_var("AGENTOS_MEM_HARD_LIMIT_MB", "1536");
    assert_eq!(resolve_mem_hard_limit_mb(), Some(1536), "合法正值=启用");

    std::env::set_var("AGENTOS_MEM_HARD_LIMIT_MB", "0");
    assert_eq!(resolve_mem_hard_limit_mb(), None, "0=显式关闭");

    std::env::set_var("AGENTOS_MEM_HARD_LIMIT_MB", "bogus");
    assert_eq!(resolve_mem_hard_limit_mb(), None, "非法值=回落关闭");

    std::env::remove_var("AGENTOS_MEM_HARD_LIMIT_MB");
}

/// 硬限排水安全垫：阈值恒 = 硬限 - max(5%, 1MB)。性质断言：任意配置下
/// 阈值**严格低于**硬限（排水先于熔断的契约底线）；字面值锚定 5% 比例。
#[test]
fn hard_limit_drain_threshold_stays_below_limit() {
    for mb in [1u64, 19, 20, 21, 100, 1000, 1024, 1536, 10240] {
        let threshold = hard_limit_drain_threshold_mb(mb);
        assert!(
            threshold < mb,
            "阈值必须严格低于硬限（排水先于 Job 熔断）：{mb} → {threshold}"
        );
    }
    assert_eq!(
        hard_limit_drain_threshold_mb(1000),
        950,
        "1000MB 扣 5% = 950"
    );
    assert_eq!(
        hard_limit_drain_threshold_mb(1024),
        973,
        "1024MB 扣 max(51,1) = 973"
    );
    assert_eq!(
        hard_limit_drain_threshold_mb(1),
        0,
        "极小值至少扣 1MB，防阈值==硬限"
    );
}

/// 阈值组合判定（纯函数）四象限：仅水位=原样；仅硬限=95%×硬限；
/// 双设取 min（任一侧更小都取小者，防线互不越位）；都无=None（监控关闭）。
#[test]
fn sample_threshold_combines_watermark_and_hard_limit() {
    // 都无 → 关闭
    assert_eq!(effective_sample_threshold_mb(None, None), None);
    // 仅水位 → 原样生效
    assert_eq!(effective_sample_threshold_mb(Some(500), None), Some(500));
    // 仅硬限 → 95% × 硬限
    assert_eq!(effective_sample_threshold_mb(None, Some(1000)), Some(950));
    // 双设取 min：水位更小取水位
    assert_eq!(
        effective_sample_threshold_mb(Some(500), Some(1000)),
        Some(500)
    );
    // 双设取 min：95%×硬限更小取硬限侧（水位形同虚设时排水契约兜底）
    assert_eq!(
        effective_sample_threshold_mb(Some(2000), Some(1000)),
        Some(950)
    );
}

/// 清扫收紧节奏配置（ADR 2026-10-19 D3 修订）四态：未设置=默认 10s；
/// 显式正值覆盖；0=显式禁用收紧；非法值（非数字/负数/纯空白）=回落禁用
/// （恒常规节奏）。环境变量进程全局态，分支串单测试执行（同文件约定）。
#[test]
fn collect_fast_secs_env_defaults_and_overrides() {
    std::env::remove_var("AGENTOS_COLLECT_FAST_SECS");
    assert_eq!(
        resolve_collect_fast_secs(),
        10,
        "未设置 = 默认 10s 收紧间隔"
    );

    std::env::set_var("AGENTOS_COLLECT_FAST_SECS", "5");
    assert_eq!(resolve_collect_fast_secs(), 5, "显式正值覆盖默认");

    std::env::set_var("AGENTOS_COLLECT_FAST_SECS", "0");
    assert_eq!(resolve_collect_fast_secs(), 0, "0 = 显式禁用收紧");

    for bad in ["bogus", "-3", "   "] {
        std::env::set_var("AGENTOS_COLLECT_FAST_SECS", bad);
        assert_eq!(
            resolve_collect_fast_secs(),
            0,
            "非法值 {bad:?} = 回落禁用（恒常规节奏），绝不回落默认"
        );
    }

    std::env::remove_var("AGENTOS_COLLECT_FAST_SECS");
}

/// 清扫收紧触发判定（纯函数）四象限：双未超/仅 commit 超/仅 abandoned 超/
/// 双超。另锚定严格大于语义（恰等于阈值不算超）、采样缺数（None）不参与
/// 判定（另一侧超限仍触发、双侧皆缺不触发）与阈值升高翻转结果。
#[test]
fn collect_fast_triggered_four_quadrants() {
    const C: u64 = 8192;
    const A: u64 = 50_000;
    // 双未超：恰等于阈值不算超（严格大于，与 WARN 护栏同口径）
    assert!(!collect_fast_triggered(Some(C), Some(A), C, A));
    // 仅 commit 超
    assert!(collect_fast_triggered(Some(C + 1), Some(A), C, A));
    // 仅 abandoned 超
    assert!(collect_fast_triggered(Some(0), Some(A + 1), C, A));
    // 双超
    assert!(collect_fast_triggered(Some(C + 1), Some(A + 1), C, A));
    // 缺数不判：双侧 None 不触发；单侧 None 另一侧超限仍触发
    assert!(!collect_fast_triggered(None, None, C, A));
    assert!(collect_fast_triggered(None, Some(A + 1), C, A));
    assert!(collect_fast_triggered(Some(C + 1), None, C, A));
    assert!(!collect_fast_triggered(None, Some(A), C, A));
    // 阈值升高翻转结果（对阈参数单调）
    assert!(!collect_fast_triggered(Some(C + 1), Some(0), C + 2, A));
}

/// 内存预算闸配置（ADR 2026-10-19 D5 第一刀）三态：未设置=默认关闭（闸不
/// 装配）；显式正值=启用；0=显式关闭；非法值=回落关闭。环境变量进程全局态，
/// 分支串单测试执行（同文件约定）。
#[test]
fn mem_budget_env_defaults_and_overrides() {
    std::env::remove_var("AGENTOS_MEM_BUDGET_MB");
    assert_eq!(resolve_mem_budget_mb(), None, "未设置=默认关闭");

    std::env::set_var("AGENTOS_MEM_BUDGET_MB", "4096");
    assert_eq!(resolve_mem_budget_mb(), Some(4096), "显式正值=启用");

    std::env::set_var("AGENTOS_MEM_BUDGET_MB", "0");
    assert_eq!(resolve_mem_budget_mb(), None, "0=显式关闭");

    for bad in ["bogus", "-1", "   "] {
        std::env::set_var("AGENTOS_MEM_BUDGET_MB", bad);
        assert_eq!(
            resolve_mem_budget_mb(),
            None,
            "非法值 {bad:?} = 回落关闭，绝不半启用"
        );
    }

    std::env::remove_var("AGENTOS_MEM_BUDGET_MB");
}

/// 新宿主预估提交（D5 预算闸准入分子）三态：未设置=默认 512；显式正值
/// 生效；0/非法值回落默认——预估是配置项不是开关，无「显式关闭」语义。
/// 环境变量进程全局态，分支串单测试执行（同文件约定）。
#[test]
fn host_est_commit_env_defaults_and_overrides() {
    std::env::remove_var("AGENTOS_HOST_EST_COMMIT_MB");
    assert_eq!(resolve_host_est_commit_mb(), 512, "未设置=默认 512");

    std::env::set_var("AGENTOS_HOST_EST_COMMIT_MB", "768");
    assert_eq!(resolve_host_est_commit_mb(), 768, "显式正值生效");

    for bad in ["0", "bogus", "-5", "  "] {
        std::env::set_var("AGENTOS_HOST_EST_COMMIT_MB", bad);
        assert_eq!(
            resolve_host_est_commit_mb(),
            512,
            "0/非法值 {bad:?} 回落默认（预估无关闭语义）"
        );
    }

    std::env::remove_var("AGENTOS_HOST_EST_COMMIT_MB");
}

/// 预算闸判定（纯函数）：严格大于语义（恰好等于预算放行，超 1MB 即拒绝）；
/// 采样缺数不判（fail-open，绝不因采样不可用拒绝全部 spawn）；饱和加法
/// 防溢出（极大采样值不 panic、仍如实判超）。
#[test]
fn budget_exceeded_strict_over_and_missing_sample_fails_open() {
    // 恰好等于预算放行（3072 + 1024 = 4096）
    assert!(!budget_exceeded(Some(3072), 1024, 4096));
    // 超 1MB 即拒绝
    assert!(budget_exceeded(Some(3073), 1024, 4096));
    // 采样缺数不判（fail-open）
    assert!(!budget_exceeded(None, 1024, 4096));
    // 预算升高翻转结果（对预算参数单调）
    assert!(!budget_exceeded(Some(3073), 1024, 8192));
    // 溢出安全：饱和加法如实判超，不 panic
    assert!(budget_exceeded(Some(u64::MAX - 1), 4, 4096));
}

/// 内存压力告警边沿状态机（D5 执法序列第一级）：触发态翻转才产沿——
/// 首拍触发=进入沿；持续态不重复发；退出恰一条；再进入再发（边沿语义，
/// G3b 翻转日志同哲学）。
#[test]
fn pressure_alert_edge_notifies_on_transitions_only() {
    let mut edge = PressureAlertEdge::default();
    assert_eq!(edge.transition(true), Some(true), "首拍触发 = 进入沿");
    assert_eq!(edge.transition(true), None, "持续触发态不重复发");
    assert_eq!(edge.transition(false), Some(false), "退出沿恰一条");
    assert_eq!(edge.transition(false), None, "持续正常态不重复发");
    assert_eq!(edge.transition(true), Some(true), "再进入再发（边沿语义）");
}

/// 真实 FFI 挂载全链路（关键路径真实依赖，不 mock 内部）：匿名 Job 创建 →
/// PROCESS_MEMORY 设限 → Assign 测试进程。上限取 64GiB——高于测试进程可达
/// commit，纯验证挂载链路、绝不触发限制；Win8+ 支持嵌套 Job，测试进程宿在
/// 其它 Job（CI runner）中亦可 assign。
#[cfg(windows)]
#[test]
fn attach_self_job_memory_limit_real_ffi_succeeds() {
    use super::boot_env::attach_self_job_memory_limit;
    let limit_bytes = 64u64 * 1024 * 1024 * 1024;
    attach_self_job_memory_limit(limit_bytes).expect("真实 Job Object 挂载应成功");
}

/// 播种与口令迁移（真实 SQLite 内存库，非 mock）：四阶段串行——
/// A 首启播种（显式口令）、B 已存在+显式新口令=重置、C 已存在+随机生成
/// =不动、D 首启+随机生成=播种并走 banner 分支；迁移三态：明文回写、
/// 已哈希跳过、空表直通。环境变量进程全局态，串单测试执行（同文件约定）。
#[tokio::test]
async fn seed_admin_and_migrate_plaintext_passwords_lifecycle() {
    use agentos_engine::store::SqliteStore;

    fn fresh_store() -> Arc<dyn agentos_core::traits::StorageBackend> {
        Arc::new(SqliteStore::open_memory().expect("内存库创建失败"))
    }

    // ── 迁移：空表直通 ──
    let store = fresh_store();
    migrate_plaintext_passwords(store.clone())
        .await
        .expect("空表迁移应直通");

    // ── 迁移：明文行哈希化回写；已哈希行跳过 ──
    let now = chrono::Utc::now().to_rfc3339();
    let mk_user = |uid: &str, name: &str, pw: String| UserRecord {
        user_id: uid.to_string(),
        username: name.to_string(),
        password: pw,
        email: None,
        role: "user".to_string(),
        tenant_id: "default".to_string(),
        created_at: now.clone(),
        last_login_at: None,
        must_change_password: false,
    };
    store
        .create_user(&mk_user("u-plain", "plain_user", "明文口令".to_string()))
        .await
        .expect("建明文用户失败");
    let hashed = agentos_http::auth::hash_password("已是哈希").unwrap();
    store
        .create_user(&mk_user("u-hashed", "hashed_user", hashed))
        .await
        .expect("建哈希用户失败");
    migrate_plaintext_passwords(store.clone())
        .await
        .expect("明文迁移不应失败");
    let migrated = store
        .get_user_by_id("u-plain")
        .await
        .expect("查询失败")
        .expect("用户行应在");
    assert!(
        agentos_http::auth::is_password_hash(&migrated.password),
        "明文行迁移后必须是哈希"
    );
    assert!(
        agentos_http::auth::verify_password("明文口令", &migrated.password),
        "迁移哈希须能验出原口令"
    );
    let untouched = store
        .get_user_by_id("u-hashed")
        .await
        .expect("查询失败")
        .expect("用户行应在");
    assert!(
        agentos_http::auth::verify_password("已是哈希", &untouched.password),
        "已哈希行不应被改写"
    );

    // ── 播种 A：首启 + 显式口令 → 播种 admin（哈希、无改密标记）──
    std::env::set_var("AGENTOS_ADMIN_PASSWORD", "seed-phase-pw");
    let store = fresh_store();
    seed_admin_user(store.clone()).await;
    let admin = store
        .get_user_by_id("00000000-0000-0000-0000-000000000001")
        .await
        .expect("查询失败")
        .expect("首启必须播种 admin");
    assert_eq!(admin.username, "admin");
    assert_eq!(admin.tenant_id, "default");
    assert!(
        !admin.must_change_password,
        "env 播种口令是操作员自选事实源，不得强制改密"
    );
    assert!(
        agentos_http::auth::verify_password("seed-phase-pw", &admin.password),
        "播种口令须与环境变量一致"
    );

    // ── 播种 B：已存在 + 显式新口令 → 重置 ──
    std::env::set_var("AGENTOS_ADMIN_PASSWORD", "reset-phase-pw");
    seed_admin_user(store.clone()).await;
    let admin = store
        .get_user_by_id("00000000-0000-0000-0000-000000000001")
        .await
        .expect("查询失败")
        .expect("admin 应在");
    assert!(
        agentos_http::auth::verify_password("reset-phase-pw", &admin.password),
        "显式新口令必须重置旧口令"
    );

    // ── 播种 C：已存在 + 随机生成 → 不重置 ──
    std::env::remove_var("AGENTOS_ADMIN_PASSWORD");
    seed_admin_user(store.clone()).await;
    let admin = store
        .get_user_by_id("00000000-0000-0000-0000-000000000001")
        .await
        .expect("查询失败")
        .expect("admin 应在");
    assert!(
        agentos_http::auth::verify_password("reset-phase-pw", &admin.password),
        "随机生成口令不得重置既有口令"
    );

    // ── 播种 D：首启 + 随机生成 → 播种且口令为合法哈希 ──
    let store = fresh_store();
    seed_admin_user(store.clone()).await;
    let admin = store
        .get_user_by_id("00000000-0000-0000-0000-000000000001")
        .await
        .expect("查询失败")
        .expect("随机首启也必须播种 admin");
    assert!(
        agentos_http::auth::is_password_hash(&admin.password),
        "随机口令同样落哈希"
    );
    assert!(
        admin.must_change_password,
        "随机生成口令无人持久持有，须标记首登强制改密"
    );
    std::env::remove_var("AGENTOS_ADMIN_PASSWORD");
}

/// 插件根目录发现（真实临时目录）：不存在根=空；二级嵌套 plugin.json 的
/// 父目录入列；plugin.yaml 同权；同父多插件去重。
#[test]
fn discover_plugin_roots_parents_and_dedup() {
    let tmp = tempfile::tempdir().expect("tempdir");
    let base = tmp.path().join("plugins");
    // 不存在的根
    assert!(discover_plugin_roots(&tmp.path().join("nope")).is_empty());

    // 空目录（无任何插件）= 空
    std::fs::create_dir_all(base.join("empty")).unwrap();
    assert!(discover_plugin_roots(&base).is_empty());

    // tools/simple/plugin.json（二级嵌套）→ 父目录 tools 入列
    std::fs::create_dir_all(base.join("tools").join("simple")).unwrap();
    std::fs::write(base.join("tools").join("simple").join("plugin.json"), "{}").unwrap();
    // 另一父下 yaml 插件 + 同父第二插件（去重）
    std::fs::create_dir_all(base.join("sys").join("a")).unwrap();
    std::fs::create_dir_all(base.join("sys").join("b")).unwrap();
    std::fs::write(base.join("sys").join("a").join("plugin.yaml"), "{}").unwrap();
    std::fs::write(base.join("sys").join("b").join("plugin.json"), "{}").unwrap();

    let mut roots = discover_plugin_roots(&base);
    roots.sort();
    let expect_tools = base.join("tools").to_string_lossy().to_string();
    let expect_sys = base.join("sys").to_string_lossy().to_string();
    assert_eq!(
        roots,
        vec![expect_sys, expect_tools],
        "父目录去重后恰为 tools 与 sys 两个扫描根"
    );
}

/// 用户数据面插件根解析（零回落，ADR 2026-11-07 §2.2）：env 显式生效；
/// 未设/空白 = None（绝不推导 OS 标准目录）。
#[test]
fn user_plugins_dir_env_first_no_fallback_without_env() {
    // 与 build_plugin_loader_wires_config_root 互斥：同读 AGENTOS_USER_* 进程全局态
    let _lock = user_space_env_lock();
    std::env::set_var("AGENTOS_USER_PLUGINS_DIR", "D:/custom/plugins");
    assert_eq!(
        resolve_user_plugins_dir(),
        Some(PathBuf::from("D:/custom/plugins"))
    );

    // 空白值视同未设置 → 分区缺席；用户根也未设 → None（零回落）
    std::env::set_var("AGENTOS_USER_PLUGINS_DIR", "   ");
    let saved_user_root = std::env::var("AGENTOS_USER_ROOT").ok();
    std::env::remove_var("AGENTOS_USER_ROOT");
    assert_eq!(
        resolve_user_plugins_dir(),
        None,
        "未显式交付 = None（不做 OS 目录推导）"
    );
    if let Some(v) = saved_user_root {
        std::env::set_var("AGENTOS_USER_ROOT", v);
    }
    std::env::remove_var("AGENTOS_USER_PLUGINS_DIR");
}

/// 私有内存采样（Windows 真实 API 冒烟）：进程自身采样必然成功且量级
/// 合理（> 1MB——测试进程不可能更小）。
#[cfg(windows)]
#[test]
fn sample_private_bytes_returns_plausible_value() {
    let bytes = sample_private_bytes().expect("进程采样不应失败");
    assert!(bytes > 1024 * 1024, "采样值量级不合理: {bytes}");
}

/// 工作集采样（Windows 真实 API 冒烟）：量级合理，且不超过提交内存
/// （工作集是提交的子集——同一次 K32GetProcessMemoryInfo 读回两口径）。
#[cfg(windows)]
#[test]
fn sample_working_set_bytes_returns_plausible_value() {
    let working_set = sample_working_set_bytes().expect("进程采样不应失败");
    let commit = sample_private_bytes().expect("进程采样不应失败");
    assert!(working_set > 1024 * 1024, "采样值量级不合理: {working_set}");
    assert!(
        working_set <= commit,
        "工作集 {working_set} 不应大于提交 {commit}"
    );
}

/// commit 相对保留闸判定（纯函数，ADR 2026-11-16）四组：正例（倍率超限）、
/// 反例（倍率未超/恰等于 ratio×ws 严格不算）、floor 豁免（倍率超但绝对量
/// 低于下限不判——小工作集倍率噪声防线）、极端与单调（ws=0 退化、ratio
/// 收紧翻转结果）。
#[test]
fn retention_breach_ratio_floor_and_strictness() {
    // 正例：commit 2000 / ws 1000 @ ratio 1.5 → 倍率 2.0 超限
    assert!(retention_breach(2000, 1000, 1.5, 0));
    // 反例：倍率未超
    assert!(!retention_breach(1400, 1000, 1.5, 0));
    // 临界：恰等于 ratio×ws（1500=1.5×1000）严格不算超
    assert!(!retention_breach(1500, 1000, 1.5, 0));
    // floor 豁免：倍率超（500/100=5.0）但绝对量低于 1024 下限 → 不判
    assert!(!retention_breach(500, 100, 1.5, 1024));
    // 同倍率量级、绝对量过 floor → 判
    assert!(retention_breach(2000, 400, 1.5, 1024));
    // commit 恰等于 floor：严格大于才过，恰等不算
    assert!(!retention_breach(1024, 10, 1.5, 1024));
    // ws=0 极端：过 floor 即纯倍率退化判定（无除法，不爆炸）
    assert!(retention_breach(2048, 0, 1.5, 1024));
    // ratio 单调性：同读数，倍率闸收紧（3.0）翻转结果
    assert!(!retention_breach(2000, 1000, 3.0, 0));
}

/// commit 保留闸倍率解析：未设置=默认 1.8 启用；显式正值生效；0/负/非法
/// =禁用该闸（None）。环境变量进程全局态，分支串单测试执行（同文件约定）。
#[test]
fn commit_retention_ratio_env_defaults_and_overrides() {
    std::env::remove_var("AGENTOS_MEM_COMMIT_RATIO");
    assert_eq!(
        resolve_commit_retention_ratio(),
        Some(1.8),
        "未设置=默认 1.8 启用"
    );

    std::env::set_var("AGENTOS_MEM_COMMIT_RATIO", "2.0");
    assert_eq!(
        resolve_commit_retention_ratio(),
        Some(2.0),
        "显式正值覆盖默认"
    );

    std::env::set_var("AGENTOS_MEM_COMMIT_RATIO", "0");
    assert_eq!(resolve_commit_retention_ratio(), None, "0=禁用该闸");

    std::env::set_var("AGENTOS_MEM_COMMIT_RATIO", "-1.5");
    assert_eq!(
        resolve_commit_retention_ratio(),
        None,
        "负倍率恒真无意义=按非法禁用"
    );

    std::env::set_var("AGENTOS_MEM_COMMIT_RATIO", "bogus");
    assert_eq!(resolve_commit_retention_ratio(), None, "非法值=禁用该闸");

    std::env::remove_var("AGENTOS_MEM_COMMIT_RATIO");
}

/// commit/RSS 比 WARN 阈值解析（KPI 契约②）：未设置 = 默认 1.5（行为与
/// 默认一致）；显式设 1.3 = warn 阈值取 1.3；0/负/非法回落默认（fail-soft，
/// 与 resolve_commit_retention_ratio 同型）。环境变量进程全局态，分支串
/// 单测试执行（同文件约定）。
#[test]
fn commit_rss_warn_ratio_env_defaults_and_overrides() {
    std::env::remove_var("AGENTOS_MEM_COMMIT_RATIO_WARN");
    assert_eq!(resolve_commit_rss_warn_ratio(), 1.5, "未设置 = 默认 1.5");

    std::env::set_var("AGENTOS_MEM_COMMIT_RATIO_WARN", "1.3");
    assert_eq!(
        resolve_commit_rss_warn_ratio(),
        1.3,
        "显式设 1.3 = warn 阈值取 1.3"
    );

    std::env::set_var("AGENTOS_MEM_COMMIT_RATIO_WARN", "0");
    assert_eq!(
        resolve_commit_rss_warn_ratio(),
        1.5,
        "0 回落默认（fail-soft）"
    );

    std::env::set_var("AGENTOS_MEM_COMMIT_RATIO_WARN", "-2.0");
    assert_eq!(resolve_commit_rss_warn_ratio(), 1.5, "负值回落默认");

    std::env::set_var("AGENTOS_MEM_COMMIT_RATIO_WARN", "bogus");
    assert_eq!(resolve_commit_rss_warn_ratio(), 1.5, "非法值回落默认");

    std::env::remove_var("AGENTOS_MEM_COMMIT_RATIO_WARN");
}

/// 排水活跃度门控判定（KE-5 修法 b4 纯函数）六组：空闲放行（两信号皆空）、
/// 在飞 run 独立触发（与调用读数无关）、静默窗内调用触发、窗边界（恰等于
/// 窗长不算活跃，严格小于才算——与 retention_breach「严格大于」同边界哲学）、
/// 从未调用 = None、静默窗 0 = 门控整体关闭（b4 前行为：到达判据即排水）。
#[test]
fn drain_activity_busy_or_conditions_and_zero_window_off() {
    let pipe_a = "pipe-a".to_string();

    // 空闲：无在飞 run、无调用记账 → 放行排水
    assert_eq!(drain_activity_busy(&[], None, 300), None);

    // 在飞 run 非空 → 活跃（原因携带管道 id），与调用读数无关
    let busy = drain_activity_busy(&[pipe_a.clone()], None, 300).expect("在飞 run 必须判活跃");
    assert!(
        busy.contains("pipe-a"),
        "缓期原因须携带在飞管道标识，got: {busy}"
    );

    // 无在飞 run、最近调用 120s < 静默窗 300s → 活跃（run 间空隙面）
    let busy = drain_activity_busy(&[], Some(120), 300).expect("窗内调用必须判活跃");
    assert!(
        busy.contains("120"),
        "缓期原因须携带调用距今秒数，got: {busy}"
    );

    // 窗边界：恰等于窗长（300 = 300）不算活跃——静默窗语义是「窗内有过调用」，
    // 达到窗长即已静默整窗（严格小于才算，与保留闸「严格大于」同哲学）
    assert_eq!(drain_activity_busy(&[], Some(300), 300), None);
    // 窗外（>300s）→ 放行
    assert_eq!(drain_activity_busy(&[], Some(301), 300), None);

    // 从未调用（None 读数）+ 无在飞 → 放行（MockInvoker 默认读数语义）
    assert_eq!(drain_activity_busy(&[], None, 300), None);

    // 静默窗 0 = 门控整体关闭：即使两信号都活跃也放行（b4 前行为回退口）
    assert_eq!(
        drain_activity_busy(&[pipe_a], Some(0), 0),
        None,
        "quiet_secs=0 必须整体关闭门控"
    );
}

/// 排水活跃度门控静默窗解析：未设置=默认 300；显式正值生效；显式 0=关闭
/// 门控（b4 前行为，运行时可回退口）；非法值回落默认（fail-soft）。环境
/// 变量进程全局态，分支串单测试执行（同文件约定）。
#[test]
fn drain_quiet_secs_env_defaults_and_overrides() {
    std::env::remove_var("AGENTOS_MEM_DRAIN_QUIET_SECS");
    assert_eq!(
        resolve_drain_quiet_secs(),
        300,
        "未设置 = 默认 300（宿主空闲卸载同量级）"
    );

    std::env::set_var("AGENTOS_MEM_DRAIN_QUIET_SECS", "600");
    assert_eq!(resolve_drain_quiet_secs(), 600, "显式正值覆盖默认");

    std::env::set_var("AGENTOS_MEM_DRAIN_QUIET_SECS", "0");
    assert_eq!(
        resolve_drain_quiet_secs(),
        0,
        "显式 0 = 门控关闭（回 b4 前行为）"
    );

    std::env::set_var("AGENTOS_MEM_DRAIN_QUIET_SECS", "bogus");
    assert_eq!(resolve_drain_quiet_secs(), 300, "非法值回落默认");

    std::env::remove_var("AGENTOS_MEM_DRAIN_QUIET_SECS");
}

/// 保留闸绝对下限解析：未设置=默认 500；显式正值生效；0/非法回落默认
/// （配置项非开关，与 AGENTOS_HOST_EST_COMMIT_MB 同构——闸的开关语义由
/// ratio 承载，floor 只调防线高度）。
#[test]
fn retention_floor_env_defaults_and_overrides() {
    std::env::remove_var("AGENTOS_MEM_RETENTION_FLOOR_MB");
    assert_eq!(resolve_retention_floor_mb(), 500, "未设置=默认 500");

    std::env::set_var("AGENTOS_MEM_RETENTION_FLOOR_MB", "2048");
    assert_eq!(resolve_retention_floor_mb(), 2048, "显式正值生效");

    std::env::set_var("AGENTOS_MEM_RETENTION_FLOOR_MB", "0");
    assert_eq!(resolve_retention_floor_mb(), 500, "0 非开关语义，回落默认");

    std::env::set_var("AGENTOS_MEM_RETENTION_FLOOR_MB", "bogus");
    assert_eq!(resolve_retention_floor_mb(), 500, "非法值回落默认");

    std::env::remove_var("AGENTOS_MEM_RETENTION_FLOOR_MB");
}

/// 保留闸计数状态机（ADR 2026-11-16）：连续 3 次命中才升级排空（前两次
/// purge 清扫）；任一未命中清零重计（打断后重计 2 次仍只 purge，绝不凭
/// 历史凑数升级）；缺数 reset 与未命中间构；命中期 commit 序列随命中累积、
/// 清零连序列一起清（升级 WARN 定性判据的供给面）。
#[test]
fn retention_guard_counts_three_consecutive_then_drains() {
    // 恰好连续 3 次 → Purge, Purge, Drain；序列随命中累积
    let mut guard = RetentionGuardState::default();
    assert_eq!(guard.observe(true, 2000), RetentionAction::Purge);
    assert_eq!(guard.streak(), 1);
    assert_eq!(guard.observe(true, 2500), RetentionAction::Purge);
    assert_eq!(guard.streak(), 2);
    assert_eq!(guard.hit_commits_mb(), &[2000, 2500]);
    assert_eq!(guard.observe(true, 3000), RetentionAction::Drain);
    assert_eq!(
        guard.hit_commits_mb(),
        &[2000, 2500, 3000],
        "升级拍序列必须含全部三次命中读数"
    );

    // 未命中清零：2 次命中后打断，重计 2 次仍只 purge、绝不升级
    let mut guard = RetentionGuardState::default();
    assert_eq!(guard.observe(true, 2000), RetentionAction::Purge);
    assert_eq!(guard.observe(true, 2500), RetentionAction::Purge);
    assert_eq!(guard.observe(false, 100), RetentionAction::Idle);
    assert_eq!(guard.streak(), 0);
    assert!(guard.hit_commits_mb().is_empty(), "清零必须连序列一起清");
    assert_eq!(guard.observe(true, 2000), RetentionAction::Purge);
    assert_eq!(
        guard.observe(true, 9999),
        RetentionAction::Purge,
        "打断后重计 2 次不得升级"
    );
    assert_eq!(guard.observe(true, 9999), RetentionAction::Drain);

    // 采样缺数 reset 保守清零（不跨数据缺口升级）
    let mut guard = RetentionGuardState::default();
    assert_eq!(guard.observe(true, 2000), RetentionAction::Purge);
    guard.reset();
    assert_eq!(guard.streak(), 0);
    assert!(guard.hit_commits_mb().is_empty());
    assert_eq!(
        guard.observe(true, 2000),
        RetentionAction::Purge,
        "reset 后重计"
    );
}

// ===== 用户根 .env 引导装载（2026-11-17）=====

use super::boot_env::{apply_env_file_entries, parse_env_file_content};

/// 解析闭集：基础 KEY=VALUE / 注释 / 空行 / CRLF / 成对引号 / 非法行跳过。
#[test]
fn env_file_parse_subset() {
    let content = "# 注释行\r\n\r\nAGENTOS_MEM_WATERMARK_MB=1536\r\n  KEY_A =  value_x  \r\nKEY_B=\"quoted val\"\r\nKEY_C='sq val'\r\nno_equals_line\r\nKEY_EMPTY=\r\n=NO_KEY\r\n#AGENTOS_HIDDEN=1\r\n";
    let entries = parse_env_file_content(content);
    assert_eq!(
        entries,
        vec![
            ("AGENTOS_MEM_WATERMARK_MB".to_string(), "1536".to_string()),
            ("KEY_A".to_string(), "value_x".to_string()),
            ("KEY_B".to_string(), "quoted val".to_string()),
            ("KEY_C".to_string(), "sq val".to_string()),
        ],
        "空值/无等号/空键/注释行全部跳过，键值 trim，成对引号剥除"
    );
}

/// BOM 剥除：带 BOM 首行键正常解析。
#[test]
fn env_file_parse_strips_bom() {
    let entries = parse_env_file_content("\u{feff}KEY_BOM=1\n");
    assert_eq!(entries, vec![("KEY_BOM".to_string(), "1".to_string())]);
}

/// ambient 优先：进程环境已有键不被文件覆盖；未设键注入；契约键排除。
#[test]
fn env_file_apply_ambient_wins_and_excludes() {
    const AMBIENT_KEY: &str = "AGENTOS_TEST_ENV_FILE_AMBIENT_KEY";
    const FRESH_KEY: &str = "AGENTOS_TEST_ENV_FILE_FRESH_KEY";
    std::env::remove_var(AMBIENT_KEY);
    std::env::remove_var(FRESH_KEY);
    std::env::set_var(AMBIENT_KEY, "from_ambient");

    let entries = vec![
        (AMBIENT_KEY.to_string(), "from_file".to_string()),
        (FRESH_KEY.to_string(), "from_file".to_string()),
        ("AGENTOS_ADMIN_PASSWORD".to_string(), "leaked".to_string()),
        ("AGENTOS_USER_ROOT".to_string(), "C:/elsewhere".to_string()),
        ("AGENTOS_KERNEL_PORT".to_string(), "1234".to_string()),
        ("AGENTOS_BIND".to_string(), "0.0.0.0".to_string()),
        ("AGENTOS_INSTANCE_CONFIG".to_string(), "x".to_string()),
        ("AGENTOS_PLUGINS_DIR".to_string(), "x".to_string()),
    ];
    let (applied, skipped_ambient, skipped_excluded) = apply_env_file_entries(&entries);
    assert_eq!(
        (applied, skipped_ambient, skipped_excluded),
        (1, 1, 6),
        "只有未设的非契约键被注入"
    );
    assert_eq!(
        std::env::var(AMBIENT_KEY).unwrap(),
        "from_ambient",
        "ambient 值绝不被文件覆盖"
    );
    assert_eq!(std::env::var(FRESH_KEY).unwrap(), "from_file");

    std::env::remove_var(AMBIENT_KEY);
    std::env::remove_var(FRESH_KEY);
}

/// fail-open：AGENTOS_USER_ROOT 未设 / 指向不存在目录时静默无操作不 panic。
#[test]
fn env_file_load_missing_root_and_file_are_noop() {
    // 与 boot 种子 git 化测试互斥：同写 AGENTOS_USER_ROOT 进程全局态，
    // 并行须串行——缺锁会把 boot 测试刚设的用户根撕掉，git 化降级假失败。
    let _lock = user_space_env_lock();
    std::env::remove_var("AGENTOS_USER_ROOT");
    super::boot_env::load_user_root_env_file();

    let dir = std::env::temp_dir().join(format!(
        "agentos_env_file_test_{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::env::set_var("AGENTOS_USER_ROOT", &dir);
    super::boot_env::load_user_root_env_file();
    assert!(!dir.join(".env").exists());
    std::env::remove_var("AGENTOS_USER_ROOT");
    let _ = std::fs::remove_dir(&dir);
}

// ── boot 静默段阶段日志（2026-11-20 启动优化 A）──

/// fmt 层写面捕获：事件字节收进共享缓冲供断言。
#[derive(Clone)]
struct VecWriter(std::sync::Arc<std::sync::Mutex<Vec<u8>>>);

impl std::io::Write for VecWriter {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        self.0.lock().unwrap().extend_from_slice(buf);
        Ok(buf.len())
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

impl<'a> tracing_subscriber::fmt::MakeWriter<'a> for VecWriter {
    type Writer = VecWriter;
    fn make_writer(&'a self) -> Self::Writer {
        self.clone()
    }
}

fn stage_log_capture() -> (
    std::sync::Arc<std::sync::Mutex<Vec<u8>>>,
    impl tracing::Subscriber,
) {
    let buf = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
    let subscriber = tracing_subscriber::fmt::Subscriber::builder()
        .with_ansi(false)
        .with_writer(VecWriter(buf.clone()))
        .finish();
    (buf, subscriber)
}

/// 同步阶段包装落 start/done 两条 info!：stage 字段 start/done 各一条、
/// done 带 elapsed_ms 耗时字段、返回值原样透传——装机慢 boot 日志直读可归因
/// 的验收车道（2026-11-20 02:08Z boot 27s 零日志不可归因回归）。
#[test]
fn boot_stage_sync_logs_start_done_with_elapsed() {
    let (buf, subscriber) = stage_log_capture();
    tracing::subscriber::with_default(subscriber, || {
        let out = super::boot_env::run_boot_stage("reap_orphan_runs", || 41 + 1);
        assert_eq!(out, 42, "同步包装透传返回值");
    });
    let text = String::from_utf8(buf.lock().unwrap().clone()).unwrap();
    assert!(
        text.contains("boot stage start") && text.contains("boot stage done"),
        "start/done 两条阶段日志必须都在场: {text}"
    );
    assert_eq!(
        text.matches("stage=\"reap_orphan_runs\"").count(),
        2,
        "stage 字段 start/done 各一条: {text}"
    );
    assert!(text.contains("elapsed_ms="), "done 必须带耗时字段: {text}");
}

/// 异步阶段包装同样落 start/done：await 前后各一条（trace/blob 清扫车道
/// 同款包装，与同步包装共享受害断言）。
#[test]
fn boot_stage_async_logs_wrap_await() {
    let (buf, subscriber) = stage_log_capture();
    tracing::subscriber::with_default(subscriber, || {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_time()
            .build()
            .unwrap();
        rt.block_on(async {
            let out = super::boot_env::run_boot_stage_async("trace_retention_purge", async {
                tokio::time::sleep(std::time::Duration::from_millis(1)).await;
                "purged"
            })
            .await;
            assert_eq!(out, "purged", "异步包装透传 future 输出");
        });
    });
    let text = String::from_utf8(buf.lock().unwrap().clone()).unwrap();
    assert_eq!(
        text.matches("stage=\"trace_retention_purge\"").count(),
        2,
        "start/done 各一条: {text}"
    );
    assert!(
        text.contains("boot stage start") && text.contains("boot stage done"),
        "start/done 两条阶段日志必须都在场: {text}"
    );
    assert!(text.contains("elapsed_ms="), "done 必须带耗时字段: {text}");
}

/// 后台阶段包装：`op` 在阻塞池执行、调用方不被阻塞（并发性来自
/// spawn_blocking），结果经 join 句柄原样交回——收口点由调用方决定
/// （state 真值面对账与 G2 探测并行的落地契约）。
/// 时序用通道握手而非 sleep：op 阻塞等待放行，期间调用方必须能继续执行。
#[tokio::test]
async fn spawn_boot_stage_runs_op_off_caller_and_returns_result() {
    let (started_tx, started_rx) = std::sync::mpsc::channel::<()>();
    let (release_tx, release_rx) = std::sync::mpsc::channel::<()>();
    let runs = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let counter = runs.clone();
    let handle = super::boot_env::spawn_boot_stage("state_truth_reconcile", move || {
        started_tx.send(()).expect("started 通道");
        release_rx.recv().expect("release 通道");
        counter.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        7usize
    });
    started_rx.recv().expect("op 已启动");
    // 调用方仍持执行权（未被 op 阻塞）：放行 op 后收口拿结果。
    release_tx.send(()).expect("放行 op");
    assert_eq!(handle.await.expect("op 正常完成"), 7, "结果原样交回");
    assert_eq!(
        runs.load(std::sync::atomic::Ordering::SeqCst),
        1,
        "op 只执行一次"
    );
}

/// panic 不被吞：以 JoinError 如实交回（调用方据此告警，内核不静默）。
#[tokio::test]
async fn spawn_boot_stage_surfaces_panic_as_join_error() {
    let handle = super::boot_env::spawn_boot_stage("state_truth_reconcile", || -> u8 {
        panic!("boom");
    });
    let joined = handle.await;
    assert!(
        joined.is_err(),
        "op panic 必须以 JoinError 交回: {joined:?}"
    );
}
