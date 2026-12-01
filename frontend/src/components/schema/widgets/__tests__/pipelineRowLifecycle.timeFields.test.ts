// @feature FP-T12 前端组件补测
/**
 * 行时间界单源回归（pipelineRowLifecycle.taskRowTimeFields /
 * pipelineRowTimeFields）——任务管理面板耗时修复（装机实证 2026-11-25：已结束
 * 任务耗时 988h 仍在累加；运行中会话行显示 0ms）。
 *
 * 口径：任务行起点 = 任务创建时间；终点 = 任务结束时刻（在场即定格，不随时间
 * 增长）；结束早于开始的结束时刻是陈旧簿记，按未结束收口。
 */
import { describe, expect, it } from 'vitest'
import { pipelineRowTimeFields, taskRowTimeFields } from '../pipelineRowLifecycle'

const CREATED = '2026-10-14T21:50:00Z'
const ENDED = '2026-10-14T21:52:57Z'

describe('taskRowTimeFields：任务行时间界', () => {
  it('起点 = 任务创建时间；结束时刻在场即定格（snake_case / camelCase 两形态同取）', () => {
    expect(taskRowTimeFields({ status: 'completed', created_at: CREATED, ended_at: ENDED })).toEqual({
      startedAt: CREATED,
      endedAt: ENDED,
    })
    expect(taskRowTimeFields({ status: 'stopped', createdAt: CREATED, endedAt: ENDED })).toEqual({
      startedAt: CREATED,
      endedAt: ENDED,
    })
  })

  it('未结束任务（running/pending/evaluating/无结束注记的 stopped）：只有起点，耗时时钟起算', () => {
    for (const status of ['running', 'pending', 'evaluating', 'stopped']) {
      expect(taskRowTimeFields({ status, created_at: CREATED })).toEqual({ startedAt: CREATED })
    }
  })

  it('已到任务域终态而无结束时刻（completed/failed/timeout）：耗时不按进行中累加', () => {
    for (const status of ['completed', 'failed', 'timeout']) {
      expect(taskRowTimeFields({ status, created_at: CREATED })).toEqual({
        startedAt: CREATED,
        endedAtUnknown: true,
      })
    }
  })

  it('对照：终态任务带结束时刻 → 定格差值，不落 endedAtUnknown', () => {
    expect(taskRowTimeFields({ status: 'failed', created_at: CREATED, ended_at: ENDED })).toEqual({
      startedAt: CREATED,
      endedAt: ENDED,
    })
  })

  it('无创建时间真值 → 起点空串（缺失态；不以其它时刻兜底起点）', () => {
    expect(taskRowTimeFields({ status: 'running' })).toEqual({ startedAt: '' })
  })

  it('任务自身的结束时刻早于创建时刻 → 终点作废（不编造负耗时）', () => {
    expect(
      taskRowTimeFields({ status: 'completed', created_at: ENDED, ended_at: CREATED }),
    ).toEqual({ startedAt: ENDED, endedAtUnknown: true })
  })
})

describe('pipelineRowTimeFields：结束早于开始的陈旧簿记归一', () => {
  const START = '2026-11-24T10:00:00Z'

  it('结束早于开始 → 终点作废，按未结束收口（耗时时钟起算，不落负差值）', () => {
    expect(pipelineRowTimeFields(START, '2026-11-20T09:00:00Z')).toEqual({ startedAt: START })
  })

  it('结束不早于开始（含恰等于开始）→ 终点保留', () => {
    expect(pipelineRowTimeFields(START, '2026-11-24T10:05:00Z')).toEqual({
      startedAt: START,
      endedAt: '2026-11-24T10:05:00Z',
    })
    expect(pipelineRowTimeFields(START, START)).toEqual({ startedAt: START, endedAt: START })
  })

  it('结束缺席/空串/不可解析 → 未结束', () => {
    expect(pipelineRowTimeFields(START)).toEqual({ startedAt: START })
    expect(pipelineRowTimeFields(START, '')).toEqual({ startedAt: START })
    expect(pipelineRowTimeFields(START, null)).toEqual({ startedAt: START })
    expect(pipelineRowTimeFields(START, 'not-a-date')).toEqual({ startedAt: START })
  })
})
