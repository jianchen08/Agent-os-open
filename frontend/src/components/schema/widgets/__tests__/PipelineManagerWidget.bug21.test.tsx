// @feature FP-T12 前端适配 | @ci frontend-test
/**
 * PipelineManagerWidget BUG-21 回归测试（面板幽灵「执行中」+ 全面板假 0ms）：
 *
 * R47 实证（2026-09-15 22:12，dev + kernel DB）：runs 表零 running，面板仍显示
 * 13 条「任务:待执行 | 运行中 | 0ms」；最近完成条目时长全为假 0ms。根因形态：
 * - 未起跑任务管道（task_submit 出生后从未进消息循环）无 message_slots、无
 *   checkpoint → 内核 /pipelines/state 冷兜底不出口该行 → 第 2 源合并拿不到
 *   任何运行证据，陈旧 task.status=pending 被映射成 running 归入执行中；
 * - 任务端点（state 聚合）无时间戳真值，前端以渲染时刻兜底 startedAt →
 *   所有任务派生条目耗时 ≈ 0ms。
 *
 * 契约（runs 权威对账）：runs/state 双面均无行的管道，任务域未决态不猜
 * running（落 unknown 视图态）；无时间真值不产假 0ms（空值不渲染，占位已退役）。
 */

import { screen } from '@testing-library/react'
import { describe, expect, it, beforeEach } from 'vitest'
// 顺序约束：先于被测组件 import——vi.mock 工厂体在被测组件初始化时执行，
// 届时本模块必须已求值（见 pmTestUtils 头注）
// eslint-disable-next-line import-x/order -- pmTestUtils 须先于被测组件求值（vi.mock 工厂时序约束，见 pmTestUtils 头注；禁用排序自动修防回归）
import { pmMod, pmSeed, renderPmAllStatuses, resetPmContainers } from './pmTestUtils'
import { PipelineManagerWidget } from '@/components/schema/widgets/PipelineManagerWidget'
import { renderWithProviders } from '@/test/renderWithProviders'

// 渲染专用文件只触 query 读面：任务域端点经 useProjectsQuery 只走 fetchProjects，
// 暂停/取消/导航/工作空间/实时 usage 均不进入渲染路径（真实模块惰性加载等价）。
vi.mock('@/services/api/tasks', () => pmMod.tasksApi())
vi.mock('@/hooks/queries/usePipelineRunsQuery', () => pmMod.pipelineRunsQuery())
vi.mock('@/hooks/queries/useAllTasksQuery', () => pmMod.allTasksQuery())
vi.mock('@/hooks/queries/useSessionsQuery', () => pmMod.sessionsQuery())
vi.mock('@/hooks/queries/useAgentsQuery', () => pmMod.agentsQuery())

/** 播种一条「runs 窗口外 + state 行缺席」的任务（BUG-21 幽灵形态；任务载荷
 *  对齐 task_service 实际响应：无 timestamps 对象，created_at/updated_at 顶层
 *  字段——聚合行当前恒为空串） */
function seedUncoveredTask(
  taskStatus: string,
  extra: Record<string, unknown> = {},
) {
  pmSeed.tasks.push({
    id: 'stalePipe',
    title: '陈旧待执行任务',
    status: taskStatus,
    pipeline_run_id: 'stalePipe',
    agent_name: 'general_agent',
    created_at: '',
    updated_at: '',
    ...extra,
  })
}

describe('PipelineManagerWidget BUG-21 无运行证据不猜 running', () => {
  beforeEach(resetPmContainers)

  it('待执行任务 runs/state 双面无行：不归入执行中分组，状态落未知', async () => {
    seedUncoveredTask('pending')
    renderPmAllStatuses(<PipelineManagerWidget />)
    expect(await screen.findByText('陈旧待执行任务')).toBeInTheDocument()
    expect(screen.queryByText('执行中的管道')).toBeNull()
    expect(screen.getByText('最近完成')).toBeInTheDocument()
    expect(screen.getAllByTitle(/运行状态：未知/).length).toBeGreaterThanOrEqual(1)
  })

  it('陈旧 running 任务同款：无任何运行证据不按任务投影归执行中', async () => {
    seedUncoveredTask('running')
    renderPmAllStatuses(<PipelineManagerWidget />)
    expect(await screen.findByText('陈旧待执行任务')).toBeInTheDocument()
    expect(screen.queryByText('执行中的管道')).toBeNull()
  })

  it('对照：state 行在场 run_status=running（真实在飞）仍归执行中分组', async () => {
    seedUncoveredTask('running')
    pmSeed.states.stalePipe = {
      pipeline_id: 'stalePipe',
      thread_id: 'th-stale',
      source: 'memory',
      state: { run_status: 'running' },
    }
    renderWithProviders(<PipelineManagerWidget />)
    expect(await screen.findByText(/执行中的管道/)).toBeInTheDocument()
    expect(screen.getByText('陈旧待执行任务')).toBeInTheDocument()
  })

  it('state 行在场但无运行证据（装机活体 2026-11-01：出生行仅 task.* 键，无 run_status/ended/raw_error）→ 不猜 running，状态落未知', async () => {
    seedUncoveredTask('pending')
    // 内核 merge_cold_state 对表行非空管道出口（出生字段创建即落表），前端
    // 拿到的 st 在场但三源运行键全缺——旧推断兜底猜 running 显「运行中」，
    // 与任务域真值 pending（待执行，从未起跑）不一致。
    pmSeed.states.stalePipe = {
      pipeline_id: 'stalePipe',
      thread_id: 'th-stale',
      source: 'checkpoint',
      state: {},
    }
    renderPmAllStatuses(<PipelineManagerWidget />)
    expect(await screen.findByText('陈旧待执行任务')).toBeInTheDocument()
    expect(screen.queryByText('执行中的管道')).toBeNull()
    expect(screen.getAllByTitle(/运行状态：未知/).length).toBeGreaterThanOrEqual(1)
  })
})

describe('PipelineManagerWidget BUG-21 无时间真值不产假 0ms', () => {
  beforeEach(resetPmContainers)

  it('任务载荷无时间戳真值（聚合行空串）：耗时列不显示假 0ms', async () => {
    seedUncoveredTask('completed')
    renderPmAllStatuses(<PipelineManagerWidget />)
    expect(await screen.findByText('陈旧待执行任务')).toBeInTheDocument()
    expect(screen.queryByText('0ms')).toBeNull()
    // 无真值 = 耗时缺失不渲染任何占位（方案 B/P1-3 起 '--' 占位退役、空值
    // 不渲染；BUG-21「禁假 0ms」契约不变，缺失态即无值可显示）
    expect(screen.queryByText('--')).toBeNull()
  })

  it('载荷带 created_at/ended_at 真值（终态任务）：显示真实区间非 0ms', async () => {
    // 结束时刻取任务端点 ended_at（任务域终态随写；updated_at 聚合行恒空串不作终点）
    seedUncoveredTask('completed', {
      created_at: '2026-09-14T07:50:00Z',
      ended_at: '2026-09-14T07:53:05Z',
    })
    renderPmAllStatuses(<PipelineManagerWidget />)
    expect(await screen.findByText('陈旧待执行任务')).toBeInTheDocument()
    expect(screen.getByText('3m 5s')).toBeInTheDocument()
    expect(screen.queryByText('0ms')).toBeNull()
  })
})
