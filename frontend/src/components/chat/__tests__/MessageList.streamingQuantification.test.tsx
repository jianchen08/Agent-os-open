/** @feature FP-0.2.流式气泡稳定 流式/整列表场景的挂载与 DOM 节点计数（量化取证） | @ci: frontend-test */
/**
 * 真实渲染链（MessageList → MessageItem → LobeChatMarkdown）三个场景的挂载
 * 探针 + MutationObserver 计数。量化取证产物：数字经 console.info 留痕供交付
 * 说明引用（jsdom 数值随机器波动，只做横向对比）；断言只锁结构性不变量，
 * 不锁具体数值。
 *
 * 场景：
 *  A 流式帧：20 轮历史（40 行）+ 流式尾行（含已闭合代码块），40 帧逐帧追加
 *    1 token（WP-B 诊断的「流式期间」形态）；
 *  B 切换管道：MessageList 按管道 key 重挂载，整组行替换（250 行 → 10 行）；
 *  C WS 重连回填：直驱 lifecycleHandlers.handleReconnected（与生产同一入口），
 *    session.getMessages（mock）返回断线窗口后的服务端真值——全新对象、
 *    尾消息续写，走真实 fetchMessages → appendMessages 合并层。
 *
 * 计数口径（MutationObserver childList+subtree+characterData）：
 *  addedElements / removedElements 元素节点；addedText / removedText 文本节点；
 *  characterData 文本改写；rowMounts / rowUnmounts 按 [data-msg-id] 过滤；
 *  codeBlocksAdded 按 <pre> 过滤（代码块子树实例）。
 */
import { act, cleanup } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useShallow } from 'zustand/react/shallow'
import { handleReconnected } from '@/services/websocket/streaming/lifecycleHandlers'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { useSessionStore } from '@/stores/sessionStore'
import { renderWithProviders } from '@/test/renderWithProviders'
import { MessageList } from '../MessageList'
import { flushVirtuosoPin, stubVirtuosoScrollMethods, VIRTUOSO_WINDOW_ROWS, withVirtuosoMock } from './helpers/virtuosoTest'
import type { Message } from '@/types/models'

vi.mock('@/services/api/client', () => {
  const stub = {
    get: vi.fn().mockResolvedValue({ data: '' }),
    post: vi.fn().mockResolvedValue({ data: {} }),
  }
  return { default: stub, apiClient: stub }
})
vi.mock('@/services/errorReporting', async () => (
  await import('./helpers/messageItemMocks')
).errorReportingMock())
vi.mock('@/services/api/presenterProfiles', () => ({
  usePresenterProfile: vi.fn(() => null),
}))
// 重连回填的数据源：只换 getMessages（真实映射层/合并层原样保留）
const serverTruth = vi.hoisted(() => ({ messages: [] as unknown[] }))
vi.mock('@/services/api/session', async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>()
  return {
    ...actual,
    getMessages: vi.fn(() => Promise.resolve({ messages: serverTruth.messages, has_more: false })),
  }
})

const SESSION_ID = 'sess-quant'
const EMPTY_MESSAGES: Message[] = []

function makeMsg(id: string, sequence: number, content: string, role: 'user' | 'assistant'): Message {
  return {
    id,
    sessionId: SESSION_ID,
    sequence,
    role,
    content,
    timestamp: `2026-12-10T10:00:${String(Math.min(sequence, 59)).padStart(2, '0')}Z`,
    status: 'completed',
    parts: [{ type: 'text', content, state: 'done', sequence: 0 }],
  } as Message
}

function Harness({ isGenerating = false }: { isGenerating?: boolean }) {
  const activePipelineId = usePipelineMessageStore((s) => s.activePipelineId)
  const messages = usePipelineMessageStore(
    useShallow((s) => (activePipelineId ? s.messagesByPipeline[activePipelineId] : undefined) ?? EMPTY_MESSAGES),
  )
  // 与 ChatContainer 同款：列表按管道 key 重挂载（切 Tab/切管道 = 整组行替换）
  return withVirtuosoMock(<MessageList key={activePipelineId ?? ''} messages={messages} className="" isGenerating={isGenerating} />)
}

interface DomCounters {
  addedElements: number
  removedElements: number
  addedText: number
  removedText: number
  characterData: number
  rowMounts: number
  rowUnmounts: number
  codeBlocksAdded: number
}

/**
 * 对增删节点下钻整棵子树计数：MutationRecord 的 added/removedNodes 只含子树根
 * （React 整树换装 = 单条记录），不下钻会把 250 行的卸载记成 1 个节点。
 */
function countSubtree(root: Node, element: (el: Element) => void, text: () => void): void {
  if (root.nodeType === Node.TEXT_NODE) {
    text()
    return
  }
  if (root.nodeType !== Node.ELEMENT_NODE) return
  const el = root as Element
  element(el)
  const walker = document.createTreeWalker(el, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT)
  let cur = walker.nextNode()
  while (cur) {
    if (cur.nodeType === Node.ELEMENT_NODE) element(cur as Element)
    else text()
    cur = walker.nextNode()
  }
}

/** 在 root 上挂 MutationObserver 计数器；返回快照函数（自上次快照以来的增量） */
function attachCounter(root: Element) {
  const c: DomCounters = {
    addedElements: 0,
    removedElements: 0,
    addedText: 0,
    removedText: 0,
    characterData: 0,
    rowMounts: 0,
    rowUnmounts: 0,
    codeBlocksAdded: 0,
  }
  const onAdded = (el: Element): void => {
    c.addedElements += 1
    if (el.hasAttribute?.('data-msg-id')) c.rowMounts += 1
    if (el.tagName === 'PRE') c.codeBlocksAdded += 1
  }
  const onRemoved = (el: Element): void => {
    c.removedElements += 1
    if (el.hasAttribute?.('data-msg-id')) c.rowUnmounts += 1
  }
  const mo = new MutationObserver((records) => {
    for (const rec of records) {
      if (rec.type === 'characterData') {
        c.characterData += 1
        continue
      }
      for (const n of rec.addedNodes) countSubtree(n, onAdded, () => { c.addedText += 1 })
      for (const n of rec.removedNodes) countSubtree(n, onRemoved, () => { c.removedText += 1 })
    }
  })
  mo.observe(root, { childList: true, subtree: true, characterData: true })
  return (): DomCounters => {
    const snap = { ...c }
    c.addedElements = 0
    c.removedElements = 0
    c.addedText = 0
    c.removedText = 0
    c.characterData = 0
    c.rowMounts = 0
    c.rowUnmounts = 0
    c.codeBlocksAdded = 0
    return snap
  }
}

/** MutationObserver 回调在微任务之后派发；setTimeout(0) 保证读到本轮计数 */
const flush = (): Promise<void> => new Promise((resolve) => { setTimeout(resolve, 0) })

function logCounters(label: string, c: DomCounters, frames?: number): void {
  const per = frames ? `，帧均 elements=${(c.addedElements / frames).toFixed(1)} text=${(c.addedText / frames).toFixed(1)} charData=${(c.characterData / frames).toFixed(1)}` : ''
  console.info(
    `[FE-3 量化] ${label} elements+=${c.addedElements} -=${c.removedElements} text+=${c.addedText} -=${c.removedText} charData=${c.characterData} rowMount=${c.rowMounts} rowUnmount=${c.rowUnmounts} pre+=${c.codeBlocksAdded}${per}`,
  )
}

function seedHistory(rounds: number, tail?: Message): Message[] {
  const list: Message[] = []
  for (let i = 0; i < rounds; i++) {
    list.push(makeMsg(`u-${i}`, i * 2 + 1, `提问 ${i}`, 'user'))
    list.push(makeMsg(`a-${i}`, i * 2 + 2, `回答 ${i}`, 'assistant'))
  }
  return tail ? [...list, tail] : list
}

beforeEach(() => {
  stubVirtuosoScrollMethods()
  useSessionStore.setState({ activeSessionId: SESSION_ID } as never)
  usePipelineMessageStore.setState({
    messagesByPipeline: {},
    activePipelineId: null,
    pipelineSessionMap: {},
    bottomCursorsByPipeline: {},
    streamingState: {},
  } as never)
  serverTruth.messages = []
})

afterEach(() => {
  cleanup()
  usePipelineMessageStore.setState({
    messagesByPipeline: {},
    activePipelineId: null,
    pipelineSessionMap: {},
    bottomCursorsByPipeline: {},
    streamingState: {},
  } as never)
})

describe('量化计数（真实渲染链）', () => {
  it('场景 A 流式帧：逐帧追加 token 不产生行挂载/卸载，代码块不重挂', async () => {
    const ROUNDS = 20
    const FRAMES = 40
    const tailBase: Message = {
      ...makeMsg('stream-tail', 0, '', 'assistant'),
      status: 'streaming',
      content: '开头正文\n\n```js\nconst a = 1\n```\n\n结论：',
      parts: [{ type: 'text', content: '开头正文\n\n```js\nconst a = 1\n```\n\n结论：', state: 'streaming', sequence: 0 }],
    } as Message
    // u-tail 让流式尾消息自成一组（对话续问常态；直跟历史 assistant 会被合并层折进同组）
    const userTail = makeMsg('u-tail', ROUNDS * 2 + 1, '继续', 'user')
    const tail = { ...tailBase, sequence: ROUNDS * 2 + 2 }
    usePipelineMessageStore.setState({
      messagesByPipeline: { 'pipe-a': [...seedHistory(ROUNDS), userTail, tail] },
      activePipelineId: 'pipe-a',
    } as never)

    const view = renderWithProviders(<Harness isGenerating />)
    await flushVirtuosoPin()
    expect(view.container.querySelectorAll('[data-msg-id]').length).toBeLessThanOrEqual(VIRTUOSO_WINDOW_ROWS)

    const snap = attachCounter(document.body)
    for (let f = 0; f < FRAMES; f++) {
      await act(async () => {
        usePipelineMessageStore.getState().appendToPart('pipe-a', 'stream-tail', 0, '流')
      })
      await flush()
    }
    const delta = snap()
    logCounters(`场景A 流式 ${FRAMES} 帧`, delta, FRAMES)

    // 结构性不变量：无行挂载/卸载，代码块子树不随帧重挂（每帧产物是 JS 元素/fiber
    // 与文本改写，不是 DOM 节点重建）。pre 允许 ≤1 次：@lobehub useHighlight 异步
    // 高亮完成的一次性替换（与帧数无关，帧均趋零）
    expect(delta.rowMounts).toBe(0)
    expect(delta.rowUnmounts).toBe(0)
    expect(delta.codeBlocksAdded).toBeLessThanOrEqual(1)
    expect(view.container.querySelectorAll('[data-msg-id]').length).toBeLessThanOrEqual(VIRTUOSO_WINDOW_ROWS)
    expect(view.container.querySelectorAll('pre')).toHaveLength(1)
    const tailRow = view.container.querySelector('[data-msg-id="stream-tail"]')
    expect(tailRow?.textContent).toContain('流流流')
  })

  it('场景 B 切换管道：key 重挂载整组行替换（250 行 → 10 行）', async () => {
    usePipelineMessageStore.setState({
      messagesByPipeline: {
        'pipe-big': seedHistory(125),
        'pipe-small': seedHistory(5),
      },
      activePipelineId: 'pipe-big',
    } as never)

    const view = renderWithProviders(<Harness />)
    await flushVirtuosoPin()
    expect(view.container.querySelectorAll('[data-msg-id]').length).toBeLessThanOrEqual(VIRTUOSO_WINDOW_ROWS)

    const snap = attachCounter(document.body)
    await act(async () => {
      usePipelineMessageStore.setState({ activePipelineId: 'pipe-small' } as never)
    })
    await flush()
    const delta = snap()
    logCounters('场景B 切换管道（窗口化）', delta)

    // key 重挂载整组行替换：窗口内旧行卸载、新管道窗口行挂载（窗口化下计数
    // 为窗口子集 + 首定位重试链的重渲噪声，锁双向发生与窗口上限）
    expect(delta.rowUnmounts).toBeGreaterThan(0)
    expect(delta.rowMounts).toBeGreaterThan(0)
    expect(view.container.querySelectorAll('[data-msg-id]').length).toBeLessThanOrEqual(VIRTUOSO_WINDOW_ROWS)
  })

  it('场景 C WS 重连回填：handleReconnected 同款动作，行不重挂、服务端真值入列', async () => {
    const userTail = makeMsg('u-tail', 7, '继续', 'user')
    const tail: Message = {
      ...makeMsg('stream-tail', 8, '', 'assistant'),
      status: 'streaming',
      content: '断线前的输出',
      parts: [{ type: 'text', content: '断线前的输出', state: 'streaming', sequence: 0 }],
    } as Message
    usePipelineMessageStore.setState({
      messagesByPipeline: { 'pipe-c': [...seedHistory(3), userTail, tail] },
      activePipelineId: 'pipe-c',
      pipelineSessionMap: { 'pipe-c': SESSION_ID },
    } as never)
    // 断线窗口后的服务端真值：同 id 全新对象（真实回填形态），尾消息已续写并收口
    serverTruth.messages = [
      ...seedHistory(3),
      makeMsg('u-tail', 7, '继续', 'user'),
      makeMsg('stream-tail', 8, '断线前的输出，以及断线期间后端 replay 缓冲的续写内容', 'assistant'),
    ]

    const view = renderWithProviders(<Harness isGenerating />)
    await flushVirtuosoPin()
    const beforeCount = view.container.querySelectorAll('[data-msg-id]').length
    expect(beforeCount).toBeGreaterThan(0)
    expect(beforeCount).toBeLessThanOrEqual(VIRTUOSO_WINDOW_ROWS)

    const snap = attachCounter(document.body)
    await act(async () => {
      await handleReconnected()
    })
    await flush()
    const delta = snap()
    logCounters('场景C WS 重连回填（8 行同 id 换新对象）', delta)

    // 行级不重挂：同 id 行 key 稳定；合并层把 API 真值并入既有数组
    expect(delta.rowUnmounts).toBe(0)
    expect(delta.rowMounts).toBe(0)
    expect(view.container.querySelectorAll('[data-msg-id]')).toHaveLength(beforeCount)
    const store = usePipelineMessageStore.getState()
    expect(store.messagesByPipeline['pipe-c']).toHaveLength(8)
  })
})
