// @feature: FP-0.2.〇 管道引擎 | @vision: V6 可即用 | @ci: frontend-test
/**
 * 「执行中」生成观感单点判定（任务 ffdb6d087487）。
 *
 * 契约：
 * - 输出收敛（generation_settled 到达）时，即使 runs 快照仍回填 running，
 *   生成观感立即让位为空闲（输出结束 → 状态切换 ≤1s）；
 * - 链尾 drain（roundQueueDepth > 0）恒优先于 settled：收尾队列未消费完
 *   不得显示空闲（eae6e717f 收尾快照语义保留）；
 * - 终态真值回填（pipeline_round_finished 到达 runStatus=completed）时
 *   值不变——settled 短路与终态同值，无闪烁。
 */
export interface GenerationStateInput {
  /** runs 快照该管道的 run 状态（undefined = 未注册/初载） */
  runStatus: string | undefined
  /** 输出收敛标记（generation_settled 写入；清除 = run 终态三出口 + 新 run 起点
   *  对账 user_message_confirmed/队列消费 + 带轮次序号的 stream_start。旧内核无
   *  round_index 的 stream_start 不清除——单次体幽灵轮防复亮） */
  settled: boolean
  /** 轮次收尾队列深度（>0 = 链尾 drain 未消费完） */
  roundQueueDepth: number
}

export function deriveIsGenerating({ runStatus, settled, roundQueueDepth }: GenerationStateInput): boolean {
  if (roundQueueDepth > 0) return true
  if (runStatus !== 'running') return false
  return !settled
}
