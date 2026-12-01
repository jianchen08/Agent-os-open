// @feature: FP-T12 前端连接层/渲染链路 | @ci: frontend-test
/**
 * runs 快照拉取窗口契约：按内核 GET /api/v1/pipelines/runs 的服务端上限取
 * （此前固定 limit=100——窗口外的管道在任务管理面板上被当成会话管道渲染，
 * 装机实证 2026-11-25）。端点无分页参数：上限之外的管道快照拿不到，由
 * state 摘要独有行承接（面板级用例见 PipelineManagerWidget.fullWindow）。
 *
 * mock 仅限外部依赖（HTTP 客户端）；服务端按 pipelines_runs_handler 语义桩：
 * limit 缺省 100、超上限截断为 500、按 started_at 倒序。
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderHook, waitFor } from '@testing-library/react'
import React from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { usePipelineRunsQuery } from '@/hooks/queries/usePipelineRunsQuery'
import { PIPELINE_RUNS_MAX_LIMIT } from '@/services/api/pipelines'

const apiGet = vi.fn()
vi.mock('@/services/api/client', () => {
  const client = Object.assign(vi.fn(), { get: (...args: unknown[]) => apiGet(...args) })
  return { default: client, apiClient: client }
})

/** 按 pipelines_runs_handler 语义桩服务端：limit 缺省 100、超上限截断 */
function serveRuns(count: number): void {
  const all = Array.from({ length: count }, (_, i) => ({
    pipeline_id: `pipe-${String(i).padStart(4, '0')}`,
    run_id: `run-${i}`,
    status: 'completed',
    started_at: new Date(Date.UTC(2026, 10, 1, 0, 0, 0) - i * 1000).toISOString(),
  }))
  apiGet.mockImplementation((url: string) => {
    const requested = Number(new URL(url, 'http://kernel').searchParams.get('limit') ?? 100)
    const limit = Math.min(requested, 500)
    return Promise.resolve({ data: { items: all.slice(0, limit) } })
  })
}

async function renderAndSettle() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  )
  const view = renderHook(() => usePipelineRunsQuery(false), { wrapper })
  await waitFor(() => expect(view.result.current.isSuccess).toBe(true))
  return view
}

beforeEach(() => {
  apiGet.mockReset()
})

describe('usePipelineRunsQuery 拉取窗口', () => {
  it('请求带服务端上限 limit=500', async () => {
    serveRuns(3)
    await renderAndSettle()
    expect(apiGet).toHaveBeenCalledTimes(1)
    expect(String(apiGet.mock.calls[0][0])).toContain(`/api/v1/pipelines/runs?limit=${PIPELINE_RUNS_MAX_LIMIT}`)
  })

  it('窗口内第 101～300 条管道仍进快照（固定 100 时只有前 100 条）', async () => {
    serveRuns(300)
    const view = await renderAndSettle()
    expect(Object.keys(view.result.current.data ?? {})).toHaveLength(300)
    expect(view.result.current.data?.['pipe-0299']).toBeDefined()
  })

  it('服务端上限之外的管道快照拿不到（端点无分页，如实截断）', async () => {
    serveRuns(600)
    const view = await renderAndSettle()
    expect(Object.keys(view.result.current.data ?? {})).toHaveLength(500)
    expect(view.result.current.data?.['pipe-0500']).toBeUndefined()
  })
})
