/**
 * 兜底轮询失败退避曲线（纯函数，各兜底轮询点共用同一口径）
 *
 * 背景（2026-12-04 装机内核事故）：后端 pipeline-state.list 全库聚合劣化
 * （180~284s/请求）时，前端兜底轮询无退避地按固定间隔持续发请求（60s 超时
 * 后照发不误，实测 434 次/小时），构成雪崩燃料。退避语义：连续失败按
 * base * 3^failureCount 指数增长、封顶 maxMs；成功（failureCount 归零）即回
 * 基础间隔。曲线有唯一真源，调用方各自持有 base/max 常量。
 */
export function pollBackoffInterval(failureCount: number, baseMs: number, maxMs: number): number {
  return Math.min(baseMs * 3 ** Math.max(0, failureCount), maxMs)
}
