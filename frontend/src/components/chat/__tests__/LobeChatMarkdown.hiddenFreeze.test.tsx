// @feature FP-T12 前端适配 | @ci: frontend-test
/**
 * LobeChatMarkdown · 面板无渲染盒时冻结流式渲染（隐藏面板瘦身）
 *
 * 契约：消息面板以 display:none 保活（工作区非激活 tab），其中正在流式的
 * 消息仍逐帧整段重解析（enableStream=false 的静态渲染器，F6）。面板无渲染盒
 * 期间冻结内容——组件保持挂载、内容停在最后一帧可见值，重新可见即渲染最新
 * 内容。用户在可见期看到的行为零变化：可见时永远渲染最新流式内容。
 *
 * enableStream 翻转（streamdown 块级记忆，可见流式的 O(L²) 重解析）会改变
 * 渲染器行为，属用户裁决项，不在本文件范围。
 *
 * 断言形态：根节点 textContent（代码块内文本被高亮 span 拆散，逐元素文本
 * 查询不可用）。IntersectionObserver 用桩驱动显隐（jsdom 无实现）。
 */
import { act, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { LobeChatMarkdown } from '../LobeChatMarkdown'

const CODE_BEFORE = '```python\ndef greet():\n    return "hi"\n```'
const CODE_AFTER = '```python\ndef greet():\n    return "hi world"\n```'
const PARA_BEFORE = '第一段正文，正在流式输出'
const PARA_AFTER = '第一段正文，正在流式输出，追加了一句'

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

function emitIntersecting(target: Element, isIntersecting: boolean): void {
  const io = ioInstances.find((i) => i.targets.includes(target))
  if (!io) throw new Error('目标未被任何 IntersectionObserver 观察')
  io.cb([{ isIntersecting, target } as IntersectionObserverEntry], null as unknown as IntersectionObserver)
}

const hide = (el: Element) => act(() => emitIntersecting(el, false))
const show = (el: Element) => act(() => emitIntersecting(el, true))

function renderMarkdown(content: string) {
  return render(
    <div data-testid="panel">
      <LobeChatMarkdown content={content} isStreaming />
    </div>,
  )
}
const rerenderMarkdown = (view: ReturnType<typeof renderMarkdown>, content: string) =>
  view.rerender(
    <div data-testid="panel">
      <LobeChatMarkdown content={content} isStreaming />
    </div>,
  )

/** 断言根节点文本包含/不包含（代码块文本被 span 拆散，用 textContent） */
const rootOf = (view: ReturnType<typeof renderMarkdown>) =>
  view.container.querySelector('[data-testid="message-markdown"]') as HTMLElement
const expectContains = (root: HTMLElement, text: string) =>
  expect(root.textContent ?? '').toContain(text)
const expectNotContains = (root: HTMLElement, text: string) =>
  expect(root.textContent ?? '').not.toContain(text)

beforeEach(() => {
  ioInstances = []
  globalThis.IntersectionObserver = IntersectionObserverStub as unknown as typeof IntersectionObserver
})

afterEach(() => {
  globalThis.IntersectionObserver = OriginalIntersectionObserver
})

describe('LobeChatMarkdown 面板无渲染盒时冻结流式渲染', () => {
  it.each([
    ['代码块流式', CODE_BEFORE, CODE_AFTER, 'return "hi"'],
    ['普通段落流式', PARA_BEFORE, PARA_AFTER, PARA_BEFORE],
  ])('%s：隐藏期内容更新不重渲染（旧内容在场、新内容缺席），可见即渲染最新', (_label, before, after, needle) => {
    const view = renderMarkdown(before)
    const root = rootOf(view)
    // 可见基线：内容在场；可见期更新照常渲染（冻结不得影响可见流式）
    const visibleNeedle = after.includes('hi world') ? 'hi world' : '追加了一句'
    expectContains(root, needle)
    rerenderMarkdown(view, after)
    expectContains(root, visibleNeedle)

    hide(root)
    rerenderMarkdown(view, `${after}（隐藏期追加）`)
    // 冻结：隐藏期 DOM 停在隐藏前的内容，追加内容不出现
    expectContains(root, visibleNeedle)
    expectNotContains(root, '隐藏期追加')

    show(root)
    // 重新可见：立即渲染最新内容
    expectContains(root, '隐藏期追加')
  })

  it('组件保持挂载：隐藏期代码块 DOM 节点身份不变（不卸载，可见即恢复渲染）', () => {
    const view = renderMarkdown(CODE_BEFORE)
    const root = rootOf(view)
    const before = view.container.querySelector('[data-code-type="highlighter"]')
    expect(before).toBeTruthy()

    hide(root)
    rerenderMarkdown(view, CODE_AFTER)
    // 冻结 ≠ 卸载：DOM 节点身份不变（组件保持挂载，状态不丢）
    expect(view.container.querySelector('[data-code-type="highlighter"]')).toBe(before)
    expectNotContains(root, 'hi world')

    show(root)
    rerenderMarkdown(view, CODE_AFTER)
    expectContains(root, 'hi world')
  })
})
