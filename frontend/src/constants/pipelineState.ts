/**
 * 管道状态索引白名单（FE-10）：常驻内存的 state 投影只保留这些键。
 *
 * 13 键 = 始终可见界面的消费面（标题/运行态/任务/工作区/agent 坐标）；错误
 * 正文与 LLM 观测字段不进索引，由单管道详情点拉承接。内核 `fields=` 参数
 * 落地后本清单即请求参数位：键集必须全部在出口声明内（内核基线键 ∪ 当前
 * 启用插件 export_fields），缺一即整请求 400——声明方插件缺席时请求侧自动
 * 降级为全量 compact（见 usePipelineRunsQuery 的 statesFieldsRejected）。
 *
 * 放 constants 而非 API 模块：消费方（hooks/组件）与测试的模块 mock 面不应
 * 因一份静态键表而扩大。
 */
export const PIPELINE_STATE_INDEX_KEYS = [
  'title',
  'run_status',
  'ended',
  'current_phase',
  'message_count',
  'task.status',
  'mode',
  'lineage.origin_session_id',
  'task.ws_meta',
  'ws_meta',
  'workspace',
  'agent.id',
  'task.failure_class',
] as const
