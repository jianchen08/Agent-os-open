// @feature: FP-T12 前端连接层/渲染链路 | @ci: frontend-test
/**
 * 待处理输入队列兜底对账的可见性门控：页面隐藏期间不发 GET（无人观看的
 * 空转请求），转回可见立即补一次；页面可见时周期对账行为不变。
 *
 * mock 边界：HTTP 封装层（services/api/pipelines）、WebSocket 连接单例、
 * 文档可见性、定时器（fake clock）。
 */
import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { usePendingInputResync } from '@/hooks/usePendingInputResync'

const { fetchPendingInputs } = vi.hoisted(() => ({ fetchPendingInputs: vi.fn() }))
vi.mock('@/services/api/pipelines', () => ({
  fetchPendingInputs,
  deletePendingInput: vi.fn(),
  clearPendingInputs: vi.fn(),
}))
vi.mock('@/services/websocket/GlobalWebSocket', () => ({
  globalWS: { subscribe: vi.fn(), unsubscribe: vi.fn() },
}))

/** 兜底对账周期（与实现同值） */
const RESYNC_INTERVAL_MS = 60_000

async function advance(ms: number): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

/** 冲洗微任务与零延时回调（受控时钟前进 1ms） */
function flush(): Promise<void> {
  return advance(1)
}

function setVisibility(state: 'visible' | 'hidden'): void {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state })
  document.dispatchEvent(new Event('visibilitychange'))
}

beforeEach(() => {
  vi.useFakeTimers()
  fetchPendingInputs.mockReset()
  fetchPendingInputs.mockResolvedValue([])
})

afterEach(() => {
  setVisibility('visible')
  vi.useRealTimers()
})

describe('usePendingInputResync 可见性门控', () => {
  it('页面隐藏期间不做兜底对账，回可见立即补一次', async () => {
    const view = renderHook(() => usePendingInputResync('pipe'))
    await flush()
    expect(fetchPendingInputs).toHaveBeenCalledTimes(1)

    setVisibility('hidden')
    await advance(5 * RESYNC_INTERVAL_MS)
    expect(fetchPendingInputs).toHaveBeenCalledTimes(1)

    setVisibility('visible')
    await flush()
    expect(fetchPendingInputs).toHaveBeenCalledTimes(2)
    view.unmount()
  })

  it('页面可见：挂载对账之后按 60s 周期对账（行为不变）', async () => {
    const view = renderHook(() => usePendingInputResync('pipe'))
    await flush()

    await advance(2 * RESYNC_INTERVAL_MS)

    expect(fetchPendingInputs).toHaveBeenCalledTimes(3)
    view.unmount()
  })

  it('卸载后停止对账：隐藏期挂起的补拍不再发出', async () => {
    const view = renderHook(() => usePendingInputResync('pipe'))
    await flush()
    setVisibility('hidden')
    await advance(RESYNC_INTERVAL_MS)
    view.unmount()

    setVisibility('visible')
    await advance(3 * RESYNC_INTERVAL_MS)
    expect(fetchPendingInputs).toHaveBeenCalledTimes(1)
  })
})
