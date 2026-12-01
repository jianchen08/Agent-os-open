/**
 * API端点常量定义
 *
 * 与后端API端点对齐，确保前后端一致性。
 *
 * 插件端点唯一真值源 = plugin.json http_endpoints 声明（生成物投影），
 * 本文件只 import 生成物投影（endpoints.generated.ts），不手写 /ext 字面量
 * （[来源: docs/decisions/2026-08-21-channel-api-retire-plugin-owned-http.md]）。
 */

import {
  AGENT_MANAGER_ENDPOINTS,
  APPROVAL_SERVICE_ENDPOINTS,
  COST_CONTROL_ENDPOINTS,
  EVALUATION_SERVICE_ENDPOINTS,
  HINDSIGHT_MEMORY_SERVICE_ENDPOINTS,
  LLM_SERVICE_ENDPOINTS,
  MONITORING_ENDPOINTS,
  TASK_SERVICE_ENDPOINTS,
  USER_ADMIN_ENDPOINTS,
} from '../services/api/endpoints.generated'
import { resolveApiBase } from '../services/shellApiBase'

/**
 * API基础URL（从环境变量读取，空值时使用相对路径由Vite代理转发；
 * 否则按连接基址优先级解析：用户设置 > 壳注入 ShellConfig.apiBase > 同源，
 * 见 services/shellApiBase 的 resolveApiBase）
 */
export const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || resolveApiBase()

/**
 * API端点路径（0.2 内核契约面）
 *
 * 两类真值源，漂移检测各有其闸：
 * - 内核自有 /api/v1/* 路由：字面量维护在本文件，与 kernel/crates/api/src/
 *   server.rs 的 axum 路由表对账（apiEndpoints.contract.test）；
 * - 插件 /ext/* 端点：一律 import endpoints.generated.ts 生成物投影，
 *   不手写字面量（[来源: docs/decisions/2026-08-21-channel-api-retire-plugin-owned-http.md]）。
 */
export const API_ENDPOINTS = {
  /** 认证 - 内核 /api/v1/auth/*（JWT 签发与刷新） */
  AUTH: {
    /** 登录 */
    LOGIN: '/api/v1/auth/login',
    /** 注册 */
    REGISTER: '/api/v1/auth/register',
    /** 刷新令牌 */
    REFRESH_TOKEN: '/api/v1/auth/refresh',
    /** 登出 */
    LOGOUT: '/api/v1/auth/logout',
    /** 获取当前用户信息 */
    ME: '/api/v1/auth/me',
    /** 修改口令 */
    CHANGE_PASSWORD: '/api/v1/auth/change-password',
  },
  /** 会话相关 - 对应后端 /api/v1/sessions/*（compat /threads 转正，见 task_kernel_cleanup_and_split 任务 2） */
  SESSIONS: {
    /** 获取会话列表 */
    LIST: '/api/v1/sessions',
    /** 创建会话 */
    CREATE: '/api/v1/sessions',
    /** 删除会话 */
    DELETE: (id: string) => `/api/v1/sessions/${id}`,
    /** 更新会话 - Requirements: 6.2 */
    UPDATE: (id: string) => `/api/v1/sessions/${id}`,
    /** 更新会话绑定的 Agent */
    UPDATE_AGENT: (id: string) => `/api/v1/sessions/${id}/agent`,
    /** 线程创建表单字段 schema（内核聚合 enabled 插件 contributes.thread_fields） */
    SCHEMA: '/api/v1/sessions/schema',
  },
  /** 管道相关 - 运行快照走内核 /api/v1/pipelines/runs（/api/v1/pipelines 为配置清单，勿混用） */
  PIPELINES: {
    /** 管道域根路径（runs/state/{id}/pending-inputs 等子资源由此派生，勿再字符串手术） */
    BASE: '/api/v1/pipelines',
    /** 管道运行快照列表（统一管道管理数据源） */
    RUNS: '/api/v1/pipelines/runs',
    /** 管道 state 摘要（内存常驻 + checkpoint 兜底；任务树迭代/阶段真值） */
    STATE: '/api/v1/pipelines/state',
    /** 管道插件清单（id/name/version/role/host_type，管道可视化编辑器的插件目录源） */
    CATALOG: '/api/v1/pipelines',
    /** 某管道的 pending 输入队列（FIFO，等待窗口内可改/删） */
    PENDING_INPUTS: (pipelineId: string) => `/api/v1/pipelines/${pipelineId}/pending-inputs`,
    /** 管道行管理动作（task_service 插件 pipelines 域端点；任务管理面板行级
     *  操作——会话管道等无任务面行的删除/暂停/恢复，任务行走 TASKS 既有键） */
    DELETE: (pipelineId: string) =>
      TASK_SERVICE_ENDPOINTS.pipeline_delete.replace('{pipeline_id}', pipelineId),
    PAUSE: (pipelineId: string) =>
      TASK_SERVICE_ENDPOINTS.pipeline_pause.replace('{pipeline_id}', pipelineId),
    RESUME: (pipelineId: string) =>
      TASK_SERVICE_ENDPOINTS.pipeline_resume.replace('{pipeline_id}', pipelineId),
    /** 单条 pending 输入 */
    PENDING_INPUT: (pipelineId: string, inputId: string) =>
      `/api/v1/pipelines/${pipelineId}/pending-inputs/${inputId}`,
  },
  /** 插件状态 - 内核 /api/v1/plugins（manifests 派生，含 enabled/config_files） */
  PLUGINS: {
    /** 插件状态列表 */
    LIST: '/api/v1/plugins',
    /** 契约状态面（ADR 2026-08-28：插件行内"已净化/工具被剔除"标示数据源） */
    CONTRACT_STATUS: '/api/v1/plugins/contract-status',
    /** 插件启停（PUT，重启后内核真正生效） */
    ENABLED: (pluginId: string) => `/api/v1/plugins/${pluginId}/enabled`,
    /** 反向依赖查询（ADR 2026-09-14 §2.4：卸载/禁用事前提醒数据源） */
    DEPENDENTS: (pluginId: string) => `/api/v1/plugins/${pluginId}/dependents`,
    /** 插件进程快照（只读，admin 鉴权；监控页「插件」tab 进程观测视图数据源） */
    HOSTS: '/api/v1/plugins/hosts',
  },
  /** 通用动作执行 - 内核 /api/v1/actions/execute（命令面板/快捷键/webview action 共用 transport） */
  ACTIONS: {
    EXECUTE: '/api/v1/actions/execute',
  },
  /** 系统级只读面（admin 鉴权） */
  SYSTEM: {
    /** 内核分配器统计快照（OS 口径内核进程自身 RSS；监控页全口径内存的内核段数据源） */
    MEMSTATS: '/api/v1/system/memstats',
  },
  /** 消息相关 - 对应后端 /api/v1/sessions/{id}/messages */
  MESSAGES: {
    /** 获取会话消息列表（从数据库ExecutionRecord表读取执行记录） */
    LIST: (sessionId: string) => `/api/v1/sessions/${sessionId}/messages`,
    /** 段清单（消息段模型：‹i/n› 多代切换与压缩原文，GET pipelines/{pipeline_id}/message-segments） */
    SEGMENTS_OF_PIPELINE: (pipelineId: string) => `/api/v1/pipelines/${pipelineId}/message-segments`,
    /** 单段详情（含成员引用列表全文解析，GET message-segments/{id}） */
    SEGMENT: (segmentId: string) => `/api/v1/message-segments/${segmentId}`,
  },
  /** 记忆管理相关 - hindsight_memory_service 插件端点（生成物投影，原 channel_api memory 域） */
  MEMORY: {
    /** 获取情景记忆列表 */
    EPISODES: HINDSIGHT_MEMORY_SERVICE_ENDPOINTS.memory_episodes_list,
    /** 获取语义记忆列表 */
    SEMANTIC: HINDSIGHT_MEMORY_SERVICE_ENDPOINTS.memory_semantic_list,
    /** 获取记忆统计 */
    STATS: HINDSIGHT_MEMORY_SERVICE_ENDPOINTS.memory_stats,
    /** 获取单条记忆详情 */
    ITEM: (id: string) =>
      HINDSIGHT_MEMORY_SERVICE_ENDPOINTS.memory_get.replace('{memory_id}', id),
    /** 删除单条记忆 */
    DELETE: (id: string) =>
      HINDSIGHT_MEMORY_SERVICE_ENDPOINTS.memory_delete.replace('{memory_id}', id),
  },
  /** Agent配置相关 - agent_manager 插件端点（生成物投影） */
  AGENTS: {
    /** 获取Agent配置列表 */
    LIST: AGENT_MANAGER_ENDPOINTS.agent_manager_list,
    /** Agent 配置字段 Schema（表单驱动，返回 { fields: UIInputFormField[] }） */
    SCHEMA: AGENT_MANAGER_ENDPOINTS.agent_manager_schema,
    /** 读写 Agent 配置 yaml 原文（PUT 写回前后端自动备份 + If-Match 乐观锁） */
    CONFIG: (id: string) => AGENT_MANAGER_ENDPOINTS.agent_manager_get_config.replace('{id}', id),
    /** Agent 组装预览（prompt_build prompt.preview 服务透传：system_message + 动态变量消息） */
    PROMPT_PREVIEW: (id: string) =>
      AGENT_MANAGER_ENDPOINTS.agent_manager_prompt_preview.replace('{id}', id),
  },
  /** 配置管理相关 - llm_service/cost_control 插件端点（生成物投影，原 channel_api config 域）。
   *  2026-09-28 批次 A1：llm.yaml 文件 IO 端点退役——读写走内核单一配置面
   *  PLUGIN_CONFIG.FILE('llm_service','llm')，key 走 PLUGIN_CONFIG.USER_ENV。 */
  CONFIG: {
    /** 获取 litellm 支持的提供者类型清单（随 litellm 升级自动更新） */
    LLM_PROVIDER_TYPES: LLM_SERVICE_ENDPOINTS.config_llm_provider_types_get,
    /** LLM 配置面预置声明（provider 分组/常用类型/思考强度白名单，插件下发） */
    LLM_PRESETS: LLM_SERVICE_ENDPOINTS.config_llm_presets_get,
    /** 当前模型生效的思考参数组选项（厂商级映射优先、模型级补位，聊天页选择器真值源） */
    LLM_THINKING_LEVELS: LLM_SERVICE_ENDPOINTS.config_llm_thinking_levels,
    /** 从提供商 API 实时拉取可用模型（需先配置 Key） */
    LLM_REMOTE_MODELS: (providerId: string) =>
      LLM_SERVICE_ENDPOINTS.config_llm_providers_remote_models_get.replace('{provider_id}', providerId),
    /** 获取成本控制配置 */
    COST_CONTROL_GET: COST_CONTROL_ENDPOINTS.cost_config_file_get,
    /** 更新成本控制配置 */
    COST_CONTROL_UPDATE: COST_CONTROL_ENDPOINTS.cost_config_file_put,
    /** 管道配置（P7 内核专用端点，config_service denylist 含 pipelines，不走 generic） */
    PIPELINE_GET: (name: string) => `/api/v1/config/pipelines/${name}`,
    PIPELINE_UPDATE: (name: string) => `/api/v1/config/pipelines/${name}`,
  },
  /** 工具相关 - 对应后端 GET /api/v1/tools 列表端点（其余 {id} CRUD 端点后端不存在，2026-08 已连同服务层函数清理） */
  TOOLS: {
    /** 获取工具列表 */
    LIST: '/api/v1/tools',
  },
  /** 评估指标 - evaluation_service 插件端点（生成物投影，已从内核 compat_routes 迁出）。
   *  指标定义读 evaluation 插件 config_files（config/evaluation/evaluation_metrics.yaml 唯一真相源）。 */
  EVALUATION: {
    /** 获取评估指标列表 */
    METRICS: EVALUATION_SERVICE_ENDPOINTS.metrics_list,
    /** 获取单个评估指标 */
    METRIC: (id: string) => EVALUATION_SERVICE_ENDPOINTS.metric_detail.replace('{metric_id}', id),
  },
  /** 用户管理相关 - user_admin 插件端点（生成物投影，原 channel_api users 域，管理员专用） */
  USERS: {
    /** 获取用户列表（用户管理页已 widget 化，统计/启停经声明行操作与数据源直连端点） */
    LIST: USER_ADMIN_ENDPOINTS.users,
  },
  /** 监控相关 - monitoring 插件端点（生成物投影，已从内核 compat_routes 迁出） */
  MONITORING: {
    /** 获取任务列表 */
    TASK_LIST: MONITORING_ENDPOINTS.mon_tasks,
    /** 插件运行态表（进程观测卡片的 join 源：上次崩溃时间戳） */
    PLUGIN_RUNTIME: MONITORING_ENDPOINTS.mon_plugins_runtime,
  },
  /** 任务管理 - task_service 插件端点（生成物投影，原 channel_api tasks 域；内核 /api/v1/tasks 无路由） */
  TASKS: {
    /** 获取任务列表 */
    LIST: TASK_SERVICE_ENDPOINTS.tasks_list,
    /** 创建任务 */
    CREATE: TASK_SERVICE_ENDPOINTS.tasks_create,
    /** 手动创建根任务（用户以 L1 身份发起，为 L2+ 提供 task 上下文） */
    CREATE_ROOT: TASK_SERVICE_ENDPOINTS.tasks_create_root,
    /** 获取任务详情 */
    GET: (id: string) => TASK_SERVICE_ENDPOINTS.task_get.replace('{task_id}', id),
    /** 更新任务 */
    UPDATE: (id: string) => TASK_SERVICE_ENDPOINTS.task_update.replace('{task_id}', id),
    /** 删除任务 */
    DELETE: (id: string) => TASK_SERVICE_ENDPOINTS.task_delete.replace('{task_id}', id),
    /** 暂停任务（级联子任务） */
    PAUSE: (id: string) => TASK_SERVICE_ENDPOINTS.task_pause.replace('{task_id}', id),
    /** 恢复任务（级联子任务） */
    RESUME: (id: string) => TASK_SERVICE_ENDPOINTS.task_resume.replace('{task_id}', id),
    /** 取消任务 */
    CANCEL: (id: string) => TASK_SERVICE_ENDPOINTS.task_cancel.replace('{task_id}', id),
  },
  /** 长期任务相关 - task_service 插件端点（projects 域，对齐容器任务） */
  PROJECTS: {
    /** 获取长期任务列表 */
    LIST: TASK_SERVICE_ENDPOINTS.projects_list,
    /** 创建长期任务 */
    CREATE: TASK_SERVICE_ENDPOINTS.projects_create,
    /** 获取长期任务详情 */
    GET: (id: string) => TASK_SERVICE_ENDPOINTS.project_get.replace('{project_id}', id),
    /** 删除长期任务 */
    DELETE: (id: string) => TASK_SERVICE_ENDPOINTS.project_delete.replace('{project_id}', id),
  },
  /** 任务验收标准评估相关 - task_service 插件端点 */
  TASK_EVALUATION: {
    /** 获取任务所有验收标准 */
    LIST: (taskId: string) =>
      TASK_SERVICE_ENDPOINTS.task_ac_list.replace('{task_id}', taskId),
    /** 评估单个验收标准 */
    EVALUATE: (taskId: string, acId: string) =>
      TASK_SERVICE_ENDPOINTS.task_ac_evaluate
        .replace('{task_id}', taskId)
        .replace('{ac_id}', acId),
    /** 评估所有验收标准 */
    EVALUATE_ALL: (taskId: string) =>
      TASK_SERVICE_ENDPOINTS.task_ac_evaluate_all.replace('{task_id}', taskId),
    /** 获取验收标准评估结果 */
    GET_RESULT: (taskId: string, acId: string) =>
      TASK_SERVICE_ENDPOINTS.task_ac_result
        .replace('{task_id}', taskId)
        .replace('{ac_id}', acId),
  },
  /** 成本控制相关 - cost_control 插件端点（生成物投影，已从内核 compat_routes 迁出） */
  COST_CONTROL: {
    /** 获取预算状态 */
    BUDGET_STATUS: COST_CONTROL_ENDPOINTS.cost_budget_status,
    /** 获取使用统计 */
    USAGE_STATISTICS: COST_CONTROL_ENDPOINTS.cost_usage_statistics,
    /** 获取成本配置 */
    CONFIG: COST_CONTROL_ENDPOINTS.cost_config,
    /** 获取成本报表 */
    REPORT: COST_CONTROL_ENDPOINTS.cost_report,
    /** 重置预算 */
    BUDGET_RESET: COST_CONTROL_ENDPOINTS.cost_budget_reset,
  },
  /** Schema 聚合相关 - 对应后端 /api/v1/schema 端点（聚合 agents/pipelines/tools/ui_schema） */
  SCHEMA: {
    /** 获取聚合 Schema（含插件 ui_schema 声明） */
    GET: '/api/v1/schema',
  },
  /** 插件配置相关 - 对应后端 /api/v1/plugins/{id}/config/{file_id} 端点（ADR §4.3） */
  PLUGIN_CONFIG: {
    /** 取/存某个插件的某个配置文件；需填充 pluginId 与 fileId */
    FILE: (pluginId: string, fileId: string) => `/api/v1/plugins/${pluginId}/config/${fileId}`,
    /** 通用用户空间 .env 读写（2026-09-28 批次 A2：动态 provider key 等变量面） */
    USER_ENV: '/api/v1/config/env',
  },
  /** 人类交互相关 - approval_service 插件端点（生成物投影，原 channel_api interaction 域） */
  INTERACTION: {
    SUBMIT_RESPONSE: APPROVAL_SERVICE_ENDPOINTS.interaction_response,
    APPROVE: (requestId: string) =>
      APPROVAL_SERVICE_ENDPOINTS.interaction_approve.replace('{request_id}', requestId),
    DENY: (requestId: string) =>
      APPROVAL_SERVICE_ENDPOINTS.interaction_deny.replace('{request_id}', requestId),
    CANCEL: (requestId: string) =>
      APPROVAL_SERVICE_ENDPOINTS.interaction_cancel.replace('{request_id}', requestId),
    VIEWED: (requestId: string) =>
      APPROVAL_SERVICE_ENDPOINTS.interaction_viewed.replace('{request_id}', requestId),
    PENDING: APPROVAL_SERVICE_ENDPOINTS.interaction_pending,
    /** 审批 inbox 聚合读面（审批非阻塞 M1 端点；M2a 前端存量对账数据源） */
    INBOX: APPROVAL_SERVICE_ENDPOINTS.approval_inbox,
    GET: (requestId: string) =>
      APPROVAL_SERVICE_ENDPOINTS.interaction_get.replace('{request_id}', requestId),
  },
  /** 知识库相关 - hindsight_memory_service 插件端点（生成物投影，原 channel_api knowledge-base 域） */
  KNOWLEDGE_BASE: {
    /** 获取知识库列表 */
    LIST: HINDSIGHT_MEMORY_SERVICE_ENDPOINTS.kb_list,
    /** 获取知识库统计 */
    STATS: HINDSIGHT_MEMORY_SERVICE_ENDPOINTS.kb_stats,
    /** 上传文件 */
    UPLOAD: HINDSIGHT_MEMORY_SERVICE_ENDPOINTS.kb_upload,
    /** 获取知识库详情 */
    GET: (id: string) =>
      HINDSIGHT_MEMORY_SERVICE_ENDPOINTS.kb_item_get.replace('{item_id}', id),
    /** 删除知识库 */
    DELETE: (id: string) =>
      HINDSIGHT_MEMORY_SERVICE_ENDPOINTS.kb_item_delete.replace('{item_id}', id),
    /** 检查知识库 */
    CHECK: HINDSIGHT_MEMORY_SERVICE_ENDPOINTS.kb_check,
    /** 获取标签列表 */
    TAGS: HINDSIGHT_MEMORY_SERVICE_ENDPOINTS.kb_tags,
  },
  /** 全局搜索相关 - monitoring 插件端点（搜内核 messages/pipeline-state） */
  SEARCH: {
    /** 统一搜索（会话 + 消息），参数 q/type/limit */
    GLOBAL: MONITORING_ENDPOINTS.mon_search_global,
  },
} as const

/**
 * API请求超时时间（毫秒）
 */
export const API_TIMEOUT = 30000

/**
 * 登录请求超时时间（毫秒）
 *
 * 登录是「用户点一次必须进得去」的动作，容错要求与普通请求不同：内核 HTTP 面
 * 在启动装配/繁忙期会整体停顿（实测单次 25s、≥60s 零字节，非停顿期亚毫秒-
 * 毫秒级），通用 30s 超时落在停顿窗口内必然失败（用户实测：表单卡「登录中...」
 * → 30s net::ERR_ABORTED）。此处单独放宽到 120s 覆盖实测停顿上限，其余端点
 * 仍用 API_TIMEOUT——不给全局超时放水，只给这把唯一的进门钥匙留等待余量。
 */
export const AUTH_LOGIN_TIMEOUT = 120000
