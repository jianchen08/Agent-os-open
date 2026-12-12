/**
 * 管道运行注册表 query（服务端状态 query 化）
 *
 * runs/states 数据唯一真值源 = TanStack Query 缓存：
 * - queryKeys.pipelineRuns（GET /api/v1/pipelines/runs，同管道多条 run 去重取最新）
 * - queryKeys.pipelineStates（GET /api/v1/pipelines/state；FE-10 索引化：
 *   白名单投影行，pipeline_id → PipelineStateIndexEntry）
 *
 * 轮询语义（替代原 pipelineRegistryStore.startAutoRefresh 的 30s setInterval）：
 * - refetchInterval: 30_000 —— 兜底对账频率与旧实现一致
 * - refetchOnWindowFocus 全局关闭：焦点/可见性事件噪声大
 *   （最大化、切全屏均触发），新鲜度由 30s 轮询 + WS 事件 invalidate 承担
 * - 页面隐藏自动暂停轮询（refetchIntervalInBackground 默认 false）
 *
 * 组件消费走 usePipelineRunsQuery / usePipelineStatesQuery；非组件代码
 * （WS 事件 handler / store 编排 action）读写走 readXxx / updateXxxCache /
 * invalidateXxx——用全局 queryClient 单例，不 new QueryClient。
 *
 * runs 与 states 各自独立 query：states 拉取失败不影响 runs（天然降级，
 * 等价旧 fetch 的 statesError 留痕语义，错误信息由 statesQuery.error 暴露）。
 */

import { useQuery } from '@tanstack/react-query'
import { PIPELINE_STATE_INDEX_KEYS } from '@/constants/pipelineState'
import {
  fetchPipelineStates,
  fetchPipelineRuns,
  PIPELINE_RUNS_MAX_LIMIT,
  projectStatesIndex,
  type PipelineStateIndexEntry,
  type PipelineStateInfo,
  type PipelineStatesResponse,
} from '@/services/api/pipelines'
import { queryClient } from '@/services/query/queryClient'
import { queryKeys } from '@/services/query/queryKeys'
import { loggers } from '@/utils/logger'
import type { PipelineRunInfo } from '@/types/pipeline'

/** 管道快照兜底轮询间隔（ms）：runs 快照与旧 pipelineRegistryStore 一致 */
const PIPELINE_REGISTRY_REFRESH_INTERVAL = 30_000

/** 运行条目 key：pipeline_id 优先，缺失回退 run_id（原 registry 同款） */
function entryKey(item: PipelineRunInfo): string {
  return item.pipeline_id || item.run_id
}

/** runs 数组 → 注册表 Record：同管道多条 run 取开始时间最新的一条 */
export function mapRunsToRecord(items: PipelineRunInfo[]): Record<string, PipelineRunInfo> {
  const next: Record<string, PipelineRunInfo> = {}
  for (const item of items) {
    const key = entryKey(item)
    const existing = next[key]
    if (!existing || item.started_at >= existing.started_at) {
      next[key] = item
    }
  }
  return next
}

/** queryFn：拉取 runs 快照并归并（原 registry fetch 的 runs 侧逻辑）——按服务端
 *  上限取（固定 100 时窗口外的管道在面板上被当成会话管道渲染） */
async function fetchRunsForQuery(): Promise<Record<string, PipelineRunInfo>> {
  const items = await fetchPipelineRuns({ limit: PIPELINE_RUNS_MAX_LIMIT })
  return mapRunsToRecord(items)
}

/** 在途 states 请求的取消句柄 */
let inflightStatesAbort: AbortController | null = null

/**
 * states 增量同步规划器（FP-PSLIST / FE-7）：上次全量时刻 + 响应级 server_time
 * 锚。
 * - 全部请求带 view=compact（四详情大字段前端零具名消费，WP-G P11）；
 * - 上次全量后未出增量窗口的请求带 updated_since 锚，只取有更新的管道，调用侧
 *   按「增量覆盖、未命中保留」合并；窗口外自动转全量——删除自纠正依赖全量
 *   快照对账，重同步延迟 ≤ 一个窗口（本客户端的用户删除另有定点缓存清除，
 *   即时生效）；
 * - 窗口 ≥ 兜底间隔（FE-10：兜底 5min、窗口 10min）——窗口内兜底/事件重拉都是
 *   增量（只拉有更新的管道），全量对账至多 10min 一次；
 * - 登出/切户换账户后锚跨账户无意义，cacheBoundary 调 resetPipelineStatesSync。
 */
const STATES_INCREMENTAL_WINDOW_MS = 10 * 60_000

export interface StatesSyncPlanner {
  /** 依据当前时刻决定本请求形态与查询参数 */
  plan: (now: number) => { incremental: boolean; params: Record<string, string> }
  /** 响应回来后提交：全量刷新窗口起点，锚随响应级 server_time 前进 */
  commit: (serverTime: string | null | undefined, incremental: boolean, now: number) => void
  reset: () => void
}

export function createStatesSyncPlanner(windowMs: number = STATES_INCREMENTAL_WINDOW_MS): StatesSyncPlanner {
  let lastFullSyncAt = 0
  let anchor: string | null = null
  return {
    plan(now) {
      const incremental = anchor !== null && now - lastFullSyncAt < windowMs
      const params: Record<string, string> = { view: 'compact' }
      if (incremental && anchor !== null) params.updated_since = anchor
      return { incremental, params }
    },
    commit(serverTime, incremental, now) {
      if (!incremental) lastFullSyncAt = now
      if (serverTime) anchor = serverTime
    },
    reset() {
      lastFullSyncAt = 0
      anchor = null
    },
  }
}

const statesSyncPlanner = createStatesSyncPlanner()

/** 登出/切户后调用：增量锚跨账户无意义，重置回全量；fields= 降级开关随会话
 *  一起复位（新会话重新探测内核能力——降级内核若已恢复声明方，fields 恢复） */
export function resetPipelineStatesSync(): void {
  statesSyncPlanner.reset()
  statesFieldsRejected = false
}

/** 事件点拉集（FE-10）：cost_update / run_failed 携带的管道坐标在事件门触发时
 *  并入 queryFn 请求参数（ids= 点拉变更管道，未变更行不重拉）；空集 → 走
 *  planner 增量/全量。点拉不推进增量锚：锚的语义是「已对账覆盖到的时刻」，
 *  点拉只覆盖命中管道，推进锚会让其余管道在窗口内的变更漏出后续增量（重叠行
 *  由增量合并幂等覆盖，代价可忽略）。 */
let pendingStatesPointPullIds: string[] = []

function takeStatesPointPullIds(): string[] {
  if (pendingStatesPointPullIds.length === 0) return []
  const ids = [...new Set(pendingStatesPointPullIds)]
  pendingStatesPointPullIds = []
  return ids
}

/** 增量合并语义：增量响应只覆盖有更新的管道（未命中的未变更条目保留缓存）；
 *  全量响应整表替换（删除自纠正）。纯函数，测试直驳。 */
export function mergeStatesRecord(
  prev: Record<string, PipelineStateIndexEntry> | undefined,
  mapped: Record<string, PipelineStateIndexEntry>,
  incremental: boolean,
): Record<string, PipelineStateIndexEntry> {
  if (!incremental || !prev) return mapped
  return { ...prev, ...mapped }
}

/** 索引取数字段白名单（FP-PSLIST AC-5 `fields=`）：常驻键集在传输面成立——
 *  响应只出口白名单键（真实数据 354 管道约 115 KB，全量 compact 约 381 KB），
 *  客户端投影退化为幂等二次收窄。向后兼容：旧内核的查询结构体没有 fields
 *  字段，axum Query 对未知参数静默忽略 → 返回全量形态，投影照旧（请求不 400）。
 *  键集全部在出口声明内（基线键 + tasks/workspace/workspace_lifecycle/
 *  mode_material_inject/llm_core export_fields），缺一即内核 400——键集增删
 *  必须与出口声明同步。 */
const STATES_INDEX_FIELDS = PIPELINE_STATE_INDEX_KEYS.join(',')

/** fields= 降级开关（会话级）：内核对出口键集外的 fields 键**整请求 400**（出口
 *  键集 = 内核基线 ∪ 当前启用插件 export_fields 并集，随插件停用/未装/装载失败
 *  动态收缩）——声明方缺席时同参去 fields 降级重发一次（全量 compact + 客户端
 *  投影幂等），本会话后续请求不再带 fields=（warn 留痕一次）。页面刷新（内核
 *  升级/插件恢复）即复位重试 fields。 */
let statesFieldsRejected = false

/** 内核 400（fields 出口键集校验拒收）识别：仅按响应状态判定（fetchPipelineStates
 *  请求级已关自动重试，错误原样上抛；结构化读取避免引入 axios 依赖面） */
function isBadRequest(err: unknown): boolean {
  if (typeof err !== 'object' || err === null) return false
  return (err as { response?: { status?: number } }).response?.status === 400
}

/** queryFn：拉取 states 摘要并投影成索引行落缓存（FE-10：常驻内存只有白名单
 *  字段；compact + fields= 双重收窄 + 窗口内增量合并；失败由 query error 态
 *  承载，不影响 runs） */
async function fetchStatesForQuery(): Promise<Record<string, PipelineStateIndexEntry>> {
  const controller = new AbortController()
  // 新一次拉取起跑即取消上一次在途：query 层只在弃置旧在途后才起跑新的，
  // 旧请求必须真取消，否则被弃置的那条仍在内核侧算完。
  inflightStatesAbort?.abort()
  inflightStatesAbort = controller
  try {
    const now = Date.now()
    const pointIds = takeStatesPointPullIds()
    const fieldsParam = statesFieldsRejected ? undefined : STATES_INDEX_FIELDS
    let plan: { incremental: boolean; params: Record<string, string> }
    if (pointIds.length > 0) {
      plan = {
        incremental: true,
        params: {
          view: 'compact',
          ...(fieldsParam ? { fields: fieldsParam } : {}),
          ids: pointIds.join(','),
        },
      }
    } else {
      const { incremental, params } = statesSyncPlanner.plan(now)
      plan = {
        incremental,
        params: fieldsParam ? { ...params, fields: fieldsParam } : { ...params },
      }
    }
    let response: PipelineStatesResponse
    try {
      response = await fetchPipelineStates({ signal: controller.signal, params: plan.params })
    } catch (err) {
      if (plan.params.fields === undefined || !isBadRequest(err)) throw err
      // 声明方插件缺席（出口键集收缩）：同参去 fields 降级重发一次，本会话
      // 后续请求不再带 fields=（全量 compact + 客户端投影幂等，键缺席语义与
      // 改造前一致——响应少一键、界面照常）
      statesFieldsRejected = true
      loggers.performance.warn(
        '[pipeline-states] fields= 被内核拒收（出口键集缺席），降级为全量 compact + 客户端投影',
      )
      const degraded = { ...plan.params }
      delete degraded.fields
      response = await fetchPipelineStates({ signal: controller.signal, params: degraded })
    }
    // 点拉不推进锚（见 pendingStatesPointPullIds 注）
    if (pointIds.length === 0) statesSyncPlanner.commit(response.server_time, plan.incremental, now)
    const projected = projectStatesIndex(response.items ?? [])
    const prev = queryClient.getQueryData<Record<string, PipelineStateIndexEntry>>(queryKeys.pipelineStates)
    return mergeStatesRecord(prev, projected, plan.incremental)
  } finally {
    if (inflightStatesAbort === controller) inflightStatesAbort = null
  }
}

/** 管道 runs/states query：挂载即拉取 + 30s 兜底轮询；
 *  refetchInterval 可传 false 由调用方按面板可见性冻结轮询（离屏暂停），
 *  缺省保持原 30s 行为（ChatContainer 等其他消费方不受影响） */
export function usePipelineRunsQuery(
  refetchInterval: number | false = PIPELINE_REGISTRY_REFRESH_INTERVAL,
) {
  return useQuery({
    queryKey: queryKeys.pipelineRuns,
    queryFn: fetchRunsForQuery,
    refetchInterval,
  })
}

/** 管道 states 索引 query：挂载即拉取 + 兜底轮询（FE-10 索引化：缓存只落白名单
 *  投影，新鲜度由状态变更事件失效化承担）。
 *  ⚠ 应用内调用方一律显式传 PIPELINE_STATES_FALLBACK_INTERVAL（5min 兜底）或
 *  false——应用层不再有 30s states 轮询；本参缺省 30s 仅为既有轮询契约测试
 *  （pollingContract）钉值保留，新调用点禁用缺省值。 */
export function usePipelineStatesQuery(
  refetchInterval: number | false = PIPELINE_REGISTRY_REFRESH_INTERVAL,
) {
  return useQuery({
    queryKey: queryKeys.pipelineStates,
    queryFn: fetchStatesForQuery,
    refetchInterval,
  })
}

/** 非组件环境读当前缓存的 runs 注册表（无缓存返回空对象，调用方无需空值分支） */
export function readPipelineRuns(): Record<string, PipelineRunInfo> {
  return queryClient.getQueryData<Record<string, PipelineRunInfo>>(queryKeys.pipelineRuns) ?? {}
}

/** 非组件环境读当前缓存的 states 索引（无缓存返回空对象；审批来源行管道标题、
 *  模式自动弹面板用） */
export function readPipelineStates(): Record<string, PipelineStateIndexEntry> {
  return queryClient.getQueryData<Record<string, PipelineStateIndexEntry>>(queryKeys.pipelineStates) ?? {}
}

/** 详情按需点拉（FE-10 AC-C）：错误长文（raw_error 全文 / run.plugin_errors /
 *  task.failure_reason）等非白名单字段不进常驻索引，详情展开时按 ids= 点拉
 *  单管道全量（compact）行，独立键缓存（gcTime 兜底回收）。刻意不带 fields=
 *  ——它要的正是白名单外正文键；compact 只剔 task.description /
 *  task.eval_summary / evaluation / evaluation_history 四详情键，与上述键无
 *  交（测试断言锁死）。单管道点拉是轻端点，query 层同键去重已防并发，无需
 *  在途取消句柄。 */
async function fetchPipelineStateDetail(pipelineId: string): Promise<PipelineStateInfo | undefined> {
  const response = await fetchPipelineStates({ params: { view: 'compact', ids: pipelineId } })
  return (response.items ?? []).find((item) => item.pipeline_id === pipelineId)
}

/** 单管道全量 state 行 query：详情展开组件挂载即触发（挂载面 = 展开面），
 *  不轮询——运行中管道的错误新鲜度由事件失效化随前缀覆盖 */
export function usePipelineStateDetailQuery(pipelineId: string | undefined) {
  return useQuery({
    queryKey: queryKeys.pipelineStateDetail(pipelineId ?? ''),
    queryFn: () => fetchPipelineStateDetail(pipelineId ?? ''),
    enabled: !!pipelineId,
    staleTime: 60_000,
  })
}

/** 更新缓存的 runs 注册表（WS 流式事件增量写；无缓存视同 {}） */
export function updatePipelineRunsCache(
  updater: (prev: Record<string, PipelineRunInfo>) => Record<string, PipelineRunInfo>,
): void {
  queryClient.setQueryData<Record<string, PipelineRunInfo>>(
    queryKeys.pipelineRuns,
    (prev) => updater(prev ?? {}),
  )
}

/** 标记 runs 缓存失效（WS 重连后对账用；活跃订阅自动重拉） */
export function invalidatePipelineRuns(): void {
  void queryClient.invalidateQueries({ queryKey: queryKeys.pipelineRuns })
}

// ── states 事件驱动失效门 ─────────────────────────────────────────────────
//
// GET /api/v1/pipelines/state 在内核侧是重载聚合，WS 事件（cost_update /
// run_failed / 重连）驱动的重拉先合并再发：
// - 事件到达即标记缓存过期（不重拉）；
// - 重拉走尾随去抖，且距上一次事件驱动重拉不小于最小间隔；连发不断时最迟在
//   等待上限处落地（不饿死）；
// - 页面隐藏期间不重拉，转回可见后在不早于最小间隔处补一次；
// - 新一次拉取起跑即取消上一次在途（见 fetchStatesForQuery）。
// 用户动作后的即时对账不经此门，直接 queryClient.invalidateQueries。

/** 尾随去抖窗：末次事件后静默至此才重拉 */
const EVENT_REFETCH_DEBOUNCE_MS = 3_000
/** 连发不断时的等待上限（自首个待处理事件起算） */
const EVENT_REFETCH_MAX_WAIT_MS = 5_000
/** 两次事件驱动重拉的最小间隔 */
const EVENT_REFETCH_MIN_GAP_MS = 10_000

/** 事件门状态（模块级：跨事件源合并） */
const statesEventGate = {
  timer: null as ReturnType<typeof setTimeout> | null,
  /** 当前去抖窗的首个事件时刻 */
  windowOpenedAt: 0,
  /** 上一次事件驱动重拉的发起时刻 */
  lastRefetchAt: Number.NEGATIVE_INFINITY,
  /** 隐藏期有被挂起的重拉，待回可见补发 */
  staleWhileHidden: false,
}

/** 事件驱动重拉落地：隐藏中只挂起（回可见补发），可见才发起 */
function refetchStatesOnEvent(): void {
  if (document.visibilityState === 'hidden') {
    statesEventGate.staleWhileHidden = true
    document.addEventListener('visibilitychange', catchUpStatesWhenVisible)
    return
  }
  statesEventGate.lastRefetchAt = Date.now()
  void queryClient.invalidateQueries({ queryKey: queryKeys.pipelineStates })
}

/** 隐藏期挂起的重拉在回可见时补发一次（不早于最小间隔），随后摘除监听 */
function catchUpStatesWhenVisible(): void {
  if (document.visibilityState === 'hidden') return
  document.removeEventListener('visibilitychange', catchUpStatesWhenVisible)
  if (!statesEventGate.staleWhileHidden) return
  statesEventGate.staleWhileHidden = false
  scheduleStatesRefetch(statesEventGate.lastRefetchAt + EVENT_REFETCH_MIN_GAP_MS)
}

/** 挂定时器：不早于 earliest 重拉（同一时刻只挂一个，后到者覆盖） */
function scheduleStatesRefetch(earliest: number): void {
  if (statesEventGate.timer !== null) clearTimeout(statesEventGate.timer)
  statesEventGate.timer = setTimeout(() => {
    statesEventGate.timer = null
    refetchStatesOnEvent()
  }, Math.max(0, earliest - Date.now()))
}

/** 事件到达：尾随去抖（封顶等待上限）× 最小间隔，取较晚者 */
function scheduleStatesEventRefetch(): void {
  const now = Date.now()
  if (statesEventGate.timer === null) statesEventGate.windowOpenedAt = now
  const debounce = Math.min(
    now + EVENT_REFETCH_DEBOUNCE_MS,
    statesEventGate.windowOpenedAt + EVENT_REFETCH_MAX_WAIT_MS,
  )
  scheduleStatesRefetch(
    Math.max(debounce, statesEventGate.lastRefetchAt + EVENT_REFETCH_MIN_GAP_MS),
  )
}

/**
 * 事件驱动的 states 缓存失效（WS 事件源专用：cost_update / run_failed /
 * WS 重连）。立即标记过期；重拉经事件门合并后发起。用户动作后的即时失效
 * 直接走 queryClient.invalidateQueries，不经此门。
 *
 * changedPipelineIds（FE-10）：事件携带的变更管道坐标——并入门后由 queryFn
 * 以 ids= 点拉（只拉变更管道）；不带坐标的事件源（WS 重连）省略，走
 * updated_since 增量对账。
 */
export function invalidatePipelineStates(changedPipelineIds?: string[]): void {
  if (changedPipelineIds?.length) pendingStatesPointPullIds.push(...changedPipelineIds)
  void queryClient.invalidateQueries({
    queryKey: queryKeys.pipelineStates,
    refetchType: 'none',
  })
  scheduleStatesEventRefetch()
}
