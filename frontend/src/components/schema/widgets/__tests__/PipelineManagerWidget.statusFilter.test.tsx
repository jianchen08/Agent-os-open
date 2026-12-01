// @feature FP-T12 前端适配 | @ci frontend-test
/**
 * PipelineManagerWidget 状态筛选与行标签对齐回归（装机实证 2026-11-25）：
 * 筛「已暂停」只剩 1～2 条，不筛选能看到 8 条左右「已暂停（可恢复）/等待子任务」；
 * 筛「已完成」混进标签「失败」的行。
 *
 * 根因：筛选按内核运行簿记（entry.status），行上文字按 task.status 折算，两套词表
 * 不一致。口径（用户裁定 2026-11-25）：状态筛选按行上显示的状态判定——
 * 已暂停（可恢复）→ 已暂停；等待子任务 → 运行中；失败 → 失败；已完成 → 已完成。
 * 纯函数对照面见 PipelineManagerFilterBar.statusFilter.test.ts。
 */

import { fireEvent, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
// 顺序约束：先于被测组件 import——vi.mock 工厂体在被测组件初始化时执行，
// 届时本模块必须已求值（见 pmTestUtils 头注）
// eslint-disable-next-line import-x/order -- pmTestUtils 须先于被测组件求值（vi.mock 工厂时序约束，见 pmTestUtils 头注；禁用排序自动修防回归）
import { pmMod, pmSeed, resetPmContainers } from './pmTestUtils'
import { PipelineManagerWidget } from '@/components/schema/widgets/PipelineManagerWidget'
import { renderWithProviders } from '@/test/renderWithProviders'

vi.mock('@/services/api/tasks', () => pmMod.tasksApi())
vi.mock('@/hooks/queries/usePipelineRunsQuery', () => pmMod.pipelineRunsQuery())
vi.mock('@/hooks/queries/useAllTasksQuery', () => pmMod.allTasksQuery())
vi.mock('@/hooks/queries/useSessionsQuery', () => pmMod.sessionsQuery())
vi.mock('@/hooks/queries/useAgentsQuery', () => pmMod.agentsQuery())

/** 播种一条任务（不在 runs 快照内；state 行带运行簿记 run_status）；extra 透传任务字段 */
function seedTask(
  id: string,
  fields: Record<string, unknown>,
  runStatus: string,
): void {
  pmSeed.tasks.push({
    id,
    title: `任务-${id}`,
    pipeline_run_id: id,
    ...fields,
  })
  pmSeed.states[id] = {
    pipeline_id: id,
    thread_id: `th-${id}`,
    source: 'checkpoint',
    state: { run_status: runStatus },
  }
}

const rowOf = (id: string): HTMLElement | null =>
  document.querySelector(`div[data-entry-key="${id}"]`)
const isShown = (id: string): boolean => rowOf(id) !== null
const labelOf = (id: string): string =>
  within(rowOf(id) as HTMLElement).getByTestId('pipeline-entry-status').textContent ?? ''
const tag = (label: string): HTMLElement => screen.getByRole('button', { name: `状态：${label}` })
/** 等面板数据落定（全被滤掉时落「无匹配结果」空态） */
const emptyView = (): Promise<HTMLElement> =>
  screen.findByText('无匹配结果（试试清除筛选或关键词）')

beforeEach(resetPmContainers)

describe('PipelineManagerWidget 状态筛选按行上显示的状态判定', () => {
  it('筛「已暂停」可见标签「已暂停（可恢复）」的行——运行簿记为 cancelled / failed 都算', async () => {
    // 同一标签、两种运行簿记：用户停止（cancelled）与崩溃遗留 stopped 投影（failed）
    seedTask('paused-cancel', { status: 'stopped' }, 'cancelled')
    seedTask('paused-crash', { status: 'stopped' }, 'failed')
    renderWithProviders(<PipelineManagerWidget />)
    // 缺省视野「运行中」：已暂停的行不占位
    await emptyView()
    expect(isShown('paused-cancel')).toBe(false)
    expect(isShown('paused-crash')).toBe(false)

    // 叠加勾「已暂停」（并集）：两行都可见，标签与筛选档对得上
    fireEvent.click(tag('已暂停'))
    expect(isShown('paused-cancel')).toBe(true)
    expect(isShown('paused-crash')).toBe(true)
    expect(labelOf('paused-cancel')).toBe('已暂停（可恢复）')
    expect(labelOf('paused-crash')).toBe('已暂停（可恢复）')

    // 反向对照：取消「已暂停」→ 两行再次被滤掉
    fireEvent.click(tag('已暂停'))
    expect(isShown('paused-cancel')).toBe(false)
    expect(isShown('paused-crash')).toBe(false)
  })

  it('筛「已完成」不混入标签「失败」的行；筛「失败」才见它', async () => {
    // 投影 failed × 簿记 completed：标签「失败」而 entry.status=completed
    seedTask('failed-proj', { status: 'failed' }, 'completed')
    seedTask('done', { status: 'completed' }, 'completed')
    renderWithProviders(<PipelineManagerWidget />)
    await emptyView()
    // 取消缺省「运行中」→ 全量视野：两行都在，标签分别是「失败」「已完成」
    fireEvent.click(tag('运行中'))
    expect(await screen.findByText('任务-failed-proj')).toBeInTheDocument()
    expect(labelOf('failed-proj')).toBe('失败')
    expect(labelOf('done')).toBe('已完成')

    // 只看「已完成」：标签「失败」的行不出现
    fireEvent.click(tag('已完成'))
    expect(isShown('done')).toBe(true)
    expect(isShown('failed-proj')).toBe(false)

    // 只看「失败」：标签「失败」的行出现，「已完成」的行不出现
    fireEvent.click(tag('已完成'))
    fireEvent.click(tag('失败'))
    expect(isShown('failed-proj')).toBe(true)
    expect(isShown('done')).toBe(false)
  })

  it('「等待子任务」在「运行中」下可见（下辖无运行中成员的等待行，非链活跃聚合放行）', async () => {
    // 父 stopped × 子任务未结算（子也停着）→ 标签「等待子任务」；子不在跑 → 不触发链活跃聚合
    seedTask('waiting', { status: 'stopped' }, 'suspended')
    seedTask('child', { status: 'stopped', parent_task_id: 'waiting' }, 'suspended')
    // 对照：无未结算子任务的 stopped 任务 → 标签「已暂停（可恢复）」，缺省「运行中」视野下不占位
    seedTask('paused', { status: 'stopped' }, 'suspended')
    renderWithProviders(<PipelineManagerWidget />)
    await screen.findByText('任务-waiting')
    expect(labelOf('waiting')).toBe('等待子任务')
    expect(isShown('waiting')).toBe(true)
    expect(isShown('paused')).toBe(false)
  })
})
