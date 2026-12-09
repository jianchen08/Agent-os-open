/**
 * 移动端触摸选区触发（现象3，2026-12-04）。
 *
 * 桌面靠容器 mouseup 检测选区；移动端触摸长按/拖拽选区没有 mouseup——
 * coarse 指针（(pointer: coarse) 命中）下以 document selectionchange 防抖
 * （SETTLE_MS 内连续变化只结算一次）作为选区稳定的触发源：
 *  - 选区稳定且非空 → 触发 onSettled（消费方复用既有快照提取弹浮条）；
 *  - 塌陷选区 → 不触发（关浮条仍走既有 pointerdown 守卫）；
 *  - 焦点在可编辑元素（输入框/评语框打字）→ 不触发（防打字引发的选区塌陷误关浮条）；
 *  - fine 指针（桌面）→ hook 不启用，mouseup 链路零变化。
 */

import { useEffect, useRef } from 'react'

/** 选区变化防抖窗（ms）：触摸拖拽选区过程中 selectionchange 高频触发，静止后结算 */
export const SELECTION_SETTLE_MS = 250

/** 移动端选区稳定触发：coarse 指针下监听 selectionchange，稳定后回调一次 */
export function useSelectionChangeTrigger(enabled: boolean, onSettled: () => void): void {
  const onSettledRef = useRef(onSettled)
  useEffect(() => {
    onSettledRef.current = onSettled
  })

  useEffect(() => {
    if (!enabled) return
    const coarse =
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(pointer: coarse)').matches
    if (!coarse) return

    let timer: ReturnType<typeof setTimeout> | undefined
    const handleSelectionChange = () => {
      if (timer !== undefined) clearTimeout(timer)
      timer = setTimeout(() => {
        timer = undefined
        const selection = window.getSelection()
        if (!selection || selection.isCollapsed || !selection.toString().trim()) return
        // 焦点在可编辑元素（评语框/输入框打字中的选区塌陷）→ 不触发
        const active = document.activeElement
        if (
          active instanceof HTMLTextAreaElement ||
          active instanceof HTMLInputElement ||
          (active instanceof HTMLElement && active.isContentEditable)
        ) {
          return
        }
        onSettledRef.current()
      }, SELECTION_SETTLE_MS)
    }
    document.addEventListener('selectionchange', handleSelectionChange)
    return () => {
      if (timer !== undefined) clearTimeout(timer)
      document.removeEventListener('selectionchange', handleSelectionChange)
    }
  }, [enabled])
}
