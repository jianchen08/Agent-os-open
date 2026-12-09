// @feature FP-0.2.评审引用交互 现象3：移动端触摸选区触发 | @ci: frontend-test
/**
 * 移动端选区触发 hook（现象3）契约测试。
 *
 * 桌面靠容器 mouseup 检测选区；移动端触摸长按/拖拽选区无 mouseup——
 * coarse 指针下以 document selectionchange 防抖（SETTLE_MS）作为触发源：
 *  - 选区稳定且非空 → 触发回调（容器侧复用既有快照提取弹浮条）；
 *  - 塌陷选区（点击别处/收起）→ 不触发（关浮条仍走既有 pointerdown 守卫）；
 *  - fine 指针（桌面）→ hook 不启用（mouseup 链路零变化）；
 *  - enabled=false → 不启用。
 *
 * 防拟合：多组输入（coarse/fine × enabled × 塌陷/非塌陷 × 防抖重置）。
 */

import { renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useSelectionChangeTrigger } from '../useSelectionChangeTrigger'

/** matchMedia 桩：pointerType 控制 (pointer: coarse) 结果 */
function stubPointer(kind: 'coarse' | 'fine'): void {
  vi.spyOn(window, 'matchMedia').mockImplementation((query: string) => ({
    matches: query.includes('coarse') ? kind === 'coarse' : false,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }) as MediaQueryList)
}

/** window.getSelection 桩：控制防抖到点时的选区形态 */
function stubSelection(collapsed: boolean, text = '被选文本'): void {
  vi.spyOn(window, 'getSelection').mockReturnValue({
    isCollapsed: collapsed,
    toString: () => (collapsed ? '' : text),
    rangeCount: collapsed ? 0 : 1,
    getRangeAt: () => {
      throw new Error('collapsed')
    },
    removeAllRanges: () => {},
  } as unknown as Selection)
}

const SETTLE_MS = 250

describe('useSelectionChangeTrigger（现象3：移动端触摸选区触发）', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('coarse 指针 + 非空选区稳定 → 触发回调一次', () => {
    stubPointer('coarse')
    stubSelection(false)
    const onSettled = vi.fn()
    renderHook(() => useSelectionChangeTrigger(true, onSettled))

    document.dispatchEvent(new Event('selectionchange'))
    vi.advanceTimersByTime(SETTLE_MS + 50)

    expect(onSettled).toHaveBeenCalledTimes(1)
  })

  it('连续 selectionchange → 防抖只触发一次（重置计时）', () => {
    stubPointer('coarse')
    stubSelection(false)
    const onSettled = vi.fn()
    renderHook(() => useSelectionChangeTrigger(true, onSettled))

    document.dispatchEvent(new Event('selectionchange'))
    vi.advanceTimersByTime(SETTLE_MS - 50)
    document.dispatchEvent(new Event('selectionchange'))
    vi.advanceTimersByTime(SETTLE_MS - 50)
    document.dispatchEvent(new Event('selectionchange'))
    vi.advanceTimersByTime(SETTLE_MS + 50)

    expect(onSettled).toHaveBeenCalledTimes(1)
  })

  it('塌陷选区（点击别处）→ 不触发（不重复弹/不误弹）', () => {
    stubPointer('coarse')
    stubSelection(true)
    const onSettled = vi.fn()
    renderHook(() => useSelectionChangeTrigger(true, onSettled))

    document.dispatchEvent(new Event('selectionchange'))
    vi.advanceTimersByTime(SETTLE_MS + 50)

    expect(onSettled).not.toHaveBeenCalled()
  })

  it('fine 指针（桌面）→ hook 不启用（mouseup 链路零变化）', () => {
    stubPointer('fine')
    stubSelection(false)
    const onSettled = vi.fn()
    renderHook(() => useSelectionChangeTrigger(true, onSettled))

    document.dispatchEvent(new Event('selectionchange'))
    vi.advanceTimersByTime(SETTLE_MS + 50)

    expect(onSettled).not.toHaveBeenCalled()
  })

  it('enabled=false → 不启用', () => {
    stubPointer('coarse')
    stubSelection(false)
    const onSettled = vi.fn()
    renderHook(() => useSelectionChangeTrigger(false, onSettled))

    document.dispatchEvent(new Event('selectionchange'))
    vi.advanceTimersByTime(SETTLE_MS + 50)

    expect(onSettled).not.toHaveBeenCalled()
  })

  it('卸载后到达的稳定点 → 不触发（监听随卸载移除）', () => {
    stubPointer('coarse')
    stubSelection(false)
    const onSettled = vi.fn()
    const { unmount } = renderHook(() => useSelectionChangeTrigger(true, onSettled))
    unmount()

    document.dispatchEvent(new Event('selectionchange'))
    vi.advanceTimersByTime(SETTLE_MS + 50)

    expect(onSettled).not.toHaveBeenCalled()
  })
})
