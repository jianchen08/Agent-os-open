// @feature: FP-0.2.三 管道引擎(管道配置加载与路由验证) | @ci: rust-test
//! # 管道配置加载器 + 重名检测
//!
//! 启动期加载 0.2 引擎所需的配置：
//! - `config/pipelines/autonomous.yaml` → [`PipelineConfig`]
//! - `config/steps/*.yaml` → [`StepLibrary`]（每个文件是一个 `PipelineStep` 定义）
//!
//! 并提供 [`validate_no_name_conflicts`] 在启动期检测三类命名冲突：
//! ① pipeline.steps 的 id 之间不能重复；
//! ② pipeline.steps 的 id 不能与插件 id 冲突；
//! ③ step_library 的 id 不能与插件 id 冲突。
//!
//! 设计取舍（[来源: 任务 §pipeline_loader 实现要点]）：
//! - 文件缺失不报错：返回语义安全的默认（空配置 / 空 library），保证内核在
//!   缺省配置下仍可启动（降级为 echo）。
//! - 文件存在但解析失败：返回 `Err`（带上下文，方便定位）。
//! - 重名检测在 [`bin/agentos-kernel.rs`] 调用，冲突则 panic 退出。
//!
//! ## G10 统一 DSL（2026-08-15 定型，2026-08-25 单轨化）
//!
//! DSL 唯一形态（条件永远 `when`、目标永远 `then`、缺省顺序推进）：
//! - 转移写在 `next:` 列表：`- when: "expr"` + `then: <目标>`，目标为
//!   `end` / `loop` / step id（step 级）/ 循环体 id；`set:` 可附带 state 写入。
//! - 循环体循环条件：`while: "expr"`（存在即循环模式；迭代上限由 stop_check
//!   按 Agent 配置 max_iterations 兜底，不在管道 DSL 表达）。
//! - 旧形态（`loop_config:` / `routes:` / `exit_routes:` / `then: {next,set}`
//!   对象）已退役：`*File` 结构 deny_unknown_fields，旧键加载即报错。
//!
//! 解析分两层：`*File` 结构（YAML 直译，deny 未知键）→ 归一为内部
//! [`PipelineConfig`]（[`PipelineFile::to_internal`]：`next` 的 `then` 字符串在
//! 归一阶段解析为 [`RouteNext`]——body/step 目标全集在本文件内即可判定，未知目标
//! 在加载期报错，不静默）。

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};

use serde::Deserialize;

use agentos_core::types::{
    CheckpointConfig, LoopBody, LoopConfig, PipelineConfig, PipelineStep, Route, RouteAction,
    RouteNext, StepItem, StepLibrary,
};

// ═════════════════════════════════════════════════════════════════
// YAML 文件形态（G10：新旧 DSL 双形态解析层）
// ═════════════════════════════════════════════════════════════════

/// 转移分支：新 DSL 形态 `{when?, then: 目标字符串, set?}` 或旧形态
/// `{when, then: {next, set}}`（untagged 按声明顺序尝试，`then` 字符串 vs 对象天然区分）。
#[derive(Debug, Deserialize)]
#[serde(untagged)]
enum TransitionFile {
    /// 新 DSL：目标为字符串（end / loop / step id / body id），归一时解析。
    New {
        /// 条件表达式；缺省 None = 恒真（True）。
        #[serde(default)]
        when: Option<String>,
        /// 目标字符串。
        then: String,
        /// 命中时写入 state 的字段（可省）。
        #[serde(default)]
        set: HashMap<String, serde_json::Value>,
    },
}

impl TransitionFile {
    /// 归一为内部 [`Route`]。
    ///
    /// `then` 目标解析（新 DSL）：`end` / `loop` / 循环体 id（Phase）/ step id（Step，
    /// 仅 step 级转移，目标须在当前 body 的 step id 集内）。未知目标 → 语义错误。
    ///
    /// # Arguments
    /// - `body_ids`：全部循环体 id 集（Phase 目标判定）。
    /// - `local_step_ids`：当前 body 内 step id 集（Step 目标判定；None = 循环体级
    ///   转移，不接受 step 目标）。
    /// - `location`：定位串（如 `"step 'post'"`），错误信息用。
    fn into_route(
        self,
        body_ids: &HashSet<String>,
        local_step_ids: Option<&HashSet<String>>,
        location: &str,
    ) -> Result<Route, PipelineLoadError> {
        let (when, then, set) = match self {
            TransitionFile::New { when, then, set } => {
                let next = match then.as_str() {
                    "end" => RouteNext::End,
                    "loop" => RouteNext::Loop,
                    "wait" => {
                        return Err(PipelineLoadError::InvalidConfig(format!(
                            "{location}: 转移目标 'wait' 已不支持的 DSL（挂起由插件设 state.suspended 表达）"
                        )))
                    }
                    target => {
                        if let Some(local) = local_step_ids {
                            if local.contains(target) {
                                RouteNext::Step(target.to_string())
                            } else if body_ids.contains(target) {
                                RouteNext::Phase(target.to_string())
                            } else {
                                return Err(PipelineLoadError::InvalidConfig(format!(
                                    "{location}: 转移目标 '{target}' 未知（期望 end / loop / 本循环体内 step id / 循环体 id）"
                                )));
                            }
                        } else if body_ids.contains(target) {
                            RouteNext::Phase(target.to_string())
                        } else {
                            return Err(PipelineLoadError::InvalidConfig(format!(
                                "{location}: 循环体出口转移目标 '{target}' 未知（期望 end / 循环体 id）"
                            )));
                        }
                    }
                };
                (when.unwrap_or_else(|| "True".to_string()), next, set)
            }
        };
        Ok(Route {
            when,
            then: RouteAction { next: then, set },
        })
    }
}

/// 管道 YAML 文件形态（`*File` 结构直接对应 YAML 书写，归一后才进引擎类型）。
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct PipelineFile {
    name: String,
    #[serde(default)]
    loop_bodies: Vec<LoopBodyFile>,
    #[serde(default)]
    checkpoint: CheckpointConfig,
    /// 管道级初始 state 缺省（P1-1 声明化）：顶层 `initial_state:` map，
    /// 归一进 [`PipelineConfig::initial_state`]，执行首轮前种入。
    #[serde(default)]
    initial_state: HashMap<String, serde_json::Value>,
    /// 主轮循环轮数硬上限（顶层 `max_rounds:`，ADR 2026-09-11-engine-loop-cap）：
    /// 归一进 [`PipelineConfig::max_rounds`]；缺省 None = 引擎缺省 200。
    #[serde(default)]
    max_rounds: Option<usize>,
    /// 出厂播种版本（顶层 `version:`，ADR 2026-10-24-config-seed-version-arbitration）：
    /// 装机播种裁决用——electron `seedConfigTree` 比较用户空间副本与包内此值，
    /// 用户侧不严格更大即覆盖。内核不消费（不进 [`PipelineConfig`]），加载器
    /// 只承载键使 `deny_unknown_fields` 不拒绝；格式（点分整数）由
    /// `scripts/check_config_seed_versions.py` 门禁持有。缺省 None =
    /// 非受管文件（copy-if-missing 旧语义不变）。
    #[serde(default)]
    version: Option<String>,
    /// 安全关键步骤 id 集（顶层 `safety_locked_steps:`，设计 §4.3 护栏）：
    /// 审批/评估等步骤——checks 不可触发或跳过。编译期执法
    /// （`compile_pipeline_with_checks`），加载器只透传。
    #[serde(default)]
    safety_locked_steps: Vec<String>,
}

impl PipelineFile {
    /// 归一为内部 [`PipelineConfig`]（`next`/`while` → `exit_routes`/`while_cond`）。
    ///
    /// **hooks 已退役（钩子收敛终局，设计 §4.3）**：yaml 出现 `hooks:` 声明 =
    /// 加载错误（fail-visible，文案含 checks 迁移指引）——由
    /// [`LoopBodyFile::to_internal_with_hooks`] / [`StepFile::to_internal_with_hooks`]
    /// 拒绝；本函数保留签名（api 生产调用面）但不再静默丢弃。
    #[allow(clippy::wrong_self_convention)] // 消费型转换（File 结构一次性归一到内部类型）
    fn to_internal(self) -> Result<PipelineConfig, PipelineLoadError> {
        self.to_internal_with_hooks().map(|(cfg, _)| cfg)
    }

    /// 归一为内部 [`PipelineConfig`] + checks 声明（钩子收敛终局，单次解析）。
    ///
    /// checks 不进入 [`PipelineConfig`]（引擎类型零改动）：body 级声明按循环体
    /// id 收集，供编译期
    /// [`agentos_engine::compiler::compile_pipeline_with_checks`] 消费；
    /// `safety_locked_steps` 顶层声明透传为编译护栏输入。
    #[allow(clippy::wrong_self_convention)] // 消费型转换（File 结构一次性归一到内部类型）
    fn to_internal_with_checks(
        self,
    ) -> Result<(PipelineConfig, PipelineChecks), PipelineLoadError> {
        let safety_locked_steps = self.safety_locked_steps.clone();
        let body_checks: Vec<(String, Vec<agentos_core::types::StepCheck>)> = self
            .loop_bodies
            .iter()
            .filter(|b| !b.checks.is_empty())
            .map(|b| (b.id.clone(), b.checks.clone()))
            .collect();
        let config = self.to_internal()?;
        Ok((
            config,
            PipelineChecks {
                body_checks,
                safety_locked_steps,
            },
        ))
    }

    /// 归一为内部 [`PipelineConfig`] + hooks 声明（服务化提案 §3.6，单次解析）。
    ///
    /// hooks 不进入 [`PipelineConfig`]（引擎类型零改动）：body 级 hooks 按
    /// 循环体 id 收集，step 级 hooks 按 `"<body id>:<step id>"` 复合键收集，
    /// 供编译期 [`agentos_engine::compiler::compile_step_hooks`] 消费。
    #[allow(clippy::wrong_self_convention)] // 消费型转换（File 结构一次性归一到内部类型）
    fn to_internal_with_hooks(self) -> Result<(PipelineConfig, PipelineHooks), PipelineLoadError> {
        let body_ids: HashSet<String> = self.loop_bodies.iter().map(|b| b.id.clone()).collect();
        let mut loop_bodies = Vec::with_capacity(self.loop_bodies.len());
        let mut body_hooks = Vec::new();
        let mut step_hooks = Vec::new();
        for body in self.loop_bodies {
            let body_id = body.id.clone();
            let (body_internal, body_hooks_internal, step_hooks_internal) =
                body.to_internal_with_hooks(&body_ids)?;
            if !body_hooks_internal.is_empty() {
                body_hooks.push((body_id.clone(), body_hooks_internal));
            }
            loop_bodies.push(body_internal);
            for (step_id, hooks) in step_hooks_internal {
                step_hooks.push((format!("{body_id}:{step_id}"), hooks));
            }
        }
        let config = PipelineConfig {
            name: self.name,
            loop_bodies,
            checkpoint: self.checkpoint,
            initial_state: self.initial_state,
            max_rounds: self.max_rounds,
        };
        // 刀4 启动期 fail-fast（装机版缺陷清偿计划 20261015 §一刀4）：归一后
        // 静态扫描——启动加载与保存面校验（validate_pipeline_config_data）同走
        // 本归一路径，漏配即拦。
        validate_task_terminal_routes(&config)?;
        Ok((
            config,
            PipelineHooks {
                body_hooks,
                step_hooks,
            },
        ))
    }
}

/// 终态收束路由的会话管道防护（刀4 启动期 fail-fast，装机版缺陷清偿计划
/// 20261015 §一刀4）：`then: end` 且 when 依据 `task.status` 判定终态
/// （completed/failed/cancelled）的路由，必须带 `task.id` 限定——BUG-45 家族
/// 实锤（1015 chat 事故）：无限定的终态收束会吞会话聊天管道 LLM 刚产出的
/// tool_calls（dropped_tool_calls 源头之一）。非收束路由（then=loop/step/
/// phase）与任务域无关的 end（缺省 True）不受限；合规形态 =
/// `task.id != none and (task.status == 'completed' or ...)`（autonomous.yaml
/// 现行形态，condition.rs 文法回归测试同锁该表达式）。
fn validate_task_terminal_routes(config: &PipelineConfig) -> Result<(), PipelineLoadError> {
    fn check(routes: &[Route], location: &str) -> Result<(), PipelineLoadError> {
        const TERMINAL: [&str; 3] = ["completed", "failed", "cancelled"];
        for (i, route) in routes.iter().enumerate() {
            if route.then.next != RouteNext::End {
                continue; // 非收束路由（loop/step/phase）不属防护面
            }
            let when = &route.when;
            let is_task_terminal =
                when.contains("task.status") && TERMINAL.iter().any(|s| when.contains(s));
            if is_task_terminal && !when.contains("task.id") {
                return Err(PipelineLoadError::InvalidConfig(format!(
                    "{location} / 路由[{i}]: 终态收束路由缺少 task.id 限定——when 依据 task.status \
                     判定终态（completed/failed/cancelled）且 then=end 的路由会吞会话聊天管道的\
                     工具调用（BUG-45 家族，装机版缺陷清偿计划刀4）；请改写为 \
                     \"task.id != none and (task.status == 'completed' or ...)\" 形态"
                )));
            }
        }
        Ok(())
    }
    for body in &config.loop_bodies {
        check(&body.exit_routes, &format!("循环体 '{}'", body.id))?;
        for step in &body.steps {
            check(
                &step.routes,
                &format!("循环体 '{}' / step '{}'", body.id, step.id),
            )?;
        }
    }
    Ok(())
}

/// 校验管道配置 JSON（PUT `/api/v1/config/pipelines/{name}` 写盘前调用）。
///
/// 走与启动加载同一条解析路径：[`PipelineFile`]（deny_unknown_fields）反序列化 +
/// [`PipelineFile::to_internal`] 目标解析——旧形态键（`routes` / `exit_routes` /
/// 体级 `loop_config`）、死形态（`then: {next,set}` 对象 / `then: wait`）、未知
/// 转移目标在此全部报错，把「保存无告警 → 重启加载失败 → 内置默认空配置静默
/// 降级」提前到「保存即报错」。
pub fn validate_pipeline_config_data(data: &serde_json::Value) -> Result<(), PipelineLoadError> {
    let file: PipelineFile = serde_json::from_value(data.clone()).map_err(|e| {
        PipelineLoadError::InvalidConfig(format!("结构校验失败（G10 文件 DSL）: {e}"))
    })?;
    // 出厂播种版本格式（ADR 2026-10-24-config-seed-version-arbitration）：
    // 保存面报错前置（与 CI 门禁同口径）；启动加载保持容忍（旧内核读新
    // yaml 的前向兼容不因 version 格式硬拒）。
    if let Some(v) = file.version.as_deref() {
        if !is_dotted_int_version(v) {
            return Err(PipelineLoadError::InvalidConfig(format!(
                "顶层 version 格式无效（期望点分整数，如 1 / 1.2，实际 {v:?}）"
            )));
        }
    }
    file.to_internal().map(|_| ())
}

/// 点分整数版本号判定（`1` / `1.2` / `1.2.3`；空段/非数字/空串 = 假）。
/// 装机播种裁决与保存面校验共用此格式；序比较（逐段数值）在 electron
/// 播种侧持有，内核只判格式。
fn is_dotted_int_version(s: &str) -> bool {
    !s.is_empty()
        && s.split('.')
            .all(|part| !part.is_empty() && part.bytes().all(|b| b.is_ascii_digit()))
}

/// hooks 声明聚合（服务化提案 §3.6）：body 级 + step 级（复合键 `"<body id>:<step id>"`）。
///
/// 由 [`load_pipeline_with_hooks`] 单次解析产出，供编译期
/// [`agentos_engine::compiler::compile_step_hooks`] 消费；未声明 hooks 时两表皆空。
#[derive(Debug, Default)]
pub struct PipelineHooks {
    /// 管道级 hooks：`(循环体 id, 声明列表)`。
    pub body_hooks: Vec<(String, Vec<agentos_engine::compiler::HookFile>)>,
    /// step 级 hooks：`("<body id>:<step id>" 复合键, 声明列表)`。
    pub step_hooks: Vec<(String, Vec<agentos_engine::compiler::HookFile>)>,
}

/// checks 声明聚合（钩子收敛终局，设计 §4.3）：body 级 checks + 安全步骤集。
///
/// 由 [`load_pipeline_with_checks`] 单次解析产出，供编译期
/// [`agentos_engine::compiler::compile_pipeline_with_checks`] 消费；
/// 未声明时两表皆空（分发点零开销短路）。
#[derive(Debug, Default)]
pub struct PipelineChecks {
    /// body 级 checks：`(循环体 id, 声明列表)`。
    pub body_checks: Vec<(String, Vec<agentos_core::types::StepCheck>)>,
    /// 安全关键步骤 id 集（不可被 checks 触发或跳过）。
    pub safety_locked_steps: Vec<String>,
}

/// 循环体 YAML 形态。
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct LoopBodyFile {
    id: String,
    #[serde(default)]
    steps: Vec<StepFile>,
    /// DSL：循环体循环继续条件（YAML 键 `while`）。
    #[serde(default, rename = "while")]
    while_cond: Option<String>,
    /// DSL：循环体出口转移（目标 = end / 循环体 id）。
    #[serde(default)]
    next: Vec<TransitionFile>,
    #[serde(default)]
    run_on_error: bool,
    /// hooks 声明（已退役，钩子收敛终局）：非空 = 加载错误（fail-visible，
    /// 文案含 checks 迁移指引）——见设计 §4.3。
    #[serde(default)]
    hooks: Vec<agentos_engine::compiler::HookFile>,
    /// checks 统一检测声明（钩子收敛终局，设计 §4.3）：本循环体内生效的
    /// 触发时机 × when 谓词 × 动作（route/terminate/run 一次性步）。
    /// 编译期经 `compile_pipeline_with_checks` 消费。
    #[serde(default)]
    checks: Vec<agentos_core::types::StepCheck>,
}

/// 循环体文件归一产物：内部循环体 + body 级 hooks + step 级 hooks
/// （`(step id, 声明列表)`）。
type InternalLoopBody = (
    LoopBody,
    Vec<agentos_engine::compiler::HookFile>,
    Vec<(String, Vec<agentos_engine::compiler::HookFile>)>,
);

#[allow(clippy::wrong_self_convention)] // 消费型转换
impl LoopBodyFile {
    /// 归一为内部 [`LoopBody`] + body 级 hooks + step 级 hooks
    /// （`(step id, 声明列表)`）。
    #[allow(clippy::wrong_self_convention)] // 消费型转换
    fn to_internal_with_hooks(
        self,
        body_ids: &HashSet<String>,
    ) -> Result<InternalLoopBody, PipelineLoadError> {
        // step 级转移的 Step 目标判定需要本 body 的 step id 全集
        let local_step_ids: HashSet<String> = self.steps.iter().map(|s| s.id.clone()).collect();
        let location = format!("循环体 '{}'", self.id);
        if !self.hooks.is_empty() {
            return Err(PipelineLoadError::InvalidConfig(format!(
                "{location}: hooks 机制已退役（checks 统一机制取代，设计 §4.3）——请迁移为循环体 \
                 checks 声明（如 step 级 step_end → {{at: \"post:<step>\", then: \"run:<步骤id>\"}}）"
            )));
        }

        // 循环体级转移：目标只接受 end / 循环体 id（step 级转移才接受 step id）
        let mut next_routes = Vec::with_capacity(self.next.len());
        for t in self.next {
            next_routes.push(t.into_route(body_ids, None, &location)?);
        }

        let mut steps = Vec::with_capacity(self.steps.len());
        let mut step_hooks = Vec::new();
        for step in self.steps {
            let (step_internal, hooks) =
                step.to_internal_with_hooks(body_ids, &local_step_ids, &location)?;
            if !hooks.is_empty() {
                step_hooks.push((step_internal.id.clone(), hooks));
            }
            steps.push(step_internal);
        }
        Ok((
            LoopBody {
                id: self.id,
                steps,
                while_cond: self.while_cond,
                exit_routes: next_routes,
                run_on_error: self.run_on_error,
            },
            self.hooks,
            step_hooks,
        ))
    }
}

/// step YAML 形态。
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct StepFile {
    id: String,
    #[serde(default)]
    steps: Vec<StepItem>,
    #[serde(default)]
    when: Option<String>,
    #[serde(default)]
    context: HashMap<String, serde_json::Value>,
    /// DSL：出口转移（目标 = end / loop / 本循环体内 step id / 循环体 id）。
    #[serde(default)]
    next: Vec<TransitionFile>,
    /// step 级循环（组合节点自带循环，如批量处理）。
    #[serde(default)]
    loop_config: Option<LoopConfig>,
    /// step 级 hooks（服务化提案 §3.6）：仅该 step 执行期间触发。
    #[serde(default)]
    hooks: Vec<agentos_engine::compiler::HookFile>,
}

#[allow(clippy::wrong_self_convention)] // 消费型转换
impl StepFile {
    fn to_internal(
        self,
        body_ids: &HashSet<String>,
        local_step_ids: &HashSet<String>,
        body_location: &str,
    ) -> Result<PipelineStep, PipelineLoadError> {
        self.to_internal_with_hooks(body_ids, local_step_ids, body_location)
            .map(|(s, _)| s)
    }

    /// 归一为内部 [`PipelineStep`] + step 级 hooks。
    #[allow(clippy::wrong_self_convention)] // 消费型转换
    fn to_internal_with_hooks(
        self,
        body_ids: &HashSet<String>,
        local_step_ids: &HashSet<String>,
        body_location: &str,
    ) -> Result<(PipelineStep, Vec<agentos_engine::compiler::HookFile>), PipelineLoadError> {
        let location = format!("{body_location} / step '{}'", self.id);
        if !self.hooks.is_empty() {
            return Err(PipelineLoadError::InvalidConfig(format!(
                "{location}: hooks 机制已退役（checks 统一机制取代，设计 §4.3）——请迁移为循环体 \
                 checks 声明（如 step 级 step_end → {{at: \"post:<step>\", then: \"run:<步骤id>\"}}）"
            )));
        }
        let mut next_routes: Vec<Route> = Vec::with_capacity(self.next.len());
        for t in self.next {
            next_routes.push(t.into_route(body_ids, Some(local_step_ids), &location)?);
        }
        Ok((
            PipelineStep {
                id: self.id,
                steps: self.steps,
                when: self.when,
                context: self.context,
                routes: next_routes,
                loop_config: self.loop_config,
            },
            self.hooks,
        ))
    }
}

/// 管道配置文件的生效落点（用户空间优先，回落 factory）。
///
/// 内核自己的读侧与 HTTP 写侧必须同源（ADR 2026-09-13-unified-user-root 的单一
/// 解析器要求）：写侧经 `ConfigTargetMode::Write` 落用户层，读侧若仍拼
/// `config_root/pipelines/` 就会读到未被接管的 factory 副本。
pub fn resolve_pipeline_config_path(config_root: &Path, name: &str) -> PathBuf {
    agentos_core::user_space::resolve_config_path(config_root, &format!("pipelines/{name}"))
        .unwrap_or_else(|| config_root.join("pipelines").join(name))
}

/// 加载管道配置（`config/pipelines/autonomous.yaml` → [`PipelineConfig`]）。
///
/// 文件不存在时返回默认配置（`loop.enabled=false`、空 `steps`），不报错——
/// 让内核在缺省配置下仍能启动（chat 走降级路径）。
///
/// 解析失败则返回 `Err`，错误信息含文件路径与 serde 错误细节。
///
/// 落点用户空间优先（ADR 2026-09-13-unified-user-root）：用户在管道配置页保存的
/// 改动落到 `<USER_ROOT>/config/pipelines/`，内核加载必须读同一份——否则出现
/// "保存成功、重启后还是旧配置"。
pub fn load_pipeline_config(config_root: &Path) -> Result<PipelineConfig, PipelineLoadError> {
    load_pipeline_config_by_name(config_root, "autonomous")
}

/// 按名加载管道配置（`config/pipelines/{name}.yaml` → [`PipelineConfig`]）。
///
/// 管道配置按需加载路径（用什么加载什么）：调用方（server 编译缓存）在消息
/// 显式携带 `pipeline_config_id` 时按名加载该配置并编译，绝不启动期全量扫描。
/// [`load_pipeline_config`] = 本函数传 `"autonomous"`（缺省路径现状不变）。
///
/// 降级与错误语义与 [`load_pipeline_config`] 一致：文件不存在返回默认配置
/// （空 loop_bodies，不报错）；解析/语义失败返回 `Err`（含文件路径与细节）。
pub fn load_pipeline_config_by_name(
    config_root: &Path,
    name: &str,
) -> Result<PipelineConfig, PipelineLoadError> {
    let path = resolve_pipeline_config_path(config_root, &format!("{name}.yaml"));
    if !path.exists() {
        tracing::warn!(
            "Pipeline config not found at {}, using default (empty loop bodies)",
            path.display()
        );
        return Ok(PipelineConfig {
            name: "default".to_string(),
            loop_bodies: Vec::new(),
            checkpoint: Default::default(),
            initial_state: HashMap::new(),
            max_rounds: None,
        });
    }
    let raw = std::fs::read_to_string(&path)
        .map_err(|e| PipelineLoadError::ReadFile(path.clone(), e.to_string()))?;
    let file: PipelineFile = serde_yaml::from_str(&raw)
        .map_err(|e| PipelineLoadError::ParseYaml(path.clone(), e.to_string()))?;
    let config = file.to_internal().map_err(|e| e.with_path(path.clone()))?;
    Ok(config)
}

/// 按名加载管道配置 + checks 声明（钩子收敛终局，设计 §4.3，单次解析）。
///
/// 与 [`load_pipeline_config_by_name`] 同源（同一 YAML 文件、同一解析层），
/// 额外返回 checks 聚合（body 级）与安全步骤集，供编译期
/// [`agentos_engine::compiler::compile_pipeline_with_checks`] 消费。
/// 文件缺失时返回默认配置 + 空 checks（与加载降级一致）；`hooks:` 声明 =
/// 加载错误（退役 fail-visible）。
pub fn load_pipeline_with_checks(
    config_root: &Path,
    name: &str,
) -> Result<(PipelineConfig, PipelineChecks), PipelineLoadError> {
    let path = resolve_pipeline_config_path(config_root, &format!("{name}.yaml"));
    if !path.exists() {
        tracing::warn!(
            "Pipeline config not found at {}, using default (empty loop bodies)",
            path.display()
        );
        return Ok((
            PipelineConfig {
                name: "default".to_string(),
                loop_bodies: Vec::new(),
                checkpoint: Default::default(),
                initial_state: HashMap::new(),
                max_rounds: None,
            },
            PipelineChecks::default(),
        ));
    }
    let raw = std::fs::read_to_string(&path)
        .map_err(|e| PipelineLoadError::ReadFile(path.clone(), e.to_string()))?;
    let file: PipelineFile = serde_yaml::from_str(&raw)
        .map_err(|e| PipelineLoadError::ParseYaml(path.clone(), e.to_string()))?;
    file.to_internal_with_checks()
        .map_err(|e| e.with_path(path.clone()))
}

/// 加载管道配置 + hooks 声明（服务化提案 §3.6，单次解析）。
///
/// 与 [`load_pipeline_config`] 同源（同一 YAML 文件、同一解析层），额外返回
/// hooks 聚合（body 级 + step 级复合键），供编译期
/// [`agentos_engine::compiler::compile_pipeline_with_hooks`] 消费。
/// 文件缺失时返回默认配置 + 空 hooks（与 [`load_pipeline_config`] 降级一致）。
///
/// 现状：③级未接线——生产加载走 [`load_pipeline_config`]，本函数仅测试
/// 消费（ADR 2026-09-09-kernel-dead-layer-adjudication，随整链接线或删除）。
pub fn load_pipeline_with_hooks(
    config_root: &Path,
) -> Result<(PipelineConfig, PipelineHooks), PipelineLoadError> {
    let path = resolve_pipeline_config_path(config_root, "autonomous.yaml");
    if !path.exists() {
        tracing::warn!(
            "Pipeline config not found at {}, using default (empty loop bodies)",
            path.display()
        );
        return Ok((
            PipelineConfig {
                name: "default".to_string(),
                loop_bodies: Vec::new(),
                checkpoint: Default::default(),
                initial_state: HashMap::new(),
                max_rounds: None,
            },
            PipelineHooks::default(),
        ));
    }
    let raw = std::fs::read_to_string(&path)
        .map_err(|e| PipelineLoadError::ReadFile(path.clone(), e.to_string()))?;
    let file: PipelineFile = serde_yaml::from_str(&raw)
        .map_err(|e| PipelineLoadError::ParseYaml(path.clone(), e.to_string()))?;
    let (config, hooks) = file
        .to_internal_with_hooks()
        .map_err(|e| e.with_path(path.clone()))?;
    Ok((config, hooks))
}

/// 加载公共 step 库（`config/steps/*.yaml` → [`StepLibrary`]）。
///
/// 每个 `*.yaml` 文件是单个 [`PipelineStep`] 定义（非数组），按文件 `id` 收录到
/// `StepLibrary.steps`。目录不存在返回空 library。
///
/// 同一 id 在多个文件出现时，**后加载覆盖先加载**（按文件名字典序），并在
/// warning 中提示——不视为致命错误，避免单文件冲突阻断整个内核启动。
pub fn load_step_library(config_root: &Path) -> Result<StepLibrary, PipelineLoadError> {
    let dir = config_root.join("steps");
    if !dir.exists() {
        tracing::warn!(
            "Step library dir not found at {}, using empty library",
            dir.display()
        );
        return Ok(StepLibrary::default());
    }

    // 收集 *.yaml 文件并按文件名稳定排序，保证不同平台/遍历顺序下结果一致
    let mut files: Vec<PathBuf> = Vec::new();
    for entry in std::fs::read_dir(&dir)
        .map_err(|e| PipelineLoadError::ReadDir(dir.clone(), e.to_string()))?
    {
        let entry = match entry {
            Ok(e) => e,
            Err(e) => {
                tracing::warn!("Skipping unreadable entry in {}: {}", dir.display(), e);
                continue;
            }
        };
        let p = entry.path();
        if p.is_file()
            && matches!(
                p.extension().and_then(|e| e.to_str()),
                Some("yaml") | Some("yml")
            )
        {
            files.push(p);
        }
    }
    files.sort();

    let mut library = StepLibrary::default();
    for path in files {
        let raw = match std::fs::read_to_string(&path) {
            Ok(s) => s,
            Err(e) => {
                tracing::warn!("Failed to read {}: {}, skipping", path.display(), e);
                continue;
            }
        };
        // 库文件走与管道 step 同源的 File 形态（DSL `next:` 才能解析）；库的
        // 消费方上下文未知，转移目标只接受 end/loop（step/循环体 id 目标无法
        // 在库加载期校验，fail-closed 报错，需要跨体转移请写在管道配置里）
        let file: StepFile = match serde_yaml::from_str(&raw) {
            Ok(s) => s,
            Err(e) => {
                // 解析失败：归并到 Err 列表（致命，让启动期暴露坏配置）
                return Err(PipelineLoadError::ParseYaml(path, e.to_string()));
            }
        };
        let empty: HashSet<String> = HashSet::new();
        let location = format!("公共 step 库 '{}'", file.id);
        let step: PipelineStep = file
            .to_internal(&empty, &empty, &location)
            .map_err(|e| e.with_path(path.clone()))?;
        if library.steps.contains_key(&step.id) {
            tracing::warn!(
                "Step id '{}' in {} already exists in library, overwriting (deduplication recommended)",
                step.id,
                path.display()
            );
        }
        library.steps.insert(step.id.clone(), step);
    }
    Ok(library)
}

/// 重名检测：在 pipeline 配置、公共 step 库、插件 id 集合三者间检测命名冲突。
///
/// 冲突类型（任一命中返回 `Err`，信息含具体冲突 id 与来源）：
/// ① 循环体 id 之间重复：`"循环体 id 'X' 重复（在 pipeline 配置中）"`
/// ② 全部循环体内的 step id 之间重复：`"step id 'X' 重复（在 pipeline 配置中）"`
/// ③ 全部循环体内的 step id 与插件 id 冲突：`"step id 'X' 与插件 id 冲突"`
/// ④ step_library 的 id 与插件 id 冲突：`"step id 'X' 与插件 id 冲突"`
/// ⑤ `RouteNext::Phase` 转移目标（step 级路由 / 循环体 exit_routes）指向
///    不存在的循环体：`"路由 Phase 目标 'X' 不存在（pipeline 配置）"`
///
/// 设计取舍：所有冲突一次性收集后返回第一条（首个报错即退出，避免错误信息噪声）。
pub fn validate_no_name_conflicts(
    pipeline: &PipelineConfig,
    step_library: &StepLibrary,
    plugin_ids: &HashSet<String>,
) -> Result<(), String> {
    // ① 循环体 id 之间不能重复
    let mut seen_body: HashSet<&str> = HashSet::new();
    for body in &pipeline.loop_bodies {
        if !seen_body.insert(body.id.as_str()) {
            return Err(format!(
                "循环体 id '{}' 重复（在 pipeline 配置中）",
                body.id
            ));
        }
    }

    // ② 全部循环体内的 step id 之间不能重复
    let mut seen: HashSet<&str> = HashSet::new();
    for step in pipeline.step_ids() {
        if !seen.insert(step) {
            return Err(format!("step id '{step}' 重复（在 pipeline 配置中）"));
        }
    }

    // ③ 全部循环体内的 step id 不能与插件 id 冲突
    for step in pipeline.step_ids() {
        if plugin_ids.contains(step) {
            return Err(format!("step id '{step}' 与插件 id 冲突（pipeline 配置）"));
        }
    }

    // ④ step_library id 不能与插件 id 冲突
    for id in step_library.steps.keys() {
        if plugin_ids.contains(id) {
            return Err(format!("step id '{id}' 与插件 id 冲突（公共 step 库）"));
        }
    }

    // ⑤ Phase 转移目标必须存在（step 级路由 + 循环体 exit_routes）
    let body_ids: HashSet<&str> = pipeline.loop_bodies.iter().map(|b| b.id.as_str()).collect();
    for step in pipeline.loop_bodies.iter().flat_map(|b| b.steps.iter()) {
        for route in &step.routes {
            if let RouteNext::Phase(id) = &route.then.next {
                if !body_ids.contains(id.as_str()) {
                    return Err(format!(
                        "路由 Phase 目标 '{id}' 不存在（pipeline 配置，step '{}'）",
                        step.id
                    ));
                }
            }
        }
    }
    for body in &pipeline.loop_bodies {
        for route in &body.exit_routes {
            if let RouteNext::Phase(id) = &route.then.next {
                if !body_ids.contains(id.as_str()) {
                    return Err(format!(
                        "exit_routes Phase 目标 '{id}' 不存在（pipeline 配置，循环体 '{}'）",
                        body.id
                    ));
                }
            }
        }
    }

    Ok(())
}

/// 配置加载错误（含文件路径 + 原因）。
#[derive(Debug)]
pub enum PipelineLoadError {
    /// 读取文件失败（路径 + 原因）
    ReadFile(PathBuf, String),
    /// 读取目录失败（路径 + 原因）
    ReadDir(PathBuf, String),
    /// YAML 解析失败（路径 + 原因）
    ParseYaml(PathBuf, String),
    /// 配置语义错误（如新 DSL 转移目标不存在；归一阶段产生，可携带路径）
    InvalidConfig(String),
}

impl PipelineLoadError {
    /// 把语义错误（无路径）绑定到触发文件路径。
    fn with_path(self, path: PathBuf) -> Self {
        match self {
            PipelineLoadError::InvalidConfig(msg) => {
                PipelineLoadError::InvalidConfig(format!("{}: {msg}", path.display()))
            }
            other => other,
        }
    }
}

impl std::fmt::Display for PipelineLoadError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            PipelineLoadError::ReadFile(p, why) => {
                write!(f, "读取文件 {} 失败: {}", p.display(), why)
            }
            PipelineLoadError::ReadDir(p, why) => {
                write!(f, "读取目录 {} 失败: {}", p.display(), why)
            }
            PipelineLoadError::ParseYaml(p, why) => {
                write!(f, "解析 YAML {} 失败: {}", p.display(), why)
            }
            PipelineLoadError::InvalidConfig(msg) => write!(f, "配置语义错误: {msg}"),
        }
    }
}

impl std::error::Error for PipelineLoadError {}

// ═════════════════════════════════════════════════════════════════
// 单元测试
// ═════════════════════════════════════════════════════════════════

#[cfg(test)]
mod tests {
    use super::*;
    use agentos_core::types::{LoopBody, Route, RouteAction};
    use serde_json::json;
    use std::collections::HashMap;
    use std::fs;
    use tempfile::TempDir;

    /// 把用户空间钉到本次用例的 tmp 根（guard drop 即还原）。
    ///
    /// 必需性：`resolve_pipeline_config_path` 先查用户配置层——宿主机真实用户
    /// 空间一旦被播种过 `pipelines/autonomous.yaml`（真机跑过一次应用即会），
    /// 传入的 TempDir 便被旁路，"文件不存在走默认"类用例会读到真实配置而误红。
    /// 用例只应观察自己构造的目录。
    fn pin_tmp_user_space(root: &std::path::Path) -> crate::test_env::UserSpaceGuard {
        crate::test_env::pin_user_root(root)
    }

    /// 在临时目录构造一份 autonomous.yaml，验证解析后的 PipelineConfig 关键字段。
    #[test]
    fn test_load_pipeline_config_reads_autonomous() {
        let tmp = TempDir::new().unwrap();
        let root = tmp.path();
        let _guard = pin_tmp_user_space(root);
        let yaml = r#"
name: test_pipeline
loop_bodies:
  - id: init
    steps:
      - id: setup
        steps:
          - env_resolver
  - id: main
    while: "True"
    steps:
      - id: prepare
        steps:
          - tool_schema
        context:
          agent_id: "A1"
"#;
        fs::create_dir_all(root.join("pipelines")).unwrap();
        fs::write(root.join("pipelines/autonomous.yaml"), yaml).unwrap();

        let cfg = load_pipeline_config(root).expect("should load");
        assert_eq!(cfg.name, "test_pipeline");
        assert_eq!(cfg.loop_bodies.len(), 2);
        assert_eq!(cfg.loop_bodies[0].id, "init");
        assert!(cfg.loop_bodies[0].while_cond.is_none());
        let main = &cfg.loop_bodies[1];
        assert_eq!(main.id, "main");
        assert_eq!(main.while_cond.as_deref(), Some("True"));
        assert_eq!(main.steps.len(), 1);
        assert_eq!(main.steps[0].id, "prepare");
        assert_eq!(
            main.steps[0].steps,
            vec![agentos_core::types::StepItem::Bare(
                "tool_schema".to_string()
            )]
        );
        assert_eq!(main.steps[0].context.get("agent_id").unwrap(), "A1");
    }

    /// G9：steps 列表项的 when 门 YAML 形态解析（裸串 + 对象两种写法共存）。
    #[test]
    fn test_step_item_when_gate_yaml_forms() {
        let yaml = r#"
name: gate_pipeline
loop_bodies:
  - id: main
    steps:
      - id: body
        when: "state.turn_count > 1"
        steps:
          - tool_schema
          - name: godot_context
            when: "state.selected != ''"
"#;
        let config: PipelineConfig = serde_yaml::from_str(yaml).unwrap();
        let body = &config.loop_bodies[0].steps[0];
        assert_eq!(
            body.when.as_deref(),
            Some("state.turn_count > 1"),
            "组级 when 门"
        );
        assert_eq!(body.steps.len(), 2);
        assert_eq!(body.steps[0].name(), "tool_schema");
        assert!(body.steps[0].when().is_none(), "裸串形态无门");
        assert_eq!(body.steps[1].name(), "godot_context");
        assert_eq!(
            body.steps[1].when(),
            Some("state.selected != ''"),
            "对象形态带门"
        );
    }

    /// 文件不存在 → 返回默认配置（不报错）。
    #[test]
    fn test_load_pipeline_config_missing_returns_default() {
        let tmp = TempDir::new().unwrap();
        // 用户配置层先于传入根被查：不钉桩则宿主机真实用户空间的
        // pipelines/autonomous.yaml 会让"缺失"前提失效（同批 5371899ba 教训）
        let _guard = pin_tmp_user_space(tmp.path());
        let cfg = load_pipeline_config(tmp.path()).expect("missing config should not error");
        assert!(cfg.loop_bodies.is_empty());
    }

    /// 按名加载：同一 config_root 下两份管道配置各自按名读出，互不串扰；
    /// autonomous 缺省入口与 by-name("autonomous") 同源。
    #[test]
    fn test_load_pipeline_config_by_name_reads_each_named_config() {
        let tmp = TempDir::new().unwrap();
        let root = tmp.path();
        let _guard = pin_tmp_user_space(root);
        fs::create_dir_all(root.join("pipelines")).unwrap();
        fs::write(
            root.join("pipelines/autonomous.yaml"),
            "name: auto_pipe\nloop_bodies:\n  - id: main\n    steps:\n      - id: a\n        steps: []\n",
        )
        .unwrap();
        fs::write(
            root.join("pipelines/custom.yaml"),
            "name: custom_pipe\nloop_bodies:\n  - id: solo\n    steps:\n      - id: b\n        steps: []\n",
        )
        .unwrap();

        // 按名各自读出（用什么加载什么，不是只认 autonomous）
        let custom = load_pipeline_config_by_name(root, "custom").expect("custom 应能加载");
        assert_eq!(custom.name, "custom_pipe");
        assert_eq!(custom.loop_bodies[0].id, "solo");

        let auto_by_name = load_pipeline_config_by_name(root, "autonomous").expect("应能加载");
        let auto_default = load_pipeline_config(root).expect("缺省入口应能加载");
        assert_eq!(auto_by_name.name, "auto_pipe");
        assert_eq!(auto_default.name, auto_by_name.name, "缺省 = autonomous");

        // 不存在的名字 → 与缺省同款降级（默认空配置，不报错）
        let missing = load_pipeline_config_by_name(root, "no_such_pipe").expect("缺失降级");
        assert!(missing.loop_bodies.is_empty());
    }

    /// hooks 声明已退役（钩子收敛终局，设计 §4.3）：旧双作用域 yaml 现在
    /// fail-visible 拒载（文案含 checks 迁移指引），不再解析出 hooks 表。
    #[test]
    fn test_load_pipeline_with_hooks_parses_two_level_scopes() {
        let tmp = TempDir::new().unwrap();
        let root = tmp.path();
        let _guard = pin_tmp_user_space(root);
        let yaml = r#"
name: hook_pipeline
loop_bodies:
  - id: main
    hooks:
      - on: stream_chunk
        run: watcher.on_chunk
    steps:
      - id: core
        hooks:
          - on: stream_chunk
            run: w2.on_chunk
      - id: plain
"#;
        fs::create_dir_all(root.join("pipelines")).unwrap();
        fs::write(root.join("pipelines/autonomous.yaml"), yaml).unwrap();

        let err = load_pipeline_with_hooks(root).expect_err("hooks 已退役应拒载");
        let msg = format!("{err}");
        assert!(msg.contains("hooks 机制已退役"), "err: {msg}");
        assert!(msg.contains("checks"), "err: {msg}");
        assert!(msg.contains("main"), "err: {msg}");
    }

    /// hooks 空配置 → 两表皆空（发射点零开销短路）。
    #[test]
    fn test_load_pipeline_with_hooks_empty_yields_zero_entries() {
        let tmp = TempDir::new().unwrap();
        let root = tmp.path();
        let _guard = pin_tmp_user_space(root);
        let yaml = r#"
name: plain_pipeline
loop_bodies:
  - id: main
    steps:
      - id: core
"#;
        fs::create_dir_all(root.join("pipelines")).unwrap();
        fs::write(root.join("pipelines/autonomous.yaml"), yaml).unwrap();

        let (_cfg, hooks) = load_pipeline_with_hooks(root).expect("should load");
        assert!(hooks.body_hooks.is_empty());
        assert!(hooks.step_hooks.is_empty());
    }

    /// hooks 文件缺失 → 默认配置 + 空 hooks（与 load_pipeline_config 降级一致）。
    #[test]
    fn test_load_pipeline_with_hooks_missing_returns_default() {
        let tmp = TempDir::new().unwrap();
        let _guard = pin_tmp_user_space(tmp.path());
        let (cfg, hooks) = load_pipeline_with_hooks(tmp.path()).expect("missing should not error");
        assert!(cfg.loop_bodies.is_empty());
        assert!(hooks.body_hooks.is_empty());
        assert!(hooks.step_hooks.is_empty());
    }

    /// 坏 YAML → 返回 ParseYaml 错误（含路径）。
    #[test]
    fn test_load_pipeline_config_bad_yaml_errors() {
        let tmp = TempDir::new().unwrap();
        let root = tmp.path();
        let _guard = pin_tmp_user_space(root);
        fs::create_dir_all(root.join("pipelines")).unwrap();
        fs::write(
            root.join("pipelines/autonomous.yaml"),
            "name: x\n  bad: : :",
        )
        .unwrap();
        let err = load_pipeline_config(root).unwrap_err();
        assert!(matches!(err, PipelineLoadError::ParseYaml(..)));
    }

    /// 加载公共 step 库：两个 step 文件 → library 含两个条目。
    #[test]
    fn test_load_step_library_multiple_files() {
        let tmp = TempDir::new().unwrap();
        let root = tmp.path();
        let _guard = pin_tmp_user_space(root);
        let s1 = "id: step_a\nsteps:\n  - file_read\n";
        let s2 = "id: step_b\nsteps:\n  - llm_core\n";
        fs::create_dir_all(root.join("steps")).unwrap();
        fs::write(root.join("steps/a.yaml"), s1).unwrap();
        fs::write(root.join("steps/b.yaml"), s2).unwrap();

        let lib = load_step_library(root).expect("should load");
        assert!(lib.steps.contains_key("step_a"));
        assert!(lib.steps.contains_key("step_b"));
        assert_eq!(lib.steps.len(), 2);
    }

    /// 目录不存在 → 空 library。
    #[test]
    fn test_load_step_library_missing_returns_empty() {
        let tmp = TempDir::new().unwrap();
        let lib = load_step_library(tmp.path()).expect("missing dir should not error");
        assert!(lib.steps.is_empty());
    }

    /// 构造单循环体 pipeline（测试便捷函数）。
    fn single_body_pipeline(name: &str, steps: Vec<PipelineStep>) -> PipelineConfig {
        PipelineConfig {
            name: name.into(),
            loop_bodies: vec![LoopBody {
                id: "main".into(),
                steps,
                while_cond: None,
                exit_routes: vec![],
                run_on_error: false,
            }],
            checkpoint: Default::default(),
            initial_state: std::collections::HashMap::new(),
            max_rounds: None,
        }
    }

    fn make_step(id: &str) -> PipelineStep {
        PipelineStep {
            id: id.into(),
            steps: vec![],
            when: None,
            context: HashMap::new(),
            routes: vec![],
            loop_config: None,
        }
    }

    /// 刀4 启动期 fail-fast（装机版缺陷清偿计划 20261015 §一刀4）：终态收束
    /// 路由（`then: end` 且 when 依据 `task.status` 判定 completed/failed/
    /// cancelled）必须带 `task.id` 限定——BUG-45 家族实锤（1015 chat 事故）：
    /// 无限定的终态收束会吞会话聊天管道 LLM 刚产出的 tool_calls（dropped_
    /// tool_calls 源头）。漏配在加载/保存期即拦，不等运行期首撞。
    #[test]
    fn test_task_terminal_end_route_requires_task_id_guard() {
        // 漏配形态：三终态词逐一拦截。
        for status in ["completed", "failed", "cancelled"] {
            let yaml = format!(
                r#"
name: leaky_terminal
loop_bodies:
  - id: main
    steps:
      - id: post
        steps: [llm]
        next:
          - when: "task.status == '{status}'"
            then: end
"#
            );
            let err = serde_yaml::from_str::<PipelineFile>(&yaml)
                .unwrap()
                .to_internal()
                .unwrap_err();
            assert!(
                err.to_string().contains("task.id"),
                "终态词 {status} 漏配必须报 task.id 限定指引，实际 {err}"
            );
        }
        // 合规形态：task.id != none 限定在位 → 通过（autonomous.yaml 现行形态）。
        let guarded = r#"
name: guarded_terminal
loop_bodies:
  - id: main
    steps:
      - id: post
        steps: [llm]
        next:
          - when: "task.id != none and (task.status == 'completed' or task.status == 'failed' or task.status == 'cancelled')"
            then: end
"#;
        serde_yaml::from_str::<PipelineFile>(guarded)
            .unwrap()
            .to_internal()
            .expect("task.id 限定在位的终态收束路由应通过");
        // 非收束路由不受限：task.status 判定 + then=loop（纯文本轮不终局形态）。
        let loops = r#"
name: loop_form
loop_bodies:
  - id: main
    steps:
      - id: post
        steps: [llm]
        next:
          - when: "task.status != 'completed'"
            then: loop
"#;
        serde_yaml::from_str::<PipelineFile>(loops)
            .unwrap()
            .to_internal()
            .expect("then=loop 的 task.status 判定路由不属收束面，不应拦截");
        // 与任务域无关的缺省 end 不受限。
        let plain = r#"
name: plain_end
loop_bodies:
  - id: main
    steps:
      - id: post
        steps: [llm]
        next:
          - when: "True"
            then: end
"#;
        serde_yaml::from_str::<PipelineFile>(plain)
            .unwrap()
            .to_internal()
            .expect("与 task.status 无关的 end 路由不应拦截");
        // step 级路由同受校验（不只 body 出口路由）；同 step 内 loop 路由不误伤。
        let step_level = r#"
name: step_level_leak
loop_bodies:
  - id: main
    steps:
      - id: post
        steps: [llm]
        next:
          - when: "task.status == 'completed'"
            then: loop
          - when: "task.status == 'failed'"
            then: end
"#;
        let err = serde_yaml::from_str::<PipelineFile>(step_level)
            .unwrap()
            .to_internal()
            .unwrap_err();
        assert!(
            err.to_string().contains("task.id"),
            "step 级漏配同样须拦截，实际 {err}"
        );
    }

    /// validate_no_name_conflicts：无冲突 → Ok。
    #[test]
    fn test_validate_no_conflicts_ok() {
        let pipeline = single_body_pipeline("p", vec![make_step("s1")]);
        let mut lib = StepLibrary::default();
        lib.steps.insert("lib_a".into(), make_step("lib_a"));
        let mut plugin_ids = HashSet::new();
        plugin_ids.insert("plugin_x".to_string());
        assert!(validate_no_name_conflicts(&pipeline, &lib, &plugin_ids).is_ok());
    }

    /// 冲突①：循环体 id 重复。
    #[test]
    fn test_validate_conflict_duplicate_body_id() {
        let pipeline = PipelineConfig {
            name: "p".into(),
            loop_bodies: vec![
                LoopBody {
                    id: "main".into(),
                    steps: vec![],
                    while_cond: None,
                    exit_routes: vec![],
                    run_on_error: false,
                },
                LoopBody {
                    id: "main".into(),
                    steps: vec![],
                    while_cond: None,
                    exit_routes: vec![],
                    run_on_error: false,
                },
            ],
            checkpoint: Default::default(),
            initial_state: std::collections::HashMap::new(),
            max_rounds: None,
        };
        let lib = StepLibrary::default();
        let plugin_ids = HashSet::new();
        let err = validate_no_name_conflicts(&pipeline, &lib, &plugin_ids).unwrap_err();
        assert!(
            err.contains("main"),
            "err should name the conflicting id: {err}"
        );
        assert!(err.contains("循环体"));
    }

    /// 冲突②：pipeline step id 重复。
    #[test]
    fn test_validate_conflict_duplicate_pipeline_step_id() {
        let pipeline = single_body_pipeline("p", vec![make_step("dup"), make_step("dup")]);
        let lib = StepLibrary::default();
        let plugin_ids = HashSet::new();
        let err = validate_no_name_conflicts(&pipeline, &lib, &plugin_ids).unwrap_err();
        assert!(
            err.contains("dup"),
            "err should name the conflicting id: {err}"
        );
        assert!(err.contains("重复"));
    }

    /// 冲突③：pipeline step id 与插件 id 冲突。
    #[test]
    fn test_validate_conflict_pipeline_step_vs_plugin_id() {
        let pipeline = single_body_pipeline("p", vec![make_step("shared")]);
        let lib = StepLibrary::default();
        let mut plugin_ids = HashSet::new();
        plugin_ids.insert("shared".to_string());
        let err = validate_no_name_conflicts(&pipeline, &lib, &plugin_ids).unwrap_err();
        assert!(err.contains("shared"));
        assert!(err.contains("插件"));
    }

    /// 冲突④：step_library id 与插件 id 冲突。
    #[test]
    fn test_validate_conflict_library_step_vs_plugin_id() {
        let pipeline = single_body_pipeline("p", vec![]);
        let mut lib = StepLibrary::default();
        lib.steps
            .insert("doc_extract".into(), make_step("doc_extract"));
        let mut plugin_ids = HashSet::new();
        plugin_ids.insert("doc_extract".to_string());
        let err = validate_no_name_conflicts(&pipeline, &lib, &plugin_ids).unwrap_err();
        assert!(err.contains("doc_extract"));
        assert!(err.contains("插件"));
    }

    /// 冲突⑤：exit_routes 的 Phase 目标不存在 → 校验失败。
    #[test]
    fn test_validate_conflict_phase_target_missing() {
        let pipeline = PipelineConfig {
            name: "p".into(),
            loop_bodies: vec![LoopBody {
                id: "init".into(),
                steps: vec![],
                while_cond: None,
                exit_routes: vec![Route {
                    when: "True".into(),
                    then: RouteAction {
                        next: RouteNext::Phase("nonexistent".into()),
                        set: HashMap::new(),
                    },
                }],
                run_on_error: false,
            }],
            checkpoint: Default::default(),
            initial_state: std::collections::HashMap::new(),
            max_rounds: None,
        };
        let lib = StepLibrary::default();
        let plugin_ids = HashSet::new();
        let err = validate_no_name_conflicts(&pipeline, &lib, &plugin_ids).unwrap_err();
        assert!(err.contains("nonexistent"), "err: {err}");
        assert!(err.contains("Phase"));
    }

    /// G10 统一 DSL：next 形态解析——then 目标字符串归一为 RouteNext
    /// （end / loop / 本循环体内 step id / 循环体 id），while 归一为 while_cond。
    #[test]
    fn test_g10_next_dsl_forms() {
        let yaml = r#"
name: dsl_pipeline
loop_bodies:
  - id: main
    while: "state.turn < 5"
    steps:
      - id: core
        steps:
          - a
        next:
          - when: "core_type == 'tool_execute'"
            then: core
            set:
              core_type: llm_call
          - when: "raw_tool_calls != []"
            then: loop
          - then: end
  - id: exit
    run_on_error: true
    steps:
      - id: fin
        steps:
          - b
        next:
          - when: "True"
            then: main
"#;
        let config: PipelineConfig = serde_yaml::from_str::<PipelineFile>(yaml)
            .unwrap()
            .to_internal()
            .unwrap();
        let main = &config.loop_bodies[0];
        assert_eq!(
            main.while_cond.as_deref(),
            Some("state.turn < 5"),
            "while 归一"
        );
        let core = &main.steps[0];
        assert_eq!(core.routes.len(), 3, "next 三条全部归一为 routes");
        // then: core（本 body step id）→ Step
        assert_eq!(core.routes[0].then.next, RouteNext::Step("core".into()));
        assert_eq!(
            core.routes[0].then.set.get("core_type").unwrap(),
            "llm_call",
            "set 保留"
        );
        // then: loop → Loop（when 保留原文）
        assert_eq!(core.routes[1].then.next, RouteNext::Loop);
        assert_eq!(core.routes[1].when, "raw_tool_calls != []");
        // then: end + 缺省 when → True
        assert_eq!(core.routes[2].then.next, RouteNext::End);
        assert_eq!(core.routes[2].when, "True");
        // step 级 then: main（循环体 id，跨体）→ Phase
        assert_eq!(
            config.loop_bodies[1].steps[0].routes[0].then.next,
            RouteNext::Phase("main".into())
        );
    }

    /// G10 统一 DSL：循环体级 next 的目标只接受 end / 循环体 id。
    #[test]
    fn test_g10_body_next_phase_target() {
        let yaml = r#"
name: dsl_pipeline
loop_bodies:
  - id: init
    steps: []
    next:
      - when: "done == true"
        then: main
      - when: "True"
        then: end
  - id: main
    steps: []
"#;
        let config: PipelineConfig = serde_yaml::from_str::<PipelineFile>(yaml)
            .unwrap()
            .to_internal()
            .unwrap();
        let init = &config.loop_bodies[0];
        assert_eq!(init.exit_routes.len(), 2);
        assert_eq!(
            init.exit_routes[0].then.next,
            RouteNext::Phase("main".into())
        );
        assert_eq!(init.exit_routes[1].then.next, RouteNext::End);
    }

    /// G10 统一 DSL：未知 then 目标 → 加载期语义错误（不静默）。
    #[test]
    fn test_g10_unknown_then_target_errors() {
        let tmp = TempDir::new().unwrap();
        let root = tmp.path();
        let _guard = pin_tmp_user_space(root);
        fs::create_dir_all(root.join("pipelines")).unwrap();
        fs::write(
            root.join("pipelines/autonomous.yaml"),
            r#"
name: bad
loop_bodies:
  - id: main
    steps:
      - id: core
        steps: []
        next:
          - then: ghost_step
"#,
        )
        .unwrap();
        let err = load_pipeline_config(root).unwrap_err();
        assert!(
            matches!(err, PipelineLoadError::InvalidConfig(_)),
            "期望语义错误，got {err:?}"
        );
        let msg = err.to_string();
        assert!(msg.contains("ghost_step"), "错误应点名未知目标: {msg}");
        assert!(msg.contains("core"), "错误应带定位: {msg}");
    }

    /// G10 统一 DSL：循环体级 next 不接受 step id 目标。
    #[test]
    fn test_g10_body_next_rejects_step_target() {
        let yaml = r#"
name: bad
loop_bodies:
  - id: main
    steps:
      - id: core
        steps: []
    next:
      - then: core
"#;
        let err = serde_yaml::from_str::<PipelineFile>(yaml)
            .unwrap()
            .to_internal()
            .unwrap_err();
        assert!(matches!(err, PipelineLoadError::InvalidConfig(_)));
        assert!(err.to_string().contains("循环体出口转移"));
    }

    /// G10 端到端：仓库真实 config/pipelines/autonomous.yaml 用新 DSL 形态加载。
    /// （加载 + 归一成功即证明迁移后的 YAML 可被引擎消费；编译校验在启动期 fail-fast。）
    #[test]
    fn test_real_autonomous_yaml_loads_after_dsl_migration() {
        // 用户空间钉空临时根：解析用户层优先（ADR 2026-09-13），不钉会读到
        // 宿主机装机版旧种子副本致车道随机器漂移；钉空根回落 factory=仓内
        // 真实 config（本测试语义）。
        let us_tmp = TempDir::new().unwrap();
        let _us = pin_tmp_user_space(us_tmp.path());
        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../..")
            .join("config");
        if !root.join("pipelines/autonomous.yaml").exists() {
            eprintln!("跳过：仓库 config 目录不存在（{root:?}）");
            return;
        }
        let cfg = load_pipeline_config(&root).expect("真实 autonomous.yaml 应能加载");
        assert_eq!(cfg.name, "autonomous");
        // 三个循环体：init / main / exit
        assert_eq!(
            cfg.loop_bodies.len(),
            3,
            "bodies: {:?}",
            cfg.loop_bodies.iter().map(|b| &b.id).collect::<Vec<_>>()
        );
        // main / post：DSL next 归一为 routes（10 条：任务终态收束 + 工具迭代
        // 收尾回写 + 对话挂起 + 对话清除 + 工具调用回环 + 新输入回 LLM +
        // duplicate 回 LLM + LLM 失败轮回环 + 纯文本轮不终局 + 缺省 end；形态
        // 拆分 2026-10-10-pipeline-shape-split-core-type 后 post 显式路由
        // core_type 决定下一迭代形态，tool_exec 并行 for-each 在迭代内居于 llm
        // 之前，post 须有 raw_tool_calls 回环路由把控制送回下一迭代——否则聊天
        // 会话（task.id=none、conversation_mode 未激活）兜底 end 吞调用；
        // R13 起 LLM 失败轮（无工具调用）回 LLM 重试至 duplicate_check 熔断，
        // 兜底 end 不再吞失败轮）
        let main = cfg
            .loop_bodies
            .iter()
            .find(|b| b.id == "main")
            .expect("main");
        // 单轨化后 main 循环模式唯一入口 = while
        assert_eq!(main.while_cond.as_deref(), Some("True"));
        let post = main
            .steps
            .iter()
            .find(|s| s.id == "post")
            .expect("post step");
        assert_eq!(post.routes.len(), 11, "post next 十一条");
        // 任务终态当轮收束置顶（用户裁定 2026-08-29：成功/失败/取消立即 end；
        // task.id != none 限定任务管道——会话聊天管道无 task.id 不终态收束；
        // 2026-10-21 960ec2a36 并入 task_evaluation_completed 投影键——评估
        // 通过的工具轮当轮 end，不回 LLM 空转一轮）
        assert_eq!(post.routes[1].then.next, RouteNext::End);
        assert_eq!(
            post.routes[1].when,
            "task.id != none and (task.status == 'completed' or task.status == 'failed' or task.status == 'cancelled' or task_evaluation_completed == True)"
        );
        // 工具迭代收尾：无条件回 LLM（执行完或缓存命中都回）并显式写回
        // core_type=llm_call。必须居对话路由之前——工具迭代 post 时刻
        // raw_tool_calls 可能已被缓存命中清空，对话挂起路由若先判会在 LLM
        // 消费结果之前抢跑挂起（形态拆分 2026-10-10 新增路由）
        assert_eq!(post.routes[2].then.next, RouteNext::Loop);
        assert_eq!(post.routes[2].when, "core_type == 'tool_execute'");
        assert_eq!(
            post.routes[2].then.set.get("core_type"),
            Some(&serde_json::json!("llm_call"))
        );
        // 对话模式分支（2026-08-27 接线；2026-12-02 840a4b0f3 挂起路由增
        // task.id == none 守卫——任务管道不得经此路由停摆）。按 when 语义
        // 定位，防后续插路由/改序致固定索引漂移
        let suspend_route = post
            .routes
            .iter()
            .find(|r| {
                r.when == "task.id == none and conversation_mode == True and raw_tool_calls == []"
            })
            .expect("对话挂起路由必须存在且带 task.id==none 守卫");
        assert_eq!(suspend_route.then.next, RouteNext::Loop);
        assert_eq!(
            suspend_route.then.set.get("suspended"),
            Some(&serde_json::json!(true)),
            "对话挂起经 set suspended=true 表达"
        );
        assert_eq!(
            post.routes[4].when,
            "conversation_mode == True and raw_tool_calls != []"
        );
        // 工具调用回环（下一迭代 tool_exec 消费；居对话清除路由之后，
        // roleplay.yaml 同款）
        assert_eq!(post.routes[5].then.next, RouteNext::Loop);
        assert_eq!(
            post.routes[5].when,
            "raw_tool_calls != [] and raw_tool_calls != None"
        );
        // 新输入回 LLM（result_format 置位 _has_new_llm_input）
        assert_eq!(post.routes[6].when, "_has_new_llm_input == true");
        // duplicate_check 二级拦截回 LLM（控制状态键契约 ADR 2026-08-30）
        assert_eq!(post.routes[7].then.next, RouteNext::Loop);
        assert_eq!(post.routes[7].when, "router.duplicate_back_llm == True");
        assert_eq!(
            post.routes[7].then.set.get("router.duplicate_back_llm"),
            Some(&serde_json::json!(false)),
            "回 LLM 分支自清路由键防残留"
        );
        // LLM 失败轮回环（R13）：失败轮（无工具调用）回 LLM 重试至 duplicate_check
        // 熔断（llm_fail_loop / model_unavailable 署名 → run Failed）——兜底 end
        // 不再吞失败轮（TB 终跑 887b8135f4c5 失败轮折算 completed 实证根修）
        assert_eq!(post.routes[8].then.next, RouteNext::Loop);
        assert_eq!(post.routes[8].when, "router.llm_fail_streak.count > 0");
        assert_eq!(
            post.routes[8].then.set.get("core_type"),
            Some(&serde_json::json!("llm_call"))
        );
        // 任务管道纯文本轮不终局（D2 一次性终局修复 221a776d6，兜底 end 前置轮回规则）
        assert_eq!(post.routes[9].then.next, RouteNext::Loop);
        assert_eq!(
            post.routes[9].when,
            "task.id != none and conversation_mode != True and task.status != 'completed' and task.status != 'failed' and task.status != 'cancelled'"
        );
        assert_eq!(post.routes[10].then.next, RouteNext::End);
        assert_eq!(post.routes[10].when, "True", "缺省 when 归一为 True");
        // core 步骤静态化：动态 core_plugin 项退役，只余工具缓存命中的门控直出；
        // 工具执行核移至 tool_exec 并行 for-each（单调用契约，内容移植自
        // sync/open-main-20261008 9101f86a9）
        let core = main
            .steps
            .iter()
            .find(|s| s.id == "core")
            .expect("core step");
        let cache_when = core
            .steps
            .iter()
            .find_map(|s| match s {
                StepItem::Gated { name, when, .. } if name == "pipeline_tool_cache" => when.clone(),
                _ => None,
            })
            .expect("tool_cache 应为带 when 的门控项");
        assert_eq!(
            cache_when, "raw_tool_calls != [] and raw_tool_calls != None",
            "缓存命中直出、未命中放行执行核"
        );
        let tool_exec = main
            .steps
            .iter()
            .find(|s| s.id == "tool_exec")
            .expect("tool_exec step");
        let lc = tool_exec
            .loop_config
            .as_ref()
            .expect("tool_exec 应声明 loop_config for-each");
        assert_eq!(lc.over.as_deref(), Some("state.raw_tool_calls"));
        assert_eq!(lc.as_iter.as_deref(), Some("current_call"));
        assert_eq!(lc.max_concurrency, 4, "有界并行");
        for collected in ["tool_results", "_full_tool_results", "_executed_tool_calls"] {
            assert!(
                lc.collect.iter().any(|k| k == collected),
                "collect 应含 {collected}"
            );
        }
        assert_eq!(
            lc.collect_append,
            vec!["submitted_task_ids".to_string()],
            "会话累计键走 collect_append"
        );
        assert!(lc.consume, "over 源键收尾清空（消费即清）");
        assert_eq!(
            lc.consume_keys,
            vec!["pre_decided_results".to_string()],
            "预填结果批内共享、消费后清除"
        );
        // llm 组：llm_core + spill_guard（旧 core 组序的等价平铺）
        let llm = main.steps.iter().find(|s| s.id == "llm").expect("llm step");
        assert!(
            llm.steps.iter().any(|s| s.name() == "pipeline_llm_core"),
            "llm 组应含 pipeline_llm_core"
        );
        assert!(
            llm.steps.iter().any(|s| s.name() == "pipeline_spill_guard"),
            "llm 组应保留 spill_guard"
        );
        // W2a 压缩粗门：prepare 的 context_window_guard 为带 when 的门控项，
        // 公式（百分比阈值）经 condition DSL 编译期可解析（加载面断言；语义
        // 真假两侧由 engine 测试锁定）
        let prepare = main
            .steps
            .iter()
            .find(|s| s.id == "prepare")
            .expect("prepare step");
        let guard_when = prepare
            .steps
            .iter()
            .find_map(|s| match s {
                StepItem::Gated { name, when, .. } if name == "pipeline_context_window_guard" => {
                    when.clone()
                }
                _ => None,
            })
            .expect("context_window_guard 应为带 when 的门控项");
        assert!(guard_when.contains("track.messages_chars"));
        assert!(
            agentos_engine::condition::parse_condition(&guard_when).is_ok(),
            "粗门公式应通过 condition DSL 编译：{guard_when}"
        );
        // steps 库可加载
        let lib = load_step_library(&root).expect("steps 库应能加载");
        assert!(
            lib.steps.contains_key("doc_extract") || lib.steps.is_empty(),
            "库加载不报错"
        );
    }

    /// 单轨化后旧形态 fail-closed：loop_config / exit_routes / routes /
    /// then 对象形态一律加载报错（deny_unknown_fields + then 只收字符串）。
    #[test]
    fn test_g10_legacy_forms_rejected() {
        let tmp = TempDir::new().unwrap();
        let root = tmp.path();
        let _guard = pin_tmp_user_space(root);
        fs::create_dir_all(root.join("pipelines")).unwrap();
        for (name, bad) in [
            (
                "loop_config",
                "name: p\nloop_bodies:\n  - id: main\n    loop_config:\n      enabled: true\n    steps: []\n",
            ),
            (
                "exit_routes",
                "name: p\nloop_bodies:\n  - id: main\n    exit_routes:\n      - when: \"True\"\n        then:\n          next: end\n    steps: []\n",
            ),
            (
                "routes",
                "name: p\nloop_bodies:\n  - id: main\n    steps:\n      - id: core\n        steps: []\n        routes:\n          - when: \"True\"\n            then:\n              next: loop\n",
            ),
            (
                "then_object",
                "name: p\nloop_bodies:\n  - id: main\n    steps:\n      - id: core\n        steps: []\n        next:\n          - when: \"True\"\n            then:\n              next: end\n",
            ),
        ] {
            fs::write(root.join("pipelines/autonomous.yaml"), bad).unwrap();
            let err = load_pipeline_config(root)
                .err()
                .unwrap_or_else(|| panic!("{name} 旧形态应加载报错"));
            assert!(
                matches!(err, PipelineLoadError::ParseYaml(_, _)),
                "{name}: 期望 ParseYaml，实际 {err:?}"
            );
        }
    }

    /// 端到端：用真实 autonomous.yaml + doc_extract.yaml 形态构造配置，
    /// 验证加载链不报错。
    #[test]
    fn test_load_real_config_shapes() {
        let tmp = TempDir::new().unwrap();
        let root = tmp.path();
        let _guard = pin_tmp_user_space(root);
        fs::create_dir_all(root.join("pipelines")).unwrap();
        fs::create_dir_all(root.join("steps")).unwrap();
        // autonomous.yaml（简化版，结构与 config/pipelines/autonomous.yaml 一致）
        fs::write(
            root.join("pipelines/autonomous.yaml"),
            r#"
name: autonomous
loop_bodies:
  - id: main
    while: "True"
    steps:
      - id: prepare
        steps:
          - tool_schema
        context:
          agent_id: "{{state.agent_id}}"
"#,
        )
        .unwrap();
        // doc_extract.yaml（公共 step 示例）
        fs::write(
            root.join("steps/doc_extract.yaml"),
            r#"
id: doc_extract
steps:
  - file_read
  - llm_core
context:
  task: "提取文档关键信息"
next:
  - when: "extract_result == ''"
    then: end
    set:
      status: failed
"#,
        )
        .unwrap();

        let cfg = load_pipeline_config(root).expect("pipeline config");
        assert_eq!(cfg.name, "autonomous");
        assert_eq!(cfg.loop_bodies.len(), 1);
        assert_eq!(cfg.loop_bodies[0].id, "main");
        assert_eq!(cfg.loop_bodies[0].while_cond.as_deref(), Some("True"));
        assert_eq!(cfg.loop_bodies[0].steps.len(), 1);
        assert_eq!(cfg.loop_bodies[0].steps[0].id, "prepare");

        let lib = load_step_library(root).expect("step library");
        let doc = lib
            .steps
            .get("doc_extract")
            .expect("库条目应加载（next: 形态）");
        assert_eq!(doc.routes.len(), 1);
        assert_eq!(doc.routes[0].then.next, RouteNext::End);

        let lib = load_step_library(root).expect("step library");
        assert!(lib.steps.contains_key("doc_extract"));

        let plugin_ids = HashSet::new();
        assert!(validate_no_name_conflicts(&cfg, &lib, &plugin_ids).is_ok());
    }

    /// validate_pipeline_config_data：合法 G10 DSL 放行（与加载同一条归一路径）。
    #[test]
    fn test_validate_data_accepts_valid_dsl() {
        let ok = json!({
            "name": "autonomous",
            "loop_bodies": [
                {
                    "id": "main",
                    "while": "True",
                    "steps": [
                        { "id": "post", "steps": ["result_format"], "next": [
                            { "when": "raw_tool_calls != []", "then": "loop",
                              "set": { "core_type": "tool_execute" } },
                            { "then": "end" }
                        ] }
                    ],
                    "next": [{ "when": "suspended == True", "then": "end" }]
                }
            ]
        });
        assert!(validate_pipeline_config_data(&ok).is_ok());
    }

    /// 出厂播种版本字段（ADR 2026-10-24-config-seed-version-arbitration）：
    /// 顶层 `version:` 加载容忍（启动面不因字段在场硬拒——deny_unknown_fields
    /// 白名单补位）+ 保存面格式闸（点分整数；非点分整数/空串报错，缺省 None 放行）。
    #[test]
    fn test_version_field_load_tolerance_and_validate_format() {
        let tmp = TempDir::new().unwrap();
        let root = tmp.path();
        let _guard = pin_tmp_user_space(root);
        fs::create_dir_all(root.join("pipelines")).unwrap();
        // 启动加载容忍：带 version 的 yaml 正常加载（含非点分格式——格式闸
        // 在保存面与 CI，旧内核读新 yaml 不硬拒）。
        for v in ["1", "1.2.3", "weird"] {
            fs::write(
                root.join("pipelines/autonomous.yaml"),
                format!("name: v{v:?}\nversion: {v}\nloop_bodies:\n  - id: main\n    steps: []\n"),
            )
            .unwrap();
            let cfg = load_pipeline_config(root).expect("带 version 的 yaml 应能加载");
            assert_eq!(cfg.name, format!("v{v:?}"));
        }

        // 保存面：点分整数放行。
        for ok_v in ["1", "1.2", "10.0.1"] {
            let payload = json!({ "name": "p", "version": ok_v });
            assert!(
                validate_pipeline_config_data(&payload).is_ok(),
                "version={ok_v} 应放行"
            );
        }
        // 保存面：非点分整数 / 空串报错；缺省 None 放行。
        for bad_v in ["1.x", "v2", "1..2", ""] {
            let payload = json!({ "name": "p", "version": bad_v });
            let err = validate_pipeline_config_data(&payload)
                .err()
                .unwrap_or_else(|| panic!("version={bad_v:?} 应报错"));
            assert!(matches!(err, PipelineLoadError::InvalidConfig(_)));
        }
        assert!(validate_pipeline_config_data(&json!({ "name": "p" })).is_ok());
    }

    /// validate_pipeline_config_data：旧形态键 / 死形态 / 未知目标 / 缺 name 全部报错
    /// （deny_unknown_fields + to_internal 目标解析，与启动加载同一口径）。
    #[test]
    fn test_validate_data_rejects_legacy_and_dead_forms() {
        let legacy_step_routes = json!({
            "name": "p",
            "loop_bodies": [
                { "id": "main", "steps": [
                    { "id": "post", "steps": [], "routes": [
                        { "when": "True", "then": { "next": "end" } }
                    ] }
                ] }
            ]
        });
        let legacy_body_exit_routes = json!({
            "name": "p",
            "loop_bodies": [
                { "id": "main", "steps": [], "exit_routes": [
                    { "when": "True", "then": { "next": "end" } }
                ] }
            ]
        });
        let legacy_body_loop_config = json!({
            "name": "p",
            "loop_bodies": [
                { "id": "main", "steps": [], "loop_config": { "enabled": true } }
            ]
        });
        let dead_then_object = json!({
            "name": "p",
            "loop_bodies": [
                { "id": "main", "steps": [
                    { "id": "post", "steps": [], "next": [
                        { "when": "True", "then": { "next": "end", "set": {} } }
                    ] }
                ] }
            ]
        });
        let dead_then_wait = json!({
            "name": "p",
            "loop_bodies": [
                { "id": "main", "steps": [
                    { "id": "post", "steps": [], "next": [{ "when": "True", "then": "wait" }] }
                ] }
            ]
        });
        let unknown_target = json!({
            "name": "p",
            "loop_bodies": [
                { "id": "main", "steps": [
                    { "id": "post", "steps": [], "next": [{ "when": "True", "then": "nowhere" }] }
                ] }
            ]
        });
        let missing_name = json!({ "loop_bodies": [] });

        for (name, bad) in [
            ("step_routes", &legacy_step_routes),
            ("body_exit_routes", &legacy_body_exit_routes),
            ("body_loop_config", &legacy_body_loop_config),
            ("then_object", &dead_then_object),
            ("then_wait", &dead_then_wait),
            ("unknown_target", &unknown_target),
            ("missing_name", &missing_name),
        ] {
            let err = validate_pipeline_config_data(bad)
                .err()
                .unwrap_or_else(|| panic!("{name} 应校验报错"));
            assert!(
                matches!(err, PipelineLoadError::InvalidConfig(_)),
                "{name}: 期望 InvalidConfig，实际 {err:?}"
            );
        }
    }

    // ── 覆盖率补测：加载降级/覆盖告警/错误显示/路径绑定 ──

    /// 同一 id 出现在两个 step 库文件 → 后加载覆盖先加载（文件名序），不报错
    ///（单文件冲突不阻断内核启动）。
    #[test]
    fn load_step_library_duplicate_id_overwrites_later_file() {
        let tmp = TempDir::new().unwrap();
        let root = tmp.path();
        let _guard = pin_tmp_user_space(root);
        fs::create_dir_all(root.join("steps")).unwrap();
        // 字典序 a.yaml < b.yaml → b 覆盖 a
        fs::write(
            root.join("steps/a.yaml"),
            "id: dup_step
steps:
  - file_read
",
        )
        .unwrap();
        fs::write(
            root.join("steps/b.yaml"),
            "id: dup_step
steps:
  - llm_core
",
        )
        .unwrap();

        let lib = load_step_library(root).expect("重复 id 不得报错（警告 + 覆盖）");
        assert_eq!(lib.steps.len(), 1, "同 id 只留一条");
        let step = lib.steps.get("dup_step").expect("id 应在库中");
        assert_eq!(
            step.steps,
            vec![agentos_core::types::StepItem::Bare("llm_core".to_string())],
            "后加载（b.yaml）必须覆盖先加载（a.yaml）"
        );
    }

    /// 库文件解析失败（坏 YAML）→ 致命 Err（启动期暴露坏配置，不跳过）。
    #[test]
    fn load_step_library_bad_yaml_is_fatal() {
        let tmp = TempDir::new().unwrap();
        let root = tmp.path();
        let _guard = pin_tmp_user_space(root);
        fs::create_dir_all(root.join("steps")).unwrap();
        fs::write(
            root.join("steps/broken.yaml"),
            "id: [unclosed
",
        )
        .unwrap();

        let err = load_step_library(root).expect_err("坏库文件必须致命");
        assert!(
            matches!(err, PipelineLoadError::ParseYaml(_, _)),
            "期望 ParseYaml，实际 {err:?}"
        );
        assert!(err.to_string().contains("解析 YAML"), "{err}");
    }

    /// 非 yaml/yml 文件与其他目录条目被跳过（只收 yaml/yml）。
    #[test]
    fn load_step_library_ignores_non_yaml_entries() {
        let tmp = TempDir::new().unwrap();
        let root = tmp.path();
        let _guard = pin_tmp_user_space(root);
        fs::create_dir_all(root.join("steps/subdir")).unwrap();
        fs::write(
            root.join("steps/readme.md"),
            "# 文档
",
        )
        .unwrap();
        fs::write(root.join("steps/data.json"), "{}").unwrap();
        fs::write(
            root.join("steps/ok.yml"),
            "id: yml_step
steps:
  - llm_core
",
        )
        .unwrap();

        let lib = load_step_library(root).expect("加载成功");
        assert_eq!(lib.steps.len(), 1, "只收 .yml：{:?}", lib.steps.keys());
        assert!(lib.steps.contains_key("yml_step"));
    }

    /// steps 路径存在但是**文件**（非目录）→ read_dir 报错 → ReadDir 致命。
    #[test]
    fn load_step_library_path_is_file_returns_read_dir_error() {
        let tmp = TempDir::new().unwrap();
        let root = tmp.path();
        let _guard = pin_tmp_user_space(root);
        fs::write(
            root.join("steps"),
            "not a dir
",
        )
        .unwrap();

        let err = load_step_library(root).expect_err("steps 是文件时必须报 ReadDir");
        assert!(
            matches!(err, PipelineLoadError::ReadDir(_, _)),
            "期望 ReadDir，实际 {err:?}"
        );
        assert!(err.to_string().contains("读取目录"), "{err}");
    }

    /// 管道配置路径存在但是目录 → read_to_string 报错 → ReadFile。
    #[test]
    fn load_pipeline_config_path_is_dir_returns_read_file_error() {
        let tmp = TempDir::new().unwrap();
        let root = tmp.path();
        let _guard = pin_tmp_user_space(root);
        fs::create_dir_all(root.join("pipelines/autonomous.yaml")).unwrap();

        let err = load_pipeline_config(root).expect_err("目录占位必须报 ReadFile");
        assert!(
            matches!(err, PipelineLoadError::ReadFile(_, _)),
            "期望 ReadFile，实际 {err:?}"
        );
        assert!(err.to_string().contains("读取文件"), "{err}");
    }

    /// hooks 变体同样走 ReadFile / ParseYaml 错误面（与主加载同源）。
    #[test]
    fn load_pipeline_with_hooks_error_faces_match_main_loader() {
        let tmp = TempDir::new().unwrap();
        let root = tmp.path();
        let _guard = pin_tmp_user_space(root);
        fs::create_dir_all(root.join("pipelines")).unwrap();
        fs::write(
            root.join("pipelines/autonomous.yaml"),
            "name: [broken
",
        )
        .unwrap();
        let err = load_pipeline_with_hooks(root).expect_err("坏 YAML 必须报解析错");
        assert!(
            matches!(err, PipelineLoadError::ParseYaml(_, _)),
            "实际 {err:?}"
        );

        // 目录占位 → ReadFile
        let tmp2 = TempDir::new().unwrap();
        fs::create_dir_all(tmp2.path().join("pipelines/autonomous.yaml")).unwrap();
        let err = load_pipeline_with_hooks(tmp2.path()).expect_err("目录占位报 ReadFile");
        assert!(
            matches!(err, PipelineLoadError::ReadFile(_, _)),
            "实际 {err:?}"
        );
    }

    /// `with_path` 只给语义错误（InvalidConfig）绑定路径；已带路径的错误原样透传。
    #[test]
    fn with_path_only_rewrites_invalid_config() {
        let bound = PipelineLoadError::InvalidConfig("bad target".to_string())
            .with_path(PathBuf::from("/x/y.yaml"));
        assert!(
            bound.to_string().contains("/x/y.yaml") && bound.to_string().contains("bad target"),
            "{bound}"
        );

        let already = PipelineLoadError::ParseYaml(PathBuf::from("/a.yaml"), "why".to_string())
            .with_path(PathBuf::from("/b.yaml"));
        assert_eq!(
            already.to_string(),
            "解析 YAML /a.yaml 失败: why",
            "已是带路径错误不得被改写"
        );

        let read = PipelineLoadError::ReadDir(PathBuf::from("/d"), "io".to_string())
            .with_path(PathBuf::from("/other"));
        assert!(
            read.to_string().contains("/d"),
            "ReadDir 路径保持原样: {read}"
        );
    }

    /// `PipelineLoadError` 四个变体的 Display 文案各自可读（错误出口一致性）。
    #[test]
    fn pipeline_load_error_display_all_variants() {
        assert_eq!(
            PipelineLoadError::ReadFile(PathBuf::from("a.yaml"), "boom".to_string()).to_string(),
            "读取文件 a.yaml 失败: boom"
        );
        assert_eq!(
            PipelineLoadError::ReadDir(PathBuf::from("d"), "boom".to_string()).to_string(),
            "读取目录 d 失败: boom"
        );
        assert_eq!(
            PipelineLoadError::ParseYaml(PathBuf::from("p.yaml"), "boom".to_string()).to_string(),
            "解析 YAML p.yaml 失败: boom"
        );
        assert_eq!(
            PipelineLoadError::InvalidConfig("x".to_string()).to_string(),
            "配置语义错误: x"
        );
        // Error trait 可用（可作 Box<dyn Error> 上报）
        let e: Box<dyn std::error::Error> =
            Box::new(PipelineLoadError::InvalidConfig("y".to_string()));
        assert!(e.to_string().contains("y"));
    }

    /// 循环体 exit_routes 的 Phase 目标存在 → 校验通过（与缺失用例成对）。
    #[test]
    fn validate_exit_route_phase_target_existing_passes() {
        let pipeline = PipelineConfig {
            name: "p".into(),
            loop_bodies: vec![
                LoopBody {
                    id: "main".into(),
                    steps: vec![],
                    while_cond: None,
                    exit_routes: vec![Route {
                        when: "True".into(),
                        then: RouteAction {
                            next: RouteNext::Phase("finish".into()),
                            set: HashMap::new(),
                        },
                    }],
                    run_on_error: false,
                },
                LoopBody {
                    id: "finish".into(),
                    steps: vec![],
                    while_cond: None,
                    exit_routes: vec![],
                    run_on_error: false,
                },
            ],
            checkpoint: Default::default(),
            initial_state: std::collections::HashMap::new(),
            max_rounds: None,
        };
        validate_no_name_conflicts(&pipeline, &StepLibrary::default(), &HashSet::new())
            .expect("Phase 目标存在应通过");
    }
}

/// checks 声明装载（钩子收敛终局，设计 §4.3）：body 级 checks 归一为
/// `(循环体 id, 声明列表)` + 顶层安全步骤集透传；hooks 键保留但非空即拒。
#[cfg(test)]
mod checks_wiring_tests {
    use super::*;

    #[test]
    fn body_checks_parsed_with_safety_locks() {
        let yaml = r#"
name: p
safety_locked_steps: [approve, evaluate]
loop_bodies:
  - id: main
    steps:
      - id: think
        steps: [{name: llm_step}]
      - id: act
        steps: [{name: tool_step}]
    checks:
      - at: "pre:act"
        then: "run:think"
      - at: "post:act"
        when: "act_done == true"
        then: terminate
"#;
        let file: PipelineFile = serde_yaml::from_str(yaml).expect("yaml 解析");
        let (config, checks) = file.to_internal_with_checks().expect("checks 归一");
        assert_eq!(config.loop_bodies.len(), 1);
        assert_eq!(checks.body_checks.len(), 1);
        assert_eq!(checks.body_checks[0].0, "main");
        assert_eq!(checks.body_checks[0].1.len(), 2);
        assert_eq!(checks.body_checks[0].1[0].at, "pre:act");
        assert_eq!(checks.body_checks[0].1[0].then, "run:think");
        assert_eq!(checks.body_checks[0].1[1].then, "terminate");
        assert_eq!(checks.safety_locked_steps, vec!["approve", "evaluate"]);
    }

    #[test]
    fn hooks_declaration_is_rejected_fail_visible() {
        let yaml = r#"
name: p
loop_bodies:
  - id: main
    hooks: [{on: turn/end, run: "node x.mjs"}]
    steps: []
"#;
        let file: PipelineFile = serde_yaml::from_str(yaml).expect("yaml 解析");
        let err = file.to_internal_with_checks().expect_err("hooks 应拒载");
        let msg = format!("{err}");
        assert!(msg.contains("hooks"), "err: {msg}");
        assert!(msg.contains("checks"), "err: {msg}");
    }
}
