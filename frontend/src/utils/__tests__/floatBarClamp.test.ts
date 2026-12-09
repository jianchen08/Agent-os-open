// @feature FP-0.2.评审引用交互 现象2：浮条视口钳位 | @ci: frontend-test
/**
 * 浮条视口钳位纯函数（现象2）契约测试。
 *
 * 形态：fixed 定位 + translate(-50%, -100%)（锚点=选区中点上方的浮条底边中点）。
 * 钳位职责：
 *  - 水平：浮条整体不出视口左右（margin 内缩）；
 *  - 垂直：上方放不下（auto-grow 高度增长/选区贴顶）→ 翻转到锚点下方；
 *  - 下方也放不下（键盘弹起压缩可视高）→ 贴可视视口顶格钳住（保底可见）；
 *  - 键盘避让：viewport.top = visualViewport.offsetTop（键盘压缩后的可视区起点）。
 *
 * 防拟合：多组有区分度输入（正常/贴左/贴右/贴顶/超高/键盘压缩/小屏）+ 性质断言
 * （任意输入下 placement 都落在可视视口内）。
 */

import { describe, expect, it } from 'vitest'
import { clampFloatBarPosition } from '@/utils/floatBarClamp'

const VW = 800
const VH = 600

describe('clampFloatBarPosition：水平钳位', () => {
  it('正常居中锚点 → 原样（不翻转、left 不动）', () => {
    const p = clampFloatBarPosition({ x: 400, y: 300 }, { width: 200, height: 60 }, { width: VW, height: VH })
    expect(p.flipBelow).toBe(false)
    expect(p.left).toBe(400)
    expect(p.top).toBe(300)
  })

  it('锚点贴左（W/2 越界）→ left 钳到 margin + W/2；贴右对称（第二组输入）', () => {
    const leftClamped = clampFloatBarPosition({ x: 10, y: 300 }, { width: 200, height: 60 }, { width: VW, height: VH })
    expect(leftClamped.left).toBe(8 + 100)
    const rightClamped = clampFloatBarPosition({ x: 795, y: 300 }, { width: 200, height: 60 }, { width: VW, height: VH })
    expect(rightClamped.left).toBe(VW - 8 - 100)
  })

  it('浮条宽于视口（小屏）→ 水平居中兜底（不溢出）', () => {
    const p = clampFloatBarPosition({ x: 200, y: 300 }, { width: 900, height: 60 }, { width: VW, height: VH })
    expect(p.left).toBe(VW / 2)
  })
})

describe('clampFloatBarPosition：垂直翻转与保底', () => {
  it('上方放得下 → 不翻转（auto-grow 高度增长后 y - H 仍 ≥ margin）', () => {
    const p = clampFloatBarPosition({ x: 400, y: 300 }, { width: 200, height: 120 }, { width: VW, height: VH })
    expect(p.flipBelow).toBe(false)
    expect(p.top).toBe(300)
  })

  it('上方放不下（选区贴顶/高度增长）→ 翻转到锚点下方', () => {
    const p = clampFloatBarPosition({ x: 400, y: 100 }, { width: 200, height: 120 }, { width: VW, height: VH })
    expect(p.flipBelow).toBe(true)
    expect(p.top).toBe(100 + 8)
  })

  it('键盘压缩可视区（viewport.top 抬高）→ 上方判定按可视区起点，翻转后仍不出可视区', () => {
    const keyboardTop = 300
    const p = clampFloatBarPosition(
      { x: 400, y: 350 },
      { width: 200, height: 100 },
      { width: VW, height: VH, top: keyboardTop },
    )
    // 锚点 y=350 距可视区顶 300 只有 50 < H=100 → 翻转下方
    expect(p.flipBelow).toBe(true)
    // 下方钳位不越过可视区底
    expect(p.top).toBeLessThanOrEqual(keyboardTop + VH - 100 - 8)
  })

  it('性质断言：任意怪输入下 placement 恒在可视视口内（含 margin）', () => {
    const cases: Array<{ x: number; y: number; w: number; h: number; vw: number; vh: number; top?: number }> = [
      { x: 0, y: 0, w: 400, h: 200, vw: VW, vh: VH },
      { x: 1200, y: 900, w: 300, h: 90, vw: VW, vh: VH },
      { x: 300, y: 40, w: 200, h: 260, vw: VW, vh: VH, top: 200 },
      { x: 50, y: 50, w: 100, h: 400, vw: 390, vh: 500, top: 80 },
    ]
    for (const c of cases) {
      const p = clampFloatBarPosition({ x: c.x, y: c.y }, { width: c.w, height: c.h }, { width: c.vw, height: c.vh, ...(c.top !== undefined ? { top: c.top } : {}) })
      const vpTop = c.top ?? 0
      expect(p.left).toBeGreaterThanOrEqual(Math.min(8, c.vw / 2))
      expect(p.left).toBeLessThanOrEqual(c.vw - 8)
      expect(p.top).toBeGreaterThanOrEqual(vpTop)
      expect(p.top).toBeLessThanOrEqual(vpTop + c.vh)
    }
  })
})
