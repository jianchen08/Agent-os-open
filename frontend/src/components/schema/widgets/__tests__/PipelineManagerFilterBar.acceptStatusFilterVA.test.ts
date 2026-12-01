// @feature FP-T11 前端适配 | @ci frontend-test
/**
 * 状态筛选按行上显示的状态判定——独立验收（任务书 V-A / N3）。
 *
 * 验收方新件：不依赖实现方测试与其共享夹具，直接以「行标签 × entry.status」
 * 夹具驱动筛选纯函数与行标签投影，逐档断「可见 / 不可见」。
 *
 * 冻结口径（用户裁定 2026-11-25）：
 * - 运行中、等待子任务 →「运行中」；
 * - 已暂停（可恢复）、会话行「已暂停」「已取消」→「已暂停」；
 * - 失败 →「失败」；已完成 →「已完成」；「未知」不归任何筛选（不新增筛选标签）。
 * 既有裁定保持：任意状态叠加取并集；勾「运行中」时下辖有运行中子孙的祖先行保留；
 * 关键词 ID 命中不受状态/会话筛选阻挡；会话筛选与关键词行为不变；
 * 项目登记行在状态筛选生效时不占位。
 */

import { describe, expect, it } from 'vitest'
import {
  STATUS_FILTER_LABELS,
  matchesEntryFilters,
} from '@/components/schema/widgets/PipelineManagerFilterBar'
import {
  entryStatusFilterKey,
  entryStatusIconKind,
  entryStatusVisual,
} from '@/components/schema/widgets/pipelineStatusVisuals'
import { TASK_STATUSES } from '@/types/taskStatus'
import type { PipelineStatus, PipelineViewEntry } from '@/types/pipeline'

type FilterKey = keyof typeof STATUS_FILTER_LABELS

const FILTER_KEYS = Object.keys(STATUS_FILTER_LABELS) as FilterKey[]

/** 只勾一档状态筛选（无会话/关键词维度） */
const only = (key: FilterKey, extra: Partial<Parameters<typeof matchesEntryFilters>[1]> = {}) => ({
  statusFilters: new Set<string>([key]),
  sessionFilter: null,
  keyword: '',
  ...extra,
})

function entry(over: Partial<PipelineViewEntry>): PipelineViewEntry {
  return { key: 'k', runId: 'k', kind: 'session', name: '行', startedAt: '', status: 'running', ...over }
}

const taskEntry = (taskStatus: string | undefined, runStatus: PipelineStatus | undefined): PipelineViewEntry =>
  entry({
    key: 't',
    pipelineId: 't',
    kind: 'task',
    taskStatus,
    status: runStatus,
  })

/** 行在各筛选档下的可见性向量（键序 = 筛选标签键序） */
function visibility(e: PipelineViewEntry): Record<FilterKey, boolean> {
  const out = {} as Record<FilterKey, boolean>
  for (const key of FILTER_KEYS) out[key] = matchesEntryFilters(e, only(key))
  return out
}

describe('状态筛选归组：行标签 × 筛选档（逐档可见性向量）', () => {
  const cases: Array<{
    name: string
    entry: PipelineViewEntry
    label: string
    visibleUnder: FilterKey | null
  }> = [
    // —— 任务行 ——
    {
      name: '标签「已暂停（可恢复）」而 entry.status=cancelled（用户停止的任务行）',
      entry: taskEntry('stopped', 'cancelled'),
      label: '已暂停（可恢复）',
      visibleUnder: 'suspended',
    },
    {
      name: '标签「已暂停（可恢复）」而 entry.status=suspended',
      entry: taskEntry('stopped', 'suspended'),
      label: '已暂停（可恢复）',
      visibleUnder: 'suspended',
    },
    {
      name: '标签「失败」而 entry.status=completed（投影 failed、运行正常收束）',
      entry: taskEntry('failed', 'completed'),
      label: '失败',
      visibleUnder: 'failed',
    },
    {
      name: '标签「失败」而 entry.status=failed',
      entry: taskEntry('failed', 'failed'),
      label: '失败',
      visibleUnder: 'failed',
    },
    {
      name: '标签「失败」而运行簿记 suspended（timeout 投影）',
      entry: taskEntry('timeout', 'suspended'),
      label: '失败',
      visibleUnder: 'failed',
    },
    {
      name: '标签「等待子任务」而 entry.status=suspended',
      entry: { ...taskEntry('stopped', 'suspended'), hasPendingSubtasks: true },
      label: '等待子任务',
      visibleUnder: 'running',
    },
    {
      name: '标签「等待子任务」而 entry.status=running',
      entry: { ...taskEntry('stopped', 'running'), hasPendingSubtasks: true },
      label: '等待子任务',
      visibleUnder: 'running',
    },
    {
      name: '标签「运行中」',
      entry: taskEntry('running', 'running'),
      label: '运行中',
      visibleUnder: 'running',
    },
    {
      name: '标签「已完成」',
      entry: taskEntry('completed', 'completed'),
      label: '已完成',
      visibleUnder: 'completed',
    },
    {
      name: '标签「已完成」来自 BUG-2b 终态防御（投影 running、运行 completed）',
      entry: taskEntry('running', 'completed'),
      label: '已完成',
      visibleUnder: 'completed',
    },
    {
      name: '标签「未知」（投影 running、运行态缺席）——不归任何筛选',
      entry: taskEntry('running', undefined),
      label: '未知',
      visibleUnder: null,
    },
    // —— 会话行 ——
    { name: '会话行「已暂停」', entry: entry({ status: 'suspended' }), label: '已暂停', visibleUnder: 'suspended' },
    { name: '会话行「已取消」', entry: entry({ status: 'cancelled' }), label: '已取消', visibleUnder: 'suspended' },
    { name: '会话行「运行中」', entry: entry({ status: 'running' }), label: '运行中', visibleUnder: 'running' },
    { name: '会话行「失败」', entry: entry({ status: 'failed' }), label: '失败', visibleUnder: 'failed' },
    { name: '会话行「已完成」', entry: entry({ status: 'completed' }), label: '已完成', visibleUnder: 'completed' },
    { name: '会话行「未知」——不归任何筛选', entry: entry({ status: 'unknown' }), label: '未知', visibleUnder: null },
  ]

  for (const c of cases) {
    it(`${c.name}：标签「${c.label}」只在「${c.visibleUnder ?? '（无）'}」下可见`, () => {
      expect(entryStatusVisual(c.entry)?.label).toBe(c.label)
      const vector = visibility(c.entry)
      for (const key of FILTER_KEYS) {
        expect(vector[key], `筛选「${STATUS_FILTER_LABELS[key]}」`).toBe(key === c.visibleUnder)
      }
      expect(entryStatusFilterKey(c.entry) ?? null).toBe(c.visibleUnder)
    })
  }

  it('反向对照：每一档筛选下，归属别的档的行一律不可见（向量互斥）', () => {
    for (const c of cases) {
      if (c.visibleUnder === null) continue
      const vector = visibility(c.entry)
      const visible = FILTER_KEYS.filter((key) => vector[key])
      expect(visible, c.name).toEqual([c.visibleUnder])
    }
  })

  it('不新增筛选标签：筛选档恒为 运行中/已暂停/已完成/失败 四档', () => {
    expect(FILTER_KEYS).toEqual(['running', 'suspended', 'completed', 'failed'])
    expect(Object.values(STATUS_FILTER_LABELS)).toEqual(['运行中', '已暂停', '已完成', '失败'])
  })
})

describe('既有裁定保持', () => {
  const paused = taskEntry('stopped', 'cancelled')
  const done = taskEntry('completed', 'completed')
  const failed = taskEntry('failed', 'completed')

  it('任意状态叠加取并集', () => {
    const both = { statusFilters: new Set(['suspended', 'completed']), sessionFilter: null, keyword: '' }
    expect(matchesEntryFilters(paused, both)).toBe(true)
    expect(matchesEntryFilters(done, both)).toBe(true)
    expect(matchesEntryFilters(failed, both)).toBe(false)
  })

  it('链活跃祖先行只在勾了「运行中」时保留；自身状态仍按自身归组', () => {
    // 祖先自身停在「已暂停（可恢复）」，下辖有运行中子孙
    const ancestor = { ...taskEntry('stopped', 'cancelled'), key: 'ancestor', hasRunningDescendant: true }
    const chain = new Set(['ancestor'])
    expect(matchesEntryFilters(ancestor, only('running', { runningChainKeys: chain }))).toBe(true)
    // 反向对照：没勾「运行中」时链聚合不生效
    expect(matchesEntryFilters(ancestor, only('completed', { runningChainKeys: chain }))).toBe(false)
    expect(matchesEntryFilters(ancestor, only('suspended', { runningChainKeys: chain }))).toBe(true)
    // 反向对照：未传链集 / 链集不含本行 → 不保留
    expect(matchesEntryFilters(ancestor, only('running'))).toBe(false)
    expect(matchesEntryFilters(ancestor, only('running', { runningChainKeys: new Set() }))).toBe(false)
    // 反向对照：自身不在链上的同状态行不保留
    expect(matchesEntryFilters(paused, only('running', { runningChainKeys: chain }))).toBe(false)
  })

  it('关键词 ID 命中不受状态/会话筛选阻挡', () => {
    const idHit = { statusFilters: new Set(['running']), sessionFilter: 'other-session', keyword: 't' }
    expect(matchesEntryFilters(paused, idHit)).toBe(true)
    // 反向对照：文字命中照旧受浏览维度约束
    const textHit = { statusFilters: new Set(['running']), sessionFilter: null, keyword: '行' }
    expect(matchesEntryFilters(paused, textHit)).toBe(false)
    expect(matchesEntryFilters(paused, { ...textHit, statusFilters: new Set() })).toBe(true)
  })

  it('会话筛选：主管道靠 threadId、血缘子任务靠 originSessionId，孤儿被滤', () => {
    const main = entry({ threadId: 's1', status: 'completed' })
    const child = taskEntry('completed', 'completed')
    const orphan = entry({ status: 'completed' })
    const bySession = { statusFilters: new Set<string>(), sessionFilter: 's1', keyword: '' }
    expect(matchesEntryFilters(main, bySession)).toBe(true)
    expect(matchesEntryFilters({ ...child, originSessionId: 's1' }, bySession)).toBe(true)
    expect(matchesEntryFilters(orphan, bySession)).toBe(false)
    // 状态与会话两维 AND
    expect(
      matchesEntryFilters({ ...main, status: 'running' }, { ...bySession, statusFilters: new Set(['completed']) }),
    ).toBe(false)
  })

  it('项目登记行在状态筛选生效时不占位；不筛选时照常在场', () => {
    const project = entry({ key: 'proj', kind: 'project', status: undefined })
    for (const key of FILTER_KEYS) expect(matchesEntryFilters(project, only(key))).toBe(false)
    expect(matchesEntryFilters(project, { statusFilters: new Set(), sessionFilter: null, keyword: '' })).toBe(true)
    expect(entryStatusFilterKey(project)).toBeUndefined()
  })
})

describe('同源性质：筛选键与行标签出自同一折算（全矩阵）', () => {
  const RUN_STATUSES: Array<PipelineStatus | undefined> = [
    undefined,
    'running',
    'suspended',
    'completed',
    'failed',
    'cancelled',
    'unknown',
  ]
  /** 筛选档 → 允许出现在该档下的行标签（任务词表 ∪ 会话词表） */
  const LABELS_UNDER: Record<FilterKey, string[]> = {
    running: ['运行中', '等待子任务'],
    suspended: ['已暂停（可恢复）', '已暂停', '已取消'],
    completed: ['已完成'],
    failed: ['失败'],
  }

  for (const taskStatus of [...TASK_STATUSES, 'cancelled', 'not-a-status']) {
    for (const hasPending of [false, true]) {
      for (const runStatus of RUN_STATUSES) {
        it(`(${taskStatus}, 挂号=${hasPending}, 运行=${runStatus})`, () => {
          const e = { ...taskEntry(taskStatus, runStatus), hasPendingSubtasks: hasPending }
          const label = entryStatusVisual(e)?.label
          const key = entryStatusFilterKey(e)
          // ① 任一单档筛选命中 ⇔ 该档允许此行标签
          for (const f of FILTER_KEYS) {
            const visible = matchesEntryFilters(e, only(f))
            const allowed = key === f
            expect(visible, `筛选「${STATUS_FILTER_LABELS[f]}」× 标签「${label}」`).toBe(allowed)
            if (allowed) expect(LABELS_UNDER[f], `标签「${label}」归「${STATUS_FILTER_LABELS[f]}」`).toContain(label)
          }
          // ② 「未知」不归任何档
          if (label === '未知') expect(key).toBeUndefined()
        })
      }
    }
  }

  it('状态图标种类（既有平行分支 entryStatusIconKind）与筛选键当前不分叉', () => {
    const ICON_OF: Partial<Record<FilterKey, string>> = {
      running: 'running',
      suspended: 'paused',
      completed: 'completed',
      failed: 'failed',
    }
    const RUN_STATUSES: Array<PipelineStatus | undefined> = [undefined, 'running', 'suspended', 'completed', 'failed', 'cancelled', 'unknown']
    for (const taskStatus of [...TASK_STATUSES, 'cancelled', 'not-a-status']) {
      for (const hasPending of [false, true]) {
        for (const runStatus of RUN_STATUSES) {
          const e = { ...taskEntry(taskStatus, runStatus), hasPendingSubtasks: hasPending }
          const key = entryStatusFilterKey(e)
          expect(entryStatusIconKind(e), `(${taskStatus},${hasPending},${runStatus})`).toBe(
            key ? ICON_OF[key] : 'unknown',
          )
        }
      }
    }
  })
})
