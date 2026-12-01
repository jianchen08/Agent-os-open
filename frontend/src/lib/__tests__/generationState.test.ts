// @feature: FP-0.2.〇 管道引擎 | @vision: V6 可即用 | @ci: frontend-test
import { describe, it, expect } from 'vitest'
import { deriveIsGenerating } from '../generationState'

/**
 * 「执行中」单点判定纯函数（任务 ffdb6d087487）。
 *
 * 意图：输出结束（generation_settled 到达）时即使 runs 快照仍回填 running，
 * 生成观感立即让位为空闲（≤1s）；链尾 drain（queue_depth>0）仍保持执行中；
 * 终态真值回填时值不变（无闪烁）。
 */
describe('deriveIsGenerating 单点判定', () => {
  it('running 且未 settled → true（正常生成中）', () => {
    expect(deriveIsGenerating({ runStatus: 'running', settled: false, roundQueueDepth: 0 })).toBe(true)
    expect(deriveIsGenerating({ runStatus: 'running', settled: false, roundQueueDepth: 3 })).toBe(true)
  })

  it('running 但 settled → false（输出已收敛，生成观感先行消除）', () => {
    expect(deriveIsGenerating({ runStatus: 'running', settled: true, roundQueueDepth: 0 })).toBe(false)
  })

  it('settled 但队列深度>0 → true（链尾 drain 未完，不得显示空闲）', () => {
    expect(deriveIsGenerating({ runStatus: 'running', settled: true, roundQueueDepth: 2 })).toBe(true)
  })

  it('终态 runStatus 恒 false（settled 真值回填同值，无闪烁）', () => {
    for (const s of ['completed', 'failed', 'cancelled'] as const) {
      expect(deriveIsGenerating({ runStatus: s, settled: true, roundQueueDepth: 0 })).toBe(false)
      expect(deriveIsGenerating({ runStatus: s, settled: false, roundQueueDepth: 0 })).toBe(false)
    }
  })

  it('runStatus 缺失（未注册管道/刷新初载）→ false', () => {
    expect(deriveIsGenerating({ runStatus: undefined, settled: false, roundQueueDepth: 0 })).toBe(false)
    expect(deriveIsGenerating({ runStatus: undefined, settled: true, roundQueueDepth: 0 })).toBe(false)
  })

  it('性质：settled 只影响 running 态；queueDepth 恒优先于 settled', () => {
    // queueDepth>0 时 settled 无论如何都 true（收尾快照语义保留）
    expect(deriveIsGenerating({ runStatus: 'completed', settled: false, roundQueueDepth: 1 })).toBe(true)
    expect(deriveIsGenerating({ runStatus: undefined, settled: true, roundQueueDepth: 1 })).toBe(true)
  })
})
