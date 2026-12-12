// @feature: FP-0.2.一 插件协议(state.reads 切片投喂 / 配置注入共用逻辑) | @ci: rust-test
//! 三种 host_type 共用的逻辑：config 注入、PluginInput 构造。
//!
//! 这些逻辑 sidecar / InProcess 都要用，独立成模块避免在 invoker.rs 里
//! 堆叠，也确保三种插件拿到一致的配置和输入。

use agentos_core::traits::EnvConfigField;
use agentos_core::traits::{PluginLoader, PluginManifest};
use agentos_core::types::PluginError;
use serde_json::{json, Value};
use tracing::error;
use tracing::warn;

/// 全量配置装载（[`injected_config`] 的第一步独立化）：config root 递归扫描 +
/// 用户层叠加。错误分级语义（PARSE 上抛 / 其余降级空对象）在此单点承载——
/// 除 [`injected_config`] 外，合宿成员级注入映射（invoker 侧每成员
/// `build_injected_config`）也走本入口，保证多消费方错误语义一致。
/// KE-4：走 [`PluginLoader::load_config_shared`] 共享装载（缓存命中零拷贝，
/// WP-C §4 #3），调用方按 `Arc<Value>` 借用整树。
pub async fn load_full_config(
    loader: &dyn PluginLoader,
) -> Result<std::sync::Arc<Value>, PluginError> {
    match loader.load_config_shared().await {
        Ok(c) => Ok(c),
        Err(e) => {
            if e.code
                .as_deref()
                .map(|c| c.contains("PARSE"))
                .unwrap_or(false)
            {
                return Err(PluginError {
                    message: format!("Plugin config parse error: {e}"),
                    code: Some("CONFIG_PARSE_ERROR".to_string()),
                    source: Some("plugin-invoker".to_string()),
                });
            }
            // 全配置装载失败 = 所有插件拿到空配置（系统级故障，必须显眼）：
            // 2026-11-13 装机事故中这条降级只留 warn，被大量插件注入日志淹没。
            error!(
                "Failed to load plugin config for injection, using empty: {}",
                e
            );
            Ok(std::sync::Arc::new(serde_json::json!({})))
        }
    }
}

/// 加载 manifest 声明的 `config_files` 并按命名空间合并（与 sidecar spawn 同逻辑）。
///
/// `load_config_shared()`（KE-4：缓存命中零拷贝）→ `build_injected_config(full, manifest)`。
/// 解析错误（YAML 语法）上抛；IO/缺文件降级为空对象（同 sidecar）。
///
/// 原生/WASM 插件由此拿到与 sidecar 一致的配置，不再硬编码空 `{}`。
pub async fn injected_config(
    loader: &dyn PluginLoader,
    manifest: &PluginManifest,
) -> Result<Value, PluginError> {
    // 零 config_files 声明短路：注入面恒为空对象（与 build_injected_config 空声明
    // 路径产出同构），不触发全量配置装载——load_config 每次调用先递归 stat 整棵
    // config 树做指纹（131 个 yaml × Defender 实扫 ≈1.4s/次，2026-11-30 任务
    // c0718c8a00b1 热态地板根因），而零声明插件最终只收空对象，整树 stat 纯属
    // 白做。带声明插件走原路径不变。
    if manifest.config_files.is_empty() {
        return Ok(Value::Object(serde_json::Map::new()));
    }
    let full_config = load_full_config(loader).await?;
    Ok(build_injected_config(&full_config, manifest))
}

/// 把 manifest 注入命名空间与引擎步骤 config 合成 sidecar 管道调用的 config。
///
/// 注入键 = config_files[].id 命名空间（如 `context_window`）；步骤 config
/// 键 = `inputs`/`_step_method`，置于后者、同名覆盖（当前两键集合不相交，
/// 覆盖序只为语义确定）。KE-4：直接消费 `injected` 所有权（WP-C §4 #4）——
/// `injected_config` 刚产出的 Owned 树不再 `as_object().cloned()` 再深拷一份，
/// 仅步骤 config 小键（inputs/_step_method）照常克隆。
pub fn merge_injected_with_step_config(injected: Value, step_config: &Value) -> Value {
    // injected 是调用方现算的独占 Value：按对象性直接接管所有权，不再
    // as_object().cloned() 整表深拷（WP-C #4）；步骤 config 借用（键值小，
    // inputs/_step_method 两键，逐键克隆保留）。
    let mut merged = match injected {
        Value::Object(map) => map,
        _ => serde_json::Map::new(),
    };
    if let Some(obj) = step_config.as_object() {
        for (k, v) in obj {
            merged.insert(k.clone(), v.clone());
        }
    }
    Value::Object(merged)
}

/// 给内部 sidecar 工具/服务调用参数附加每调用注入配置（`config` 键）。
///
/// 与管道路径（[`merge_injected_with_step_config`]）同源：SDK 在调用分发
/// 单点按 `arguments["config"]` 做配置变更感知（`on_config_changed`）——
/// 不附带则插件配置冻结在 MCP 握手快照，设置页改配置须重启才生效
/// （2026-09-28 装机版新模型 no healthy deployments 事故根因）。`config`
/// 是内核保留键：插件工具入参不得声明同名参数（工具面零声明，已核）。
/// 非对象入参原样返回不注入（工具入参恒为对象，纯防御形态）。
pub fn tool_arguments_with_config(inputs: &Value, injected: Value) -> Value {
    let Some(mut obj) = inputs.as_object().cloned() else {
        return inputs.clone();
    };
    obj.insert("config".to_string(), injected);
    Value::Object(obj)
}

/// 按 manifest 的 `config_files` 命名空间合并配置（ADR §4.3，P6：只走 config_files）。
///
/// - 声明了 `config_files`：按 `config_files[].id` 命名空间合并（B3）。
/// - 未声明：收空 Object（P6 删除 config_refs 后不再回退全量）。
///
/// 单一真值（2026-09-02 用户裁定）：内联形态（path 空）真值即
/// [`config_defaults_from_fields`]（fields.default 存在 manifest）；引用形态
/// 真值在文件，缺失时同样以 fields.default 组装兜底（G2 已禁止引用形态声明
/// default，该兜底对引用形态恒为空 dict，仅为直构 manifest 的容错）。
pub fn build_injected_config(full_config: &Value, manifest: &PluginManifest) -> Value {
    if manifest.config_files.is_empty() {
        return Value::Object(serde_json::Map::new());
    }
    let mut merged = serde_json::Map::new();
    for mapping in &manifest.config_files {
        let value = if mapping.path.is_empty() {
            // 内联形态：真值在 manifest，无文件语义
            config_defaults_from_fields(&mapping.fields)
        } else {
            resolve_config_path(full_config, &mapping.path)
                .cloned()
                .unwrap_or_else(|| {
                    // env target 条目（.env 密钥）不进 full_config——密钥无默认语义，保持空 dict
                    if mapping.target.as_deref() == Some("env") {
                        serde_json::json!({})
                    } else {
                        config_defaults_from_fields(&mapping.fields)
                    }
                })
        };
        merged.insert(mapping.id.clone(), value);
    }
    Value::Object(merged)
}

/// 从 `config_files[].fields` 的 `default`（extra 透传）组装命名空间 dict。
///
/// 字段 name 支持点号路径（如 `budgets.l1`、`compression.enabled`），按路径
/// 展开为嵌套 Object；无 `default` 或值为 null 的字段跳过。manifest 因此成为
/// 配置值的单一声明源，磁盘文件不必预置模板（文件缺失即用本函数兜底）。
pub fn config_defaults_from_fields(fields: &[EnvConfigField]) -> Value {
    let mut out = serde_json::Map::new();
    for field in fields {
        let Some(extra) = field.extra.as_ref() else {
            continue;
        };
        let Some(default) = extra.get("default") else {
            continue;
        };
        if default.is_null() {
            continue;
        }
        let segs: Vec<&str> = field.name.split('.').collect();
        set_nested_default(&mut out, &segs, default.clone());
    }
    Value::Object(out)
}

fn set_nested_default(map: &mut serde_json::Map<String, Value>, segs: &[&str], value: Value) {
    debug_assert!(!segs.is_empty());
    if segs.len() == 1 {
        map.insert(segs[0].to_string(), value);
        return;
    }
    let entry = map
        .entry(segs[0].to_string())
        .or_insert_with(|| Value::Object(serde_json::Map::new()));
    if let Value::Object(child) = entry {
        set_nested_default(child, &segs[1..], value);
    }
}

/// 按 `config_files[].path` 在递归扫描的 full_config 中定位文件内容。
///
/// 路径归一化：去掉 `config/` 前缀、`.yaml`/`.yml` 后缀，按 `/` 分层下钻。
/// 任一层缺失 → 返回 None（调用方降级为空 dict）。
pub fn resolve_config_path<'a>(full_config: &'a Value, path: &str) -> Option<&'a Value> {
    let normalized = path
        .trim_start_matches("config/")
        .trim_start_matches("config\\");
    let no_ext = normalized
        .strip_suffix(".yaml")
        .or_else(|| normalized.strip_suffix(".yml"))
        .unwrap_or(normalized);
    let mut current = full_config;
    for seg in no_ext.replace('\\', "/").split('/') {
        if seg.is_empty() {
            continue;
        }
        current = current.get(seg)?;
    }
    Some(current)
}

/// 步骤服务调用的约定字段键（服务化提案 §3.4 传输通道）。
///
/// 管道步骤具名调用时，ctx.config 对象携带本键（值为步骤 name），SDK 侧据此
/// 分发到对应注册函数；未携带/值为 execute 时走现行 execute 路径。对齐既有
/// 先例：`tool_call_json`（invoker.rs send_hook_via_execute 注释明示的
/// 「约定字段表达特殊调用」模式）——本设计是该模式的第二次应用。
pub const STEP_METHOD_KEY: &str = "_step_method";

/// state 切片投喂的控制键白名单（`state.reads` 非空时恒带的小键）。
///
/// 管道控制面小键（身份/路由/生命周期信号），体积可忽略；插件按声明切片
/// 投喂时恒带这些键，免去每个插件逐一声明控制键，插件侧对控制键的读取
/// 预期也不随读面声明漂移。state 中不存在的白名单键省略（缺省略）。
pub const STATE_SLICE_CONTROL_KEYS: &[&str] = &[
    "pipeline_id",
    "session_id",
    "thread_id",
    "message_id",
    "run_id",
    "task_id",
    "workspace",
    "conversation_mode",
    "core_type",
    "core_plugin",
    "suspended",
    "ended",
    "next_phase",
    "agent.id",
    "model_tier",
    "agent_level",
];

/// manifest `state.reads` 的非空声明视图：`Some(reads)` = 按声明切片投喂；
/// `None`（无 state 段 / reads 为空）= 全量投喂（迁移期默认，行为零变化）。
pub fn declared_reads(manifest: &PluginManifest) -> Option<&[String]> {
    manifest
        .state
        .as_ref()
        .map(|s| s.reads.as_slice())
        .filter(|r| !r.is_empty())
}

/// 借用切片条目（写面直序列化，值全程不克隆）：单值 / `messages_tail:N`
/// 数组尾切片。
enum BorrowedSliceEntry<'a> {
    Single(&'a Value),
    Tail(&'a [Value]),
}

/// 投喂 state 序列化直写（WP-C #1/#2，sidecar fragments / native state_json
/// 两路共用的单点）：声明非空 → 白名单控制键 ∪ 声明键切片（值借用直写，
/// 不再组装 Value 深拷后二次序列化）；未声明 → 全量 state 直序列化（零拷贝，
/// 迁移期默认字节不变）；未声明 + 迭代共享基座 → 基座 ∪ state 合并对象
/// （state 覆盖基座）。序列化键序为 BTreeMap 键序，与 serde_json::Map 底座
/// 一致，输出字节与既有组装路径逐字节相同。
pub fn write_state_feed<W: ?Sized + std::io::Write>(
    w: &mut W,
    manifest: &PluginManifest,
    ctx_state: &Value,
    base: Option<&serde_json::Map<String, Value>>,
) -> std::io::Result<()> {
    match declared_reads(manifest) {
        Some(reads) => write_state_slice(w, ctx_state, base, reads),
        None => match base {
            // 未声明读取的插件本应全量；共享启用前已校验 body 插件均有 reads，
            // 此分支仅为防御正确性（合并基座 + 迭代写集，语义等价全量）。
            Some(base) if !base.is_empty() => write_merged_base_state(w, base, ctx_state),
            _ => Ok(serde_json::to_writer(w, ctx_state)?),
        },
    }
}

/// 基座 ∪ state 合并对象直写（[`write_state_feed`] 未声明 + 非空基座分支）：
/// 同键 state 后插覆盖基座，BTreeMap 键序与既有合并 Map 序列化字节一致。
fn write_merged_base_state<W: ?Sized + std::io::Write>(
    w: &mut W,
    base: &serde_json::Map<String, Value>,
    ctx_state: &Value,
) -> std::io::Result<()> {
    let mut merged = std::collections::BTreeMap::new();
    for (k, v) in base {
        merged.insert(k.as_str(), BorrowedSliceEntry::Single(v));
    }
    if let Some(obj) = ctx_state.as_object() {
        for (k, v) in obj {
            merged.insert(k.as_str(), BorrowedSliceEntry::Single(v));
        }
    }
    write_borrowed_object(w, &merged)
}

/// 借用条目对象直写：键用 serde_json 字符串序列化（转义同 Map 键），
/// 尾切片写数组字面量。
fn write_borrowed_object<W: ?Sized + std::io::Write>(
    w: &mut W,
    entries: &std::collections::BTreeMap<&str, BorrowedSliceEntry<'_>>,
) -> std::io::Result<()> {
    w.write_all(b"{")?;
    for (idx, (key, entry)) in entries.iter().enumerate() {
        if idx > 0 {
            w.write_all(b",")?;
        }
        serde_json::to_writer(&mut *w, key)?;
        w.write_all(b":")?;
        match entry {
            BorrowedSliceEntry::Single(v) => serde_json::to_writer(&mut *w, v)?,
            BorrowedSliceEntry::Tail(items) => {
                w.write_all(b"[")?;
                for (i, item) in items.iter().enumerate() {
                    if i > 0 {
                        w.write_all(b",")?;
                    }
                    serde_json::to_writer(&mut *w, item)?;
                }
                w.write_all(b"]")?;
            }
        }
    }
    w.write_all(b"}")
}

/// native 路径的投喂 state JSON 串（PluginCtx.state_json）。
pub fn pipeline_state_json(manifest: &PluginManifest, ctx_state: &Value) -> String {
    pipeline_state_json_with_base(manifest, ctx_state, None)
}

/// 带迭代共享基座的 native 投喂串（同 [`write_state_feed`] 回填语义）。
pub fn pipeline_state_json_with_base(
    manifest: &PluginManifest,
    ctx_state: &Value,
    base: Option<&serde_json::Map<String, Value>>,
) -> String {
    let mut buf = Vec::new();
    match write_state_feed(&mut buf, manifest, ctx_state, base) {
        Ok(()) => String::from_utf8(buf).unwrap_or_else(|_| "{}".into()),
        Err(_) => "{}".into(),
    }
}

/// 平键优先的 state 取值（同引擎 Path 求值惯例，engine::condition::eval_value）：
/// 先按整体平键查（本仓 state 惯例——插件 state_updates 平插 "task.status" 等
/// 点键，不拆点），未命中再按点链嵌套解析（嵌套写入方兼容不变）。未命中 None。
fn resolve_state_key<'a>(state: &'a Value, key: &str) -> Option<&'a Value> {
    if let Some(v) = state.get(key) {
        return Some(v);
    }
    let mut cur = state;
    for seg in key.split('.') {
        cur = cur.get(seg)?;
    }
    Some(cur)
}

/// 按 manifest 的 `state.reads` 声明把投喂 state 切片直写进缓冲（sidecar/native
/// 两路共用单点）。
///
/// 投喂 state = 控制键白名单（恒带，[`STATE_SLICE_CONTROL_KEYS`]）∪ 声明键切片。
/// 声明条目四形态：
/// - 键名（含点键）：按 [`resolve_state_key`] 平键优先取值；state 缺该键 →
///   省略不报错（缺省略契约）。
/// - `messages`：state["messages"] 数组全量。
/// - `messages_tail:N`：该数组末尾 N 条（投喂键仍为 `messages`；N ≥ 数组长度 =
///   全数组；loader 装载期已过滤非法 N，此处解析失败按缺键省略）。
/// - `前缀.*`：工作态顶层全部以 `前缀.` 开头的平键（动态键族，如
///   `approval.tickets.<id>`；只认顶层平键，不钻嵌套对象）。段边界精确到点：
///   `approval.tickets_extra` 不在 `approval.tickets.*` 之下。合法形态 = 字面量
///   命名空间前缀 + `.*`（判定单源 [`state_reads_wildcard_head`]）；畸形条目不是
///   通配，按精确键解析（无此键 → 省略）。不截断、不设上限，展开键数越过
///   [`READS_WILDCARD_WARN_KEYS`] 只告警。单段名的大键（`messages` /
///   `system_message` / `tool_schemas` / `raw_tool_calls`）不含点，任何通配都拉不
///   进切片。
///
/// 同键重复声明后者覆盖前者（声明序确定，无歧义）。state 命中优先（迭代写集），
/// 缺失回填基座。值全部借用引用直写，不克隆。
///
/// [`state_reads_wildcard_head`]: agentos_core::traits::state_reads_wildcard_head
fn write_state_slice<W: ?Sized + std::io::Write>(
    w: &mut W,
    full_state: &Value,
    base: Option<&serde_json::Map<String, Value>>,
    reads: &[String],
) -> std::io::Result<()> {
    // 借用条目收进 BTreeMap：键序与 serde_json::Map（BTreeMap 底座）序列化键序
    // 一致，同键后插覆盖前插（控制键先入、声明键后入 = 声明覆盖，同旧组装）。
    let mut out = std::collections::BTreeMap::new();
    for key in STATE_SLICE_CONTROL_KEYS {
        if let Some(v) = resolve_state_key_with_base(full_state, base, key) {
            out.insert(*key, BorrowedSliceEntry::Single(v));
        }
    }
    for entry in reads {
        // 合法形态判定（字面量命名空间前缀 + `.*`）单源于 core；畸形条目不是
        // 通配，按精确键解析（工作态无此键 → 省略）。loader 装载期已对含 `*`
        // 的畸形条目告警忽略，这里是不依赖装载路径的兜底。
        if let Some(head) = agentos_core::traits::state_reads_wildcard_head(entry) {
            expand_wildcard_borrowed(&mut out, full_state, base, head);
            continue;
        }
        if let Some((key, value)) = resolve_read_entry_borrowed(full_state, base, entry) {
            out.insert(key, value);
        }
    }
    write_borrowed_object(w, &out)
}

/// 单条前缀通配展开进切片的键数告警阈值。
///
/// 通配不截断、不设上限——截断 = 静默丢键，对审批票就是丢决定。越过阈值只发
/// 一条 warn（[`READS_WILDCARD_OVERSIZED_MESSAGE`]），不改变投喂内容。键数是
/// 体积的一阶代理：体积本身不度量（要序列化一遍，热路径不做），「键少而单键
/// 很大」（声明了过宽的前缀）抓不到，由声明方负责。
pub(crate) const READS_WILDCARD_WARN_KEYS: usize = 64;

/// 超阈告警文案（契约面，ADR 2026-11-25-own-pipeline-state-via-engine-feed 引用）。
pub(crate) const READS_WILDCARD_OVERSIZED_MESSAGE: &str =
    "state.reads 前缀通配展开键数超阈（不截断，照常投喂）：前缀过宽会削弱切片投喂，请核对声明";

/// 展开键数是否越过告警阈值。
fn wildcard_expansion_oversized(keys: usize) -> bool {
    keys > READS_WILDCARD_WARN_KEYS
}

/// 平键是否在前缀通配之下：以 `<前缀头>.` 开头（段边界精确到点）。
fn under_wildcard_head(key: &str, head: &str) -> bool {
    key.strip_prefix(head)
        .is_some_and(|rest| rest.starts_with('.'))
}

/// 前缀通配展开（借用版，值不克隆）：基座命中先入、state 命中覆盖（与单键
/// 条目「state 命中优先、缺失回填基座」同一取值序）；只看顶层平键。告警口径
/// 不变。
fn expand_wildcard_borrowed<'a>(
    out: &mut std::collections::BTreeMap<&'a str, BorrowedSliceEntry<'a>>,
    state: &'a Value,
    base: Option<&'a serde_json::Map<String, Value>>,
    head: &'a str,
) {
    let mut keys = 0usize;
    if let Some(base) = base {
        for (key, value) in base {
            if under_wildcard_head(key, head) {
                out.insert(key.as_str(), BorrowedSliceEntry::Single(value));
                keys += 1;
            }
        }
    }
    if let Some(obj) = state.as_object() {
        for (key, value) in obj {
            if under_wildcard_head(key, head) {
                if base.is_none_or(|b| !b.contains_key(key.as_str())) {
                    keys += 1;
                }
                out.insert(key.as_str(), BorrowedSliceEntry::Single(value));
            }
        }
    }
    if wildcard_expansion_oversized(keys) {
        warn!(
            entry = format!("{head}.*"),
            keys,
            threshold = READS_WILDCARD_WARN_KEYS,
            "{}",
            READS_WILDCARD_OVERSIZED_MESSAGE
        );
    }
}

/// 平键优先 + 基座回填取值：state 未命中时查迭代共享基座（只读大键）。
fn resolve_state_key_with_base<'a>(
    state: &'a Value,
    base: Option<&'a serde_json::Map<String, Value>>,
    key: &str,
) -> Option<&'a Value> {
    resolve_state_key(state, key).or_else(|| base.and_then(|b| resolve_in_map(b, key)))
}

/// 在对象 map 上做平键优先 + 点链取值（基座回填用，零分配）。
fn resolve_in_map<'a>(map: &'a serde_json::Map<String, Value>, key: &str) -> Option<&'a Value> {
    if let Some(v) = map.get(key) {
        return Some(v);
    }
    let mut segs = key.split('.');
    let mut cur = map.get(segs.next()?)?;
    for seg in segs {
        cur = cur.get(seg)?;
    }
    Some(cur)
}

/// 带共享基座的单条 reads 解析（借用版，值不克隆）：`messages_tail:N` / 键名
/// 均支持基座回填；尾切片是数组区段引用。
fn resolve_read_entry_borrowed<'a>(
    state: &'a Value,
    base: Option<&'a serde_json::Map<String, Value>>,
    entry: &'a str,
) -> Option<(&'a str, BorrowedSliceEntry<'a>)> {
    if let Some(n) = entry.strip_prefix("messages_tail:") {
        let n: usize = n.parse().ok()?;
        let arr = state
            .get("messages")
            .or_else(|| base.and_then(|b| b.get("messages")))?
            .as_array()?;
        let start = arr.len().saturating_sub(n);
        return Some(("messages", BorrowedSliceEntry::Tail(&arr[start..])));
    }
    // 键名形态（含 "messages" 全量——键名直取本身就是数组全量语义）。
    resolve_state_key_with_base(state, base, entry).map(|v| (entry, BorrowedSliceEntry::Single(v)))
}

/// 构造步骤服务调用的额外 config：在既有 config 对象上设置约定字段
/// `_step_method`（值为步骤 name），幂等（重复设置覆盖为最新值）。
///
/// 非对象 config（如标量/数组）不合法——步骤服务调用方（引擎接线）恒传
/// 对象形态；防御性处理：非对象时包成 `{"_step_method": <name>}` 新对象
/// （与 `_plugin_id` 注入先例同构，见 PluginScopedRouter）。
pub fn with_step_method(mut config: Value, step_method: &str) -> Value {
    if let Some(obj) = config.as_object_mut() {
        obj.insert(
            STEP_METHOD_KEY.to_string(),
            Value::String(step_method.to_string()),
        );
        config
    } else {
        json!({ STEP_METHOD_KEY: step_method })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use agentos_core::traits::{
        ConfigFileMapping, EnvConfigField, HostType, ManifestCapabilities, ManifestPermissions,
        PluginType, StateDeclaration,
    };
    use serde_json::json;

    fn manifest_with_id(id: &str, config_files: Vec<ConfigFileMapping>) -> PluginManifest {
        PluginManifest {
            force_include_tools: Vec::new(),
            state: None,
            id: id.to_string(),
            name: format!("Test {id}"),
            description: None,
            version: "1.0.0".to_string(),
            plugin_type: PluginType::Pipeline,
            language: "rust".to_string(),
            host_type: HostType::InProcess,
            host_group: None,
            entry: String::new(),
            capabilities: ManifestCapabilities::default(),
            requires_services: vec![],
            permissions: ManifestPermissions::default(),
            priority: 50,
            mcp: None,
            lifecycle: None,
            native: None,
            requires_content: None,
            invoke_entry: None,
            config_files,
            http_endpoints: vec![],
            ui_schema: None,
            contributes: None,
            restricted_capabilities: Vec::new(),
            enabled: None,
            activation: None,
            provides: None,
            visibility: Default::default(),
            persistent_fields: vec![],
            aux_venvs: Vec::new(),
            export_fields: vec![],
        }
    }

    /// 有 config_files 时，按 config_files[].id 命名空间合并（B3）。
    #[test]
    fn build_injected_config_uses_config_files_namespaced() {
        let full = json!({
            "models": {
                "llm": {"default_model": "glm"},
                "embedding": {"dim": 1024}
            }
        });
        let manifest = manifest_with_id(
            "llm_service",
            vec![
                ConfigFileMapping {
                    id: "llm".to_string(),
                    path: "config/models/llm.yaml".to_string(),
                    label: "LLM".to_string(),
                    target: None,
                    settings: None,
                    fields: vec![],
                },
                ConfigFileMapping {
                    id: "embedding".to_string(),
                    path: "config/models/embedding.yaml".to_string(),
                    label: "Embedding".to_string(),
                    target: None,
                    settings: None,
                    fields: vec![],
                },
            ],
        );
        let injected = build_injected_config(&full, &manifest);
        assert_eq!(injected.as_object().unwrap().len(), 2);
        assert_eq!(injected["llm"]["default_model"], "glm");
        assert_eq!(injected["embedding"]["dim"], 1024);
    }

    /// config_files 声明的文件在 full_config 不存在时，该 id 对应空 dict（不崩）。
    #[test]
    fn build_injected_config_missing_file_yields_empty_dict() {
        let full = json!({"models": {"llm": {"name": "glm"}}});
        let manifest = manifest_with_id(
            "p",
            vec![ConfigFileMapping {
                id: "nope".to_string(),
                path: "config/models/nope.yaml".to_string(),
                label: "Nope".to_string(),
                target: None,
                settings: None,
                fields: vec![],
            }],
        );
        let injected = build_injected_config(&full, &manifest);
        assert_eq!(injected["nope"], json!({}));
    }

    /// manifest 内联默认（ADR 2026-09-02）：文件缺失时按 fields.default 组装，
    /// 点号路径展开为嵌套 Object；null 默认跳过。
    #[test]
    fn build_injected_config_missing_file_falls_back_to_field_defaults() {
        let full = json!({});
        let manifest = manifest_with_id(
            "pipeline_context_window_guard",
            vec![ConfigFileMapping {
                id: "context_window".to_string(),
                path: "config/system/context_window_config.yaml".to_string(),
                label: "上下文窗口配置".to_string(),
                target: None,
                settings: None,
                fields: vec![
                    EnvConfigField {
                        name: "compress_trigger_ratio".to_string(),
                        label: "压缩触发比例".to_string(),
                        field_type: "slider".to_string(),
                        required: false,
                        description: None,
                        extra: Some(
                            json!({"default": 0.55, "min": 0, "max": 1})
                                .as_object()
                                .unwrap()
                                .clone(),
                        ),
                    },
                    EnvConfigField {
                        name: "budgets.l1".to_string(),
                        label: "预算·L1 记忆".to_string(),
                        field_type: "slider".to_string(),
                        required: false,
                        description: None,
                        extra: Some(json!({"default": 0.1}).as_object().unwrap().clone()),
                    },
                    // null 默认（如压缩模型留空）不进入组装
                    EnvConfigField {
                        name: "compression.model".to_string(),
                        label: "压缩模型".to_string(),
                        field_type: "string".to_string(),
                        required: false,
                        description: None,
                        extra: Some(json!({"default": null}).as_object().unwrap().clone()),
                    },
                ],
            }],
        );
        let injected = build_injected_config(&full, &manifest);
        assert_eq!(injected["context_window"]["compress_trigger_ratio"], 0.55);
        assert_eq!(injected["context_window"]["budgets"]["l1"], 0.1);
        assert!(
            injected["context_window"]["compression"].is_null()
                || injected["context_window"]["compression"]["model"].is_null()
                || injected["context_window"]["compression"]
                    .get("model")
                    .is_none()
        );
    }

    /// 内联形态（path 空，单一真值裁定 2026-09-02）：真值 = fields.default，
    /// 不做文件查找（full_config 为空也不影响）。
    #[test]
    fn build_injected_config_inline_entry_uses_field_defaults() {
        let full = json!({});
        let manifest = manifest_with_id(
            "pipeline_context_window_guard",
            vec![ConfigFileMapping {
                id: "context_window".to_string(),
                path: String::new(),
                label: "上下文窗口配置".to_string(),
                target: None,
                settings: None,
                fields: vec![EnvConfigField {
                    name: "compress_trigger_ratio".to_string(),
                    label: "压缩触发比例".to_string(),
                    field_type: "slider".to_string(),
                    required: false,
                    description: None,
                    extra: Some(json!({"default": 0.06}).as_object().unwrap().clone()),
                }],
            }],
        );
        let injected = build_injected_config(&full, &manifest);
        assert_eq!(injected["context_window"]["compress_trigger_ratio"], 0.06);
    }

    /// merge_injected_with_step_config：注入命名空间与步骤 config 合并，
    /// 步骤键（inputs/_step_method）齐全。
    #[test]
    fn merge_injected_with_step_config_overlays_step_keys() {
        let injected = json!({"context_window": {"compress_trigger_ratio": 0.06}});
        let step = json!({"inputs": {"a": 1}, "_step_method": "execute"});
        let merged = merge_injected_with_step_config(injected, &step);
        assert_eq!(merged["context_window"]["compress_trigger_ratio"], 0.06);
        assert_eq!(merged["inputs"]["a"], 1);
        assert_eq!(merged["_step_method"], "execute");
    }

    /// tool_arguments_with_config：注入配置以 config 键附加，原入参键原样保留
    /// （性质断言：键集合 = 原键 ∪ {config}，原值不变）。
    #[test]
    fn tool_arguments_with_config_attaches_and_preserves_inputs() {
        let inputs = json!({"path": "a.txt", "content": "x"});
        let out = tool_arguments_with_config(&inputs, json!({"llm": {"chat": "minimax-m3"}}));
        assert_eq!(out["config"]["llm"]["chat"], "minimax-m3");
        assert_eq!(out["path"], "a.txt");
        assert_eq!(out["content"], "x");
        assert_eq!(out.as_object().map(|o| o.len()), Some(3));
        // 原入参不被变异（调用方仍可复用）
        assert!(inputs.get("config").is_none());
    }

    /// 同名覆盖语义：入参残留旧 config（如上游中转）时注入值赢——每调用
    /// 现算注入是唯一真值源。
    #[test]
    fn tool_arguments_with_config_replaces_stale_config_key() {
        let inputs = json!({"config": {"llm": {"chat": "stale"}}, "q": 1});
        let out = tool_arguments_with_config(&inputs, json!({"llm": {"chat": "fresh"}}));
        assert_eq!(out["config"]["llm"]["chat"], "fresh");
        assert_eq!(out["q"], 1);
    }

    /// 非对象入参（防御形态）：原样返回，不注入不破坏。
    #[test]
    fn tool_arguments_with_config_non_object_passthrough() {
        for odd in [json!("raw"), json!(7), json!(null)] {
            let out = tool_arguments_with_config(&odd, json!({"llm": {}}));
            assert_eq!(out, odd, "non-object inputs must pass through unchanged");
        }
    }

    /// P6：未声明 config_files 的插件收空配置，全量配置里的 secrets 不泄漏。
    #[test]
    fn build_injected_config_no_config_files_yields_empty() {
        let full = json!({
            "models": {"llm": {"name": "glm"}},
            "secrets": {"api_key": "leak"}
        });
        let manifest = manifest_with_id("no_config_plugin", vec![]);
        let injected = build_injected_config(&full, &manifest);
        assert!(
            injected.as_object().map(|o| o.is_empty()).unwrap_or(true),
            "no config_files → empty, got: {injected}"
        );
        assert!(
            injected.get("secrets").is_none(),
            "undeclared secrets must NOT leak"
        );
    }

    #[test]
    fn resolve_config_path_handles_backslash_and_prefix() {
        let full = json!({"x": {"y": 7}});
        assert_eq!(
            resolve_config_path(&full, "config/x/y.yaml"),
            Some(&json!(7))
        );
        assert_eq!(resolve_config_path(&full, "x\\y"), Some(&json!(7)));
        assert_eq!(resolve_config_path(&full, "missing"), None);
    }

    // ── 步骤服务约定字段透传（服务化提案 §3.4）──

    /// 幂等设置：既有 config 对象保留原键，_step_method 覆盖为最新值。
    #[test]
    fn with_step_method_sets_idempotently_and_preserves_keys() {
        let config = json!({"inputs": {"k": "v"}, "other": 1});
        let once = with_step_method(config.clone(), "task.remind");
        assert_eq!(once.get(STEP_METHOD_KEY), Some(&json!("task.remind")));
        assert_eq!(once.get("other"), Some(&json!(1)), "原键保留");
        assert_eq!(once.get("inputs"), Some(&json!({"k": "v"})), "原键保留");
        // 幂等：重复设置覆盖为最新值，不产生重复键
        let twice = with_step_method(once, "task.inject_params");
        assert_eq!(
            twice.get(STEP_METHOD_KEY),
            Some(&json!("task.inject_params"))
        );
        assert_eq!(twice.get("other"), Some(&json!(1)));
        assert_eq!(twice.as_object().map(|o| o.len()), Some(3), "键数不变");
    }

    /// 非对象 config（防御分支）：包成新对象，不 panic 不吞。
    #[test]
    fn with_step_method_wraps_non_object_config() {
        let wrapped = with_step_method(json!(42), "task.remind");
        assert_eq!(wrapped.get(STEP_METHOD_KEY), Some(&json!("task.remind")));
        let wrapped_arr = with_step_method(json!([1, 2]), "task.remind");
        assert_eq!(
            wrapped_arr.get(STEP_METHOD_KEY),
            Some(&json!("task.remind"))
        );
    }

    // ── state.reads 切片组装（W2b）──────────────────────────────────

    fn manifest_with_reads(reads: Vec<&str>) -> PluginManifest {
        let mut m = manifest_with_id("slice_plugin", vec![]);
        m.state = Some(StateDeclaration {
            reads: reads.into_iter().map(str::to_string).collect(),
            ..Default::default()
        });
        m
    }

    /// 声明门控：无 state 段 / 空 reads → None（全量投喂）；非空声明 → Some(条目)。
    /// 未声明分支的字节等价契约在 [`pipeline_state_json_undeclared_is_full_state_bytes`]。
    #[test]
    fn declared_reads_gate_absent_or_empty_is_none() {
        let no_state = manifest_with_id("p1", vec![]);
        let empty_state = manifest_with_reads(vec![]);
        assert!(declared_reads(&no_state).is_none(), "无 state 段 → 全量");
        assert!(declared_reads(&empty_state).is_none(), "空 reads → 全量");
        let declared = manifest_with_reads(vec!["messages", "task.status"]);
        let reads = declared_reads(&declared).expect("非空声明应 Some");
        assert_eq!(
            reads,
            ["messages".to_string(), "task.status".to_string()],
            "声明条目原样透出"
        );
    }

    /// 未声明（无 state 段 / 空 reads）→ 投喂串与全量 state 序列化**字节等价**
    /// （迁移期行为零变化的契约钉死）；声明非空 → 切片串化。
    #[test]
    fn pipeline_state_json_undeclared_is_full_state_bytes() {
        let full = json!({
            "messages": [1, 2, 3],
            "task.status": "running",
            "unrelated_secret": "must-be-present-when-undeclared"
        });
        let no_state = manifest_with_id("p1", vec![]);
        assert_eq!(
            pipeline_state_json(&no_state, &full),
            serde_json::to_string(&full).unwrap(),
            "无 state 段 → 全量字节等价"
        );
        let empty_state = manifest_with_reads(vec![]);
        assert_eq!(
            pipeline_state_json(&empty_state, &full),
            serde_json::to_string(&full).unwrap(),
            "空 reads → 全量字节等价"
        );

        // 区分度输入（符号相反）：声明非空 → 未声明键不在投喂串里。
        let declared = manifest_with_reads(vec!["task.status", "messages"]);
        let out = pipeline_state_json(&declared, &full);
        let parsed: Value = serde_json::from_str(&out).expect("投喂串必为合法 JSON");
        assert_eq!(parsed["task.status"], "running");
        assert_eq!(parsed["messages"], json!([1, 2, 3]));
        assert!(
            !out.contains("unrelated_secret"),
            "未声明键不得出现在投喂串：{out}"
        );
    }

    /// 测试侧组装助手：write_state_slice 直写缓冲后解析回 Value（切片语义断言
    /// 继续按 Value 表达；未声明零拷贝契约由 pipeline_state_json 字节等价测试
    /// 承载，Cow 变体断言随组装路径退役）。
    fn assembled_slice(state: &Value, reads: &[String]) -> Value {
        let mut buf = Vec::new();
        write_state_slice(&mut buf, state, None, reads).unwrap();
        serde_json::from_slice(&buf).unwrap()
    }

    /// 带基座变体（基座回填断言用）。
    fn assembled_slice_with_base(
        state: &Value,
        base: Option<&serde_json::Map<String, Value>>,
        reads: &[String],
    ) -> Value {
        let mut buf = Vec::new();
        write_state_slice(&mut buf, state, base, reads).unwrap();
        serde_json::from_slice(&buf).unwrap()
    }

    /// 切片命中（两组区分度输入）：声明键 + 白名单控制键进切片、未声明且
    /// 非白名单的键被排除；messages 全量形态原数组整体进切片。
    #[test]
    fn assemble_state_slice_hits_declared_and_whitelist_excludes_rest() {
        // 组 1：管道控制面小键 + 点键声明 + 大键排除。
        let state1 = json!({
            "pipeline_id": "pipe-1",
            "session_id": "sess-1",
            "run_id": "run-1",
            "agent.id": "main",
            "task.status": "completed",
            "raw_tool_calls": [{"name": "bash_execute"}],
            "huge_undeclared": {"blob": "x".repeat(100)},
        });
        let fed1 = assembled_slice(
            &state1,
            &["task.status".to_string(), "raw_tool_calls".to_string()],
        );
        assert_eq!(fed1["pipeline_id"], "pipe-1", "白名单键恒带");
        assert_eq!(fed1["session_id"], "sess-1");
        assert_eq!(fed1["run_id"], "run-1");
        assert_eq!(fed1["agent.id"], "main", "白名单点键恒带");
        assert_eq!(fed1["task.status"], "completed", "声明键命中");
        assert_eq!(
            fed1["raw_tool_calls"],
            json!([{"name": "bash_execute"}]),
            "声明键命中"
        );
        assert!(
            fed1.get("huge_undeclared").is_none(),
            "未声明且非白名单的键必须排除：{fed1}"
        );

        // 性质断言：切片键集 ⊆ 白名单 ∪ 声明键集（信息面收缩不变量）。
        let declared: std::collections::HashSet<&str> =
            ["task.status", "raw_tool_calls"].into_iter().collect();
        let allowed: std::collections::HashSet<&str> = STATE_SLICE_CONTROL_KEYS
            .iter()
            .copied()
            .chain(declared.iter().copied())
            .collect();
        for key in fed1.as_object().unwrap().keys() {
            assert!(allowed.contains(key.as_str()), "切片出现越界键 {key}");
        }

        // 组 2：符号量级相反的区分度输入——声明面不同（messages 全量 + 另一
        // 点键），白名单键大面积缺席（缺省略，不造键）。
        let state2 = json!({
            "messages": [{"role": "user"}, {"role": "assistant"}, {"role": "tool"}],
            "model_tier": "heavy",
            "task.owned.depth": 2,
        });
        let fed2 = assembled_slice(
            &state2,
            &["messages".to_string(), "task.owned.depth".to_string()],
        );
        assert_eq!(
            fed2["messages"],
            json!([{"role": "user"}, {"role": "assistant"}, {"role": "tool"}]),
            "messages 全量形态 = 原数组整体"
        );
        assert_eq!(fed2["model_tier"], "heavy");
        assert_eq!(fed2["task.owned.depth"], 2);
        assert!(
            fed2.get("pipeline_id").is_none(),
            "state 缺席的白名单键省略（缺省略，不造键）"
        );
    }

    /// tail:N 语义：投喂键仍为 messages、取末尾 N 条；N ≥ 数组长度 = 全数组；
    /// 单调性质——tail(k) 是 tail(k+1) 的后缀、len(tail(N)) == min(N, len)。
    #[test]
    fn assemble_state_slice_messages_tail_semantics_and_monotonicity() {
        let state = json!({"messages": [0, 1, 2, 3, 4]});

        // 命中：末尾 2 条，键名仍为 messages。
        let fed_tail2 = assembled_slice(&state, &["messages_tail:2".to_string()]);
        assert_eq!(fed_tail2["messages"], json!([3, 4]));

        // N 大于数组长度 = 全尾（不报错、不缺省略）。
        let fed_tail99 = assembled_slice(&state, &["messages_tail:99".to_string()]);
        assert_eq!(fed_tail99["messages"], json!([0, 1, 2, 3, 4]));

        // 性质断言（tail 单调性 + 长度律）：k 从 0 到 len，
        // len(tail(k)) == min(k, len) 且 tail(k) 是 tail(k+1) 的后缀、
        // 也是全数组的后缀。
        let full_arr = state["messages"].as_array().unwrap().clone();
        let len = full_arr.len();
        let mut prev: Option<Vec<Value>> = None;
        for k in 1..=(len + 2) {
            let fed = assembled_slice(&state, &[format!("messages_tail:{k}")]);
            let got = fed["messages"].as_array().unwrap().clone();
            assert_eq!(got.len(), k.min(len), "len(tail:{k}) == min(k, len)");
            assert_eq!(
                got,
                full_arr[len - got.len()..].to_vec(),
                "tail:{k} 必须是全数组的后缀"
            );
            if let Some(p) = prev {
                assert_eq!(
                    got[got.len() - p.len()..].to_vec(),
                    p,
                    "tail(k) 是 tail(k+1) 的后缀（单调性）"
                );
            }
            prev = Some(got);
        }
    }

    /// 缺省略契约：声明了 state 中不存在的键（含 tail 声明而 messages 缺席/
    /// 非数组）→ 该键省略不报错；白名单缺席键同样省略。
    #[test]
    fn assemble_state_slice_missing_keys_omitted_silently() {
        let state = json!({
            "pipeline_id": "pipe-9",
            "messages": "not-an-array",
        });
        let fed = assembled_slice(
            &state,
            &[
                "ghost.key".to_string(),
                "messages_tail:5".to_string(),
                "another_missing".to_string(),
            ],
        );
        assert_eq!(fed["pipeline_id"], "pipe-9", "存在键照常投喂");
        assert!(fed.get("ghost.key").is_none(), "不存在键省略");
        assert!(
            fed.get("messages").is_none(),
            "messages 非数组时 tail 声明省略不报错"
        );
        assert!(fed.get("session_id").is_none(), "白名单缺席键省略");

        // 区分度输入 2：messages 整键缺席时 messages 全量声明同样省略。
        let state2 = json!({"pipeline_id": "pipe-10"});
        let fed2 = assembled_slice(&state2, &["messages".to_string()]);
        assert!(fed2.get("messages").is_none());
        assert_eq!(fed2["pipeline_id"], "pipe-10");
    }

    /// 平键优先（同引擎 Path 求值惯例）：点键先按整体平键查，命中即取；
    /// 平键缺失再按点链嵌套解析（嵌套写入方兼容）。
    #[test]
    fn assemble_state_slice_flat_key_first_then_nested_fallback() {
        // 平键命中：嵌套同路径存在时以平键为准。
        let state = json!({
            "task.status": "flat-wins",
            "task": {"status": "nested-loses", "extra": "only-nested"},
        });
        let fed = assembled_slice(&state, &["task.status".to_string()]);
        assert_eq!(fed["task.status"], "flat-wins", "平键优先");

        // 平键缺失 → 点链嵌套解析兜底（平键形态投喂，插件侧平键可读）。
        let state2 = json!({"agent": {"id": "nested-agent"}});
        let fed2 = assembled_slice(&state2, &["agent.id".to_string()]);
        assert_eq!(fed2["agent.id"], "nested-agent", "嵌套兜底解析");

        // 两处都无 → 省略。
        let state3 = json!({"task": {"other": 1}});
        let fed3 = assembled_slice(&state3, &["task.status".to_string()]);
        assert!(fed3.get("task.status").is_none());
    }

    // ── state.reads 前缀通配（`<前缀>.*`）────────────────────────────

    /// 前缀通配：工作态里全部以 `<前缀>.` 开头的平键进切片（动态键族——
    /// `approval.tickets.<id>` 与其兄弟标记键 `approval.tickets.<id>.consumed_at`），
    /// 前缀边界外的键不进；精确键条目与控制键照常。
    #[test]
    fn assemble_state_slice_prefix_wildcard_feeds_every_key_under_the_prefix() {
        let state = json!({
            "pipeline_id": "pipe-w",
            "prompt.dynamic_vars": {"content": "本轮上下文"},
            "approval.tickets.ap-1": {"status": "pending", "title": "合并分支"},
            "approval.tickets.ap-1.consumed_at": "2026-11-25T00:00:00Z",
            "approval.tickets.ap-2": {"status": "approved"},
            "approval.inbox_rev": 7,
            "approval.tickets_extra": "边界外",
            "task.status": "running",
        });
        let fed = assembled_slice(
            &state,
            &[
                "approval.tickets.*".to_string(),
                "prompt.dynamic_vars".to_string(),
            ],
        );
        assert_eq!(fed["approval.tickets.ap-1"]["title"], "合并分支");
        assert_eq!(
            fed["approval.tickets.ap-1.consumed_at"], "2026-11-25T00:00:00Z",
            "兄弟标记键同在前缀下"
        );
        assert_eq!(fed["approval.tickets.ap-2"]["status"], "approved");
        assert_eq!(
            fed["prompt.dynamic_vars"]["content"], "本轮上下文",
            "精确键条目与通配条目共存"
        );
        assert_eq!(fed["pipeline_id"], "pipe-w", "控制键恒带");
        for outside in [
            "approval.inbox_rev",
            "approval.tickets_extra",
            "task.status",
        ] {
            assert!(
                fed.get(outside).is_none(),
                "前缀边界外的键不得进切片：{outside}"
            );
        }
        assert_eq!(
            fed,
            json!({
                "pipeline_id": "pipe-w",
                "prompt.dynamic_vars": {"content": "本轮上下文"},
                "approval.tickets.ap-1": {"status": "pending", "title": "合并分支"},
                "approval.tickets.ap-1.consumed_at": "2026-11-25T00:00:00Z",
                "approval.tickets.ap-2": {"status": "approved"},
            }),
            "切片恰为控制键 + 精确声明 + 前缀下三键"
        );
    }

    /// 无命中零产出：不造通配条目自身的键名、不钻嵌套对象、不报错。
    #[test]
    fn assemble_state_slice_prefix_wildcard_without_matches_feeds_nothing() {
        let state = json!({"pipeline_id": "pipe-e", "approval": {"tickets": {"nested": 1}}});
        let fed = assembled_slice(&state, &["approval.tickets.*".to_string()]);
        assert_eq!(
            fed,
            json!({"pipeline_id": "pipe-e"}),
            "通配只认顶层平键，无命中时除控制键外零产出"
        );

        // state 非对象：同样零产出、不 panic。
        let fed_odd = assembled_slice(&json!("not-an-object"), &["approval.tickets.*".to_string()]);
        assert_eq!(fed_odd, json!({}));
    }

    /// 畸形条目不是通配：裸 `*`、裸 `.*`、空段 `a..*`、首点 `.a.*`、段内含星
    /// `a*b.*`、通配不在尾部 `a.*.b` 一律按精确键解析（工作态无此键 → 省略），
    /// 不得被当成「全部键」；工作态里恰有同名键时按精确键取到（裸 `*` 是名为
    /// `*` 的键）。
    #[test]
    fn assemble_state_slice_malformed_star_entries_are_exact_keys_not_wildcards() {
        let state = json!({
            "pipeline_id": "pipe-s",
            "task.status": "running",
            "*": "literal",
            "a..*": "odd-literal",
        });
        for entry in [".*", "task.*.status", ".a.*", "a*b.*", "a.*.b"] {
            let fed = assembled_slice(&state, &[entry.to_string()]);
            assert_eq!(
                fed,
                json!({"pipeline_id": "pipe-s"}),
                "{entry} 按精确键解析（无此键 → 省略）"
            );
        }
        for (entry, literal) in [("*", "literal"), ("a..*", "odd-literal")] {
            let fed = assembled_slice(&state, &[entry.to_string()]);
            assert_eq!(
                fed,
                json!({"pipeline_id": "pipe-s", entry: literal}),
                "{entry} 是精确键，不展开成全部键"
            );
        }
    }

    /// 结构性保证：单段名的大键（消息队列、系统提示、工具 schema、原始工具
    /// 调用）不含点——任何通配都拉不进切片，只认顶层平键也不钻它们内部。
    #[test]
    fn assemble_state_slice_wildcards_cannot_reach_single_segment_bulk_keys() {
        let state = json!({
            "messages": [{"role": "user"}, {"role": "assistant"}],
            "system_message": {"content": "x".repeat(1024)},
            "tool_schemas": [{"name": "bash"}],
            "raw_tool_calls": [{"id": "c1"}],
            "task.owned.a1.title": "t",
        });
        for entry in ["task.owned.*", "task.*", "t.*"] {
            let fed = assembled_slice(&state, &[entry.to_string()]);
            for bulk in [
                "messages",
                "system_message",
                "tool_schemas",
                "raw_tool_calls",
            ] {
                assert!(fed.get(bulk).is_none(), "{entry} 不得把 {bulk} 拉进切片");
            }
        }
        let fed = assembled_slice(&state, &["task.owned.*".to_string()]);
        assert_eq!(fed, json!({"task.owned.a1.title": "t"}));
    }

    /// 记录 warn 文案的测试订阅者（线程级 `with_default` 作用域）。
    #[derive(Clone, Default)]
    struct WarnLog(std::sync::Arc<std::sync::Mutex<Vec<String>>>);

    struct MessageOnly<'a>(&'a mut String);

    impl tracing::field::Visit for MessageOnly<'_> {
        fn record_debug(&mut self, field: &tracing::field::Field, value: &dyn std::fmt::Debug) {
            if field.name() == "message" {
                use std::fmt::Write as _;
                let _ = write!(self.0, "{value:?}");
            }
        }
    }

    impl tracing::Subscriber for WarnLog {
        fn register_callsite(
            &self,
            _metadata: &'static tracing::Metadata<'static>,
        ) -> tracing::subscriber::Interest {
            tracing::subscriber::Interest::always()
        }
        fn enabled(&self, _metadata: &tracing::Metadata<'_>) -> bool {
            true
        }
        fn new_span(&self, _span: &tracing::span::Attributes<'_>) -> tracing::Id {
            tracing::Id::from_u64(1)
        }
        fn record(&self, _span: &tracing::Id, _values: &tracing::span::Record<'_>) {}
        fn record_follows_from(&self, _span: &tracing::Id, _follows: &tracing::Id) {}
        fn event(&self, event: &tracing::Event<'_>) {
            if *event.metadata().level() == tracing::Level::WARN {
                let mut message = String::new();
                event.record(&mut MessageOnly(&mut message));
                self.0.lock().unwrap().push(message);
            }
        }
        fn enter(&self, _span: &tracing::Id) {}
        fn exit(&self, _span: &tracing::Id) {}
    }

    /// 超阈不截断 + 告警：前缀下键数越过阈值时全部键照常进切片，同时发一条
    /// warn（文案即契约常量）；阈值以内零告警。两组区分度输入：恰好阈值
    /// （不告警）与阈值 + 1（告警）。键的三种来源各验一遍：只在工作态、只在
    /// 迭代共享基座、两处同键（state 覆盖基座）——同键按去重后的键数判阈。
    #[test]
    fn assemble_state_slice_wildcard_over_threshold_warns_but_never_truncates() {
        let log = WarnLog::default();
        for source in ["state", "base", "overlap"] {
            for (count, expect_warn) in [
                (READS_WILDCARD_WARN_KEYS, false),
                (READS_WILDCARD_WARN_KEYS + 1, true),
            ] {
                let mut family = serde_json::Map::new();
                for i in 0..count {
                    family.insert(
                        format!("approval.tickets.t{i}"),
                        json!({"status": "pending"}),
                    );
                }
                // overlap：工作态覆盖键族的前一半（同键），去重后仍是 count 个键
                let mut state = json!({"pipeline_id": "pipe-t"});
                if source == "overlap" {
                    let overlapped = family
                        .iter()
                        .take(count / 2)
                        .map(|(k, v)| (k.clone(), v.clone()))
                        .collect::<serde_json::Map<String, Value>>();
                    state.as_object_mut().expect("对象").extend(overlapped);
                }
                let base = match source {
                    "state" => {
                        state.as_object_mut().expect("对象").extend(family);
                        None
                    }
                    _ => Some(family),
                };

                let warnings = std::sync::Arc::clone(&log.0);
                let fed = tracing::subscriber::with_default(log.clone(), || {
                    warnings.lock().unwrap().clear();
                    assembled_slice_with_base(
                        &state,
                        base.as_ref(),
                        &["approval.tickets.*".to_string()],
                    )
                });

                assert_eq!(
                    fed.as_object().map(|o| o.len() - 1),
                    Some(count),
                    "{source} 键数 {count}：超阈不截断，全部照常进切片"
                );
                let warned = warnings.lock().unwrap().clone();
                assert_eq!(
                    warned.len(),
                    usize::from(expect_warn),
                    "{source} 键数 {count} 的告警条数（同键去重计）"
                );
                if expect_warn {
                    assert_eq!(
                        warned,
                        vec![READS_WILDCARD_OVERSIZED_MESSAGE.to_string()],
                        "告警文案即契约常量"
                    );
                }
            }
        }
    }

    /// 兼容性：只声明既有三形态（精确键 / `messages` / `messages_tail:N`）时，
    /// 投喂串逐字节等于固定产物——通配形态的引入不改动既有三形态的任何输出。
    #[test]
    fn pipeline_state_json_exact_key_declarations_are_byte_identical() {
        let manifest = manifest_with_reads(vec!["task.status", "messages", "messages_tail:2"]);
        let full = json!({
            "pipeline_id": "pipe-c",
            "task.status": "completed",
            "messages": [1, 2, 3, 4],
            "approval.tickets.t1": {"status": "pending"},
        });
        assert_eq!(
            pipeline_state_json(&manifest, &full),
            r#"{"messages":[3,4],"pipeline_id":"pipe-c","task.status":"completed"}"#,
            "仅三形态声明的投喂串逐字节不变（通配下的键不进）"
        );
    }

    /// 基座回填：迭代 state 缺失的前缀键从共享基座回填，state 命中优先于基座
    /// （与单键条目同一取值序）。
    #[test]
    fn assemble_state_slice_prefix_wildcard_falls_back_to_base_and_state_wins() {
        let mut base = serde_json::Map::new();
        base.insert(
            "approval.tickets.ap-b".to_string(),
            json!({"status": "pending"}),
        );
        base.insert(
            "approval.tickets.ap-s".to_string(),
            json!({"status": "pending"}),
        );
        base.insert("approval.inbox_rev".to_string(), json!(3));
        let state = json!({"approval.tickets.ap-s": {"status": "approved"}});
        let fed =
            assembled_slice_with_base(&state, Some(&base), &["approval.tickets.*".to_string()]);
        assert_eq!(
            fed["approval.tickets.ap-b"]["status"], "pending",
            "基座回填"
        );
        assert_eq!(
            fed["approval.tickets.ap-s"]["status"], "approved",
            "state 命中优先"
        );
        assert!(
            fed.get("approval.inbox_rev").is_none(),
            "基座里的边界外键不进切片"
        );
    }

    /// 经 manifest 声明的投喂串：通配条目声明的动态键族出现在投喂 JSON 里，
    /// 未声明键不出现。
    #[test]
    fn pipeline_state_json_with_wildcard_read_carries_the_dynamic_key_family() {
        let manifest = manifest_with_reads(vec!["approval.tickets.*", "prompt.dynamic_vars"]);
        let full = json!({
            "pipeline_id": "pipe-j",
            "prompt.dynamic_vars": {"content": "c"},
            "approval.tickets.ap-1": {"status": "pending"},
            "unrelated_secret": "must-be-absent",
        });
        let out = pipeline_state_json(&manifest, &full);
        let parsed: Value = serde_json::from_str(&out).expect("投喂串必为合法 JSON");
        assert_eq!(parsed["approval.tickets.ap-1"]["status"], "pending");
        assert_eq!(parsed["prompt.dynamic_vars"]["content"], "c");
        assert!(
            !out.contains("unrelated_secret"),
            "未声明键不得出现在投喂串：{out}"
        );
    }

    // ── injected_config 零声明短路：空 config_files 不触发全量配置装载 ──

    /// load_config 调用计数替身（短路正确性的观察面）。
    struct CountingLoader {
        load_config_calls: std::sync::atomic::AtomicUsize,
        config: Value,
    }

    #[async_trait::async_trait]
    impl PluginLoader for CountingLoader {
        async fn discover(&self, _root_paths: &[&str]) -> Result<Vec<PluginManifest>, PluginError> {
            Ok(Vec::new())
        }
        fn validate_manifest(&self, _manifest: &PluginManifest) -> Result<(), PluginError> {
            Ok(())
        }
        async fn load(
            &self,
            _plugin_id: &str,
        ) -> Result<agentos_core::traits::LoadedPlugin, PluginError> {
            unreachable!("本用例不触发 load")
        }
        async fn unload(&self, _plugin_id: &str) -> Result<(), PluginError> {
            Ok(())
        }
        fn get_status(&self, _plugin_id: &str) -> agentos_core::traits::PluginStatus {
            agentos_core::traits::PluginStatus::Discovered
        }
        async fn load_config(&self) -> Result<Value, PluginError> {
            self.load_config_calls
                .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            Ok(self.config.clone())
        }
    }

    /// 零 config_files 声明的插件（如 workspace）短路返回空对象，不触发
    /// 全量配置装载——load_config 每次调用先递归 stat 整棵 config 树做指纹
    /// （131 个 yaml × Defender 实扫 ≈1.4s，2026-11-30 任务 c0718c8a00b1
    /// 热态地板根因），而零声明插件的注入面恒为空对象（build_injected_config
    /// 空声明路径），扫描纯属白做。带声明的插件不受影响（第二组断言保路径）。
    #[tokio::test]
    async fn injected_config_skips_full_config_load_for_empty_declaration() {
        // full_config 按目录层级嵌套（collect_yaml_dir 真实结构）：
        // config/models/llm.yaml -> {"models": {"llm": ...}}
        let config = json!({"models": {"llm": {"default_model": "m"}}});
        let loader = CountingLoader {
            load_config_calls: std::sync::atomic::AtomicUsize::new(0),
            config: config.clone(),
        };

        // 第一组：零声明 → 零装载、空对象（产出与 build_injected_config
        // 空声明路径逐字节相同——短路的语义正确性锚）
        let bare = manifest_with_id("bare_plugin", vec![]);
        let injected = injected_config(&loader, &bare).await.expect("零声明应成功");
        assert!(
            injected.as_object().is_some_and(|o| o.is_empty()),
            "零声明注入面 = 空对象: {injected}"
        );
        assert_eq!(
            loader
                .load_config_calls
                .load(std::sync::atomic::Ordering::SeqCst),
            0,
            "零声明不得触发全量配置装载（每请求整树 stat 是热态地板根因）"
        );

        // 第二组（防短路误伤）：带声明 → 装载 1 次且命名空间合并语义不变
        let declared = manifest_with_id(
            "declared_plugin",
            vec![ConfigFileMapping {
                id: "llm".to_string(),
                path: "config/models/llm.yaml".to_string(),
                label: "LLM".to_string(),
                target: None,
                settings: None,
                fields: vec![],
            }],
        );
        let injected = injected_config(&loader, &declared)
            .await
            .expect("带声明应成功");
        assert_eq!(
            loader
                .load_config_calls
                .load(std::sync::atomic::Ordering::SeqCst),
            1,
            "带声明仍走全量装载（短路只豁免零声明）"
        );
        assert_eq!(
            injected["llm"]["default_model"], "m",
            "命名空间合并语义不变"
        );
    }

    // ── injected_config 的错误分化：PARSE 上抛、非 PARSE 降级空对象 ──

    /// load_config 报 PARSE 类错误 → 上抛 CONFIG_PARSE_ERROR（配置语法错不可
    /// 静默降级，插件拿到半吊子配置比拿空配置更危险）。
    /// 对照：非 PARSE 错误（IO/缺文件）→ warn + 空配置继续。
    #[tokio::test]
    async fn injected_config_parse_error_is_raised_others_degrade() {
        /// 按预设错误码返回失败的 loader 替身。
        struct FailingLoader(Option<String>);

        #[async_trait::async_trait]
        impl PluginLoader for FailingLoader {
            async fn discover(
                &self,
                _root_paths: &[&str],
            ) -> Result<Vec<PluginManifest>, PluginError> {
                Ok(Vec::new())
            }
            fn validate_manifest(&self, _manifest: &PluginManifest) -> Result<(), PluginError> {
                Ok(())
            }
            async fn load(
                &self,
                _plugin_id: &str,
            ) -> Result<agentos_core::traits::LoadedPlugin, PluginError> {
                unreachable!("本用例不触发 load")
            }
            async fn unload(&self, _plugin_id: &str) -> Result<(), PluginError> {
                Ok(())
            }
            fn get_status(&self, _plugin_id: &str) -> agentos_core::traits::PluginStatus {
                agentos_core::traits::PluginStatus::Discovered
            }
            async fn load_config(&self) -> Result<Value, PluginError> {
                Err(PluginError {
                    message: "yaml syntax error at line 3".to_string(),
                    code: self.0.clone(),
                    source: Some("plugin-loader".to_string()),
                })
            }
        }

        // 短路后零声明不再进装载路径，错误分化用带声明 manifest 走真实装载
        //（短路语义由 injected_config_skips_full_config_load_for_empty_declaration 锁定）。
        let manifest = manifest_with_id(
            "cfg_err",
            vec![ConfigFileMapping {
                id: "llm".to_string(),
                path: "config/models/llm.yaml".to_string(),
                label: "LLM".to_string(),
                target: None,
                settings: None,
                fields: vec![],
            }],
        );

        // PARSE 类错误：上抛且带 CONFIG_PARSE_ERROR
        let parse_loader = FailingLoader(Some("CONFIG_PARSE".to_string()));
        let err = injected_config(&parse_loader, &manifest)
            .await
            .expect_err("PARSE 类错误应上抛");
        assert_eq!(err.code.as_deref(), Some("CONFIG_PARSE_ERROR"));
        assert!(
            err.message.contains("yaml syntax error"),
            "应保留底层错误信息: {}",
            err.message
        );

        // 非 PARSE 错误：降级空配置
        let io_loader = FailingLoader(Some("CONFIG_IO".to_string()));
        let cfg = injected_config(&io_loader, &manifest)
            .await
            .expect("非 PARSE 错误应降级");
        assert_eq!(
            cfg["llm"],
            json!({}),
            "降级不抛错；缺失文件命名空间收 fields 兜底（空 dict）"
        );
        // 无 code 的错误同样走降级分支（保守：无法判定为解析错就不上抛）
        let uncoded = FailingLoader(None);
        let cfg = injected_config(&uncoded, &manifest)
            .await
            .expect("无错误码应降级");
        assert_eq!(
            cfg["llm"],
            json!({}),
            "降级不抛错；缺失文件命名空间收 fields 兜底（空 dict）"
        );
    }

    // ── config_defaults_from_fields 的字段级跳过 ──

    /// 无 `extra` 的字段与无 `default` 键的字段都跳过（不得产出 null 占位）。
    #[test]
    fn config_defaults_skips_fields_without_extra_or_default() {
        let fields = vec![
            EnvConfigField {
                name: "no_extra".to_string(),
                label: "NE".to_string(),
                field_type: "text".to_string(),
                required: false,
                description: None,
                extra: None,
            },
            EnvConfigField {
                name: "no_default".to_string(),
                label: "ND".to_string(),
                field_type: "text".to_string(),
                required: false,
                description: None,
                extra: Some(json!({"placeholder": "x"}).as_object().unwrap().clone()),
            },
            EnvConfigField {
                name: "null_default".to_string(),
                label: "Nul".to_string(),
                field_type: "text".to_string(),
                required: false,
                description: None,
                extra: Some(json!({"default": null}).as_object().unwrap().clone()),
            },
            EnvConfigField {
                name: "has_default".to_string(),
                label: "HD".to_string(),
                field_type: "text".to_string(),
                required: false,
                description: None,
                extra: Some(json!({"default": "v"}).as_object().unwrap().clone()),
            },
        ];
        let out = config_defaults_from_fields(&fields);
        assert_eq!(out["has_default"], "v");
        for skipped in ["no_extra", "no_default", "null_default"] {
            assert!(
                out.get(skipped).is_none(),
                "{skipped} 缺 extra/default 不得产出占位"
            );
        }
        assert_eq!(out.as_object().unwrap().len(), 1, "只有一条真值: {out}");
    }

    /// 点号路径展开为嵌套 Object；多字段共享前缀时合并（不互相顶掉）。
    #[test]
    fn config_defaults_expands_dot_paths_into_nested_object() {
        let fields = vec![
            EnvConfigField {
                name: "context_window.budgets.l1".to_string(),
                label: "L1".to_string(),
                field_type: "number".to_string(),
                required: false,
                description: None,
                extra: Some(json!({"default": 0.6}).as_object().unwrap().clone()),
            },
            EnvConfigField {
                name: "context_window.budgets.l2".to_string(),
                label: "L2".to_string(),
                field_type: "number".to_string(),
                required: false,
                description: None,
                extra: Some(json!({"default": 0.3}).as_object().unwrap().clone()),
            },
            EnvConfigField {
                name: "context_window.enabled".to_string(),
                label: "E".to_string(),
                field_type: "toggle".to_string(),
                required: false,
                description: None,
                extra: Some(json!({"default": true}).as_object().unwrap().clone()),
            },
        ];
        let out = config_defaults_from_fields(&fields);
        assert_eq!(out["context_window"]["budgets"]["l1"], 0.6);
        assert_eq!(out["context_window"]["budgets"]["l2"], 0.3);
        assert_eq!(out["context_window"]["enabled"], true);
        assert_eq!(
            out["context_window"]["budgets"].as_object().unwrap().len(),
            2,
            "同前缀字段应合并而非相互覆盖: {out}"
        );
    }

    // ── build_injected_config 的 env target 与引用形态兜底 ──

    /// env target 条目且引用文件缺失：不得用 fields.default 兜底（密钥无默认
    /// 语义），保持空 dict。对照：非 env 的引用形态条目兜底为 defaults。
    #[test]
    fn build_injected_config_env_target_refuses_default_fallback() {
        let full = json!({});
        let env_mapping = ConfigFileMapping {
            id: "secrets".to_string(),
            settings: None,
            path: ".env".to_string(),
            label: "环境变量".to_string(),
            target: Some("env".to_string()),
            fields: vec![EnvConfigField {
                name: "API_KEY".to_string(),
                label: "K".to_string(),
                field_type: "text".to_string(),
                required: false,
                description: None,
                extra: Some(
                    json!({"default": "must-not-leak"})
                        .as_object()
                        .unwrap()
                        .clone(),
                ),
            }],
        };
        let plain_mapping = ConfigFileMapping {
            id: "plain".to_string(),
            settings: None,
            path: "config/plain.yaml".to_string(),
            label: "Plain".to_string(),
            target: Some("config".to_string()),
            fields: vec![EnvConfigField {
                name: "k".to_string(),
                label: "K".to_string(),
                field_type: "text".to_string(),
                required: false,
                description: None,
                extra: Some(
                    json!({"default": "fallback-value"})
                        .as_object()
                        .unwrap()
                        .clone(),
                ),
            }],
        };
        let manifest = manifest_with_id("cfg_env", vec![env_mapping, plain_mapping]);

        let injected = build_injected_config(&full, &manifest);
        assert!(
            injected["secrets"]
                .as_object()
                .is_some_and(|o| o.is_empty()),
            "env 条目缺失应保持空 dict（密钥无默认语义）: {injected}"
        );
        assert!(
            injected["secrets"].get("API_KEY").is_none(),
            "默认值不得进 env 命名空间: {injected}"
        );
        assert_eq!(
            injected["plain"]["k"], "fallback-value",
            "非 env 引用形态缺失时以 defaults 兜底: {injected}"
        );
    }

    /// 内联形态（path 空）：值取 fields.default，不进文件解析。
    #[test]
    fn build_injected_config_inline_form_uses_field_defaults() {
        let full = json!({"inline_ns": {"stale": "should-be-ignored"}});
        let inline = ConfigFileMapping {
            id: "inline_ns".to_string(),
            settings: None,
            path: String::new(),
            label: "Inline".to_string(),
            target: None,
            fields: vec![EnvConfigField {
                name: "fresh".to_string(),
                label: "F".to_string(),
                field_type: "text".to_string(),
                required: false,
                description: None,
                extra: Some(
                    json!({"default": "from-manifest"})
                        .as_object()
                        .unwrap()
                        .clone(),
                ),
            }],
        };
        let manifest = manifest_with_id("cfg_inline", vec![inline]);

        let injected = build_injected_config(&full, &manifest);
        assert_eq!(
            injected["inline_ns"]["fresh"], "from-manifest",
            "内联形态真值在 manifest: {injected}"
        );
        assert!(
            injected["inline_ns"].get("stale").is_none(),
            "内联形态不读全量配置（单一真值）: {injected}"
        );
    }

    // ── merge_injected_with_step_config：非对象输入的宽容处理 ──

    /// injected 非对象 → 视作空 dict 起步；step_config 非对象 → 不并入任何键。
    /// 两种非对象输入都不得 panic（合并点必须宽容）。
    #[test]
    fn merge_injected_with_step_config_tolerates_non_objects() {
        // 两侧皆非对象
        assert_eq!(
            merge_injected_with_step_config(json!("not-an-object"), &json!(42)),
            json!({}),
            "两侧非对象 → 空对象"
        );
        // injected 非对象、step 是对象
        let merged = merge_injected_with_step_config(json!(null), &json!({"a": 1}));
        assert_eq!(merged, json!({"a": 1}), "step 键应并入");
        // injected 是对象、step 非对象 → 保留 injected
        let merged = merge_injected_with_step_config(json!({"keep": 1}), &json!([]));
        assert_eq!(merged, json!({"keep": 1}), "step 非对象不应清空配置");
    }

    /// step_config 与 injected 同名键 → step 覆盖（语义确定：后者胜）。
    #[test]
    fn merge_injected_with_step_config_step_wins_on_collision() {
        let injected = json!({"shared": "from-manifest", "only_injected": 1});
        let step = json!({"shared": "from-step"});
        let merged = merge_injected_with_step_config(injected, &step);
        assert_eq!(merged["shared"], "from-step", "step config 覆盖同名键");
        assert_eq!(merged["only_injected"], 1, "非同名键保留");
    }
}
