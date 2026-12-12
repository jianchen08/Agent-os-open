// @feature FP-T12 前端适配 | @ci: frontend-test
/**
 * FilePreview（markdown）正文按需挂载（隐藏面板常驻瘦身）：
 * - 预览容器无渲染盒（工作区非激活 tab 以 display:none 保活）时，Markdown 正文
 *   不在 React 树/DOM 中；容器与工具栏保留；
 * - 重新可见后按当前内容恢复，且与直接渲染的结果逐字节一致；
 * - 面板状态保留：渲染/源码切换态、滚动位置；
 * - document 隐藏（窗口最小化/切走）期间的相交回调不采信，正文保持挂载；
 * - 空回调（无目标）不改判定；无 IntersectionObserver 的环境保持挂载
 *   （卸载是优化，不因环境缺失丢内容——该分支由既有 FilePreview 用例覆盖）。
 *
 * Markdown 用真实渲染器（表格/段落产出真实 DOM，深相等判据才有意义）。
 */
import { act, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { FilePreview } from '@/components/workspace/FilePreview'

/** 大表格：表头 + 分隔行 + 120 行数据 */
const BIG_TABLE_MD = `# 对照表

| 名称 | 数值 | 说明 |
| --- | --- | --- |
${Array.from({ length: 120 }, (_, i) => `| 项 ${i} | ${i * 7} | 第 ${i} 行说明 |`).join('\n')}
`
/** 普通段落 + 列表（无表格） */
const PARAGRAPH_MD = `## 小节

这是一段普通文字，没有任何表格。

- 要点一
- 要点二
`

type Body = HTMLElement
/** 每组夹具的结构断言：证明「正文确有该结构」，卸载/恢复的断言才有区分度 */
const FIXTURES: ReadonlyArray<readonly [string, string, (body: Body) => void]> = [
  [
    '大表格',
    BIG_TABLE_MD,
    (body) => {
      expect(body.querySelectorAll('tbody tr')).toHaveLength(120)
    },
  ],
  [
    '普通段落',
    PARAGRAPH_MD,
    (body) => {
      expect(body.querySelectorAll('li')).toHaveLength(2)
      expect(body.querySelector('table')).toBeNull()
    },
  ],
]

interface IOInstance {
  cb: IntersectionObserverCallback
  targets: Element[]
}
let ioInstances: IOInstance[] = []
class IntersectionObserverStub {
  private readonly inst: IOInstance
  constructor(cb: IntersectionObserverCallback) {
    this.inst = { cb, targets: [] }
    ioInstances.push(this.inst)
  }
  observe(target: Element): void {
    this.inst.targets.push(target)
  }
  unobserve(): void {}
  disconnect(): void {
    ioInstances = ioInstances.filter((i) => i !== this.inst)
  }
  takeRecords(): IntersectionObserverEntry[] {
    return []
  }
}
const OriginalIntersectionObserver = globalThis.IntersectionObserver

/** 向观察着 target 的观察者投递一次相交回调（模拟面板隐藏/显示后的通知） */
function emitIntersecting(target: Element, entries: Array<{ isIntersecting: boolean }>): void {
  const io = ioInstances.find((i) => i.targets.includes(target))
  if (!io) throw new Error('目标未被任何 IntersectionObserver 观察')
  io.cb(
    entries.map((e) => ({ ...e, target }) as IntersectionObserverEntry),
    null as unknown as IntersectionObserver,
  )
}

const previewOf = (label: string) => screen.getByTestId(`preview-${label}`)
const bodyOf = (label: string) =>
  previewOf(label).querySelector('[data-testid="file-preview-markdown"]') as HTMLElement
const hide = (el: Element) =>
  act(() => {
    emitIntersecting(el, [{ isIntersecting: false }])
  })
const show = (el: Element) =>
  act(() => {
    emitIntersecting(el, [{ isIntersecting: true }])
  })

function mount(label: string, content: string) {
  return render(
    <div data-testid={`preview-${label}`}>
      <FilePreview filePath={`docs/${label}.md`} content={content} containerTaskId="ct-1" />
    </div>,
  )
}
/** 渲染两份同内容预览：subject 被驱动显隐，reference 全程直接渲染（深相等对照） */
function renderPair(content: string): { subject: Body; reference: Body } {
  mount('subject', content)
  mount('reference', content)
  return { subject: bodyOf('subject'), reference: bodyOf('reference') }
}

beforeEach(() => {
  ioInstances = []
  globalThis.IntersectionObserver = IntersectionObserverStub as unknown as typeof IntersectionObserver
})

afterEach(() => {
  globalThis.IntersectionObserver = OriginalIntersectionObserver
})

describe('FilePreview markdown 正文按需挂载', () => {
  it.each(FIXTURES)('%s：容器不可见时正文离开 DOM，重新可见后恢复且与直接渲染逐字节一致', (_label, md, expectStructure) => {
    const { subject, reference } = renderPair(md)
    // 基线：两份同内容预览输出一致，且正文确有该结构
    expectStructure(reference)
    expect(subject.innerHTML).toBe(reference.innerHTML)
    // 面板本体不卸载：容器与工具栏在场
    expect(screen.getByTestId('preview-subject')).toBeInTheDocument()
    expect(previewOf('subject').querySelector('[data-testid="file-preview-markdown-toggle"]')).not.toBeNull()

    hide(subject)
    // 正文离开 DOM：容器仍在，但无任何子节点
    expect(subject.childElementCount).toBe(0)
    expect(subject.textContent).toBe('')
    // 对照份不受影响
    expectStructure(reference)

    show(subject)
    expect(subject.innerHTML).toBe(reference.innerHTML)
    expectStructure(subject)
  })

  it('隐藏期间内容更新：仍不渲染；重新可见后渲染最新内容，与直接渲染一致', () => {
    const { rerender } = mount('subject', PARAGRAPH_MD)
    const subject = bodyOf('subject')
    hide(subject)

    rerender(
      <div data-testid="preview-subject">
        <FilePreview filePath="docs/subject.md" content={BIG_TABLE_MD} containerTaskId="ct-1" />
      </div>,
    )
    expect(bodyOf('subject')).toBe(subject)
    expect(subject.childElementCount).toBe(0)

    show(subject)
    mount('reference', BIG_TABLE_MD)
    expect(subject.innerHTML).toBe(bodyOf('reference').innerHTML)
    expect(subject.querySelectorAll('tbody tr')).toHaveLength(120)
  })

  it('面板状态保留：隐藏前的滚动位置与源码切换态，重新可见后原样恢复', () => {
    const { subject, reference } = renderPair(BIG_TABLE_MD)
    // 可见时滚动（滚动事件记录位置）；正文卸载后容器内容塌缩，浏览器把滚动位置夹回 0
    subject.scrollTop = 864
    subject.scrollLeft = 32
    fireEvent.scroll(subject)
    hide(subject)
    subject.scrollTop = 0
    subject.scrollLeft = 0
    show(subject)
    expect(subject.scrollTop).toBe(864)
    expect(subject.scrollLeft).toBe(32)

    // 切换态：隐藏前切到源码，重新可见后仍是源码态
    fireEvent.click(previewOf('subject').querySelector('[data-testid="file-preview-markdown-toggle"]') as HTMLElement)
    expect(subject.querySelector('pre')).not.toBeNull()
    hide(subject)
    show(subject)
    expect(subject.querySelector('pre')).not.toBeNull()
    expect(subject.querySelector('table')).toBeNull()
    expect(previewOf('subject').querySelector('[data-testid="file-preview-markdown-toggle"]')).toHaveTextContent('预览')
    // 对照份仍是渲染态（两份预览的状态不串）
    expect(reference.querySelectorAll('tbody tr')).toHaveLength(120)
  })

  it('document 隐藏期间的相交回调不采信：正文保持挂载；恢复可见后同一回调才生效', () => {
    const { subject } = renderPair(PARAGRAPH_MD)
    const own = Object.getOwnPropertyDescriptor(document, 'visibilityState')
    const proto = Object.getOwnPropertyDescriptor(Document.prototype, 'visibilityState')
    try {
      Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' })
      hide(subject)
      expect(subject.querySelectorAll('li')).toHaveLength(2)

      Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' })
      hide(subject)
      expect(subject.childElementCount).toBe(0)
    } finally {
      if (own) Object.defineProperty(document, 'visibilityState', own)
      else delete (document as { visibilityState?: unknown }).visibilityState
      if (proto) Object.defineProperty(Document.prototype, 'visibilityState', proto)
    }
  })

  it('空回调（无目标）不改判定', () => {
    const { subject } = renderPair(PARAGRAPH_MD)
    act(() => {
      emitIntersecting(subject, [])
    })
    expect(subject.querySelectorAll('li')).toHaveLength(2)
  })
})
