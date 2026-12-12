// @feature: FP-T12 前端适配——审批回复收尾闸（目标任务 completed/failed 不出站并引导走上级） | @ci: frontend-test
/**
 * 审批回复出站闸测试（FP-TASK AC-21 前端半）
 *
 * 装机 2026-12-09 a52b9218c846：给已完成任务的对话页/审批卡发消息，run 被
 * task_reminder 当轮掐断、上级零知情。对话页已禁发；审批卡回复（交互卡浮层
 * respondChoice/respondConversation、审批面板提交）出站前走本闸——目标是
 * 收尾态任务则不出站并弹引导通知。
 *
 * runs 快照经应用单例 queryClient 播种（与生产 readPipelineRuns() 同一张缓存）。
 */
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { finishedSubTabNotice } from '@/components/chat/composerSend'
import { queryClient } from '@/services/query/queryClient'
import { queryKeys } from '@/services/query/queryKeys'
import { useNotificationStore } from '@/stores/notificationStore'
import { blockReplyIfTaskFinished, finishedReplyTarget } from '@/utils/finishedTaskReplyGuard'
import type { PipelineRunInfo } from '@/types/pipeline'

function seedRun(pipelineId: string, status: PipelineRunInfo['status']): void {
  queryClient.setQueryData<Record<string, PipelineRunInfo>>(queryKeys.pipelineRuns, {
    [pipelineId]: {
      run_id: `run-${pipelineId}`,
      pipeline_id: pipelineId,
      status,
      started_at: '2026-12-09T03:24:32Z',
    },
  })
}

beforeEach(() => {
  queryClient.clear()
  useNotificationStore.setState(useNotificationStore.getInitialState(), true)
})

afterEach(() => {
  queryClient.clear()
})

describe('finishedReplyTarget：审批回复的目标任务是否已收尾', () => {
  it.each(['completed', 'failed'] as const)('runs 快照 %s → 收尾', (status) => {
    seedRun('p-1', status)
    expect(finishedReplyTarget('p-1')).toBe(status)
  })

  it.each(['running', 'suspended', 'cancelled', 'unknown'] as const)(
    'runs 快照 %s → 未收尾（挂起/取消 = 等用户输入，不算收尾）',
    (status) => {
      seedRun('p-1', status)
      expect(finishedReplyTarget('p-1')).toBeUndefined()
    },
  )

  it('runs 快照里没有该管道（刚刷新未到 / 无此管道）→ 未收尾', () => {
    seedRun('p-other', 'completed')
    expect(finishedReplyTarget('p-1')).toBeUndefined()
  })

  it('卡不带管道坐标 → 未收尾', () => {
    seedRun('p-1', 'completed')
    expect(finishedReplyTarget(undefined)).toBeUndefined()
    expect(finishedReplyTarget('')).toBeUndefined()
  })
})

describe('blockReplyIfTaskFinished：审批回复出站闸', () => {
  it.each([
    { status: 'completed', hint: '任务已完成' },
    { status: 'failed', hint: '任务已失败' },
  ] as const)('目标 $status → 拦下（true）并弹引导通知，文案与对话页禁发同一函数', ({ status, hint }) => {
    seedRun('p-1', status)
    expect(blockReplyIfTaskFinished('p-1')).toBe(true)
    const notifications = useNotificationStore.getState().notifications
    expect(notifications).toHaveLength(1)
    expect(notifications[0].title).toBe('审批回复未发送')
    expect(notifications[0].message).toBe(finishedSubTabNotice(status))
    expect(notifications[0].message).toContain(hint)
    expect(notifications[0].message).toContain('会话主标签')
  })

  it('目标未收尾 → 放行（false），不打扰', () => {
    seedRun('p-1', 'running')
    expect(blockReplyIfTaskFinished('p-1')).toBe(false)
    expect(useNotificationStore.getState().notifications).toHaveLength(0)
  })
})
