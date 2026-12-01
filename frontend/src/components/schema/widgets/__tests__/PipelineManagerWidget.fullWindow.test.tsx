// @feature FP-T12 前端适配 | @ci frontend-test
/**
 * PipelineManagerWidget 全量任务回归（装机实证 2026-11-25：242 条任务里 142 条
 * 不在前 100 窗口内 → 这些行被当成会话管道渲染：词表、父子挂靠、「等待子任务」
 * 推导全部失真）。
 *
 * 真实依赖：任务列表走真实 useAllTasksQuery（HTTP 客户端按 list_tasks 语义桩：
 * 按 skip/limit 切片、total = 全量数、limit 超上限拒绝）；runs/state/会话/agents
 * 数据源走 pmTestUtils 播种。
 */
import { fireEvent, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
// 顺序约束：先于被测组件 import——vi.mock 工厂体在被测组件初始化时执行，
// 届时本模块必须已求值（见 pmTestUtils 头注）
// eslint-disable-next-line import-x/order -- pmTestUtils 须先于被测组件求值（vi.mock 工厂时序约束，见 pmTestUtils 头注；禁用排序自动修防回归）
import { pmMod, pmSeed, renderPmAllStatuses, resetPmContainers } from './pmTestUtils'
import { PipelineManagerWidget } from '@/components/schema/widgets/PipelineManagerWidget'
import { TASK_SERVICE_ENDPOINTS } from '@/services/api/endpoints.generated'

const apiGet = vi.fn()
vi.mock('@/services/api/client', () => {
  const client = Object.assign(vi.fn(), { get: (...args: unknown[]) => apiGet(...args) })
  return { default: client, apiClient: client }
})
// 任务列表 query 不 mock（真实 useAllTasksQuery）；其余面板数据源播种
vi.mock('@/services/api/tasks', () => pmMod.tasksApi())
vi.mock('@/hooks/queries/usePipelineRunsQuery', () => pmMod.pipelineRunsQuery())
vi.mock('@/hooks/queries/useSessionsQuery', () => pmMod.sessionsQuery())
vi.mock('@/hooks/queries/useAgentsQuery', () => pmMod.agentsQuery())

/** 服务端 list_tasks 单次上限（插件 TASKS_LIST_MAX_LIMIT，契约测试对账） */
const SERVER_MAX_LIMIT = 1000

/** 按 list_tasks 真实语义桩服务端：切片 + total；limit 超上限拒绝（对应 400） */
function serveTasks(all: Record<string, unknown>[]): void {
  apiGet.mockImplementation((url: string, config: { params: { skip: number; limit: number } }) => {
    expect(url).toBe(TASK_SERVICE_ENDPOINTS.tasks_list)
    const { skip, limit } = config.params
    if (limit > SERVER_MAX_LIMIT) {
      return Promise.reject(new Error('limit 必须在 1-1000 之间'))
    }
    return Promise.resolve({ data: { items: all.slice(skip, skip + limit), total: all.length } })
  })
}

/** 播种 n 条已完成任务（不在 runs 快照内；各带 state 行） */
function seedMassTasks(n: number): void {
  for (let i = 1; i <= n; i++) {
    const id = `mass-${String(i).padStart(4, '0')}`
    pmSeed.tasks.push({
      id,
      title: `全量任务-${String(i).padStart(4, '0')}`,
      status: 'completed',
      pipeline_run_id: id,
    })
    pmSeed.states[id] = {
      pipeline_id: id,
      thread_id: `th-${id}`,
      source: 'checkpoint',
      state: { run_status: 'completed' },
    }
  }
}

const requestedSkips = (): number[] =>
  apiGet.mock.calls.map((call) => (call[1] as { params: { skip: number } }).params.skip)
const rowOf = (key: string): Element | null => document.querySelector(`div[data-entry-key="${key}"]`)

beforeEach(() => {
  resetPmContainers()
  apiGet.mockReset()
})

describe('PipelineManagerWidget 全量任务', () => {
  it('第 150 条任务仍按任务行渲染（任务面在场）：窗口外不再被当成会话管道', async () => {
    seedMassTasks(150)
    serveTasks(pmSeed.tasks)
    renderPmAllStatuses(<PipelineManagerWidget />)

    const last = await screen.findByText('全量任务-0150')
    // 任务面：行内状态标签用任务词表「已完成」
    const lastRow = last.closest('div[data-entry-key]') as HTMLElement
    expect(lastRow.getAttribute('data-entry-key')).toBe('mass-0150')
    expect(within(lastRow).getByTestId('pipeline-entry-status')).toHaveTextContent('已完成')
    // 任务面：详情带「任务状态」行（会话管道行没有这一行）
    fireEvent.click(last)
    const detail = await screen.findByTestId('pipeline-detail-panel')
    expect(within(detail).getByText('任务状态')).toBeInTheDocument()

    // 全量：150 条任务行全部在场，不丢不重
    expect(document.querySelectorAll('div[data-entry-key^="mass-"]')).toHaveLength(150)
    // 窗口内一次取全：任务列表请求不翻页（全部 skip = 0）
    expect(apiGet.mock.calls.length).toBeGreaterThanOrEqual(1)
    expect(requestedSkips().every((skip) => skip === 0)).toBe(true)
  })

  it('runs 快照窗口外的管道走 state 独有行：有任务的出任务行、无任务的出会话行，不丢行', async () => {
    // runs 快照只有 pipe-a；pipe-b（有任务）与 pipe-c（无任务）只在 state 摘要里
    pmSeed.runs['pipe-a'] = {
      pipeline_id: 'pipe-a',
      run_id: 'run-a',
      title: '快照内会话管道',
      status: 'completed',
      started_at: '2026-11-01T00:00:00Z',
    }
    pmSeed.states['pipe-b'] = {
      pipeline_id: 'pipe-b',
      thread_id: 'th-b',
      source: 'checkpoint',
      state: { run_status: 'running' },
    }
    pmSeed.states['pipe-c'] = {
      pipeline_id: 'pipe-c',
      thread_id: 'th-c',
      source: 'checkpoint',
      state: { title: '快照外会话管道', run_status: 'completed' },
    }
    serveTasks([{ id: 'pipe-b', title: '快照外任务管道', status: 'running', pipeline_run_id: 'pipe-b' }])
    renderPmAllStatuses(<PipelineManagerWidget />)
    await screen.findByText('快照外任务管道')

    for (const key of ['pipe-a', 'pipe-b', 'pipe-c']) {
      expect(document.querySelectorAll(`div[data-entry-key="${key}"]`), key).toHaveLength(1)
    }
    expect(screen.getByText('快照内会话管道')).toBeInTheDocument()
    expect(screen.getByText('快照外会话管道')).toBeInTheDocument()
    // pipe-b 出的是任务行（任务词表「运行中」），不是会话行
    expect(
      within(rowOf('pipe-b') as HTMLElement).getByTestId('pipeline-entry-status'),
    ).toHaveTextContent('运行中')
    expect(rowOf('pipe-b')).not.toBeNull()
  })
})
