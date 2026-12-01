/**
 * @feature: FP-0.2.四 任务现场可用性闭环（实例点击路由 / 产物路径 / 状态行预览文案）
 *
 * buildSceneDetailBlocks 截断回取接线（缺陷A修复：命令实例展开要能看到日志输出）：
 * - 超阈结果（bash output > 8KB 被写入面截断）→ 截断块必须带可用的 onExpand
 *   （内部组装 messageId/callId/sequence 回取全量，回填 store 后 terminal 块
 *   自然带上完整 stdout）——现场页显式接线，与对话卡「缺省不接线」裁定不同源
 *   （对话卡 2026-11-18 裁定不接线；现场页任务 AC 明确要求日志可见）
 * - 未截断结果 → 无截断块，不产生多余交互
 * - terminal 块在截断态也必须在场（命令本体来自 args，不受结果截断影响）
 *
 * 防拟合：截断/未截断两组输入 + onExpand 调用参数断言（不是只断言存在）。
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { expandTruncatedToolResult } from '@/utils/toolResultBackfill'
import { buildSceneDetailBlocks } from '../sceneDetails'
import type { SceneActivity } from '../sceneActivities'

// vi.mock 被 vitest 提升到 import 之前执行，放 import 后仅为满足 import-order 分组
vi.mock('@/utils/toolResultBackfill', () => ({
  expandTruncatedToolResult: vi.fn(async () => true),
}))

function makeActivity(overrides: Partial<SceneActivity> = {}): SceneActivity {
  return {
    callId: 'call_test_1',
    toolName: 'bash',
    args: { command: 'echo hello-world-and-a-lot-more' },
    state: 'done',
    category: 'terminal',
    summary: 'echo hello-world-and-a-lot-more',
    messageId: 'msg_abc123',
    ...overrides,
  }
}

const truncatedMark = {
  __truncated: true,
  preview: '{"status": "completed", "handle": "h1", "output": "HEAD-OF-OUT',
  totalBytes: 64_000,
  sequence: 7,
}

beforeEach(() => {
  vi.mocked(expandTruncatedToolResult).mockClear()
})

describe('buildSceneDetailBlocks — 截断回取接线（缺陷A）', () => {
  it('未截断的完成态 bash：terminal 块在场且带输出，无截断块', () => {
    const blocks = buildSceneDetailBlocks(
      makeActivity({ result: { status: 'completed', output: 'OUT-LINE', exit_code: 0 } }),
    )
    const terminal = blocks.find((b) => b.contentType === 'terminal')
    expect(terminal).toBeDefined()
    expect(terminal?.terminal?.command).toBe('echo hello-world-and-a-lot-more')
    expect(terminal?.terminal?.output).toContain('OUT-LINE')
    expect(terminal?.terminal?.exitCode).toBe(0)
    expect(blocks.some((b) => b.id === 'result-truncated')).toBe(false)
  })

  it('超阈截断的 bash：截断块在场且 onExpand 已接线（回取全量后 stdout 可见）', async () => {
    const blocks = buildSceneDetailBlocks(makeActivity({ result: truncatedMark }))
    // 命令本体来自 args，截断不影响 terminal 块在场
    const terminal = blocks.find((b) => b.contentType === 'terminal')
    expect(terminal).toBeDefined()
    expect(terminal?.terminal?.command).toBe('echo hello-world-and-a-lot-more')

    const truncated = blocks.find((b) => b.id === 'result-truncated')
    expect(truncated).toBeDefined()
    // 现场页显式接线（区别于对话卡缺省 async () => false）：onExpand 必须是真实回取
    expect(typeof truncated?.onExpand).toBe('function')
    await expect(truncated?.onExpand?.()).resolves.toBe(true)
    expect(expandTruncatedToolResult).toHaveBeenCalledWith(
      expect.objectContaining({ messageId: 'msg_abc123', callId: 'call_test_1', sequence: 7 }),
    )
  })

  it('调用方显式传 onExpand 时优先用调用方的（不重复接线）', async () => {
    const callerExpand = vi.fn(async () => false)
    const blocks = buildSceneDetailBlocks(makeActivity({ result: truncatedMark }), callerExpand)
    const truncated = blocks.find((b) => b.id === 'result-truncated')
    await truncated?.onExpand?.()
    expect(callerExpand).toHaveBeenCalledTimes(1)
    expect(expandTruncatedToolResult).not.toHaveBeenCalled()
  })

  it('截断标记缺 sequence（历史消息无权威槽位）→ 不可回取，如实降级（onExpand 缺省不可用）', () => {
    const blocks = buildSceneDetailBlocks(
      makeActivity({ result: { ...truncatedMark, sequence: undefined } }),
    )
    const truncated = blocks.find((b) => b.id === 'result-truncated')
    expect(truncated).toBeDefined()
    // 无 sequence 无法定位单条 → 不给假的可回取交互（调了也只会失败）
    expect(truncated?.onExpand).toBeUndefined()
  })

  it('browser 截断结果（设备正文类）同样接线回取（不只 terminal 受益）', async () => {
    const blocks = buildSceneDetailBlocks(
      makeActivity({
        toolName: 'browser_snapshot',
        category: 'browser',
        summary: '页面快照',
        result: truncatedMark,
      }),
    )
    const truncated = blocks.find((b) => b.id === 'result-truncated')
    expect(truncated).toBeDefined()
    await expect(truncated?.onExpand?.()).resolves.toBe(true)
    expect(expandTruncatedToolResult).toHaveBeenCalled()
  })
})
