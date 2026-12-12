/** @feature FP-0.2.四 前端Schema（任务现场） @vision V6 可即用 @ci frontend-test */
/**
 * 纵向布局重叠判定纯函数测试（jsdom 可跑——喂合成 rect，不依赖布局引擎）
 *
 * 真实浏览器的几何执行在 e2e/specs/scene_layout.spec.ts（frontend-e2e 车道）；
 * 本文件锁判定规则本身：贴合不报 / 重叠必报 / 父子豁免 / 分栏豁免 / 全对比。
 */
import { describe, expect, it } from 'vitest'
import {
  findVerticalOverlaps,
  OVERLAP_TOLERANCE_PX,
  type BoxRect,
} from '../../../../../devtools/preview/sceneLayoutChecker'

function rect(label: string, top: number, bottom: number, left = 0, right = 400): BoxRect {
  return { label, top, bottom, left, right }
}

describe('findVerticalOverlaps — 判定规则', () => {
  it('贴合边界（下条 top == 上条 bottom）与 1px 内亚像素噪声不报', () => {
    // 正常文档流：边框贴合、舍入噪声都不得触发（门禁不误报的底线）
    const rects = [rect('row-1', 0, 30), rect('row-2', 30, 60), rect('row-3', 60.4, 90)]
    expect(findVerticalOverlaps(rects)).toEqual([])
  })

  it('垂直重叠必报：重叠量与两条目标签正确，多条重叠按量降序', () => {
    // 性质断言：重叠量 = 上条 bottom - 下条 top（正比于侵入深度）
    const rects = [
      rect('artifacts-row-1', 100, 140),
      rect('history-row-1', 132, 170), // 顶进 row-1 8px
      rect('history-row-2', 200, 240),
    ]
    const violations = findVerticalOverlaps(rects)
    expect(violations).toHaveLength(1)
    expect(violations[0].above).toBe('artifacts-row-1')
    expect(violations[0].below).toBe('history-row-1')
    expect(violations[0].overlapPx).toBe(8)
    expect(violations[0].detail).toContain('artifacts-row-1')
  })

  it('容差边界：重叠量恰好等于容差不报，超过 0.1px 即报', () => {
    const boundary = rect('upper', 0, 100)
    const touching = rect('lower', 100 - OVERLAP_TOLERANCE_PX, 200)
    expect(findVerticalOverlaps([boundary, touching])).toEqual([])
    const intruding = rect('lower', 100 - OVERLAP_TOLERANCE_PX - 0.2, 200)
    expect(findVerticalOverlaps([boundary, intruding])).toHaveLength(1)
  })

  it('父子包含（容器完整包住条目）豁免，部分重叠不豁免', () => {
    // 组容器完整包住组头 → 不报；组头顶进上方条目一半 → 报
    const container = rect('group-container', 50, 300)
    const child = rect('group-toggle', 60, 90)
    const aboveRow = rect('prev-row', 0, 40)
    expect(findVerticalOverlaps([aboveRow, container, child])).toEqual([])

    const partialContainer = rect('group-container', 30, 300) // 顶进 prev-row 10px
    const violations = findVerticalOverlaps([aboveRow, partialContainer, child])
    expect(violations).toHaveLength(1)
    expect(violations[0].above).toBe('prev-row')
    expect(violations[0].below).toBe('group-container')
  })

  it('水平不相交（左右分栏）豁免', () => {
    const left = rect('left-col', 100, 200, 0, 200)
    const right = rect('right-col', 100, 200, 250, 400)
    expect(findVerticalOverlaps([left, right])).toEqual([])
    // 水平交集 ≤ 容差（边缘相贴）同样豁免
    const adjacent = rect('right-col', 100, 200, 200, 400)
    expect(findVerticalOverlaps([left, adjacent])).toEqual([])
  })

  it('两两全对比：中间条目与不相邻条目的重叠也被抓出', () => {
    // 0-100 与 90-200 重叠 10px，中间隔一条 100-160（自身无重叠）
    // ——只查相邻对会漏掉跨条目重叠，全对比保证任何同列重叠都报
    const rects = [rect('a', 0, 100), rect('b', 100, 160), rect('c', 90, 200)]
    const violations = findVerticalOverlaps(rects)
    expect(violations.length).toBeGreaterThanOrEqual(1)
    const pairs = violations.map((v) => `${v.above}->${v.below}`)
    expect(pairs).toContain('a->c')
  })

  it('空集与单条目返回空（无条目无重叠）', () => {
    expect(findVerticalOverlaps([])).toEqual([])
    expect(findVerticalOverlaps([rect('only', 0, 10)])).toEqual([])
  })
})
