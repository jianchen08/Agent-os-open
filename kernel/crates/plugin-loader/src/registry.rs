// @feature: FP-0.2.一 插件协议 | @ci: rust-test
//! 能力注册表 + 服务依赖解析（服务唯一轴）
//!

use std::cmp::Reverse;
use std::collections::{BinaryHeap, HashMap, HashSet};
use std::sync::Arc;

use agentos_core::traits::{
    CapabilityRegistry, HttpEndpoint, HttpRouteDescriptor, PluginManifest, ToolDescriptor,
};
use agentos_core::types::{RouteType, ToolCategory};
use async_trait::async_trait;
use parking_lot::RwLock;
use tracing::info;

/// 内核保留路径段 denylist（ADR 附录 E.1.3）：插件端点 path 任一段命中即拒。
const KERNEL_RESERVED_PATH_SEGMENTS: &[&str] = &["ws", "health"];

/// HTTP 路由 key：path + method 唯一标识一个端点（ADR §3.3：path+method 才算冲突）。
#[derive(Debug, Clone, Hash, PartialEq, Eq)]
struct RouteKey {
    path: String,
    method: String,
}

/// 属地前缀匹配（F-min）：workspace 是否等于 root 或落于其下。
///
/// 双侧归一（小写化 + 分隔符统一为 `\`）后做边界比对——云内核（POSIX）上
/// 比对的是两端原样的 Windows 形态路径字符串，归一必须无条件执行（对齐
/// 本机 server 守卫 `os.path.normcase` 的 NTFS 语义）；`\` 后缀防
/// `/a/b` 误配 `/a/bc` 的同构问题。
fn workspace_within(workspace: &str, root: &str) -> bool {
    let norm = |s: &str| s.to_lowercase().replace('/', "\\");
    let ws = norm(workspace);
    let rt = norm(root);
    if ws == rt {
        return true;
    }
    let prefix = if rt.ends_with('\\') {
        rt
    } else {
        format!("{rt}\\")
    };
    ws.starts_with(&prefix)
}

/// 能力注册表实现。
///
/// 管理三类能力：
/// 1. Tools: 工具插件/系统插件提供的工具
/// 2. RouteSignals: 管道插件声明的路由信号
/// 3. HttpRoutes: 插件贡献的 HTTP 端点（ADR §3.3）
///
/// （原 Resources/ModeResources 维度已删除：Resources 注册链无消费方；
/// 模式包资源改按需聚合——ADR 2026-10-15-mode-registry-retirement，
/// 消费方 api/src/mode_view.rs 现算，零注册状态。）
pub struct CapabilityRegistryImpl {
    tools: RwLock<HashMap<String, ToolDescriptor>>,
    /// 同名多实例表（F-min 属地路由，设计文档 §53）：工具名 → 全部实例。
    /// 主实例表（tools）承载既有读面；本表承载同名裁决的完整实例集。
    tool_instances: RwLock<HashMap<String, Vec<ToolDescriptor>>>,
    /// 宿主领地表（manifest mcp.allowed_roots 登记）：plugin_id → roots。
    hosts: RwLock<HashMap<String, Vec<String>>>,
    tools_by_plugin: RwLock<HashMap<String, Vec<String>>>,
    route_signals_by_plugin: RwLock<HashMap<String, Vec<RouteType>>>,
    /// HTTP 端点维度（ADR §3.3）：RouteKey → 已注册描述符。
    http_routes: RwLock<HashMap<RouteKey, HttpRouteDescriptor>>,
    /// 插件 → 其注册的 RouteKey 列表（注销时清除用）。
    http_routes_by_plugin: RwLock<HashMap<String, Vec<RouteKey>>>,
}

impl CapabilityRegistryImpl {
    pub fn new() -> Self {
        Self {
            tools: RwLock::new(HashMap::new()),
            tool_instances: RwLock::new(HashMap::new()),
            hosts: RwLock::new(HashMap::new()),
            tools_by_plugin: RwLock::new(HashMap::new()),
            route_signals_by_plugin: RwLock::new(HashMap::new()),
            http_routes: RwLock::new(HashMap::new()),
            http_routes_by_plugin: RwLock::new(HashMap::new()),
        }
    }

    /// 内存驻留快照（堆栈级诊断面 GET /api/v1/system/memory-breakdown 消费）。
    ///
    /// 各维度条目数为实测计数（锁内 len）；描述符本体字节不逐条序列化
    /// （诊断读面不做全量深拷）。
    pub fn memory_stats(&self) -> RegistryMemoryStats {
        RegistryMemoryStats {
            tools: self.tools.read().len(),
            route_signal_plugins: self.route_signals_by_plugin.read().len(),
            http_routes: self.http_routes.read().len(),
        }
    }
}

/// [`CapabilityRegistryImpl::memory_stats`] 快照。
#[derive(Debug, Default, Clone, serde::Serialize)]
pub struct RegistryMemoryStats {
    /// 已注册工具描述符数。
    pub tools: usize,
    /// 声明路由信号的插件数。
    pub route_signal_plugins: usize,
    /// 已注册插件 HTTP 端点数。
    pub http_routes: usize,
}

impl Default for CapabilityRegistryImpl {
    fn default() -> Self {
        Self::new()
    }
}

// ── M1：PluginScope + RegistrationGuard（Cordis Fiber DisposableList 的 RAII 化）──

/// per-plugin 注册账本：插件在内核侧的一切注册都以 guard 形式登记在此，
/// scope 收回（drop 或显式 revoke_all）= 该插件全部注册一次性结构性收回。
///
/// 对应 Cordis `Fiber._disposables`（DisposableList）：每个注册自动挂进当前插件
/// 副作用清单，卸载逆序回收。区别是 Rust 用 Drop 语义做类型系统保证——
/// "禁用即摘除"不再依赖各注册点各自记得调 unregister。
pub struct PluginScope {
    plugin_id: String,
    guards: parking_lot::Mutex<Vec<agentos_core::traits::RegistrationGuard>>,
}

impl PluginScope {
    pub fn new(plugin_id: impl Into<String>) -> Self {
        Self {
            plugin_id: plugin_id.into(),
            guards: parking_lot::Mutex::new(Vec::new()),
        }
    }

    pub fn plugin_id(&self) -> &str {
        &self.plugin_id
    }

    /// 登记一条注册的撤销 guard。guard 被 track 后所有权归 scope，
    /// 单条提前注销用 [`Self::revoke_all`] 之外的按需 disarm 不支持
    /// （单条撤销语义由裸 guard 使用方持有；scope 只做整插件收回）。
    pub fn track(&self, guard: agentos_core::traits::RegistrationGuard) {
        self.guards.lock().push(guard);
    }

    /// 显式收回全部登记（与 drop 等价，供 disable 路径显式调用）。
    /// 逆序回收（与 Cordis LIFO 语义一致）：后注册的先撤。
    pub fn revoke_all(&self) {
        let mut guards = self.guards.lock();
        while let Some(g) = guards.pop() {
            drop(g);
        }
    }

    /// 已登记的注册条数（测试/诊断用）。
    pub fn len(&self) -> usize {
        self.guards.lock().len()
    }

    pub fn is_empty(&self) -> bool {
        self.guards.lock().is_empty()
    }
}

impl Drop for PluginScope {
    fn drop(&mut self) {
        // LIFO 逆序收回（与 revoke_all 一致；guards 字段取空后逐条 drop 触发撤销）。
        let mut guards = std::mem::take(&mut *self.guards.lock());
        while let Some(g) = guards.pop() {
            drop(g);
        }
    }
}

/// 全局插件 scope 表（plugin_id → PluginScope）。
///
/// disable/unload 路径调 [`Self::revoke`]：移除并收回该插件全部注册。
/// 注册路径经 guarded 注册方法自动登记（见 [`CapabilityRegistryImpl`]）。
#[derive(Default)]
pub struct PluginScopeRegistry {
    scopes: RwLock<HashMap<String, Arc<PluginScope>>>,
}

impl PluginScopeRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    /// 取（或建）某插件的 scope。幂等。
    pub fn scope_of(&self, plugin_id: &str) -> Arc<PluginScope> {
        if let Some(s) = self.scopes.read().get(plugin_id) {
            return Arc::clone(s);
        }
        let mut w = self.scopes.write();
        Arc::clone(
            w.entry(plugin_id.to_string())
                .or_insert_with(|| Arc::new(PluginScope::new(plugin_id))),
        )
    }

    /// 收回某插件的全部注册并移除 scope。不存在则 no-op（幂等）。
    pub fn revoke(&self, plugin_id: &str) {
        if let Some(scope) = self.scopes.write().remove(plugin_id) {
            scope.revoke_all();
        }
    }

    /// 当前登记的 scope 数（测试/诊断用）。
    pub fn len(&self) -> usize {
        self.scopes.read().len()
    }

    pub fn is_empty(&self) -> bool {
        self.scopes.read().is_empty()
    }
}

impl CapabilityRegistryImpl {
    // ── 单条移除（与 unregister_tools / clear_plugin 同族：map + by_plugin 索引）──

    /// 移除单个工具注册（guard revoke 用；与 unregister_tools 同族逻辑，按名单条移除）。
    fn remove_tool_entry(&self, plugin_id: &str, tool_name: &str) {
        let replacement = {
            {
                let mut instances = self.tool_instances.write();
                if let Some(entry) = instances.get_mut(tool_name) {
                    entry.retain(|t| t.plugin_id != plugin_id);
                    if entry.is_empty() {
                        instances.remove(tool_name);
                    }
                }
                // 写锁在此 drop（elect_primary 同锁读，parking_lot 不可重入）。
            }
            self.elect_primary(tool_name)
        };
        let mut tools = self.tools.write();
        match replacement {
            Some(td) => {
                tools.insert(tool_name.to_string(), td);
            }
            None => {
                tools.remove(tool_name);
            }
        }
        if let Some(names) = self.tools_by_plugin.write().get_mut(plugin_id) {
            names.retain(|n| n != tool_name);
        }
    }

    /// 从多实例表递补某工具的主实例：非宿主实例优先，全部宿主实例取首个
    /// （与 resolve_tool_instance 缺省裁决同规）。只在持有 tools 写锁的上下文
    /// 调用——本函数不触碰 tools 锁，避免同线程读写锁死锁。
    fn elect_primary(&self, name: &str) -> Option<ToolDescriptor> {
        let instances = self.tool_instances.read().get(name)?.clone();
        let hosts = self.hosts.read();
        instances
            .iter()
            .find(|t| !hosts.contains_key(&t.plugin_id))
            .or_else(|| instances.first())
            .cloned()
    }

    /// 移除该插件的路由信号声明。
    fn remove_route_signals_entry(&self, plugin_id: &str) {
        self.route_signals_by_plugin.write().remove(plugin_id);
    }

    /// 移除单条 HTTP 路由注册。
    fn remove_http_route_entry(&self, plugin_id: &str, path: &str, method: &str) {
        self.http_routes.write().remove(&RouteKey {
            path: path.to_string(),
            method: method.to_string(),
        });
        if let Some(keys) = self.http_routes_by_plugin.write().get_mut(plugin_id) {
            keys.retain(|k| k.path != path || k.method != method);
        }
    }

    // ── guarded 注册（M1）：注册 + 返回撤销 guard；语义与对应 register_* 完全一致 ──

    /// 注册工具并返回撤销 guard（revoke = 精确移除该工具注册）。
    pub fn register_tool_guarded(
        self: &Arc<Self>,
        plugin_id: &str,
        tool: ToolDescriptor,
    ) -> agentos_core::traits::RegistrationGuard {
        let name = tool.name.clone();
        self.register_tool(plugin_id, tool);
        let weak = Arc::downgrade(self);
        let pid = plugin_id.to_string();
        agentos_core::traits::RegistrationGuard::new(move || {
            if let Some(reg) = weak.upgrade() {
                reg.remove_tool_entry(&pid, &name);
            }
        })
    }

    /// 注册路由信号并返回撤销 guard（该维度按插件整体声明，revoke = 移除整个声明）。
    pub fn register_route_signals_guarded(
        self: &Arc<Self>,
        plugin_id: &str,
        signals: Vec<RouteType>,
    ) -> agentos_core::traits::RegistrationGuard {
        self.register_route_signals(plugin_id, signals);
        let weak = Arc::downgrade(self);
        let pid = plugin_id.to_string();
        agentos_core::traits::RegistrationGuard::new(move || {
            if let Some(reg) = weak.upgrade() {
                reg.remove_route_signals_entry(&pid);
            }
        })
    }

    /// 注册 HTTP 路由并返回 (描述符, 撤销 guard)。注册失败（冲突/越界）原样返回 Err。
    pub fn register_http_route_guarded(
        self: &Arc<Self>,
        plugin_id: &str,
        endpoint: HttpEndpoint,
    ) -> Result<(HttpRouteDescriptor, agentos_core::traits::RegistrationGuard), String> {
        let descriptor = self.register_http_route(plugin_id, endpoint)?;
        let (path, method) = (
            descriptor.endpoint.path.clone(),
            descriptor.endpoint.method.clone(),
        );
        let weak = Arc::downgrade(self);
        let pid = plugin_id.to_string();
        let guard = agentos_core::traits::RegistrationGuard::new(move || {
            if let Some(reg) = weak.upgrade() {
                reg.remove_http_route_entry(&pid, &path, &method);
            }
        });
        Ok((descriptor, guard))
    }
}

#[async_trait]
impl CapabilityRegistry for CapabilityRegistryImpl {
    fn register_tool(&self, plugin_id: &str, tool: ToolDescriptor) {
        let name = tool.name.clone();
        // 多实例表：同插件同工具重注册 = 原位替换（热重载/G2 复验不重复追加）；
        // 异插件同名 = 追加（同名同工具的多宿主形态，设计文档 §53）。
        {
            let mut instances = self.tool_instances.write();
            let entry = instances.entry(name.clone()).or_default();
            match entry.iter_mut().find(|t| t.plugin_id == plugin_id) {
                Some(slot) => *slot = tool.clone(),
                None => entry.push(tool.clone()),
            }
        }
        // 主实例裁决：宿主实例不夺非宿主实例的主（云原生插件保持缺省主位，
        // 宿主实例只在无主或缺省解析时经属地路由出场）。同级覆盖 = 既有
        // 重注册语义（后写者胜）。
        let is_host = self.hosts.read().contains_key(plugin_id);
        {
            let tools = self.tools.read();
            if let Some(existing) = tools.get(&name) {
                let existing_is_host = self.hosts.read().contains_key(&existing.plugin_id);
                if is_host && !existing_is_host {
                    drop(tools);
                    self.tools_by_plugin
                        .write()
                        .entry(plugin_id.to_string())
                        .or_default()
                        .push(name.clone());
                    info!(
                        "Tool registered (instance, primary yielded to native): plugin={} tool={}",
                        plugin_id, name
                    );
                    return;
                }
            }
        }
        self.tools.write().insert(name.clone(), tool);
        self.tools_by_plugin
            .write()
            .entry(plugin_id.to_string())
            .or_default()
            .push(name.clone());
        info!("Tool registered: plugin={} tool={}", plugin_id, name);
    }

    fn unregister_tools(&self, plugin_id: &str) {
        let mut by_plugin = self.tools_by_plugin.write();
        if let Some(names) = by_plugin.remove(plugin_id) {
            drop(by_plugin);
            let mut tools = self.tools.write();
            for name in &names {
                // 该工具主位若是本插件的，摘除后从多实例表递补（宿主实例
                // 兜底，避免主位悬空导致反查 miss）；无递补 = 顺其自然移除。
                let replacement = {
                    {
                        let mut instances = self.tool_instances.write();
                        if let Some(entry) = instances.get_mut(name) {
                            entry.retain(|t| t.plugin_id != plugin_id);
                            if entry.is_empty() {
                                instances.remove(name);
                            }
                        }
                        // 写锁在此 drop（elect_primary 同锁读，不可重入）。
                    }
                    self.elect_primary(name)
                };
                match replacement {
                    Some(td) => {
                        tools.insert(name.clone(), td);
                    }
                    None => {
                        tools.remove(name);
                    }
                }
            }
            drop(tools);
            self.hosts.write().remove(plugin_id);
            info!(
                "Tools unregistered: plugin={} count={}",
                plugin_id,
                names.len()
            );
        }
    }

    fn register_host(&self, plugin_id: &str, allowed_roots: Vec<String>) {
        self.hosts
            .write()
            .insert(plugin_id.to_string(), allowed_roots);
    }

    fn resolve_tool_instance(&self, name: &str, workspace: Option<&str>) -> Option<ToolDescriptor> {
        let instances = self.tool_instances.read().get(name).cloned()?;
        if instances.len() == 1 {
            return instances.into_iter().next();
        }
        if let Some(ws) = workspace {
            let hosts = self.hosts.read();
            for inst in &instances {
                if let Some(roots) = hosts.get(&inst.plugin_id) {
                    if roots.iter().any(|root| workspace_within(ws, root)) {
                        return Some(inst.clone());
                    }
                }
            }
        }
        // 缺省：非宿主实例优先（与主实例裁决同规）；全部为宿主实例时取首个。
        let hosts = self.hosts.read();
        instances
            .iter()
            .find(|t| !hosts.contains_key(&t.plugin_id))
            .or_else(|| instances.first())
            .cloned()
    }

    fn get_tool(&self, name: &str) -> Option<ToolDescriptor> {
        self.tools.read().get(name).cloned()
    }

    fn list_tools(&self) -> Vec<ToolDescriptor> {
        self.tools.read().values().cloned().collect()
    }

    fn list_tools_by_category(&self, category: &ToolCategory) -> Vec<ToolDescriptor> {
        self.tools
            .read()
            .values()
            .filter(|t| &t.category == category)
            .cloned()
            .collect()
    }

    fn register_route_signals(&self, plugin_id: &str, signals: Vec<RouteType>) {
        self.route_signals_by_plugin
            .write()
            .insert(plugin_id.to_string(), signals);
    }

    fn register_http_route(
        &self,
        plugin_id: &str,
        endpoint: HttpEndpoint,
    ) -> Result<HttpRouteDescriptor, String> {
        // 路由治理（ADR 附录 E.1.3）：注册期校验命名空间 + denylist。
        if let Err(reason) = validate_http_route_path(plugin_id, &endpoint.path) {
            info!(
                "HTTP route rejected: plugin={} path={} reason={}",
                plugin_id, endpoint.path, reason
            );
            return Err(reason);
        }

        let key = RouteKey {
            path: endpoint.path.clone(),
            method: endpoint.method.clone(),
        };
        let descriptor = HttpRouteDescriptor::new(plugin_id.to_string(), endpoint);

        let mut routes = self.http_routes.write();
        // 冲突检测：同 path+method fail-closed（不静默覆盖）。
        if routes.contains_key(&key) {
            let reason = format!(
                "http route conflict: {} {} already registered (plugin={})",
                key.method, key.path, plugin_id
            );
            info!("{}", reason);
            return Err(reason);
        }
        routes.insert(key.clone(), descriptor.clone());
        self.http_routes_by_plugin
            .write()
            .entry(plugin_id.to_string())
            .or_default()
            .push(key);
        info!(
            "HTTP route registered: plugin={} {} {}",
            plugin_id, descriptor.endpoint.method, descriptor.endpoint.path
        );
        Ok(descriptor)
    }

    fn list_http_routes(&self) -> Vec<HttpRouteDescriptor> {
        self.http_routes.read().values().cloned().collect()
    }

    fn find_http_route(&self, path: &str, method: &str) -> Option<HttpRouteDescriptor> {
        let routes = self.http_routes.read();
        // 1) 精确匹配（无 param 路由的快路径）。
        let key = RouteKey {
            path: path.to_string(),
            method: method.to_string(),
        };
        if let Some(d) = routes.get(&key) {
            return Some(d.clone());
        }
        // 2) 模板匹配：支持 manifest 里 {param}（单段）与 {param:path}（多段通配）。
        // 只在 method 匹配的候选里找；模板按"段数从长到短、通配优先级低"扫，
        // 第一个 match 的返回（注册期冲突检测保证同模板不重复，故无歧义）。
        routes
            .values()
            .find(|d| {
                d.endpoint.method.eq_ignore_ascii_case(method)
                    && path_matches_template(&d.endpoint.path, path)
            })
            .cloned()
    }

    fn clear_plugin(&self, plugin_id: &str) {
        self.unregister_tools(plugin_id);
        self.route_signals_by_plugin.write().remove(plugin_id);
        // 清除 HTTP 路由
        let mut http_by_plugin = self.http_routes_by_plugin.write();
        if let Some(keys) = http_by_plugin.remove(plugin_id) {
            let mut routes = self.http_routes.write();
            for k in &keys {
                routes.remove(k);
            }
        }
    }
}

/// 校验插件 HTTP 端点 path（ADR 附录 E.1.3 路由治理）。
///
/// 规则（注册期逐项校验，不符即拒绝）：
/// 1. **强制命名空间**：path 必须以 `/ext/{plugin_id}/` 为前缀（或恰好 `/ext/{plugin_id}`）；
/// 2. **denylist 段**：path 拆段后不得含内核保留段 `ws` / `health`；
/// 3. **denylist 子路径**：path 不得包含 `api/v1`（防 `/ext/{pid}/api/v1/...` 越界）。
fn validate_http_route_path(plugin_id: &str, path: &str) -> Result<(), String> {
    // 规则 1：强制 /ext/{plugin_id}/** 命名空间。
    let expected_ns = format!("/ext/{plugin_id}/");
    let exact_ns = format!("/ext/{plugin_id}");
    if path != exact_ns && !path.starts_with(&expected_ns) {
        return Err(format!(
            "http route path '{path}' must be under namespace '/ext/{plugin_id}/**'"
        ));
    }

    // 规则 2：denylist 段（ws / health）。
    for seg in path.split('/') {
        if KERNEL_RESERVED_PATH_SEGMENTS.contains(&seg) {
            return Err(format!(
                "http route path '{path}' contains kernel-reserved segment '{seg}'"
            ));
        }
    }

    // 规则 3：denylist 子路径 api/v1（覆盖 /api/v1/* 与 /ext/{pid}/api/v1/*）。
    if path.contains("api/v1") {
        return Err(format!(
            "http route path '{path}' contains kernel-reserved subpath 'api/v1'"
        ));
    }
    Ok(())
}

/// 判断 `incoming` 请求路径是否匹配已注册的 `template`（manifest path）。
///
/// 模板段约定（对齐 FastAPI/OpenAPI，插件 manifest 沿用）：
/// - `{name}` —— 匹配**单段**（该段不含 `/`）。
/// - `{name:path}` —— 匹配**剩余多段**（含 `/`，贪婪到末尾，最多一个且须在末尾）。
/// - 其他段 —— 字面精确匹配。
///
/// 例：模板 `/ext/p/models/{model_id}` 匹配 `/ext/p/models/gpt-4`；
/// `/ext/p/generic/{config_path:path}` 匹配 `/ext/p/generic/a/b/c`。
pub(crate) fn path_matches_template(template: &str, incoming: &str) -> bool {
    // 归一化：去尾部斜杠差异，空路径视作 "/"。
    let norm = |s: &str| -> String {
        let t = s.trim_end_matches('/');
        if t.is_empty() {
            "/".to_string()
        } else {
            t.to_string()
        }
    };
    let template = norm(template);
    let incoming = norm(incoming);
    if template == incoming {
        return true;
    }
    let t_segs: Vec<&str> = template.split('/').collect();
    let i_segs: Vec<&str> = incoming.split('/').collect();
    // 段数必须相等（多段通配 {x:path} 例外，见下）。
    let has_catchall = t_segs
        .iter()
        .any(|s| s.starts_with('{') && s.ends_with('}') && s.contains(":path"));
    if !has_catchall && t_segs.len() != i_segs.len() {
        return false;
    }
    if has_catchall && t_segs.len() > i_segs.len() {
        // 模板段比实际多（通配至少要 1 段）→ 不匹配。
        return false;
    }
    // 逐段比对；遇到通配段，剩余 incoming 全归它。
    let mut i = 0usize;
    for (ti, ts) in t_segs.iter().enumerate() {
        if ts.starts_with('{') && ts.ends_with('}') {
            if ts.contains(":path") {
                // 多段通配：吃掉 incoming 剩余全部段（至少 1 段，由上面段数检查保证）。
                // 末尾通配（约定 catch-all 必在末尾）。
                let _ = ti; // 仅用 incoming 剩余
                return i < i_segs.len();
            }
            // 单段 {param}：吃掉 incoming 当前一段（必须非空）。
            if i >= i_segs.len() || i_segs[i].is_empty() {
                return false;
            }
            i += 1;
        } else {
            // 字面段：精确匹配。
            if i >= i_segs.len() || i_segs[i] != *ts {
                return false;
            }
            i += 1;
        }
    }
    // 全部段消费完且无剩余（catch-all 已提前 return）。
    i == i_segs.len()
}

/// 服务依赖错误（2026-08-18 契约定型：插件↔插件唯一耦合轴）。
///
/// 消费者不点名插件 id，只声明所需能力角色/端点；映射由服务面注册表完成。
#[derive(Debug, Clone, thiserror::Error)]
pub enum ServiceDepError {
    /// 所需能力角色/端点无人提供。
    #[error(
        "service dependency unsatisfied: consumer='{consumer}' required='{service}' — {detail}"
    )]
    Unsatisfied {
        consumer: String,
        service: String,
        detail: String,
    },
    /// 服务依赖环（A 需 B 的服务、B 需 A 的服务）。
    #[error("service dependency cycle: {cycle:?}")]
    Cycle { cycle: Vec<String> },
}

/// 服务面：从 manifests 汇总"谁提供了哪些服务"——能力角色（namespace）与服务端点
/// （ns.method）→ 提供者映射。
///
/// 数据来源三路：`capabilities.services[]`（服务方法声明，D.6 槽位拆分，名字即
/// `ns.method`）、`provides.capabilities[]`（反向调用能力信封命名空间）、内核内置
/// 能力面（[`KERNEL_PROVIDED_SERVICES`]，CapabilityRouter 常驻）。`ns` 角色 = 该
/// namespace 下已有方法注册；`ns.method` 端点 = 具体方法已注册。`has_role`/
/// `has_method` 供 [`first_error_for`] 判定 `requires_services` 是否满足，不点名插件。
#[derive(Debug, Clone, Default)]
pub struct ServiceSurface {
    /// namespace → 已注册方法集合（角色即在表 = has_role 通过）。
    methods_by_ns: HashMap<String, HashSet<String>>,
    /// 端点（ns.method，无方法名的纯角色级记 ns）→ 提供者插件 id 列表（拓扑边/诊断用）。
    providers: HashMap<String, Vec<String>>,
}

/// 内核内置提供的能力角色（`api/src/capability_router.rs` 常驻分发，插件不声明也有）——
/// 服务面由「插件声明面 + 内核内置面」并集构成；否则 approval 等声明
/// `requires_services: ["pipeline-executor", "event-bus"]`（服务由内核注入，非插件
/// provides）会被误判「无人提供」→ 拒注册。端点级按 router 实际分支列方法；
/// `config-reader`/`logger` 走兜底分发，按规范方法名登记（角色可满足，端点精确性
/// 以 router 实测为准；若两端漂移由依赖不改契约者负责收敛）。
///
/// `db-read`/`chat`/`db-admin` 分发形态：db-read 走内置 match 臂
/// （`("db-read", m)` → DbReadCapabilityHandler）；chat/db-admin 由内核 boot 期
/// 把常驻 handler 注册进 CapabilityHandlerRegistry（router 先查它再落内置
/// match）。实现均在内核 crate、注册点在内核 main——提供方是内核而非插件，
/// 消费方可声明也可免声明（内建 ns 免声明税则）。
const KERNEL_PROVIDED_SERVICES: &[(&str, &[&str])] = &[
    (
        "pipeline-executor",
        &[
            "suspend",
            "resume",
            "suspend_pipeline",
            "resume_pipeline",
            "get_run_status",
            "wait_run_stop",
            "is_pipeline_viewed",
            "delete_pipeline",
        ],
    ),
    ("event-bus", &["emit"]),
    ("tool-executor", &["invoke"]),
    // pipeline-state.get：按管道 id 取多行、按键取列的点查（确需本管道以外数据的
    // 调用方用，替代全量 list 后过滤；ADR 2026-11-26-cross-pipeline-state-read-by-id）
    ("pipeline-state", &["list", "update", "get"]),
    // runs 快照列表（调试中心会话/执行记录数据源，与 GET /api/v1/pipelines/runs 同查询）
    ("pipeline-runs", &["list"]),
    ("config-reader", &["read"]),
    ("logger", &["log"]),
    (
        "execution-records",
        &["append", "count", "delete_by_session", "list"],
    ),
    ("frontend", &["emit"]),
    ("memory", &["create", "delete", "get", "list", "search"]),
    ("messages", &["list"]),
    ("metrics", &["record"]),
    ("pipeline-summaries", &["get", "list", "save", "update"]),
    ("registry", &["register_tool"]),
    ("tenant-context", &["get"]),
    ("traces", &["list"]),
    // 内核库读契约服务（C2 刀1）：方法集 = read_faces::DbReadCapabilityHandler
    // 的 call 分支（query/faces），与 NAMESPACE 常量对齐。
    ("db-read", &["query", "faces"]),
    // 消息注入桥（触发器/任务派发/channel 系消费）：唯一方法 arm 在
    // chat_send_handler::ChatSendHandler::handle（send_message）。
    ("chat", &["send_message"]),
    // SQL 能力层（boot-plugin 第一刀，HTTP 面在 db_admin 插件）：方法集 =
    // db-admin/src/capability.rs 的 handle 分支八臂。
    (
        "db-admin",
        &[
            "list_tables",
            "table_query",
            "table_insert",
            "table_get_row",
            "table_update_row",
            "table_delete_row",
            "execute",
            "clear_execution_data",
        ],
    ),
    // 用户管理策略面（boot-plugin 第二刀，HTTP 面在 user_admin 插件）：方法集 =
    // user-admin/src/capability.rs 的 handle 分支四臂（auth 执行门永留内核
    // auth.rs，不经 capability）。
    (
        "user-admin",
        &["list_users", "update_role", "update_tenant", "delete_user"],
    ),
    // 指标读面（boot-plugin 第三刀，HTTP 面在 metrics_admin 插件）：方法集 =
    // api/src/metrics/capability.rs 的 handle 分支三臂；写面 metrics.record
    // 是上方独立内置臂，不经此 handler。
    ("metrics-admin", &["query", "list", "prometheus"]),
    // LLM 工具面过滤服务（K10 执行时契约）：内置 match 单方法臂
    // capability_router.rs `("tool-surface", "schemas")`。
    ("tool-surface", &["schemas"]),
    // 基础设施共享存储读面（M2）：内置 match `("service-registry", m)`，method
    // 形如 `<域>.<op>`，方法集 = capability_router/service_registry.rs 的
    // (domain, op) 五臂；端点精确性以该分发实测为准（域扩充随实现同步）。
    (
        "service-registry",
        &[
            "messages.list",
            "traces.list",
            "traces.list_by_pipeline",
            "pipeline-runs.list",
            "pipeline-runs.list_by_pipeline",
        ],
    ),
    // 插件中间态内存寄存器（ADR 2026-08-27）：内置 match `("transient", m)` →
    // dispatch_transient 四方法臂。
    ("transient", &["set", "get", "list", "clear"]),
    // sidecar 兜底新建承载管道（ADR 2026-11-03-pim-trigger-anchor）：内置 match
    // `("session", "create")` → handle_session_create；消费方 mode_personal
    // requires_services 声明，真语料依赖闸据此守住本表项。
    ("session", &["create"]),
];

impl ServiceSurface {
    /// 从 "将注册" 的 manifest 集合构建服务面（boot 全量 / 热发现 enabled 子集）。
    pub fn from_manifests(manifests: &[PluginManifest]) -> Self {
        let mut surface = ServiceSurface::default();
        // 内核内置能力面（CapabilityRouter 常驻，插件的 requires_services 可能依赖它）。
        for &(ns, methods) in KERNEL_PROVIDED_SERVICES {
            for method in methods {
                surface.insert_method(ns, method);
            }
        }
        for m in manifests {
            for svc in &m.capabilities.services {
                register_service(&mut surface, m, &svc.name);
            }
            if let Some(provides) = &m.provides {
                for cap in &provides.capabilities {
                    // 契约键 = namespace（D1：服务→插件的映射按
                    // provides.capabilities[].namespace 做）；`tool_prefix` 是 wire 形态
                    // （McpBridge 路由用），不是契约命名空间——不得当契约键用。
                    for method in &cap.methods {
                        register_method(&mut surface, m, &cap.namespace, method);
                    }
                }
            }
        }
        surface
    }

    /// 仅登记方法集（内核内置面用，无提供者插件、不产生拓扑边）。
    fn insert_method(&mut self, ns: &str, method: &str) {
        self.methods_by_ns
            .entry(ns.to_string())
            .or_default()
            .insert(method.to_string());
    }

    /// ns 角色是否已注册（该 namespace 下至少一个方法被提供）。
    pub fn has_role(&self, ns: &str) -> bool {
        self.methods_by_ns
            .get(ns)
            .is_some_and(|methods| !methods.is_empty())
    }

    /// ns.method 端点是否已注册。
    pub fn has_method(&self, ns: &str, method: &str) -> bool {
        self.methods_by_ns
            .get(ns)
            .is_some_and(|methods| methods.contains(method))
    }

    /// 单插件 `requires_services` 首错（fail-closed）：条目无人提供即返回错误。
    pub fn first_error_for(&self, m: &PluginManifest) -> Option<ServiceDepError> {
        for item in &m.requires_services {
            if !self.entry_satisfied(item) {
                // 文案双形态保持存量契约：无点=角色级措辞，点分=端点级措辞
                let detail = if item.contains('.') {
                    format!("service endpoint '{item}' is not registered by any plugin")
                } else {
                    format!("capability role '{item}' has no registered method")
                };
                return Some(ServiceDepError::Unsatisfied {
                    consumer: m.id.clone(),
                    service: item.clone(),
                    detail,
                });
            }
        }
        None
    }

    /// requires_services 条目满足判定（点分命名空间三形态并容）。
    ///
    /// 存量形态 `ns.method`（首点拆，ns 单段）与点分 ns 新形态（ADR
    /// 2026-11-19-service-declaration-dotted-ns：提供方 provides 注册完整
    /// 点分 namespace，如 `grants.ledger`）并存，按序三试：
    /// ① 条目整体=已注册 namespace（角色满足）；
    /// ② 首点拆 `ns.method`（存量口径）；
    /// ③ 末点拆 `ns.method`（点分 ns 下点名方法）。
    fn entry_satisfied(&self, item: &str) -> bool {
        if self.has_role(item) {
            return true;
        }
        if let Some((ns, method)) = item.split_once('.') {
            if self.has_method(ns, method) {
                return true;
            }
        }
        if let Some((ns, method)) = item.rsplit_once('.') {
            if self.has_method(ns, method) {
                return true;
            }
        }
        false
    }

    /// `requires_services` 条目 → 提供者插件 id 列表（服务面拓扑边用）。
    ///
    /// 与 [`Self::entry_satisfied`] 同口径三形态并容：整体=endpoint 键直查、
    /// 首点拆、末点拆；直查皆空再按整体 namespace 角色收集（前缀匹配）。
    pub fn provider_ids(&self, item: &str) -> Vec<String> {
        let mut out: Vec<String> = Vec::new();
        fn push_distinct(out: &mut Vec<String>, provs: &[String]) {
            for p in provs {
                if !out.contains(p) {
                    out.push(p.clone());
                }
            }
        }
        if let Some(provs) = self.providers.get(item) {
            push_distinct(&mut out, provs);
        }
        if let Some((ns, m)) = item.split_once('.') {
            if let Some(provs) = self.providers.get(&format!("{ns}.{m}")) {
                push_distinct(&mut out, provs);
            }
        }
        if let Some((ns, m)) = item.rsplit_once('.') {
            if let Some(provs) = self.providers.get(&format!("{ns}.{m}")) {
                push_distinct(&mut out, provs);
            }
        }
        if out.is_empty() {
            let prefix = format!("{item}.");
            for (endpoint, provs) in &self.providers {
                if endpoint == item || endpoint.starts_with(&prefix) {
                    push_distinct(&mut out, provs);
                }
            }
        }
        out
    }

    /// 反向依赖查询（ADR 2026-09-14-config-ownership §2.4 卸载/禁用提醒的唯一数据源）：
    /// `provider_id` 提供的服务被哪些插件的 `requires_services` 依赖。
    /// 返回消费者插件 id（去重、不含自身、保持清单序）。
    pub fn dependents_of(&self, manifests: &[PluginManifest], provider_id: &str) -> Vec<String> {
        let mut out: Vec<String> = Vec::new();
        for m in manifests {
            if m.id == provider_id || m.requires_services.is_empty() {
                continue;
            }
            let depends = m
                .requires_services
                .iter()
                .any(|item| self.provider_ids(item).iter().any(|p| p == provider_id));
            if depends && !out.contains(&m.id) {
                out.push(m.id.clone());
            }
        }
        out
    }
}

/// `ns.method` → (`ns`, `Some(method)`)；`ns` → (`ns`, `None`)。
fn parse_item(item: &str) -> (&str, Option<&str>) {
    match item.split_once('.') {
        Some((ns, method)) if !ns.is_empty() && !method.is_empty() => (ns, Some(method)),
        _ => (item, None),
    }
}

/// 注册一条 `capabilities.services[].name`（形态 `ns.method`；无 `.` 按角色登记）。
fn register_service(surface: &mut ServiceSurface, m: &PluginManifest, name: &str) {
    let (ns, method) = parse_item(name);
    if let Some(method) = method {
        register_method(surface, m, ns, method);
    } else {
        surface.methods_by_ns.entry(ns.to_string()).or_default();
        surface
            .providers
            .entry(ns.to_string())
            .or_default()
            .push(m.id.clone());
    }
}

/// 注册单方法到服务面（提供者插件伴随登记，供拓扑边/诊断用）。
fn register_method(surface: &mut ServiceSurface, m: &PluginManifest, ns: &str, method: &str) {
    surface.insert_method(ns, method);
    surface
        .providers
        .entry(format!("{ns}.{method}"))
        .or_default()
        .push(m.id.clone());
}

/// 注册闸：解析全量 manifests 的 `requires_services` 引用完整性（fail-closed，服务唯一轴）。
///
/// 任意条目无人提供 → `Err`，启动期拒绝；服务→插件映射由服务面完成，消费者不点名
/// 插件 id。现状 0.2 存量插件全部 `requires_services: []`，本校验不破坏既有启动；
/// 它把"引用了不存在的插件/服务"从运行期谜题提前到启动期暴露。
pub fn resolve_requires_services(manifests: &[PluginManifest]) -> Result<(), ServiceDepError> {
    let surface = ServiceSurface::from_manifests(manifests);
    for m in manifests {
        if let Some(err) = surface.first_error_for(m) {
            return Err(err);
        }
    }
    Ok(())
}

/// 按 `requires_services`（服务边）对插件列表做静态拓扑排序（M2-static）。
///
/// 把 discover 的返回序（HashMap 任意序）变为**显式可证明**的依赖序：依赖者后加载
/// （排序后靠后）；tie-break 字典序（Kahn 按 manifest id 排序）。服务依赖环返回
/// [`ServiceDepError::Cycle`]（含环节点）——启动期 fail-fast，与 pipeline
/// `load_and_compile` 的"坏配置拒绝启动"语义一致。
///
/// `requires_services` 引用不存在提供者的条目不进图（[`resolve_requires_services`]
/// 负责 fail-closed 拒绝；此处只排相对顺序）。无依赖时退化为字典序。
pub fn sort_manifests_topologically(
    manifests: &[PluginManifest],
) -> Result<Vec<PluginManifest>, ServiceDepError> {
    let surface = ServiceSurface::from_manifests(manifests);
    let index: HashMap<&str, usize> = manifests
        .iter()
        .enumerate()
        .map(|(i, m)| (m.id.as_str(), i))
        .collect();
    // 邻接表：provider(pi) 必须先于 consumer(i) 加载。
    let mut graph: HashMap<usize, Vec<usize>> = HashMap::new();
    let mut in_degree = vec![0usize; manifests.len()];
    for (i, m) in manifests.iter().enumerate() {
        for item in &m.requires_services {
            for provider in surface.provider_ids(item) {
                if let Some(&pi) = index.get(provider.as_str()) {
                    graph.entry(pi).or_default().push(i);
                    in_degree[i] += 1;
                }
            }
        }
    }

    // Kahn's algorithm（tie-break：manifest id 字典序）。就绪集用 min-heap 承载
    // `(id, 输入序)`，堆顶恒为当前最小 id——输出序与逐轮字典序挑选一致；均摊
    // O((V+E)·log V)。等 id 时按输入序稳定弹出（id 全局唯一时无差异）。
    let mut ready: BinaryHeap<Reverse<(&str, usize)>> = (0..manifests.len())
        .filter(|&i| in_degree[i] == 0)
        .map(|i| Reverse((manifests[i].id.as_str(), i)))
        .collect();
    let mut remaining = in_degree.clone();
    let mut result: Vec<usize> = Vec::with_capacity(manifests.len());
    while let Some(Reverse((_, node))) = ready.pop() {
        result.push(node);
        if let Some(neighbors) = graph.get(&node) {
            for &nb in neighbors {
                remaining[nb] -= 1;
                if remaining[nb] == 0 {
                    ready.push(Reverse((manifests[nb].id.as_str(), nb)));
                }
            }
        }
    }
    if result.len() != manifests.len() {
        let cycle: Vec<String> = (0..manifests.len())
            .filter(|&i| !result.contains(&i))
            .map(|i| manifests[i].id.clone())
            .collect();
        return Err(ServiceDepError::Cycle { cycle });
    }
    Ok(result.into_iter().map(|i| manifests[i].clone()).collect())
}

/// 合法 JSON Schema 类型（输出/输入契约的第一层 type 收口）。
const JSON_SCHEMA_TYPES: &[&str] = &[
    "object", "array", "string", "number", "integer", "boolean", "null",
];

/// 注册闸：工具 `output_schema` 声明合法性（2026-08-18，与插件其它声明同一套
/// fail-closed 机制——不再是 tool_core 运行时才暴露的特殊小岛）。
///
/// 校验声明的**形状**（首层是否良构 JSON Schema 对象），不校验业务语义：
/// 顶层层 `type` 合法（或 type 数组全合法）；`properties` 为对象；`required`
/// 为字符串数组；`items` 为对象。畸形声明 → `Some(错误说明)`，注册期拒绝该工具。
///
/// 真实语料校准（2026-08-18 扫描）：84 工具仅 5 个声明 output_schema，且全部只
/// 用 type/properties/required——本校验覆盖其全部形态，不产生误报。
pub fn output_schema_error(decl: &serde_json::Value) -> Option<String> {
    let Some(obj) = decl.as_object() else {
        return Some("output_schema 必须是 JSON Schema 对象".to_string());
    };
    if let Some(t) = obj.get("type") {
        let types_ok = if let Some(s) = t.as_str() {
            JSON_SCHEMA_TYPES.contains(&s)
        } else if let Some(arr) = t.as_array() {
            !arr.is_empty()
                && arr.iter().all(|v| {
                    v.as_str()
                        .map(|s| JSON_SCHEMA_TYPES.contains(&s))
                        .unwrap_or(false)
                })
        } else {
            false
        };
        if !types_ok {
            return Some(format!("output_schema.type 非法: {t}"));
        }
    }
    if let Some(props) = obj.get("properties") {
        if !props.is_object() {
            return Some("output_schema.properties 必须是对象".to_string());
        }
    }
    if let Some(req) = obj.get("required") {
        if !req
            .as_array()
            .map(|a| a.iter().all(|v| v.is_string()))
            .unwrap_or(false)
        {
            return Some("output_schema.required 必须是字符串数组".to_string());
        }
    }
    if let Some(items) = obj.get("items") {
        if !items.is_object() {
            return Some("output_schema.items 必须是对象".to_string());
        }
    }
    None
}

/// 注册闸：`provides.capabilities` 公告的每个方法必须有**已声明**的承载面
/// （`{tool_prefix}.{method}`；tool_prefix 缺省 = namespace 的 '-'→'_'）。
///
/// 两轴均可回铺（对齐 [`agentos_core::traits::ManifestCapabilities`] 声明面）：
/// - **tools 轴**（`capabilities.tools[].name`）：进 LLM 面，声明即注册；
/// - **services 轴**（`capabilities.services[].name`，全点名）：不进 LLM 面，
///   经既有通道调用（provides 命名空间 / tool-executor 显式 plugin_id 等），
///   wire 协议不变（MCP tools/call，ADR D.3）。
///
/// 若方法公告了但两轴都未声明 → 消费者可见 `namespace.method` 却调不到 =
/// **"服务声明了但没注册"**（fail-closed）。G2 另外查"已声明 vs 实际暴露"，
/// 这里查"公告 vs 已声明"，两层合起来才保证公告的服务真能调。
///
/// 返回的未回铺方法条目由注册闸硬上报（drift + 工具面拒绝），不进服务面。
pub fn provides_methods_unbacked(m: &agentos_core::traits::PluginManifest) -> Vec<String> {
    let Some(provides) = &m.provides else {
        return Vec::new();
    };
    let mut declared: std::collections::HashSet<&str> = m
        .capabilities
        .tools
        .iter()
        .map(|t| t.name.as_str())
        .collect();
    declared.extend(m.capabilities.services.iter().map(|s| s.name.as_str()));
    let mut out = Vec::new();
    for cap in &provides.capabilities {
        let prefix = cap
            .tool_prefix
            .clone()
            .unwrap_or_else(|| cap.namespace.replace('-', "_"));
        for method in &cap.methods {
            let expected = format!("{prefix}.{method}");
            if !declared.contains(expected.as_str()) {
                out.push(expected);
            }
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use agentos_core::types::ToolSource;
    use serde_json::json;

    fn make_tool_descriptor(name: &str, plugin_id: &str, category: ToolCategory) -> ToolDescriptor {
        ToolDescriptor {
            name: name.to_string(),
            description: format!("Tool {name}"),
            plugin_id: plugin_id.to_string(),
            input_schema: json!({}),
            output_schema: None,
            category,
            source: ToolSource::Builtin,
            ui: None,
            render: None,
            isolation_capable: None,
        }
    }

    #[test]
    fn test_register_and_get_tool() {
        let registry = CapabilityRegistryImpl::new();
        let tool = make_tool_descriptor("search", "plugin_a", ToolCategory::Search);
        registry.register_tool("plugin_a", tool);

        let found = registry.get_tool("search");
        assert!(found.is_some());
        assert_eq!(found.unwrap().plugin_id, "plugin_a");
    }

    #[test]
    fn test_unregister_tools() {
        let registry = CapabilityRegistryImpl::new();
        registry.register_tool(
            "plugin_a",
            make_tool_descriptor("tool1", "plugin_a", ToolCategory::File),
        );
        registry.register_tool(
            "plugin_a",
            make_tool_descriptor("tool2", "plugin_a", ToolCategory::File),
        );

        assert_eq!(registry.list_tools().len(), 2);

        registry.unregister_tools("plugin_a");
        assert_eq!(registry.list_tools().len(), 0);
    }

    #[test]
    fn test_list_tools_by_category() {
        let registry = CapabilityRegistryImpl::new();
        registry.register_tool(
            "plugin_a",
            make_tool_descriptor("search", "plugin_a", ToolCategory::Search),
        );
        registry.register_tool(
            "plugin_b",
            make_tool_descriptor("file_read", "plugin_b", ToolCategory::File),
        );
        registry.register_tool(
            "plugin_c",
            make_tool_descriptor("web_fetch", "plugin_c", ToolCategory::Web),
        );

        let search_tools = registry.list_tools_by_category(&ToolCategory::Search);
        assert_eq!(search_tools.len(), 1);
        assert_eq!(search_tools[0].name, "search");
    }

    #[test]
    fn test_clear_plugin() {
        let registry = CapabilityRegistryImpl::new();
        registry.register_tool(
            "plugin_a",
            make_tool_descriptor("tool1", "plugin_a", ToolCategory::File),
        );
        registry.register_route_signals("plugin_a", vec![RouteType::End]);

        registry.clear_plugin("plugin_a");

        assert_eq!(registry.list_tools().len(), 0);
    }

    // ── 服务依赖（service-only axis，2026-08-18 契约定型）──────────

    /// 构造带 `capabilities.services`（提供的服务端点名列表）的 manifest。
    fn svc_manifest(id: &str, provides: &[&str]) -> PluginManifest {
        serde_json::from_value(json!({
            "id": id, "name": id, "version": "1.0.0",
            "plugin_type": "tool", "language": "rust",
            "host_type": "sidecar", "entry": "x",
            "capabilities": { "services":
                provides.iter().map(|n| json!({ "name": n })).collect::<Vec<_>>() }
        }))
        .expect("valid manifest")
    }

    #[test]
    fn test_service_dep_provider_loads_first() {
        // app 需要 audit.write；audit 插件提供它 → 提供者先加载、resolve 通过。
        let mut app = svc_manifest("app", &[]);
        app.requires_services = vec!["audit.write".into()];
        let audit = svc_manifest("audit", &["audit.write"]);
        let sorted = sort_manifests_topologically(&[app.clone(), audit.clone()]).unwrap();
        assert!(resolve_requires_services(&[app.clone(), audit.clone()]).is_ok());
        let app_pos = sorted.iter().position(|m| m.id == "app").unwrap();
        let audit_pos = sorted.iter().position(|m| m.id == "audit").unwrap();
        assert!(audit_pos < app_pos, "audit（提供者）必须先于 app 加载");
    }

    #[test]
    fn test_dependents_of_reverse_edge() {
        // 反向依赖查询（ADR §2.4 提醒数据源）：消费者 → 提供者反查，端点级与角色级各一条。
        let mut consumer = svc_manifest("consumer", &[]);
        consumer.requires_services = vec!["audit.write".into()];
        let mut role_consumer = svc_manifest("role_consumer", &[]);
        role_consumer.requires_services = vec!["audit".into()];
        let audit = svc_manifest("audit", &["audit.write"]);
        let surface = ServiceSurface::from_manifests(&[
            consumer.clone(),
            role_consumer.clone(),
            audit.clone(),
        ]);
        let deps = surface.dependents_of(&[consumer, role_consumer, audit], "audit");
        assert!(deps.contains(&"consumer".to_string()));
        assert!(deps.contains(&"role_consumer".to_string()));
        // 无消费者插件 → 空表
        let lone = svc_manifest("lone", &["lone.x"]);
        let surface2 = ServiceSurface::from_manifests(&[lone.clone()]);
        assert!(surface2.dependents_of(&[lone], "lone").is_empty());
    }

    #[test]
    fn test_service_dep_role_level() {
        // 角色级条目 `audit`：该 namespace 下任意方法已注册即满足（不必点名方法）。
        let mut app = svc_manifest("app", &[]);
        app.requires_services = vec!["audit".into()];
        let audit = svc_manifest("audit", &["audit.write"]);
        assert!(resolve_requires_services(&[app, audit]).is_ok());
    }

    /// 构造带 `provides.capabilities[]`（点分 namespace + 方法集）的 manifest
    /// （真实形态：grants plugin.json 的 provides 声明）。
    fn provides_manifest(id: &str, ns: &str, methods: &[&str]) -> PluginManifest {
        serde_json::from_value(json!({
            "id": id, "name": id, "version": "1.0.0",
            "plugin_type": "tool", "language": "rust",
            "host_type": "sidecar", "entry": "x",
            "capabilities": { "services": [] },
            "provides": { "capabilities": [ {
                "namespace": ns,
                "methods": methods.iter().map(|m| json!(m)).collect::<Vec<_>>()
            } ] }
        }))
        .expect("valid manifest")
    }

    #[test]
    fn test_service_dep_dotted_namespace_exact_entry() {
        // 点分命名空间精确条目（ADR 2026-11-19-service-declaration-dotted-ns 运行时
        // 同源口径）：提供方经 provides 注册 ns=`grants.ledger`（方法 request/revoke），
        // 消费者 requires_services 写 `grants.ledger`——last-dot 拆分会误判为
        // ns=`grants`+method=`ledger`，须按「item 整体=已注册 namespace」回退角色满足。
        let mut app = svc_manifest("oauth_broker", &[]);
        app.requires_services = vec!["grants.ledger".into(), "grants.ledger.request".into()];
        let grants = provides_manifest("grants", "grants.ledger", &["request", "revoke"]);
        assert!(resolve_requires_services(&[app.clone(), grants.clone()]).is_ok());
        // 拓扑边：点分精确条目的提供者经角色回退可查（provider_ids 不丢边）
        let surface = ServiceSurface::from_manifests(&[app, grants]);
        assert_eq!(
            surface.provider_ids("grants.ledger"),
            vec!["grants".to_string()]
        );
        // 真不存在的点分条目仍然 fail-closed
        let mut ghost = svc_manifest("ghost_consumer", &[]);
        ghost.requires_services = vec!["grants.ghost".into()];
        assert!(resolve_requires_services(&[ghost]).is_err());
    }

    #[test]
    fn test_service_dep_unsatisfied_fail_closed() {
        // 引用了无人提供的服务端点 → fail-closed 拒绝，错误带上消费者与服务条目。
        let mut app = svc_manifest("app", &[]);
        app.requires_services = vec!["ghost.read".into()];
        let err = resolve_requires_services(&[app]).unwrap_err();
        assert!(
            err.to_string().contains("consumer='app'") && err.to_string().contains("ghost.read"),
            "{err}"
        );
    }

    #[test]
    fn test_service_dep_no_requires_passes_lexicographic() {
        // 存量插件全空 requires_services：resolve 恒过，拓扑退化为 id 字典序。
        let a = svc_manifest("b_plugin", &["b.x"]);
        let b = svc_manifest("a_plugin", &[]);
        assert!(resolve_requires_services(&[a.clone(), b.clone()]).is_ok());
        let sorted = sort_manifests_topologically(&[a, b]).unwrap();
        let ids: Vec<&str> = sorted.iter().map(|m| m.id.as_str()).collect();
        assert_eq!(ids, vec!["a_plugin", "b_plugin"]);
    }

    #[test]
    fn test_service_dep_circular_detected() {
        // a 需 b.x、b 需 a.y → 服务依赖环，启动期 fail-fast。
        let mut a = svc_manifest("a", &["a.y"]);
        a.requires_services = vec!["b.x".into()];
        let mut br = svc_manifest("b", &["b.x"]);
        br.requires_services = vec!["a.y".into()];
        let result = sort_manifests_topologically(&[a, br]);
        assert!(result.is_err());
        match result {
            Err(ServiceDepError::Cycle { cycle }) => {
                assert!(cycle.contains(&"a".to_string()));
                assert!(cycle.contains(&"b".to_string()));
            }
            Err(e) => panic!("期望 Cycle，得 {e:?}"),
            Ok(_) => panic!("期望环检测失败"),
        }
    }

    #[test]
    fn test_topo_sort_output_order_chain_with_free_node() {
        // 链 + 独立节点，输入乱序插入：输出必须是"字典序 tie-break 的依赖序"
        // 全序列（不只是相对序）。就绪集每轮取最小 id：a_base 先于独立节点
        // d_free 弹出后解锁 b_mid，故 d_free 排到整条链之后。
        let mut c_final = svc_manifest("c_final", &[]);
        c_final.requires_services = vec!["b.mid".into()];
        let mut b_mid = svc_manifest("b_mid", &["b.mid"]);
        b_mid.requires_services = vec!["a.base".into()];
        let d_free = svc_manifest("d_free", &[]);
        let a_base = svc_manifest("a_base", &["a.base"]);

        let sorted = sort_manifests_topologically(&[c_final, b_mid, d_free, a_base]).unwrap();
        let ids: Vec<&str> = sorted.iter().map(|m| m.id.as_str()).collect();
        assert_eq!(ids, vec!["a_base", "b_mid", "c_final", "d_free"]);
    }

    #[test]
    fn test_topo_sort_output_order_diamond_tiebreak() {
        // 菱形：单提供者两消费者在同一轮解锁 → 按 id 字典序排；另一独立节点
        // 先于提供者弹出。锁序性质：任一依赖边提供者位置严格先于消费者。
        let w_root = svc_manifest("w_root", &["w.any"]);
        let mut x_c1 = svc_manifest("x_c1", &[]);
        x_c1.requires_services = vec!["w.any".into()];
        let mut y_c2 = svc_manifest("y_c2", &[]);
        y_c2.requires_services = vec!["w.any".into()];
        let v_early = svc_manifest("v_early", &[]);

        let sorted = sort_manifests_topologically(&[y_c2, v_early, x_c1, w_root]).unwrap();
        let ids: Vec<&str> = sorted.iter().map(|m| m.id.as_str()).collect();
        assert_eq!(ids, vec!["v_early", "w_root", "x_c1", "y_c2"]);

        // 性质断言：所有 (提供者→消费者) 边在输出中保持先后
        let pos = |id: &str| ids.iter().position(|&i| i == id).unwrap();
        assert!(pos("v_early") < pos("w_root"));
        assert!(pos("w_root") < pos("x_c1") && pos("w_root") < pos("y_c2"));
    }

    #[test]
    fn test_service_surface_role_vs_method() {
        let surface =
            ServiceSurface::from_manifests(&[svc_manifest("p", &["audit.write", "audit.read"])]);
        assert!(surface.has_role("audit"));
        assert!(surface.has_method("audit", "write"));
        assert!(
            !surface.has_method("audit", "delete"),
            "未声明的方法不算注册"
        );
        assert!(!surface.has_role("ghost"));
    }

    #[test]
    fn test_service_surface_kernel_provided_roles() {
        // 内核内置能力面：空 manifests 也能满足 pipeline-executor/event-bus 角色——
        // approval 等声明 requires_services 依赖内核注入能力时不得误判"无人提供"。
        let surface = ServiceSurface::from_manifests(&[]);
        assert!(surface.has_role("pipeline-executor"));
        assert!(surface.has_role("event-bus"));
        assert!(surface.has_method("pipeline-executor", "suspend"));
        assert!(surface.has_method("event-bus", "emit"));
        assert!(!surface.has_role("ghost-core"));
    }

    #[test]
    fn test_service_surface_kernel_provided_db_read_chat_db_admin() {
        // 漂移修补守卫（资源注册收敛 T5.1）：db-read（router 内置臂）、
        // chat/db-admin（内核 boot 期注册进 CapabilityHandlerRegistry 的常驻
        // handler）必须在内核内置面——缺位时消费方声明 requires_services 即被
        // G2 依赖闸误拒，被迫不声明裸奔。方法集与路由分支逐一对齐：
        // read_faces::DbReadCapabilityHandler::call（query/faces）、
        // chat_send_handler::ChatSendHandler::handle（send_message）、
        // db-admin/src/capability.rs::handle（八臂）。
        let surface = ServiceSurface::from_manifests(&[]);
        assert!(surface.has_role("db-read"));
        assert!(surface.has_method("db-read", "query"));
        assert!(surface.has_method("db-read", "faces"));
        assert!(
            !surface.has_method("db-read", "write"),
            "db-read 是只读契约：未登记的方法不算注册"
        );
        assert!(surface.has_role("chat"));
        assert!(surface.has_method("chat", "send_message"));
        assert!(!surface.has_method("chat", "bogus_method"));
        assert!(surface.has_role("db-admin"));
        for method in [
            "list_tables",
            "table_query",
            "table_insert",
            "table_get_row",
            "table_update_row",
            "table_delete_row",
            "execute",
            "clear_execution_data",
        ] {
            assert!(surface.has_method("db-admin", method));
        }
    }

    #[test]
    fn test_service_surface_kernel_provided_leftover_arms() {
        // 漂移修补守卫（资源注册收敛 T5.3 收口上刀遗留）：user-admin/metrics-admin
        // （内核 boot 期注册进 CapabilityHandlerRegistry 的常驻 handler）与
        // tool-surface/service-registry/transient（CapabilityRouter 内置 match 臂）
        // 必须在内核内置面——缺位时消费方要么被 G2 误拒、要么被迫裸奔不声明。
        // 方法集与路由实现逐一对齐：user-admin/capability.rs 四臂、
        // metrics/capability.rs 三臂、router `("tool-surface", "schemas")` 单臂、
        // capability_router/service_registry.rs (domain, op) 五臂、
        // dispatch_transient 四臂。
        let surface = ServiceSurface::from_manifests(&[]);
        assert!(surface.has_role("user-admin"));
        for method in ["list_users", "update_role", "update_tenant", "delete_user"] {
            assert!(surface.has_method("user-admin", method));
        }
        assert!(surface.has_role("metrics-admin"));
        for method in ["query", "list", "prometheus"] {
            assert!(surface.has_method("metrics-admin", method));
        }
        assert!(surface.has_method("tool-surface", "schemas"));
        assert!(!surface.has_method("tool-surface", "write"));
        assert!(surface.has_role("service-registry"));
        for method in [
            "messages.list",
            "traces.list",
            "traces.list_by_pipeline",
            "pipeline-runs.list",
            "pipeline-runs.list_by_pipeline",
        ] {
            assert!(surface.has_method("service-registry", method));
        }
        assert!(surface.has_role("transient"));
        for method in ["set", "get", "list", "clear"] {
            assert!(surface.has_method("transient", method));
        }
    }

    #[test]
    fn test_service_surface_provides_uses_contract_namespace() {
        // provides.namespace 带连字符（human-interaction）：契约键 = 命名空间本身，
        // 不是 wire 形态 tool_prefix（interaction）——消费者按 ns 角色解析须命中。
        let m: PluginManifest = serde_json::from_value(json!({
            "id": "human", "name": "human", "version": "1.0.0",
            "plugin_type": "tool", "language": "python", "host_type": "sidecar",
            "entry": "python server.py", "capabilities": {},
            "provides": { "capabilities": [{
                "namespace": "human-interaction",
                "methods": ["create_choice", "wait_for_choice"]
            }]}
        }))
        .unwrap();
        let surface = ServiceSurface::from_manifests(&[m]);
        assert!(surface.has_role("human-interaction"));
        assert!(surface.has_method("human-interaction", "create_choice"));
        assert!(
            !surface.has_role("human_interaction"),
            "wire 前缀不是契约键"
        );
    }

    // ── HTTP param-route 模板匹配测试（4c 解锁）──

    #[test]
    fn test_path_matches_template_static() {
        assert!(path_matches_template("/ext/p/foo", "/ext/p/foo"));
        assert!(!path_matches_template("/ext/p/foo", "/ext/p/bar"));
    }

    #[test]
    fn test_path_matches_template_single_param() {
        // {model_id} 单段
        assert!(path_matches_template(
            "/ext/p/models/{model_id}",
            "/ext/p/models/gpt-4"
        ));
        assert!(path_matches_template(
            "/ext/p/models/{model_id}",
            "/ext/p/models/claude-3"
        ));
        // 单段不跨 /
        assert!(!path_matches_template(
            "/ext/p/models/{model_id}",
            "/ext/p/models/a/b"
        ));
        // 段数不符
        assert!(!path_matches_template(
            "/ext/p/models/{model_id}",
            "/ext/p/models"
        ));
    }

    #[test]
    fn test_path_matches_template_catchall_param() {
        // {config_path:path} 多段通配
        assert!(path_matches_template(
            "/ext/p/generic/{config_path:path}",
            "/ext/p/generic/a"
        ));
        assert!(path_matches_template(
            "/ext/p/generic/{config_path:path}",
            "/ext/p/generic/models/llm"
        ));
        assert!(path_matches_template(
            "/ext/p/generic/{config_path:path}",
            "/ext/p/generic/a/b/c/d"
        ));
        // 通配至少要 1 段
        assert!(!path_matches_template(
            "/ext/p/generic/{config_path:path}",
            "/ext/p/generic"
        ));
    }

    #[test]
    fn test_find_http_route_template_matching() {
        let registry = CapabilityRegistryImpl::new();
        // 注册一个静态 + 一个单段 param + 一个多段通配
        let mk = |path: &str, method: &str| HttpEndpoint {
            route_id: format!("r_{path}"),
            method: method.to_string(),
            path: path.to_string(),
            auth: Some("none".to_string()),
            handler_capability: "http.handle".to_string(),
            timeout_ms: None,
            max_concurrency: None,
            description: None,
        };
        registry
            .register_http_route("p", mk("/ext/p/llm", "GET"))
            .unwrap();
        registry
            .register_http_route("p", mk("/ext/p/models/{model_id}", "PUT"))
            .unwrap();
        registry
            .register_http_route("p", mk("/ext/p/generic/{config_path:path}", "GET"))
            .unwrap();

        // 精确匹配（快路径）
        assert!(registry.find_http_route("/ext/p/llm", "GET").is_some());
        // 单段 param 匹配
        let r = registry
            .find_http_route("/ext/p/models/gpt-4", "PUT")
            .unwrap();
        assert_eq!(r.endpoint.path, "/ext/p/models/{model_id}");
        // method 不符不匹配
        assert!(registry
            .find_http_route("/ext/p/models/gpt-4", "GET")
            .is_none());
        // 多段通配匹配
        let r2 = registry
            .find_http_route("/ext/p/generic/a/b/c", "GET")
            .unwrap();
        assert_eq!(r2.endpoint.path, "/ext/p/generic/{config_path:path}");
        // 完全不匹配
        assert!(registry
            .find_http_route("/ext/p/nonexistent", "GET")
            .is_none());
    }

    // ── HTTP 路由注册治理（ADR 附录 E.1.3）──

    fn mk_ep(path: &str, method: &str) -> HttpEndpoint {
        HttpEndpoint {
            route_id: format!("r_{path}"),
            method: method.to_string(),
            path: path.to_string(),
            auth: Some("none".to_string()),
            handler_capability: "http.handle".to_string(),
            timeout_ms: None,
            max_concurrency: None,
            description: None,
        }
    }

    #[test]
    fn test_register_http_route_rejects_path_outside_namespace() {
        // 规则 1：path 必须以 /ext/{plugin_id}/ 为前缀。
        let registry = CapabilityRegistryImpl::new();
        assert!(registry
            .register_http_route("p1", mk_ep("/other/foo", "GET"))
            .is_err());
        assert!(registry
            .register_http_route("p1", mk_ep("/ext/p2/foo", "GET"))
            .is_err());
        // 恰好 /ext/{plugin_id}（无尾斜杠）合法
        assert!(registry
            .register_http_route("p1", mk_ep("/ext/p1", "GET"))
            .is_ok());
    }

    #[test]
    fn test_register_http_route_rejects_reserved_segments() {
        // 规则 2：denylist 段 ws / health。
        let registry = CapabilityRegistryImpl::new();
        assert!(registry
            .register_http_route("p1", mk_ep("/ext/p1/ws/chat", "GET"))
            .is_err());
        assert!(registry
            .register_http_route("p1", mk_ep("/ext/p1/health", "GET"))
            .is_err());
    }

    #[test]
    fn test_register_http_route_rejects_api_v1_subpath() {
        // 规则 3：denylist 子路径 api/v1。
        let registry = CapabilityRegistryImpl::new();
        assert!(registry
            .register_http_route("p1", mk_ep("/ext/p1/api/v1/models", "GET"))
            .is_err());
        assert!(registry
            .register_http_route("p1", mk_ep("/api/v1/models", "GET"))
            .is_err());
    }

    #[test]
    fn test_register_http_route_conflict_fails_closed() {
        // 同 path+method 冲突 → 第二次注册失败（不静默覆盖）。
        let registry = CapabilityRegistryImpl::new();
        registry
            .register_http_route("p1", mk_ep("/ext/p1/foo", "GET"))
            .unwrap();
        let err = registry.register_http_route("p1", mk_ep("/ext/p1/foo", "GET"));
        assert!(err.is_err());
        let msg = err.unwrap_err();
        assert!(msg.contains("conflict"), "got: {msg}");
        // 不同 method 不冲突
        assert!(registry
            .register_http_route("p1", mk_ep("/ext/p1/foo", "POST"))
            .is_ok());
    }

    #[test]
    fn test_find_http_route_method_case_insensitive() {
        let registry = CapabilityRegistryImpl::new();
        registry
            .register_http_route("p1", mk_ep("/ext/p1/llm", "GET"))
            .unwrap();
        assert!(registry.find_http_route("/ext/p1/llm", "get").is_some());
        assert!(registry.find_http_route("/ext/p1/llm", "GeT").is_some());
    }

    #[test]
    fn test_clear_plugin_removes_http_routes() {
        let registry = CapabilityRegistryImpl::new();
        registry
            .register_http_route("p1", mk_ep("/ext/p1/llm", "GET"))
            .unwrap();

        registry.clear_plugin("p1");

        assert!(registry.find_http_route("/ext/p1/llm", "GET").is_none());
    }

    // ── M1：PluginScope + RegistrationGuard（P2 验收：disable 后零残留）──

    fn make_http_endpoint(plugin_id: &str, suffix: &str) -> HttpEndpoint {
        HttpEndpoint {
            route_id: format!("{plugin_id}-{suffix}"),
            method: "GET".to_string(),
            path: format!("/ext/{plugin_id}/{suffix}"),
            auth: Some("none".to_string()),
            handler_capability: "http.handle".to_string(),
            timeout_ms: None,
            max_concurrency: None,
            description: None,
        }
    }

    /// guarded 注册 → scope revoke → 各维度零残留。
    /// （resources 维度已删除；route_signals 查询面已删除——本测试覆盖
    /// tool 与 http_route 两个仍有查询面的维度。）
    #[test]
    fn m1_scope_revoke_leaves_no_residue_in_all_dimensions() {
        let registry = Arc::new(CapabilityRegistryImpl::new());
        let scopes = PluginScopeRegistry::new();
        let pid = "m1_plugin";

        let scope = scopes.scope_of(pid);
        scope.track(
            registry
                .register_tool_guarded(pid, make_tool_descriptor("t1", pid, ToolCategory::System)),
        );
        scope.track(registry.register_route_signals_guarded(pid, vec![RouteType::NextTool]));
        scope.track(
            registry
                .register_http_route_guarded(pid, make_http_endpoint(pid, "cb"))
                .expect("route should register")
                .1,
        );

        // 注册后各维度均可见。
        assert!(registry.get_tool("t1").is_some());
        assert!(registry
            .find_http_route("/ext/m1_plugin/cb", "GET")
            .is_some());

        // disable 语义：scope revoke → 全部收回。
        scopes.revoke(pid);
        assert!(
            registry.get_tool("t1").is_none(),
            "tool residue after revoke"
        );
        assert!(
            registry
                .find_http_route("/ext/m1_plugin/cb", "GET")
                .is_none(),
            "http route residue after revoke"
        );
        assert!(
            scopes.is_empty(),
            "scope table should drop the revoked entry"
        );
    }

    /// 单 guard drop 只移除单条注册；其他插件的注册不受影响。
    #[test]
    fn m1_single_guard_drop_removes_only_that_registration() {
        let registry = Arc::new(CapabilityRegistryImpl::new());
        let guard = registry.register_tool_guarded(
            "p1",
            make_tool_descriptor("only_this", "p1", ToolCategory::System),
        );
        registry.register_tool(
            "p2",
            make_tool_descriptor("keep", "p2", ToolCategory::System),
        );

        drop(guard);
        assert!(registry.get_tool("only_this").is_none());
        assert!(
            registry.get_tool("keep").is_some(),
            "other plugin's tool must survive"
        );
    }

    /// disarm 放弃撤销：注册保留。
    #[test]
    fn m1_disarm_keeps_registration() {
        let registry = Arc::new(CapabilityRegistryImpl::new());
        let guard = registry.register_tool_guarded(
            "p1",
            make_tool_descriptor("stay", "p1", ToolCategory::System),
        );
        guard.disarm();
        assert!(registry.get_tool("stay").is_some());
    }

    /// PluginScope drop（不显式 revoke）同样收回——RAII 保证。
    #[test]
    fn m1_scope_drop_revokes_like_revoke() {
        let registry = Arc::new(CapabilityRegistryImpl::new());
        let scope = PluginScope::new("dropped_plugin");
        scope.track(registry.register_tool_guarded(
            "dropped_plugin",
            make_tool_descriptor("t", "dropped_plugin", ToolCategory::System),
        ));
        drop(scope);
        assert!(registry.get_tool("t").is_none());
    }

    /// registry 先行 drop 时 guard revoke 静默 no-op（弱引用语义，不 panic）。
    #[test]
    fn m1_guard_revoke_after_registry_drop_is_noop() {
        let registry = Arc::new(CapabilityRegistryImpl::new());
        let scopes = PluginScopeRegistry::new();
        scopes.scope_of("p").track(
            registry
                .register_tool_guarded("p", make_tool_descriptor("t", "p", ToolCategory::System)),
        );
        drop(registry);
        scopes.revoke("p"); // 不应 panic
    }

    // ── M2-static：sort_manifests_topologically（服务边） + 注册闸 resolve ──

    fn make_manifest_for_sort(id: &str) -> agentos_core::traits::PluginManifest {
        use agentos_core::traits::{HostType, PluginManifest, PluginType};
        PluginManifest {
            force_include_tools: Vec::new(),
            state: None,
            id: id.to_string(),
            name: format!("P {id}"),
            description: None,
            version: "1.0.0".to_string(),
            plugin_type: PluginType::System,
            language: "python".to_string(),
            host_type: HostType::Sidecar,
            host_group: None,
            entry: "server.py".to_string(),
            capabilities: Default::default(),
            requires_services: vec![],
            permissions: Default::default(),
            priority: 100,
            mcp: None,
            lifecycle: None,
            native: None,
            requires_content: None,
            invoke_entry: None,
            config_files: vec![],
            http_endpoints: vec![],
            ui_schema: None,
            contributes: None,
            restricted_capabilities: Vec::new(),
            enabled: None,
            activation: None,
            provides: None,
            visibility: Default::default(),
            persistent_fields: vec![],
            export_fields: vec![],
            aux_venvs: Vec::new(),
        }
    }

    /// 构造排序用 manifest：`requires` = 需要的能力角色/端点（ns 或 ns.method），
    /// `provides` = 自身提供的服务端点（capabilities.services[].name，形态 ns.method）。
    fn svc_sort_manifest(
        id: &str,
        requires: &[&str],
        provides: &[&str],
    ) -> agentos_core::traits::PluginManifest {
        let mut m = make_manifest_for_sort(id);
        m.requires_services = requires.iter().map(|s| s.to_string()).collect();
        m.capabilities.services = provides
            .iter()
            .map(|n| serde_json::from_value(json!({ "name": n })).unwrap())
            .collect();
        m
    }

    #[test]
    fn m2_sort_puts_service_providers_before_consumers() {
        // 乱序输入：消费者在前 → 应被排为拓扑序（提供者 → 消费者）。
        let manifests = vec![
            svc_sort_manifest("z_depender", &["z_svc.read"], &[]),
            svc_sort_manifest("z_base", &[], &["z_svc.read"]),
        ];
        let sorted = sort_manifests_topologically(&manifests).unwrap();
        let ids: Vec<&str> = sorted.iter().map(|m| m.id.as_str()).collect();
        assert_eq!(ids, vec!["z_base", "z_depender"]);
    }

    #[test]
    fn m2_sort_transitive_service_chain() {
        let manifests = vec![
            svc_sort_manifest("c", &["b.x"], &[]),
            svc_sort_manifest("a", &[], &["a.x"]),
            svc_sort_manifest("b", &["a.x"], &["b.x"]),
        ];
        let sorted = sort_manifests_topologically(&manifests).unwrap();
        let ids: Vec<&str> = sorted.iter().map(|m| m.id.as_str()).collect();
        assert_eq!(ids, vec!["a", "b", "c"]);
    }

    #[test]
    fn m2_sort_detects_service_cycle() {
        let manifests = vec![
            svc_sort_manifest("x", &["y.m"], &["x.m"]),
            svc_sort_manifest("y", &["x.m"], &["y.m"]),
        ];
        let err = sort_manifests_topologically(&manifests).unwrap_err();
        assert!(matches!(err, ServiceDepError::Cycle { .. }));
    }

    // ── resolve_requires_services（注册闸：服务引用完整性，fail-closed） ──────────

    #[test]
    fn validate_reqs_satisfied_is_ok() {
        let manifests = vec![
            svc_sort_manifest("base", &[], &["base.x"]),
            svc_sort_manifest("app", &["base.x"], &[]),
        ];
        assert!(resolve_requires_services(&manifests).is_ok());
    }

    #[test]
    fn validate_reqs_unsatisfied_rejected() {
        let manifests = vec![svc_sort_manifest("app", &["ghost.read"], &[])];
        let err = resolve_requires_services(&manifests).unwrap_err();
        match err {
            ServiceDepError::Unsatisfied {
                consumer, service, ..
            } => {
                assert_eq!(consumer, "app");
                assert_eq!(service, "ghost.read");
            }
            other => panic!("expected Unsatisfied, got {other:?}"),
        }
    }

    // ── output_schema 声明合法性（注册闸，与插件其它声明同一套 fail-closed） ──

    #[test]
    fn output_schema_wellformed_declarations_pass() {
        // 真实语料校准：5/84 工具的 output_schema 全部只用 type/properties/required
        assert!(output_schema_error(&json!({
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "required": ["a"],
        }))
        .is_none());
        assert!(output_schema_error(&json!({"type": ["object", "string"]})).is_none());
        assert!(output_schema_error(&json!({
            "type": "array", "items": {"type": "object", "properties": {}}
        }))
        .is_none());
        assert!(
            output_schema_error(&json!({})).is_none(),
            "空对象可解析（无 type 也允许）"
        );
    }

    #[test]
    fn output_schema_malformed_is_rejected() {
        assert!(
            output_schema_error(&json!("just-a-string")).is_some(),
            "顶层非对象必须报"
        );
        assert!(
            output_schema_error(&json!({"type": "hat"})).is_some(),
            "非法 type 必须报"
        );
        assert!(
            output_schema_error(&json!({"type": ["object", "hat"]})).is_some(),
            "type 数组含非法项"
        );
        assert!(
            output_schema_error(&json!({"type": 42})).is_some(),
            "type 非字符串/数组"
        );
        assert!(
            output_schema_error(&json!({"properties": "oops"})).is_some(),
            "properties 非对象"
        );
        assert!(
            output_schema_error(&json!({"required": ["a", 1]})).is_some(),
            "required 非纯字符串数组"
        );
        assert!(
            output_schema_error(&json!({"items": "oops"})).is_some(),
            "items 非对象"
        );
    }

    // ── provides 服务注册检查（公告的方法必须有已声明承载面：tools/services 两轴）──

    #[test]
    fn provides_methods_unbacked_detects_dead_advertisement() {
        // human_interaction_tool 历史真例：公告 create_conversation 但无对应工具
        let v = json!({
            "id": "svc", "name": "S", "version": "1.0.0",
            "plugin_type": "system", "language": "python",
            "host_type": "sidecar", "entry": "x",
            "capabilities": { "tools": [ {"name": "interaction.create_choice", "description": "d"} ] },
            "provides": { "capabilities": [ {
                "namespace": "human-interaction", "tool_prefix": "interaction",
                "methods": ["create_choice", "create_conversation"]
            } ] }
        });
        let m: agentos_core::traits::PluginManifest = serde_json::from_value(v).unwrap();
        assert_eq!(
            provides_methods_unbacked(&m),
            vec!["interaction.create_conversation".to_string()],
            "公告但无已声明工具 = 服务未注册，必须抓出"
        );
    }

    #[test]
    fn provides_methods_all_backed_is_clean() {
        let v = json!({
            "id": "svc", "name": "S", "version": "1.0.0",
            "plugin_type": "system", "language": "python",
            "host_type": "sidecar", "entry": "x",
            "capabilities": { "tools": [ {"name": "ns.foo", "description": "d"} ] },
            "provides": { "capabilities": [ { "namespace": "ns", "methods": ["foo"] } ] }
        });
        let m: agentos_core::traits::PluginManifest = serde_json::from_value(v).unwrap();
        assert!(provides_methods_unbacked(&m).is_empty());
    }

    #[test]
    fn provides_methods_backed_by_services_axis_is_clean() {
        // services 轴回铺（human 插件现行形态）：interaction.* 声明在
        // capabilities.services（全点名），provides 以 tool_prefix+method 公告
        // ——公告与声明对得上即 clean，不再误报"未注册"。
        let v = json!({
            "id": "svc", "name": "S", "version": "1.0.0",
            "plugin_type": "tool", "language": "python",
            "host_type": "sidecar", "entry": "x",
            "capabilities": {
                "tools": [ {"name": "human_interaction", "description": "d"} ],
                "services": [
                    {"name": "interaction.send_notification", "description": "d"},
                    {"name": "interaction.create_choice", "description": "d"}
                ]
            },
            "provides": { "capabilities": [ {
                "namespace": "human-interaction", "tool_prefix": "interaction",
                "methods": ["send_notification", "create_choice", "respond"]
            } ] }
        });
        let m: agentos_core::traits::PluginManifest = serde_json::from_value(v).unwrap();
        assert_eq!(
            provides_methods_unbacked(&m),
            vec!["interaction.respond".to_string()],
            "services 轴已回铺的方法 clean；两轴都未声明的仍要抓出"
        );
    }

    // ── PluginScope / PluginScopeRegistry 诊断面（len/is_empty/plugin_id）──

    /// scope 的 plugin_id 归属 + 登记计数：track 后 len/is_empty 如实反映，
    /// revoke_all 逐条撤销（len 归零）。
    #[test]
    fn plugin_scope_reports_id_and_tracks_guards() {
        let counter = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let scope = PluginScope::new("scoped_plugin");
        assert_eq!(scope.plugin_id(), "scoped_plugin");
        assert!(scope.is_empty(), "未登记时为空");

        let c1 = counter.clone();
        scope.track(agentos_core::traits::RegistrationGuard::new(move || {
            c1.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }));
        assert_eq!(scope.len(), 1);
        assert!(!scope.is_empty());

        let c2 = counter.clone();
        scope.track(agentos_core::traits::RegistrationGuard::new(move || {
            c2.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }));
        assert_eq!(scope.len(), 2);

        scope.revoke_all();
        assert!(scope.is_empty(), "revoke_all 后清空");
        assert_eq!(
            counter.load(std::sync::atomic::Ordering::SeqCst),
            2,
            "两条登记各撤销一次"
        );
    }

    /// scope registry：scope_of 同一 plugin_id 返回同一实例；revoke 后 len 归零；
    /// 对不存在的 id revoke 是幂等 no-op。
    #[test]
    fn scope_registry_len_revoke_and_idempotent() {
        let reg = PluginScopeRegistry::new();
        assert!(reg.is_empty());
        assert_eq!(reg.len(), 0);

        let a = reg.scope_of("p_a");
        let a_again = reg.scope_of("p_a");
        assert!(Arc::ptr_eq(&a, &a_again), "同 id 应复用同一 scope");

        let revoked = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let r = revoked.clone();
        a.track(agentos_core::traits::RegistrationGuard::new(move || {
            r.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }));
        reg.scope_of("p_b");
        assert_eq!(reg.len(), 2);

        reg.revoke("p_a");
        assert_eq!(reg.len(), 1, "revoke 移除该 scope");
        assert_eq!(
            revoked.load(std::sync::atomic::Ordering::SeqCst),
            1,
            "revoke 触发 scope 收回"
        );

        reg.revoke("never_existed"); // 幂等 no-op
        assert_eq!(reg.len(), 1);
    }

    /// PluginScopeRegistry 单参构造（Default 走 new）。
    #[test]
    fn scope_registry_default_is_empty() {
        let reg = PluginScopeRegistry::default();
        assert!(reg.is_empty());
    }

    /// CapabilityRegistryImpl 的 Default 走 new（空表）。
    #[test]
    fn capability_registry_default_is_empty() {
        let reg = CapabilityRegistryImpl::default();
        assert!(reg.list_tools().is_empty());
        assert!(reg.list_http_routes().is_empty());
    }

    // ── path_matches_template：空路径归一为 "/" 与空参数段 ──

    /// 空路径 / 纯斜杠路径归一为根 "/"；根模板匹配根请求。
    #[test]
    fn path_matches_template_normalizes_empty_to_root() {
        assert!(path_matches_template("", ""));
        assert!(path_matches_template("/", ""));
        assert!(path_matches_template("", "/"));
        assert!(path_matches_template("///", ""));
        assert!(!path_matches_template("/", "/x"), "根模板不匹配非根请求");
    }

    /// 单段参数不得匹配空段（`/a//b` 的中间空段）。
    #[test]
    fn path_matches_template_rejects_empty_param_segment() {
        assert!(
            !path_matches_template("/a/{id}/b", "/a//b"),
            "空段不得吃掉单段参数"
        );
        assert!(
            path_matches_template("/a/{id}/b", "/a/7/b"),
            "对照：非空段匹配"
        );
    }

    /// 多段通配的段数下界：模板段比请求多 → 不匹配（通配至少吃 1 段）。
    #[test]
    fn path_matches_template_catchall_requires_at_least_one_segment() {
        assert!(!path_matches_template("/a/{p:path}", "/a"));
        assert!(path_matches_template("/a/{p:path}", "/a/x"));
        assert!(path_matches_template("/a/{p:path}", "/a/x/y/z"));
    }

    // ── first_error_for 的角色级分支 + provider_ids 角色聚合 ──

    /// 角色级 requires_services（无点）：该 ns 下无任何已注册方法 → Unsatisfied，
    /// detail 指明角色无注册方法。有注册则通过。
    #[test]
    fn first_error_for_role_level_requires_registration() {
        let provider: agentos_core::traits::PluginManifest = serde_json::from_value(json!({
            "id": "provider", "name": "P", "version": "1.0.0",
            "plugin_type": "system", "language": "python",
            "host_type": "sidecar", "entry": "x",
            "capabilities": { "services": [ {"name": "audit.write", "description": "d"} ] }
        }))
        .unwrap();
        let surface = ServiceSurface::from_manifests(&[provider]);

        let ok: agentos_core::traits::PluginManifest = serde_json::from_value(json!({
            "id": "consumer", "name": "C", "version": "1.0.0",
            "plugin_type": "tool", "language": "python",
            "host_type": "sidecar", "entry": "x",
            "capabilities": {},
            "requires_services": ["audit"]
        }))
        .unwrap();
        assert!(
            surface.first_error_for(&ok).is_none(),
            "角色有注册方法应满足"
        );

        let missing: agentos_core::traits::PluginManifest = serde_json::from_value(json!({
            "id": "consumer2", "name": "C", "version": "1.0.0",
            "plugin_type": "tool", "language": "python",
            "host_type": "sidecar", "entry": "x",
            "capabilities": {},
            "requires_services": ["ghost_role"]
        }))
        .unwrap();
        match surface.first_error_for(&missing) {
            Some(ServiceDepError::Unsatisfied {
                consumer,
                service,
                detail,
            }) => {
                assert_eq!(consumer, "consumer2");
                assert_eq!(service, "ghost_role");
                assert!(
                    detail.contains("capability role 'ghost_role'"),
                    "detail 应指明角色: {detail}"
                );
            }
            other => panic!("应报 Unsatisfied，实际 {other:?}"),
        }
    }

    /// provider_ids 角色级聚合：把该 ns 下所有端点/角色的提供者去重收集。
    #[test]
    fn provider_ids_role_level_collects_and_dedups() {
        let a: agentos_core::traits::PluginManifest = serde_json::from_value(json!({
            "id": "prov_a", "name": "A", "version": "1.0.0",
            "plugin_type": "system", "language": "python",
            "host_type": "sidecar", "entry": "x",
            "capabilities": { "services": [
                {"name": "audit.write", "description": "d"},
                {"name": "audit.read", "description": "d"}
            ] }
        }))
        .unwrap();
        let surface = ServiceSurface::from_manifests(&[a]);

        assert_eq!(surface.provider_ids("audit"), vec!["prov_a".to_string()]);
        assert_eq!(
            surface.provider_ids("audit.read"),
            vec!["prov_a".to_string()]
        );
        assert!(surface.provider_ids("nobody").is_empty());
    }

    /// provider_ids 角色级去重：两个端点、同一提供者，结果不重复。
    #[test]
    fn provider_ids_role_level_dedups_repeated_provider() {
        let v = json!({
            "id": "dual", "name": "D", "version": "1.0.0",
            "plugin_type": "system", "language": "python",
            "host_type": "sidecar", "entry": "x",
            "capabilities": { "services": [
                {"name": "svc.one", "description": "d"},
                {"name": "svc.two", "description": "d"}
            ] }
        });
        let m: agentos_core::traits::PluginManifest = serde_json::from_value(v).unwrap();
        let surface = ServiceSurface::from_manifests(&[m]);
        let ids = surface.provider_ids("svc");
        assert_eq!(ids, vec!["dual".to_string()], "同一提供者只出现一次");
    }

    // ── F-min 属地路由（设计文档 §53）：同名多实例 + 工作空间属地解析 ──

    fn register_host_tool(reg: &CapabilityRegistryImpl, plugin_id: &str, roots: Vec<&str>) {
        reg.register_host(plugin_id, roots.into_iter().map(String::from).collect());
    }

    /// 宿主实例不夺非宿主实例的主：同名注册后缺省解析（无 workspace）恒回
    /// 云原生实例；workspace 命中宿主领地 → 宿主实例；领地外 → 云原生实例。
    #[test]
    fn host_instance_yields_primary_and_resolves_by_workspace() {
        let reg = CapabilityRegistryImpl::new();
        register_host_tool(&reg, "mcp_local_host", vec!["D:\\myproject"]);
        reg.register_tool(
            "mcp_local_host",
            make_tool_descriptor("file_read", "mcp_local_host", ToolCategory::File),
        );
        reg.register_tool(
            "builtin_tools",
            make_tool_descriptor("file_read", "builtin_tools", ToolCategory::File),
        );

        // 缺省（无 workspace）= 非宿主主实例
        let plain = reg.resolve_tool_instance("file_read", None).unwrap();
        assert_eq!(plain.plugin_id, "builtin_tools");
        // get_tool（主实例表）也不被宿主夺位
        assert_eq!(
            reg.get_tool("file_read").unwrap().plugin_id,
            "builtin_tools"
        );

        // workspace 在领地内 → 宿主实例（绝对路径原样、大小写/分隔符归一）
        for ws in ["D:\\myproject\\container_x", "d:/myproject/container_x"] {
            let bound = reg.resolve_tool_instance("file_read", Some(ws)).unwrap();
            assert_eq!(bound.plugin_id, "mcp_local_host", "ws={ws}");
        }
        // 领地外 → 云原生实例
        let outside = reg
            .resolve_tool_instance("file_read", Some("D:\\other"))
            .unwrap();
        assert_eq!(outside.plugin_id, "builtin_tools");
    }

    /// 宿主先注册、原生后注册：原生到位即接管主位（非宿主优先不受注册顺序
    /// 影响）；前缀同串但非边界（D:\myproject2 vs D:\myproject）不误判属地。
    #[test]
    fn native_late_registration_takes_over_and_prefix_is_boundary_safe() {
        let reg = CapabilityRegistryImpl::new();
        register_host_tool(&reg, "mcp_local_host", vec!["D:\\myproject"]);
        reg.register_tool(
            "mcp_local_host",
            make_tool_descriptor("bash_execute", "mcp_local_host", ToolCategory::File),
        );
        // 宿主先到、暂无主位竞争：缺省解析 = 宿主实例（唯一实例直返）
        assert_eq!(
            reg.resolve_tool_instance("bash_execute", None)
                .unwrap()
                .plugin_id,
            "mcp_local_host"
        );
        reg.register_tool(
            "bash_tool",
            make_tool_descriptor("bash_execute", "bash_tool", ToolCategory::File),
        );
        // 原生到位接管主位
        assert_eq!(
            reg.resolve_tool_instance("bash_execute", None)
                .unwrap()
                .plugin_id,
            "bash_tool"
        );
        // 前缀同串非边界：不命中领地
        let sibling = reg
            .resolve_tool_instance("bash_execute", Some("D:\\myproject2\\x"))
            .unwrap();
        assert_eq!(sibling.plugin_id, "bash_tool");
    }

    /// 非宿主主实例注销后从多实例表递补宿主实例（主位不悬空，反查不 miss）。
    #[test]
    fn unregister_native_reelects_host_instance() {
        let reg = CapabilityRegistryImpl::new();
        register_host_tool(&reg, "mcp_local_host", vec!["D:\\myproject"]);
        reg.register_tool(
            "mcp_local_host",
            make_tool_descriptor("file_read", "mcp_local_host", ToolCategory::File),
        );
        reg.register_tool(
            "builtin_tools",
            make_tool_descriptor("file_read", "builtin_tools", ToolCategory::File),
        );
        reg.unregister_tools("builtin_tools");
        let fallback = reg.get_tool("file_read").expect("主位应递补宿主实例");
        assert_eq!(fallback.plugin_id, "mcp_local_host");
    }

    /// 单实例工具（无属地竞争）解析恒返回其自身——零部署差异既有行为。
    #[test]
    fn single_instance_tool_resolves_to_itself_regardless_of_workspace() {
        let reg = CapabilityRegistryImpl::new();
        register_host_tool(&reg, "mcp_local_host", vec!["D:\\myproject"]);
        reg.register_tool(
            "mcp_local_host",
            make_tool_descriptor("memory", "mcp_local_host", ToolCategory::System),
        );
        for ws in [None, Some("C:\\Windows\\system32")] {
            let td = reg.resolve_tool_instance("memory", ws).unwrap();
            assert_eq!(td.plugin_id, "mcp_local_host");
        }
    }

    /// workspace_within 归一与边界：根相等、子路径、大小写/斜杠归一、
    /// 同串非边界、盘根形态。
    #[test]
    fn workspace_within_normalization_and_boundary() {
        assert!(workspace_within("D:\\myproject", "D:\\myproject"));
        assert!(workspace_within("D:\\myproject\\a\\b.txt", "D:\\myproject"));
        assert!(workspace_within("d:/myproject/x", "D:\\MYPROJECT"));
        assert!(!workspace_within("D:\\myproject2", "D:\\myproject"));
        assert!(!workspace_within("D:\\other", "D:\\myproject"));
    }
}
