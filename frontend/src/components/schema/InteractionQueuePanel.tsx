/**
 * InteractionQueuePanel — needs_human 队列浮窗（FP-INTERACT AC-6）
 *
 * 队列以可移动浮窗呈现，不是整页（E2 设计依据：判断时人要一边看产物一边看
 * 上下文，整页会遮住工作区，浮窗可拖动、可与控制区并排）。
 *
 * 顶栏沿用 `fullscreen-toolbar` testid（SchemaFullscreenHost 既有断言与审批
 * 列表入口零改动，承载容器从整页换为浮窗）；右侧只有「缩小」按钮——浮窗形态
 * 没有全屏语义，旧「退出全屏」文案与行为一并退役。
 *
 * 定位用内联 style（jsdom 可断言非整页形态：position=fixed 且 left/top 非 0，
 * 整页容器的 inset-0 在断言下无处遁形）。
 */

import React, { useCallback, useRef, useState } from 'react'
import { Minimize2 } from '@/assets/icons'

export interface InteractionQueuePanelProps {
  /** 顶栏标题（缺省「判断队列」） */
  title?: string
  /** 缩小浮窗（顶栏唯一按钮；队列条目保留，可再展开） */
  onMinimize: () => void
  children?: React.ReactNode
}

/** 浮窗缺省尺寸（视口自适应封顶，可拖动不改变大小） */
const PANEL_W = 760
const PANEL_H = 520

/**
 * 可移动浮窗容器：顶栏即拖动手柄（pointer capture），初始停靠视口右下——
 * 遮住的工作区最小，且与控制区并排可行。
 */
export function InteractionQueuePanel({ title, onMinimize, children }: InteractionQueuePanelProps) {
  const clampX = (x: number) =>
    Math.max(8, Math.min(x, Math.max(8, window.innerWidth - PANEL_W - 8)))
  const clampY = (y: number) =>
    Math.max(8, Math.min(y, Math.max(8, window.innerHeight - PANEL_H - 8)))

  const [pos, setPos] = useState(() => ({
    x: clampX(window.innerWidth - PANEL_W - 24),
    y: clampY(window.innerHeight - PANEL_H - 24),
  }))
  const dragRef = useRef<{ startX: number; startY: number; baseX: number; baseY: number } | null>(
    null,
  )

  const onPointerDown = useCallback(
    (e: React.PointerEvent) => {
      // 顶栏即拖动手柄，但按钮不参与拖动：pointer capture 会把后续 pointerup
      // 重定向到顶栏，按钮的 click 永不到达（浮窗按钮“点了没反应”的直接原因）。
      if ((e.target as HTMLElement).closest('button')) return
      dragRef.current = { startX: e.clientX, startY: e.clientY, baseX: pos.x, baseY: pos.y }
      ;(e.currentTarget as HTMLElement).setPointerCapture?.(e.pointerId)
    },
    [pos.x, pos.y],
  )

  const onPointerMove = useCallback((e: React.PointerEvent) => {
    const d = dragRef.current
    if (!d) return
    setPos({ x: clampX(d.baseX + e.clientX - d.startX), y: clampY(d.baseY + e.clientY - d.startY) })
  }, [])

  const onPointerUp = useCallback((e: React.PointerEvent) => {
    dragRef.current = null
    ;(e.currentTarget as HTMLElement).releasePointerCapture?.(e.pointerId)
  }, [])

  return (
    <div
      data-testid="queue-floating-panel"
      className="z-[95]"
      // eslint-disable-next-line no-restricted-syntax -- 拖拽定位坐标运行时计算，静态类无法表达
      style={{
        position: 'fixed',
        left: pos.x,
        top: pos.y,
        width: Math.min(window.innerWidth - 16, PANEL_W),
        height: Math.min(window.innerHeight - 16, PANEL_H),
      }}
    >
      <div className="bg-background text-foreground flex h-full flex-col overflow-hidden rounded-xl border shadow-2xl">
        {/* 顶栏：拖动手柄 + 唯一按钮（缩小；浮窗无全屏语义） */}
        <div
          data-testid="fullscreen-toolbar"
          className="border-border flex cursor-move touch-none select-none items-center justify-between border-b px-2 md:px-3"
          // eslint-disable-next-line no-restricted-syntax -- 主题 CSS 变量（标题栏高度/面板底色），随 FullscreenOverlay 同款契约
          style={{
            height: 'var(--layout-titlebar-height, 44px)',
            background: 'var(--ds-bg-panel, hsl(var(--card)))',
          }}
          onPointerDown={onPointerDown}
          onPointerMove={onPointerMove}
          onPointerUp={onPointerUp}
        >
          <span className="text-foreground truncate text-[13px] font-medium">
            {title ?? '判断队列'}
          </span>
          <button
            type="button"
            aria-label="缩小"
            title="缩小"
            className="text-muted-foreground hover:bg-muted hover:text-foreground flex h-7 w-7 items-center justify-center rounded-md transition-colors"
            onClick={onMinimize}
          >
            <Minimize2 className="h-icon-sm w-icon-sm" />
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-auto">{children}</div>
      </div>
    </div>
  )
}
