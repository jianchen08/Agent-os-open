/**
 * TitleBar — Electron 主窗口窗口控制簇与顶带壳层
 *
 * 原生标题栏已在 electron/main.ts 隐藏（Windows/macOS titleBarStyle hidden、
 * Linux frameless），本组件接管窗口控制与无顶带路由的壳层拖拽条：
 * - 仅 Electron 主窗口渲染（Web / 子浮窗由 isDesktopMainWindow 判定）；
 * - 存在布局顶带槽位（#chat-top-band-cluster 且已接入文档）时，控制簇经 portal
 *   渲入顶带右侧，窗口拖拽由布局顶带承载；
 * - 无布局顶带路由（登录模态等）或顶带卸载后，自动回落为全宽 40px 拖拽条
 *   （应用名 + 右侧 app-no-drag 控制簇），与有顶带主界面及加载态页顶带保持同构；
 * - 挂载时给 <html> 加 has-custom-titlebar 类（index.css 据此定义
 *   --app-titlebar-height 供 toast 等让位），卸载时移除；
 * - 拖拽区双击最大化/还原、Win+方向键贴边由系统处理，最大化状态经
 *   windowControls.onMaximizedChange 同步按钮图标。
 */

import { Copy, Minus, Square, X } from 'lucide-react'
import { useLayoutEffect, useState } from 'react'
import { createPortal } from 'react-dom'
import { cn } from '@/lib/utils'
import {
  BAND_BUTTON_ICON_CLASS,
  BAND_BUTTON_IDLE_CLASS,
  BAND_GAP_CLASS,
  BAND_ICON_BUTTON_CLASS,
} from './bandButton'
import { isDesktopMainWindow } from './desktopMainWindow'
import type { ReactNode } from 'react'

/** 顶带窗口控制按钮：统一款式（同高度/同尺寸/同圆角/同悬停），
    个性化一律走主题令牌（rounded-md=var(--radius-md)、bg-accent 等主题变量），
    组件内不写按钮级差异样式 */
const CONTROL_BUTTON_CLASS = `${BAND_ICON_BUTTON_CLASS} ${BAND_BUTTON_IDLE_CLASS}`

export function TitleBar(): ReactNode {
  const [isMaximized, setIsMaximized] = useState(false)
  /** 顶带控制簇槽位：已接入文档时 portal 进顶带；缺失或卸载后回落为全宽 40px 拖拽条 */
  const [clusterSlot, setClusterSlot] = useState<HTMLElement | null>(null)
  const visible = isDesktopMainWindow()
  const controls = window.electronAPI?.windowControls

  // useLayoutEffect：首帧绘制前挂占位类，避免页面先按满视口布局再下移的闪动
  useLayoutEffect(() => {
    if (!controls) return
    document.documentElement.classList.add('has-custom-titlebar')
    let mounted = true
    controls
      .isMaximized()
      .then((maximized) => {
        if (mounted) setIsMaximized(maximized)
      })
      .catch((err: unknown) => {
        // 最大化状态仅影响图标，下一次最大化/还原事件会同步纠偏
        console.error('[TitleBar] 查询最大化状态失败:', err)
      })
    const unsubscribe = controls.onMaximizedChange(setIsMaximized)
    // 监听顶带挂载/卸载事件：登录→主界面迁入槽位，主界面卸载→置空回落全宽壳条
    const syncSlot = (event?: Event) => {
      if (
        event instanceof CustomEvent &&
        (event.detail as { mounted?: boolean } | null)?.mounted === false
      ) {
        setClusterSlot(null)
        return
      }
      const next = document.getElementById('chat-top-band-cluster')
      setClusterSlot(next?.isConnected ? next : null)
    }
    syncSlot()
    window.addEventListener('chat-top-band-mounted', syncSlot)
    return () => {
      mounted = false
      unsubscribe()
      window.removeEventListener('chat-top-band-mounted', syncSlot)
      document.documentElement.classList.remove('has-custom-titlebar')
    }
  }, [controls])

  if (!visible || !controls) return null

  const cluster = (
    <div className={cn('flex h-full select-none items-center', BAND_GAP_CLASS)}>
      <button
        type="button"
        aria-label="最小化"
        title="最小化"
        className={CONTROL_BUTTON_CLASS}
        onClick={() => void controls.minimize()}
      >
        <Minus className={BAND_BUTTON_ICON_CLASS} />
      </button>
      <button
        type="button"
        aria-label={isMaximized ? '还原' : '最大化'}
        title={isMaximized ? '还原' : '最大化'}
        className={CONTROL_BUTTON_CLASS}
        onClick={() => void controls.toggleMaximize()}
      >
        {isMaximized ? (
          <Copy className={BAND_BUTTON_ICON_CLASS} />
        ) : (
          <Square className={BAND_BUTTON_ICON_CLASS} />
        )}
      </button>
      <button
        type="button"
        aria-label="关闭"
        title="关闭"
        className={CONTROL_BUTTON_CLASS}
        onClick={() => void controls.close()}
      >
        <X className={BAND_BUTTON_ICON_CLASS} />
      </button>
    </div>
  )
  const activeSlot = clusterSlot?.isConnected ? clusterSlot : null
  return activeSlot ? (
    createPortal(
      <div data-testid="custom-titlebar">{cluster}</div>,
      activeSlot,
    )
  ) : (
    // 无顶带路由（登录模态等）渲染全宽 40px 拖拽条 + 应用名 + 右侧 no-drag 控制簇
    <div
      className="text-foreground app-drag-region fixed top-0 left-0 right-0 z-[2147483647] flex h-10 select-none items-center justify-between"
      data-testid="custom-titlebar"
    >
      <span className="text-muted-foreground px-3 text-xs select-none">灵汐助手</span>
      <div className="app-no-drag flex h-full items-center pr-2">{cluster}</div>
    </div>
  )
}
