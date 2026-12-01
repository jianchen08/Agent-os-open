// @feature FP-T12 前端适配 | @ci frontend-test
/**
 * PipelineManagerWidget 任务行耗时回归（装机实证 2026-11-25）：
 * - 约 60 条已结束任务（已完成/失败/已暂停）耗时按「现在 − 创建」无限累加（最长
 *   988h）：任务端点结束时刻未出口 → 任务派生行结束时刻恒缺席；
 * - 同一任务在 runs 快照内/外走两条数据源分支，起点与终点口径不同；
 * - 运行中会话行显示 0ms：内核起新 run 不清上一轮 run_ended_at，runs 快照里
 *   结束早于开始，负差值被 formatDuration 兜底成 0ms。
 *
 * 契约：任务行耗时 = 任务结束时刻 − 任务创建时刻（已结束定格、不随时间增长；
 * 未结束取当前时刻），不随数据源分支变化；结束早于开始的结束时刻按未结束计时。
 * 时序一律 fake clock。
 */

import { act, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
// 顺序约束：先于被测组件 import——vi.mock 工厂体在被测组件初始化时执行，
// 届时本模块必须已求值（见 pmTestUtils 头注）
// eslint-disable-next-line import-x/order -- pmTestUtils 须先于被测组件求值（vi.mock 工厂时序约束，见 pmTestUtils 头注；禁用排序自动修防回归）
import { pmMod, pmSeed, renderPmAllStatuses, resetPmContainers } from './pmTestUtils'
import { PipelineManagerWidget } from '@/components/schema/widgets/PipelineManagerWidget'
import { renderWithProviders } from '@/test/renderWithProviders'

vi.mock('@/services/api/tasks', () => pmMod.tasksApi())
vi.mock('@/hooks/queries/usePipelineRunsQuery', () => pmMod.pipelineRunsQuery())
vi.mock('@/hooks/queries/useAllTasksQuery', () => pmMod.allTasksQuery())
vi.mock('@/hooks/queries/useSessionsQuery', () => pmMod.sessionsQuery())
vi.mock('@/hooks/queries/useAgentsQuery', () => pmMod.agentsQuery())

/** fake clock 基准时刻 */
const NOW = Date.parse('2026-11-25T02:24:00Z')
const SECOND = 1_000
const MINUTE = 60 * SECOND
const HOUR = 60 * MINUTE
const iso = (ms: number): string => new Date(ms).toISOString()

interface SeededTask {
  id: string
  status: string
  createdMs: number
  /** 任务结束时刻（任务端点 ended_at）；缺省 = 无结束时刻 */
  endedMs?: number
  /** 任务管道 state 行的运行簿记（run_status） */
  runStatus: string
  /** 管道落在 runs 快照内（runs 槽位行分支）；缺省 = 不在（任务派生行分支） */
  run?: { startedMs: number; endedMs?: number }
}

function seedTask(t: SeededTask): string {
  const title = `任务-${t.id}`
  pmSeed.tasks.push({
    id: t.id,
    title,
    status: t.status,
    pipeline_run_id: t.id,
    agent_name: 'general_agent',
    created_at: iso(t.createdMs),
    ...(t.endedMs === undefined ? {} : { ended_at: iso(t.endedMs) }),
  })
  pmSeed.states[t.id] = {
    pipeline_id: t.id,
    thread_id: `th-${t.id}`,
    source: 'memory',
    state: { run_status: t.runStatus },
  }
  if (t.run) {
    pmSeed.runs[t.id] = {
      pipeline_id: t.id,
      run_id: `run-${t.id}`,
      // 任务管道出生即写统一标题（= 任务标题）：runs 槽位行的行名取 run.title
      title,
      status: t.runStatus,
      started_at: iso(t.run.startedMs),
      ...(t.run.endedMs === undefined ? {} : { ended_at: iso(t.run.endedMs) }),
    }
  }
  return title
}

function rowOf(title: string): HTMLElement {
  return screen.getByText(title).closest('div[data-entry-key]') as HTMLElement
}
const labelOf = (title: string): string =>
  within(rowOf(title)).getByTestId('pipeline-entry-status').textContent ?? ''
/** 耗时列文本；null = 该行未渲染耗时（缺失态） */
const durationOf = (title: string): string | null =>
  within(rowOf(title)).queryByTestId('pipeline-entry-duration')?.textContent ?? null

/** 推进假时钟并冲洗渲染 */
async function tick(ms: number): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

beforeEach(() => {
  resetPmContainers()
  vi.useFakeTimers()
  vi.setSystemTime(NOW)
})

afterEach(() => {
  vi.useRealTimers()
})

describe('PipelineManagerWidget 任务行耗时口径', () => {
  it('已结束任务：耗时 = 结束 − 创建，时钟前拨不变（同屏运行中行驱动秒级重渲染）', async () => {
    // 装机实例同形：创建 → 结束 2 分 57 秒，面板曾显示 988h 且持续上涨
    const createdMs = NOW - 3 * HOUR
    const done = seedTask({
      id: 'done',
      status: 'completed',
      createdMs,
      endedMs: createdMs + 177 * SECOND,
      runStatus: 'completed',
    })
    const live = seedTask({
      id: 'live',
      status: 'running',
      createdMs: NOW - 61 * SECOND,
      runStatus: 'running',
    })
    renderPmAllStatuses(<PipelineManagerWidget />)
    expect(labelOf(done)).toBe('已完成')
    expect(durationOf(done)).toBe('2m 57s')
    expect(durationOf(live)).toBe('1m 1s')

    vi.setSystemTime(NOW + 988 * HOUR)
    await tick(SECOND)
    expect(durationOf(done)).toBe('2m 57s')
    // 对照：同屏运行中行随时钟增长（证明面板确实按新时钟重渲染过）
    expect(durationOf(live)).toBe('988h 1m')
  })

  it('未结束任务：耗时随时钟推进增长', async () => {
    const live = seedTask({
      id: 'live',
      status: 'running',
      createdMs: NOW - 61 * SECOND,
      runStatus: 'running',
    })
    renderWithProviders(<PipelineManagerWidget />)
    expect(durationOf(live)).toBe('1m 1s')
    await tick(MINUTE)
    expect(durationOf(live)).toBe('2m 1s')
  })

  it('同一任务：管道在 runs 快照内 / 不在快照内，标签与耗时相同（两数据源分支同口径）', async () => {
    const createdMs = NOW - 3 * HOUR
    const cases: Array<{
      name: string
      seed: Omit<SeededTask, 'run'>
      run: { startedMs: number; endedMs?: number }
      label: string
      duration: string
    }> = [
      {
        // 已结束：排队 10 分钟后起跑，run 只跑了 2 分 57 秒；任务级耗时 = 12 分 57 秒
        name: '已结束',
        seed: {
          id: 't',
          status: 'completed',
          createdMs,
          endedMs: createdMs + 777 * SECOND,
          runStatus: 'completed',
        },
        run: { startedMs: createdMs + 600 * SECOND, endedMs: createdMs + 777 * SECOND },
        label: '已完成',
        duration: '12m 57s',
      },
      {
        // 未结束：run 起跑晚于创建 1 分钟——runs 分支若以 run 起点计时会少算
        name: '未结束',
        seed: { id: 't', status: 'running', createdMs: NOW - 5 * MINUTE, runStatus: 'running' },
        run: { startedMs: NOW - 4 * MINUTE },
        label: '运行中',
        duration: '5m',
      },
    ]
    const read = async (withRun: boolean, c: (typeof cases)[number]) => {
      resetPmContainers()
      // 期望值以 NOW 为基准：每组读数前重置假时钟（上一组读数推进过时钟）
      vi.setSystemTime(NOW)
      const title = seedTask({ ...c.seed, ...(withRun ? { run: c.run } : {}) })
      const view = renderPmAllStatuses(<PipelineManagerWidget />)
      const atNow = [labelOf(title), durationOf(title)]
      await tick(MINUTE)
      const later = [labelOf(title), durationOf(title)]
      view.unmount()
      return { atNow, later }
    }
    for (const c of cases) {
      const inRuns = await read(true, c)
      const notInRuns = await read(false, c)
      expect(inRuns.atNow, c.name).toEqual([c.label, c.duration])
      expect(notInRuns, c.name).toEqual(inRuns)
    }
  })

  it('已到任务域终态而无结束时刻：不渲染耗时，不随时间累加，不显示假 0ms', async () => {
    const done = seedTask({
      id: 'done',
      status: 'completed',
      createdMs: NOW - 3 * HOUR,
      runStatus: 'completed',
    })
    seedTask({
      id: 'live',
      status: 'running',
      createdMs: NOW - 61 * SECOND,
      runStatus: 'running',
    })
    renderPmAllStatuses(<PipelineManagerWidget />)
    expect(labelOf(done)).toBe('已完成')
    expect(durationOf(done)).toBeNull()
    await tick(MINUTE)
    expect(durationOf(done)).toBeNull()
    expect(screen.queryByText('0ms')).toBeNull()
  })
})

describe('PipelineManagerWidget 会话行结束早于开始（陈旧簿记）', () => {
  it('按未结束计时：耗时随时钟增长，不显示 0ms', async () => {
    const title = '陈旧终点的会话管道'
    // 内核起新 run 只覆盖 run_started_at、不清上一轮 run_ended_at → 结束早于开始
    pmSeed.runs.stale = {
      pipeline_id: 'stale',
      run_id: 'run-stale',
      title,
      status: 'running',
      started_at: iso(NOW - 61 * SECOND),
      ended_at: iso(NOW - HOUR),
    }
    renderWithProviders(<PipelineManagerWidget />)
    expect(labelOf(title)).toBe('运行中')
    expect(durationOf(title)).toBe('1m 1s')
    expect(screen.queryByText('0ms')).toBeNull()
    await tick(MINUTE)
    expect(durationOf(title)).toBe('2m 1s')
  })

  it('对照：结束不早于开始的会话行照常定格，不随时钟变化', async () => {
    pmSeed.runs.done = {
      pipeline_id: 'done',
      run_id: 'run-done',
      title: '正常收束的会话管道',
      status: 'completed',
      started_at: iso(NOW - 2 * MINUTE),
      ended_at: iso(NOW - MINUTE),
    }
    // 同屏运行中行驱动秒级重渲染
    pmSeed.runs.live = {
      pipeline_id: 'live',
      run_id: 'run-live',
      title: '运行中的会话管道',
      status: 'running',
      started_at: iso(NOW - 61 * SECOND),
    }
    renderPmAllStatuses(<PipelineManagerWidget />)
    expect(durationOf('正常收束的会话管道')).toBe('1m')
    await tick(MINUTE)
    expect(durationOf('正常收束的会话管道')).toBe('1m')
    expect(durationOf('运行中的会话管道')).toBe('2m 1s')
  })
})
