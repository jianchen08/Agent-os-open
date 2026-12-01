// @feature FP-T11 前端适配 | @ci frontend-test
/**
 * 任务管理面板全量拉取——独立验收（任务书 V-A：N2 + 部署顺序约束）。
 *
 * 验收方新件：不依赖实现方测试与其共享夹具。任务列表 / runs / state 三个 query
 * 走真实 hook，只在 HTTP 客户端处按服务端语义打桩（列表按 skip/limit 切片并给
 * total；runs 按内核上限截断；limit 超服务端上限 → 400）。
 *
 * 冻结口径：
 * - 面板持有的任务数 = 服务端任务总数：窗口内一次取全（150 条夹具第 150 条仍有任务面）；
 *   总数超服务端上限时按 offset 补拉余页；
 * - runs 快照按服务端现有上限（内核 500）取，不再固定请求 100；
 * - 部署顺序约束（待证实）：旧插件上限 100 × 新前端窗口 1000 → 列表请求 400。
 */

import { fireEvent, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { PipelineManagerWidget } from '@/components/schema/widgets/PipelineManagerWidget'
import { API_ENDPOINTS } from '@/constants/api'
import { TASK_SERVICE_ENDPOINTS } from '@/services/api/endpoints.generated'
import { renderWithProviders } from '@/test/renderWithProviders'

const http = vi.hoisted(() => ({ get: vi.fn() }))

vi.mock('@/services/api/client', () => {
  const client = Object.assign(vi.fn(), {
    get: (...args: unknown[]) => http.get(...args),
    post: vi.fn(() => Promise.resolve({ data: { success: true } })),
  })
  return { default: client, apiClient: client }
})
vi.mock('@/services/api/tasks', () => ({
  pauseTask: vi.fn(() => Promise.resolve()),
  resumeTask: vi.fn(() => Promise.resolve()),
  cancelTask: vi.fn(() => Promise.resolve()),
  deleteTask: vi.fn(() => Promise.resolve(true)),
  deleteProject: vi.fn(() => Promise.resolve({})),
  fetchProjects: vi.fn(() => Promise.resolve({ items: [] })),
}))
vi.mock('@/hooks/queries/useSessionsQuery', () => ({
  useSessionsQuery: () => ({ data: [] }),
  readSessions: () => [],
  ensureSessionsLoaded: () => Promise.resolve([]),
}))
vi.mock('@/hooks/queries/useAgentsQuery', () => ({ useAgentsQuery: () => ({ data: [] }) }))

/** 服务端现状：list_tasks 单次上限 / 内核 runs 上限 */
const TASKS_MAX_LIMIT = 1000
const RUNS_MAX_LIMIT = 500
const TASKS_URL = TASK_SERVICE_ENDPOINTS.tasks_list
const RUNS_URL = API_ENDPOINTS.PIPELINES.RUNS
const STATE_URL = API_ENDPOINTS.PIPELINES.STATE

const ISO = '2026-11-25T08:00:00Z'

interface ServerShape {
  tasks: Record<string, unknown>[]
  /** 插件单次上限；缺省 = 新插件 1000 */
  tasksMaxLimit?: number
  runs?: Record<string, unknown>[]
  states?: Record<string, unknown>[]
}

type GetCall = [string, { params?: Record<string, unknown> } | undefined]
const calls = (): GetCall[] => http.get.mock.calls as GetCall[]
const taskRequests = (): Array<{ skip: number; limit: number }> =>
  calls()
    .filter(([url]) => url === TASKS_URL)
    .map(([, config]) => ({
      skip: Number(config?.params?.skip),
      limit: Number(config?.params?.limit),
    }))

/** 按服务端语义打桩三端点 */
function serve(shape: ServerShape): void {
  http.get.mockImplementation((url: string, config?: { params?: Record<string, unknown> }) => {
    if (url === TASKS_URL) {
      const skip = Number(config?.params?.skip ?? 0)
      const limit = Number(config?.params?.limit ?? 20)
      const cap = shape.tasksMaxLimit ?? TASKS_MAX_LIMIT
      if (limit > cap) return Promise.reject(new Error(`Request failed with status code 400`))
      return Promise.resolve({
        data: { items: shape.tasks.slice(skip, skip + limit), total: shape.tasks.length },
      })
    }
    if (url.startsWith(`${RUNS_URL}?`) || url === RUNS_URL) {
      const limit = Number(new URL(url, 'http://stub').searchParams.get('limit') ?? 100)
      return Promise.resolve({ data: { items: (shape.runs ?? []).slice(0, Math.min(limit, RUNS_MAX_LIMIT)) } })
    }
    if (url === STATE_URL) return Promise.resolve({ data: { items: shape.states ?? [] } })
    return Promise.reject(new Error(`验收桩：未预置的 GET ${url}`))
  })
}

function massTasks(n: number, prefix: string): Record<string, unknown>[] {
  return Array.from({ length: n }, (_, i) => {
    const num = String(i + 1).padStart(4, '0')
    return {
      id: `${prefix}-${num}`,
      title: `${prefix}-${num}`,
      // 已暂停（可恢复）是任务词表独有文案——会话行同状态只写「已暂停」
      status: 'stopped',
      pipeline_run_id: `${prefix}-${num}`,
      created_at: ISO,
    }
  })
}

/** 渲染并切到全量视野（无活跃会话时面板缺省选中「运行中」，点掉即全量） */
function renderAllStatuses() {
  const view = renderWithProviders(<PipelineManagerWidget />)
  const runningTag = screen.getByRole('button', { name: '状态：运行中' })
  if (runningTag.getAttribute('aria-pressed') === 'true') fireEvent.click(runningTag)
  return view
}

const labelOfRow = (key: string): string =>
  within(document.querySelector(`div[data-entry-key="${key}"]`) as HTMLElement).getByTestId(
    'pipeline-entry-status',
  ).textContent ?? ''

beforeEach(() => {
  http.get.mockReset()
})

afterEach(() => {
  vi.clearAllMocks()
})

describe('N2 面板持有的任务数 = 服务端任务总数', () => {
  it('150 条夹具：任务列表一次取全，第 150 条仍按任务行渲染', async () => {
    serve({ tasks: massTasks(150, 'acc') })
    renderAllStatuses()
    await screen.findByText('acc-0150')

    expect(taskRequests()).toEqual([{ skip: 0, limit: TASKS_MAX_LIMIT }])
    expect(document.querySelectorAll('div[data-entry-key^="acc-"]')).toHaveLength(150)
    expect(labelOfRow('acc-0150')).toBe('已暂停（可恢复）')
    expect(labelOfRow('acc-0001')).toBe('已暂停（可恢复）')
  })

  it('总数超过服务端单次上限：按 offset 补拉余页取齐，末条仍是任务行', async () => {
    serve({ tasks: massTasks(1200, 'acc') })
    renderAllStatuses()
    await screen.findByText('acc-1200')

    expect(taskRequests()).toEqual([
      { skip: 0, limit: 1000 },
      { skip: 1000, limit: 1000 },
    ])
    expect(document.querySelectorAll('div[data-entry-key^="acc-"]')).toHaveLength(1200)
    expect(labelOfRow('acc-1200')).toBe('已暂停（可恢复）')
  })

  it('runs 快照按服务端上限取（不再固定 100）；快照外的管道由 state 独有行承接', async () => {
    const runs = Array.from({ length: RUNS_MAX_LIMIT }, (_, i) => ({
      pipeline_id: `run-pipe-${String(i + 1).padStart(3, '0')}`,
      run_id: `run-${i + 1}`,
      title: `快照内管道-${String(i + 1).padStart(3, '0')}`,
      status: 'completed',
      started_at: ISO,
    }))
    serve({
      tasks: [],
      runs,
      states: [
        {
          pipeline_id: 'state-only-pipe',
          thread_id: 'th-state-only',
          source: 'checkpoint',
          state: { title: '快照外会话管道', run_status: 'completed' },
        },
      ],
    })
    renderAllStatuses()
    await screen.findByText('快照外会话管道')

    const runsRequests = calls().filter(([url]) => url.startsWith(RUNS_URL))
    expect(runsRequests.length).toBeGreaterThanOrEqual(1)
    for (const [url] of runsRequests) {
      expect(new URL(url, 'http://stub').searchParams.get('limit')).toBe(String(RUNS_MAX_LIMIT))
    }
    expect(document.querySelectorAll('div[data-entry-key^="run-pipe-"]')).toHaveLength(RUNS_MAX_LIMIT)
    expect(document.querySelectorAll('div[data-entry-key="state-only-pipe"]')).toHaveLength(1)
  })
})

describe('部署顺序约束（旧插件 × 新前端）', () => {
  it('旧插件单次上限 100：新前端窗口 1000 的列表请求被拒 → 任务列表不可用、零任务行', async () => {
    serve({ tasks: massTasks(30, 'acc'), tasksMaxLimit: 100 })
    renderAllStatuses()

    await screen.findByText(/任务列表不可用/)
    expect(taskRequests()).toEqual([{ skip: 0, limit: 1000 }])
    expect(document.querySelectorAll('div[data-entry-key^="acc-"]')).toHaveLength(0)
  })
})
