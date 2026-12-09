// @feature FP-T12 前端适配（2026-12-04 装机事故整改轮） | @ci: frontend-test
/**
 * useInteractionHandler pending 兜底轮询：WS 在线停轮询 + 失败退避行为测试
 * （2026-12-04 装机事故整改：原固定 10s 无条件轮询 = 事故实测雪崩燃料来源，
 *  审批侧排查结论见 docs/working/20261204_前端轮询退避_台账.md）
 *
 * 断言的行为契约（断行为不断实现：只看 /interaction/pending 请求时刻/次数
 * 与 WS 连接态输入）：
 * 1. WS 在线：挂载拉一次后零轮询（纯事件驱动）；
 * 2. 挂载离线：10s 基础间隔轮询；状态事件转在线 → 轮询停止；
 * 3. 离线连续失败：10s → 30s → 90s 递增，封顶 120s（按请求到达时刻断言）；
 * 4. 失败后成功：回基础间隔 10s。
 */
import { act, renderHook } from '@testing-library/react'
import React from 'react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { WS_LOCAL_EVENTS } from '@/constants/websocket'
import { useInteractionHandler } from '@/hooks/useInteractionHandler'

// ---------------------------------------------------------------------------
//  可变 mock：API 层成败可切换；WS 连接态可控 + 订阅回调可手动触发
// ---------------------------------------------------------------------------
const apiGetMock = vi.hoisted(() => vi.fn())

vi.mock('@/services/api/client', () => ({
  default: {
    get: apiGetMock,
  },
}))

const listeners = vi.hoisted(() => ({}) as Record<string, Set<(...args: any[]) => void>>)
const wsState = vi.hoisted(() => ({ status: 'disconnected' as string }))

vi.mock('@/services/websocket/GlobalWebSocket', () => ({
  globalWS: {
    subscribe: vi.fn((event: string, cb: (...a: any[]) => void) => {
      if (!listeners[event]) listeners[event] = new Set()
      listeners[event].add(cb)
    }),
    unsubscribe: vi.fn((event: string, cb: (...a: any[]) => void) => {
      listeners[event]?.delete(cb)
    }),
    sendInteractionResponse: vi.fn().mockResolvedValue(undefined),
    get status() {
      return wsState.status
    },
  },
}))

// 避免 playNotificationSound 真实播放音频
vi.mock('@/utils/audioNotification', () => ({
  playNotificationSound: vi.fn().mockResolvedValue(undefined),
}))

const MemoryRouterWrapper = ({ children }: { children: React.ReactNode }) =>
  React.createElement(MemoryRouter, null, children)

/** /interaction/pending 端点的请求计数（其余端点不计入） */
function pendingCalls(): number {
  return apiGetMock.mock.calls.filter((call) =>
    String(call[0]).includes('/interaction/pending'),
  ).length
}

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

/** 连接态跳变（走真实订阅链路 → useInteractionHandler 状态处理） */
async function setWsStatus(status: string) {
  wsState.status = status
  await act(async () => {
    emitEvent(WS_LOCAL_EVENTS.STATUS, { status })
  })
}

describe('useInteractionHandler pending 兜底轮询（WS 在线停轮询 + 失败退避）', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    apiGetMock.mockReset()
    wsState.status = 'disconnected'
    for (const key of Object.keys(listeners)) delete listeners[key]
    apiGetMock.mockResolvedValue({ data: { items: [], total: 0 } })
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('WS 在线：挂载即拉一次后零轮询（纯事件驱动）', async () => {
    wsState.status = 'connected'
    const { unmount } = renderHook(() => useInteractionHandler('sess-1'), {
      wrapper: MemoryRouterWrapper,
    })
    await flushTimers(0)
    expect(pendingCalls()).toBe(1)

    // 30s（3 个旧轮询周期）零新增请求
    await flushTimers(30_000)
    expect(pendingCalls()).toBe(1)
    unmount()
  })

  it('挂载离线：10s 基础间隔轮询；状态事件转在线 → 轮询停止', async () => {
    const { unmount } = renderHook(() => useInteractionHandler('sess-1'), {
      wrapper: MemoryRouterWrapper,
    })
    await flushTimers(0) // 挂载即拉一次
    expect(pendingCalls()).toBe(1)

    // 10s 后第一跳轮询
    await flushTimers(9_999)
    expect(pendingCalls()).toBe(1)
    await flushTimers(1)
    expect(pendingCalls()).toBe(2)

    // 转在线：轮询停止（30s 零新增）
    await setWsStatus('connected')
    await flushTimers(30_000)
    expect(pendingCalls()).toBe(2)
    unmount()
  })

  it('离线连续失败：间隔 10s→30s→90s 递增，封顶 120s', async () => {
    apiGetMock.mockRejectedValue(new Error('backend degraded'))
    const { unmount } = renderHook(() => useInteractionHandler('sess-1'), {
      wrapper: MemoryRouterWrapper,
    })
    // 挂载即拉一次（t=0，失败）在轮询链外，不进链的退避账本——链首跳恒为基础间隔
    await flushTimers(0)
    expect(pendingCalls()).toBe(1)

    // 链首跳：10s 基础间隔（t=10_000，失败，fc=1 → 30s）
    await flushTimers(9_999)
    expect(pendingCalls()).toBe(1)
    await flushTimers(1)
    expect(pendingCalls()).toBe(2)

    // 第 1 次链内失败后：30s 而非 10s 才重试
    await flushTimers(29_999)
    expect(pendingCalls()).toBe(2)
    await flushTimers(1) // t=40_000，失败（fc=2 → 90s）
    expect(pendingCalls()).toBe(3)

    // 第 2 次链内失败后：90s 而非 30s 才重试
    await flushTimers(89_999)
    expect(pendingCalls()).toBe(3)
    await flushTimers(1) // t=130_000，失败（fc=3 → min(270s, 封顶)=120s）
    expect(pendingCalls()).toBe(4)

    // 封顶：恒 120s（270s 被压到 120s，证明封顶生效）
    await flushTimers(119_999)
    expect(pendingCalls()).toBe(4)
    await flushTimers(1) // t=250_000，失败（封顶持续）
    expect(pendingCalls()).toBe(5)
    unmount()
  })

  it('失败后成功：回基础间隔 10s', async () => {
    // 两次拒绝分别给挂载拉取与链首跳；其后成功
    apiGetMock
      .mockRejectedValueOnce(new Error('mount boom'))
      .mockRejectedValueOnce(new Error('poll boom'))
      .mockResolvedValue({ data: { items: [], total: 0 } })
    const { unmount } = renderHook(() => useInteractionHandler('sess-1'), {
      wrapper: MemoryRouterWrapper,
    })
    await flushTimers(0) // t=0 挂载拉取失败（链外）
    expect(pendingCalls()).toBe(1)
    await flushTimers(10_000) // t=10_000 链首跳失败（fc=1 → 30s）
    expect(pendingCalls()).toBe(2)

    await flushTimers(29_999)
    expect(pendingCalls()).toBe(2)
    await flushTimers(1) // t=40_000 第 2 跳成功（fc→0 → 10s）
    expect(pendingCalls()).toBe(3)

    // 成功后回基础间隔：10s 重拉而非 30s
    await flushTimers(9_999)
    expect(pendingCalls()).toBe(3)
    await flushTimers(1) // t=50_000
    expect(pendingCalls()).toBe(4)
    await flushTimers(10_000) // t=60_000（10s 节奏持续）
    expect(pendingCalls()).toBe(5)
    unmount()
  })
})
