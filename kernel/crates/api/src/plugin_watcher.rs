// @feature: FP-0.2.一 插件协议 插件热发现与 G2 契约观测（venv 检查语义收窄刀2） | @ci: rust-test
//! 插件目录运行时自动发现（hot-discover）。
//!
//! 启动期一次性扫描之后，内核原先不会感知运行时新增的插件目录：只有客户端显式
//! `POST /api/v1/plugins/reload-all` 才会重扫。本模块补上"触发源"——
//! 用 notify 文件监听 + 轮询兜底（防 Docker volume / WSL / 网络盘上 notify 丢事件）
//! 两条路径，经防抖后串行调用既有 `discover_new_plugins()` + `register_new_plugins()`，
//! 让丢进 `plugins/` 的新插件 tools/route_signals 立即生效，无需重启内核。
//!
//! cdylib 集合变更自动重启（A3）：sidecar 插件可热注册，但
//! InProcess(cdylib) 插件的装/卸/换受 dlclose 死结限制无法热更新（invoker 侧只
//! warn "restart kernel"）。watcher 在每轮 sync 时对比 InProcess 插件 id 集合，
//! 新增或消失都视为变更 → 经注入的 restart hook 触发 G8 优雅重启（排空 + exit 75，
//! 复用 `routes::drain_and_exit75`）。开关：`AGENTOS_AUTO_RESTART_ON_CDYLIB_CHANGE`
//! （默认开，设 `0` 关闭只记日志）；`AGENTOS_DISABLE_SELF_EXIT=1` 逃生门语义由
//! 排空函数内部复用（只排空不退出）。产物文件变化检测（同 id 换 .dll）属 invoker
//! 面，不在此处。
//!
//! 设计：把"发现→diff→注册"的核心逻辑下沉为纯函数 [`apply_discovered_plugins`]，
//! 时序/IO（notify、轮询、mpsc）只负责触发，便于无 flaky 单测。
//!
//! [来源: plugins 热更新调研 / reload-all 端点复用]

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU32, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use agentos_core::traits::{
    CapabilityRegistry, HostType, PluginInvoker, PluginManifest, ToolCapability,
};
use agentos_core::types::PluginError;
use agentos_invoker::verify::{
    compare_tools, declared_with_services, parse_actual_tools, rejected_tool_names, ActualTool,
};
use agentos_plugin_loader::{
    output_schema_error, provides_methods_unbacked, CapabilityRegistryImpl, PluginEnablement,
    PluginEnablementCache, PluginScopeRegistry, ServiceSurface,
};
use futures_util::stream::{self, StreamExt};
use tokio::sync::mpsc::{self, UnboundedSender};
use tokio::sync::RwLock;
use tracing::{info, warn};

use crate::plugin_lifecycle::register_new_plugins;
use crate::plugin_verify_ledger::VerifyLedger;

/// 热发现 manifest 共享存储：watcher 每轮 sync 后把新增插件 manifest 合并进
/// `AppState.manifests`（按 id 去重的增量合并），保证 /api/v1/plugins 状态列表、
/// re-enable 重注册、actions/execute 命令查找等 manifest 消费面与注册表一致。
pub type ManifestsStore = Arc<RwLock<Vec<PluginManifest>>>;

/// 默认防抖窗口：plugin 目录创建会触发多次 notify 事件，收口到 300ms 内合并一次。
pub const DEFAULT_DEBOUNCE: std::time::Duration = std::time::Duration::from_millis(300);

/// 默认轮询兜底间隔：notify 不可靠环境（Docker/WSL）下保底发现新插件。
/// 1 分钟 = notify 失效时的低频兜底；正常环境变更全由 notify 事件驱动，
/// 轮询只兜底不抢跑。
pub const DEFAULT_POLL_INTERVAL: std::time::Duration = std::time::Duration::from_secs(60);

/// 默认同步冷却基值（1c 风暴降噪，2026-11-18）：完整发现循环之间的最小间隔。
///
/// 防抖（[`DEFAULT_DEBOUNCE`]）只合并窗口内事件——编辑风暴期波次间隔稍大于
/// 防抖窗就会各跑一整轮全量 discover（100+ 清单跨全部根枚举+校验；装机实测
/// 19:05/19:31/19:35 反复 "Manifest validated" + Same-id 裁决波，放大合宿
/// 装载扫描）。冷却把风暴期 sync 频率钳到基值，连续无变化轮按 ×2 退避
/// （上限 = 轮询间隔，见 [`sync_cooldown_for`]）。可经
/// `AGENTOS_PLUGIN_WATCHER_COOLDOWN_MS` 覆盖。
pub const DEFAULT_SYNC_COOLDOWN: std::time::Duration = std::time::Duration::from_millis(1000);

/// 解析 `AGENTOS_PLUGIN_WATCHER_COOLDOWN_MS`（1c 冷却基值覆盖；非法/缺省回默认）。
fn sync_cooldown_from_env() -> std::time::Duration {
    match std::env::var("AGENTOS_PLUGIN_WATCHER_COOLDOWN_MS") {
        Ok(raw) => raw
            .trim()
            .parse::<u64>()
            .ok()
            .filter(|v| *v > 0)
            .map_or(DEFAULT_SYNC_COOLDOWN, std::time::Duration::from_millis),
        Err(_) => DEFAULT_SYNC_COOLDOWN,
    }
}

/// 同步冷却（纯函数）：连续无变化轮次 → 本轮应等待的最小间隔。
///
/// `idle_streak = 0`（上轮有变化/首轮）→ 基值（风暴期波次合并的最小窗）；
/// 连续无变化 → ×2 指数退避；上限恒为 `max`（生产传轮询间隔——退避永不
/// 吞轮询节奏，无变化期零额外延迟）。无 IO 无时钟，可同步单测。
pub fn sync_cooldown_for(idle_streak: u32, base: Duration, max: Duration) -> Duration {
    let factor = 2u32.saturating_pow(idle_streak.min(30));
    base.saturating_mul(factor).min(max)
}

/// 无变化轮判定（1c 退避依据）：报告任一变更面非空即「有变化」——新增/
/// 变更/卸载/连带卸载/cdylib 集合变更/漂移/依赖拒绝任一出现都重置退避。
fn report_has_changes(report: &SyncReport) -> bool {
    !report.new_plugin_ids.is_empty()
        || !report.changed_plugin_ids.is_empty()
        || !report.uninstalled.is_empty()
        || !report.cascade_uninstalled.is_empty()
        || !report.drifted_plugins.is_empty()
        || !report.dependency_rejected.is_empty()
        || report.cdylib_change.is_some()
}

/// 进程级 G2 tools/list 观测失败累计（重试退避穷尽后探测通道仍不可用）。
///
/// 唯一 inc 点 = [`g2_verify_and_sanitize`] 的 `Err` 分支（spawn_failed=true
/// 路径）。此前仅 tracing 日志，监控面无处可采（装机插件组事故 2026-10-17
/// 卡5/卡9）。形态 = crate 自采静态 + 内核 flush 节拍采样（同 mcp
/// `reverse_call_levels` 先例），聚合器侧以 `kernel` 命名空间的
/// `mcp.tools_list_observe_fail_total` counter 暴露。
static G2_TOOLS_LIST_OBSERVE_FAIL_TOTAL: AtomicU64 = AtomicU64::new(0);

/// 进程级 tools/list 解析 malformed 条目累计（缺 name / tools 非数组等被
/// `parse_actual_tools` 跳过的条目数）。与观测失败分键：前者是探测通道级
/// 故障（整次 tools/list 不可用），后者是数据级异常（列表可用但有坏条目，
/// 事故当天的「tools/list 吐非法」即此形态）。聚合器侧名
/// `mcp.tools_list_malformed_total`。
static TOOLS_LIST_MALFORMED_TOTAL: AtomicU64 = AtomicU64::new(0);

/// 内核指标 flush 节拍的采样口：G2 观测失败累计次数（进程启动以来）。
pub fn g2_tools_list_observe_fail_total() -> u64 {
    G2_TOOLS_LIST_OBSERVE_FAIL_TOTAL.load(Ordering::Relaxed)
}

/// 内核指标 flush 节拍的采样口：tools/list malformed 条目累计数（进程启动以来）。
pub fn tools_list_malformed_total() -> u64 {
    TOOLS_LIST_MALFORMED_TOTAL.load(Ordering::Relaxed)
}

/// cdylib（InProcess）插件集合变更（A3：触发 G8 优雅重启的判据）。
///
/// 只看插件 id 集合的进出（新增/消失）；同 id 换产物文件（.dll 重编译）属
/// invoker 面的 stale 检测，不在此处。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CdylibChange {
    /// 本轮新出现的 InProcess 插件 id。
    pub added: Vec<String>,
    /// 本轮消失（目录被删/manifest 不再扫描到）的 InProcess 插件 id。
    pub removed: Vec<String>,
}

/// 一次发现同步的结果（纯数据，便于断言）。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct SyncReport {
    /// 本次新注册的插件 id（已注册过的不在内）。
    pub new_plugin_ids: Vec<String>,
    /// 本次注册的 tool 总数（仅 plugin_type==Tool 计入）。
    pub tools_registered: usize,
    /// 本次注册的插件 HTTP 端点数（写入 capability_registry → /ext/* catch-all 立即转发）。
    pub http_routes_registered: usize,
    /// G2：本次发现但**判定漂移**的插件 id（安装期一致性校验——声明 vs 实际
    /// 暴露不一致的工具记入 rejected_tools，声明 schema 保留在工具面、调用时
    /// 显式失败；其余能力照常注册；报告可见不静默）。
    pub drifted_plugins: Vec<String>,
    /// Phase 0（注册闸 L1）：本轮被 enablement profile 过滤（disabled）而未注册的
    /// 插件数——热发现路径与启动期注册循环对齐，按 enablement profile 过滤。
    pub skipped_disabled: usize,
    /// Phase 0（注册闸服务依赖）：本轮因 `requires_services`
    /// 无人提供（能力角色/服务端点未注册）而被拒绝注册的**新**插件 id。
    pub dependency_rejected: Vec<String>,
    /// GAP-6：本轮检测到 manifest 变更并**已重注册**的插件 id（指纹对比）。
    pub changed_plugin_ids: Vec<String>,
    /// A3：本轮检测到的 InProcess(cdylib) 插件集合变更（无变更为 None）。
    /// consumer 据此经 restart hook 触发 G8 优雅重启。
    pub cdylib_change: Option<CdylibChange>,
    /// P1（卸载语义）：本轮目录从磁盘消失、能力被摘下（scope revoke / clear_plugin）
    /// 的已登记插件 id（参照全量发现集，disabled/G2 暂拒不算）。
    pub uninstalled: Vec<String>,
    /// P1（卸载语义）：因提供者被卸载、`requires_services` 不再满足而被连带摘下
    /// （fail-closed 级联）的插件 id——目录仍在，服务提供者回归后自动重注册。
    pub cascade_uninstalled: Vec<String>,
}

impl SyncReport {
    /// 无任何新增（用于 consumer 判空跳过日志）。
    pub fn is_empty(&self) -> bool {
        self.new_plugin_ids.is_empty() && self.changed_plugin_ids.is_empty()
    }
}

/// L0 纯函数：对比本轮全量 manifests 的 InProcess 插件 id 集合与已知集合。
///
/// `known` 为 `None` 时本轮只建立基线（返回 `None`，不触发重启）——避免"启动后
/// 首轮 sync 把启动期已存在的 cdylib 插件误判为新增"。之后每轮 diff：
/// 新增或消失都返回 `Some(CdylibChange)`，并把 `known` 推进为本轮集合。
/// 无 IO、无时序，可同步单测。
pub fn diff_cdylib_change(
    all_manifests: &[PluginManifest],
    known: &mut Option<HashSet<String>>,
) -> Option<CdylibChange> {
    let current: HashSet<String> = all_manifests
        .iter()
        .filter(|m| m.host_type == HostType::InProcess)
        .map(|m| m.id.clone())
        .collect();
    match known {
        None => {
            *known = Some(current);
            None
        }
        Some(prev) => {
            let added: Vec<String> = current.difference(prev).cloned().collect();
            let removed: Vec<String> = prev.difference(&current).cloned().collect();
            let change = if added.is_empty() && removed.is_empty() {
                None
            } else {
                Some(CdylibChange { added, removed })
            };
            *prev = current;
            change
        }
    }
}

/// 解析 `AGENTOS_AUTO_RESTART_ON_CDYLIB_CHANGE`（A3 开关，默认开）。
///
/// 未设 / 设任意非 "0" 值 → 开；仅显式 `0`（trim 后）关闭。
/// 纯函数（吃 Option<String> 而非直接读 env）——避免测试设置进程级环境变量的
/// 并发污染。
pub fn auto_restart_env_enabled(value: Option<String>) -> bool {
    !matches!(value, Some(v) if v.trim() == "0")
}

/// 检测到 cdylib 集合变更后的重启决策（纯逻辑，可单测）。
///
/// `enabled=false`（env 开关关闭）或无 hook 接线时只记日志不动作，返回是否触发。
/// hook 由装配方（agentos-kernel bin）注入：内部调 `routes::drain_and_exit75`
/// （排空在途 runs → AGENTOS_DISABLE_SELF_EXIT 未设时延迟 exit 75）。
fn trigger_cdylib_restart_if_enabled(
    change: &CdylibChange,
    hook: &Option<Arc<dyn Fn() + Send + Sync>>,
    enabled: bool,
) -> bool {
    if !enabled {
        warn!(
            target: "plugin_watcher",
            added = ?change.added,
            removed = ?change.removed,
            "InProcess(cdylib) plugin set changed but auto-restart disabled (AGENTOS_AUTO_RESTART_ON_CDYLIB_CHANGE=0); manual restart required"
        );
        return false;
    }
    match hook {
        Some(h) => {
            info!(
                target: "plugin_watcher",
                added = ?change.added,
                removed = ?change.removed,
                "InProcess(cdylib) plugin set changed -> triggering G8 graceful restart (drain + exit 75)"
            );
            h();
            true
        }
        None => {
            warn!(
                target: "plugin_watcher",
                added = ?change.added,
                removed = ?change.removed,
                "InProcess(cdylib) plugin set changed but no restart hook wired; manual restart required"
            );
            false
        }
    }
}

/// L0 纯函数：给定全量 manifests + 已知 id 集 + registry，注册新增插件的 tools/route_signals。
///
/// 幂等：注册后把新 id 并入 `known_ids`，重复调用不再注册。
/// 无 IO、无时序，可同步单测。复用 [`register_new_plugins`]，
/// 行为对齐 `reload-all` 端点的新插件序列。
/// M1：经 guarded 注册入 scope（disable 时结构性收回）。
pub fn apply_discovered_plugins(
    all_manifests: &[PluginManifest],
    known_ids: &mut HashSet<String>,
    registry: &Arc<CapabilityRegistryImpl>,
    scopes: &PluginScopeRegistry,
) -> SyncReport {
    // 复用 reload-all 的新插件序列：跳过已知 id，注册 tools/route_signals。
    let (new_ids, tools_registered) =
        register_new_plugins(all_manifests, known_ids, registry, scopes);
    // 注册新插件的 http_endpoints 到 capability_registry。内核用单条 /ext/{*rest} catch-all
    // （server.rs）+ registry 数据驱动分发：端点写进 registry 后立即生效，无需重启、无需
    // 动态挂 axum 路由。register_new_plugins 只处理 tools/route_signals，http_endpoints 在此
    // 补注册（对齐 main 启动期的 register_manifest_http_routes）。
    let new_id_set: HashSet<&String> = new_ids.iter().collect();
    let mut http_routes_registered = 0usize;
    for m in all_manifests {
        if !new_id_set.contains(&m.id) {
            continue;
        }
        let scope = scopes.scope_of(&m.id);
        for ep in &m.http_endpoints {
            // 冲突（同 path+method 已存在）忽略：新插件 id 唯一，正常不冲突。
            let ok = registry
                .register_http_route_guarded(&m.id, ep.clone())
                .map(|(_d, guard)| scope.track(guard))
                .is_ok();
            if ok {
                http_routes_registered += 1;
            }
        }
    }
    // 并入已知集，保证幂等：下次同步不再重复注册。
    for id in &new_ids {
        known_ids.insert(id.clone());
    }
    SyncReport {
        new_plugin_ids: new_ids,
        tools_registered,
        http_routes_registered,
        drifted_plugins: Vec::new(),
        skipped_disabled: 0,
        dependency_rejected: Vec::new(),
        changed_plugin_ids: Vec::new(),
        cdylib_change: None,
        uninstalled: Vec::new(),
        cascade_uninstalled: Vec::new(),
    }
}

/// G2 校验+净化结果。
#[derive(Debug, Clone)]
pub struct G2VerifyOutcome {
    /// 校验后的 manifest：**声明原样保留**（被拒工具的 schema 继续进工具面，
    /// 调用时经账本显式失败，ADR 2026-11-12）；零声明 external MCP 回填观测
    /// 导入的工具。
    pub manifest: PluginManifest,
    /// 判定不可调用的声明工具名（漂移 missing/schema_mismatch / output_schema
    /// 畸形 / 冒烟失败 / provides 方法未回铺）——注册面保留声明，调用经账本拦截。
    pub rejected_tools: Vec<String>,
    /// 存在**硬漂移**（missing / schema_mismatch——有调用面后果）。软漂移
    /// （undeclared 多暴露 / descriptive_drift 描述漂移）只记录不置位，
    /// 不染红插件级契约状态（ADR 2026-11-18-g2-tiered-drift-severity）。
    pub drift: bool,
    /// 存在**软漂移**（undeclared 多暴露 / descriptive_drift 描述漂移）——
    /// 只影响观测留痕（validate-all 报告 / 留痕日志），不拒绝、不染红
    /// 插件级契约状态。与 `drift` 互斥（同一次判定二者至多一真）。
    pub soft_drift: bool,
    /// spawn/tools-list 本身失败（区别于"比对出漂移"）。
    pub spawn_failed: bool,
    /// 观测失败为 **venv 解释器缺失**类（首启 uv_provision 插件供给未完成态，
    /// 可自愈——非「插件真坏」）。仅 `spawn_failed` 为真时有意义；是 G2 复验
    /// 预算豁免的依据（此类失败不烧预算、不落 verify_failed 终态，venv 就绪
    /// 后逐轮复验自动转正），同时是插件状态 awaiting_provision 标记的来源
    /// （内核构建退役后的供给对接缝，ADR 2026-11-28-plugin-uv-provision-decouple-kernel）。
    pub observe_awaiting_provision: bool,
    /// 注册闸冒烟（smoke:true 工具）有调用失败被拒。
    pub smoke_failed: bool,
    /// 拒绝工具已按「声明 schema 保留在工具面 + 调用时显式失败」处置
    /// （注册/复验路径 true；validate-all 巡检只报告不处置 false）。
    pub stub_armed: bool,
}

/// 观测失败分类：是否 venv 解释器缺失（uv_provision 插件可自愈的
/// 「供给未完成」态，区别于「插件真坏」；内核不再自建 venv，此分类即
/// watcher 的 venv 可用性检查语义——不可用侧的判定面）。
///
/// 双口径识别：直败错误带结构化 code
/// （[`agentos_invoker::VENV_INTERPRETER_MISSING_CODE`]）；经 spawn 退避/熔断
/// 账本包装后外层 code 换成 `HOST_SPAWN_BACKOFF`/`HOST_SPAWN_BREAKER_OPEN`、
/// 原 code 丢失只留「末次错误: …」内嵌文本，以 message 标记
/// （[`agentos_invoker::VENV_INTERPRETER_MISSING_MSG_MARKER`]）兜底。
fn observe_failure_awaiting_provision(e: &PluginError) -> bool {
    e.code.as_deref() == Some(agentos_invoker::VENV_INTERPRETER_MISSING_CODE)
        || e.message
            .contains(agentos_invoker::VENV_INTERPRETER_MISSING_MSG_MARKER)
}

/// 从 JSON Schema 生成一条代表性样例输入（注册闸冒烟用）。
///
/// 覆盖常用子集：object→逐属性按 type/enum/items 递归填值；type 缺省→空对象。
/// 无法决断的（`$ref`/组合关键字）→ 空对象/空串，宁可不完整也不编造业务值。
/// 纯函数，可同步单测。冒烟只验"调用不崩 + 返回成功"，不验业务语义。
pub fn sample_value_from_schema(schema: &serde_json::Value) -> serde_json::Value {
    use serde_json::{json, Map};
    match schema.get("type").and_then(|t| t.as_str()) {
        Some("object") => {
            let mut obj = Map::new();
            if let Some(props) = schema.get("properties").and_then(|p| p.as_object()) {
                for (k, v) in props {
                    obj.insert(k.clone(), sample_value_from_schema(v));
                }
            }
            serde_json::Value::Object(obj)
        }
        Some("array") => json!([]),
        Some("string") => schema
            .get("enum")
            .and_then(|e| e.as_array())
            .and_then(|a| a.first())
            .cloned()
            .unwrap_or(json!("")),
        Some("number") | Some("integer") => json!(0),
        Some("boolean") => json!(false),
        Some("null") => json!(null),
        _ => json!({}),
    }
}

/// 注册闸：`output_schema` 声明合法性（与插件其它声明同一套 fail-closed——
/// 不再是 tool_core 运行时才暴露的特殊小岛）。畸形声明 → 拒绝该工具并返回名单。
fn reject_malformed_output_schemas(
    manifest: &PluginManifest,
    already_rejected: &[String],
) -> Vec<String> {
    let mut rejected = Vec::new();
    for tool in &manifest.capabilities.tools {
        if already_rejected.contains(&tool.name) {
            continue;
        }
        if let Some(out) = &tool.output_schema {
            if let Some(msg) = output_schema_error(out) {
                warn!(
                    target: "plugin_watcher",
                    plugin = %manifest.id,
                    tool = %tool.name,
                    error = %msg,
                    "注册闸：output_schema 声明不合法，拒绝该工具（声明即校验；声明 schema 保留在工具面，调用显式失败）"
                );
                rejected.push(tool.name.clone());
            }
        }
    }
    rejected
}

/// 合宿成员观测域化（BUG-51 验证链）：合宿宿主的 `tools/list` 是**全组聚合面**
/// （§4.2：成员工具按 `{plugin_id}.{tool}` 注册），成员的一致性对照只应覆盖
/// 成员自身声明面——他组成员的带前缀工具计入本成员 undeclared/drift，健康
/// 成员将永落 drift、观测成功无以落 `ok`（转正链路失真）。处理：剥本成员
/// 前缀 + 剔除他组前缀条目；**裸名保留**（防御：宿主/哨兵形态的裸名上报
/// 不丢，顶多记 undeclared 不产生 missing 误剔——08-31 教训的保守侧）。
pub(crate) fn member_scoped_actual_tools(
    actual: Vec<ActualTool>,
    plugin_id: &str,
) -> Vec<ActualTool> {
    let prefix = format!("{plugin_id}.");
    actual
        .into_iter()
        .filter(|t| t.name.starts_with(&prefix) || !t.name.contains('.'))
        .map(|mut t| {
            if let Some(rest) = t.name.strip_prefix(&prefix) {
                t.name = rest.to_string();
            }
            t
        })
        .collect()
}

/// 注册闸冒烟：对声明了 `smoke: true` 的工具构造样例输入真调一次，验证"基本能力
/// 能跑"（fail-closed）。调用异常/返回 failure → 拒绝该工具 + 记 `smoke_failed`
/// （拒绝=记入名单，声明 schema 保留在工具面、调用显式失败，ADR 2026-11-12）。
/// 副作用敏感/需要真实参数的能力由插件**显式** `smoke: true` 才被冒烟——缺省不冒烟，
/// 避免注册期误伤生产工具；已被前面判拒的工具不重复冒烟。
async fn run_smoke(
    invoker: &dyn PluginInvoker,
    manifest: &PluginManifest,
    already_rejected: &[String],
) -> (Vec<String>, bool) {
    let mut rejected = Vec::new();
    let mut failed = false;
    for tool in &manifest.capabilities.tools {
        if tool.smoke != Some(true) || already_rejected.contains(&tool.name) {
            continue;
        }
        let sample =
            sample_value_from_schema(tool.input_schema.as_ref().unwrap_or(&serde_json::json!({})));
        match invoker.invoke_tool(&manifest.id, &tool.name, &sample).await {
            Ok(r) if r.success => {
                info!(
                    target: "plugin_smoke",
                    plugin = %manifest.id,
                    tool = %tool.name,
                    "注册闸冒烟：样例调用成功"
                );
            }
            Ok(r) => {
                warn!(
                    target: "plugin_smoke",
                    plugin = %manifest.id,
                    tool = %tool.name,
                    error = ?r.error,
                    "注册闸冒烟：调用返回失败，拒绝该工具"
                );
                rejected.push(tool.name.clone());
                failed = true;
            }
            Err(e) => {
                warn!(
                    target: "plugin_smoke",
                    plugin = %manifest.id,
                    tool = %tool.name,
                    error = %e.message,
                    "注册闸冒烟：调用异常，拒绝该工具"
                );
                rejected.push(tool.name.clone());
                failed = true;
            }
        }
    }
    (rejected, failed)
}

/// 观测失败重试退避序列（300ms / 1s）：启动期 sidecar 冷启动竞态下探测进程
/// 可能瞬态死亡——重试即过；真漂移走"比对出不一致"路径不受影响。
const G2_OBSERVE_RETRY_BACKOFF_MS: [u64; 2] = [300, 1000];

/// 动态 MCP 观测连击熔断上限：同一插件连续 N 轮 sync 补观测仍失败（spawn/
/// tools-list 不可用）即暂停逐轮重观测。远端不可达的 external MCP 此前每轮
/// sync 都重观测，失败记录无限堆积（2026-09-09 minidump 归因：860MB 内核驻留
/// 的最大单一来源）。编辑 plugin.json（声明指纹变化）或导入成功即重置。
const DYNAMIC_IMPORT_MAX_CONSECUTIVE_FAILS: u32 = 5;

/// BUG-51 复验预算上限：观测失败（账本 verify_incomplete）插件的自动复验
/// 连续失败达 N 轮即落终态 verify_failed（账本可见，插件管理 error 透出原因），
/// 停止该插件的逐轮自动重验，工具面保留声明 schema、调用保持拦截
/// （判定「插件当前不可用」，卡2；ADR 2026-11-12 后不再遮挡工具面）。
/// 声明/代码指纹变化（用户动手修）或复验成功即重置预算。不设上限的逐轮
/// spawn 复验只会对真坏插件无限燃烧进程与日志。
///
/// N 可配：`AGENTOS_G2_VERIFY_FAIL_THRESHOLD`（默认 3——装机 2026-10-17 事故
/// 口径：连续 3 轮观测失败即判定不可用并通知，不等 5 轮）。
/// 代码指纹变更确认次数（env `AGENTOS_CODE_FP_CONFIRMATIONS`，默认 2；
/// 0/1/非法 = 1 即旧行为——单样本翻转立即认变更）。
fn code_fp_confirmations() -> u32 {
    static CONFIRMATIONS: std::sync::OnceLock<u32> = std::sync::OnceLock::new();
    *CONFIRMATIONS.get_or_init(|| {
        std::env::var("AGENTOS_CODE_FP_CONFIRMATIONS")
            .ok()
            .and_then(|v| v.parse::<u32>().ok())
            .map(|n| n.max(1))
            .unwrap_or(2)
    })
}

fn g2_reverify_max_consecutive_fails() -> u32 {
    static THRESHOLD: std::sync::OnceLock<u32> = std::sync::OnceLock::new();
    *THRESHOLD.get_or_init(|| {
        parse_fail_threshold(
            std::env::var("AGENTOS_G2_VERIFY_FAIL_THRESHOLD")
                .ok()
                .as_deref(),
        )
    })
}

/// 阈值解析（纯函数，单测面）：非法/缺省/<1 → 默认 3。
fn parse_fail_threshold(raw: Option<&str>) -> u32 {
    raw.and_then(|s| s.trim().parse::<u32>().ok())
        .filter(|&v| v >= 1)
        .unwrap_or(3)
}

/// 一行接入（2026-09-03 用户裁定）判定：external MCP 允许零工具声明——
/// 空声明 = 观测即声明，采信握手 `tools/list` 全量导入（多工具服务免抄
/// schema）；声明非空的 external MCP 仍走静态 drift 对照，行为不变。
fn is_dynamic_mcp(manifest: &PluginManifest) -> bool {
    manifest.host_type == HostType::Sidecar
        && manifest.entry == "mcp:external"
        && manifest.capabilities.tools.is_empty()
        && manifest.capabilities.services.is_empty()
}

/// G2：单插件"声明 ↔ 实际暴露"一致性校验 + 冒烟 + 处置（公共化，供注册/启动/重启用复用）。
///
/// - 无 tools 且无 services（route 仅插件 / InProcess / native）→ 跳过，原样返回；
///   例外：零声明的 external MCP（[`is_dynamic_mcp`]）不跳过——观测导入其全部工具；
/// - 比对出可拒绝漂移（missing / schema_mismatch）→ 工具记入 `rejected_tools`
///   （命中声明工具即 `stub_armed=true`），**manifest 声明原样保留**：schema
///   继续进工具面（失败桩），调用时经契约账本显式失败（ADR 2026-11-12）；
/// - spawn/list_tools 失败 = **观测失败 ≠ 判定失败**：重试 2 次（退避见
///   [`G2_OBSERVE_RETRY_BACKOFF_MS`]）后仍失败 → 保留声明注册不动
///   （spawn_failed=true 供账本标记"校验未完成"，调用侧临时拦截并如实说明）；
///   观测通道故障永远无权处置被校验对象——不得把好插件工具砍掉；
/// - 声明了 `smoke: true` 的工具 → 样例输入真调一次，失败记入 `rejected_tools`
///   （fail-closed，同样保留声明 schema 在面）。
///
/// 纯校验+判定，无注册副作用；调用方决定后续注册行为（注册面恒按声明注册）。
pub async fn g2_verify_and_sanitize(
    invoker: &dyn PluginInvoker,
    manifest: PluginManifest,
) -> G2VerifyOutcome {
    // G2 只验 sidecar（InProcess/native 无 describe 通道，verify.rs 自述——它们
    // 的一致性走 A3 重启 + native describe 后续落地）；无 tools 且无 services
    // （route 仅插件）跳过——零声明的 external MCP 例外（观测导入，见下）。
    let dynamic_mcp = is_dynamic_mcp(&manifest);
    if manifest.host_type != HostType::Sidecar
        || (manifest.capabilities.tools.is_empty()
            && manifest.capabilities.services.is_empty()
            && !dynamic_mcp)
    {
        return G2VerifyOutcome {
            manifest,
            rejected_tools: Vec::new(),
            drift: false,
            soft_drift: false,
            spawn_failed: false,
            observe_awaiting_provision: false,
            smoke_failed: false,
            stub_armed: false,
        };
    }
    let listed = 'probe: {
        let mut attempt = 0usize;
        loop {
            match invoker.list_plugin_tools(&manifest.id).await {
                Ok(raw) => break 'probe Ok(raw),
                Err(first) => {
                    if attempt >= G2_OBSERVE_RETRY_BACKOFF_MS.len() {
                        break 'probe Err(first);
                    }
                    let backoff = G2_OBSERVE_RETRY_BACKOFF_MS[attempt];
                    attempt += 1;
                    warn!(
                        target: "plugin_watcher",
                        plugin = %manifest.id,
                        attempt,
                        backoff_ms = backoff,
                        error = %first.message,
                        "G2 观测失败（spawn/tools-list），退避重试（观测失败≠判定失败）"
                    );
                    tokio::time::sleep(std::time::Duration::from_millis(backoff)).await;
                }
            }
        }
    };
    match listed {
        Ok(raw) => {
            let (actual, malformed) = parse_actual_tools(&raw);
            // 数据级异常计数上浮监控面（卡9）：列表可用但含坏条目（缺 name /
            // tools 非数组）——事故当天「tools/list 吐非法 → 整组工具被剔除」
            // 的直接信号，≥1 即值得告警。
            if malformed > 0 {
                TOOLS_LIST_MALFORMED_TOTAL.fetch_add(malformed as u64, Ordering::Relaxed);
            }
            // 一行接入：零声明 external MCP → 观测即声明，tools/list 全量回填
            // manifest（无可对照声明，不做 drift 对照；每次安装期/复验全量重导入，
            // 幂等）。spawn 失败走下方既有 Err 分支：manifest 保持零声明 +
            // spawn_failed，由 resync 零工具自愈重试。
            if dynamic_mcp {
                let mut manifest = manifest;
                manifest.capabilities.tools = actual
                    .into_iter()
                    .map(|t| ToolCapability {
                        name: t.name,
                        description: t.description,
                        input_schema: Some(t.input_schema),
                        output_schema: None,
                        category: None,
                        ui: None,
                        render: None,
                        isolation_capable: None,
                        smoke: None,
                        timeout_ms: None,
                    })
                    .collect();
                info!(
                    target: "plugin_watcher",
                    plugin = %manifest.id,
                    tools = manifest.capabilities.tools.len(),
                    "一行接入：external MCP 零声明，观测导入 tools/list 全量工具"
                );
                return G2VerifyOutcome {
                    manifest,
                    rejected_tools: Vec::new(),
                    drift: false,
                    soft_drift: false,
                    spawn_failed: false,
                    observe_awaiting_provision: false,
                    smoke_failed: false,
                    stub_armed: false,
                };
            }
            // 合宿成员（声明 host_group，任意组名）的工具经宿主注册为 `{plugin_id}.{tool}`
            // （§4.2 命名空间），G2 对照声明裸名前必须归一前缀；否则成员 100% 被误判
            // missing 漂移而剔光（08-31 实测 task_manage/memory 全灭）。对照域再域化到
            // 成员自身（他组前缀条目剔除）——成员判定只看成员声明面（BUG-51 验证链）。
            // 判定与 invoker 装箱准入同源（agentos_invoker::is_cohost_member）。
            let actual = if agentos_invoker::is_cohost_member(&manifest) {
                member_scoped_actual_tools(actual, &manifest.id)
            } else {
                actual
            };
            let mismatches = compare_tools(&declared_with_services(&manifest), &actual);
            let rejected = rejected_tool_names(&mismatches);
            // 插件级 drift = **硬漂移**（missing / schema_mismatch，有调用面后果）。
            // 软漂移（undeclared 上游多暴露 / descriptive_drift 描述文本漂移）只记录
            // 不染红插件状态——它们不影响任何一次真实调用的成败，源级/描述级差异
            // ≠ 适配器失效（ADR 2026-11-18-g2-tiered-drift-severity；
            // 2026-11-18 omnisearch 事故：56 条 undeclared 噪音把修好的插件永久
            // 顶在 drifted 状态）。
            let hard_drift = mismatches.iter().any(|m| {
                matches!(
                    m,
                    agentos_invoker::verify::VerifyMismatch::Missing { .. }
                        | agentos_invoker::verify::VerifyMismatch::SchemaMismatch { .. }
                )
            });
            let soft_drift = !hard_drift
                && mismatches.iter().any(|m| {
                    matches!(
                        m,
                        agentos_invoker::verify::VerifyMismatch::Undeclared { .. }
                            | agentos_invoker::verify::VerifyMismatch::DescriptiveDrift { .. }
                    )
                });
            // 声明原样保留（ADR 2026-11-12）：被拒工具仍以 manifest 声明的
            // schema 注册进工具面（失败桩），调用时经账本显式失败——工具数组
            // 不因 G2 判定/复验转正增减，prompt 前缀缓存稳定。
            let mut outcome = G2VerifyOutcome {
                manifest,
                rejected_tools: rejected.into_iter().collect(),
                drift: hard_drift,
                soft_drift,
                spawn_failed: false,
                observe_awaiting_provision: false,
                smoke_failed: false,
                stub_armed: false,
            };
            // output_schema 声明合法性：畸形 → 拒绝该工具（声明即校验，fail-closed）
            let malformed =
                reject_malformed_output_schemas(&outcome.manifest, &outcome.rejected_tools);
            if !malformed.is_empty() {
                outcome.drift = true;
                outcome.rejected_tools.extend(malformed);
            }
            // 服务注册检查：provides 公告的方法必须有已声明工具（"service 未注册"），
            // 否则消费者可见却调不到——硬上报（与依赖管理同一类：声明不生效）。
            let unregistered = provides_methods_unbacked(&outcome.manifest);
            if !unregistered.is_empty() {
                warn!(
                    target: "plugin_gate_services",
                    plugin = %outcome.manifest.id,
                    advertised_but_unregistered = ?unregistered,
                    "注册闸：provides 公告的服务没有对应已声明工具（服务声明了但未注册），消费者将调不到"
                );
                outcome.drift = true;
                outcome.rejected_tools.extend(unregistered);
            }
            // 冒烟：声明了 smoke:true 的工具样例调用一次，失败拒绝（fail-closed）；
            // 已被前面判拒的工具不重复冒烟（避免对必败工具额外 spawn 调用）。
            let (smoke_rejected, smoke_failed) =
                run_smoke(invoker, &outcome.manifest, &outcome.rejected_tools).await;
            if smoke_failed {
                outcome.smoke_failed = true;
                outcome.drift = true;
                outcome.rejected_tools.extend(smoke_rejected);
            }
            // 拒绝工具统一按失败桩处置（声明 schema 保留在工具面、调用显式失败）。
            // 只有确实命中声明工具的拒绝才武装（provides 未回铺的服务名无工具可桩，
            // 账本仍记 drift 而非 sanitized）。
            outcome.stub_armed = outcome
                .manifest
                .capabilities
                .tools
                .iter()
                .any(|t| outcome.rejected_tools.contains(&t.name));
            outcome
        }
        Err(e) => {
            // 观测失败 ≠ 判定失败：探测通道自身故障，不是"实现缺了声明的工具"
            // ——保留声明注册（spawn_failed 供账本标记"校验未完成"，调用方复验）。
            // venv 解释器缺失（uv_provision 插件供给未完成）单独分类：复验预算
            // 豁免依据，供给完成后逐轮复验自动转正（首启供给时序缝，2026-11-26）。
            let awaiting_provision = observe_failure_awaiting_provision(&e);
            warn!(
                target: "plugin_watcher",
                plugin = %manifest.id,
                awaiting_provision,
                error = %e.message,
                "G2 观测失败（spawn/上报不可用，重试后仍失败）——保留声明注册，待复验"
            );
            // 通道级故障计数上浮监控面（卡9）：重试穷尽仍不可用，计数一次
            // （退避期内的单次失败不计——计数语义 = 观测失败终态数）。
            G2_TOOLS_LIST_OBSERVE_FAIL_TOTAL.fetch_add(1, Ordering::Relaxed);
            G2VerifyOutcome {
                manifest,
                rejected_tools: Vec::new(),
                drift: false,
                soft_drift: false,
                spawn_failed: true,
                observe_awaiting_provision: awaiting_provision,
                smoke_failed: false,
                stub_armed: false,
            }
        }
    }
}

/// boot 主路径 G2 存量校验汇总（Phase 3 #1 并行化提取，语义与原串行循环逐条一致）。
pub struct G2BootSummary {
    /// 判定通过（无漂移）数
    pub verified: usize,
    /// 判定漂移（声明 schema 保留在工具面、调用显式失败）数
    pub drifted: usize,
    /// 观测失败（重试后仍 spawn/tools-list 失败）数
    pub spawn_failed: usize,
    /// 观测失败清单（调用方 30s 后台复验）
    pub observe_incomplete: Vec<PluginManifest>,
    /// 免 spawn 复验数（两源同口径）：预烤发现缓存已验证（T4/R-2 层 2）+ 内容
    /// 指纹账本命中（K1）。证据来源不同（打包期烘焙 / 上一轮 boot 实测），语义
    /// 相同——字节未变、本 boot 未观测。两者都不进 observe_incomplete
    /// （30s 复验链零产生）。
    pub cache_skipped: usize,
}

/// boot 主路径 G2 启动期存量校验（自 agentos-kernel.rs 原串行 for 循环提取）。
///
/// 语义保持：非覆盖面（禁用/非 sidecar/无 tools+services/合宿成员）登记
/// not_covered 缺省；G2 覆盖面 spawn→tools/list→对照声明，判定漂移即按净化后
/// manifest 重注册，观测失败保留声明注册并进 [`G2BootSummary::observe_incomplete`]
/// 待复验。变化仅在探测扇出：`concurrency` 有界并行（宿主 spawn 每个秒级且相互
/// 独立，per-host single-flight 锁防双 spawn）——boot 串行段 45.6s 主瓶颈并行化。
/// 账本写入与注册表重注册收口在扇出后按原 manifest 序串行执行（与原循环同序）。
/// `cache_skip_ids` = 预烤发现缓存已验证集（T4/R-2 层 2）：免 spawn/observe，
/// 账本登记 cache_verified；内容指纹账本（K1，[`crate::plugin_verify_ledger`]）
/// 命中同口径免 spawn——两源区别只在"已验证证据从哪来"（打包期烘焙 vs 上一轮
/// boot 实测），账本契约态都记 `cache_verified`。
#[allow(clippy::too_many_arguments)]
pub async fn g2_boot_verify_all(
    invoker: Arc<dyn PluginInvoker>,
    manifests: &[PluginManifest],
    enablement: &PluginEnablement,
    contract_states: &crate::contract::ContractLedger,
    registry: &Arc<CapabilityRegistryImpl>,
    plugin_scopes: &PluginScopeRegistry,
    cache_skip_ids: &std::collections::HashSet<String>,
    concurrency: usize,
) -> G2BootSummary {
    // K1 复验账本：上一轮 boot 判定 verified 且内容未变的插件免 spawn 复验
    // （装机面每次启动省 5–9.5s 探测）。账本缺失/损坏/禁用 = 全量复验。
    let mut verify_ledger = VerifyLedger::load();
    // 预处理（串行、原序）：非覆盖面即时登记缺省，覆盖面收集进探测集。
    let mut targets: Vec<(usize, PluginManifest)> = Vec::new();
    // 探测集的内容指纹（idx → fingerprint）：只用于收口时台账，缺省 = 不进账本。
    let mut boot_fingerprints: std::collections::HashMap<usize, String> =
        std::collections::HashMap::new();
    let mut cache_skipped = 0usize;
    for (idx, manifest) in manifests.iter().enumerate() {
        let enabled = enablement.is_enabled(&manifest.id, manifest.enabled);
        // 缓存已验证面（T4/R-2 层 2）：种子未变=行为不变，spawn/observe 复验
        // 免除（复验预算留给漂移回退件）；账本如实登记 cache_verified。
        if cache_skip_ids.contains(&manifest.id) {
            contract_states.upsert(crate::contract::PluginContractState::cache_verified(
                manifest, enabled,
            ));
            cache_skipped += 1;
            continue;
        }
        let g2_applicable = enabled
            && manifest.host_type == HostType::Sidecar
            && (!manifest.capabilities.tools.is_empty()
                || !manifest.capabilities.services.is_empty());
        // light 合宿成员跳过 boot 个体探测：宿主按成员集整组装载有时序窗口，
        // 探测可能早于成员工具登记 → 空列表误判漂移剔光（08-31 实测 memory
        // 三试俱败、task_manage 靠时序侥幸过）。成员能力随宿主装载统一登记，
        // 一致性由 watcher 复验（宿主已定型后探测可信 + 前缀归一）兜底。
        let is_light_member = agentos_invoker::is_cohost_member(manifest);
        if !g2_applicable || is_light_member {
            contract_states.upsert(crate::contract::PluginContractState::not_covered(
                manifest, enabled,
            ));
            continue;
        }
        // K1 账本命中：内容指纹与上一轮 verified 时一致 → 免 spawn/observe，
        // 账本如实登记 cache_verified（与预烤缓存同口径：字节未变、本 boot 未观测）。
        // 账本关闭（逃生门/无用户空间）时不付指纹 stat 成本。
        let fingerprint = if verify_ledger.is_some() {
            boot_verify_fingerprint(invoker.as_ref(), manifest)
        } else {
            None
        };
        if let (Some(ledger), Some(fp)) = (verify_ledger.as_mut(), fingerprint.as_ref()) {
            if ledger.hit(&manifest.id, fp) {
                contract_states.upsert(crate::contract::PluginContractState::cache_verified(
                    manifest, enabled,
                ));
                cache_skipped += 1;
                continue;
            }
        }
        if let Some(fp) = fingerprint {
            boot_fingerprints.insert(idx, fp);
        }
        targets.push((idx, manifest.clone()));
    }
    // 探测扇出（有界并行）：携带原序号，结果按原序回排后串行收口。
    let outcomes: Vec<(usize, G2VerifyOutcome)> = stream::iter(targets)
        .map(|(idx, m)| {
            let inv = invoker.clone();
            async move { (idx, g2_verify_and_sanitize(inv.as_ref(), m.clone()).await) }
        })
        .buffer_unordered(concurrency.max(1))
        .collect()
        .await;
    let mut ordered: Vec<_> = outcomes;
    ordered.sort_by_key(|(idx, _)| *idx);

    let mut summary = G2BootSummary {
        verified: 0,
        drifted: 0,
        spawn_failed: 0,
        observe_incomplete: Vec::new(),
        cache_skipped,
    };
    for (idx, outcome) in ordered {
        let manifest = &manifests[idx];
        contract_states.upsert(crate::contract::PluginContractState::derived(
            manifest,
            true,
            Some(&outcome),
        ));
        if outcome.spawn_failed {
            // 观测失败：声明注册不动（启动注册循环已按声明注册），待复验。
            summary.spawn_failed += 1;
            summary.observe_incomplete.push(manifest.clone());
            // K1：没验到 = 不留账本证据（下次 boot 必须重验）。
            if let Some(ledger) = verify_ledger.as_mut() {
                ledger.forget(&manifest.id);
            }
            warn!(
                target: "plugin-g2-boot",
                plugin = %manifest.id,
                awaiting_provision = outcome.observe_awaiting_provision,
                "注册闸 G2（boot）：观测失败（重试后仍 spawn/tools-list 失败）——保留声明注册，30s 后复验"
            );
            continue;
        }
        if !outcome.drift {
            summary.verified += 1;
            // K1：判定 verified → 记下本轮内容指纹，下次 boot 同内容免 spawn 复验。
            if let (Some(ledger), Some(fp)) = (verify_ledger.as_mut(), boot_fingerprints.get(&idx))
            {
                ledger.keep(&manifest.id, fp);
            }
            continue;
        }
        summary.drifted += 1;
        // K1：判定漂移 = 内容与声明不一致的既成事实，不进账本（下次必复验）。
        if let Some(ledger) = verify_ledger.as_mut() {
            ledger.forget(&manifest.id);
        }
        // 判定失败：声明 schema 保留在工具面（失败桩）、调用时经账本显式失败
        // （ADR 2026-11-12）。仍按 outcome.manifest 重注册（声明原样 = 全量），
        // 保证 scope/http 路由与启用态一致。
        // 拒注是"声明与实现不一致已实际收口"的异常事件，从 info 提升为 warn——
        // 消除"被拒数日无人知晓"（e2e G5；清单明细另经
        // GET /api/v1/plugins/contract-status 暴露）。
        let (tools, http_routes) = crate::plugin_lifecycle::reenable_plugin_capabilities(
            &outcome.manifest,
            registry,
            plugin_scopes,
        );
        warn!(
            target: "plugin-g2-boot",
            plugin = %manifest.id,
            rejected = ?outcome.rejected_tools,
            tools,
            http_routes,
            "注册闸 G2（boot）：插件声明与实现不一致，拒绝工具已按声明注册为失败桩（schema 保留在工具面、调用显式失败；需修改插件）"
        );
    }
    // K1：账本收口落盘（只保留本轮命中/判定 verified 的条目；best-effort）。
    if let Some(ledger) = verify_ledger {
        ledger.save();
    }
    summary
}

/// L0 纯函数：按 enablement 谓词过滤 manifests，返回（保留的引用, 跳过的 disabled 数）。
///
/// `is_enabled` 与 [`agentos_plugin_loader::PluginEnablement::is_enabled`] 同签名，
/// 便于直接传入或测试注入。disabled 插件不进注册表出口（与启动期注册循环一致）。
pub fn filter_enabled_manifests<F>(
    all: &[PluginManifest],
    mut is_enabled: F,
) -> (Vec<&PluginManifest>, usize)
where
    F: FnMut(&str, Option<bool>) -> bool,
{
    let mut kept = Vec::with_capacity(all.len());
    let mut skipped = 0usize;
    for m in all {
        if is_enabled(&m.id, m.enabled) {
            kept.push(m);
        } else {
            skipped += 1;
        }
    }
    (kept, skipped)
}

/// boot G2 复验账本的内容指纹（K1 判据）：manifest 声明内容 ⊕ 插件目录源码面。
///
/// manifest 维度覆盖声明变化（工具清单/entry/args 等，[`manifest_fingerprint`]）；
/// 源码维度由 invoker 给出（`plugin_content_fingerprint`，与其 respawn 判定同一
/// 把指纹——"代码变更"两侧判据不分叉）。任一维度拿不到 → `None`：该插件不进
/// 账本（每轮照常复验，fail-safe 方向）。
fn boot_verify_fingerprint(
    invoker: &dyn PluginInvoker,
    manifest: &PluginManifest,
) -> Option<String> {
    let code = invoker.plugin_content_fingerprint(manifest)?;
    Some(format!(
        "{:016x}:{:016x}",
        manifest_fingerprint(manifest),
        code
    ))
}

/// manifest 内容指纹（GAP-6 变更检测）：确定性序列化全文哈希。
///
/// 与 mtime/源码指纹（invoker 的 respawn 判定）不同——这里只关心 manifest
/// 声明本身是否变化（工具清单/entry/args/http_endpoints 等）。
/// 序列化前递归按键排序：`McpEndpoint.env` 等 HashMap 字段每次反序列化迭代
/// 顺序随机，直接 `to_string` 会让内容相同的 manifest 指纹漂移（omnisearch
/// 8 键 env 被 watcher 每轮误判"变更"重注册就是它），键序化后指纹只随内容变化。
fn manifest_fingerprint(m: &PluginManifest) -> u64 {
    use std::hash::{Hash, Hasher};
    let mut h = std::collections::hash_map::DefaultHasher::new();
    // PluginManifest 为纯数据（全 String/Vec 字段），序列化不可能失败；若失败
    // 宁可 panic 也不能退空串——空串会让所有 manifest 指纹相同，变更检测静默失效。
    deterministic_json(
        &serde_json::to_value(m).expect("PluginManifest serialization is infallible"),
    )
    .hash(&mut h);
    h.finish()
}

/// 把 `Value` 序列化为键序唯一的字符串（对象键递归升序），用作内容指纹。
fn deterministic_json(v: &serde_json::Value) -> String {
    match v {
        serde_json::Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            let inner = keys
                .iter()
                .map(|k| format!("{:?}:{}", k, deterministic_json(&map[*k])))
                .collect::<Vec<_>>()
                .join(",");
            format!("{{{inner}}}")
        }
        serde_json::Value::Array(arr) => {
            let inner = arr
                .iter()
                .map(deterministic_json)
                .collect::<Vec<_>>()
                .join(",");
            format!("[{inner}]")
        }
        other => other.to_string(),
    }
}

/// 插件源码目录解析器（bin 装配注入：`PluginInvokerImpl::plugin_source_dir`）。
/// watcher 借此对已知插件算代码指纹，驱动"修复后复验恢复"——声明指纹只覆盖
/// plugin.json，sidecar 实现修复不改 manifest，须另以代码指纹为复验触发器。
pub type CodeDirResolver = dyn Fn(&str) -> Option<PathBuf> + Send + Sync;

/// 已知插件的当前代码指纹。无解析器（测试/未注入）或目录不可得 → 0（恒定
/// 值使 code_changed 恒 false，行为退化为仅声明指纹驱动）。
fn current_code_fp(
    code_dirs: Option<&std::sync::Arc<CodeDirResolver>>,
    manifest: &PluginManifest,
) -> u64 {
    let Some(resolver) = code_dirs else {
        return 0;
    };
    let Some(dir) = resolver(&manifest.id) else {
        return 0;
    };
    agentos_invoker::invoker::compute_plugin_fingerprint(&dir, manifest)
}

/// 代码指纹变更迟滞判定（F17 幻影防护的纯函数核，测试直喂采样序列）。
///
/// - 基线缺失（`known=None`）→ 不判变更（基线由注册闸落定），候选撤销；
/// - 回到基线（`cur==old`，幻影翻转自愈或复验后基线已更新）→ 候选撤销；
/// - 偏离基线：候选指纹与上轮相同则连击 +1，不同则重计 1；连击达
///   `confirmations` 才认变更。`confirmations<=1` = 旧行为（立即认变更）。
fn code_change_confirmed(
    known: Option<u64>,
    cur: u64,
    streaks: &mut HashMap<String, (u64, u32)>,
    id: &str,
    confirmations: u32,
) -> bool {
    let Some(old) = known else {
        streaks.remove(id);
        return false;
    };
    if cur == old {
        streaks.remove(id);
        return false;
    }
    if confirmations <= 1 {
        streaks.remove(id);
        return true;
    }
    let entry = streaks
        .entry(id.to_string())
        .and_modify(|(f, n)| {
            if *f == cur {
                *n += 1;
            } else {
                *f = cur;
                *n = 1;
            }
        })
        .or_insert((cur, 1));
    entry.1 >= confirmations
}

/// 热发现注册结果并入 L1 启用集合：仅本轮新注册的插件（changed 的已在集合中；
/// drifted 拒注册的不进）。空报告零成本返回。
///
/// 消费面：sessions schema 的 thread_fields contributes 过滤与 domain_event
/// 点对点投递均按 `AppState.enabled_plugin_ids` 过滤——不并入则新插件这两个面
/// 要等 PUT enabled 或重启才生效。
pub(crate) async fn merge_report_into_enabled_ids(
    report: &SyncReport,
    enabled: &Arc<tokio::sync::RwLock<HashSet<String>>>,
) {
    if report.new_plugin_ids.is_empty() {
        return;
    }
    enabled
        .write()
        .await
        .extend(report.new_plugin_ids.iter().cloned());
}

/// store 感知的同步入口：`manifests_store` 传入 `AppState.manifests`
/// 共享句柄时，本轮新注册插件的 manifest 会增量合并进 store（按 id 去重），
/// 修复热发现后状态列表/重启用等 manifest 消费面看不到新插件的不一致。
/// 只增不删：目录删除的卸载语义由下方 P1 卸载块处理。
// 多依赖注入的编排泵（invoker/registry/scopes/known 集/账本/报告），参数分组
// 收构成本超出收益，保留为内部函数（调用面收敛于 consumer 循环与测试）。
#[allow(clippy::too_many_arguments)]
async fn sync_once_with_store_hyst(
    invoker: &dyn PluginInvoker,
    registry: &Arc<CapabilityRegistryImpl>,
    scopes: &PluginScopeRegistry,
    known_ids: &mut HashSet<String>,
    known_cdylib: &mut Option<HashSet<String>>,
    manifests_store: Option<&ManifestsStore>,
    known_manifest_hashes: &mut HashMap<String, u64>,
    known_code_hashes: &mut HashMap<String, u64>,
    known_obs_fail_streaks: &mut HashMap<String, u32>,
    code_fp_streaks: &mut HashMap<String, (u64, u32)>,
    code_dirs: Option<&std::sync::Arc<CodeDirResolver>>,
    enablement: Option<&PluginEnablement>,
    contract_states: Option<&crate::contract::ContractLedger>,
) -> Result<SyncReport, PluginError> {
    let all = invoker.discover_new_plugins().await?;
    // A3：InProcess(cdylib) 集合 diff 先行（下方 for 循环会 move `all`）。
    // 首轮建基线，之后新增/消失都报变更；用全量 `all`（enablement/G2 过滤
    // 只动注册对象，不动 host_type 归属）。
    let cdylib_change = diff_cdylib_change(&all, known_cdylib);
    // 注册闸 L1：enablement 过滤（与启动期注册循环对齐）；依赖完整性参照
    // "将注册集合"（disabled 不在集合 → 依赖它视为缺失，fail-closed）。
    let (kept_refs, skipped_disabled) = filter_enabled_manifests(&all, |id, def| {
        enablement.is_none_or(|e| e.is_enabled(id, def))
    });
    // 服务依赖解析参照"将注册集合"（服务面）：requires_services 的 ns/ns.method 必须被集合内
    // 某插件提供；disabled 插件不在集合 → 其服务不在面 → 依赖它的插件拒注册（fail-closed）。
    let kept_owned: Vec<PluginManifest> = kept_refs.iter().map(|m| (*m).clone()).collect();
    let service_surface = ServiceSurface::from_manifests(&kept_owned);

    // ── 卸载语义（P1）：已登记插件目录从磁盘消失 → 本轮摘下能力 ──────────
    // 参照"全量发现集 all"（含 disabled）而非 kept filtered：目录仍在的
    // disabled / G2 暂拒 / 依赖被拒插件都不算卸载。known_ids 稍后被
    // apply_discovered_plugins 扩充，故在此先拍"先前已登记"快照再 diff。
    // InProcess(cdylib) 除外——其消失/重建归 A3 优雅重启路径（diff_cdylib_change），
    // 不在此处与它抢着摘除。
    // 登记全集 = known_ids ∪ store 已有条目：store 里有而未注册的
    // （disabled/依赖被拒，见尾部合并块）插件目录消失时同样要走卸载
    // 摘除，否则 store 残留幽灵条目、插件列表永远显示已删插件。
    let mut pre_registered: HashSet<String> = known_ids.clone();
    if let Some(store) = manifests_store {
        for m in store.read().await.iter() {
            pre_registered.insert(m.id.clone());
        }
    }
    let present_ids: HashSet<&str> = all.iter().map(|m| m.id.as_str()).collect();
    let is_known_inprocess = |id: &str| known_cdylib.as_ref().is_some_and(|s| s.contains(id));
    let mut uninstalled: Vec<String> = pre_registered
        .iter()
        .filter(|id| !present_ids.contains(id.as_str()) && !is_known_inprocess(id))
        .cloned()
        .collect();
    uninstalled.sort();

    // 新插件注册闸 + G2 安装期校验（分段见 sync_gate_register_new）。
    let (filtered, drifted_plugins, dependency_rejected) = sync_gate_register_new(
        invoker,
        &service_surface,
        kept_refs,
        known_ids,
        known_manifest_hashes,
        known_code_hashes,
        code_dirs,
        contract_states,
    )
    .await;
    let mut report = apply_discovered_plugins(&filtered, known_ids, registry, scopes);
    report.drifted_plugins = drifted_plugins;
    report.skipped_disabled = skipped_disabled;
    report.dependency_rejected = dependency_rejected;
    report.cdylib_change = cdylib_change;

    // 卸载语义执行（分段见 sync_apply_uninstall）。
    let cascade_uninstalled = sync_apply_uninstall(
        scopes,
        &filtered,
        &pre_registered,
        uninstalled,
        known_ids,
        known_manifest_hashes,
        known_code_hashes,
        manifests_store,
        &mut report,
    )
    .await;

    // GAP-6 既有插件变更复验（分段见 sync_reverify_changed）。
    let changed_plugin_ids = sync_reverify_changed(
        invoker,
        registry,
        scopes,
        &filtered,
        &pre_registered,
        &cascade_uninstalled,
        known_manifest_hashes,
        known_code_hashes,
        known_obs_fail_streaks,
        code_fp_streaks,
        code_dirs,
        contract_states,
        manifests_store,
        &mut report,
    )
    .await;

    // 基线补齐 + store 合并（分段见 sync_merge_store_tail）。
    sync_merge_store_tail(
        &filtered,
        &all,
        &report.new_plugin_ids,
        known_manifest_hashes,
        manifests_store,
    )
    .await;
    // 插件署名停机词全量重建（停机词声明化 ADR 2026-10-15）：以当轮注册集
    // （filtered = 启用且过闸）为准覆盖式替换 core 声明注册表——注册/重注册/
    // 卸载/启停统一走此刷新，与能力注册同窗（插件可运行 ⇔ 署名已入表）。
    let declared_stop_words = agentos_core::types::RunStatus::refresh_declared_stop_reasons(
        filtered
            .iter()
            .map(|m| (m.id.clone(), m.capabilities.stop_reasons.clone())),
    );
    if declared_stop_words > 0 {
        info!(
            count = declared_stop_words,
            "插件署名停机词表已按注册集重建"
        );
    }
    report.changed_plugin_ids = changed_plugin_ids;
    Ok(report)
}

/// [`sync_once_with_store_hyst`] 的便捷包装（测试/旧行为入口）：候选表每次
/// 调用全新 = 确认窗永不累计 = 单样本翻转立即认变更（F17 前行为）。生产
/// consumer 走 `PluginWatcher::run` 内的 hyst 变体（候选表跨轮持久）。
#[allow(clippy::too_many_arguments)]
pub async fn sync_once_with_store(
    invoker: &dyn PluginInvoker,
    registry: &Arc<CapabilityRegistryImpl>,
    scopes: &PluginScopeRegistry,
    known_ids: &mut HashSet<String>,
    known_cdylib: &mut Option<HashSet<String>>,
    manifests_store: Option<&ManifestsStore>,
    known_manifest_hashes: &mut HashMap<String, u64>,
    known_code_hashes: &mut HashMap<String, u64>,
    known_obs_fail_streaks: &mut HashMap<String, u32>,
    code_dirs: Option<&std::sync::Arc<CodeDirResolver>>,
    enablement: Option<&PluginEnablement>,
    contract_states: Option<&crate::contract::ContractLedger>,
) -> Result<SyncReport, PluginError> {
    let mut code_fp_streaks = HashMap::new();
    sync_once_with_store_hyst(
        invoker,
        registry,
        scopes,
        known_ids,
        known_cdylib,
        manifests_store,
        known_manifest_hashes,
        known_code_hashes,
        known_obs_fail_streaks,
        &mut code_fp_streaks,
        code_dirs,
        enablement,
        contract_states,
    )
    .await
}

/// 新发现插件的注册闸 + G2 安装期一致性校验：依赖面不满足拒注册（fail-closed）、
/// 漂移工具剔除、声明/代码指纹落基线。返回（过滤后注册集, drifted, dependency_rejected）。
#[allow(clippy::too_many_arguments)]
async fn sync_gate_register_new(
    invoker: &dyn PluginInvoker,
    service_surface: &ServiceSurface,
    kept_refs: Vec<&PluginManifest>,
    known_ids: &HashSet<String>,
    known_manifest_hashes: &mut HashMap<String, u64>,
    known_code_hashes: &mut HashMap<String, u64>,
    code_dirs: Option<&std::sync::Arc<CodeDirResolver>>,
    contract_states: Option<&crate::contract::ContractLedger>,
) -> (Vec<PluginManifest>, Vec<String>, Vec<String>) {
    // G2 安装期一致性校验（公共化 g2_verify_and_sanitize）：对新发现的 tool 插件
    // spawn → tools/list → 对照声明。漂移工具的贡献拒绝注册，其余能力照常；
    // 观测失败（重试后仍 spawn/list 失败）保留声明注册。
    let mut filtered: Vec<PluginManifest> = Vec::with_capacity(kept_refs.len());
    let mut drifted_plugins = Vec::new();
    let mut dependency_rejected = Vec::new();
    for m in kept_refs {
        if known_ids.contains(&m.id)
            || (m.capabilities.tools.is_empty()
                && m.capabilities.services.is_empty()
                && !is_dynamic_mcp(m))
        {
            // 已知插件/无 tools+services：此处不重验；已知插件的变更复验在下方
            // GAP-6 块按声明/代码指纹触发，账本保持既有状态（不覆盖）。
            // 例外：零声明 external MCP（一行接入）照常观测导入。
            filtered.push(m.clone());
            continue;
        }
        // 注册闸服务依赖：新插件 requires_services 不满足（能力角色无人提供/端点未注册）→
        // 整插件拒注册（fail-closed，与旧 id 依赖同一语义，改按服务面解析）。
        if let Some(err) = service_surface.first_error_for(m) {
            warn!(
                target: "plugin_watcher",
                plugin = %m.id,
                error = %err.to_string(),
                "注册闸服务依赖：拒绝注册（能力无人提供/服务未注册）"
            );
            if let Some(ledger) = contract_states {
                let mut st = crate::contract::PluginContractState::not_covered(m, true);
                st.gates.dep_ok = false;
                st.gates.last_error = Some(err.to_string());
                ledger.upsert(st);
            }
            dependency_rejected.push(m.id.clone());
            continue;
        }
        let outcome = g2_verify_and_sanitize(invoker, m.clone()).await;
        if let Some(ledger) = contract_states {
            ledger.upsert(crate::contract::PluginContractState::derived(
                m,
                true,
                Some(&outcome),
            ));
        }
        if outcome.drift {
            warn!(
                target: "plugin_watcher",
                plugin = %m.id,
                rejected = ?outcome.rejected_tools,
                "G2 校验：插件声明与实现漂移，相关工具降级为失败桩（schema 保留在工具面、调用显式失败；其余能力照常）"
            );
            drifted_plugins.push(m.id.clone());
        } else if outcome.soft_drift {
            // 软漂移留痕（undeclared 多暴露 / 描述文本漂移）——不拒绝注册、
            // 不染红插件状态，validate-all 报告可见（ADR 2026-11-18 分档）
            warn!(
                target: "plugin_watcher",
                plugin = %m.id,
                "G2 校验：插件存在未声明暴露的工具（不拒绝注册）"
            );
        }
        if outcome.spawn_failed {
            warn!(
                target: "plugin_watcher",
                plugin = %m.id,
                "G2 观测失败（重试后仍 spawn/上报不可用）——按声明注册，账本标记校验未完成，待复验"
            );
        }
        // 基线以**声明（磁盘 manifest）指纹**为准，而非净化后的注册 manifest——
        // 若落净化版指纹，下轮 sync 的 raw 声明必与之相异，被误判"变更"后把
        // 被剔工具原样重注册（复活）。代码指纹同轮定型（复验触发器，见 GAP-6 块）。
        known_manifest_hashes.insert(m.id.clone(), manifest_fingerprint(m));
        known_code_hashes.insert(m.id.clone(), current_code_fp(code_dirs, m));
        filtered.push(outcome.manifest);
    }
    (filtered, drifted_plugins, dependency_rejected)
}

/// 卸载语义执行：目录消失插件摘能力 + 依赖者连带（fail-closed），并同步摘除
/// 账本/指纹基线与共享 store 条目。返回 cascade_uninstalled（连带摘除集）。
#[allow(clippy::too_many_arguments)]
async fn sync_apply_uninstall(
    scopes: &PluginScopeRegistry,
    filtered: &[PluginManifest],
    pre_registered: &HashSet<String>,
    uninstalled: Vec<String>,
    known_ids: &mut HashSet<String>,
    known_manifest_hashes: &mut HashMap<String, u64>,
    known_code_hashes: &mut HashMap<String, u64>,
    manifests_store: Option<&ManifestsStore>,
    report: &mut SyncReport,
) -> Vec<String> {
    // ── 卸载语义（P1）执行：目录消失 → 摘除能力 + 依赖者连带（fail-closed） ──
    let mut cascade_uninstalled: Vec<String> = Vec::new();
    if !uninstalled.is_empty() {
        for id in &uninstalled {
            scopes.revoke(id);
        }
        // 依赖者连带：**先前已登记**插件中，requires_services 因提供者被卸载而不满足
        // → 一并摘下（fail-closed：目录仍在，服务提供者回归后下轮自动重注册）。
        // 本轮新注册插件已在主循环过依赖闸（服务面已不含被卸载提供者）→ 不在此列；
        // InProcess 归 A3 重建，跳过。
        let remaining_surface = ServiceSurface::from_manifests(filtered);
        for m in filtered {
            if m.host_type == HostType::InProcess
                || !pre_registered.contains(&m.id)
                || m.requires_services.is_empty()
            {
                continue;
            }
            if let Some(err) = remaining_surface.first_error_for(m) {
                warn!(
                    target: "plugin_watcher",
                    plugin = %m.id,
                    error = %err.to_string(),
                    "卸载连带：依赖的服务已无提供者，摘下该插件能力（fail-closed，服务回归自动重注册）"
                );
                scopes.revoke(&m.id);
                cascade_uninstalled.push(m.id.clone());
            }
        }
        cascade_uninstalled.sort();
        for id in uninstalled.iter().chain(cascade_uninstalled.iter()) {
            known_ids.remove(id);
            known_manifest_hashes.remove(id);
            known_code_hashes.remove(id);
        }
        if let Some(store) = manifests_store {
            let mut guard = store.write().await;
            guard.retain(|m| !uninstalled.contains(&m.id) && !cascade_uninstalled.contains(&m.id));
        }
        info!(
            target: "plugin_watcher",
            uninstalled = ?uninstalled,
            cascade_uninstalled = ?cascade_uninstalled,
            "卸载语义：目录消失插件已摘下能力（含依赖者连带）"
        );
        report.uninstalled = uninstalled.clone();
        report.cascade_uninstalled = cascade_uninstalled.clone();
    }
    cascade_uninstalled
}

/// GAP-6 既有插件变更复验：声明/代码指纹任一变化 → 驱逐宿主 + G2 复验 +
/// 重注册（执行段见 sync_reverify_apply）。返回 changed_plugin_ids。
#[allow(clippy::too_many_arguments)]
async fn sync_reverify_changed(
    invoker: &dyn PluginInvoker,
    registry: &Arc<CapabilityRegistryImpl>,
    scopes: &PluginScopeRegistry,
    filtered: &[PluginManifest],
    pre_registered: &HashSet<String>,
    cascade_uninstalled: &[String],
    known_manifest_hashes: &mut HashMap<String, u64>,
    known_code_hashes: &mut HashMap<String, u64>,
    known_obs_fail_streaks: &mut HashMap<String, u32>,
    code_fp_streaks: &mut HashMap<String, (u64, u32)>,
    code_dirs: Option<&std::sync::Arc<CodeDirResolver>>,
    contract_states: Option<&crate::contract::ContractLedger>,
    manifests_store: Option<&ManifestsStore>,
    report: &mut SyncReport,
) -> Vec<String> {
    // ── GAP-6：既有插件声明/实现变更 → 复验 + 重注册 + 宿主驱逐 ────────────
    // 声明指纹 = 磁盘 manifest 序列化内容哈希（纯内容比对，与 mtime 无关）；
    // 代码指纹 = 插件源码/配置 mtime 指纹（与 invoker respawn 判据同源，
    // compute_plugin_fingerprint）。任一变化即触发复验（代码指纹面有 F17
    // 迟滞确认窗：连续 N 次同向偏离才认变更，见 code_change_confirmed）：
    // - 代码指纹比对覆盖**全量 sidecar**（B15-R1）：零工具/零服务的 light 管道
    //   插件不再被排除——其 .py 变更在轮询周期内即被看见，无需等调用时拉取；
    // - 检测到代码变化即驱逐宿主（force_unload 语义：kill 进程 + 清缓存/
    //   指纹/last_used，不回收装箱分配），下个调用者按磁盘现码重建——零调用
    //   期间也保证"下一个调用者拿到新代码"；
    // - G2 适用插件（sidecar 且声明 tools/services）先驱逐再 g2_verify_and_sanitize
    //   （复验观测的是新代码），再按结果重注册——manifest 编辑不得绕过 G2 把
    //   已净化剔除的工具复活；仅代码变化（实现修复）同样复验，工具恢复无需等
    //   manifest 再改或重启；
    // - 非 G2 插件维持"声明变更即重注册"（G2 对其本就 no-op）。
    // in_process(cdylib) 插件不在此列（循环头部已排除）——代码变更走 A3 优雅
    // 重启路径整体重建。
    // 复验对象 = 本轮 sync **开始前**已登记且未被本轮卸载的插件：主循环刚注册
    // 的新插件已落声明基线，若在此按净化 manifest 重判会把基线覆写成净化指纹
    // （下轮 raw 声明必判"变更"→ 被剔工具复活）。
    let cascade_set: HashSet<String> = cascade_uninstalled.iter().cloned().collect();
    let mut changed_plugin_ids: Vec<String> = Vec::new();
    for m in filtered {
        if !pre_registered.contains(&m.id)
            || cascade_set.contains(&m.id)
            || m.host_type == HostType::InProcess
        {
            continue;
        }
        let fp = manifest_fingerprint(m);
        // 一行接入自愈：动态 MCP 注册面零工具 = 观测未成功过（boot 纯声明注册
        // 不走 G2 / 上轮 spawn 失败）——本轮补观测导入，不依赖声明/代码指纹
        // （第三方服务的工具集变更本就不在本地指纹内）。导入成功后条件即失效，
        // 不再逐轮重观测。须在无基线分支之前算：boot 后首轮 sync 只建基线，
        // 不提前 hoist 会把导入推迟到第二轮。
        // 观测连击熔断：连续 DYNAMIC_IMPORT_MAX_CONSECUTIVE_FAILS 轮补观测仍
        // 失败即暂停逐轮重观测——远端不可达的 external MCP 每轮重观测只会无限
        // 堆失败记录。声明指纹变化（用户编辑 plugin.json）重置预算。
        let dynamic_import =
            is_dynamic_mcp(m) && !registry.list_tools().iter().any(|t| t.plugin_id == m.id);
        let decl_changed = match known_manifest_hashes.get(&m.id) {
            Some(old_fp) => *old_fp != fp,
            None => {
                // 无基线（boot 注册/升级前）：建基线不动作，避免首轮误重注册；
                // 基线重建等同重新装机 → 观测失败预算一并重置。
                known_manifest_hashes.insert(m.id.clone(), fp);
                known_code_hashes.insert(m.id.clone(), current_code_fp(code_dirs, m));
                known_obs_fail_streaks.remove(&m.id);
                if !dynamic_import {
                    continue;
                }
                false
            }
        };
        if decl_changed {
            known_obs_fail_streaks.remove(&m.id);
        } else if dynamic_import
            && known_obs_fail_streaks.get(&m.id).copied().unwrap_or(0)
                >= DYNAMIC_IMPORT_MAX_CONSECUTIVE_FAILS
        {
            continue;
        }
        // B15-R1：代码指纹比对覆盖全量 sidecar（本循环已排除 InProcess——cdylib
        // 代码变更归 A3 优雅重启路径）。零工具/零服务的 light 管道插件全家不再
        // 被 g2_applicable 闸排除在推送式检测外：.py 变更对 watcher 可见。
        let g2_applicable = m.host_type == HostType::Sidecar
            && (!m.capabilities.tools.is_empty() || !m.capabilities.services.is_empty());
        // BUG-51 注册门禁：观测失败（verify_incomplete）/复验超限终态
        // （verify_failed）的 G2 插件不依赖指纹变化逐轮复验——观测恢复即转正
        // （账本 ok 唯一清除口），连续失败达预算上限落终态停验；动态 MCP 有
        // 自身的补观测连击通道（上方熔断），不进本预算（零声明插件本就无工具
        // 可遮挡）。账本未接线（测试）时无此触发。
        let ledger_state = contract_states
            .and_then(|ledger| ledger.get(&m.id))
            .map(|st| st.gates.g2_consistency);
        let g2_verify_pending = !dynamic_import
            && g2_applicable
            && matches!(
                ledger_state.as_deref(),
                Some("verify_incomplete") | Some("verify_failed")
            );
        let cur_code_fp = current_code_fp(code_dirs, m);
        // F17 幻影防护：mtime 指纹读失败退化 "0:0"（host_key.rs:250），瞬时 I/O
        // 失败（文件被占用/杀软扫描）呈现为指纹翻转，单样本即触发 G2 复验+成员
        // 热重载全套——实测 30-90s 永动循环。现要求连续 N 次采样同向偏离基线才
        // 认变更（N 默认 2，env AGENTOS_CODE_FP_CONFIRMATIONS，1=旧行为）。
        // 候选表=watcher 持有（跨轮持久），由 sync_once_with_store_hyst 线程化
        // 传入；回到基线/基线更新后自动撤销。
        let code_changed = code_change_confirmed(
            known_code_hashes.get(&m.id).copied(),
            cur_code_fp,
            code_fp_streaks,
            &m.id,
            code_fp_confirmations(),
        );
        if code_changed {
            // 用户动手修（实现变更）= 新的复验预算。
            known_obs_fail_streaks.remove(&m.id);
        }
        if !decl_changed && !code_changed && !dynamic_import && !g2_verify_pending {
            continue;
        }
        // 复验预算闸：无声明/代码变更的纯待复验轮次，连击达上限即跳过（终态
        // verify_failed 的常态路径——终态不再自动重验，动手修才重开）。
        let reverify_budget = g2_reverify_max_consecutive_fails();
        if g2_verify_pending
            && !decl_changed
            && !code_changed
            && known_obs_fail_streaks.get(&m.id).copied().unwrap_or(0) >= reverify_budget
        {
            continue;
        }
        let observe_awaiting_provision = sync_reverify_apply(
            invoker,
            registry,
            scopes,
            m,
            known_code_hashes,
            decl_changed,
            code_changed,
            dynamic_import,
            g2_applicable,
            cur_code_fp,
            contract_states,
            manifests_store,
            report,
        )
        .await;
        // BUG-51 复验连击记账：本轮复验后账本仍在校验未完成/终态 = 观测失败
        // → 连击 +1（达上限跨线时落 verify_failed 终态并告警一次）；观测成功
        // （ok/drift/sanitized 任一判定）→ 预算清零。
        // 豁免：venv 解释器缺失类观测失败 = uv_provision 插件「供给未完成」
        // 自愈态，不是「插件真坏」——不烧预算、不落终态（终态唯一重开触发是
        // 声明/代码指纹变化，而 venv 供给落用户空间 plugin-venvs/ 不触碰插件
        // 文件，终态永不重开 → 门禁 503 死锁到重启；2026-11-26 r297 装机首启
        // 实证）。逐轮重观测对 venv 缺失是 spawn 前解释器存在性检查的近零成本，
        // venv 就绪即复验转正解除门禁。内核构建已退役：供给节奏由 uv_provision
        // 插件承载（消费 awaiting_provision 状态面），watcher 只按检查语义续验。
        if g2_verify_pending && !observe_awaiting_provision {
            match contract_states
                .and_then(|ledger| ledger.get(&m.id))
                .map(|st| st.gates.g2_consistency)
            {
                Some(state) if matches!(state.as_str(), "verify_incomplete" | "verify_failed") => {
                    let streak = known_obs_fail_streaks.entry(m.id.clone()).or_insert(0);
                    *streak += 1;
                    if *streak == reverify_budget {
                        if let Some(ledger) = contract_states {
                            ledger.upsert(crate::contract::PluginContractState::verify_failed(
                                m,
                                true,
                                format!(
                                    "G2 复验连续 {reverify_budget} 轮观测失败（spawn/tools-list 重试后仍失败），\
                                     已停止自动复验；插件判定当前不可用，工具保持从 LLM 工具面遮挡。\
                                     请修复插件后重验：编辑插件文件自动触发，或 POST /api/v1/plugins/validate-all"
                                ),
                            ));
                        }
                        warn!(
                            target: "plugin_watcher",
                            plugin = %m.id,
                            fails = *streak,
                            "G2 复验预算超限：判定插件当前不可用（verify_failed 终态），停止自动重验（修复后声明/代码变更重开）"
                        );
                    }
                }
                _ => {
                    known_obs_fail_streaks.remove(&m.id);
                }
            }
        }
        // 观测连击记账：动态 MCP 补观测后注册面仍零工具 = 本轮失败 → 连击 +1
        // （达上限仅在跨越时告警一次，避免逐轮刷日志）；观测导入成功 → 清零。
        if dynamic_import {
            let imported = registry.list_tools().iter().any(|t| t.plugin_id == m.id);
            if imported {
                known_obs_fail_streaks.remove(&m.id);
            } else {
                let s = known_obs_fail_streaks.entry(m.id.clone()).or_insert(0);
                *s += 1;
                if *s == DYNAMIC_IMPORT_MAX_CONSECUTIVE_FAILS {
                    warn!(
                        target: "plugin_watcher",
                        plugin = %m.id,
                        fails = *s,
                        "动态 MCP 连续观测失败达上限：暂停逐轮补观测（编辑 plugin.json 重置）"
                    );
                }
            }
        }
        changed_plugin_ids.push(m.id.clone());
        // 基线一律落**声明**指纹与当前代码指纹——净化版指纹会让下轮 raw 声明
        // 必判"变更"，复验退化为每轮重注册（且复活被剔工具）。
        known_manifest_hashes.insert(m.id.clone(), fp);
        known_code_hashes.insert(m.id.clone(), cur_code_fp);
    }
    changed_plugin_ids
}

/// 卡3：verify_failed 跨线检测 + 通知（consumer 每轮 sync 后调用）。
///
/// 账本 diff 语义：本轮复验过的插件里，账本现值 verify_failed 且此前不在
/// 通知集 → 判定「插件当前不可用」成立，触发通知并记账；账本离开终态
/// （复验转正）→ 清账，之后再跨线可再报。账本/通知器未接线（测试）时
/// no-op。通知载荷的组名/工具数从共享 store 现查（缺 store 诚实降级为
/// 无组名/零计数——不编造）。
async fn notify_verify_failed_crossings(
    contract_states: Option<&crate::contract::ContractLedger>,
    notifier: Option<&crate::plugin_notices::UnavailableNotifier>,
    notified: &mut HashSet<String>,
    changed_plugin_ids: &[String],
    manifests_store: Option<&ManifestsStore>,
) {
    let (Some(ledger), Some(notify)) = (contract_states, notifier) else {
        return;
    };
    for id in changed_plugin_ids {
        let Some(state) = ledger.get(id) else {
            continue;
        };
        if state.gates.g2_consistency == "verify_failed" {
            if notified.insert(id.clone()) {
                let manifest = manifests_store
                    .and_then(|store| store.try_read().ok())
                    .and_then(|guard| guard.iter().find(|m| &m.id == id).cloned());
                let (group, tools_down) = match &manifest {
                    Some(m) => (m.host_group.clone(), m.capabilities.tools.len()),
                    None => (None, 0),
                };
                notify(&crate::plugin_notices::PluginUnavailableNotice {
                    kind: "verify_failed".to_string(),
                    group,
                    members: vec![id.clone()],
                    reason: state
                        .gates
                        .last_error
                        .unwrap_or_else(|| "G2 复验超限".to_string()),
                    tools_down,
                });
                warn!(
                    target: "plugin_watcher",
                    plugin = %id,
                    "插件判定当前不可用（verify_failed 跨线），已外送不可用通知"
                );
            }
        } else {
            notified.remove(id);
        }
    }
}

/// 复验执行段：代码变更驱逐宿主（force_unload）→ G2 复验/声明重注册 →
/// 共享 store 落磁盘声明（未净化，防 enable 热路径剔除死锁）。
/// 返回值 = G2 观测失败是否为 venv 供给未完成类（复验预算豁免依据；
/// 非 G2 路径恒 false）。
#[allow(clippy::too_many_arguments)]
async fn sync_reverify_apply(
    invoker: &dyn PluginInvoker,
    registry: &Arc<CapabilityRegistryImpl>,
    scopes: &PluginScopeRegistry,
    m: &PluginManifest,
    known_code_hashes: &HashMap<String, u64>,
    decl_changed: bool,
    code_changed: bool,
    dynamic_import: bool,
    g2_applicable: bool,
    cur_code_fp: u64,
    contract_states: Option<&crate::contract::ContractLedger>,
    manifests_store: Option<&ManifestsStore>,
    report: &mut SyncReport,
) -> bool {
    // B15-R1：代码变化 → 让宿主重载该成员。两段式（成员粒度优先）：
    // ① 合宿组员 → invoker.reload_member 进程内单成员重载（带应答），成功则
    //    其余成员进程不动——驱逐爆炸半径收缩到单成员（BUG-3 504 的根治面）；
    // ② 失败（独占/不支持/宿主协议错误/超时）→ 回退 force_unload 整组驱逐
    //    （kill 进程 + 清缓存/指纹/last_used，不回收装箱分配——respawn 按
    //    分配表重建成员集）。两段的语义终点一致：下个调用者按磁盘现码重建，
    //    零调用期间也保证"下一个调用者拿到新代码"。
    // best-effort：驱逐失败只 warn——调用时拉取检测仍在兜底，下次调用
    // is_host_stale 会按指纹差 respawn。
    if code_changed {
        let old_fp = known_code_hashes.get(&m.id).copied();
        if invoker.reload_member(&m.id).await.is_ok() {
            info!(
                target: "plugin_watcher",
                plugin = %m.id,
                old_fp = ?old_fp,
                new_fp = cur_code_fp,
                "代码变更已按成员粒度热重载（宿主进程内重载单插件，其余成员不受影响）"
            );
        } else {
            match invoker.force_unload(&m.id).await {
                Ok(()) => info!(
                    target: "plugin_watcher",
                    plugin = %m.id,
                    old_fp = ?old_fp,
                    new_fp = cur_code_fp,
                    "代码变更已驱逐宿主（reload_member 不可用，回退整组驱逐；下次调用按新码重建）"
                ),
                Err(e) => warn!(
                    target: "plugin_watcher",
                    plugin = %m.id,
                    error = %e.message,
                    "宿主驱逐失败（调用时拉取检测兜底）"
                ),
            }
        }
    }
    let (tools, http_routes, observe_awaiting_provision) = if g2_applicable || dynamic_import {
        let outcome = g2_verify_and_sanitize(invoker, m.clone()).await;
        if let Some(ledger) = contract_states {
            ledger.upsert(crate::contract::PluginContractState::derived(
                m,
                true,
                Some(&outcome),
            ));
        }
        if outcome.drift {
            warn!(
                target: "plugin_watcher",
                plugin = %m.id,
                rejected = ?outcome.rejected_tools,
                decl_changed,
                code_changed,
                "G2 复验：声明与实现漂移，相关工具降级为失败桩后重注册（schema 保留在工具面、调用显式失败；其余能力照常）"
            );
            report.drifted_plugins.push(m.id.clone());
        } else if outcome.soft_drift {
            // 软漂移留痕（undeclared 多暴露 / 描述文本漂移）——不拒绝注册、
            // 不染红插件级契约状态，validate-all 报告可见（ADR 2026-11-18 分档）
            warn!(
                target: "plugin_watcher",
                plugin = %m.id,
                "G2 复验：插件存在未声明暴露的工具（不拒绝注册）"
            );
        }
        if outcome.spawn_failed {
            if outcome.observe_awaiting_provision {
                // venv 供给未完成（uv_provision 插件构建进行中）：预算豁免、
                // 逐轮续跑，venv 就绪即自动转正——预期中的首启过渡态，info 留痕。
                info!(
                    target: "plugin_watcher",
                    plugin = %m.id,
                    "G2 复验观测失败：venv 解释器缺失（待 uv_provision 插件供给）——保持声明注册，预算豁免续验，供给完成即自动转正"
                );
            } else {
                warn!(
                    target: "plugin_watcher",
                    plugin = %m.id,
                    "G2 复验观测失败（重试后仍 spawn/上报不可用）——按声明重注册，账本标记校验未完成，待复验"
                );
            }
        }
        let awaiting = outcome.spawn_failed && outcome.observe_awaiting_provision;
        let (tools, http_routes) = crate::plugin_lifecycle::reenable_plugin_capabilities(
            &outcome.manifest,
            registry,
            scopes,
        );
        (tools, http_routes, awaiting)
    } else {
        let (tools, http_routes) =
            crate::plugin_lifecycle::reenable_plugin_capabilities(m, registry, scopes);
        (tools, http_routes, false)
    };
    // 共享 store（AppState.manifests）落**磁盘声明**（未净化）——净化版只存于
    // 注册面/账本；若净化版覆盖 store，enable 热路径读到空工具声明→永远复验
    // 无物→剔除死锁（08-31 实测 task_manage/memory disable-enable 救不回）。
    if let Some(store) = manifests_store {
        let mut guard = store.write().await;
        match guard.iter_mut().find(|x| x.id == m.id) {
            Some(slot) => *slot = m.clone(),
            None => guard.push(m.clone()),
        }
    }
    info!(
        target: "plugin_watcher",
        plugin = %m.id,
        tools, http_routes,
        decl_changed, code_changed,
        "插件变更已复验重注册（无需重启内核）"
    );
    observe_awaiting_provision
}

/// 收尾：新注册插件指纹基线补齐（or_insert 不覆盖）+ 共享 store 增量合并
/// （磁盘发现全集语义：filtered 净化版 + disabled/依赖被拒原始声明）。
async fn sync_merge_store_tail(
    filtered: &[PluginManifest],
    all: &[PluginManifest],
    new_plugin_ids: &[String],
    known_manifest_hashes: &mut HashMap<String, u64>,
    manifests_store: Option<&ManifestsStore>,
) {
    // 新注册插件建立指纹基线（下轮起参与变更检测）。G2 适用插件已在主循环以
    // 声明（raw）指纹落基线——此处 or_insert 只补无工具插件等未落基线者，
    // 不覆盖（filtered 里的净化版指纹一旦落库，下轮必误判变更）。
    for id in new_plugin_ids {
        if let Some(m) = filtered.iter().find(|x| &x.id == id) {
            known_manifest_hashes
                .entry(id.clone())
                .or_insert_with(|| manifest_fingerprint(m));
        }
    }
    // 增量合并新插件 manifest 进共享 store（AppState.manifests），保证状态列表 /
    // re-enable 重注册 / actions 命令查找与注册表一致。幂等：按 id 去重。
    if let Some(store) = manifests_store {
        let mut guard = store.write().await;
        for m in filtered {
            if !guard.iter().any(|x| x.id == m.id) {
                guard.push(m.clone());
            }
        }
        // disabled/依赖被拒的运行期新发现插件 manifest 也进 store：boot 路径是
        // 全量注入（含 disabled），watcher 对齐该语义——store = "磁盘上已发现"
        // 全集，enabled 与否由 enabled_plugin_ids/enablement 表达；注册面不变
        // （仍只注册 filtered）。否则 PUT /plugins/{id}/enabled 查不到 manifest，
        // 启用静默不注册。
        // enabled 条目不覆盖（保留上方合并的 G2 净化版）；disabled 条目内容变更时
        // 刷新（防后续启用拿到过期 manifest）。
        let filtered_ids: HashSet<&str> = filtered.iter().map(|m| m.id.as_str()).collect();
        for m in all {
            if filtered_ids.contains(m.id.as_str()) {
                continue;
            }
            match guard.iter_mut().find(|x| x.id == m.id) {
                Some(slot) => *slot = m.clone(),
                None => guard.push(m.clone()),
            }
        }
    }
}

/// 运行时插件自动发现器（notify watch + 轮询兜底，二选一或并存均可）。
///
/// `spawn` 后返回 [`WatcherHandle`]：`trigger` 可手动注入同步信号（测试 / 外部 API 用），
/// `sync_count` 观察已执行同步次数（断言防抖用）。consumer 任务串行消费触发信号，
/// 独占 `known_ids`（无需锁），故同步调用天然无并发竞态。
pub struct PluginWatcher {
    plugins_dir: PathBuf,
    invoker: Arc<dyn PluginInvoker>,
    registry: Arc<CapabilityRegistryImpl>,
    /// M1：guard 化注册的 scope 表（disable 时结构性收回；默认空表，测试/无注入场景
    /// 退化为 clear_plugin 等价语义——guarded 注册内部仍走 register_tool）。
    scopes: Arc<PluginScopeRegistry>,
    known_ids: HashSet<String>,
    /// GAP-6：plugin_id → manifest 声明内容指纹（磁盘 manifest，变更检测基线，
    /// consumer 独占）。净化后的注册 manifest 指纹不落此表——否则下轮 raw 声明
    /// 必判"变更"，被剔工具随重注册复活。
    known_manifest_hashes: HashMap<String, u64>,
    /// 已知插件上次复验时的代码指纹（consumer 独占）：变化即触发 G2 复验——
    /// sidecar 实现修复不改 manifest，恢复只能靠代码指纹判定。
    known_code_hashes: HashMap<String, u64>,
    /// 动态 MCP 观测连击（plugin_id → 连续失败轮数）：达
    /// [`DYNAMIC_IMPORT_MAX_CONSECUTIVE_FAILS`] 暂停逐轮补观测；声明指纹变化
    /// 或导入成功即重置（2026-09-09 熔断，防远端不可达插件无限堆失败记录）。
    known_obs_fail_streaks: HashMap<String, u32>,
    /// F17 代码指纹迟滞候选表（plugin_id → (候选指纹, 已连击次数)，consumer
    /// 独占跨轮持久）：瞬时 I/O 失败的幻影翻转须连续 N 次同向偏离基线才认
    /// 变更，防「指纹抖动 → 成员热重载永动」。
    code_fp_streaks: HashMap<String, (u64, u32)>,
    /// 插件源码目录解析器（bin 装配注入）。None = 不做代码指纹复验（测试）。
    code_dirs: Option<std::sync::Arc<CodeDirResolver>>,
    /// A3：InProcess 插件 id 已知集合（None = 未建基线，首轮 sync 建立）。
    known_cdylib: Option<HashSet<String>>,
    /// A3：cdylib 集合变更时的重启回调（None = 只记日志；bin 装配时注入，
    /// 内部走 routes::drain_and_exit75——排空 + exit 75 / 逃生门）。
    restart_hook: Option<Arc<dyn Fn() + Send + Sync>>,
    /// 热发现 manifest 共享存储（bin 接线时传 `AppState.manifests`）。
    /// None = 不同步 manifest 列表（旧行为，仅测试场景）。
    manifests_store: Option<ManifestsStore>,
    /// 注册闸 L1：enablement profile。Some 时热发现路径过滤 disabled 插件
    /// （与启动期注册循环对齐）；None = 不过滤（旧行为/测试）。
    enablement: Option<PluginEnablement>,
    /// enablement 重读根（bin 装配时传 config_root）。Some 时每次 sync 前从
    /// `kernel/default_profile.yaml` 重读：PUT enabled 写 profile + 改
    /// enabled_plugin_ids，而注入的 `enablement` 是 boot 快照，卸载→重装的
    /// 插件按旧快照判定会静默撤销运行期禁用——每次 sync 现读消除快照分歧。
    /// sync 稀疏、文件小，重读成本可忽略；None（测试 with_enablement 注入）
    /// 沿用快照。
    profile_reload_root: Option<PathBuf>,
    /// 闸2·观测：热发现校验结果收口（boot 已收口全量；此处补热发现新插件的
    /// 契约状态）。None = 不记录（测试/旧行为）。
    contract_states: Option<Arc<crate::contract::ContractLedger>>,
    /// 卡3 通知面：复验超限落 verify_failed（判定「插件当前不可用」）时的
    /// 通知回调。None = 只落账本与日志（旧行为/测试）。
    unavailable_notifier: Option<crate::plugin_notices::UnavailableNotifier>,
    /// L1 启用集合共享句柄（`AppState.enabled_plugin_ids`）：热发现注册的新插件
    /// 即时并入——sessions thread_fields contributes 与 domain_event 点对点投递
    /// 随热发现生效。None = 不同步（测试/旧行为，要等 PUT enabled 或重启）。
    enabled_ids: Option<Arc<tokio::sync::RwLock<HashSet<String>>>>,
    debounce: Duration,
    poll_interval: Duration,
    /// 1c 同步冷却基值（风暴降噪；env 可覆盖默认，测试可注入短值）。
    sync_cooldown: Duration,
}

impl PluginWatcher {
    pub fn new(
        plugins_dir: PathBuf,
        invoker: Arc<dyn PluginInvoker>,
        registry: Arc<CapabilityRegistryImpl>,
        initial_ids: HashSet<String>,
    ) -> Self {
        Self {
            plugins_dir,
            invoker,
            registry,
            scopes: Arc::new(PluginScopeRegistry::new()),
            known_ids: initial_ids,
            known_manifest_hashes: HashMap::new(),
            known_code_hashes: HashMap::new(),
            known_obs_fail_streaks: HashMap::new(),
            code_fp_streaks: HashMap::new(),
            code_dirs: None,
            known_cdylib: None,
            restart_hook: None,
            manifests_store: None,
            enablement: None,
            profile_reload_root: None,
            contract_states: None,
            unavailable_notifier: None,
            enabled_ids: None,
            debounce: DEFAULT_DEBOUNCE,
            poll_interval: DEFAULT_POLL_INTERVAL,
            sync_cooldown: sync_cooldown_from_env(),
        }
    }

    /// M1：注入共享 scope 表（guarded 注册入账本，disable 时结构性收回；
    /// 默认空表时 guarded 注册等效于普通注册）。
    pub fn with_scopes(mut self, scopes: Arc<PluginScopeRegistry>) -> Self {
        self.scopes = scopes;
        self
    }

    /// 注入插件源码目录解析器（生产装配传 `PluginInvokerImpl::plugin_source_dir`）：
    /// 全量 sidecar 代码指纹变化即驱逐宿主 + G2 插件复验（实现修复后工具恢复，
    /// 无需等 manifest 再改或重启）。不注入 = 仅声明指纹驱动复验（测试/旧行为）。
    pub fn with_code_dir_resolver(mut self, resolver: std::sync::Arc<CodeDirResolver>) -> Self {
        self.code_dirs = Some(resolver);
        self
    }

    /// A3：注入启动期 InProcess 插件 id 基线（boot manifests 派生）。
    ///
    /// 显式给基线时首轮 sync 即可 diff（能捕捉 boot→首轮 sync 窗口内的变更）；
    /// 不给则首轮只建基线（保守，不误触发）。
    pub fn with_initial_cdylib_ids(mut self, ids: HashSet<String>) -> Self {
        self.known_cdylib = Some(ids);
        self
    }

    /// A3：注入 cdylib 集合变更的重启回调（生产由 bin 接线 drain_and_exit75）。
    pub fn with_restart_hook(mut self, hook: Arc<dyn Fn() + Send + Sync>) -> Self {
        self.restart_hook = Some(hook);
        self
    }

    /// 注入 `AppState.manifests` 共享句柄：每轮 sync 后把新发现插件的 manifest
    /// 增量合并进去（/api/v1/plugins 状态列表与注册表保持一致）。
    pub fn with_manifests_store(mut self, store: ManifestsStore) -> Self {
        self.manifests_store = Some(store);
        self
    }

    /// 注入 enablement profile：热发现路径过滤 disabled 插件（注册闸 L1 对齐
    /// 启动期注册循环）。生产装配请改用 [`Self::with_profile_reload`]——快照
    /// 看不到运行期 PUT enabled 的写盘结果。
    pub fn with_enablement(mut self, enablement: PluginEnablement) -> Self {
        self.enablement = Some(enablement);
        self
    }

    /// 注入 profile 重读根（生产装配）：每趟 sync 前按
    /// `<config_root>/kernel/default_profile.yaml` 的文件戳（mtime+size）门控
    /// 重读 enablement——未变复用上次结果（不重读不刷日志），写盘结果下一拍
    /// 即时可见，消除 boot 快照与运行期 PUT enabled 写盘的分歧（见字段注释）。
    pub fn with_profile_reload(mut self, config_root: PathBuf) -> Self {
        self.profile_reload_root = Some(config_root);
        self
    }

    /// 注入闸2·观测账本：热发现校验结果收口（新插件契约状态写入）。
    pub fn with_contract_states(
        mut self,
        contract_states: Arc<crate::contract::ContractLedger>,
    ) -> Self {
        self.contract_states = Some(contract_states);
        self
    }

    /// 注入不可用通知回调（卡3）：复验超限落 verify_failed 终态时外送判定
    /// 事件（内核 main 据此发系统通知）。不注入 = 行为不变。
    pub fn with_unavailable_notifier(
        mut self,
        notifier: crate::plugin_notices::UnavailableNotifier,
    ) -> Self {
        self.unavailable_notifier = Some(notifier);
        self
    }

    /// 注入 L1 启用集合共享句柄：热发现注册的新插件即时并入（语义对齐
    /// `PUT /plugins/{id}/enabled` 的集合更新），thread_fields / domain_event
    /// 面随热发现生效，无需 re-enable 或重启。
    pub fn with_enabled_ids(mut self, enabled: Arc<tokio::sync::RwLock<HashSet<String>>>) -> Self {
        self.enabled_ids = Some(enabled);
        self
    }

    /// 自定义防抖窗口（测试用短值加速）。
    pub fn with_debounce(mut self, debounce: Duration) -> Self {
        self.debounce = debounce;
        self
    }

    /// 自定义轮询兜底间隔（测试用短值加速）。
    pub fn with_poll_interval(mut self, poll_interval: Duration) -> Self {
        self.poll_interval = poll_interval;
        self
    }

    /// 自定义同步冷却基值（1c 风暴降噪；测试用短值加速）。
    pub fn with_sync_cooldown(mut self, sync_cooldown: Duration) -> Self {
        self.sync_cooldown = sync_cooldown;
        self
    }

    /// 启动后台 consumer 任务，返回可注入触发源的 handle。
    ///
    /// consumer 逻辑：收到触发信号 → 防抖（窗口内持续有事件就重置，静默 `debounce` 后执行）
    /// → [`sync_once_with_store`]。两个自动触发源都只往同一个 mpsc 发 `()`，由 consumer 串行处理，
    /// 避免并发 reload 竞态：
    /// - **notify 文件监听**（低延迟主路径）：plugins_dir 下 Create/Modify 即唤醒；
    /// - **轮询兜底**（可靠性主体）：notify 在 Docker volume / WSL / 网络盘上常丢事件，
    ///   每 `poll_interval` 兜底扫一次。
    pub fn spawn(self) -> WatcherHandle {
        let Self {
            plugins_dir,
            invoker,
            registry,
            scopes,
            known_ids,
            known_manifest_hashes,
            known_code_hashes,
            known_obs_fail_streaks,
            code_fp_streaks,
            code_dirs,
            known_cdylib,
            restart_hook,
            manifests_store,
            enablement,
            profile_reload_root,
            contract_states,
            unavailable_notifier,
            enabled_ids,
            debounce,
            poll_interval,
            sync_cooldown,
        } = self;
        let (trigger, mut rx) = mpsc::unbounded_channel::<()>();
        let sync_count = Arc::new(AtomicU32::new(0));
        let sync_count_task = Arc::clone(&sync_count);

        // 循环 E：notify 文件监听（低延迟主路径）。init/watch 失败不致命——轮询兜底。
        let notify_watcher = spawn_notify_watcher(plugins_dir.clone(), trigger.clone());

        // 循环 F：轮询兜底（notify 不可靠环境的可靠性主体）。
        {
            let poll_tx = trigger.clone();
            let poll_activity =
                agentos_core::task_activity::global_registry().register("plugin-watcher-poll");
            tokio::spawn(agentos_core::task_activity::scope(
                poll_activity,
                async move {
                    let mut tick = tokio::time::interval(poll_interval);
                    tick.tick().await; // 跳过首次立即触发
                    agentos_core::task_activity::set_current_label("idle: next poll tick");
                    loop {
                        tick.tick().await;
                        agentos_core::task_activity::set_current_label("emitting poll trigger");
                        let _ = poll_tx.send(());
                        agentos_core::task_activity::set_current_label("idle: next poll tick");
                    }
                },
            ));
        }

        info!(
            target: "plugin_watcher",
            dir = %plugins_dir.display(),
            debounce_ms = debounce.as_millis() as u64,
            poll_secs = poll_interval.as_secs(),
            notify_attached = notify_watcher.is_some(),
            "plugin watcher started (notify+poll)"
        );

        let consumer_activity =
            agentos_core::task_activity::global_registry().register("plugin-watcher-consumer");
        tokio::spawn(agentos_core::task_activity::scope(
            consumer_activity,
            async move {
                agentos_core::task_activity::set_current_label("waiting fs events (debounce)");
                // 持有 notify_watcher 保活（drop 即停止监听）；与 consumer 同生命周期。
                let _notify = notify_watcher;
                let mut known = known_ids;
                let mut known_hashes = known_manifest_hashes;
                let mut known_code = known_code_hashes;
                let mut known_obs_fail = known_obs_fail_streaks;
                let mut code_fp_streaks = code_fp_streaks;
                let mut known_cdylib = known_cdylib;
                // 卡3：已通知过 verify_failed 的插件集（转正清账，再跨线可再报）。
                let mut known_verify_failed: HashSet<String> = HashSet::new();
                // 1c 风暴降噪：上一轮 sync 完成时刻 + 连续无变化轮次（退避依据）。
                let mut last_sync_done: Option<tokio::time::Instant> = None;
                let mut idle_streak: u32 = 0;
                // profile 逐趟取数的 mtime 门（KE-2 ③-a）：文件戳未变不重读，
                // 写盘（PUT enabled/手工编辑）下一拍仍即时可见。
                let mut enablement_cache = PluginEnablementCache::new();

                loop {
                    // 等首个触发事件；所有 sender drop → 退出。
                    if rx.recv().await.is_none() {
                        break;
                    }
                    // 防抖：窗口内持续有事件就重新等待，静默 debounce 时长后才执行。
                    while let Ok(Some(_)) = tokio::time::timeout(debounce, rx.recv()).await {
                        // 匹配到事件即继续等（重置防抖窗口）；超时或 channel 关闭则结束。
                    }
                    // 同步冷却（1c）：距上一轮完成不足本轮冷却窗 → 补足等待。
                    // 风暴期后续波在 mpsc 排队，等待期间到达的事件与本波合并成
                    // 一轮（sync 频率钳到冷却窗）；连续无变化轮退避拉长冷却窗
                    // （上限 = 轮询间隔，无变化期零额外延迟）。
                    let cooldown = sync_cooldown_for(idle_streak, sync_cooldown, poll_interval);
                    if let Some(done) = last_sync_done {
                        let elapsed = done.elapsed();
                        if elapsed < cooldown {
                            tokio::time::sleep(cooldown - elapsed).await;
                        }
                    }
                    // 执行一次同步（幂等：无新插件则 no-op）。
                    // enablement 取数：配置了重读根 → 每趟按 profile 文件戳
                    // （mtime+size）门控重读（未变复用上次结果；写盘结果下一拍
                    // 即时可见，消除 boot 快照分歧）；否则用注入快照（测试路径）。
                    let effective_enablement: Option<&PluginEnablement> = match &profile_reload_root
                    {
                        Some(root) => Some(enablement_cache.load_if_changed(root).0),
                        None => enablement.as_ref(),
                    };
                    let report = match sync_once_with_store_hyst(
                        invoker.as_ref(),
                        &registry,
                        &scopes,
                        &mut known,
                        &mut known_cdylib,
                        manifests_store.as_ref(),
                        &mut known_hashes,
                        &mut known_code,
                        &mut known_obs_fail,
                        &mut code_fp_streaks,
                        code_dirs.as_ref(),
                        effective_enablement,
                        contract_states.as_deref(),
                    )
                    .await
                    {
                        Ok(r) => r,
                        Err(e) => {
                            warn!(target: "plugin_watcher", error = %e.message, "discover sync failed");
                            continue;
                        }
                    };
                    sync_count_task.fetch_add(1, Ordering::Relaxed);
                    last_sync_done = Some(tokio::time::Instant::now());
                    // 退避推进（1c）：有变化轮重置冷却到基值；连续无变化轮 ×2
                    // 退避（上限 = 轮询间隔）——无变化期 discover 重扫频率随
                    // 空闲时长自适应降低，插件一有变更立即回到风暴合并窗。
                    if report_has_changes(&report) {
                        idle_streak = 0;
                    } else {
                        idle_streak = idle_streak.saturating_add(1);
                    }
                    // 卡3：verify_failed 跨线检测（账本 diff，恰在进入终态那轮
                    // 触发一次通知；转正后清账，再跨线可再报）。
                    notify_verify_failed_crossings(
                        contract_states.as_deref(),
                        unavailable_notifier.as_ref(),
                        &mut known_verify_failed,
                        &report.changed_plugin_ids,
                        manifests_store.as_ref(),
                    )
                    .await;
                    // 热发现注册的新插件并入 L1 启用集合（thread_fields /
                    // domain_event 面随热发现生效）。
                    if let Some(enabled) = enabled_ids.as_ref() {
                        merge_report_into_enabled_ids(&report, enabled).await;
                    }
                    if !report.is_empty() || !report.drifted_plugins.is_empty() {
                        info!(
                            target: "plugin_watcher",
                            new_plugins = report.new_plugin_ids.len(),
                            tools = report.tools_registered,
                            http_routes = report.http_routes_registered,
                            drifted = report.drifted_plugins.len(),
                            "auto-discovered new plugins (G2 drift-rejected: {:?})",
                            report.drifted_plugins
                        );
                    }
                    // A3：cdylib 集合变更 → 优雅重启（env 开关 + 注入 hook；无 hook 只记日志）。
                    if let Some(change) = &report.cdylib_change {
                        let enabled = auto_restart_env_enabled(
                            std::env::var("AGENTOS_AUTO_RESTART_ON_CDYLIB_CHANGE").ok(),
                        );
                        trigger_cdylib_restart_if_enabled(change, &restart_hook, enabled);
                    }
                    // 重载波收尾：声明路由巡检（波次收尾主动重注册，消除惰性自愈窗
                    // ——波次 uninstall 收回/复验 revoke 摘掉的声明路由不再等请求
                    // 触发 heal）。仅生产接线（store+enabled 共享句柄在场）时运行；
                    // 全部在册时零动作零日志。
                    if let (Some(store), Some(enabled)) =
                        (manifests_store.as_ref(), enabled_ids.as_ref())
                    {
                        let (plugins, routes) =
                            crate::plugin_lifecycle::sweep_declared_http_routes(
                                &registry, &scopes, store, enabled,
                            )
                            .await;
                        if routes > 0 {
                            info!(
                                target: "plugin_watcher",
                                plugins,
                                routes,
                                "重载波收尾：声明路由巡检补注册完成（additive）"
                            );
                        }
                    }
                    agentos_core::task_activity::set_current_label("waiting fs events (debounce)");
                }
            },
        ));

        WatcherHandle {
            _join: (),
            trigger,
            sync_count,
        }
    }
}

/// 判定 notify 事件是否值得触发一次插件重扫：只关心 plugin.json 的 增/改
/// （GAP-6 manifest 变更重注册主路径）与**新目录创建**（新插件根）。
/// 其余文件（插件源码、llm_core/logs/payload_diag 等运行时产物、编辑器临时
/// 文件）不触发——源码文件变更由轮询的代码指纹比对发现（变化即驱逐宿主，
/// 见 GAP-6 块），不走 notify。
fn notify_event_relevant(kind: notify::EventKind, paths: &[std::path::PathBuf]) -> bool {
    match kind {
        notify::EventKind::Create(notify::event::CreateKind::Folder) => true,
        notify::EventKind::Create(_) | notify::EventKind::Modify(_) => paths
            .iter()
            .any(|p| p.file_name().map(|n| n == "plugin.json").unwrap_or(false)),
        _ => false,
    }
}

/// 建 notify watcher 监听 `plugins_dir`（递归），Create/Modify 事件经临时文件过滤后
/// 往 `tx` 发 `()`。init/watch 失败返回 None（调用方靠轮询兜底）。
///
/// 返回的 watcher 必须被持有以保持监听（drop 即停），由 consumer 任务保活。
fn spawn_notify_watcher(
    plugins_dir: PathBuf,
    tx: UnboundedSender<()>,
) -> Option<notify::RecommendedWatcher> {
    use notify::{RecommendedWatcher, RecursiveMode, Watcher};

    let mut watcher = match RecommendedWatcher::new(
        move |res: Result<notify::Event, notify::Error>| {
            if let Ok(event) = res {
                if notify_event_relevant(event.kind, &event.paths) {
                    let _ = tx.send(());
                }
            }
        },
        notify::Config::default(),
    ) {
        Ok(w) => w,
        Err(e) => {
            warn!(target: "plugin_watcher", error = %e, "notify watcher init failed; relying on polling fallback");
            return None;
        }
    };

    // 多根监听：内置插件根 + 用户插件根（用户根的装卸此前只能等 60s 轮询兜底，
    // 同一台机器上内置根秒级、用户根最坏一分钟——ADR 2026-09-13 §2.3）。
    // 单根失败不致命：continue 到下一根，轮询仍是兜底可靠性主体。
    let mut watched = 0usize;
    for dir in watch_roots(&plugins_dir) {
        if !dir.is_dir() {
            // 用户根可能尚未创建（用户从没装过插件）——不建目录（空目录会掩盖
            // 「无用户插件」语义），仅记日志；用户首次投放时由轮询兜到后即纳入。
            info!(
                target: "plugin_watcher",
                dir = %dir.display(),
                "notify watch skipped (dir absent; polling fallback covers it)"
            );
            continue;
        }
        match watcher.watch(&dir, RecursiveMode::Recursive) {
            Ok(()) => {
                watched += 1;
                info!(target: "plugin_watcher", dir = %dir.display(), "notify watcher attached");
            }
            Err(e) => {
                warn!(target: "plugin_watcher", dir = %dir.display(), error = %e, "notify watch failed; relying on polling fallback");
            }
        }
    }
    if watched == 0 {
        warn!(target: "plugin_watcher", "no directory watched by notify; polling fallback only");
    }
    Some(watcher)
}

/// notify 监听根集合：Tier1 根 + Tier2 根（去重；Tier2 根未交付时只有 Tier1 根）。
///
/// 双根由 boot 从实例启动配置解析后回写 env（ADR 2026-11-07
/// plugin-tiered-single-copy-model：env 只承载已解析值，零推导）——与 invoker
/// 热路径 `collect_plugin_roots` 同源消费同一对变量，避免"监听的目录"与
/// "发现的目录"分叉（历史上 `AGENTOS_PLUGINS_DIR` 未设时 watcher 与 discover
/// 各推一份 root 的坑，见 bin 装配注释）。
fn watch_roots(plugins_dir: &Path) -> Vec<PathBuf> {
    let mut roots = vec![plugins_dir.to_path_buf()];
    if let Ok(tier2) = std::env::var("AGENTOS_PLUGIN_TIER2_ROOT") {
        let tier2 = PathBuf::from(tier2.trim());
        if !tier2.as_os_str().is_empty() && !roots.contains(&tier2) {
            roots.push(tier2);
        }
    }
    roots
}

/// watcher 后台任务的 handle。
pub struct WatcherHandle {
    /// 保留 join（生产丢弃；测试可 abort）。字段名下划线前缀避免未用警告。
    pub _join: (),
    /// 触发源：发 `()` 唤醒 consumer 执行一次同步（测试 / 外部 API 注入用）。
    pub trigger: UnboundedSender<()>,
    /// 已执行的同步次数（防抖断言用）。
    pub sync_count: Arc<AtomicU32>,
}

#[cfg(test)]
mod reload_member_tests;
#[cfg(test)]
mod tests;
