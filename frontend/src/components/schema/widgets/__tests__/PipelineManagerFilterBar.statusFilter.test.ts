// @feature FP-T12 前端组件补测 | @ci frontend-test
/**
 * 状态筛选按行上显示的状态判定（用户裁定 2026-11-25）回归测试。
 *
 * 装机症状：筛「已暂停」只剩 1～2 条，不筛选能看到 8 条左右「已暂停（可恢复）/
 * 等待子任务」；筛「已完成」混进标签「失败」的行。根因：筛选按内核运行簿记
 * （entry.status：running/suspended/completed/failed/cancelled），行上文字按
 * task.status 折算（运行中/等待子任务/已暂停（可恢复）/失败/已完成/未知），两套
 * 词表不一致。口径：筛选键与行标签由同一套折算得出两个投影。
 *
 * 归组：运行中/等待子任务 → 运行中；已暂停（可恢复）/会话行已暂停、已取消 →
 * 已暂停；失败 → 失败；已完成 → 已完成；未知不归任何筛选（不新增筛选标签）。
 */
import { describe, expect, it } from 'vitest'
import { STATUS_FILTER_LABELS, matchesEntryFilters } from '../PipelineManagerFilterBar'
import { entryStatusFilterKey, entryStatusVisual } from '../pipelineStatusVisuals'
import type { PipelineStatus, PipelineViewEntry } from '@/types/pipeline'

function taskEntry(overrides: Partial<PipelineViewEntry> = {}): PipelineViewEntry {
  return { key: 'task-row', runId: 'task-row', kind: 'task', startedAt: '', ...overrides }
}
function sessionEntry(
  status: PipelineStatus,
  overrides: Partial<PipelineViewEntry> = {},
): PipelineViewEntry {
  return { key: 'session-row', runId: 'session-row', kind: 'session', status, startedAt: '', ...overrides }
}

/** 只勾一个状态标签 */
const under = (status: string, extra: Partial<Parameters<typeof matchesEntryFilters>[1]> = {}) => ({
  statusFilters: new Set([status]),
  sessionFilter: null,
  keyword: '',
  ...extra,
})
const labelOf = (entry: PipelineViewEntry): string => entryStatusVisual(entry)?.label ?? ''

describe('状态筛选按行上显示的状态判定', () => {
  it('不新增筛选标签：标签集仍为 运行中/已暂停/已完成/失败', () => {
    expect(Object.keys(STATUS_FILTER_LABELS)).toEqual(['running', 'suspended', 'completed', 'failed'])
  })

  it('标签「已暂停（可恢复）」× 运行簿记 cancelled：「已暂停」下可见，其余三档不可见', () => {
    const row = taskEntry({ taskStatus: 'stopped', status: 'cancelled' })
    expect(labelOf(row)).toBe('已暂停（可恢复）')
    expect(matchesEntryFilters(row, under('suspended'))).toBe(true)
    for (const other of ['running', 'completed', 'failed']) {
      expect(matchesEntryFilters(row, under(other)), other).toBe(false)
    }
  })

  it('标签「失败」× 运行簿记 completed：「已完成」下不可见，「失败」下可见', () => {
    const row = taskEntry({ taskStatus: 'failed', status: 'completed' })
    expect(labelOf(row)).toBe('失败')
    expect(matchesEntryFilters(row, under('completed'))).toBe(false)
    expect(matchesEntryFilters(row, under('failed'))).toBe(true)
  })

  it('标签「等待子任务」归「运行中」（活跃等待），不归「已暂停」', () => {
    const waiting = taskEntry({ taskStatus: 'stopped', hasPendingSubtasks: true, status: 'suspended' })
    expect(labelOf(waiting)).toBe('等待子任务')
    expect(matchesEntryFilters(waiting, under('running'))).toBe(true)
    expect(matchesEntryFilters(waiting, under('suspended'))).toBe(false)
    // 对照：同为 stopped 但挂号已空的行归「已暂停」，不归「运行中」
    const paused = taskEntry({ taskStatus: 'stopped', status: 'suspended' })
    expect(labelOf(paused)).toBe('已暂停（可恢复）')
    expect(matchesEntryFilters(paused, under('running'))).toBe(false)
    expect(matchesEntryFilters(paused, under('suspended'))).toBe(true)
  })

  it('链活跃祖先进「运行中」：下辖有运行中子孙的祖先行在「运行中」下保留', () => {
    const ancestor = taskEntry({ key: 'ancestor', taskStatus: 'stopped', status: 'suspended' })
    const chain = new Set(['ancestor'])
    expect(matchesEntryFilters(ancestor, under('running', { runningChainKeys: chain }))).toBe(true)
    // 反向对照①：不在活跃链上的同标签行「运行中」下不保留
    expect(matchesEntryFilters(ancestor, under('running'))).toBe(false)
    // 反向对照②：链活跃聚合只对「运行中」生效，不把祖先行带进其它档
    expect(matchesEntryFilters(ancestor, under('completed', { runningChainKeys: chain }))).toBe(false)
  })

  it('「未知」不归任何筛选：四档下都不可见，空集（全量）下可见', () => {
    const unknown = taskEntry({ taskStatus: 'running', status: 'unknown' })
    expect(labelOf(unknown)).toBe('未知')
    for (const status of Object.keys(STATUS_FILTER_LABELS)) {
      expect(matchesEntryFilters(unknown, under(status)), status).toBe(false)
    }
    expect(
      matchesEntryFilters(unknown, { statusFilters: new Set(), sessionFilter: null, keyword: '' }),
    ).toBe(true)
  })

  it('会话行：已暂停/已取消归「已暂停」，运行中/已完成/失败各归其档', () => {
    const expected: Array<[PipelineStatus, string]> = [
      ['suspended', 'suspended'],
      ['cancelled', 'suspended'],
      ['running', 'running'],
      ['completed', 'completed'],
      ['failed', 'failed'],
    ]
    for (const [status, filter] of expected) {
      const row = sessionEntry(status)
      for (const other of Object.keys(STATUS_FILTER_LABELS)) {
        expect(matchesEntryFilters(row, under(other)), `${status} under ${other}`).toBe(other === filter)
      }
    }
  })
})

describe('既有裁定不回退', () => {
  it('任意状态叠加取并集（2026-11-13）', () => {
    const filters = {
      statusFilters: new Set(['running', 'suspended']),
      sessionFilter: null,
      keyword: '',
    }
    expect(matchesEntryFilters(taskEntry({ taskStatus: 'stopped', hasPendingSubtasks: true, status: 'suspended' }), filters)).toBe(true)
    expect(matchesEntryFilters(taskEntry({ taskStatus: 'stopped', status: 'suspended' }), filters)).toBe(true)
    expect(matchesEntryFilters(taskEntry({ taskStatus: 'completed', status: 'completed' }), filters)).toBe(false)
  })

  it('关键词 ID 命中不受状态/会话筛选阻挡（2026-11-19）', () => {
    const unknown = taskEntry({ key: 'abc123def456', pipelineId: 'abc123def456', taskStatus: 'running', status: 'unknown' })
    expect(
      matchesEntryFilters(unknown, under('completed', { keyword: 'abc123', sessionFilter: 'sess-other' })),
    ).toBe(true)
  })

  it('关键词文字命中照旧与其余维度 AND；会话筛选行为不变', () => {
    const done = taskEntry({ key: 'p2', name: '验证任务', taskStatus: 'completed', status: 'completed' })
    expect(matchesEntryFilters(done, under('running', { keyword: '验证' }))).toBe(false)
    expect(matchesEntryFilters(done, under('completed', { keyword: '验证' }))).toBe(true)
    expect(matchesEntryFilters(done, under('completed', { sessionFilter: 'sess-other' }))).toBe(false)
  })

  it('项目登记行在状态筛选生效时不占位（空集下可见）', () => {
    const project = { key: 'project-1', runId: 'project-1', kind: 'project', startedAt: '' } as PipelineViewEntry
    expect(matchesEntryFilters(project, under('running'))).toBe(false)
    expect(
      matchesEntryFilters(project, { statusFilters: new Set(), sessionFilter: null, keyword: '' }),
    ).toBe(true)
  })
})

describe('筛选键与行标签同源', () => {
  it('每个显示标签恰归一个筛选档（或都不归），且与行标签同出一次折算', () => {
    const expectedGroup: Record<string, string | undefined> = {
      运行中: 'running',
      等待子任务: 'running',
      已暂停: 'suspended',
      '已暂停（可恢复）': 'suspended',
      已取消: 'suspended',
      失败: 'failed',
      已完成: 'completed',
      未知: undefined,
    }
    const rows: PipelineViewEntry[] = [
      taskEntry({ taskStatus: 'running', status: 'running' }),
      taskEntry({ taskStatus: 'evaluating', status: 'suspended' }),
      taskEntry({ taskStatus: 'pending' }),
      taskEntry({ taskStatus: 'stopped', hasPendingSubtasks: true, status: 'suspended' }),
      taskEntry({ taskStatus: 'stopped', status: 'suspended' }),
      // BUG-2b 终态防御：折算运行中 × 运行态已终 → 终态直出
      taskEntry({ taskStatus: 'running', status: 'completed' }),
      taskEntry({ taskStatus: 'running', status: 'failed' }),
      taskEntry({ taskStatus: 'running', status: 'cancelled' }),
      // BUG-21 无证据防御
      taskEntry({ taskStatus: 'running', status: 'unknown' }),
      taskEntry({ taskStatus: 'timeout', status: 'failed' }),
      taskEntry({ taskStatus: 'completed', status: 'suspended' }),
      taskEntry({ taskStatus: 'weird-status', status: 'running' }),
      sessionEntry('running'),
      sessionEntry('suspended'),
      sessionEntry('cancelled'),
      sessionEntry('completed'),
      sessionEntry('failed'),
      sessionEntry('unknown'),
    ]
    for (const row of rows) {
      const label = labelOf(row)
      const key = entryStatusFilterKey(row)
      expect(key, `「${label}」的筛选档`).toBe(expectedGroup[label])
      for (const status of Object.keys(STATUS_FILTER_LABELS)) {
        expect(matchesEntryFilters(row, under(status)), `「${label}」 under ${status}`).toBe(status === key)
      }
    }
  })
})
