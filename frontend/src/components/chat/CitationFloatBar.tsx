/**
 * 引用/评审浮动条（选中文字浮层，2026-11-05 R4 件③共通组件）。
 *
 * 自 CodeEditor.FloatingQuoteButton 上移（工作区制品与消息流共用同一形态，
 * 用户裁定：消息流引用/评审入口=工作区制品同款选中浮层，非常驻按钮+输入框）：
 *  - 视觉契约：注入式 CSS 变量（--floating-quote-*）+ floatingQuoteIn keyframes
 *    原样迁入（一次性注入 document.head，模块级单例）；
 *  - 「引用」→ onQuote；「评审」→ onReview(评语)，评语可选（空 = 等价纯引用）。
 *    内容组装真源在消费方（utils/citationCompose / CodeEditor.buildQuotedFragment），
 *    本组件不关心内容契约；
 *  - 评语输入框 auto-grow（R4 件① hook，封顶 max-h-24=96px）；
 *  - Esc 关闭；可编辑元素（评语输入框）内的 Escape 不关——输入法候选激活/
 *    取消的 Escape 不是关闭语义（件②同口径，utils/editableTarget 共通判定）；
 *  - 浮条上 pointerDown preventDefault 防点击时文档选区塌陷（评语 textarea
 *    除外，走原生聚焦：取消 pointerdown 会抑制其后的 mousedown/mouseup，聚焦
 *    与光标定位都无路可走）；文档级 selection 是单例，焦点进 textarea 高亮必然
 *    塌陷——引用/评审动作消费浮条弹出时定格的选区快照，不依赖高亮存活；
 *  - 输入框点击保护区（R7 Bug①）：浮条活跃期 mousedown 落输入框区域
 *    （utils/inputBoxTarget 三容器判定）→ preventDefault + 手动聚焦；浮条外
 *    其余区域关闭语义不变；
 *  - fixed 形态视口钳位（现象2/3）：实测浮条尺寸 → utils/floatBarClamp——水平
 *    不出视口（小屏居中兜底）、上方放不下翻转到锚点下方（data-flip-below）、
 *    键盘避让（visualViewport.offsetTop 入可视区上界）；auto-grow 高度增长/
 *    视口变化即重测；absolute 形态（CodeEditor 容器内坐标）不钳位零变化；
 *  - peek 模式（现象5）：传 peek 时渲染只读内容浮窗（完整引用+评语+来源，
 *    testid=citation-peek），复用同一套定位/钳位/portal/视觉基因，无动作按钮——
 *    气泡引用卡片 hover/点按复看与选区浮条同一套浮窗；
 *  - positioning：默认 'absolute'（CodeEditor 容器内坐标）；'fixed'（消息流，
 *    视口坐标 + portal 到 body——气泡 overflow-hidden 不裁剪 portal 内容）。
 */

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Quote, X } from '@/assets/icons'
import { useAutoGrowTextarea } from '@/hooks/useAutoGrowTextarea'
import { isEditableEventTarget } from '@/utils/editableTarget'
import { clampFloatBarPosition } from '@/utils/floatBarClamp'
import { closestInputBoxFromEvent } from '@/utils/inputBoxTarget'

/** floatingQuoteIn keyframes（一次性注入，模块级单例防重复 <style>） */
let _floatBarStyleInjected = false
function injectCitationFloatBarStyles(): void {
  if (_floatBarStyleInjected || typeof document === 'undefined') return
  _floatBarStyleInjected = true
  const style = document.createElement('style')
  style.textContent = `@keyframes floatingQuoteIn{from{opacity:0;transform:translate(-50%,-100%) scale(0.95)}to{opacity:1;transform:translate(-50%,-100%) scale(1)}}`
  document.head.appendChild(style)
}

export interface CitationFloatBarProps {
  /** 定位坐标（absolute=容器内坐标 / fixed=视口坐标） */
  position: { x: number; y: number }
  /** 定位形态：'absolute'（默认，CodeEditor 容器内）| 'fixed'（消息流视口 portal） */
  positioning?: 'absolute' | 'fixed'
  /** 「引用」动作（内容组装与落点由消费方承担；peek 模式不渲染动作区） */
  onQuote?: () => void
  /** 「评审」动作：参数=评语原文（空串=等价纯引用；peek 模式不渲染动作区） */
  onReview?: (comment: string) => void
  /** 关闭（Esc / × 按钮 / 消费方的选区消失与滚动守卫） */
  onClose: () => void
  /** peek 模式（现象5）：只读内容浮窗（完整引用+评语+来源），无动作按钮 */
  peek?: { sourceLabel: string; excerpt: string; comment?: string }
}

/** fixed 形态钳位结果（clampFloatBarPosition 产物） */
interface ClampedPlacement {
  left: number
  top: number
  flipBelow: boolean
}

/** visualViewport 最小面（jsdom/旧环境缺 API 时按缺省处理） */
interface VisualViewportLike {
  offsetTop?: number
  addEventListener?: (type: string, listener: () => void) => void
  removeEventListener?: (type: string, listener: () => void) => void
}

function getVisualViewport(): VisualViewportLike | undefined {
  return (window as { visualViewport?: VisualViewportLike }).visualViewport
}

export function CitationFloatBar({
  position,
  positioning = 'absolute',
  onQuote,
  onReview,
  onClose,
  peek,
}: CitationFloatBarProps) {
  /** 评审意见（可选；空 = 「评审」等价纯引用块） */
  const [comment, setComment] = useState('')
  /** 评语 auto-grow（件① hook）：封顶 96px = max-h-24 */
  const commentRef = useAutoGrowTextarea<HTMLTextAreaElement>(comment, { maxHeight: 96 })

  const barRef = useRef<HTMLDivElement | null>(null)
  /** fixed 形态视口钳位结果（absolute 形态恒 null，不钳位） */
  const [clamped, setClamped] = useState<ClampedPlacement | null>(null)
  // 锚点解构原始值：依赖数组用原始量（对象身份每次渲染变化，原始量不变不重测）
  const { x: anchorX, y: anchorY } = position

  /** 视口钳位测量（现象2/3）：实测浮条尺寸 → clampFloatBarPosition；
   *  键盘避让 = visualViewport.offsetTop 作为可视区上界 */
  const measureClamp = useCallback(() => {
    if (positioning !== 'fixed') return
    const el = barRef.current
    if (!el) return
    const rect = el.getBoundingClientRect()
    const vpTop = getVisualViewport()?.offsetTop
    setClamped(
      clampFloatBarPosition(
        { x: anchorX, y: anchorY },
        { width: rect.width, height: rect.height },
        {
          width: window.innerWidth,
          height: window.innerHeight,
          ...(vpTop ? { top: vpTop } : {}),
        },
      ),
    )
  }, [positioning, anchorX, anchorY])

  // 挂载 / 锚点坐标变化 / 评语输入（auto-grow 高度变化）→ 重测钳位（自适应）
  useLayoutEffect(() => {
    measureClamp()
  }, [measureClamp, comment])

  // fixed 形态：浮条尺寸变化（ResizeObserver）与键盘/视口变化 → 重测钳位
  useEffect(() => {
    if (positioning !== 'fixed') return
    const el = barRef.current
    if (!el) return
    const ro = new ResizeObserver(() => measureClamp())
    ro.observe(el)
    const vv = getVisualViewport()
    const onViewportChange = () => measureClamp()
    vv?.addEventListener?.('resize', onViewportChange)
    vv?.addEventListener?.('scroll', onViewportChange)
    window.addEventListener('resize', onViewportChange)
    return () => {
      ro.disconnect()
      vv?.removeEventListener?.('resize', onViewportChange)
      vv?.removeEventListener?.('scroll', onViewportChange)
      window.removeEventListener('resize', onViewportChange)
    }
  }, [positioning, measureClamp])

  useEffect(() => {
    injectCitationFloatBarStyles()
  }, [])

  /** Esc 关闭；评语输入框内的 Escape 不关（输入法候选取消不是关闭语义） */
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !isEditableEventTarget(e)) onClose()
    }
    document.addEventListener('keydown', handler)
    return () => document.removeEventListener('keydown', handler)
  }, [onClose])

  /**
   * 浮条上按下 preventDefault 防选区塌陷；评语 textarea 放行——取消 pointerdown
   * 会抑制其后的 mousedown/mouseup 派发：原生聚焦被挡、mousedown 保护区也收不到
   * 事件，输入框坏死。高亮塌陷由选区快照兜底（见头注）。
   */
  const handlePointerDown = (e: React.PointerEvent) => {
    if (isEditableEventTarget(e.nativeEvent)) return
    e.preventDefault()
  }

  /**
   * 输入框点击保护区（R7 Bug① 统一语义，浮条活跃期挂载=卸载即移除）：document
   * 级 mousedown capture——事件落输入框区域（主输入框容器/全屏浮窗容器，
   * utils/inputBoxTarget 判定）时 preventDefault（挡原生「清文档选区+聚焦」），
   * 随后手动聚焦被点中的可编辑件（输入框可打字）。浮条自身内部不在本保护区：
   * 评语 textarea 的 pointerdown 已放行，mousedown 原生接管（聚焦 + 光标点击
   * 定位）；浮条其余件（按钮等）的 pointerdown 被取消，真实浏览器里 mousedown
   * 不会派发。
   * 文档级 selection 是单例：焦点进任何 textarea，气泡高亮即塌陷（手动 focus()
   * 亦然）——引用/评审动作消费的是浮条弹出时定格的选区快照，不依赖高亮存活。
   * 权衡（登记台账 R7）：保护区活跃期间点击输入框不做光标点击定位（光标落
   * 末尾），浮条关闭后恢复正常；容器内交互件（按钮等）只挡默认聚焦不重定向
   * 焦点，click 语义不变。
   */
  useEffect(() => {
    const onMouseDown = (e: MouseEvent) => {
      const box = closestInputBoxFromEvent(e)
      if (!box) return
      e.preventDefault()
      const target = e.target instanceof Element ? e.target : null
      const editable = target?.closest('textarea, input')
      if (editable) {
        ;(editable as HTMLElement).focus()
        return
      }
      const interactive = target?.closest('button, a, select, label')
      if (!interactive) box.querySelector('textarea')?.focus()
    }
    document.addEventListener('mousedown', onMouseDown, true)
    return () => document.removeEventListener('mousedown', onMouseDown, true)
  }, [])

  const placement = positioning === 'fixed' ? clamped : null
  const flipBelow = placement?.flipBelow ?? false

  const peekPanel = (
    <div
      data-testid="citation-peek"
      className="border-[var(--floating-quote-border)] bg-[var(--floating-quote-bg)] text-[var(--floating-quote-text)] max-h-48 max-w-[min(360px,calc(100vw-16px))] overflow-y-auto rounded-lg border px-3 py-2 text-xs shadow-[var(--floating-quote-shadow,0_4px_12px_rgba(0,0,0,0.3))]"
    >
      <div className="text-[var(--floating-quote-text)]/60 mb-1 truncate text-[10px]">
        【{peek?.sourceLabel}】
      </div>
      <div className="whitespace-pre-wrap break-words">{peek?.excerpt}</div>
      {peek?.comment ? (
        <div className="border-[var(--floating-quote-border)] text-[var(--floating-quote-text)]/70 mt-1.5 border-t pt-1.5">
          {peek.comment}
        </div>
      ) : null}
    </div>
  )

  const actionBar = (
    <div className="border-[var(--floating-quote-border)] bg-[var(--floating-quote-bg)] flex items-center gap-1 rounded-lg border px-1.5 py-1 shadow-[var(--floating-quote-shadow,0_4px_12px_rgba(0,0,0,0.3))]">
      <button
        onClick={onQuote}
        className="text-[var(--floating-quote-text)] hover:bg-[var(--floating-quote-hover-bg)] flex items-center gap-1.5 whitespace-nowrap rounded-md px-2.5 py-1 text-xs font-medium transition-colors"
        title="引用到对话 (Enter)"
      >
        <Quote className="h-icon-sm w-icon-sm" />
        <span>引用</span>
      </button>
      <textarea
        ref={commentRef}
        value={comment}
        onChange={(e) => setComment(e.target.value)}
        placeholder="评审意见(可选)"
        rows={1}
        className="text-[var(--floating-quote-text)] placeholder:text-[var(--floating-quote-text)]/50 border-[var(--floating-quote-border)] min-h-6 w-28 max-h-24 resize-none rounded border bg-transparent px-1.5 py-0.5 text-xs focus:outline-none"
        data-testid="floating-quote-comment"
      />
      <button
        onClick={() => onReview?.(comment)}
        className="text-[var(--floating-quote-text)] hover:bg-[var(--floating-quote-hover-bg)] whitespace-nowrap rounded-md px-2 py-1 text-xs font-medium transition-colors"
        title="引用+评审说明合成一个条目进输入框"
        data-testid="floating-quote-review"
      >
        评审
      </button>
      <button
        onClick={onClose}
        className="text-[var(--floating-quote-text)] hover:opacity-100 flex h-icon-md w-icon-md items-center justify-center rounded opacity-60 transition-opacity"
        title="关闭 (Esc)"
        aria-label="关闭"
      >
        <X className="h-icon-sm w-icon-sm" />
      </button>
    </div>
  )

  const bar = (
    <div
      ref={barRef}
      className={`pointer-events-auto z-50 ${positioning === 'fixed' ? 'fixed' : 'absolute'}`}
      /* eslint-disable-next-line no-restricted-syntax -- 动态定位值（选区坐标逐次变化），
         Tailwind 静态类无法承载；transform/animation 为浮层定位契约（自 CodeEditor 原样迁入） */
      style={{
        left: placement ? placement.left : position.x,
        top: placement ? placement.top : position.y,
        transform: flipBelow ? 'translate(-50%, 0)' : 'translate(-50%, -100%)',
        animation: 'floatingQuoteIn 150ms ease-out',
      }}
      onPointerDown={handlePointerDown}
      data-flip-below={flipBelow ? 'true' : undefined}
      data-testid="citation-float-bar"
    >
      {peek ? peekPanel : actionBar}
    </div>
  )

  if (positioning === 'fixed') {
    return createPortal(bar, document.body)
  }
  return bar
}
