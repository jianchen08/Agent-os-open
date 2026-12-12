// @feature: FP-T12 前端连接层/渲染链路 | @ci: frontend-test
/**
 * 管道 runs/states 轮询契约：同一 queryKey 挂多个消费方时，轮询请求仍按
 * 「一个周期至多一次」推进（不随消费方数量翻倍）。
 *
 * 机理（query-core 5.103.1）：每次 query 状态变更（拉取开始/成功）都会重启全部
 * 观察者的 refetchInterval，相位被重新对齐；在途拉取期间到点的观察者并入同一
 * 请求。本文件把这一契约钉成回归——库升级若改变该语义，多消费方会成倍放大
 * 对 GET /api/v1/pipelines/state（内核重载聚合）与 /pipelines/runs 的调用。
 *
 * mock 边界：仅 axios 传输层与定时器（fake clock）；TanStack Query 全真实链路。
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook } from '@testing-library/react'
import React from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { API_ENDPOINTS } from '@/constants/api'
import { usePipelineRunsQuery, usePipelineStatesQuery } from '../usePipelineRunsQuery'

const apiGet = vi.fn()
vi.mock('@/services/api/client', () => {
  // client.ts 同时有 default 与命名导出 apiClient，两者指向同一 get 以共享调用记录
  const client = Object.assign(vi.fn(), { get: (...args: unknown[]) => apiGet(...args) })
  return { default: client, apiClient: client }
})

/** 轮询周期（与 hook 缺省值同值） */
const PERIOD_MS = 30_000
/** 内核 state 聚合的典型耗时（诊断报告 p50），仅慢响应用例启用 */
const STATE_LATENCY_MS = 7_800
/** 定时器调度抖动容差（fake clock 逐拍推进的毫秒级漂移） */
const TIMER_SLOP_MS = 100

interface WireCall {
  path: string
  at: number
}
let wireCalls: WireCall[] = []
let stateLatencyMs = 0

function callsTo(path: string): WireCall[] {
  return wireCalls.filter((c) => c.path === path)
}

/** 生产同款默认值（services/query/queryClient.ts） */
function makeWrapper() {
  const client = new QueryClient({
    defaultOptions: {
      queries: { staleTime: 30_000, gcTime: 300_000, retry: false, refetchOnWindowFocus: false },
    },
  })
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  )
  return wrapper
}

async function advance(ms: number): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

function setVisibility(state: 'visible' | 'hidden'): void {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state })
  // 真实 visibilitychange 冒泡到 window（TanStack focusManager 监听 window）
  document.dispatchEvent(new Event('visibilitychange', { bubbles: true }))
}

/** 相邻请求起始间隔（ms） */
function gapsOf(calls: WireCall[]): number[] {
  return calls.slice(1).map((c, i) => c.at - calls[i].at)
}

beforeEach(() => {
  vi.useFakeTimers()
  wireCalls = []
  apiGet.mockReset()
  stateLatencyMs = 0
  apiGet.mockImplementation((url: string) => {
    const path = String(url).split('?')[0]
    wireCalls.push({ path, at: Date.now() })
    const latency = path === API_ENDPOINTS.PIPELINES.STATE ? stateLatencyMs : 0
    return new Promise((resolve) =>
      setTimeout(() => resolve({ data: { items: [] } }), latency),
    )
  })
})

afterEach(() => {
  vi.useRealTimers()
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    get: () => 'visible',
  })
})

describe('单一轮询源：多消费方不放大轮询', () => {
  it('states：两个消费组件同时挂载，90s 内轮询恰好 3 次', async () => {
    const wrapper = makeWrapper()
    const first = renderHook(() => usePipelineStatesQuery(), { wrapper })
    const second = renderHook(() => usePipelineStatesQuery(), { wrapper })
    await advance(0)
    const mountCalls = callsTo(API_ENDPOINTS.PIPELINES.STATE).length
    expect(mountCalls).toBeGreaterThanOrEqual(1)

    await advance(3 * PERIOD_MS + TIMER_SLOP_MS)

    // 挂载拉取之外，90s = 3 个周期的轮询恰好 3 次（翻倍则为 6 次）
    expect(callsTo(API_ENDPOINTS.PIPELINES.STATE).length - mountCalls).toBe(3)
    first.unmount()
    second.unmount()
  })

  it('runs：两个消费组件同时挂载，90s 内轮询恰好 3 次', async () => {
    const wrapper = makeWrapper()
    const view = renderHook(
      () => ({ a: usePipelineRunsQuery(), b: usePipelineRunsQuery() }),
      { wrapper },
    )
    await advance(0)
    const mountCalls = callsTo(API_ENDPOINTS.PIPELINES.RUNS).length
    expect(mountCalls).toBeGreaterThanOrEqual(1)

    await advance(3 * PERIOD_MS + TIMER_SLOP_MS)

    expect(callsTo(API_ENDPOINTS.PIPELINES.RUNS).length - mountCalls).toBe(3)
    view.unmount()
  })

  it('states：错峰挂载 + 内核慢响应，任意一个周期内至多 1 次轮询', async () => {
    stateLatencyMs = STATE_LATENCY_MS
    const wrapper = makeWrapper()
    const first = renderHook(() => usePipelineStatesQuery(), { wrapper })
    await advance(7_000)
    const second = renderHook(() => usePipelineStatesQuery(), { wrapper })
    await advance(240_000)

    const polls = callsTo(API_ENDPOINTS.PIPELINES.STATE)
    // 慢响应下节拍 = 响应耗时 + 周期；持续有轮询且相邻间隔不小于一个周期
    expect(polls.length).toBeGreaterThanOrEqual(4)
    expect(gapsOf(polls).every((gap) => gap >= PERIOD_MS)).toBe(true)
    first.unmount()
    second.unmount()
  })

  it('refetchInterval=false 的消费方只读缓存：两个挂载 90s 内零轮询', async () => {
    const wrapper = makeWrapper()
    const view = renderHook(
      () => ({ a: usePipelineStatesQuery(false), b: usePipelineRunsQuery(false) }),
      { wrapper },
    )
    await advance(0)
    const baseline = wireCalls.length

    await advance(3 * PERIOD_MS + TIMER_SLOP_MS)

    expect(wireCalls.length).toBe(baseline)
    view.unmount()
  })

  it('页面隐藏期间不轮询，转回可见后一个周期内恢复', async () => {
    stateLatencyMs = STATE_LATENCY_MS
    const wrapper = makeWrapper()
    const view = renderHook(() => ({ a: usePipelineStatesQuery(), b: usePipelineStatesQuery() }), {
      wrapper,
    })
    await advance(0)
    await advance(STATE_LATENCY_MS)
    setVisibility('hidden')

    await advance(10 * PERIOD_MS)
    expect(callsTo(API_ENDPOINTS.PIPELINES.STATE).length).toBe(1)

    setVisibility('visible')
    await advance(PERIOD_MS + TIMER_SLOP_MS)
    expect(callsTo(API_ENDPOINTS.PIPELINES.STATE).length).toBe(2)
    view.unmount()
  })
})
