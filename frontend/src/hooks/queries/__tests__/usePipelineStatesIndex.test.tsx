// @feature FP-T12 前端连接层/渲染链路（FE-10 管道状态索引化契约） | @ci: frontend-test
/**
 * pipelineStates 索引化与事件驱动刷新契约（FE-10：管道状态索引化与事件驱动）。
 *
 * 四条契约：
 * - AC-A 索引常驻：query 缓存只落白名单投影行（13 键 = 始终可见界面消费面；
 *   错误正文与 LLM 观测字段不进内存），两个小组件不再挂全量列表。
 * - AC-B 不轮询：索引 5min 单一低频兜底（30s 轮询废除）；事件
 *   （cost_update/run_failed）带管道坐标时按 ids= 点拉变更管道，未变更行
 *   原样保留；WS 重连不带坐标 → updated_since 增量对账；小组件零轮询。
 * - AC-C 全量只给按需：单管道全量行（错误正文/LLM 观测）只按 ids= 点拉，
 *   独立键缓存（小组件与详情展开共用）。
 * - AC-D 单一入口：管道状态列表全应用收敛到一个索引 hook（一键一请求）；
 *   单管道全量收敛到详情点拉 hook（同键共享）。
 *
 * mock 边界：axios 传输层（记录请求参数）、GlobalWebSocket（重连事件源）、
 * 定时器（fake clock）。TanStack Query、queryClient 单例、两个小组件真实链路。
 */
import { QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render, renderHook } from '@testing-library/react'
import React from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ContextUsageWidget } from '@/components/schema/widgets/ContextUsageWidget'
import { ModelSelectWidget } from '@/components/schema/widgets/ModelSelectWidget'
import { API_ENDPOINTS } from '@/constants/api'
import { PIPELINE_STATE_INDEX_KEYS } from '@/constants/pipelineState'
import { PIPELINE_STATES_FALLBACK_INTERVAL } from '@/constants/query'
import { WS_LOCAL_EVENTS } from '@/constants/websocket'
import {
  resetPipelineStatesSync,
  usePipelineStateDetailQuery,
  usePipelineStatesQuery,
} from '@/hooks/queries/usePipelineRunsQuery'
import { useRealtimeEvents } from '@/hooks/useRealtimeEvents'
import { queryClient } from '@/services/query/queryClient'
import { handleCostUpdate } from '@/services/websocket/streaming/lifecycleHandlers'
import { useAgentTabStore } from '@/stores/agentTabStore'

// ── 外部依赖桩（axios 传输层 / WebSocket 连接单例）──────────────────────────

const { apiGet } = vi.hoisted(() => ({ apiGet: vi.fn() }))
vi.mock('@/services/api/client', () => {
  const client = Object.assign(vi.fn(), { get: (...args: unknown[]) => apiGet(...args) })
  return { default: client, apiClient: client }
})

const wsListeners = new Map<string, Set<(payload: unknown) => void>>()
vi.mock('@/services/websocket/GlobalWebSocket', () => ({
  globalWS: {
    subscribe: (event: string, cb: (payload: unknown) => void) => {
      if (!wsListeners.has(event)) wsListeners.set(event, new Set())
      wsListeners.get(event)?.add(cb)
    },
    unsubscribe: (event: string, cb: (payload: unknown) => void) => {
      wsListeners.get(event)?.delete(cb)
    },
    connect: vi.fn(),
    wasKickedByReplacement: () => false,
    status: 'connected',
  },
}))
vi.mock('@/services/auth/tokenLifecycle', () => ({ ensureFreshToken: vi.fn() }))

// 模型注册表（useLlmConfigQuery）：ModelSelectWidget 停留值反查的注册表数据源
// （真实链路走插件配置端点链，与本文件的 states 契约无关，按既有模式桩掉）
vi.mock('@/hooks/queries/useLlmQueries', () => ({
  useLlmConfigQuery: () => ({
    data: {
      models: { 'gw-minimax': { model_name: 'MiniMax-M3', display_name: 'MiniMax M3' } },
    },
  }),
}))

/** states 请求记录（参数面即契约：view=compact / ids= / updated_since） */
interface StatesCall {
  params: Record<string, string> | undefined
}

const STATE_PATH = API_ENDPOINTS.PIPELINES.STATE
/** 事件门尾随去抖上界（与实现同值口径；场景时间线推导） */
const MAX_DEBOUNCE_MS = 5_000

let stateCalls: StatesCall[] = []
/** 按消费顺序排队的 states 响应（耗尽后回空表） */
let stateResponses: Array<{ items: unknown[]; server_time?: string }> = []

function installTransport(): void {
  apiGet.mockImplementation((url: string, config?: { params?: Record<string, string> }) => {
    if (!String(url).startsWith(STATE_PATH)) {
      return Promise.resolve({ data: {} })
    }
    stateCalls.push({ params: config?.params })
    const next = stateResponses.shift() ?? { items: [] }
    return Promise.resolve({ data: next })
  })
}

/** 各用例互不重叠的受控时钟起点：事件门的「上次重拉时刻」是模块级状态 */
let clockEpoch = Date.UTC(2026, 11, 11)

async function advance(ms: number): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

/** 冲洗已就绪的微任务与零延时通知 */
async function flush(): Promise<void> {
  await advance(1)
}

function fireCostUpdate(pipelineId: string): void {
  handleCostUpdate({
    type: 'cost_update',
    data: { pipeline_id: pipelineId, total_tokens: 100, input_tokens: 80, output_tokens: 20 },
  })
}

function emitWs(event: string, payload: unknown): void {
  for (const cb of [...(wsListeners.get(event) ?? [])]) cb(payload)
}

/** 管道 state 行（含白名单与非白名单键，投影断言用） */
function stateRow(pipelineId: string, state: Record<string, unknown>): Record<string, unknown> {
  return { pipeline_id: pipelineId, source: 'memory', state }
}

/** 挂一个只读缓存的消费方（不轮询，隔离出纯事件驱动的请求） */
async function mountConsumer() {
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  )
  const view = renderHook(() => usePipelineStatesQuery(false), { wrapper })
  await flush()
  return view
}

/** 挂两个常驻小组件（真实链路：agentTabStore 提供当前管道坐标） */
function seedActiveTab(pipelineId: string): void {
  useAgentTabStore.setState({
    tabs: [
      {
        id: `sub-${pipelineId}`,
        agentId: 'task-object-id-not-agent-config',
        agentName: '子任务',
        agentLevel: 2 as const,
        taskId: pipelineId,
        parentRecordId: pipelineId,
        pipelineRunId: pipelineId,
        path: ['主管道', '子任务'],
        status: 'completed' as const,
        hasUnread: false,
        canClose: true,
        messages: [],
      },
    ],
    activeTabId: `sub-${pipelineId}`,
  } as never)
}

function renderBothWidgets(): ReturnType<typeof render> {
  return render(
    <QueryClientProvider client={queryClient}>
      <ModelSelectWidget value={{}} />
      <ContextUsageWidget modelName="fallback-m" />
    </QueryClientProvider>,
  )
}

/** pipeline-states 命名空间下指定键长的缓存条目数（1=索引，3=单管道详情） */
function cacheEntriesOfKeyLength(keyLength: number): number {
  return queryClient
    .getQueryCache()
    .getAll()
    .filter((q) => q.queryKey[0] === 'pipeline-states' && q.queryKey.length === keyLength).length
}

beforeEach(() => {
  clockEpoch += 3_600_000
  vi.useFakeTimers({ now: clockEpoch })
  stateCalls = []
  stateResponses = []
  apiGet.mockReset()
  installTransport()
})

afterEach(() => {
  cleanup()
  queryClient.clear()
  resetPipelineStatesSync()
  useAgentTabStore.setState({ tabs: [], activeTabId: null })
  vi.useRealTimers()
})

describe('AC-A 索引常驻：缓存只落白名单投影', () => {
  it('投影行带折叠行/行级菜单消费键；错误正文与 LLM 观测键不进内存', async () => {
    stateResponses.push({
      items: [
        stateRow('pA', {
          title: '任务A',
          run_status: 'failed',
          mode: 'coding',
          'agent.id': 'dev_agent',
          'task.status': 'failed',
          'task.failure_class': 'llm_error',
          'lineage.origin_session_id': 'sess-root',
          'task.ws_meta': { path: '/ws/a' },
          // 错误正文五键（FE-10 裁定：不常驻，全文走详情按需点拉）
          raw_error: '第一行短因\n第二行堆栈',
          'run.plugin_errors': [{ plugin_id: 'x', message: 'e'.repeat(500) }],
          'task.failure_reason': 'r'.repeat(500),
          run_stop_reason: 'limit',
          suspended_reason: 'drain',
          // LLM 观测四键（只有当前管道消费面 → 详情点拉）
          llm_model: 'MiniMax-M3',
          'context_window': 1_000_000,
          'track.llm_usage': { last_input_tokens: 10 },
          'context.compression': { status: 'applied' },
          // 其余非白名单键（此前全量常驻的组成）
          'task.description': 'd'.repeat(1000),
          'task.eval_summary': { score: 1 },
          metadata: { big: 'blob' },
          session_id: 'sess-1',
          'cost_control.total_tokens': 123,
        }),
      ],
      server_time: '2026-12-11T10:00:00Z',
    })

    const view = await mountConsumer()
    const entry = view.result.current.data?.pA
    expect(entry?.pipeline_id).toBe('pA')
    expect(entry?.state.title).toBe('任务A')
    expect(entry?.state.run_status).toBe('failed')
    expect(entry?.state.mode).toBe('coding')
    expect(entry?.state['agent.id']).toBe('dev_agent')
    expect(entry?.state['task.failure_class']).toBe('llm_error')
    expect(entry?.state['task.ws_meta']?.path).toBe('/ws/a')
    // 错误正文五键不落缓存（run_status + task.failure_class 承载「有无失败」）
    expect(entry?.state).not.toHaveProperty('raw_error')
    expect(entry?.state).not.toHaveProperty('run.plugin_errors')
    expect(entry?.state).not.toHaveProperty('task.failure_reason')
    expect(entry?.state).not.toHaveProperty('run_stop_reason')
    expect(entry?.state).not.toHaveProperty('suspended_reason')
    // LLM 观测四键不落缓存（小组件走单管道点拉）
    expect(entry?.state).not.toHaveProperty('llm_model')
    expect(entry?.state).not.toHaveProperty('context_window')
    expect(entry?.state).not.toHaveProperty('track.llm_usage')
    expect(entry?.state).not.toHaveProperty('context.compression')
    // 其余非白名单键
    expect(entry?.state).not.toHaveProperty('task.description')
    expect(entry?.state).not.toHaveProperty('task.eval_summary')
    expect(entry?.state).not.toHaveProperty('metadata')
    expect(entry?.state).not.toHaveProperty('session_id')
    expect(entry?.state).not.toHaveProperty('cost_control.total_tokens')
    view.unmount()
  })

  it('请求带 view=compact + fields=13 白名单键；旧内核忽略 fields 返回全量仍正确投影', async () => {
    stateResponses.push({ items: [], server_time: '2026-12-11T10:00:00Z' })
    const view = await mountConsumer()
    expect(stateCalls[0]?.params?.view).toBe('compact')
    // FP-PSLIST AC-5：fields= 白名单随请求下发（传输面收窄）；键集恰为 13 键
    expect(stateCalls[0]?.params?.fields).toBe(PIPELINE_STATE_INDEX_KEYS.join(','))
    expect((stateCalls[0]?.params?.fields ?? '').split(',')).toEqual([
      ...PIPELINE_STATE_INDEX_KEYS,
    ])
    view.unmount()
  })

  it('旧内核兼容：请求带 fields 但响应为全量形态 → 客户端投影照旧不 400', async () => {
    // 旧内核查询结构体没有 fields 字段，axum Query 静默忽略未知参数 → 返回
    // 全量形态（本响应即带白名单外键）；客户端投影是幂等二次收窄
    stateResponses.push({
      items: [
        stateRow('pOld', {
          title: '旧内核管道',
          run_status: 'running',
          'task.description': 'd'.repeat(500),
          metadata: { big: 'blob' },
          llm_model: 'm9',
        }),
      ],
      server_time: '2026-12-11T10:00:00Z',
    })
    const view = await mountConsumer()
    // 请求确实携带了旧内核不认识的 fields=（且成功拿到 200 形态的响应）
    expect(stateCalls[0]?.params?.fields).toContain('title')
    const entry = view.result.current.data?.pOld
    expect(entry?.state.title).toBe('旧内核管道')
    expect(entry?.state.run_status).toBe('running')
    expect(entry?.state).not.toHaveProperty('task.description')
    expect(entry?.state).not.toHaveProperty('metadata')
    expect(entry?.state).not.toHaveProperty('llm_model')
    view.unmount()
  })
})

describe('AC-B 索引兜底：5min 单一低频（30s 轮询废除）', () => {
  it('索引 query 以 5min 兜底间隔轮询：30s 处零请求，5min 恰一次', async () => {
    stateResponses.push({ items: [], server_time: '2026-12-11T10:00:00Z' })
    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    )
    const view = renderHook(() => usePipelineStatesQuery(PIPELINE_STATES_FALLBACK_INTERVAL), {
      wrapper,
    })
    await flush()
    expect(stateCalls).toHaveLength(1)

    await advance(31_000)
    expect(stateCalls).toHaveLength(1)

    await advance(5 * 60_000)
    expect(stateCalls).toHaveLength(2)
    view.unmount()
  })
})

describe('AC-B 小组件零轮询：改挂单管道点拉', () => {
  it('两个小组件挂载只发一次 ids= 点拉，30s 与 5min 处零轮询、零索引条目', async () => {
    stateResponses.push({
      items: [stateRow('pA', { llm_model: 'm1', 'context_window': 1000 })],
    })
    seedActiveTab('pA')
    const view = renderBothWidgets()
    await flush()
    expect(stateCalls).toHaveLength(1)
    expect(stateCalls[0]?.params?.ids).toBe('pA')
    expect(stateCalls[0]?.params?.view).toBe('compact')
    // 详情点拉刻意不带 fields=：它要的正是白名单外正文键（llm_model 等）
    expect(stateCalls[0]?.params?.fields).toBeUndefined()

    await advance(31_000)
    expect(stateCalls).toHaveLength(1)
    await advance(5 * 60_000)
    expect(stateCalls).toHaveLength(1)

    // 小组件不再挂全量索引（AC-A：索引观察者只剩真实列表消费面）
    expect(cacheEntriesOfKeyLength(1)).toBe(0)
    expect(cacheEntriesOfKeyLength(3)).toBe(1)
    view.unmount()
  })

  it('小组件从点拉行读模型真值（llm_model → 选择器停留值）', async () => {
    stateResponses.push({
      items: [stateRow('pA', { llm_model: 'MiniMax-M3' })],
    })
    seedActiveTab('pA')
    const view = renderBothWidgets()
    // fake timers 下不用 waitFor（其内部定时器被冻结）：advance 驱动微任务与重渲染
    let title = ''
    for (let i = 0; i < 20; i++) {
      await advance(10)
      title = document.querySelector('.ant-select-content')?.getAttribute('title') ?? ''
      if (title) break
    }
    expect(title).toBe('MiniMax M3')
    view.unmount()
  })
})

describe('AC-B 事件驱动：ids= 点拉变更管道', () => {
  it('cost_update 携带管道坐标：重拉请求带 ids= 点拉，未变更行引用原样保留', async () => {
    stateResponses.push({
      items: [
        stateRow('pA', { title: 'v1', run_status: 'running' }),
        stateRow('pB', { title: 'b' }),
      ],
      server_time: '2026-12-11T10:00:00Z',
    })
    const view = await mountConsumer()
    const pABefore = view.result.current.data?.pA
    expect(pABefore?.state.title).toBe('v1')

    stateResponses.push({ items: [stateRow('pipe-x', { title: 'x', run_status: 'running' })] })
    await act(async () => {
      fireCostUpdate('pipe-x')
    })
    await advance(MAX_DEBOUNCE_MS)

    expect(stateCalls).toHaveLength(2)
    expect(stateCalls[1]?.params?.ids).toBe('pipe-x')
    expect(stateCalls[1]?.params?.view).toBe('compact')
    // 事件点拉与全量/增量同口径：fields= 白名单随行（传输面收窄三形态一致）
    expect(stateCalls[1]?.params?.fields).toBe(PIPELINE_STATE_INDEX_KEYS.join(','))
    const data = view.result.current.data
    expect(data?.['pipe-x']?.state.title).toBe('x')
    // 未变更行不重拉：引用保留（增量合并语义）
    expect(data?.pA).toBe(pABefore)
    expect(data?.pB?.state.title).toBe('b')
    view.unmount()
  })

  it('WS 重连不带管道坐标：updated_since 增量对账（不带 ids=）', async () => {
    stateResponses.push({
      items: [stateRow('pA', { title: 'v1' })],
      server_time: '2026-12-11T10:00:00Z',
    })
    const view = await mountConsumer()
    const realtime = renderHook(() => useRealtimeEvents())

    stateResponses.push({ items: [stateRow('pA', { title: 'v2' })] })
    await act(async () => {
      emitWs(WS_LOCAL_EVENTS.RECONNECTED, {})
    })
    await advance(MAX_DEBOUNCE_MS)

    expect(stateCalls).toHaveLength(2)
    expect(stateCalls[1]?.params?.updated_since).toBe('2026-12-11T10:00:00Z')
    expect(stateCalls[1]?.params?.ids).toBeUndefined()
    expect(stateCalls[1]?.params?.fields).toBe(PIPELINE_STATE_INDEX_KEYS.join(','))
    expect(view.result.current.data?.pA?.state.title).toBe('v2')
    realtime.unmount()
    view.unmount()
  })
})

describe('fields= 降级：出口键集缺席（内核 400）自动回退全量 compact', () => {
  /** 传输层：带 fields 的请求一律 400（模拟声明方插件停用/未装后出口键集收缩） */
  function installFieldsRejectingTransport(): void {
    apiGet.mockImplementation((url: string, config?: { params?: Record<string, string> }) => {
      if (!String(url).startsWith(STATE_PATH)) return Promise.resolve({ data: {} })
      const params = config?.params
      stateCalls.push({ params })
      if (params?.fields !== undefined) {
        const err = Object.assign(new Error('fields 含出口键集外键'), {
          isAxiosError: true,
          response: { status: 400, data: { error: { message: 'fields 含出口键集外键' } } },
        })
        return Promise.reject(err)
      }
      const next = stateResponses.shift() ?? { items: [] }
      return Promise.resolve({ data: next })
    })
  }

  it('首个带 fields 请求 400 → 同参去 fields 降级重发，索引投影照旧落缓存', async () => {
    installFieldsRejectingTransport()
    stateResponses.push({
      items: [
        stateRow('pA', {
          title: '任务A',
          run_status: 'running',
          llm_model: 'm9',
          'task.description': 'd'.repeat(500),
        }),
      ],
      server_time: '2026-12-11T10:00:00Z',
    })
    const view = await mountConsumer()

    expect(stateCalls).toHaveLength(2)
    expect(stateCalls[0]?.params?.fields).toBeDefined()
    // 降级重发：同参（view=compact）去 fields
    expect(stateCalls[1]?.params?.fields).toBeUndefined()
    expect(stateCalls[1]?.params?.view).toBe('compact')
    // 全量响应投影照旧（白名单外键不进缓存）
    const entry = view.result.current.data?.pA
    expect(entry?.state.title).toBe('任务A')
    expect(entry?.state.run_status).toBe('running')
    expect(entry?.state).not.toHaveProperty('llm_model')
    expect(entry?.state).not.toHaveProperty('task.description')
    view.unmount()
  })

  it('降级后本会话后续请求不再带 fields=（事件点拉与增量形态均为纯 compact）', async () => {
    installFieldsRejectingTransport()
    stateResponses.push({ items: [], server_time: '2026-12-11T10:00:00Z' })
    const view = await mountConsumer()
    expect(stateCalls).toHaveLength(2) // fields 400 + 降级重发

    // 事件点拉（第 3 次）：ids= 在、fields 不在
    stateResponses.push({ items: [stateRow('pipe-x', { title: 'x' })] })
    await act(async () => {
      fireCostUpdate('pipe-x')
    })
    await advance(MAX_DEBOUNCE_MS)
    expect(stateCalls[2]?.params?.ids).toBe('pipe-x')
    expect(stateCalls[2]?.params?.fields).toBeUndefined()

    // 增量形态（第 4 次，WS 重连不带坐标）：updated_since 在、fields 不在
    const realtime = renderHook(() => useRealtimeEvents())
    stateResponses.push({ items: [stateRow('pA', { title: 'v2' })] })
    await act(async () => {
      emitWs(WS_LOCAL_EVENTS.RECONNECTED, {})
    })
    await advance(MAX_DEBOUNCE_MS + 15_000)
    expect(stateCalls[3]?.params?.fields).toBeUndefined()
    expect(stateCalls[3]?.params?.updated_since).toBe('2026-12-11T10:00:00Z')
    expect(view.result.current.data?.pA?.state.title).toBe('v2')
    realtime.unmount()
    view.unmount()
  })
})

describe('AC-C 全量只给按需：详情/小组件按 ids= 点拉全量行', () => {
  it('详情点拉带 ids= 请求且数据保留白名单外字段（错误全文/LLM 观测可用）', async () => {
    stateResponses.push({
      items: [
        stateRow('pA', {
          title: 'idx',
          run_status: 'failed',
          llm_model: 'm1',
          raw_error: '全文第一行\n堆栈第二行',
          'run.plugin_errors': [{ plugin_id: 'x', message: '全文错误' }],
        }),
      ],
    })
    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    )
    const view = renderHook(() => usePipelineStateDetailQuery('pA'), { wrapper })
    await flush()

    expect(stateCalls[0]?.params?.ids).toBe('pA')
    for (let i = 0; i < 20 && !view.result.current.data; i++) await advance(10)
    expect(view.result.current.data).toBeDefined()
    // 全量行（compact）保留索引剔除的错误正文与 LLM 观测——详情「错误/归因」行
    // 与输入框小组件的数据源
    expect(view.result.current.data?.state['run.plugin_errors']).toEqual([
      { plugin_id: 'x', message: '全文错误' },
    ])
    expect(view.result.current.data?.state.raw_error).toBe('全文第一行\n堆栈第二行')
    expect(view.result.current.data?.state.llm_model).toBe('m1')
    view.unmount()
  })
})

describe('AC-D 单一入口：同管道消费方共享同一点拉条目', () => {
  it('两个小组件同管道：pipeline-states 详情键恰一个缓存条目、恰一次请求', async () => {
    stateResponses.push({
      items: [stateRow('pA', { llm_model: 'm1', 'context_window': 1000 })],
    })
    seedActiveTab('pA')
    const view = renderBothWidgets()
    await flush()
    await flush()

    expect(cacheEntriesOfKeyLength(3)).toBe(1)
    expect(stateCalls).toHaveLength(1)
    view.unmount()
  })
})
