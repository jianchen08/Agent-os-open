/**
 * 管道消息缓存驻留策略（FE-9）：只在用的数据常驻内存，不用就退场。
 *
 * 用户裁定（2026-12-11）：「只有在用的数据才加载，除非使用频率很高」。
 *
 * 三条规则：
 * 1. 启动收敛：rehydrate 全量进堆是旧反模式；initSessionTabs（会话打开）触发
 *    一次逐出裁决——本会话从未被使用的管道（无 LRU 条目）全部退场，堆内只剩
 *    打开标签所在管道与正在流式的管道。
 * 2. 有界 LRU：稳态下非保护管道最多常驻 MESSAGE_CACHE_LRU_MAX_PIPELINES 个，
 *    最久未用的先退场；任何打开/写入路径触碰即刷新活跃位。
 * 3. 退场两步走：先强制 flush（盘面拿到最新状态，以 IndexedDB 写队列排空为准），
 *    再复核保护态与消息数组引用未变，然后从堆内删除消息与失去消息即无意义的
 *    伴随切片（游标/对账标记/段索引等），并在 diskOnlyPids 登记「只存盘」。
 *    打开（loadPipelineMessages / activatePipeline）与后台事件写入（addMessage
 *    等）遇到 diskOnly 管道先按需读回分区原文再继续。
 *
 * 元数据路由锚（pipelines 元数据、pipelineSessionMap）不随逐出删除：字节级
 * 小对象，是 WS 路由 / threadId 回退 / 归属反查的依据，删除收益近零而风险在
 * 事件路由面。盘面 100MB LRU 的管辖面维持 FE-2 语义（在堆管道）；只存盘管道
 * 的分区不被 plan() 删除，直到再次打开进入管辖（取舍见交付说明）。
 */
import * as idbStorage from '@/utils/indexedDbStorage'
import { mergeHydratedWithLive } from './pipelineMessageMerge'
import {
  parsePipelinePartitionEnvelope,
  type HydratedPartition,
} from './pipelineMessagePersistence'
import {
  PIPELINE_MESSAGES_STORAGE_NAME,
  type PipelineMessageState,
} from './pipelineMessageState'
import { usePipelineMessageStore } from './pipelineMessageStore'
import type { Message } from '@/types/models'

/**
 * 存储层句柄按可选引用消费：既有测试对 indexedDbStorage 的 partial mock 不含
 * 这两个新导出（运行时缺键），生产模块恒提供。命名空间导入不触发 vitest 的
 * mock 缺导出访问错误，可选调用让旧测试路径零感知。
 */
interface PartitionStorageHandles {
  readStoredPartitionRaw?: (name: string, id: string) => Promise<string | null>
  flushPartitionedStorageNow?: (name: string) => Promise<void>
}
const partitionStorage = idbStorage as unknown as PartitionStorageHandles

/**
 * 非保护管道的常驻上限（LRU）。取 5 的理由：用户工作集 = 1 个主聊天 + 最多
 * 4 个并开子任务标签（执行者/验证者/审查者链常见 3–4 个并发）；装机实测最重
 * 管道 ≤1000 条消息（Top10 区间 692–957），5 个管道的堆占用在个位数 MB 量级，
 * 而近期来回切换的 5 个管道零磁盘读直开。并发标签超过 5 时超出部分由「打开
 * 标签保护」豁免——标签是用户可见工作集，保护优先于上限（上限管的是不可见
 * 的后台驻留，不是可见工作集）。
 */
export const MESSAGE_CACHE_LRU_MAX_PIPELINES = 5

/** 会话内单调时钟：touch 只比相对先后，不吃 wall clock（fake clock / 时间回拨友好） */
const lastUseSeq = new Map<string, number>()
let useClock = 0

/** 触碰：该管道刚被使用（打开/激活/消息写入），刷新 LRU 活跃位 */
export function touchPipeline(pipelineId: string): void {
  if (!pipelineId) return
  lastUseSeq.set(pipelineId, ++useClock)
}

/** 逐出后遗忘 LRU 条目（重开视为全新使用） */
export function forgetPipeline(pipelineId: string): void {
  lastUseSeq.delete(pipelineId)
}

/** 打开标签保护提供方（agentTabStore 注册）：打开中的标签所在管道不逐出（AC-3） */
export type ProtectedPidsProvider = () => ReadonlySet<string>
let protectedPidsProvider: ProtectedPidsProvider = () => new Set()

export function registerProtectedPidsProvider(provider: ProtectedPidsProvider): void {
  protectedPidsProvider = provider
}

/** 保护集：活跃显示 + 流式中 + 压缩中 + 停止受理中 + 等待回复壳 + 打开标签（AC-3） */
export function collectProtectedPids(state: PipelineMessageState): Set<string> {
  const protectedPids = new Set<string>()
  if (state.activePipelineId) protectedPids.add(state.activePipelineId)
  for (const [pid, status] of Object.entries(state.streamingState ?? {})) {
    if (status?.isStreaming) protectedPids.add(pid)
  }
  for (const [pid, flag] of Object.entries(state.compressingByPipeline ?? {})) {
    if (flag) protectedPids.add(pid)
  }
  for (const [pid, flag] of Object.entries(state.stoppingByPipeline ?? {})) {
    if (flag) protectedPids.add(pid)
  }
  for (const pid of Object.keys(state.awaitingReplyByPipeline ?? {})) {
    protectedPids.add(pid)
  }
  for (const pid of protectedPidsProvider()) protectedPids.add(pid)
  return protectedPids
}

/** 逐出候选（纯决策）：有消息、非保护，且「从未使用」（启动收敛语义）或超出
 *  LRU 上限的最旧者。返回候选与其当前消息数组引用（逐出前复核引用防写竞态）。 */
export function selectEvictionCandidates(
  state: PipelineMessageState,
): Array<{ pid: string; messagesRef: Message[] }> {
  const protectedPids = collectProtectedPids(state)
  const untouched: Array<{ pid: string; seq: number }> = []
  const touched: Array<{ pid: string; seq: number }> = []
  for (const [pid, messages] of Object.entries(state.messagesByPipeline ?? {})) {
    if (!messages || messages.length === 0) continue
    if (protectedPids.has(pid)) continue
    const seq = lastUseSeq.get(pid)
    if (seq === undefined) untouched.push({ pid, seq: -1 })
    else touched.push({ pid, seq })
  }
  touched.sort((a, b) => a.seq - b.seq)
  const overCapCount = Math.max(0, touched.length - MESSAGE_CACHE_LRU_MAX_PIPELINES)
  const victims = [...untouched, ...touched.slice(0, overCapCount)]
  return victims.map(({ pid }) => ({ pid, messagesRef: state.messagesByPipeline[pid] }))
}

/** 逐出补丁（纯）：失去消息即无意义的切片按管道删除 + diskOnly 登记。
 *  元数据路由锚（pipelines / pipelineSessionMap）保留（见模块头注释）。 */
export function buildEvictionsPatch(
  state: PipelineMessageState,
  pids: readonly string[],
): Partial<PipelineMessageState> | null {
  if (pids.length === 0) return null
  const pidSet = new Set(pids)
  const removeKeys = <T>(record: Record<string, T> | undefined): Record<string, T> | undefined => {
    if (!record) return undefined
    let changed = false
    const next: Record<string, T> = {}
    for (const [key, value] of Object.entries(record)) {
      if (pidSet.has(key)) {
        changed = true
        continue
      }
      next[key] = value
    }
    return changed ? next : undefined
  }
  const patch: Partial<PipelineMessageState> = {}
  const assign = <K extends keyof PipelineMessageState>(
    field: K,
    value: Record<string, unknown> | undefined,
  ): void => {
    if (value !== undefined) {
      ;(patch as Record<string, unknown>)[field as string] = value
    }
  }
  assign('messagesByPipeline', removeKeys(state.messagesByPipeline))
  assign('topCursorsByPipeline', removeKeys(state.topCursorsByPipeline))
  assign('bottomCursorsByPipeline', removeKeys(state.bottomCursorsByPipeline))
  assign('hasMoreOlderByPipeline', removeKeys(state.hasMoreOlderByPipeline))
  assign('reconciledByPipeline', removeKeys(state.reconciledByPipeline))
  assign('spanIndex', removeKeys(state.spanIndex))
  assign('segmentViewByPipeline', removeKeys(state.segmentViewByPipeline))
  assign('loadErrorByPipeline', removeKeys(state.loadErrorByPipeline))
  assign('initialLoadingByPipeline', removeKeys(state.initialLoadingByPipeline))
  assign('isLoadingOlderByPipeline', removeKeys(state.isLoadingOlderByPipeline))
  const diskOnlyPids = { ...(state.diskOnlyPids ?? {}) }
  for (const pid of pids) diskOnlyPids[pid] = true
  patch.diskOnlyPids = diskOnlyPids
  return patch
}

/** 水合补丁（纯）：分区解析产物回填堆内缺失域；已在的域不覆盖（水合窗口内
 *  WS 先到的活存 / 未读计数以堆内为准）；消息与活存合并（活存胜）。非 diskOnly
 *  管道零动作（返回 null = 无需 setState）。 */
export function buildHydratePatch(
  state: PipelineMessageState,
  pipelineId: string,
  parsed: HydratedPartition | null,
): Partial<PipelineMessageState> | null {
  if (!(pipelineId in (state.diskOnlyPids ?? {}))) return null
  const diskOnlyPids = { ...(state.diskOnlyPids ?? {}) }
  delete diskOnlyPids[pipelineId]
  const patch: Partial<PipelineMessageState> = { diskOnlyPids }
  if (!parsed) return patch
  const live = state.messagesByPipeline[pipelineId] ?? []
  patch.messagesByPipeline = {
    ...state.messagesByPipeline,
    [pipelineId]: mergeHydratedWithLive(parsed.messages, live),
  }
  if (parsed.meta.pipeline && !state.pipelines[pipelineId]) {
    patch.pipelines = { ...state.pipelines, [pipelineId]: parsed.meta.pipeline }
  }
  if (typeof parsed.meta.sessionId === 'string' && !state.pipelineSessionMap[pipelineId]) {
    patch.pipelineSessionMap = { ...state.pipelineSessionMap, [pipelineId]: parsed.meta.sessionId }
  }
  if (
    typeof parsed.meta.topCursor === 'number' &&
    state.topCursorsByPipeline?.[pipelineId] === undefined
  ) {
    patch.topCursorsByPipeline = { ...state.topCursorsByPipeline, [pipelineId]: parsed.meta.topCursor }
  }
  if (
    typeof parsed.meta.bottomCursor === 'number' &&
    state.bottomCursorsByPipeline?.[pipelineId] === undefined
  ) {
    patch.bottomCursorsByPipeline = {
      ...state.bottomCursorsByPipeline,
      [pipelineId]: parsed.meta.bottomCursor,
    }
  }
  if (
    typeof parsed.meta.hasMoreOlder === 'boolean' &&
    state.hasMoreOlderByPipeline?.[pipelineId] === undefined
  ) {
    patch.hasMoreOlderByPipeline = {
      ...state.hasMoreOlderByPipeline,
      [pipelineId]: parsed.meta.hasMoreOlder,
    }
  }
  return patch
}

/** 同管道在途水合共享（并发打开/事件双触发合一） */
const hydrateInflight = new Map<string, Promise<void>>()

/**
 * 按需读盘（AC-4）：diskOnly 管道打开/收到事件时把分区读回堆内（先读盘，
 * 后续 API 合并沿用既有 loadPipelineMessages 语义）。非 diskOnly 立即返回。
 */
export function ensurePipelineHydrated(pipelineId: string): Promise<void> {
  const state = usePipelineMessageStore.getState()
  if (!(pipelineId in (state.diskOnlyPids ?? {}))) return Promise.resolve()
  const inflight = hydrateInflight.get(pipelineId)
  if (inflight) return inflight
  const job = hydrateFromDisk(pipelineId).finally(() => hydrateInflight.delete(pipelineId))
  hydrateInflight.set(pipelineId, job)
  return job
}

async function hydrateFromDisk(pipelineId: string): Promise<void> {
  const raw = (await partitionStorage.readStoredPartitionRaw?.(PIPELINE_MESSAGES_STORAGE_NAME, pipelineId)) ?? null
  let parsed: HydratedPartition | null = null
  if (raw !== null) {
    try {
      parsed = parsePipelinePartitionEnvelope(JSON.parse(raw))
    } catch {
      // 损坏分区按缺失处理：解除 parked，内容由既有 API 冷启动兜底
      parsed = null
    }
  }
  const patch = buildHydratePatch(usePipelineMessageStore.getState(), pipelineId, parsed)
  if (patch) usePipelineMessageStore.setState(patch)
  touchPipeline(pipelineId)
  // 新内存进场 → 重新裁决常驻上限（逐出触发点之一）
  void evictUnusedPipelines()
}

let evictInflight: Promise<void> | null = null

/**
 * 逐出裁决（并发调用合并为一次）：先 flush 后复核再删。触发点：会话打开
 * （initSessionTabs）/ 关标签结算 / 流式收尾 / 统一加载成功 / 水合完成。
 */
export function evictUnusedPipelines(): Promise<void> {
  if (evictInflight) return evictInflight
  evictInflight = runEviction().finally(() => {
    evictInflight = null
  })
  return evictInflight
}

async function runEviction(): Promise<void> {
  const victims = selectEvictionCandidates(usePipelineMessageStore.getState())
  if (victims.length === 0) return
  // 第一步：强制 flush——被逐出管道的最新状态必须先落盘（AC-2）
  await partitionStorage.flushPartitionedStorageNow?.(PIPELINE_MESSAGES_STORAGE_NAME)
  // 第二步：复核——flush 期间状态可能前进（新事件写入 / 保护态出现 / 消息引用变更）；
  // 引用变了 = flush 后又有写入，本轮放行（盘面尚未持有最新），下轮裁决再逐出。
  const state = usePipelineMessageStore.getState()
  const protectedPids = collectProtectedPids(state)
  const stillVictims = victims.filter(
    ({ pid, messagesRef }) =>
      state.messagesByPipeline[pid] === messagesRef && !protectedPids.has(pid),
  )
  const patch = buildEvictionsPatch(state, stillVictims.map(({ pid }) => pid))
  if (!patch) return
  usePipelineMessageStore.setState(patch)
  for (const { pid } of stillVictims) forgetPipeline(pid)
}

/** 测试专用：清 LRU 与保护提供方（vi.resetModules 已重置模块态，直用模块的
 *  纯函数单测用本方法兜底隔离） */
export function _resetCachePolicyForTest(): void {
  lastUseSeq.clear()
  useClock = 0
  protectedPidsProvider = () => new Set()
}
