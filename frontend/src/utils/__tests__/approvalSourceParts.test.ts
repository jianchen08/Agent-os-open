// @feature: FP-0.2.四 前端Schema | @vision: V2 全能闭环 | @ci: frontend-test
/**
 * SF-3 单一真值：审批来源行组装只此一处（formatApprovalSourceParts）。
 * flattenPendingGroups（拍平来源小字）与 interactionOrigin.formatApprovalSourceLine
 * （详情顶栏）同源复用——口径变更单点生效（2026-11-22 裁定曾需同改两处）。
 */
import { describe, expect, it } from 'vitest'
import { flattenPendingGroups, formatApprovalSourceParts } from '@/utils/approvalGroups'
import type { ApprovalItemInput, GroupTitleResolver } from '@/utils/approvalGroups'

const resolver: GroupTitleResolver = {
  sessionTitle: (i) => (i.sessionId ? `会话-${i.sessionId}` : ''),
  pipelineLabel: (i) => (i.pipelineId ? `管道-${i.pipelineId}` : ''),
}

describe('formatApprovalSourceParts（SF-3 单一真值）', () => {
  it('管道在前主位、会话带「会话：」前缀在后、空段滤除', () => {
    expect(formatApprovalSourceParts('管道-x', '会话-s').join(' · ')).toBe('管道-x · 会话：会话-s')
    expect(formatApprovalSourceParts('管道-x', '').join(' · ')).toBe('管道-x')
    expect(formatApprovalSourceParts('', '会话-s').join(' · ')).toBe('会话：会话-s')
    expect(formatApprovalSourceParts('', '')).toEqual([])
  })

  it('两处组装同源：拍平来源小字由同一函数产出', () => {
    const items: ApprovalItemInput[] = [
      { requestId: 'r1', title: 't', sessionId: 's-1', pipelineId: 'p-a', status: 'pending' },
    ]
    const flat = flattenPendingGroups(items, resolver)
    expect(flat[0].sourceLabel).toBe(
      formatApprovalSourceParts(
        resolver.pipelineLabel(items[0]),
        resolver.sessionTitle(items[0]),
      ).join(' · '),
    )
    expect(flat[0].sourceLabel).toBe('管道-p-a · 会话：会话-s-1')
  })
})
