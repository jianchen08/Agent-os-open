/**
 * queryKey 单一真值源
 *
 * 所有 useQuery / fetchQuery / invalidateQueries 的 key 必须从这里取，
 * 禁止在调用点手写数组字面量（防止同数据异 key 导致缓存失效与重复请求）。
 * 带参 key 用工厂函数（参数进 key，参数变 = 缓存条目变）。
 */

import type { MirrorTable } from '@/services/api/syncMirror'

export const queryKeys = {
  /** 会话列表（GET /sessions?session_type=main_pipeline） */
  sessions: ['sessions'] as const,
  /** 本机同步状态（GET /ext/sync_agent/status，本机地盘身份） */
  syncAgentStatus: ['sync-agent-status'] as const,
  /** 地盘可达性：云端权威设备注册表透传（GET /ext/sync_agent/relay/devices，R30） */
  relayDevices: ['relay-devices'] as const,
  /** 注册表设备实测探活（POST /ext/sync_agent/probe，按设备 id 集分条缓存） */
  deviceProbes: (deviceIds: string[]) => ['device-probes', [...deviceIds].sort()] as const,
  /** 只读镜像记录（GET /ext/sync_agent/mirror/records，按表分条缓存） */
  syncMirrorRecords: (table: MirrorTable) =>
    ['sync-mirror-records', table] as const,
  /** agent 列表（GET /ext/agent_manager/agents） */
  agents: ['agents'] as const,
  /** agent 管理页列表（AgentManagerPage，按搜索词分条；与全量 agents 缓存隔离） */
  agentsManager: (search: string) => ['agents', 'manager', search] as const,
  /** 聚合 schema（agents/pipelines/tools/routes/plugin_configs/plugin_contributes） */
  schema: ['schema'] as const,
  /** 插件列表（状态+能力面组合） */
  plugins: ['plugins'] as const,
  /** 插件进程观测快照（GET /api/v1/plugins/hosts，监控页「插件」tab） */
  pluginHosts: ['plugin-hosts'] as const,
  /** 插件运行态表行（GET /ext/monitoring/plugins，进程观测卡片 join 源） */
  pluginRuntime: ['plugin-runtime'] as const,
  /** 内核 memstats 快照（GET /api/v1/system/memstats，全口径内存内核段） */
  kernelMemStats: ['kernel-memstats'] as const,
  /** 应用壳进程树内存指标（Electron IPC app:metrics，全口径内存应用壳段） */
  appMetrics: ['app-metrics'] as const,
  /** 单条管道配置（按配置名分条缓存） */
  pipelineConfig: (name: string) => ['pipeline-config', name] as const,
  /** LLM 服务配置 */
  llmConfig: ['llm-config'] as const,
  /** LLM 配置面预置声明（provider 分组/常用类型/思考强度白名单，插件下发） */
  llmPresets: ['llm-presets'] as const,
  /** 调试中心：任务列表 */
  debugTasks: ['debug', 'tasks'] as const,
  /** 调试中心：会话列表 */
  debugSessions: ['debug', 'sessions'] as const,
  /** 调试中心：执行记录（按会话分条） */
  executionRecords: (sessionId?: string) => ['debug', 'execution-records', sessionId ?? 'all'] as const,
  /** 调试中心：执行记录全部分条的前缀（清空全部后批量失效用） */
  executionRecordsPrefix: ['debug', 'execution-records'] as const,
  /** 调试中心：管道诊断（trace 时间线 / state 全字段，按管道分条） */
  pipelineTraces: (pipelineId: string) => ['debug', 'pipeline-traces', pipelineId] as const,
  pipelineStateFull: (pipelineId: string) => ['debug', 'pipeline-state', pipelineId] as const,
  pipelineTracesPrefix: ['debug', 'pipeline-traces'] as const,
  pipelineStateFullPrefix: ['debug', 'pipeline-state'] as const,
  /** 调试中心：LLM 请求诊断列表（按页分条） */
  llmPayloadDiag: (page: number) => ['debug', 'llm-payload', page] as const,
  /** 调试中心：LLM 请求诊断全部分条的前缀（清空全部后批量失效用） */
  llmPayloadDiagPrefix: ['debug', 'llm-payload'] as const,
  /** 调试中心：诊断开关（settings.yaml diagnostics 段） */
  diagnosticsSettings: ['debug', 'diagnostics-settings'] as const,
  /** 调试中心：评估指标 */
  evaluationMetrics: ['debug', 'evaluation-metrics'] as const,
  /** 调试中心：用户列表 */
  debugUsers: ['debug', 'users'] as const,
  /** 管理端：数据库表列表 */
  dbTables: ['debug', 'db-tables'] as const,
  /** 记忆：episodes 分页（页码进 key） */
  memoryEpisodes: (page: number) => ['memory', 'episodes', page] as const,
  /** 记忆：episodes 全部分页的前缀（单条删除后批量失效用） */
  memoryEpisodesPrefix: ['memory', 'episodes'] as const,
  /** 记忆：统计 */
  memoryStats: ['memory', 'stats'] as const,
  /** 知识库：文件列表 */
  kbFiles: ['knowledge-base', 'files'] as const,
  /** 长期任务列表（GET /ext/task_service/tasks，客户端过滤 long-term 标签） */
  longTermTasks: ['long-term-tasks'] as const,
  /** 管道管理面板全量任务列表（GET /ext/task_service/tasks 全量不过滤，任务节点/任务管道判定权威源） */
  pipelineAllTasks: ['pipeline-all-tasks'] as const,
  /** 管道 runs 快照（GET /api/v1/pipelines/runs） */
  pipelineRuns: ['pipeline-runs'] as const,
  /** 管道 states 快照（GET /api/v1/pipelines/state；FE-10：缓存只落白名单投影） */
  pipelineStates: ['pipeline-states'] as const,
  /** 单管道全量 state 行（详情展开按 ids= 点拉；FE-10：错误长文不常驻索引） */
  pipelineStateDetail: (pipelineId: string) => ['pipeline-states', 'detail', pipelineId] as const,
  /** 详情点拉分条的前缀（持久化排除名单用） */
  pipelineStateDetailPrefix: ['pipeline-states', 'detail'] as const,
  /** 项目登记列表（GET /ext/task_service/projects，项目=文件夹+登记行） */
  projectsRegistry: ['projects', 'registry'] as const,
  /** 项目登记 key 前缀（登记写操作后批量失效用） */
  projectsPrefix: ['projects'] as const,
  /** 模式声明面 registry（GET /ext/agent_manager/modes，mode.yaml 单一真值聚合） */
  modesRegistry: ['modes-registry'] as const,
  /** 呈现档案（模式包卡，按 agentId 分条；前缀无呈现数据端点的
   *  agent 走 agents 注册表，不入此缓存） */
  presenterProfile: (agentId: string) => ['presenterProfiles', agentId] as const,
} as const
