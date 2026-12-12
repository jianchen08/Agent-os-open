// @feature FP-T11 前端适配 | @ci frontend-test
/**
 * 任务管理面板「耗时口径 / 状态筛选 / 0ms」面板级独立验收（任务书 V-A：N1 / N3 / N4 + 退化）。
 *
 * 验收方新件：不依赖实现方测试与其共享夹具；数据源 query 以同步桩喂入，
 * 被测面 = 面板行构建 + 渲染 + 筛选全链路。时序一律 fake clock。
 *
 * 冻结口径：
 * - N1 任务行耗时：起点 = 任务创建时间；已结束取任务结束时间（定格），未结束取当前时刻；
 *   不随「管道在 / 不在 runs 快照」的数据源分支变化；
 * - N4 会话行拿到「结束早于开始」的数据按未结束计时，不显示 0ms；
 * - 退化：任务已到终态但无任何结束时刻 → 不渲染耗时、不随时间增长；
 * - N3 状态筛选按行上显示的状态判定（面板级复现）。
 */

import { act, fireEvent, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { PipelineManagerWidget } from '@/components/schema/widgets/PipelineManagerWidget'
import { renderWithProviders } from '@/test/renderWithProviders'

/** 面板数据源播种容器（每用例清空） */
const fx = vi.hoisted(() => ({
  runs: {} as Record<string, Record<string, unknown>>,
  states: {} as Record<string, Record<string, unknown>>,
  tasks: [] as Record<string, unknown>[],
}))

vi.mock('@/services/api/tasks', () => ({
  pauseTask: vi.fn(() => Promise.resolve()),
  resumeTask: vi.fn(() => Promise.resolve()),
  cancelTask: vi.fn(() => Promise.resolve()),
  deleteTask: vi.fn(() => Promise.resolve(true)),
  deleteProject: vi.fn(() => Promise.resolve({})),
  fetchProjects: vi.fn(() => Promise.resolve({ items: [] })),
}))
vi.mock('@/hooks/queries/useAllTasksQuery', () => ({ useAllTasksQuery: () => ({ data: fx.tasks }) }))
vi.mock('@/hooks/queries/usePipelineRunsQuery', () => ({
  usePipelineRunsQuery: () => ({ data: fx.runs }),
  usePipelineStatesQuery: () => ({ data: fx.states }),
  // 详情展开按 ids= 点拉（FE-10）：本文件不展开详情，挂起态即可
  usePipelineStateDetailQuery: () => ({ data: undefined }),
  readPipelineRuns: () => ({ ...fx.runs }),
  updatePipelineRunsCache: vi.fn(),
}))
vi.mock('@/hooks/queries/useSessionsQuery', () => ({
  useSessionsQuery: () => ({ data: [] }),
  readSessions: () => [],
  ensureSessionsLoaded: () => Promise.resolve([]),
}))
vi.mock('@/hooks/queries/useAgentsQuery', () => ({ useAgentsQuery: () => ({ data: [] }) }))

/** fake clock 基准 */
const NOW = Date.parse('2026-11-25T08:00:00Z')
const SECOND = 1000
const MINUTE = 60 * SECOND
const HOUR = 60 * MINUTE
const iso = (ms: number): string => new Date(ms).toISOString()

interface TaskSeed {
  id: string
  status: string
  createdMs: number
  /** 任务端点 ended_at；缺省 = 无结束时刻 */
  endedMs?: number
  parent?: string
  /** 管道 state 行的运行簿记 */
  runStatus?: string
  /** 落在 runs 快照内（缺省不在） */
  run?: { startedMs: number; endedMs?: number }
}

function seedTask(t: TaskSeed): string {
  const title = `验收任务-${t.id}`
  fx.tasks.push({
    id: t.id,
    title,
    status: t.status,
    pipeline_run_id: t.id,
    created_at: iso(t.createdMs),
    ...(t.endedMs === undefined ? {} : { ended_at: iso(t.endedMs) }),
    ...(t.parent ? { parent_task_id: t.parent } : {}),
  })
  if (t.runStatus) {
    fx.states[t.id] = {
      pipeline_id: t.id,
      thread_id: `thread-${t.id}`,
      source: 'memory',
      state: { run_status: t.runStatus },
    }
  }
  if (t.run) {
    fx.runs[t.id] = {
      pipeline_id: t.id,
      run_id: `run-${t.id}`,
      title,
      status: t.runStatus,
      started_at: iso(t.run.startedMs),
      ...(t.run.endedMs === undefined ? {} : { ended_at: iso(t.run.endedMs) }),
    }
  }
  return title
}

function seedSession(
  id: string,
  status: string,
  startedMs: number,
  endedMs?: number,
): string {
  const title = `会话管道-${id}`
  fx.runs[id] = {
    pipeline_id: id,
    run_id: `run-${id}`,
    title,
    status,
    started_at: iso(startedMs),
    ...(endedMs === undefined ? {} : { ended_at: iso(endedMs) }),
  }
  return title
}

const rowOf = (title: string): HTMLElement => screen.getByText(title).closest('div[data-entry-key]') as HTMLElement
const labelOf = (title: string): string =>
  within(rowOf(title)).getByTestId('pipeline-entry-status').textContent ?? ''
/** 耗时列文本；null = 该行未渲染耗时（缺失态） */
const durationOf = (title: string): string | null =>
  within(rowOf(title)).queryByTestId('pipeline-entry-duration')?.textContent ?? null
const isOnScreen = (title: string): boolean => screen.queryByText(title) !== null

/** 推进假时钟并冲洗渲染 */
async function tick(ms: number): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

/** 渲染并切到全量视野（状态标签全不选中 = 全量；无活跃会话时面板缺省选中「运行中」） */
function renderAll() {
  const view = renderWithProviders(<PipelineManagerWidget />)
  const runningTag = screen.getByRole('button', { name: '状态：运行中' })
  if (runningTag.getAttribute('aria-pressed') === 'true') fireEvent.click(runningTag)
  return view
}

/** 只勾指定状态档（先回全量再逐档点选） */
function selectStatuses(labels: string[]): void {
  for (const label of ['运行中', '已暂停', '已完成', '失败']) {
    const tag = screen.getByRole('button', { name: `状态：${label}` })
    const pressed = tag.getAttribute('aria-pressed') === 'true'
    if (pressed !== labels.includes(label)) fireEvent.click(tag)
  }
}

beforeEach(() => {
  for (const k of Object.keys(fx.runs)) delete fx.runs[k]
  for (const k of Object.keys(fx.states)) delete fx.states[k]
  fx.tasks.length = 0
  vi.useFakeTimers()
  vi.setSystemTime(NOW)
})

afterEach(() => {
  vi.useRealTimers()
})

describe('N1 任务行耗时口径', () => {
  it('已结束任务：耗时 = 结束 − 创建；时钟前进 1 小时后不变', async () => {
    const createdMs = NOW - 5 * HOUR - 13 * SECOND
    const done = seedTask({
      id: 'done',
      status: 'completed',
      createdMs,
      endedMs: createdMs + 125 * SECOND,
      runStatus: 'completed',
    })
    // 同屏一条运行中行驱动秒级重渲染（证明面板确实按新时钟重画过）
    const live = seedTask({ id: 'live', status: 'running', createdMs: NOW - 37 * SECOND, runStatus: 'running' })
    renderAll()
    expect(labelOf(done)).toBe('已完成')
    expect(durationOf(done)).toBe('2m 5s')

    vi.setSystemTime(NOW + HOUR)
    await tick(SECOND)
    expect(durationOf(done)).toBe('2m 5s')
    // 对照行已按新时钟重画（小时级粒度只出 h+m，秒位被舍去）
    expect(durationOf(live)).toBe('1h')
  })

  it('未结束任务：耗时随时钟推进增长', async () => {
    const live = seedTask({ id: 'live', status: 'running', createdMs: NOW - 37 * SECOND, runStatus: 'running' })
    renderAll()
    expect(durationOf(live)).toBe('37s')
    await tick(SECOND)
    expect(durationOf(live)).toBe('38s')
    await tick(19 * MINUTE)
    expect(durationOf(live)).toBe('19m 38s')
  })

  it('同一任务的两种夹具（管道在 / 不在 runs 快照）：标签与耗时一致', async () => {
    const createdMs = NOW - 5 * HOUR - 13 * SECOND
    const cases = [
      {
        name: '已结束',
        base: {
          id: 'same',
          status: 'completed',
          createdMs,
          endedMs: createdMs + 125 * SECOND,
          runStatus: 'completed',
        } as TaskSeed,
        // run 起跑晚于创建 10 分钟、只跑了 25 秒：任务级耗时仍 = 结束 − 创建
        run: { startedMs: createdMs + 600 * SECOND, endedMs: createdMs + 125 * SECOND },
        label: '已完成',
        duration: '2m 5s',
        later: '2m 5s',
      },
      {
        name: '未结束',
        base: { id: 'same', status: 'running', createdMs: NOW - 37 * SECOND, runStatus: 'running' } as TaskSeed,
        // run 起跑晚于创建 30 秒：以 run 起点计时会少算
        run: { startedMs: NOW - 7 * SECOND },
        label: '运行中',
        duration: '37s',
        later: '1m 37s',
      },
    ]
    for (const c of cases) {
      const read = async (withRun: boolean) => {
        fx.tasks.length = 0
        for (const k of Object.keys(fx.runs)) delete fx.runs[k]
        vi.setSystemTime(NOW)
        const title = seedTask({ ...c.base, ...(withRun ? { run: c.run } : {}) })
        const view = renderAll()
        const atNow = [labelOf(title), durationOf(title)]
        await tick(MINUTE)
        const later = [labelOf(title), durationOf(title)]
        view.unmount()
        return { atNow, later }
      }
      const inRuns = await read(true)
      const notInRuns = await read(false)
      expect(inRuns.atNow, c.name).toEqual([c.label, c.duration])
      expect(inRuns.later, c.name).toEqual([c.label, c.later])
      expect(notInRuns, `${c.name}（不在 runs 快照）`).toEqual(inRuns)
    }
  })

  it('起点是任务创建时间而非 run 起跑时刻（已结束行两分支同值）', async () => {
    const createdMs = NOW - 3 * HOUR
    const title = seedTask({
      id: 'queued',
      status: 'failed',
      createdMs,
      endedMs: createdMs + 901 * SECOND,
      runStatus: 'failed',
      run: { startedMs: createdMs + 780 * SECOND, endedMs: createdMs + 901 * SECOND },
    })
    renderAll()
    expect(labelOf(title)).toBe('失败')
    // 901 秒 = 15 分 1 秒；若以 run 起点计时只有 2m 1s
    expect(durationOf(title)).toBe('15m 1s')
  })
})

describe('退化：任务已到终态但没有任何结束时刻', () => {
  it('不渲染耗时、不随时间增长、不出假 0ms', async () => {
    const done = seedTask({ id: 'done', status: 'completed', createdMs: NOW - 3 * HOUR, runStatus: 'completed' })
    const live = seedTask({ id: 'live', status: 'running', createdMs: NOW - 37 * SECOND, runStatus: 'running' })
    renderAll()
    expect(labelOf(done)).toBe('已完成')
    expect(durationOf(done)).toBeNull()
    await tick(MINUTE)
    expect(durationOf(done)).toBeNull()
    expect(durationOf(live)).toBe('1m 37s')
    expect(screen.queryByText('0ms')).toBeNull()
  })

  it('失败任务缺结束时刻：同样不按进行中累加', async () => {
    const failed = seedTask({ id: 'failed', status: 'failed', createdMs: NOW - 3 * HOUR, runStatus: 'failed' })
    seedTask({ id: 'live', status: 'running', createdMs: NOW - 37 * SECOND, runStatus: 'running' })
    renderAll()
    expect(durationOf(failed)).toBeNull()
    await tick(MINUTE)
    expect(durationOf(failed)).toBeNull()
  })
})

describe('N4 会话行结束早于开始（陈旧簿记）', () => {
  it('按未结束计时：不显示 0ms，耗时随时钟增长', async () => {
    const stale = seedSession('stale', 'running', NOW - 37 * SECOND, NOW - 4 * HOUR)
    renderAll()
    expect(labelOf(stale)).toBe('运行中')
    expect(durationOf(stale)).toBe('37s')
    expect(screen.queryByText('0ms')).toBeNull()
    await tick(MINUTE)
    expect(durationOf(stale)).toBe('1m 37s')
  })

  it('对照：结束不早于开始的会话行照常定格，不随时钟变化', async () => {
    const done = seedSession('done', 'completed', NOW - 2 * MINUTE, NOW - MINUTE)
    // 同屏运行中行驱动秒级重渲染
    const live = seedSession('live', 'running', NOW - 37 * SECOND)
    renderAll()
    expect(durationOf(done)).toBe('1m')
    await tick(MINUTE)
    expect(durationOf(done)).toBe('1m')
    expect(durationOf(live)).toBe('1m 37s')
  })
})

describe('N3 面板级：状态筛选按行上显示的状态判定', () => {
  const titles: Record<string, string> = {}

  beforeEach(() => {
    // 标签「已暂停（可恢复）」而 entry.status=cancelled（用户停止的任务行）
    titles.pausedCancelled = seedTask({
      id: 'paused-cancelled',
      status: 'stopped',
      createdMs: NOW - HOUR,
      endedMs: NOW - 30 * MINUTE,
      runStatus: 'cancelled',
      run: { startedMs: NOW - HOUR, endedMs: NOW - 30 * MINUTE },
    })
    // 标签「失败」而 entry.status=completed
    titles.failedDone = seedTask({
      id: 'failed-done',
      status: 'failed',
      createdMs: NOW - HOUR,
      endedMs: NOW - 20 * MINUTE,
      runStatus: 'completed',
      run: { startedMs: NOW - HOUR, endedMs: NOW - 20 * MINUTE },
    })
    // 等待子任务：有未结算直接子任务
    titles.waiting = seedTask({ id: 'waiting', status: 'stopped', createdMs: NOW - HOUR, runStatus: 'suspended' })
    seedTask({
      id: 'waiting-child',
      status: 'running',
      createdMs: NOW - MINUTE,
      runStatus: 'running',
      parent: 'waiting',
    })
    titles.running = seedTask({ id: 'running', status: 'running', createdMs: NOW - MINUTE, runStatus: 'running' })
    titles.done = seedTask({
      id: 'done',
      status: 'completed',
      createdMs: NOW - HOUR,
      endedMs: NOW - MINUTE,
      runStatus: 'completed',
    })
    // 链活跃祖先：自身「已暂停（可恢复）」，直接子任务已结算，孙任务在跑
    titles.ancestor = seedTask({ id: 'ancestor', status: 'stopped', createdMs: NOW - 2 * HOUR, runStatus: 'cancelled' })
    seedTask({
      id: 'ancestor-child',
      status: 'completed',
      createdMs: NOW - 90 * MINUTE,
      runStatus: 'completed',
      parent: 'ancestor',
    })
    seedTask({
      id: 'ancestor-grandchild',
      status: 'running',
      createdMs: NOW - MINUTE,
      runStatus: 'running',
      parent: 'ancestor-child',
    })
    // 会话行「已取消」归「已暂停」
    titles.sessionCancelled = seedSession('session-cancelled', 'cancelled', NOW - HOUR, NOW - 30 * MINUTE)
  })

  it('夹具自检：全量视野下各行标签', () => {
    renderAll()
    expect(labelOf(titles.pausedCancelled)).toBe('已暂停（可恢复）')
    expect(labelOf(titles.failedDone)).toBe('失败')
    expect(labelOf(titles.waiting)).toBe('等待子任务')
    expect(labelOf(titles.running)).toBe('运行中')
    expect(labelOf(titles.done)).toBe('已完成')
    expect(labelOf(titles.ancestor)).toBe('已暂停（可恢复）')
    expect(labelOf(titles.sessionCancelled)).toBe('已取消')
  })

  it('筛「已暂停」：标签「已暂停（可恢复）」且 entry.status=cancelled 的行可见', () => {
    renderAll()
    selectStatuses(['已暂停'])
    expect(isOnScreen(titles.pausedCancelled)).toBe(true)
    expect(isOnScreen(titles.sessionCancelled)).toBe(true)
    expect(isOnScreen(titles.ancestor)).toBe(true)
    // 反向对照
    for (const t of [titles.failedDone, titles.waiting, titles.running, titles.done]) {
      expect(isOnScreen(t), t).toBe(false)
    }
  })

  it('筛「已完成」：标签「失败」而 entry.status=completed 的行不可见；筛「失败」时可见', () => {
    renderAll()
    selectStatuses(['已完成'])
    expect(isOnScreen(titles.done)).toBe(true)
    expect(isOnScreen(titles.failedDone)).toBe(false)
    selectStatuses(['失败'])
    expect(isOnScreen(titles.failedDone)).toBe(true)
    expect(isOnScreen(titles.done)).toBe(false)
  })

  it('筛「运行中」：「等待子任务」可见，链活跃祖先行保留，已暂停行不混入', () => {
    renderAll()
    selectStatuses(['运行中'])
    expect(isOnScreen(titles.waiting)).toBe(true)
    expect(isOnScreen(titles.running)).toBe(true)
    expect(isOnScreen(titles.ancestor)).toBe(true)
    for (const t of [titles.pausedCancelled, titles.failedDone, titles.done, titles.sessionCancelled]) {
      expect(isOnScreen(t), t).toBe(false)
    }
  })

  it('叠加取并集：「已暂停」+「失败」同时可见两档', () => {
    renderAll()
    selectStatuses(['已暂停', '失败'])
    expect(isOnScreen(titles.pausedCancelled)).toBe(true)
    expect(isOnScreen(titles.failedDone)).toBe(true)
    expect(isOnScreen(titles.done)).toBe(false)
    expect(isOnScreen(titles.running)).toBe(false)
  })
})
