/**
 * 引用浮条评语输入框 复验夹具（dev-only；不进生产路径——默认 build 单入口不含本页）。
 *
 * 目的：为「选区浮条评语框可点击输入」提供真实浏览器验证载体。以下两条浏览器
 * 规则 jsdom 不模拟，只能在真实浏览器验证：
 * - pointerdown 被取消（preventDefault）→ 其后兼容鼠标事件 mousedown/mouseup
 *   不再派发（Pointer Events 兼容鼠标事件映射：PREVENT MOUSE EVENT 标志）；
 * - 文档级 selection 单例（Selection API）：焦点进 textarea 即迁入其内。
 *
 * 载体全走生产模块与生产接线，不重写业务逻辑：
 * - useBubbleCitationBar（生产选区浮层机制：mouseup 快照 + 关闭守卫）挂气泡
 *   容器 onMouseUp、浮条渲染为容器兄弟位——与 MessageItem 同构；
 * - CitationFloatBar 真实组件（pointerdown 拦截 + mousedown 保护区都在组件内）；
 * - 主输入框宿主容器按 testid 契约桩等形（chat-input-box，契约真源在 ChatInput）。
 */
import '@/index.css'
import { useRef } from 'react'
import { createRoot } from 'react-dom/client'
import { CitationFloatBar } from '@/components/chat/CitationFloatBar'
import { useBubbleCitationBar } from '@/components/chat/hooks/useBubbleCitationBar'

/** 动作记录：评语原文 + 动作发生时浮条持有的选区快照文本 */
interface ActionRecord {
  comment: string
  snapshotText: string
}

const quotes: ActionRecord[] = []
const reviews: ActionRecord[] = []

;(window as unknown as { __verify?: unknown }).__verify = { quotes, reviews }

function Harness() {
  const bubbleRef = useRef<HTMLDivElement | null>(null)
  const { bar, closeBar, handleBubbleMouseUp } = useBubbleCitationBar(bubbleRef, true)
  const snapshotText = bar?.selectedText ?? ''
  return (
    <>
      <div style={{ padding: 24, maxWidth: 640 }}>
        <div
          ref={bubbleRef}
          data-testid="bubble"
          onMouseUp={handleBubbleMouseUp}
          style={{ border: '1px solid #888', borderRadius: 8, padding: 12 }}
        >
          <p data-testid="bubble-text" style={{ fontSize: 18, lineHeight: 1.6 }}>
            引用浮条评语输入框复验原文，选中这一句会弹出浮条。
          </p>
        </div>
        <div data-testid="chat-input-box" style={{ marginTop: 240 }}>
          <textarea data-testid="chat-input-box-textarea" rows={3} style={{ width: 320 }} />
        </div>
      </div>
      {/* 浮条渲染为气泡容器兄弟位（同 MessageItem）：portal 内合成 mouseup 不冒泡回容器 */}
      {bar && (
        <CitationFloatBar
          positioning="fixed"
          position={{ x: bar.x, y: bar.y }}
          onQuote={() => {
            quotes.push({ comment: '', snapshotText })
            closeBar()
          }}
          onReview={(comment) => {
            reviews.push({ comment, snapshotText })
            closeBar()
          }}
          onClose={closeBar}
        />
      )}
    </>
  )
}

createRoot(document.getElementById('root')!).render(<Harness />)
