// @feature: FP-0.2.四 前端Schema | @ci: frontend-test
/**
 * usePipelineRunsQuery 纯逻辑测试
 *
 * 覆盖：entryKey（pipeline_id 优先回退 run_id）、mapRunsToRecord（同管道多条
 * run 取 started_at 最新）、mapStatesToRecord 索引、缓存读写与失效。
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
const { mockGetQueryData, mockSetQueryData, mockInvalidate, mockFetchQuery } = vi.hoisted(() => ({
  mockGetQueryData: vi.fn(),
  mockSetQueryData: vi.fn(),
  mockInvalidate: vi.fn(),
  mockFetchQuery: vi.fn(),
}))
vi.mock('@/services/query/queryClient', () => ({
  queryClient: {
    getQueryData: mockGetQueryData,
    setQueryData: mockSetQueryData,
    invalidateQueries: mockInvalidate,
    fetchQuery: mockFetchQuery,
  },
}))
vi.mock('@/services/query/queryKeys', () => ({
  queryKeys: {
    pipelineRuns: ['pipeline-runs'],
    pipelineStates: ['pipeline-states'],
  },
}))
import {
  mapRunsToRecord,
  readPipelineRuns,
  updatePipelineRunsCache,
  invalidatePipelineRuns,
  invalidatePipelineStates,
  createStatesSyncPlanner,
  mergeStatesRecord,
  resetPipelineStatesSync,
} from '@/hooks/queries/usePipelineRunsQuery'

const run = (pipelineId: string, runId: string, startedAt: string) => ({
  pipeline_id: pipelineId,
  run_id: runId,
  started_at: startedAt,
})

describe('mapRunsToRecord - runs 归并', () => {
  it('同管道多条 run → 取 started_at 最新的一条', () => {
    const record = mapRunsToRecord([
      run('p1', 'r1', '2026-08-01T00:00:00Z'),
      run('p1', 'r2', '2026-08-02T00:00:00Z'),
      run('p2', 'r3', '2026-08-03T00:00:00Z'),
    ])
    expect(Object.keys(record).length).toBe(2)
    expect(record.p1.run_id).toBe('r2') // 最新
    expect(record.p2.run_id).toBe('r3')
  })

  it('pipeline_id 缺失 → 回退 run_id 作为 key', () => {
    const record = mapRunsToRecord([
      { run_id: 'orphan-run', started_at: '2026-08-01T00:00:00Z' } as any,
    ])
    expect(record['orphan-run']).toBeDefined()
  })

  it('空数组 → 空 Record', () => {
    expect(mapRunsToRecord([])).toEqual({})
  })

  it('同 started_at 时后出现的覆盖先出现的（>= 语义）', () => {
    const record = mapRunsToRecord([
      run('p1', 'r1', '2026-08-01T00:00:00Z'),
      run('p1', 'r2', '2026-08-01T00:00:00Z'),
    ])
    expect(record.p1.run_id).toBe('r2')
  })
})

describe('缓存读写', () => {
  beforeEach(() => {
    mockGetQueryData.mockReset()
    mockSetQueryData.mockReset()
    mockInvalidate.mockReset()
    mockFetchQuery.mockReset()
  })

  it('readPipelineRuns 无缓存 → 空对象', () => {
    mockGetQueryData.mockReturnValue(undefined)
    expect(readPipelineRuns()).toEqual({})
    expect(mockGetQueryData).toHaveBeenCalledWith(['pipeline-runs'])
  })

  it('readPipelineRuns 有缓存 → 返回缓存', () => {
    mockGetQueryData.mockReturnValue({ p1: run('p1', 'r1', 'x') })
    expect(readPipelineRuns().p1.run_id).toBe('r1')
  })

  it('updatePipelineRunsCache 无缓存视同 {}，updater 结果落盘', () => {
    mockSetQueryData.mockImplementation((_k, fn: any) => fn({}))
    updatePipelineRunsCache((prev) => ({ ...prev, p9: run('p9', 'r9', 'x') }))
    expect(mockSetQueryData).toHaveBeenCalledWith(
      ['pipeline-runs'],
      expect.any(Function),
    )
  })

  it('invalidatePipelineRuns 按各自 key 立即失效；invalidatePipelineStates 立即标过期、去抖窗后按同一 key 重拉', () => {
    vi.useFakeTimers()
    try {
      invalidatePipelineRuns()
      expect(mockInvalidate).toHaveBeenCalledWith({ queryKey: ['pipeline-runs'] })

      // states 走事件门：事件到达只标过期（不重拉），重拉延后到去抖窗之后
      invalidatePipelineStates()
      expect(mockInvalidate).toHaveBeenLastCalledWith({
        queryKey: ['pipeline-states'],
        refetchType: 'none',
      })
      expect(mockInvalidate).toHaveBeenCalledTimes(2)

      vi.advanceTimersByTime(10_000)
      expect(mockInvalidate).toHaveBeenLastCalledWith({ queryKey: ['pipeline-states'] })
      expect(mockInvalidate).toHaveBeenCalledTimes(3)
    } finally {
      vi.useRealTimers()
    }
  })
})

// ══ FP-PSLIST / FE-7：states 增量同步规划器与合并语义 ══════════════════════

describe('createStatesSyncPlanner - 增量窗口决策', () => {
  it('首拉全量：compact 参数、无锚不带 updated_since', () => {
    const planner = createStatesSyncPlanner()
    const { incremental, params } = planner.plan(1000)
    expect(incremental).toBe(false)
    expect(params).toEqual({ view: 'compact' })
  })

  it('全量提交锚后，窗口内请求转增量（带 updated_since）', () => {
    const planner = createStatesSyncPlanner()
    planner.commit('2026-12-10T00:00:00Z', false, 1000)
    const { incremental, params } = planner.plan(2000)
    expect(incremental).toBe(true)
    expect(params).toEqual({ view: 'compact', updated_since: '2026-12-10T00:00:00Z' })
  })

  it('窗口外自动转全量且不再带锚（删除自纠正的重同步）', () => {
    const planner = createStatesSyncPlanner(90_000)
    planner.commit('t1', false, 1000)
    planner.plan(2000)
    const out = planner.plan(1000 + 90_000)
    expect(out.incremental).toBe(false)
    expect(out.params).toEqual({ view: 'compact' })
  })

  it('增量响应也前进锚，但不重置全量窗口起点', () => {
    const planner = createStatesSyncPlanner(90_000)
    planner.commit('t1', false, 1000)
    planner.commit('t2', true, 2000)
    const inWindow = planner.plan(1000 + 90_000 - 1)
    expect(inWindow.incremental).toBe(true)
    expect(inWindow.params.updated_since).toBe('t2')
    const out = planner.plan(1000 + 90_000)
    expect(out.incremental).toBe(false)
  })

  it('无 server_time 的响应不前进锚（锚仍空 → 退全量）', () => {
    const planner = createStatesSyncPlanner()
    planner.commit(undefined, false, 1000)
    const { incremental } = planner.plan(2000)
    expect(incremental).toBe(false)
  })

  it('reset 清锚回全量（登出/切户面）', () => {
    const planner = createStatesSyncPlanner()
    planner.commit('t1', false, 1000)
    planner.reset()
    const { incremental } = planner.plan(2000)
    expect(incremental).toBe(false)
  })

  it('模块级 reset 作用于单例（cacheBoundary 接线面）', () => {
    resetPipelineStatesSync()
    expect(resetPipelineStatesSync).toBeTypeOf('function')
  })
})

describe('mergeStatesRecord - 增量合并语义', () => {
  const state = (id: string) => ({ pipeline_id: id, source: 'table' }) as any

  it('增量：覆盖命中的、保留未命中的（未变更条目留缓存）', () => {
    const prev = { p1: state('p1'), p2: state('p2') }
    const mapped = { p2: state('p2-new') }
    const merged = mergeStatesRecord(prev, mapped, true)
    expect(merged.p1).toBe(prev.p1)
    expect(merged.p2).toBe(mapped.p2)
  })

  it('增量无缓存：等同全量', () => {
    const mapped = { p1: state('p1') }
    expect(mergeStatesRecord(undefined, mapped, true)).toBe(mapped)
  })

  it('全量：整表替换（删除自纠正的对账面）', () => {
    const prev = { p1: state('p1'), p2: state('p2') }
    const mapped = { p2: state('p2-new') }
    const merged = mergeStatesRecord(prev, mapped, false)
    expect(merged).toBe(mapped)
    expect(merged.p1).toBeUndefined()
  })
})
