// @feature: FP-T12 前端连接层/渲染链路 | @ci: frontend-test
/**
 * 审批收件箱兜底轮询的可见性门控：页面隐藏期间不发 inbox GET（无人观看的
 * 空转请求），转回可见立即补一次；WS 实时入队不受可见性影响；页面可见时
 * 周期轮询行为不变。
 *
 * mock 边界：HTTP 客户端（axios 封装）、WebSocket 连接单例、文档可见性、
 * 定时器（fake clock）。
 */
import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useApprovalQueue } from '@/components/schema/useApprovalQueue'
import { INTERACTION_PENDING_POLL_INTERVAL_MS } from '@/hooks/useInteractionHandler'
import { globalWS } from '@/services/websocket/GlobalWebSocket'
import type { WidgetDeclaration } from '@/services/schema/ContributionRegistry'

const { apiGet } = vi.hoisted(() => ({ apiGet: vi.fn() }))
vi.mock('@/services/api/client', () => {
  const client = { get: (...args: unknown[]) => apiGet(...args) }
  return { default: client, apiClient: client }
})
vi.mock('@/services/websocket/GlobalWebSocket', () => ({
  globalWS: { subscribe: vi.fn(), unsubscribe: vi.fn() },
}))

const approvalDecl: WidgetDeclaration = {
  id: 'approval_panel',
  type: 'table',
  space: 'fullscreen',
  trigger: 'on_event:approval.created',
}

async function advance(ms: number): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

/** 冲洗微任务与零延时回调（受控时钟前进 1ms） */
function flush(): Promise<void> {
  return advance(1)
}

/** 逐秒推进：每步一个 act，让轮询的重排（发生在 effect 里）在步间落定 */
async function advanceSeconds(seconds: number): Promise<void> {
  for (let i = 0; i < seconds; i++) await advance(1_000)
}

/** 切换可见性；回可见可能触发补拍（state 更新），须在 act 内 */
async function setVisibility(state: 'visible' | 'hidden'): Promise<void> {
  await act(async () => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state })
    document.dispatchEvent(new Event('visibilitychange'))
  })
}

/** 取 hook 最近一次为 approval.created 注册的 WS 处理器 */
function approvalCreatedHandler(): (raw: Record<string, unknown>) => void {
  const calls = vi.mocked(globalWS.subscribe).mock.calls.filter(([event]) => event === 'approval.created')
  const last = calls.at(-1)
  if (!last) throw new Error('未订阅 approval.created')
  return last[1] as (raw: Record<string, unknown>) => void
}

/** 入参须引用稳定：hook 内声明收集 effect 依赖 declarations，内联字面量会每次渲染
 *  生成新数组并触发无限重渲染（真实消费方经 JSX 传参，prop 身份稳定） */
const queueOptions = { declarations: [approvalDecl] }

async function mountQueue() {
  const view = renderHook(() => useApprovalQueue(queueOptions))
  await flush()
  return view
}

beforeEach(() => {
  vi.useFakeTimers()
  apiGet.mockReset()
  apiGet.mockResolvedValue({ data: { pipelines: [] } })
  vi.mocked(globalWS.subscribe).mockReset()
  vi.mocked(globalWS.unsubscribe).mockReset()
})

afterEach(async () => {
  await setVisibility('visible')
  vi.useRealTimers()
})

describe('useApprovalQueue 可见性门控', () => {
  it('页面隐藏期间不做 inbox 兜底轮询，回可见立即补一次', async () => {
    const view = await mountQueue()
    expect(apiGet).toHaveBeenCalledTimes(1)

    await setVisibility('hidden')
    await advanceSeconds(6 * (INTERACTION_PENDING_POLL_INTERVAL_MS / 1_000))
    expect(apiGet).toHaveBeenCalledTimes(1)

    await setVisibility('visible')
    await flush()
    expect(apiGet).toHaveBeenCalledTimes(2)
    view.unmount()
  })

  it('页面可见：挂载对账之后按既有周期轮询（行为不变）', async () => {
    const view = await mountQueue()

    await advanceSeconds(2 * (INTERACTION_PENDING_POLL_INTERVAL_MS / 1_000) + 1)

    expect(apiGet).toHaveBeenCalledTimes(3)
    view.unmount()
  })

  it('WS 实时入队不受可见性影响：隐藏期 approval.created 仍入列', async () => {
    const view = await mountQueue()
    await setVisibility('hidden')

    await act(async () => {
      approvalCreatedHandler()({
        data: { request_id: 'req-hidden', title: '隐藏期新建', options: ['批准'], mode: 'choice' },
      })
    })

    expect(view.result.current.queue.map((item) => item.requestId)).toEqual(['req-hidden'])
    expect(apiGet).toHaveBeenCalledTimes(1)
    view.unmount()
  })
})
