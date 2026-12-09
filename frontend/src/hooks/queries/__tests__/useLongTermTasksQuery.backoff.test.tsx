// @feature FP-T12 前端适配（2026-12-04 装机事故整改轮） | @ci: frontend-test
/**
 * useLongTermTasksQuery 退避与 WS 在线停轮询行为测试（2026-12-04 装机事故整改）
 *
 * 事故背景：后端 pipeline-state.list 全库聚合劣化（180~284s/请求）时，固定 5s
 * 兜底轮询照发不误（60s 超时后仍按节奏重试，实测 434 次/小时），构成雪崩燃料。
 *
 * 断言的行为契约（断行为不断实现：只看请求时刻/次数与 WS 连接态输入）：
 * 1. WS 在线 → interval=false：挂载拉一次后零轮询（纯事件驱动）；
 * 2. 在线 → 断连：兜底轮询恢复（基础间隔 5s）；断连 → 重连在线：轮询再停；
 * 3. 离线连续失败 → 间隔按 5s → 15s → 45s 递增，第三次失败起封顶 120s
 *    （按请求到达时刻断言，区分度输入 ≥2 组）；
 * 4. 失败后成功 → 回基础间隔 5s。
 * 挂载即拉取与页面隐藏暂停语义不在本文件覆盖（见 useLongTermTasksQuery.test.tsx）。
 *
 * 注意：fake timers 下禁用 RTL waitFor——统一用 act + advanceTimersByTimeAsync。
 */
import { QueryClientProvider } from '@tanstack/react-query'
import { renderHook, act } from '@testing-library/react'
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { WS_LOCAL_EVENTS } from '@/constants/websocket'
import type * as useLongTermTasksQueryMod from '../useLongTermTasksQuery'
import type * as queryClientMod from '@/services/query/queryClient'
import type { ReactNode } from 'react'

// ---- Mocks（与 useLongTermTasksQuery.test.tsx 同构：API 层 + WS 连接态） ----

const mockFetchLongTermTasks = vi.fn()

vi.mock('@/services/api/longTermTasks', () => ({
  fetchLongTermTasks: mockFetchLongTermTasks,
}))

const listeners: Record<string, Set<(...args: any[]) => void>> = {}
const wsState = { status: 'disconnected' as string }
vi.mock('@/services/websocket/GlobalWebSocket', () => ({
  globalWS: {
    subscribe: vi.fn((event: string, cb: (...a: any[]) => void) => {
      if (!listeners[event]) listeners[event] = new Set()
      listeners[event].add(cb)
    }),
    unsubscribe: vi.fn((event: string, cb: (...a: any[]) => void) => {
      listeners[event]?.delete(cb)
    }),
    connect: vi.fn(),
    get status() {
      return wsState.status
    },
  },
}))

function emitEvent(event: string, data: Record<string, unknown>) {
  const cbs = listeners[event]
  if (!cbs) return
  for (const cb of cbs) cb(data)
}

/** fake timers 下 flush 微任务 + 已到期的定时器 */
async function flushTimers(ms = 0) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

/** 连接态跳变（走真实订阅链路 → useWSOnline 重渲染 → refetchInterval 重解析） */
async function setWsStatus(status: string) {
  wsState.status = status
  await act(async () => {
    emitEvent(WS_LOCAL_EVENTS.STATUS, { status })
  })
}

// ---- 被测模块（动态 import 拿模块单例，与 queryClient 单例同源） ----
let queryClient: queryClientMod['queryClient']
let useLongTermTasksQuery: useLongTermTasksQueryMod['useLongTermTasksQuery']

function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
}

describe('useLongTermTasksQuery 退避与 WS 在线停轮询', () => {
  beforeEach(async () => {
    vi.useFakeTimers()
    vi.resetModules()
    mockFetchLongTermTasks.mockReset()
    wsState.status = 'disconnected'
    for (const key of Object.keys(listeners)) delete listeners[key]
    ;({ queryClient } = await import('@/services/query/queryClient'))
    queryClient.clear()
    ;({ useLongTermTasksQuery } = await import('../useLongTermTasksQuery'))
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('WS 在线：挂载拉一次后零轮询（interval=false，纯事件驱动）', async () => {
    wsState.status = 'connected'
    mockFetchLongTermTasks.mockResolvedValue({ items: [], total: 0 })

    const { unmount } = renderHook(() => useLongTermTasksQuery(), { wrapper })
    await flushTimers(0)
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(1)

    // 30s（6 个旧轮询周期）零新增请求：兜底轮询整体停用
    await flushTimers(30_000)
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(1)
    unmount()
  })

  it('在线 → 断连：兜底轮询恢复（5s 基础间隔）；断连 → 重连在线：轮询再停', async () => {
    wsState.status = 'connected'
    mockFetchLongTermTasks.mockResolvedValue({ items: [], total: 0 })

    const { unmount } = renderHook(() => useLongTermTasksQuery(), { wrapper })
    await flushTimers(0)
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(1)

    // 断连：5s 后恢复第一拉，10s 内第二拉（基础间隔节奏）
    await setWsStatus('disconnected')
    await flushTimers(4_999)
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(1)
    await flushTimers(1)
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(2)
    await flushTimers(5_000)
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(3)

    // 重连在线：轮询再停（10s 内零新增）
    await setWsStatus('connected')
    await flushTimers(10_000)
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(3)
    unmount()
  })

  it('离线连续失败：间隔 5s→15s→45s 递增，第三次失败起封顶 120s', async () => {
    wsState.status = 'disconnected'
    mockFetchLongTermTasks.mockRejectedValue(new Error('backend degraded'))

    const { unmount } = renderHook(() => useLongTermTasksQuery(), { wrapper })
    await flushTimers(0)
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(1) // 挂载拉取失败（fc=1 → 15s）

    // 第 1 次失败后：15s 而非 5s 才重试
    await flushTimers(14_999)
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(1)
    await flushTimers(1) // t=15_000，第 2 拉失败（fc=2 → 45s）
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(2)

    // 第 2 次失败后：45s 而非 15s 才重试
    await flushTimers(44_999)
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(2)
    await flushTimers(1) // t=60_000，第 3 拉失败（fc=3 → min(135s, 封顶)=120s）
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(3)

    // 第 3 次失败起封顶：恒 120s（135s 被压到 120s，证明封顶生效）
    await flushTimers(119_999)
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(3)
    await flushTimers(1) // t=180_000，第 4 拉失败（fc=4 → 仍 120s）
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(4)
    await flushTimers(119_999)
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(4)
    await flushTimers(1) // t=300_000，第 5 拉（封顶持续，不再增长）
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(5)
    unmount()
  })

  it('失败后成功：回基础间隔 5s（fc 归零）', async () => {
    wsState.status = 'disconnected'
    mockFetchLongTermTasks
      .mockRejectedValueOnce(new Error('boom 1'))
      .mockRejectedValueOnce(new Error('boom 2'))
      .mockResolvedValue({ items: [], total: 0 })

    const { unmount } = renderHook(() => useLongTermTasksQuery(), { wrapper })
    await flushTimers(0) // t=0 拉取失败（fc=1 → 15s）
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(1)
    await flushTimers(15_000) // t=15_000 第 2 拉失败（fc=2 → 45s）
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(2)
    await flushTimers(45_000) // t=60_000 第 3 拉成功（fc→0 → 5s）
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(3)

    // 成功后回基础间隔：5s 重拉而非 45s
    await flushTimers(4_999)
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(3)
    await flushTimers(1) // t=65_000
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(4)
    await flushTimers(5_000) // t=70_000（5s 节奏持续）
    expect(mockFetchLongTermTasks).toHaveBeenCalledTimes(5)
    unmount()
  })
})
