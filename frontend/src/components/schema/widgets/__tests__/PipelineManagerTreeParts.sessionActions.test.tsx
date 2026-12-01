// @feature FP-0.2.四 前端组件补测 | @ci: frontend-test
/**
 * session 管道行管理动作一致性回归（2026-11-22 修复主判据）：
 *
 * 根因：删除/暂停/恢复此前门控散在 ⋮ 菜单/详情/行内三处且都限 kind==='task'，
 * session 行（会话主管道/孤儿管道，无任务面）全状态无管理入口。
 * 修复：pipelineRowActions 单点判定（task/session 同权、项目行除外），动作按
 * taskId 有无分流任务域/管道域端点（同一内核能力背书）。
 *
 * 覆盖（≥2 组有区分度输入锁「全状态 × session 行」性质）：
 * - running/completed/suspended session 行的行内删除 + ⋮ 菜单动作差异；
 * - runs 面 session 行与 state 独有 session 行两种来源；
 * - session 行删除分流：deletePipeline 被调、deleteTask 不被调（负路径）；
 * - 终态 session 行无暂停/恢复（语义合理：无可暂停对象）。
 */
import { fireEvent, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { pmMod, pmSeed, renderPmAllStatuses, resetPmContainers } from './pmTestUtils'
// eslint-disable-next-line import-x/order -- mock 装配时序约束（见 entryActions 同款）
import { PipelineManagerWidget } from '@/components/schema/widgets/PipelineManagerWidget'

vi.mock('@/services/api/tasks', () => pmMod.tasksApi())
vi.mock('@/services/api/pipelines', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  deletePipeline: pmSeed.deletePipeline,
  pausePipeline: pmSeed.pausePipeline,
  resumePipeline: pmSeed.resumePipeline,
}))
vi.mock('@/services/api/client', () => pmMod.apiClient())
vi.mock('@/services/pipelineNavigator', () => pmMod.pipelineNavigator())
vi.mock('@/hooks/queries/usePipelineRunsQuery', () => pmMod.pipelineRunsQuery())
vi.mock('@/hooks/queries/useAllTasksQuery', () => pmMod.allTasksQuery())
vi.mock('@/hooks/queries/useLongTermTasksQuery', () => pmMod.longTermTasksQuery())
vi.mock('@/hooks/queries/useSessionsQuery', () => pmMod.sessionsQuery())
vi.mock('@/hooks/queries/useAgentsQuery', () => pmMod.agentsQuery())
vi.mock('@/stores/contextUsageStore', () => pmMod.contextUsageStore())
vi.mock('@/stores/sessionListStore', () => pmMod.sessionListStore())
vi.mock('@/services/api/modes', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useModesRegistry: () => pmSeed.modesRegistry,
}))

/** 播种 session 管道行（runs 面：无任务行 → kind='session'） */
function seedSessionPipeline(pipelineId: string, runStatus: string, title = '会话主管道'): void {
  pmSeed.runs[pipelineId] = {
    pipeline_id: pipelineId,
    run_id: `run-${pipelineId}`,
    thread_id: `th-${pipelineId}`,
    title,
    status: runStatus,
    started_at: '2026-11-22T10:00:00.000+00:00',
  }
  pmSeed.states[pipelineId] = {
    pipeline_id: pipelineId,
    thread_id: `th-${pipelineId}`,
    source: 'memory',
    state: { run_status: runStatus },
  }
  // 不播种任务行（tasks 空）→ run 行无任务面 → kind='session'
}

/** 播种 state 独有 session 行（runs 无、checkpoint 形态）。
 *  title 真源在 state.title（mapStateInfoToViewModel → nonEmpty(summary.title)），
 *  info 顶层无 title 键——播种形态必须对齐真实映射链。 */
function seedStateOnlyPipeline(pipelineId: string, runStatus: string): void {
  pmSeed.states[pipelineId] = {
    pipeline_id: pipelineId,
    thread_id: `th-${pipelineId}`,
    source: 'checkpoint',
    state: { run_status: runStatus, title: '历史管道' },
  }
}

async function openMenu(entryKey: string): Promise<void> {
  const more = screen.getByTestId(`pipeline-entry-more-${entryKey}`)
  fireEvent.pointerDown(more)
  await screen.findByText('复制管道 ID')
}

beforeEach(() => {
  resetPmContainers()
  window.innerWidth = 375
})

describe('session 行删除全状态可见（用户裁定：删除是管道任何状态都显示的选项按钮）', () => {
  it.each([
    ['running', 'sess-run', '运行中会话'],
    ['completed', 'sess-done', '已完成会话'],
    ['failed', 'sess-fail', '失败会话'],
    ['suspended', 'sess-sus', '挂起会话'],
  ])('%s 状态 session 行：行内删除在场，点击打开确认弹窗', async (runStatus, key, title) => {
    seedSessionPipeline(key, runStatus, title)
    renderPmAllStatuses(<PipelineManagerWidget />)
    await screen.findAllByText(title)

    // 行内常驻删除按钮（未开菜单即可见，不依赖 hover/状态门控）
    expect(screen.getByTestId(`pipeline-entry-delete-${key}`)).toBeInTheDocument()
    fireEvent.click(screen.getByTestId(`pipeline-entry-delete-${key}`))
    expect(await screen.findByRole('button', { name: '确认删除' })).toBeInTheDocument()
  })

  it('state 独有 session 行（checkpoint 形态）同样行内删除在场', async () => {
    seedStateOnlyPipeline('ckpt-1', 'completed')
    renderPmAllStatuses(<PipelineManagerWidget />)
    await screen.findAllByText('历史管道')
    expect(screen.getByTestId('pipeline-entry-delete-ckpt-1')).toBeInTheDocument()
  })

  it('session 行删除分流：确认后走管道域 deletePipeline，不走任务域 deleteTask', async () => {
    seedSessionPipeline('sess-del', 'completed')
    renderPmAllStatuses(<PipelineManagerWidget />)
    await screen.findAllByText('会话主管道')

    fireEvent.click(screen.getByTestId('pipeline-entry-delete-sess-del'))
    fireEvent.click(await screen.findByRole('button', { name: '确认删除' }))
    await waitFor(() => expect(pmSeed.deletePipeline).toHaveBeenCalledWith('sess-del'))
    // 负路径锁定：session 行无任务面，任务域端点不得被调
    expect(pmSeed.deleteTask).not.toHaveBeenCalled()
  })
})

describe('session 行暂停/恢复按运行态语义显示（终态不显示：无可暂停对象）', () => {
  it('running session 行：⋮ 菜单含「停止（暂停管道）」与「删除管道」', async () => {
    seedSessionPipeline('sess-pause', 'running')
    renderPmAllStatuses(<PipelineManagerWidget />)
    await screen.findAllByText('会话主管道')

    await openMenu('sess-pause')
    expect(screen.getByText('停止（暂停管道）')).toBeInTheDocument()
    expect(screen.getByText('删除管道')).toBeInTheDocument()
    expect(screen.queryByText('继续（恢复管道）')).not.toBeInTheDocument()
  })

  it('suspended session 行：⋮ 菜单含「继续（恢复管道）」、停止退场', async () => {
    seedSessionPipeline('sess-resume', 'suspended')
    renderPmAllStatuses(<PipelineManagerWidget />)
    await screen.findAllByText('会话主管道')

    await openMenu('sess-resume')
    expect(screen.getByText('继续（恢复管道）')).toBeInTheDocument()
    expect(screen.queryByText('停止（暂停管道）')).not.toBeInTheDocument()
  })

  it.each([
    ['completed', 'sess-term1', '完成会话B'],
    ['failed', 'sess-term2', '失败会话B'],
  ])('%s 终态 session 行：菜单无停止/恢复，删除仍在场', async (runStatus, key, title) => {
    seedSessionPipeline(key, runStatus, title)
    renderPmAllStatuses(<PipelineManagerWidget />)
    await screen.findAllByText(title)

    await openMenu(key)
    expect(screen.queryByText('停止（暂停管道）')).not.toBeInTheDocument()
    expect(screen.queryByText('继续（恢复管道）')).not.toBeInTheDocument()
    expect(screen.getByText('删除管道')).toBeInTheDocument()
  })

  it('running session 行点停止：走管道域 pausePipeline，不走任务域 pauseTask', async () => {
    seedSessionPipeline('sess-act', 'running')
    renderPmAllStatuses(<PipelineManagerWidget />)
    await screen.findAllByText('会话主管道')

    await openMenu('sess-act')
    fireEvent.click(screen.getByText('停止（暂停管道）'))
    await waitFor(() => expect(pmSeed.pausePipeline).toHaveBeenCalledWith('sess-act'))
    expect(pmSeed.pauseTask).not.toHaveBeenCalled()
  })
})

describe('session 行行级 pending（审查 Must Fix② 回归锁：acting 键写读同键）', () => {
  it('acting 窗口内 session 行暂停菜单项禁用（写 pipelineId，读侧 taskId ?? pipelineId 同键）', async () => {
    seedSessionPipeline('sess-acting', 'running')
    // 写侧键 = pipelineId（runPipelineRowAction）；读侧 useTaskActing(taskId ?? pipelineId)
    const { useLongTermTaskStore } = await import('@/stores/longTermTaskStore')
    useLongTermTaskStore.getState().setTaskActing('sess-acting', true)
    renderPmAllStatuses(<PipelineManagerWidget />)
    await screen.findAllByText('会话主管道')

    await openMenu('sess-acting')
    // Radix DropdownMenuItem 禁用态走 aria-disabled（非原生 disabled 属性）
    const item = screen.getByText('停止（暂停管道）').closest('[role="menuitem"]')
    expect(item?.getAttribute('aria-disabled')).toBe('true')
    useLongTermTaskStore.getState().setTaskActing('sess-acting', false)
  })
})
