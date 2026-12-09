// @feature FP-0.2.评审引用交互 R4 件③：引用/评审浮层共通化 | @ci: frontend-test
/**
 * CitationFloatBar（选中文字浮层）行为测试（2026-11-05 R4 件③）。
 *
 * 共通组件契约（自 CodeEditor FloatingQuoteButton 上移，CodeEditor 与消息流
 * 共用）：
 *  - 「引用」→ onQuote；「评审」→ onReview(评语)，评语可选（空 = 等价纯引用）；
 *  - 评语输入框 auto-grow（R4 件① hook 接线）；
 *  - Esc 关闭，可编辑元素（评语输入框）内的 Escape 不关（输入法候选取消
 *    不是关闭语义，件②同口径）；
 *  - 浮条上 pointerDown preventDefault 防选区塌陷（评语 textarea 除外——
 *    点击输入框需要原生聚焦）；
 *  - positioning='fixed' → portal 到 body（消息流；气泡 overflow-hidden
 *    不裁剪）；默认 'absolute'（CodeEditor 容器内坐标）。
 */

import { fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { CitationFloatBar } from '../CitationFloatBar'

describe('CitationFloatBar 动作与评语', () => {
  it('「引用」→ onQuote 一次', () => {
    const onQuote = vi.fn()
    render(<CitationFloatBar position={{ x: 100, y: 80 }} onQuote={onQuote} onReview={vi.fn()} onClose={vi.fn()} />)

    fireEvent.click(screen.getByRole('button', { name: /引用/ }))

    expect(onQuote).toHaveBeenCalledTimes(1)
  })

  it('评语输入 + 「评审」→ onReview 收到评语原文', () => {
    const onReview = vi.fn()
    render(<CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={onReview} onClose={vi.fn()} />)

    fireEvent.change(screen.getByTestId('floating-quote-comment'), {
      target: { value: '这段推理跳步了' },
    })
    fireEvent.click(screen.getByTestId('floating-quote-review'))

    expect(onReview).toHaveBeenCalledTimes(1)
    expect(onReview).toHaveBeenCalledWith('这段推理跳步了')
  })

  it('评语为空 → onReview 收到空串（等价纯引用，由消费方组装）', () => {
    const onReview = vi.fn()
    render(<CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={onReview} onClose={vi.fn()} />)

    fireEvent.click(screen.getByTestId('floating-quote-review'))

    expect(onReview).toHaveBeenCalledWith('')
  })

  it('评语输入框 auto-grow 接线：输入后 style.height 重算封顶（max-h-24=96px）', () => {
    render(<CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />)
    const el = screen.getByTestId('floating-quote-comment') as HTMLTextAreaElement
    Object.defineProperty(el, 'scrollHeight', { configurable: true, get: () => 120 })

    fireEvent.change(el, { target: { value: '评语' } })

    expect(el.style.height).toBe('96px')
  })
})

describe('CitationFloatBar 关闭语义', () => {
  it('Esc（document 目标，非编辑区）→ onClose', () => {
    const onClose = vi.fn()
    render(<CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={onClose} />)

    fireEvent.keyDown(document, { key: 'Escape' })

    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('评语输入框内 Esc（可编辑目标）→ 不关（输入法候选取消不是关闭语义）', () => {
    const onClose = vi.fn()
    render(<CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={onClose} />)
    const comment = screen.getByTestId('floating-quote-comment')

    fireEvent.keyDown(comment, { key: 'Escape' })

    expect(onClose).not.toHaveBeenCalled()
  })

  it('× 按钮（aria-label=关闭）→ onClose', () => {
    const onClose = vi.fn()
    render(<CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={onClose} />)

    fireEvent.click(screen.getByLabelText('关闭'))

    expect(onClose).toHaveBeenCalledTimes(1)
  })
})

describe('CitationFloatBar 输入框点击保护区（R7 Bug①：浮条活跃期点输入框保选区保浮条）', () => {
  /** 输入框宿主容器（testid 契约真源在 ChatInput/FullscreenComposer，本套件桩等形） */
  function inputBoxStub(testid: string) {
    return (
      <div data-testid={testid}>
        <textarea data-testid={`${testid}-textarea`} />
      </div>
    )
  }

  it('mousedown 落主输入框容器（chat-input-box）→ preventDefault（挡默认清选区+原生聚焦）+ 手动聚焦 textarea', () => {
    render(
      <>
        {inputBoxStub('chat-input-box')}
        <CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />
      </>,
    )
    const textarea = screen.getByTestId('chat-input-box-textarea')

    const evt = new MouseEvent('mousedown', { bubbles: true, cancelable: true })
    textarea.dispatchEvent(evt)

    expect(evt.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(textarea)
  })

  it('mousedown 落全屏浮窗容器（fullscreen-composer / fullscreen-composer-input-box）→ 同保护区', () => {
    for (const testid of ['fullscreen-composer', 'fullscreen-composer-input-box']) {
      const { unmount } = render(
        <>
          {inputBoxStub(testid)}
          <CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />
        </>,
      )
      const textarea = screen.getByTestId(`${testid}-textarea`)

      const evt = new MouseEvent('mousedown', { bubbles: true, cancelable: true })
      textarea.dispatchEvent(evt)

      expect(evt.defaultPrevented).toBe(true)
      expect(document.activeElement).toBe(textarea)
      unmount()
    }
  })

  it('容器内非可编辑非交互区（容器本体）→ preventDefault + 焦点回退容器内 textarea（可打字）', () => {
    render(
      <>
        {inputBoxStub('chat-input-box')}
        <CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />
      </>,
    )
    const box = screen.getByTestId('chat-input-box')
    const textarea = screen.getByTestId('chat-input-box-textarea')

    const evt = new MouseEvent('mousedown', { bubbles: true, cancelable: true })
    box.dispatchEvent(evt)

    expect(evt.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(textarea)
  })

  it('容器内交互件（按钮）→ preventDefault 但不抢焦点（click 语义不变）', () => {
    render(
      <>
        <div data-testid="chat-input-box">
          <button type="button" data-testid="chat-input-box-button">动作</button>
          <textarea data-testid="chat-input-box-textarea" />
        </div>
        <CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />
      </>,
    )
    const button = screen.getByTestId('chat-input-box-button')
    const textarea = screen.getByTestId('chat-input-box-textarea')

    const evt = new MouseEvent('mousedown', { bubbles: true, cancelable: true })
    button.dispatchEvent(evt)

    expect(evt.defaultPrevented).toBe(true)
    expect(document.activeElement).not.toBe(textarea)
  })

  it('mousedown 落输入框外（浮条上/其他区域）→ 不 preventDefault（其余区域行为不变）', () => {
    render(
      <CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />,
    )
    const bar = screen.getByTestId('citation-float-bar')
    const elsewhere = document.createElement('div')
    document.body.appendChild(elsewhere)

    const barEvt = new MouseEvent('mousedown', { bubbles: true, cancelable: true })
    bar.dispatchEvent(barEvt)
    const outEvt = new MouseEvent('mousedown', { bubbles: true, cancelable: true })
    elsewhere.dispatchEvent(outEvt)

    // 浮条本体不在 mousedown 保护区：选区保护由浮条 pointerdown 取消承担
    // （真实浏览器里其后的 mousedown 不派发）；评语框 pointerdown 放行后
    // mousedown 原生接管。浮条外其余区域行为不变
    expect(barEvt.defaultPrevented).toBe(false)
    expect(outEvt.defaultPrevented).toBe(false)
    elsewhere.remove()
  })

  it('浮条关闭（卸载）→ 保护区随卸载移除：mousedown 不再 preventDefault', () => {
    const { unmount } = render(
      <>
        {inputBoxStub('chat-input-box')}
        <CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />
      </>,
    )
    unmount()
    // 卸载后原节点脱离文档树（事件不再冒泡到 document），探针桩一个活节点
    const probe = document.createElement('div')
    probe.setAttribute('data-testid', 'chat-input-box')
    const probeTextarea = document.createElement('textarea')
    probe.appendChild(probeTextarea)
    document.body.appendChild(probe)

    const evt = new MouseEvent('mousedown', { bubbles: true, cancelable: true })
    probeTextarea.dispatchEvent(evt)

    expect(evt.defaultPrevented).toBe(false)
    probe.remove()
  })
})

describe('CitationFloatBar 选区保护与定位', () => {
  it('浮条上 pointerDown preventDefault（防点击时文档选区塌陷）', () => {
    render(<CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />)
    const bar = screen.getByTestId('citation-float-bar')

    const evt = new MouseEvent('pointerdown', { bubbles: true, cancelable: true })
    bar.dispatchEvent(evt)

    expect(evt.defaultPrevented).toBe(true)
  })

  it('评语 textarea 上 pointerDown 不取消（取消会抑制其后的 mousedown，原生聚焦无路可走）', () => {
    render(<CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />)
    const comment = screen.getByTestId('floating-quote-comment')

    const evt = new MouseEvent('pointerdown', { bubbles: true, cancelable: true })
    comment.dispatchEvent(evt)

    expect(evt.defaultPrevented).toBe(false)
  })

  it('positioning=fixed → portal 到 body（消息流：气泡 overflow-hidden 不裁剪）', () => {
    render(<CitationFloatBar positioning="fixed" position={{ x: 200, y: 300 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />)

    const bar = screen.getByTestId('citation-float-bar')
    expect(bar.parentElement).toBe(document.body)
    expect(bar.className).toContain('fixed')
  })

  it('默认 absolute → 原位渲染（CodeEditor 容器内坐标契约）', () => {
    const { container } = render(
      <CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />,
    )
    const bar = screen.getByTestId('citation-float-bar')
    expect(bar.className).toContain('absolute')
    expect(container.contains(bar)).toBe(true)
  })
})

describe('CitationFloatBar 真实事件序列（浏览器事件管线模型）', () => {
  /**
   * 浏览器事件管线模型——jsdom 不内置，按 Pointer Events 兼容鼠标事件映射复刻：
   * pointerdown 被取消 → 其后 mousedown/mouseup 不再派发（click 不受影响）；
   * mousedown 未被取消且落在可编辑件 → UA 默认动作聚焦之。
   * 真实浏览器对账：e2e/specs/verify_citation_float_bar.spec.ts。
   */
  function press(target: Element): { pointerDown: MouseEvent; mouseDown: MouseEvent | null } {
    const pointerDown = new MouseEvent('pointerdown', { bubbles: true, cancelable: true })
    target.dispatchEvent(pointerDown)
    if (pointerDown.defaultPrevented) return { pointerDown, mouseDown: null }
    const mouseDown = new MouseEvent('mousedown', { bubbles: true, cancelable: true })
    target.dispatchEvent(mouseDown)
    if (
      !mouseDown.defaultPrevented &&
      target instanceof HTMLElement &&
      target.matches('textarea, input')
    ) {
      target.focus()
    }
    return { pointerDown, mouseDown }
  }

  it('点击评语框：pointerdown 放行 → mousedown 到达且不取消 → 焦点落入可输入', () => {
    render(<CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />)
    const comment = screen.getByTestId('floating-quote-comment')

    const { pointerDown, mouseDown } = press(comment)

    expect(pointerDown.defaultPrevented).toBe(false)
    expect(mouseDown?.defaultPrevented).toBe(false)
    expect(document.activeElement).toBe(comment)
  })

  it('点击浮条按钮：pointerdown 取消 → 兼容 mousedown 不再派发（文档选区保护不变）', () => {
    render(<CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />)
    const onMouseDown = vi.fn()
    document.addEventListener('mousedown', onMouseDown, true)
    try {
      const { pointerDown, mouseDown } = press(screen.getByRole('button', { name: /引用/ }))

      expect(pointerDown.defaultPrevented).toBe(true)
      expect(mouseDown).toBeNull()
      expect(onMouseDown).not.toHaveBeenCalled()
    } finally {
      document.removeEventListener('mousedown', onMouseDown, true)
    }
  })
})

describe('CitationFloatBar 浮条自身输入框（原生聚焦，不走 mousedown 保护区）', () => {
  it('评语输入框 mousedown → 不 preventDefault（原生聚焦 + 光标点击定位接管）', () => {
    render(<CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />)
    const comment = screen.getByTestId('floating-quote-comment')

    const evt = new MouseEvent('mousedown', { bubbles: true, cancelable: true })
    comment.dispatchEvent(evt)

    expect(evt.defaultPrevented).toBe(false)
  })

  it('浮条内主输入框宿主（三容器契约）保护不回归（既有 R7 语义同批锁定）', () => {
    render(
      <>
        <div data-testid="chat-input-box">
          <textarea data-testid="chat-input-box-textarea" />
        </div>
        <CitationFloatBar position={{ x: 100, y: 80 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />
      </>,
    )
    const textarea = screen.getByTestId('chat-input-box-textarea')

    const evt = new MouseEvent('mousedown', { bubbles: true, cancelable: true })
    textarea.dispatchEvent(evt)

    expect(evt.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(textarea)
  })
})

describe('CitationFloatBar fixed 视口钳位（现象2：自适应不溢出）', () => {
  const originalWidth = window.innerWidth
  const originalHeight = window.innerHeight

  beforeEach(() => {
    Object.defineProperty(window, 'innerWidth', { value: 800, configurable: true, writable: true })
    Object.defineProperty(window, 'innerHeight', { value: 600, configurable: true, writable: true })
  })

  afterEach(() => {
    Object.defineProperty(window, 'innerWidth', { value: originalWidth, configurable: true, writable: true })
    Object.defineProperty(window, 'innerHeight', { value: originalHeight, configurable: true, writable: true })
  })

  /** 浮条尺寸桩（jsdom 无布局：直接改实例 getBoundingClientRect） */
  function stubRect(el: HTMLElement, width: number, height: number): void {
    el.getBoundingClientRect = () =>
      ({ width, height, left: 0, top: 0, right: width, bottom: height, x: 0, y: 0, toJSON: () => ({}) }) as DOMRect
  }

  /** 挂载后触发一次重测（评语变化驱动），让桩尺寸进入钳位计算。
   *  递增值：受控组件同值不触发重渲染（useLayoutEffect 不重跑），每次调用须新值 */
  let remeasureSeq = 0
  function remeasureByCommentChange(): void {
    remeasureSeq += 1
    fireEvent.change(screen.getByTestId('floating-quote-comment'), {
      target: { value: `x${remeasureSeq}` },
    })
  }

  it('锚点贴右 → left 钳位不出视口（右缘 8px margin）', () => {
    render(<CitationFloatBar positioning="fixed" position={{ x: 790, y: 300 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />)
    const bar = screen.getByTestId('citation-float-bar')
    stubRect(bar, 200, 60)
    remeasureByCommentChange()
    expect(bar.style.left).toBe('692px')
  })

  it('上方放不下 → 翻转到锚点下方（top=锚点+8，transform 不再 -100%）', () => {
    render(<CitationFloatBar positioning="fixed" position={{ x: 400, y: 60 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />)
    const bar = screen.getByTestId('citation-float-bar')
    stubRect(bar, 200, 120)
    remeasureByCommentChange()
    expect(bar.style.top).toBe('68px')
    expect(bar.getAttribute('data-flip-below')).toBe('true')
  })

  it('评语增长（高度变大）→ 钳位重算（自适应：不再溢出）', () => {
    render(<CitationFloatBar positioning="fixed" position={{ x: 790, y: 300 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />)
    const bar = screen.getByTestId('citation-float-bar')
    stubRect(bar, 200, 60)
    remeasureByCommentChange()
    expect(bar.style.left).toBe('692px')

    // 高度增长到上方放不下 → 翻转；下方也放不下（600-8-400=192）→ 钳到视口底
    stubRect(bar, 200, 400)
    remeasureByCommentChange()
    expect(bar.getAttribute('data-flip-below')).toBe('true')
    expect(bar.style.top).toBe('192px')
  })

  it('键盘压缩可视区（visualViewport.offsetTop）→ 避让：top 落可视区内', () => {
    ;(window as unknown as { visualViewport?: unknown }).visualViewport = {
      offsetTop: 300,
      addEventListener: () => {},
      removeEventListener: () => {},
    }
    try {
      render(<CitationFloatBar positioning="fixed" position={{ x: 400, y: 350 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />)
      const bar = screen.getByTestId('citation-float-bar')
      stubRect(bar, 200, 100)
      remeasureByCommentChange()
      // 可视区顶 300，锚点 350 距顶 50 < 高 100 → 翻转下方且不出可视区
      expect(bar.getAttribute('data-flip-below')).toBe('true')
      expect(Number.parseFloat(bar.style.top)).toBeGreaterThanOrEqual(300)
    } finally {
      delete (window as unknown as { visualViewport?: unknown }).visualViewport
    }
  })

  it('absolute 形态（CodeEditor 容器内）不钳位（行为零变化）', () => {
    render(<CitationFloatBar position={{ x: 790, y: 300 }} onQuote={vi.fn()} onReview={vi.fn()} onClose={vi.fn()} />)
    const bar = screen.getByTestId('citation-float-bar')
    stubRect(bar, 200, 60)
    remeasureByCommentChange()
    expect(bar.style.left).toBe('790px')
    expect(bar.getAttribute('data-flip-below')).toBeNull()
  })
})
