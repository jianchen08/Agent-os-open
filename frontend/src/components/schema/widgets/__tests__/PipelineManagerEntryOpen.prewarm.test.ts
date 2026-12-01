// @feature: FP-T12 前端适配（任务条目打开对话首屏预热） | @ci: frontend-test
/**
 * openEntryConversation 首屏预热测试（会话内首屏缺口修复 2026-11-22）。
 *
 * 病根：任务管理列表条目 = runs/states/任务列表三源合并（任一源说运行中即
 * 显示），而会话内首屏消费 runs query 缓存单源（执行态 effectiveIsGenerating、
 * 标签名 runsSnapshot[pid].title）。点击「打开对话」时刻若 runs 缓存对该管道
 * 无行（任务出生→内核首轮 record_run_start 落投影之间的窗口、或前端进程冷
 * 缓存），首屏双缺：消息气泡无「执行中」指示、标签落「未命名任务」，只能等
 * 30s 兜底轮询自愈（用户实证「过一会儿自己好」）。
 *
 * 修复：点击时刻把列表手里已有的权威投影（entry.status/name/threadId）预热
 * 进 runs 缓存——只补缺不覆盖；服务端真值随下次轮询按 started_at 对账覆盖。
 *
 * 行为断言口径（断输入→可观察副作用，不断内部调用）：
 * - 运行中条目点击后 runs 缓存可读出该管道行（status/title/thread_id）
 * - 已有行（服务端/WS 真值）不被预热覆盖
 * - 列表自身无标题（name=「未命名」占位）时不伪造 title
 * - project 登记行（非管道）不预热
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  buildPrewarmRunPatch,
  openEntryConversation,
} from '@/components/schema/widgets/PipelineManagerEntryOpen'
import { UNNAMED_ENTRY_NAME } from '@/components/schema/widgets/pipelineStatusVisuals'
import { readPipelineRuns } from '@/hooks/queries/usePipelineRunsQuery'
import { ensureSessionsLoaded, readSessions } from '@/hooks/queries/useSessionsQuery'
import { navigateToPipeline } from '@/services/pipelineNavigator'
import { queryClient } from '@/services/query/queryClient'
import { queryKeys } from '@/services/query/queryKeys'
import { useAgentTabStore } from '@/stores/agentTabStore'
import { useNotificationStore } from '@/stores/notificationStore'
import { useSessionStore } from '@/stores/sessionStore'
import type * as runsQueryModule from '@/hooks/queries/usePipelineRunsQuery'
import type { PipelineRunInfo, PipelineViewEntry } from '@/types/pipeline'

// 竞态窗口注入钩子：外层读之后、updater 执行之前触发（其余读写面走真实现，
// 见下方 mock 工厂的 passthrough 形态）
const raceInject = vi.hoisted(() => ({ beforeWrite: null as null | (() => void) }))
vi.mock('@/hooks/queries/usePipelineRunsQuery', async (importOriginal) => {
  const actual = await importOriginal<typeof runsQueryModule>()
  return {
    ...actual,
    updatePipelineRunsCache: (
      updater: (prev: Record<string, PipelineRunInfo>) => Record<string, PipelineRunInfo>,
    ) => {
      const inject = raceInject.beforeWrite
      raceInject.beforeWrite = null
      inject?.()
      return actual.updatePipelineRunsCache(updater)
    },
  }
})

vi.mock('@/hooks/queries/useSessionsQuery', () => ({
  readSessions: vi.fn(),
  ensureSessionsLoaded: vi.fn(),
}))
vi.mock('@/services/pipelineNavigator', () => ({ navigateToPipeline: vi.fn() }))
vi.mock('@/stores/agentTabStore', () => {
  const useAgentTabStore = Object.assign(vi.fn(), { getState: vi.fn() })
  return { useAgentTabStore }
})
vi.mock('@/stores/notificationStore', () => {
  const useNotificationStore = Object.assign(vi.fn(), { getState: vi.fn() })
  return { useNotificationStore }
})
vi.mock('@/stores/sessionListStore', () => {
  const useSessionListStore = Object.assign(vi.fn(), { getState: vi.fn() })
  return { useSessionListStore }
})
vi.mock('@/stores/sessionStore', () => {
  const useSessionStore = Object.assign(vi.fn(), { getState: vi.fn() })
  return { useSessionStore }
})

function makeEntry(overrides: Partial<PipelineViewEntry> = {}): PipelineViewEntry {
  return {
    key: 'pipe-1',
    pipelineId: 'pipe-1',
    runId: 'run-1',
    threadId: 's1',
    startedAt: '2026-11-22T00:00:00Z',
    name: '任务A',
    kind: 'task',
    taskId: 'task-1',
    status: 'running',
    ...overrides,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  // runs 缓存跨用例共享全局 queryClient 单例——逐例清空防预热行泄漏
  queryClient.clear()
  raceInject.beforeWrite = null
  vi.mocked(readSessions).mockReturnValue([{ id: 's1' }] as never)
  vi.mocked(ensureSessionsLoaded).mockResolvedValue(undefined as never)
  vi.mocked(navigateToPipeline).mockResolvedValue(true as never)
  // 导航后续 store 面：预热断言不消费，但导航主路径需要它们可调用
  vi.mocked(useSessionStore.getState).mockReturnValue({ activeSessionId: 'active' } as never)
  vi.mocked(useNotificationStore.getState).mockReturnValue({ addNotification: vi.fn() } as never)
  vi.mocked(useAgentTabStore.getState).mockReturnValue({
    tabs: [],
    switchToTab: vi.fn(),
    openSubAgentTab: vi.fn(),
    loadTabMessages: vi.fn(),
  } as never)
})

describe('openEntryConversation 首屏预热（会话内首屏缺口修复）', () => {
  it('运行中条目点击即预热 runs 行：会话内首帧可读出执行态与标题，不等 30s 轮询', async () => {
    // 两组有区分度输入（不同管道/状态/标题/线程），断同一预热性质
    await openEntryConversation(makeEntry({ pipelineId: 'pipe-1', runId: 'run-1', name: '任务A', status: 'running' }))
    await openEntryConversation(
      makeEntry({ key: 'pipe-2', pipelineId: 'pipe-2', runId: 'run-2', threadId: 's2', name: '审查管道', status: 'suspended' }),
    )
    const runs = readPipelineRuns()
    expect(runs['pipe-1']).toMatchObject({
      run_id: 'run-1',
      pipeline_id: 'pipe-1',
      thread_id: 's1',
      status: 'running',
      title: '任务A',
    })
    expect(runs['pipe-2']).toMatchObject({
      pipeline_id: 'pipe-2',
      thread_id: 's2',
      status: 'suspended',
      title: '审查管道',
    })
  })

  it('已有 runs 行（WS 增量/上次轮询的服务端真值）不被预热覆盖', async () => {
    queryClient.setQueryData(queryKeys.pipelineRuns, {
      'pipe-1': {
        run_id: 'run-1',
        pipeline_id: 'pipe-1',
        status: 'completed',
        title: '服务端真值标题',
        started_at: '2026-11-21T00:00:00Z',
        ended_at: '2026-11-21T01:00:00Z',
      },
    })
    await openEntryConversation(makeEntry())
    expect(readPipelineRuns()['pipe-1']).toMatchObject({
      status: 'completed',
      title: '服务端真值标题',
      ended_at: '2026-11-21T01:00:00Z',
    })
  })

  it('列表自身无标题（name=「未命名」占位）不预热 title——标签回落「未命名任务」而非写占位串', async () => {
    await openEntryConversation(makeEntry({ name: '未命名' }))
    expect(readPipelineRuns()['pipe-1']).toMatchObject({ status: 'running' })
    expect(readPipelineRuns()['pipe-1']?.title).toBeUndefined()
  })

  it('kind=project 登记行（非管道运行）早退，不预热任何行', async () => {
    await openEntryConversation(makeEntry({ kind: 'project', pipelineId: undefined, runId: 'project-p1' }))
    expect(readPipelineRuns()).toEqual({})
  })

  it('行存在但缺 title：只补名，既有 status/started_at 等字段逐字不动', async () => {
    queryClient.setQueryData(queryKeys.pipelineRuns, {
      'pipe-1': {
        run_id: 'run-9',
        pipeline_id: 'pipe-1',
        thread_id: 's9',
        status: 'running',
        started_at: '2026-11-20T00:00:00Z',
        total_tokens: { input: 1, output: 2, total: 3 },
      },
    })
    await openEntryConversation(makeEntry({ name: '任务A' }))
    // 属性级整行断言（非浅匹配）：除新增 title 外无任何字段被改写
    expect(readPipelineRuns()['pipe-1']).toEqual({
      run_id: 'run-9',
      pipeline_id: 'pipe-1',
      thread_id: 's9',
      title: '任务A',
      status: 'running',
      started_at: '2026-11-20T00:00:00Z',
      total_tokens: { input: 1, output: 2, total: 3 },
    })
  })

  it('行存在缺 title 且列表侧为占位名：不伪造 title，缓存不动', async () => {
    queryClient.setQueryData(queryKeys.pipelineRuns, {
      'pipe-1': {
        run_id: 'run-9',
        pipeline_id: 'pipe-1',
        status: 'suspended',
        started_at: '2026-11-20T00:00:00Z',
      },
    })
    await openEntryConversation(makeEntry({ name: UNNAMED_ENTRY_NAME }))
    expect(readPipelineRuns()['pipe-1']).toEqual({
      run_id: 'run-9',
      pipeline_id: 'pipe-1',
      status: 'suspended',
      started_at: '2026-11-20T00:00:00Z',
    })
  })

  it('WS 真值在口外读与缓存写之间到达：预热落空，服务端行逐字保留', async () => {
    const serverRow = {
      run_id: 'run-ws',
      pipeline_id: 'pipe-1',
      thread_id: 's1',
      title: '服务端真值标题',
      status: 'completed',
      started_at: '2026-11-21T00:00:00Z',
      ended_at: '2026-11-21T01:00:00Z',
    }
    raceInject.beforeWrite = () => {
      queryClient.setQueryData(queryKeys.pipelineRuns, { 'pipe-1': serverRow })
    }
    await openEntryConversation(makeEntry())
    expect(readPipelineRuns()['pipe-1']).toEqual(serverRow)
  })
})

describe('buildPrewarmRunPatch 纯函数（只补缺不覆盖契约的属性级断言）', () => {
  it('行已有真值 title → null（不覆盖服务端真值）', () => {
    const current = {
      run_id: 'run-1',
      pipeline_id: 'pipe-1',
      title: '真值标题',
      status: 'running',
      started_at: '',
    } as PipelineRunInfo
    expect(buildPrewarmRunPatch(makeEntry(), 'pipe-1', current)).toBeNull()
  })

  it('行在名缺：有可用名 → 只补 title；占位名 → null（缓存不动）', () => {
    const current = {
      run_id: 'run-1',
      pipeline_id: 'pipe-1',
      status: 'suspended',
      started_at: '2026-11-20T00:00:00Z',
    } as PipelineRunInfo
    expect(buildPrewarmRunPatch(makeEntry({ name: '任务A' }), 'pipe-1', current)).toEqual({
      title: '任务A',
    })
    expect(
      buildPrewarmRunPatch(makeEntry({ name: UNNAMED_ENTRY_NAME }), 'pipe-1', current),
    ).toBeNull()
  })

  it('行缺失 → 建行：字段对齐条目真值；占位名不发明 title', () => {
    expect(buildPrewarmRunPatch(makeEntry(), 'pipe-1', undefined)).toEqual({
      run_id: 'run-1',
      pipeline_id: 'pipe-1',
      thread_id: 's1',
      title: '任务A',
      status: 'running',
      started_at: '2026-11-22T00:00:00Z',
    })
    expect(buildPrewarmRunPatch(makeEntry({ name: UNNAMED_ENTRY_NAME }), 'pipe-x', undefined)).toEqual({
      run_id: 'run-1',
      pipeline_id: 'pipe-x',
      thread_id: 's1',
      status: 'running',
      started_at: '2026-11-22T00:00:00Z',
    })
  })
})
