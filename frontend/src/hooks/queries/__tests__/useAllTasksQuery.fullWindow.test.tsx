// @feature: FP-T12 前端连接层/渲染链路 | @ci: frontend-test
/**
 * useAllTasksQuery 全量窗口契约（任务管理面板全量任务；装机实证 2026-11-25：
 * 242 条任务里 142 条不在前 100 窗口内 → 这些行在面板上被当成会话管道渲染，
 * 丢失任务面）。
 *
 * 此前固定 skip=0&limit=100 且丢弃响应 total；任务列表顺序与时间无关，落在
 * 窗口内的是任意一批。契约：面板持有的任务数 = 服务端任务总数——窗口内一次
 * 调用取全（轮询成本不按页数放大），超出窗口按 offset 补拉余页取齐。
 *
 * mock 仅限外部依赖（HTTP 客户端）；服务端行为按 list_tasks 真实语义桩：
 * 按 skip/limit 切片、total = 过滤后全量数、limit 超上限报错。
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import React from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { TASKS_LIST_WINDOW, useAllTasksQuery } from '../useAllTasksQuery'

const apiGet = vi.fn()
vi.mock('@/services/api/client', () => {
  const client = Object.assign(vi.fn(), { get: (...args: unknown[]) => apiGet(...args) })
  return { default: client, apiClient: client }
})

/** 按 list_tasks 语义桩服务端：切片 + total；limit 超上限 → 拒绝（对应 400） */
const SERVER_MAX_LIMIT = 1000
function serveTasks(all: Record<string, unknown>[]) {
  apiGet.mockImplementation((_url: string, config: { params: { skip: number; limit: number } }) => {
    const { skip, limit } = config.params
    if (limit > SERVER_MAX_LIMIT) {
      return Promise.reject(new Error('limit 必须在 1-1000 之间'))
    }
    return Promise.resolve({ data: { items: all.slice(skip, skip + limit), total: all.length } })
  })
}

const taskAt = (i: number): Record<string, unknown> => ({
  id: `t-${String(i).padStart(4, '0')}`,
  title: `任务 ${i}`,
  status: 'completed',
  pipeline_run_id: `t-${String(i).padStart(4, '0')}`,
})
const makeTasks = (n: number): Record<string, unknown>[] =>
  Array.from({ length: n }, (_, i) => taskAt(i))
const requestedOffsets = (): number[] =>
  apiGet.mock.calls.map((call) => (call[1] as { params: { skip: number } }).params.skip)

async function renderAndSettle() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  )
  const view = renderHook(() => useAllTasksQuery(false), { wrapper })
  await waitFor(() => expect(view.result.current.isSuccess).toBe(true))
  return view
}

beforeEach(() => {
  apiGet.mockReset()
})

describe('useAllTasksQuery 全量窗口', () => {
  it('窗口内（150 条）一次调用取全：请求 limit = 窗口、skip = 0，HTTP 仅 1 次', async () => {
    serveTasks(makeTasks(150))
    const view = await renderAndSettle()
    expect(view.result.current.data).toHaveLength(150)
    expect(apiGet).toHaveBeenCalledTimes(1)
    expect(apiGet.mock.calls[0][1]).toEqual({ params: { skip: 0, limit: TASKS_LIST_WINDOW } })
  })

  it('请求窗口不超过服务端上限（超出即 400）', () => {
    expect(TASKS_LIST_WINDOW).toBeLessThanOrEqual(SERVER_MAX_LIMIT)
  })

  it('恰等于窗口（1000 条）不补拉：HTTP 仅 1 次', async () => {
    serveTasks(makeTasks(SERVER_MAX_LIMIT))
    const view = await renderAndSettle()
    expect(view.result.current.data).toHaveLength(SERVER_MAX_LIMIT)
    expect(requestedOffsets()).toEqual([0])
  })

  it('超出窗口（窗口 + 5 条）：按 offset 补拉余页取齐，两页不重不漏', async () => {
    serveTasks(makeTasks(SERVER_MAX_LIMIT + 5))
    const view = await renderAndSettle()
    const data = view.result.current.data ?? []
    expect(data).toHaveLength(SERVER_MAX_LIMIT + 5)
    expect(new Set(data.map((t) => t.id)).size).toBe(SERVER_MAX_LIMIT + 5)
    expect(requestedOffsets()).toEqual([0, SERVER_MAX_LIMIT])
  })

  it('余页为空即止：total 不可靠（虚高）时不空转', async () => {
    // 服务端声称还有更多，但余页返回空 → 不得死循环
    apiGet.mockImplementation((_url: string, config: { params: { skip: number } }) =>
      Promise.resolve({
        data: config.params.skip === 0 ? { items: makeTasks(3), total: 1_000_000 } : { items: [], total: 1_000_000 },
      }),
    )
    const view = await renderAndSettle()
    expect(view.result.current.data).toHaveLength(3)
    expect(requestedOffsets()).toEqual([0, 3])
  })

  it('响应缺 total（旧服务端形态）：取回首页即止', async () => {
    apiGet.mockResolvedValue({ data: { items: makeTasks(2) } })
    const view = await renderAndSettle()
    expect(view.result.current.data).toHaveLength(2)
    expect(apiGet).toHaveBeenCalledTimes(1)
  })

  it('轮询成本不按页数放大：每个轮询周期只发 1 次请求（全部 skip = 0）', async () => {
    // fake clock 驱动轮询；只断言调用形态（数据落定断言见上方用例）
    vi.useFakeTimers()
    try {
      serveTasks(makeTasks(150))
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wrapper = ({ children }: { children: React.ReactNode }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      )
      renderHook(() => useAllTasksQuery(), { wrapper })
      await act(async () => {
        for (let i = 0; i < 8; i++) {
          await Promise.resolve()
        }
      })
      const before = apiGet.mock.calls.length
      expect(before).toBe(1)
      await act(async () => {
        await vi.advanceTimersByTimeAsync(65_000)
      })
      // 30s / 60s 两个轮询点：每次轮询恰 1 次请求（不随任务数翻页）
      expect(apiGet.mock.calls.length).toBeGreaterThanOrEqual(before + 2)
      expect(apiGet.mock.calls.length).toBeLessThanOrEqual(before + 3)
      expect(requestedOffsets().every((skip) => skip === 0)).toBe(true)
    } finally {
      vi.useRealTimers()
    }
  })
})
