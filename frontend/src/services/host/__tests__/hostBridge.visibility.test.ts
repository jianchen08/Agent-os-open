/** @feature FP-T12 前端适配(宿主引用桥) | @ci: frontend-test */
/**
 * hostBridge 可见性门控行为锁——30s 低频重申订阅在页面隐藏期间不发（无人
 * 观看的空转请求），转回可见立即补一次；页面可见时周期重申行为不变。
 * 外部依赖（apiClient/globalWS/错误上报）mock，周期用 fake timers 注入。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import apiClient from '@/services/api/client'

type WsHandler = (payload?: unknown) => void
const wsHandlers = new Map<string, Set<WsHandler>>()

vi.mock('@/services/websocket/GlobalWebSocket', () => ({
  globalWS: {
    subscribe: vi.fn((event: string, fn: WsHandler) => {
      if (!wsHandlers.has(event)) wsHandlers.set(event, new Set())
      wsHandlers.get(event)?.add(fn)
    }),
  },
  WS_LOCAL_EVENTS: { RECONNECTED: 'reconnected' },
}))

vi.mock('@/services/errorReporting', () => ({
  reportError: vi.fn(),
  ErrorType: { NETWORK: 'network' },
  ErrorSeverity: { WARNING: 'warning' },
}))

vi.mock('@/services/api/client', () => ({
  default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}))

/** 重申订阅周期（与实现同值） */
const RESUBSCRIBE_INTERVAL_MS = 30_000

/** 模块级单例（state/currentThread/hooked）：每测重置模块拿全新实例 */
async function freshBridge() {
  vi.resetModules()
  return await import('@/services/host/hostBridge')
}

function setVisibility(state: 'visible' | 'hidden'): void {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state })
  document.dispatchEvent(new Event('visibilitychange'))
}

describe('hostBridge — 重申订阅的可见性门控', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    wsHandlers.clear()
    vi.useFakeTimers()
    vi.mocked(apiClient.post).mockResolvedValue({})
    vi.mocked(apiClient.get).mockResolvedValue({
      data: { connected: true, items: [{ label: 'obj' }], signature: 'sig-1' },
    })
    vi.mocked(apiClient.delete).mockResolvedValue({})
  })

  afterEach(() => {
    setVisibility('visible')
    vi.useRealTimers()
  })

  it('页面隐藏期间不重申订阅，回可见立即补一次', async () => {
    const { initHostSelection } = await freshBridge()
    await initHostSelection('th-1')
    // 初始化订阅 1 次；快照走 GET
    expect(apiClient.post).toHaveBeenCalledTimes(1)

    setVisibility('hidden')
    await vi.advanceTimersByTimeAsync(3 * RESUBSCRIBE_INTERVAL_MS)
    expect(apiClient.post).toHaveBeenCalledTimes(1)

    setVisibility('visible')
    await vi.advanceTimersByTimeAsync(1)
    expect(apiClient.post).toHaveBeenCalledTimes(2)
    expect(apiClient.post).toHaveBeenLastCalledWith(expect.anything(), { thread_id: 'th-1' })
  })

  it('页面可见：30s 周期重申订阅（行为不变）', async () => {
    const { initHostSelection } = await freshBridge()
    await initHostSelection('th-1')

    await vi.advanceTimersByTimeAsync(2 * RESUBSCRIBE_INTERVAL_MS)

    expect(apiClient.post).toHaveBeenCalledTimes(3)
  })
})
