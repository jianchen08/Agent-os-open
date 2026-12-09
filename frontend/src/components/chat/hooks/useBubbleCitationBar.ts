/**
 * 气泡与文件容器共用的选区引用浮层机制。
 *
 * 消费方式：容器挂 onMouseUp 触发快照提取；bar 非空时渲染 CitationFloatBar
 * （positioning='fixed'，视口坐标）。
 *
 * 快照语义：文本与坐标在浮层弹出时定格，动作消费定格快照，后续选区塌陷不影响。
 * 动作完成后由消费方调用 closeBar + removeAllRanges。
 *
 * 关闭守卫（打开期间）：点击浮条外（含 portal 判定）或浮条外容器滚动时关闭；
 * 浮条内部（含评语 textarea 滚动）及输入框区域豁免。Esc 关闭由 CitationFloatBar 自担。
 * 唯一浮层：同容器内由单份 bar state 保证；跨容器由新选区的 pointerdown 先关闭旧浮层。
 *
 * 共享出口：extractSelectionSnapshot 与 useCitationBarCloseGuards 供消息流气泡
 * （useBubbleCitationBar）与工作区文件容器（workspace/FileCitationContainer）共用。
 */

import { useCallback, useEffect, useState } from 'react'
import { closestInputBoxFromEvent } from '@/utils/inputBoxTarget'
import { useSelectionChangeTrigger } from './useSelectionChangeTrigger'
import type { RefObject } from 'react'

/** 浮层快照：选区文本定格 + 视口坐标（fixed 定位） */
export interface CitationBarSnapshot {
  selectedText: string
  x: number
  y: number
}

/** 浮条顶部钳位（px）：贴视口顶时防浮层（translate -100% 后）整体越出视口 */
export const FLOAT_BAR_MIN_TOP = 56

/** 判断事件目标是否落在 CitationFloatBar 内部（含文本节点向上回溯） */
function isInsideCitationFloatBar(target: EventTarget | null): boolean {
  const el =
    target instanceof Element ? target : target instanceof Node ? target.parentElement : null
  return Boolean(el?.closest('[data-testid="citation-float-bar"]'))
}

/**
 * 从 window selection 提取容器内选区的定格快照（视口坐标）。
 * 无选区 / 选区塌陷 / rangeCount=0 / 纯空白 / 端点越出容器（跨容器选择防多浮条）→ null。
 * 纯提取无副作用——消息流气泡与文件容器共用同一判定与坐标公式。
 */
export function extractSelectionSnapshot(
  container: HTMLElement,
): CitationBarSnapshot | null {
  const selection = window.getSelection()
  if (!selection || selection.isCollapsed || selection.rangeCount === 0) return null
  const selectedText = selection.toString().trim()
  if (!selectedText) return null
  const range = selection.getRangeAt(0)
  // 只认本容器内的选区（range 起止端点都在容器内）——跨容器选择不弹浮层，
  // 防多浮条并存。用 range 端点而非 anchorNode（选区跨节点时语义等价且
  // 与测试桩的 fakeSelection 字段一致）
  if (!container.contains(range.startContainer) || !container.contains(range.endContainer)) {
    return null
  }
  const rect = range.getBoundingClientRect()
  return {
    selectedText,
    x: rect.left + rect.width / 2,
    y: Math.max(rect.top - 8, FLOAT_BAR_MIN_TOP),
  }
}

/**
 * 浮条打开期间的关闭守卫（点击别处 / 外部滚动）：仅在打开状态挂 document 级
 * capture 监听，关闭即卸载（依赖布尔开关避免 bar 内容更新时反复拆装监听）。
 * 浮条自身（含 fixed portal 与评语 textarea 滚动）及输入框区域豁免。
 */
export function useCitationBarCloseGuards<T extends object>(
  bar: T | null,
  closeBar: () => void,
): void {
  const isOpen = bar !== null
  useEffect(() => {
    if (!isOpen) return
    const onPointerDown = (e: PointerEvent) => {
      if (isInsideCitationFloatBar(e.target)) return
      // 输入框区域豁免：浮条活跃期点击输入框不关浮条，点「引用」照常入列
      if (closestInputBoxFromEvent(e)) return
      closeBar()
    }
    const onScroll = (e: Event) => {
      if (isInsideCitationFloatBar(e.target)) return
      closeBar()
    }
    document.addEventListener('pointerdown', onPointerDown, true)
    document.addEventListener('scroll', onScroll, true)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown, true)
      document.removeEventListener('scroll', onScroll, true)
    }
  }, [isOpen, closeBar])
}

export function useBubbleCitationBar(
  containerRef: RefObject<HTMLElement | null>,
  enabled: boolean,
) {
  const [bar, setBar] = useState<CitationBarSnapshot | null>(null)

  const handleBubbleMouseUp = useCallback(() => {
    if (!enabled) return
    const container = containerRef.current
    if (!container) return
    setBar(extractSelectionSnapshot(container))
  }, [containerRef, enabled])

  const closeBar = useCallback(() => setBar(null), [])

  useCitationBarCloseGuards(bar, closeBar)

  // 现象3：移动端触摸选区无 mouseup——coarse 指针下 selectionchange 稳定后同路弹条
  useSelectionChangeTrigger(enabled, () => {
    const container = containerRef.current
    if (!container) return
    setBar(extractSelectionSnapshot(container))
  })

  return { bar, closeBar, handleBubbleMouseUp }
}
