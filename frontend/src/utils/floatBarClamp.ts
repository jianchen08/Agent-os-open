/**
 * 浮条视口钳位（现象2/3 共用纯函数，2026-12-04）。
 *
 * 形态契约：fixed 定位 + translate(-50%, -100%)（锚点=选区/卡片上缘中点，
 * 浮条底边中点贴锚点）。钳位职责：
 *  - 水平：浮条整体不出视口左右（EDGE_MARGIN 内缩）；浮条宽于视口时居中兜底；
 *  - 垂直：上方可视空间不足（auto-grow 高度增长/选区贴顶）→ 翻转到锚点下方
 *    （flipBelow=true，transform 换 translate(-50%, 0)）；
 *  - 键盘避让：viewport.top = visualViewport.offsetTop（键盘压缩后的可视区
 *    起点），上方空间判定与边界钳位都以可视区为界；
 *  - 兜底：锚点在可视区外（滚动/键盘顶推）时最终钳位保证浮条至少部分可见。
 */

/** 钳位视口描述（top = 可视区起点，键盘弹起时 = visualViewport.offsetTop） */
export interface ClampViewport {
  width: number
  height: number
  top?: number
}

/** 钳位结果：left/top 为 fixed 定位值；flipBelow=true 时 transform 用 translate(-50%, 0) */
export interface ClampedFloatBarPlacement {
  left: number
  top: number
  flipBelow: boolean
}

/** 视口边缘内缩（px） */
export const FLOAT_BAR_EDGE_MARGIN = 8

/**
 * 视口钳位：任意输入下返回的 placement 都落在可视视口内（性质保证）。
 * absolute 形态（CodeEditor 容器内坐标）不经本函数——容器内裁剪语义不同。
 */
export function clampFloatBarPosition(
  anchor: { x: number; y: number },
  size: { width: number; height: number },
  viewport: ClampViewport,
): ClampedFloatBarPlacement {
  const vpTop = viewport.top ?? 0
  const vpBottom = vpTop + viewport.height
  const margin = FLOAT_BAR_EDGE_MARGIN

  // 水平：半宽越界则钳边；浮条宽于可视宽（小屏）→ 居中兜底
  const maxHalfWidth = Math.max(0, (viewport.width - margin * 2) / 2)
  const halfWidth = size.width / 2
  const left =
    halfWidth > maxHalfWidth
      ? viewport.width / 2
      : Math.min(Math.max(anchor.x, margin + halfWidth), viewport.width - margin - halfWidth)

  // 垂直：上方可视空间不足 → 翻转到锚点下方
  const spaceAbove = anchor.y - margin - vpTop
  const flipBelow = size.height > spaceAbove
  let top: number
  if (flipBelow) {
    const belowMax = vpBottom - margin - size.height
    top = Math.max(vpTop, Math.min(anchor.y + margin, Math.max(belowMax, vpTop)))
  } else {
    top = anchor.y
  }
  // 终局兜底：锚点在可视区外（贴底/越界）时钳回可视区内（保证至少部分可见）
  top = Math.min(Math.max(top, vpTop), Math.max(vpTop, vpBottom - margin - size.height))

  return { left, top, flipBelow }
}
