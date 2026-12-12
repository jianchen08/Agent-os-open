// @feature FP-T12 前端适配 | @ci frontend-test
/**
 * 任务管理默认状态筛选回归：面板可能先于登录挂载（activeSessionId 为空），
 * 此时缺省只看「运行中」；活跃会话到达后应回到「有活跃会话 → 不筛状态」
 * 的既定缺省，已完成任务不再被默认隐藏。用户手动改过筛选则保留。
 */

import { act, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
// 顺序约束：pmTestUtils 须先于被测组件求值（vi.mock 工厂时序，见 pmTestUtils 头注）
// eslint-disable-next-line import-x/order -- pmTestUtils 须先于被测组件求值（vi.mock 工厂时序约束）
import { pmMod, pmSeed, resetPmContainers } from './pmTestUtils'
import { PipelineManagerWidget } from '@/components/schema/widgets/PipelineManagerWidget'
import { useSessionStore } from '@/stores/sessionStore'
import { renderWithProviders } from '@/test/renderWithProviders'

vi.mock('@/services/api/tasks', () => pmMod.tasksApi())
vi.mock('@/hooks/queries/usePipelineRunsQuery', () => pmMod.pipelineRunsQuery())
vi.mock('@/hooks/queries/useAllTasksQuery', () => pmMod.allTasksQuery())
vi.mock('@/hooks/queries/useSessionsQuery', () => pmMod.sessionsQuery())
vi.mock('@/hooks/queries/useAgentsQuery', () => pmMod.agentsQuery())

function setActiveSession(id: string | null) {
  act(() => {
    useSessionStore.setState({ activeSessionId: id })
  })
}

describe('任务管理默认状态筛选', () => {
  beforeEach(() => {
    resetPmContainers()
    useSessionStore.setState({ activeSessionId: null })
  })

  it('先挂载后活跃会话到达：默认「运行中」自动取消，已完成任务回到视野', async () => {
    pmSeed.tasks.push({
      id: 'done-task',
      title: '已完成任务',
      status: 'completed',
      pipeline_run_id: 'done-task',
      thread_id: 'thread-1',
      created_at: '2026-12-11T00:00:00Z',
      ended_at: '2026-12-11T00:01:00Z',
    })
    renderWithProviders(<PipelineManagerWidget />)

    const running = screen.getByRole('button', { name: '状态：运行中' })
    expect(running.getAttribute('aria-pressed')).toBe('true')

    setActiveSession('thread-1')

    await waitFor(() => expect(running.getAttribute('aria-pressed')).toBe('false'))
    expect(await screen.findByText('已完成任务')).toBeInTheDocument()
  })

  it('用户手动改过筛选：活跃会话到达不覆盖用户选择', async () => {
    renderWithProviders(<PipelineManagerWidget />)
    const running = screen.getByRole('button', { name: '状态：运行中' })
    const suspended = screen.getByRole('button', { name: '状态：已暂停' })

    act(() => suspended.click())
    setActiveSession('thread-1')

    await waitFor(() => expect(suspended.getAttribute('aria-pressed')).toBe('true'))
    expect(running.getAttribute('aria-pressed')).toBe('true')
  })
})
