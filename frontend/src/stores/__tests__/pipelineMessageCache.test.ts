// @feature: FP-0.2.九 FE-9 管道消息只在用时加载、不用就卸载 | @ci: frontend-test
/**
 * 管道消息缓存驻留策略测试（FE-9）。
 *
 * 用户裁定（2026-12-11）：「只有在用的数据才加载，除非使用频率很高」——
 * 启动不再把所有管道消息全量读进堆；常驻消息缓存改为有界 LRU；流式中与
 * 被标签显示中的管道不逐出；逐出先保证盘面最新，重开先读盘再合并。
 *
 * 走真实 zustand persist 水合链与真实分键策略；mock 边界仅限网络（session API /
 * 段清单）与 IndexedDB（idb-keyval 内存桩）。initSessionTabs 用真实 agentTabStore
 *（queryClient 播种会话），保证「会话打开即收敛」走生产接线。
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { userScopedKey } from '@/utils/userScopedStorage'
import { makeSessionFactory } from './helpers/agentTabTestUtils'
import { msg as baselineMsg } from './helpers/pipelinePersistenceBaseline'
import { settle } from '../../utils/__tests__/helpers/idbKeyvalMock'
import type * as cacheMod from '@/stores/pipelineMessageCache'
import type * as mergeMod from '@/stores/pipelineMessageMerge'
import type * as persistenceMod from '@/stores/pipelineMessagePersistence'
import type { PipelineMessageState, PipelineMeta } from '@/stores/pipelineMessageState'
import type * as pipelineMessageStoreMod from '@/stores/pipelineMessageStore'
import type { Message } from '@/types/models'

const idb = await vi.hoisted(async () =>
  (await import('../../utils/__tests__/helpers/idbKeyvalMock')).createIdbKeyvalMock())
vi.mock('idb-keyval', () => ({ get: idb.get, set: idb.set, del: idb.del, createStore: idb.createStore }))

vi.mock('@/utils/logger', async () => (await import('./helpers/storeTestMocks')).loggerMockSmall())

const { mockGetMessages, mockDeleteSessionApi } = vi.hoisted(() => ({
  mockGetMessages: vi.fn(),
  mockDeleteSessionApi: vi.fn(),
}))
vi.mock('@/services/api/session', () => ({
  getMessages: mockGetMessages,
  deleteSession: mockDeleteSessionApi,
  mapBackendMessageToMessage: (raw: Record<string, unknown>, sessionId: string) =>
    ({
      id: String(raw.id),
      sessionId,
      role: raw.role,
      content: typeof raw.content === 'string' ? raw.content : '',
      timestamp: raw.timestamp ?? new Date().toISOString(),
      parentId: null,
      status: raw.status ?? 'completed',
      sequence: raw.sequence,
      parts: raw.parts,
    }) as unknown as Message,
  mergeConsecutiveAssistantMessages: (msgs: Message[]) => msgs,
}))
vi.mock('@/services/websocket/GlobalWebSocket', () => ({
  globalWS: { sendCancel: vi.fn(), connect: vi.fn(), disconnect: vi.fn() },
}))
vi.mock('@/services/api/messageSegments', () => ({
  getMessageSegments: vi.fn(async () => []),
}))
vi.mock('@/utils/retry', async () => (await import('./helpers/storeTestMocks')).retryMockBase())

const NAME = 'pipeline-messages'
const BASE = userScopedKey(NAME)

const at = (minute: number) => `2026-03-01T00:${String(minute).padStart(2, '0')}:00Z`
const msg = (id: string, seq: number, over: Partial<Message> = {}): Message =>
  baselineMsg(id, { sequence: seq, timestamp: at(Math.min(seq, 59)), ...over })

const metaOf = (pid: string, sessionId = `sess-${pid}`): PipelineMeta => ({
  pipelineId: pid,
  sessionId,
  level: 1,
  tabId: null,
  agentName: '小汐',
  status: 'idle',
  parentId: null,
  unreadCount: 0,
})

type Store = typeof pipelineMessageStoreMod.usePipelineMessageStore
type Cache = typeof cacheMod

/** 模拟一次启动：新模块实例走完整水合链 */
async function bootStore(): Promise<{ store: Store; cache: Cache }> {
  vi.resetModules()
  const mod = await import('@/stores/pipelineMessageStore')
  await settle()
  expect(mod.usePipelineMessageStore.persist.hasHydrated()).toBe(true)
  const cache = (await import('@/stores/pipelineMessageCache')) as Cache
  return { store: mod.usePipelineMessageStore, cache }
}

const advance = async (ms = 1000): Promise<void> => {
  await vi.advanceTimersByTimeAsync(ms)
  await settle()
}

/** 播种分键盘面：清单 + 每管道一个分区（v2 信封） */
function seedPartitions(
  entries: Array<{ pid: string; messages: Message[]; meta?: Record<string, unknown> }>,
  activePid: string | null,
): void {
  idb.data.set(
    `${BASE}::manifest`,
    JSON.stringify({ version: 1, activePipelineId: activePid, pids: entries.map((e) => e.pid) }),
  )
  for (const e of entries) {
    idb.data.set(
      `${BASE}::p:${e.pid}`,
      JSON.stringify({
        size: JSON.stringify(e.messages).length,
        v: 2,
        messages: e.messages,
        meta: e.meta ?? { pipeline: metaOf(e.pid), sessionId: `sess-${e.pid}` },
      }),
    )
  }
}

/** 分区原文里是否含指定消息 id */
const partitionHolds = (pid: string, messageId: string): boolean =>
  (idb.data.get(`${BASE}::p:${pid}`) ?? '').includes(`"${messageId}"`)
const partitionExists = (pid: string): boolean => idb.data.has(`${BASE}::p:${pid}`)

/** 稳态场景：把 N 个管道做成「已触碰、有消息、已落盘」的在堆态 */
async function seedResident(store: Store, pids: string[]): Promise<void> {
  for (const pid of pids) {
    store.getState().registerPipeline(metaOf(pid))
    store.getState().initFromAPI(pid, [
      msg(`${pid}-m1`, 1),
      msg(`${pid}-m2`, 2, { content: `${pid}-tail` }),
    ], false)
  }
  await advance()
}

describe('pipelineMessageCache：启动收敛（AC-1）', () => {
  beforeEach(() => {
    idb.data.clear()
    idb.ops.length = 0
    localStorage.clear()
    vi.useFakeTimers()
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('AC-1a 进会话后堆内只剩打开标签所在管道；其余管道进 diskOnly 且分区留在盘上', async () => {
    seedPartitions([
      { pid: 'pA', messages: [msg('a1', 1), msg('a2', 2)] },
      { pid: 'pB', messages: [msg('b1', 1), msg('b2', 2)] },
      { pid: 'pC', messages: [msg('c1', 1), msg('c2', 2)] },
    ], 'pA')
    const { store, cache } = await bootStore()
    // 播种会话（主管道 = pA），走生产接线打开会话
    const { queryClient } = await import('@/services/query/queryClient')
    const { queryKeys } = await import('@/services/query/queryKeys')
    queryClient.clear()
    const makeSession = makeSessionFactory('sess-1', 'pA')
    queryClient.setQueryData(queryKeys.sessions, [makeSession()])

    const { useAgentTabStore } = await import('@/stores/agentTabStore')
    useAgentTabStore.getState().initSessionTabs('sess-1')
    await cache.evictUnusedPipelines()
    await settle()

    const state = store.getState()
    expect(Object.keys(state.messagesByPipeline).filter((pid) => state.messagesByPipeline[pid].length > 0))
      .toEqual(['pA'])
    expect(state.messagesByPipeline.pA.map((m) => m.id)).toEqual(['a1', 'a2'])
    expect(state.diskOnlyPids).toEqual({ pB: true, pC: true })

    // 分区留在盘上：逐出后的任意 flush 不得把 parked 分区删掉
    idb.ops.length = 0
    store.getState().setCompressing('pA', true)
    await advance()
    expect(partitionExists('pB')).toBe(true)
    expect(partitionExists('pC')).toBe(true)
    expect(partitionHolds('pB', 'b1')).toBe(true)
  })

  it('AC-1b 无打开标签管道时：全部管道进 diskOnly，堆内无消息', async () => {
    seedPartitions([
      { pid: 'pA', messages: [msg('a1', 1)] },
      { pid: 'pB', messages: [msg('b1', 1)] },
    ], 'pA')
    const { store, cache } = await bootStore()
    const { queryClient } = await import('@/services/query/queryClient')
    const { queryKeys } = await import('@/services/query/queryKeys')
    queryClient.clear()
    // 会话无主管道（pipelineIds 空）→ 无打开标签管道可保护
    const makeSession = makeSessionFactory('sess-1', 'pA')
    queryClient.setQueryData(queryKeys.sessions, [makeSession({ pipelineIds: [] })])

    const { useAgentTabStore } = await import('@/stores/agentTabStore')
    useAgentTabStore.getState().initSessionTabs('sess-1')
    await cache.evictUnusedPipelines()
    await settle()

    const state = store.getState()
    expect(Object.values(state.messagesByPipeline).every((msgs) => msgs.length === 0)).toBe(true)
    expect(state.diskOnlyPids).toEqual({ pA: true, pB: true })
    expect(partitionHolds('pA', 'a1')).toBe(true)
  })
})

describe('pipelineMessageCache：有界 LRU 逐出（AC-2）', () => {
  beforeEach(() => {
    idb.data.clear()
    idb.ops.length = 0
    localStorage.clear()
    vi.useFakeTimers()
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('AC-2a 超 LRU 上限时逐出最久未用的非保护管道；逐出前先落盘，伴随映射一并清理', async () => {
    const { store, cache } = await bootStore()
    await seedResident(store, ['r1', 'r2', 'r3', 'r4', 'r5', 'r6'])
    // 打开第 7 个管道（激活 + 统一加载入口触发逐出裁决）
    mockGetMessages.mockImplementation(async (_threadId: string, opts: { pipelineRunId?: string }) => ({
      messages: [msg(`${opts?.pipelineRunId}-m1`, 1), msg(`${opts?.pipelineRunId}-m2`, 2)],
      total: 2,
      has_more: false,
    }))
    store.getState().activatePipeline('r7')
    await store.getState().loadPipelineMessages('r7', { threadId: 'sess-r7' })
    await cache.evictUnusedPipelines()
    await settle()

    const state = store.getState()
    // r1 最久未用 → 被逐出；其余 6 个留堆
    expect(state.messagesByPipeline.r1).toBeUndefined()
    expect(state.diskOnlyPids.r1).toBe(true)
    for (const pid of ['r2', 'r3', 'r4', 'r5', 'r6', 'r7']) {
      expect(state.messagesByPipeline[pid]?.length).toBeGreaterThan(0)
      expect(state.diskOnlyPids[pid]).toBeUndefined()
    }
    // 伴随映射一并清理（cursors / reconciled / segmentView / spanIndex）
    expect(state.topCursorsByPipeline.r1).toBeUndefined()
    expect(state.bottomCursorsByPipeline.r1).toBeUndefined()
    expect(state.hasMoreOlderByPipeline.r1).toBeUndefined()
    expect(state.reconciledByPipeline.r1).toBeUndefined()
    // 元数据路由锚保留（WS 路由 / threadId 回退仍可用）
    expect(state.pipelineSessionMap.r1).toBeDefined()

    // 逐出前先落盘：最新一条（initFromAPI 的 m2）必须已在分区原文里
    expect(partitionHolds('r1', 'r1-m2')).toBe(true)
    // 逐出后的后续 flush 不删除该分区
    idb.ops.length = 0
    store.getState().setCompressing('r7', true)
    await advance()
    expect(partitionExists('r1')).toBe(true)
  })

  it('AC-2b 触碰顺序决定受害者：r1 被再次使用后，受害者换成 r2', async () => {
    const { store, cache } = await bootStore()
    await seedResident(store, ['r1', 'r2', 'r3', 'r4', 'r5', 'r6'])
    // r1 最后一次被使用（刷新其活跃位）
    store.getState().addMessage('r1', msg('r1-new', 3, { content: 'r1-newest' }))
    await advance()

    mockGetMessages.mockImplementation(async (_threadId: string, opts: { pipelineRunId?: string }) => ({
      messages: [msg(`${opts?.pipelineRunId}-m1`, 1)],
      total: 1,
      has_more: false,
    }))
    store.getState().activatePipeline('r7')
    await store.getState().loadPipelineMessages('r7', { threadId: 'sess-r7' })
    await cache.evictUnusedPipelines()
    await settle()

    const state = store.getState()
    expect(state.messagesByPipeline.r1?.length).toBeGreaterThan(0)
    expect(state.messagesByPipeline.r2).toBeUndefined()
    expect(state.diskOnlyPids.r2).toBe(true)
    // r2 的最新状态先落盘再删内存
    expect(partitionHolds('r2', 'r2-m2')).toBe(true)
  })
})

describe('pipelineMessageCache：流式与打开标签保护（AC-3）', () => {
  beforeEach(() => {
    idb.data.clear()
    idb.ops.length = 0
    localStorage.clear()
    vi.useFakeTimers()
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('AC-3a 流式中的管道即使最旧也不逐出', async () => {
    const { store, cache } = await bootStore()
    await seedResident(store, ['p2', 'p1', 'p3', 'p4', 'p5', 'p6', 'p7'])
    // p2 最旧但在流式
    store.getState().startStreaming('p2', 'p2-m2')

    mockGetMessages.mockImplementation(async (_threadId: string, opts: { pipelineRunId?: string }) => ({
      messages: [msg(`${opts?.pipelineRunId}-m1`, 1)],
      total: 1,
      has_more: false,
    }))
    store.getState().activatePipeline('p8')
    await store.getState().loadPipelineMessages('p8', { threadId: 'sess-p8' })
    await cache.evictUnusedPipelines()
    await settle()

    const state = store.getState()
    expect(state.messagesByPipeline.p2?.length).toBeGreaterThan(0)
    expect(state.diskOnlyPids.p2).toBeUndefined()
    // 逐出确实发生了：非保护中最旧的 p1 退场
    expect(state.messagesByPipeline.p1).toBeUndefined()
    expect(state.diskOnlyPids.p1).toBe(true)
  })

  it('AC-3b 被标签显示中的管道不逐出：有提供方保护时受害者让位；无保护时它就是受害者', async () => {
    // 对照组（无保护）：7 个在堆 > 上限 5 → 最旧的 p3、p1 都退场
    {
      const { store, cache } = await bootStore()
      await seedResident(store, ['p3', 'p1', 'p4', 'p5', 'p6', 'p7', 'p8'])
      await cache.evictUnusedPipelines()
      await settle()
      expect(store.getState().messagesByPipeline.p3).toBeUndefined()
      expect(store.getState().messagesByPipeline.p1).toBeUndefined()
    }
    // 实验组（p3 在打开标签里 → 保护）：p3 留堆，受害者让给次旧的 p1
    {
      const { store, cache } = await bootStore()
      await seedResident(store, ['p3', 'p1', 'p4', 'p5', 'p6', 'p7', 'p8'])
      cache.registerProtectedPidsProvider(() => new Set(['p3']))
      await cache.evictUnusedPipelines()
      await settle()
      const state = store.getState()
      expect(state.messagesByPipeline.p3?.length).toBeGreaterThan(0)
      expect(state.messagesByPipeline.p1).toBeUndefined()
      expect(state.diskOnlyPids.p1).toBe(true)
    }
  })
})

/** 造一个「rehydrate 来的、未被使用」的管道并逐出（走真实逐出路径，含 flush） */
async function seedAndEvict(store: Store, cache: Cache, pid: string): Promise<void> {
  // setState 直播（绕过 touch 钩子）＝ rehydrate 后未使用态的同构
  store.setState({
    messagesByPipeline: { [pid]: [msg('m1', 1), msg('m2', 2), msg('m3', 3, { content: 'm3-latest' })] },
    pipelineSessionMap: { [pid]: `sess-${pid}` },
    topCursorsByPipeline: { [pid]: 1 },
    bottomCursorsByPipeline: { [pid]: 3 },
    hasMoreOlderByPipeline: { [pid]: true },
    reconciledByPipeline: { [pid]: true },
  } as Partial<PipelineMessageState>)
  await advance()
  await cache.evictUnusedPipelines()
  await settle()
  expect(store.getState().messagesByPipeline[pid]).toBeUndefined()
  expect(partitionHolds(pid, 'm3')).toBe(true)
}

describe('pipelineMessageCache：逐出后重开（AC-4）', () => {
  beforeEach(() => {
    idb.data.clear()
    idb.ops.length = 0
    localStorage.clear()
    vi.useFakeTimers()
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('AC-4a 重开先读盘秒出，再与 API 结果合并且无重复', async () => {
    const { store, cache } = await bootStore()
    await seedAndEvict(store, cache, 'rp')
    expect(store.getState().diskOnlyPids.rp).toBe(true)

    // API 挂闸：水合读盘先于 API 合并完成
    let openGate!: () => void
    const gate = new Promise<void>((resolve) => { openGate = resolve })
    mockGetMessages.mockImplementation(() =>
      gate.then(() => ({
        messages: [msg('m1', 1), msg('m2', 2), msg('m3', 3, { content: 'm3-server' }), msg('m4', 4)],
        total: 4,
        has_more: false,
      })))

    store.getState().activatePipeline('rp')
    const loadDone = store.getState().loadPipelineMessages('rp', { threadId: 'sess-rp' })
    await settle()
    // 阶段一：盘面已恢复（秒开），API 尚未放行
    expect(store.getState().diskOnlyPids.rp).toBeUndefined()
    expect(store.getState().getMessages('rp').map((m) => m.id)).toEqual(['m1', 'm2', 'm3'])
    expect(store.getState().reconciledByPipeline.rp).toBeUndefined()

    openGate()
    await loadDone
    await advance(5000)
    await settle()
    // 阶段二：API 权威合并完成——四条消息各出现一次，无重复、有序
    const ids = store.getState().getMessages('rp').map((m) => m.id)
    expect(ids).toEqual(['m1', 'm2', 'm3', 'm4'])
    expect(store.getState().reconciledByPipeline.rp).toBe(true)
  })

  it('AC-4b 重开时 API 不可用（404）：盘面消息完整兜底，无丢失', async () => {
    const { store, cache } = await bootStore()
    await seedAndEvict(store, cache, 'rq')
    mockGetMessages.mockRejectedValue({ response: { status: 404 } })

    store.getState().activatePipeline('rq')
    await store.getState().loadPipelineMessages('rq', { threadId: 'sess-rq' })
    await advance(5000)
    await settle()

    expect(store.getState().getMessages('rq').map((m) => m.id)).toEqual(['m1', 'm2', 'm3'])
    expect(store.getState().diskOnlyPids.rq).toBeUndefined()
  })
})

describe('pipelineMessageCache：纯函数（逐出候选 / 补丁构造）', () => {
  beforeEach(() => {
    idb.data.clear()
    vi.useFakeTimers()
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('selectEvictionCandidates：未触碰全退、触碰超限裁最旧、保护集与空桶豁免', async () => {
    const { cache } = await bootStore()
    const { selectEvictionCandidates } = cache
    const base = {
      messagesByPipeline: {
        u1: [msg('x1', 1)],
        u2: [msg('x2', 1)],
        empty: [],
      },
      streamingState: {},
      compressingByPipeline: {},
      stoppingByPipeline: {},
      awaitingReplyByPipeline: {},
      activePipelineId: null,
    } as unknown as PipelineMessageState

    // 未触碰（无 LRU 条目）→ 全部候选，空桶不候选
    let victims = selectEvictionCandidates(base).map((v) => v.pid)
    expect(victims).toEqual(['u1', 'u2'])

    // 触碰 5 个（含保护 1 个）→ 无超限
    cache.touchPipeline('u1')
    cache.touchPipeline('u2')
    victims = selectEvictionCandidates(base).map((v) => v.pid)
    expect(victims).toEqual([])

    // 流式保护：u1 流式中，即使最旧也不进候选
    const streamingState = {
      ...base,
      streamingState: { u1: { isStreaming: true, messageId: 'x1' } },
    } as unknown as PipelineMessageState
    victims = selectEvictionCandidates(streamingState).map((v) => v.pid)
    expect(victims).toEqual([])
    expect(collectProtected(cache, streamingState)).toContain('u1')
  })

  it('buildEvictionsPatch：十个数据域按管道清理并标记 diskOnly；元数据路由锚保留', async () => {
    const { cache } = await bootStore()
    const state = {
      messagesByPipeline: { k1: [msg('y1', 1)], k2: [msg('y2', 1)] },
      pipelines: { k1: metaOf('k1'), k2: metaOf('k2') },
      pipelineSessionMap: { k1: 'sess-k1', k2: 'sess-k2' },
      topCursorsByPipeline: { k1: 1, k2: 1 },
      bottomCursorsByPipeline: { k1: 1, k2: 1 },
      hasMoreOlderByPipeline: { k1: true, k2: false },
      reconciledByPipeline: { k1: true },
      spanIndex: { k1: [] },
      segmentViewByPipeline: { k1: { baseSeq: 1, segmentId: 's' } },
      loadErrorByPipeline: { k1: true },
      initialLoadingByPipeline: { k1: true },
      isLoadingOlderByPipeline: { k1: true },
      diskOnlyPids: {},
    } as unknown as PipelineMessageState
    const patch = cache.buildEvictionsPatch(state, ['k1'])
    expect(patch).not.toBeNull()
    expect(patch!.messagesByPipeline!.k1).toBeUndefined()
    expect(patch!.messagesByPipeline!.k2).toEqual(state.messagesByPipeline.k2)
    expect(patch!.topCursorsByPipeline!.k1).toBeUndefined()
    expect(patch!.bottomCursorsByPipeline!.k1).toBeUndefined()
    expect(patch!.hasMoreOlderByPipeline!.k1).toBeUndefined()
    expect(patch!.reconciledByPipeline!.k1).toBeUndefined()
    expect(patch!.spanIndex!.k1).toBeUndefined()
    expect(patch!.segmentViewByPipeline!.k1).toBeUndefined()
    expect(patch!.loadErrorByPipeline!.k1).toBeUndefined()
    expect(patch!.initialLoadingByPipeline!.k1).toBeUndefined()
    expect(patch!.isLoadingOlderByPipeline!.k1).toBeUndefined()
    expect(patch!.diskOnlyPids).toEqual({ k1: true })
    // 路由锚与元数据不在补丁里（补丁不触碰 → zustand 合并后状态中原值保留）
    expect(patch!.pipelineSessionMap).toBeUndefined()
    expect(patch!.pipelines).toBeUndefined()
  })

  it('buildHydratePatch：缺失域回填、在域不覆盖、恢复后解除 parked', async () => {
    const { cache } = await bootStore()
    const { parsePipelinePartitionEnvelope } = (await import('@/stores/pipelineMessagePersistence')) as
      typeof persistenceMod
    const parsed = parsePipelinePartitionEnvelope({
      size: 10,
      v: 2,
      messages: [msg('h1', 1), msg('h2', 2)],
      meta: { pipeline: metaOf('hp'), sessionId: 'sess-hp', topCursor: 1, bottomCursor: 2, hasMoreOlder: true },
    })
    expect(parsed).not.toBeNull()

    // 场景一：全部缺失（逐出后重开）
    const empty = {
      messagesByPipeline: {},
      pipelines: {},
      pipelineSessionMap: {},
      topCursorsByPipeline: {},
      bottomCursorsByPipeline: {},
      hasMoreOlderByPipeline: {},
      diskOnlyPids: { hp: true },
    } as unknown as PipelineMessageState
    const patch1 = cache.buildHydratePatch(empty, 'hp', parsed)
    expect(patch1!.diskOnlyPids).toEqual({})
    expect(patch1!.messagesByPipeline!.hp.map((m: Message) => m.id)).toEqual(['h1', 'h2'])
    expect(patch1!.pipelines!.hp).toEqual(metaOf('hp'))
    expect(patch1!.pipelineSessionMap!.hp).toBe('sess-hp')
    expect(patch1!.bottomCursorsByPipeline!.hp).toBe(2)
    expect(patch1!.hasMoreOlderByPipeline!.hp).toBe(true)

    // 场景二：在域已有值（水合期间 WS 先到）→ 不覆盖已有、消息与活存合并
    const liveMsg = msg('live-1', 99, { role: 'user', clientMessageId: 'cmid-1' } as Partial<Message>)
    const withLive = {
      messagesByPipeline: { hp: [liveMsg] },
      pipelines: { hp: metaOf('hp', 'live-sess') },
      pipelineSessionMap: { hp: 'live-sess' },
      topCursorsByPipeline: { hp: 1 },
      bottomCursorsByPipeline: { hp: 9 },
      hasMoreOlderByPipeline: { hp: false },
      diskOnlyPids: { hp: true },
    } as unknown as PipelineMessageState
    const patch2 = cache.buildHydratePatch(withLive, 'hp', parsed)
    // 在域不回填（补丁不含这些键 → zustand 合并后保留堆内现值）
    expect(patch2!.pipelineSessionMap).toBeUndefined()
    expect(patch2!.bottomCursorsByPipeline).toBeUndefined()
    expect(patch2!.hasMoreOlderByPipeline).toBeUndefined()
    const merged = patch2!.messagesByPipeline!.hp
    expect(merged.some((m: Message) => m.id === 'live-1')).toBe(true)
    expect(merged.some((m: Message) => m.id === 'h1')).toBe(true)

    // 场景三：非 parked 管道零动作
    const notParked = { ...empty, diskOnlyPids: {} } as unknown as PipelineMessageState
    expect(cache.buildHydratePatch(notParked, 'hp', parsed)).toBeNull()
  })
})

describe('pipelineMessageCache：初审补洞（parked 分区只读 + 删会话清盘）', () => {
  beforeEach(() => {
    idb.data.clear()
    idb.ops.length = 0
    localStorage.clear()
    vi.useFakeTimers()
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('洞1：parked 管道水合读盘挂起期间的活存写不覆盖盘面分区；水合完成后落完整合并结果', async () => {
    const { store, cache } = await bootStore()
    await seedAndEvict(store, cache, 'rp2')
    const textBefore = idb.data.get(`${BASE}::p:rp2`)
    expect(textBefore).toBeDefined()

    // 水合读盘挂闸（只拦下一次 get）
    let openGate!: () => void
    const gate = new Promise<void>((resolve) => { openGate = resolve })
    idb.get.mockImplementationOnce(async (key: string) => {
      await gate
      return idb.data.get(key)
    })
    store.getState().activatePipeline('rp2') // 触发 void 水合（挂在闸后）
    // 水合在途：活存写进堆（此刻「在堆 + 仍 parked」）
    store.getState().addMessage('rp2', msg('live-1', 99, { role: 'user' } as Partial<Message>))
    await advance() // 触发节流 flush

    // 盘面原文未被改写：仍是逐出前的完整分区，不含活存消息
    expect(idb.data.get(`${BASE}::p:rp2`)).toBe(textBefore)
    expect((idb.data.get(`${BASE}::p:rp2`) ?? '').includes('live-1')).toBe(false)

    // 放行水合 → 合并回填 → 再 flush → 盘面是完整合并结果（历史 + 活存，无丢失）
    openGate()
    await settle()
    await advance()
    const textAfter = idb.data.get(`${BASE}::p:rp2`) ?? ''
    for (const id of ['m1', 'm2', 'm3', 'live-1']) {
      expect(textAfter.includes(`"${id}"`)).toBe(true)
    }
  })

  it('洞2（策略层）：parked 管道按已知基线保留在清单；解除 parked 且不在堆后进 deletes', async () => {
    const { createPipelinePartitionStrategy } = (await import('@/stores/pipelineMessagePersistence')) as
      typeof persistenceMod
    const strategy = createPipelinePartitionStrategy()
    const stateWith = (messagesByPipeline: Record<string, Message[]>, diskOnlyPids: Record<string, boolean>) =>
      ({ version: 1, state: { messagesByPipeline, diskOnlyPids, activePipelineId: null } }) as never

    // 轮1：逐出前最后一次 flush（在堆、未 parked）→ 正常序列化与登记
    const plan1 = strategy.plan(stateWith({ pz: [msg('z1', 1)] }, {}))
    expect(plan1.writes.map((w) => w.id)).toEqual(['pz'])

    // 轮2：逐出后（堆内没了、仍 parked）→ 不写不删，清单不摘除（head 与已落盘
    // 一致即 null，pids 仍含 pz）
    const plan2 = strategy.plan(stateWith({}, { pz: true }))
    expect(plan2.writes).toEqual([])
    expect(plan2.deletes).toEqual([])
    expect(plan2.head).toBeNull()

    // 轮3：删会话解除 parked（且不在堆）→ 分区进 deletes，清单摘除
    const plan3 = strategy.plan(stateWith({}, {}))
    expect(plan3.deletes).toEqual(['pz'])
    expect(JSON.parse(plan3.head ?? '{}').pids).toEqual([])
  })

  it('洞2（端到端）：逐出 parked 后删其所属会话，盘面分区被清理', async () => {
    // activePipelineId 播 null：避免 ds 因「持久化活跃位」进保护集而逐不出
    seedPartitions([{ pid: 'ds', messages: [msg('ds-m1', 1)] }], null)
    const { store, cache } = await bootStore()
    // 造 parked 管道（真实逐出路径：flush → 复核 → 退场）
    store.setState({
      messagesByPipeline: { ds: [msg('ds-m1', 1)] },
      pipelineSessionMap: { ds: 'sess-del' },
    } as Partial<PipelineMessageState>)
    await advance()
    await cache.evictUnusedPipelines()
    await settle()
    expect(store.getState().diskOnlyPids.ds).toBe(true)
    expect(partitionExists('ds')).toBe(true)

    // parked 期间的 flush（洞2 孤儿成因：此轮 flush 若把 ds 从清单摘除，
    // 之后删会话就再也推不出 deletes）
    await advance()
    expect(partitionExists('ds')).toBe(true)

    // 删其所属会话（真实 deleteSession；mock 边界仅 API 与 WS）
    const { queryClient } = await import('@/services/query/queryClient')
    const { queryKeys } = await import('@/services/query/queryKeys')
    queryClient.clear()
    queryClient.setQueryData(queryKeys.sessions, [makeSessionFactory('sess-del', 'ds')()])
    mockDeleteSessionApi.mockResolvedValueOnce(undefined)
    const { useSessionListStore } = await import('@/stores/sessionListStore')
    await useSessionListStore.getState().deleteSession('sess-del')
    await advance()

    expect(idb.data.has(`${BASE}::p:ds`)).toBe(false)
    expect(store.getState().diskOnlyPids.ds).toBeUndefined()
  })
})

describe('pipelineMessageMerge.mergeHydratedWithLive（读盘与活存合并语义）', () => {
  it('恢复集与活存按 id/cmid 去重合并、流式残影被过滤、各自保序', async () => {
    const { mergeHydratedWithLive } = (await import('@/stores/pipelineMessageMerge')) as typeof mergeMod
    // 同 id：活存（更晚）胜
    const restoredSame = [msg('d1', 1, { content: 'disk-old' }), msg('d2', 2)]
    const liveSame = [msg('d1', 1, { content: 'live-new' })]
    expect(mergeHydratedWithLive(restoredSame, liveSame).map((m) => m.content)).toEqual(['live-new', 'x'])

    // 同 cmid：乐观 user（活存）胜，权威盘版（无 recordId 认领）让位
    const restoredUser = [msg('server-u', 5, { role: 'user', content: '权威', clientMessageId: 'c1' } as Partial<Message>)]
    const liveUser = [msg('uuid-1', 0, { role: 'user', content: '乐观', clientMessageId: 'c1' } as Partial<Message>)]
    const mergedUser = mergeHydratedWithLive(restoredUser, liveUser)
    expect(mergedUser).toHaveLength(1)
    expect(mergedUser[0].id).toBe('uuid-1')

    // 盘版 streaming 残影不复活
    const restoredStreaming = [msg('ghost', 1, { status: 'streaming', content: '半截' })]
    expect(mergeHydratedWithLive(restoredStreaming, [])).toEqual([])

    // 空活存 → 盘面直出
    expect(mergeHydratedWithLive([msg('z1', 1)], []).map((m) => m.id)).toEqual(['z1'])
  })
})

describe('pipelineMessagePersistence.parsePipelinePartitionEnvelope（分区读回解析）', () => {
  it('v2 信封还原 null-content；v1 直通；非法信封返回 null；meta 按键投影', async () => {
    const { parsePipelinePartitionEnvelope } = (await import('@/stores/pipelineMessagePersistence')) as
      typeof persistenceMod
    // v2：content 与文本 part 重复 → 落盘为 null（唯一文本 part 留内容）→ 读回还原
    const deduped = {
      ...msg('v2-1', 1, { content: 'same', parts: [{ type: 'text', content: 'same', state: 'done' }] }),
      content: null,
    }
    const v2 = parsePipelinePartitionEnvelope({
      size: 5,
      v: 2,
      messages: [deduped],
      meta: { sessionId: 's1', bottomCursor: 7 },
    })
    expect(v2!.messages[0].content).toBe('same')
    expect(v2!.meta.sessionId).toBe('s1')
    expect(v2!.meta.bottomCursor).toBe(7)
    expect(v2!.meta.pipeline).toBeUndefined()

    // v1（无 v 标记）：直通
    const v1 = parsePipelinePartitionEnvelope({ size: 5, messages: [msg('v1-1', 1)], meta: {} })
    expect(v1!.messages[0].id).toBe('v1-1')

    // 非法：messages 非数组
    expect(parsePipelinePartitionEnvelope({ size: 5, meta: {} })).toBeNull()
    expect(parsePipelinePartitionEnvelope(null)).toBeNull()
  })
})

/** collectProtectedPids 的测试面（保护集含活跃/流式/压缩/停止/壳/外部提供方） */
function collectProtected(cache: Cache, state: PipelineMessageState): string[] {
  const stateAny = state as PipelineMessageState & Record<string, unknown>
  return [...cache.collectProtectedPids({
    ...stateAny,
    streamingState: stateAny.streamingState ?? {},
    compressingByPipeline: stateAny.compressingByPipeline ?? {},
    stoppingByPipeline: stateAny.stoppingByPipeline ?? {},
    awaitingReplyByPipeline: stateAny.awaitingReplyByPipeline ?? {},
  } as PipelineMessageState)]
}
