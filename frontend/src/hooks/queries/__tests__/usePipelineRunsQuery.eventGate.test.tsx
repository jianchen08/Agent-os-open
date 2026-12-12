// @feature: FP-T12 前端连接层/渲染链路 | @ci: frontend-test
/**
 * pipelineStates 事件驱动失效门契约（WS 事件源 → GET /api/v1/pipelines/state 重拉）。
 *
 * 内核单次 state 聚合是重载端点：事件（cost_update / run_failed / WS 重连）驱动的
 * 重拉必须合并——尾随去抖、两次重拉最小间隔、页面隐藏期间零请求（回可见补一次）、
 * 新重拉到来时取消在途（同端点不并发）；用户动作后的即时失效不受门控影响。
 *
 * mock 边界：axios 传输层（含 AbortSignal 取消语义）、文档可见性、定时器
 * （fake clock）、GlobalWebSocket（重连事件源）。TanStack Query、queryClient
 * 单例、事件 handler、zustand store 全真实链路。
 */
import { QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, renderHook } from '@testing-library/react'
import { CanceledError } from 'axios'
import React from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { API_ENDPOINTS } from '@/constants/api'
import { WS_LOCAL_EVENTS } from '@/constants/websocket'
import { invalidatePipelineStates, usePipelineStatesQuery } from '@/hooks/queries/usePipelineRunsQuery'
import { useRealtimeEvents } from '@/hooks/useRealtimeEvents'
import { queryClient } from '@/services/query/queryClient'
import { queryKeys } from '@/services/query/queryKeys'
import { handleRunFailed } from '@/services/websocket/streaming/handlers/streamHandler'
import { handleCostUpdate } from '@/services/websocket/streaming/lifecycleHandlers'
import { useNotificationStore } from '@/stores/notificationStore'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'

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

/** 一次 states 请求的传输层记录 */
interface StatesCall {
  /** 发起时刻（受控时钟） */
  at: number
  signal: AbortSignal | undefined
  /** 离开在途态的时刻；null = 仍在途 */
  settledAt: number | null
  aborted: boolean
}

const PIPELINE_ID = 'pipe-gate-1'
const STATE_PATH = API_ENDPOINTS.PIPELINES.STATE
/** 去抖窗 / 最小间隔（与实现同值；断言用场景时间线推导，不直接抄常量） */
const BURST_SPACING_MS = 300
const BURST_COUNT = 10
/** 从事件到重拉的上界（尾随去抖 ≤5s 的验收线） */
const MAX_DEBOUNCE_MS = 5_000
/** 两次事件驱动重拉的最小间隔（验收线） */
const MIN_GAP_MS = 10_000

let stateCalls: StatesCall[] = []
let liveRequests = 0
let maxLiveRequests = 0
/** 按发起顺序安排各请求的响应耗时（耗尽后立即返回） */
let latencyPlan: number[] = []
let responseSeq = 0

function installTransport(): void {
  apiGet.mockImplementation((url: string, config?: { signal?: AbortSignal }) => {
    if (!String(url).startsWith(STATE_PATH)) return Promise.resolve({ data: { items: [] } })
    const call: StatesCall = { at: Date.now(), signal: config?.signal, settledAt: null, aborted: false }
    stateCalls.push(call)
    liveRequests += 1
    maxLiveRequests = Math.max(maxLiveRequests, liveRequests)
    const latency = latencyPlan.shift() ?? 0
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        call.settledAt = Date.now()
        liveRequests -= 1
        responseSeq += 1
        resolve({
          data: {
            items: [
              {
                pipeline_id: PIPELINE_ID,
                source: 'memory',
                state: { run_status: 'completed', title: `v${responseSeq}` },
              },
            ],
          },
        })
      }, latency)
      config?.signal?.addEventListener('abort', () => {
        clearTimeout(timer)
        if (call.settledAt !== null) return
        call.settledAt = Date.now()
        call.aborted = true
        liveRequests -= 1
        reject(new CanceledError('canceled'))
      })
    })
  })
}

/** 各用例使用互不重叠的受控时钟起点：事件门的「上次重拉时刻」是模块级状态，
 *  相邻用例的时钟不得落在彼此的最小间隔窗内 */
let clockEpoch = Date.UTC(2026, 11, 9)

async function advance(ms: number): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

/** 冲洗已就绪的微任务与零延时通知（受控时钟前进 1ms） */
function flush(): Promise<void> {
  return advance(1)
}

function setVisibility(state: 'visible' | 'hidden'): void {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state })
  // 真实 visibilitychange 冒泡到 window（TanStack focusManager 监听 window）
  document.dispatchEvent(new Event('visibilitychange', { bubbles: true }))
}

function fireCostUpdate(): void {
  handleCostUpdate({
    type: 'cost_update',
    data: { pipeline_id: PIPELINE_ID, total_tokens: 100, input_tokens: 80, output_tokens: 20 },
  })
}

function fireRunFailed(): void {
  handleRunFailed({
    data: {
      pipeline_id: PIPELINE_ID,
      _threadId: 'thread-gate-1',
      status: 'failed',
      stop_reason: 'error',
      run_id: 'run-gate-1',
    },
  } as never)
}

function emitWs(event: string, payload: unknown): void {
  for (const cb of [...(wsListeners.get(event) ?? [])]) cb(payload)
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

/** 相邻请求发起间隔（ms） */
function gapsOf(calls: StatesCall[]): number[] {
  return calls.slice(1).map((c, i) => c.at - calls[i].at)
}

beforeEach(() => {
  clockEpoch += 3_600_000
  vi.useFakeTimers({ now: clockEpoch })
  stateCalls = []
  liveRequests = 0
  maxLiveRequests = 0
  latencyPlan = []
  responseSeq = 0
  apiGet.mockReset()
  installTransport()
  useNotificationStore.getState().clearAll()
  usePipelineMessageStore.setState({
    messagesByPipeline: {},
    streamingState: {},
    activePipelineId: null,
  } as never)
})

afterEach(() => {
  cleanup()
  // 回可见：让挂起的隐藏期补拉在无观察者时落空，避免跨用例残留监听
  setVisibility('visible')
  queryClient.clear()
  vi.useRealTimers()
})

describe('页面隐藏期间事件驱动失效不重拉（AC-2）', () => {
  it('cost_update：隐藏期零请求，回可见恰好补 1 次', async () => {
    const view = await mountConsumer()
    expect(stateCalls).toHaveLength(1)
    setVisibility('hidden')

    await act(async () => {
      fireCostUpdate()
    })
    await advance(60_000)
    expect(stateCalls).toHaveLength(1)

    setVisibility('visible')
    await flush()
    expect(stateCalls).toHaveLength(2)
    await advance(60_000)
    expect(stateCalls).toHaveLength(2)
    view.unmount()
  })

  it('run_failed：隐藏期零请求，回可见恰好补 1 次', async () => {
    const view = await mountConsumer()
    setVisibility('hidden')

    await act(async () => {
      fireRunFailed()
    })
    await advance(60_000)
    expect(stateCalls).toHaveLength(1)

    setVisibility('visible')
    await flush()
    expect(stateCalls).toHaveLength(2)
    view.unmount()
  })

  it('WS 重连：隐藏期 states 零请求，回可见恰好补 1 次', async () => {
    const view = await mountConsumer()
    const realtime = renderHook(() => useRealtimeEvents())
    setVisibility('hidden')

    await act(async () => {
      emitWs(WS_LOCAL_EVENTS.RECONNECTED, {})
    })
    await advance(60_000)
    expect(stateCalls).toHaveLength(1)

    setVisibility('visible')
    await flush()
    expect(stateCalls).toHaveLength(2)
    realtime.unmount()
    view.unmount()
  })

  it('隐藏期多个事件源先后到达：仍只合并成回可见后的 1 次', async () => {
    const view = await mountConsumer()
    const realtime = renderHook(() => useRealtimeEvents())
    setVisibility('hidden')

    await act(async () => {
      fireCostUpdate()
    })
    await advance(10_000)
    await act(async () => {
      fireRunFailed()
      emitWs(WS_LOCAL_EVENTS.RECONNECTED, {})
    })
    await advance(120_000)
    expect(stateCalls).toHaveLength(1)

    setVisibility('visible')
    await flush()
    expect(stateCalls).toHaveLength(2)
    realtime.unmount()
    view.unmount()
  })
})

describe('事件去抖与最小间隔（AC-4）', () => {
  it('3s 内连发 10 次事件：只重拉 1 次，且落在末次事件后 5s 内', async () => {
    const view = await mountConsumer()
    let lastEventAt = Date.now()
    for (let i = 0; i < BURST_COUNT; i++) {
      await act(async () => {
        lastEventAt = Date.now()
        fireCostUpdate()
      })
      await advance(BURST_SPACING_MS)
    }
    expect(stateCalls).toHaveLength(1)

    await advance(MAX_DEBOUNCE_MS)
    expect(stateCalls).toHaveLength(2)
    const refetchDelay = (stateCalls[1]?.at ?? 0) - lastEventAt
    expect(refetchDelay).toBeGreaterThanOrEqual(0)
    expect(refetchDelay).toBeLessThanOrEqual(MAX_DEBOUNCE_MS)
    view.unmount()
  })

  it('重拉后 1s 再来事件：下一次重拉不早于上次重拉后 10s', async () => {
    const view = await mountConsumer()
    await act(async () => {
      fireCostUpdate()
    })
    // 首次重拉落在去抖窗（3s）末，此刻距它 1s
    await advance(MAX_DEBOUNCE_MS - 1_000)
    expect(stateCalls).toHaveLength(2)

    await act(async () => {
      fireCostUpdate()
    })
    await advance(8_000)
    expect(stateCalls).toHaveLength(2)
    await advance(2_000)
    expect(stateCalls).toHaveLength(3)
    expect(gapsOf(stateCalls.slice(1))[0]).toBeGreaterThanOrEqual(MIN_GAP_MS)
    view.unmount()
  })

  it('对照：重拉 10s 之后才来的事件按去抖窗落地，不被最小间隔推迟', async () => {
    const view = await mountConsumer()
    await act(async () => {
      fireCostUpdate()
    })
    await advance(MAX_DEBOUNCE_MS + MIN_GAP_MS + 5_000)
    const before = stateCalls.length

    await act(async () => {
      fireCostUpdate()
    })
    await advance(MAX_DEBOUNCE_MS)
    expect(stateCalls).toHaveLength(before + 1)
    view.unmount()
  })

  it('事件每秒连发 40s：重拉既不饿死也不突破最小间隔', async () => {
    const view = await mountConsumer()
    const firstEventAt = Date.now()
    for (let i = 0; i < 40; i++) {
      await act(async () => {
        fireCostUpdate()
      })
      await advance(1_000)
    }
    const refetches = stateCalls.slice(1)
    expect(refetches.length).toBeGreaterThanOrEqual(3)
    expect(gapsOf(refetches).every((gap) => gap >= MIN_GAP_MS)).toBe(true)
    expect((refetches[0]?.at ?? 0) - firstEventAt).toBeLessThanOrEqual(MAX_DEBOUNCE_MS)
    view.unmount()
  })

  it('用户动作后的即时失效不经门控：最小间隔窗内也立即重拉', async () => {
    const view = await mountConsumer()
    await act(async () => {
      fireCostUpdate()
    })
    await advance(MAX_DEBOUNCE_MS)
    expect(stateCalls).toHaveLength(2)

    await advance(1_000)
    // 删除管道 / 调试页动作后的对账路径（直接失效，不经事件门）
    await act(async () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.pipelineStates })
    })
    await flush()
    expect(stateCalls).toHaveLength(3)
    view.unmount()
  })

  it('事件到达即标记过期（挂载中的新观察方不会读到未过期的旧数据）', async () => {
    const view = await mountConsumer()
    expect(queryClient.getQueryState(queryKeys.pipelineStates)?.isInvalidated).toBe(false)

    invalidatePipelineStates()

    expect(queryClient.getQueryState(queryKeys.pipelineStates)?.isInvalidated).toBe(true)
    expect(stateCalls).toHaveLength(1)
    view.unmount()
  })
})

describe('新重拉到来时取消在途（AC-5）', () => {
  it('在途的事件驱动请求被 AbortSignal 取消，同端点不并发', async () => {
    latencyPlan = [0, 30_000, 0]
    const view = await mountConsumer()
    await act(async () => {
      fireCostUpdate()
    })
    await advance(MAX_DEBOUNCE_MS)
    expect(stateCalls).toHaveLength(2)
    expect(stateCalls[1]?.settledAt).toBeNull()

    // 距上次重拉已满最小间隔，上一次（30s 慢响应）仍在途
    await advance(MIN_GAP_MS)
    await act(async () => {
      fireCostUpdate()
    })
    await advance(MAX_DEBOUNCE_MS)
    expect(stateCalls).toHaveLength(3)

    expect(stateCalls[1]?.aborted).toBe(true)
    expect(stateCalls[1]?.settledAt).toBe(stateCalls[2]?.at)
    expect(stateCalls[2]?.aborted).toBe(false)
    expect(maxLiveRequests).toBe(1)

    // 被取消的请求不污染缓存：旧数据保留，新数据照常到达，无错误态
    await flush()
    expect(view.result.current.status).toBe('success')
    expect(view.result.current.error).toBeNull()
    expect(view.result.current.data?.[PIPELINE_ID]?.state.title).toBe('v2')
    view.unmount()
  })

  it('用户动作的即时失效同样取消在途（取消与触发源无关）', async () => {
    latencyPlan = [0, 30_000, 0]
    const view = await mountConsumer()
    await act(async () => {
      fireCostUpdate()
    })
    await advance(MAX_DEBOUNCE_MS)
    expect(stateCalls).toHaveLength(2)

    await advance(2_000)
    await act(async () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.pipelineStates })
    })
    await flush()

    expect(stateCalls).toHaveLength(3)
    expect(stateCalls[1]?.aborted).toBe(true)
    expect(maxLiveRequests).toBe(1)
    view.unmount()
  })

  it('首载在途时事件到达：并入在途请求，不另发也不取消', async () => {
    latencyPlan = [15_000]
    const view = await mountConsumer()
    expect(stateCalls).toHaveLength(1)

    await advance(1_000)
    await act(async () => {
      fireCostUpdate()
    })
    await advance(MAX_DEBOUNCE_MS)
    expect(stateCalls).toHaveLength(1)

    await advance(20_000)
    expect(stateCalls).toHaveLength(1)
    expect(stateCalls[0]?.aborted).toBe(false)
    expect(stateCalls[0]?.settledAt).not.toBeNull()
    view.unmount()
  })
})

describe('可见状态下的行为等价（AC-7）', () => {
  it('事件后数据照常到达消费方', async () => {
    const view = await mountConsumer()
    expect(view.result.current.data?.[PIPELINE_ID]?.state.title).toBe('v1')

    await act(async () => {
      fireCostUpdate()
    })
    await advance(MAX_DEBOUNCE_MS)

    expect(view.result.current.data?.[PIPELINE_ID]?.state.title).toBe('v2')
    view.unmount()
  })

  it('事件驱动重拉失败不丢旧数据', async () => {
    const view = await mountConsumer()
    apiGet.mockImplementationOnce(() => Promise.reject(new Error('boom')))
    await act(async () => {
      fireCostUpdate()
    })
    await advance(MAX_DEBOUNCE_MS)
    await flush()

    expect(view.result.current.data?.[PIPELINE_ID]?.state.title).toBe('v1')
    view.unmount()
  })
})
