// @feature FP-0.2.四 前端组件补测 | @ci: frontend-test
/**
 * pipelineRowActions 单点判定语义表（审查回归锁）：
 * - 可见性：删除 task/session 管道行全状态在场（项目行除外）；暂停仅 running、
 *   恢复仅 suspended（终态无可暂停对象）。
 * - 路由：hasTaskFace 仅 task 行且带 taskId——Widget 动作分流与删除目标
 *   taskId 的唯一判定出口（该字段必须有消费语义，零消费即死代码回归红）。
 */
import { describe, expect, it } from 'vitest'
import { pipelineRowActions } from '../pipelineRowLifecycle'

const ALL_STATUSES = ['running', 'suspended', 'completed', 'failed', 'pending', 'unknown']

describe('pipelineRowActions 语义表（单点判定）', () => {
  it.each([
    ['task', 't-1'],
    ['session', undefined],
  ])('%s 管道行：删除任意状态在场，暂停/恢复仅运行态', (kind, taskId) => {
    for (const status of ALL_STATUSES) {
      const acts = pipelineRowActions({ kind, status, taskId })
      expect(acts.showDelete, `${kind}/${status} 删除应在场`).toBe(true)
      expect(acts.showPause, `${kind}/${status} 暂停仅 running`).toBe(status === 'running')
      expect(acts.showResume, `${kind}/${status} 恢复仅 suspended`).toBe(status === 'suspended')
    }
  })

  it('project 登记行：三类动作全部不在场（防行内双删除语义）', () => {
    const acts = pipelineRowActions({ kind: 'project', status: 'running' })
    expect(acts.showDelete).toBe(false)
    expect(acts.showPause).toBe(false)
    expect(acts.showResume).toBe(false)
    expect(acts.hasTaskFace).toBe(false)
  })

  it('hasTaskFace 路由语义：仅 task 行且带 taskId（session 行即使带 taskId 也不走任务域）', () => {
    expect(pipelineRowActions({ kind: 'task', status: 'running', taskId: 't-1' }).hasTaskFace).toBe(true)
    expect(pipelineRowActions({ kind: 'task', status: 'running' }).hasTaskFace).toBe(false)
    // 语义不等价锁：kind==='session' 且异常携带 taskId 时路由仍走管道域——
    // 与裸 entry.taskId 存在性判定的分叉正是单点收口要锁住的语义
    expect(pipelineRowActions({ kind: 'session', status: 'running', taskId: 't-x' }).hasTaskFace).toBe(false)
  })
})
