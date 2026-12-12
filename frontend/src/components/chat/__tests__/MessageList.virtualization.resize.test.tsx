// @feature: FP-MSGLIST-VIRT AC-6 变高行与滚动稳定（Mock 近似） | @ci: frontend-test
/**
 * 尺寸后变不跳（几何收敛类以 Mock 上下文近似，真浏览器由 bench 复核）
 *
 * 载体契约：
 * - resize_above_viewport_keeps_anchor：跟随态下内容增高钉底稳定；停跟随态下
 *   内容增高视口原位（无拽动）。
 *
 * jsdom 无布局引擎：行高的「事后变化」以追加行/数据替换近似，几何级断言
 * （像素级不跳）由 bench CDP 探针复核（FP 判定条件表口径）。
 */
import { act, cleanup, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { MessageList } from '../MessageList'
import {
  flushVirtuosoPin,
  mountedRowKeys,
  mockVirtuosoScroller,
  stubVirtuosoScrollMethods,
  withVirtuosoMock,
} from './helpers/virtuosoTest'
import type { ExtendedMessageListProps } from '../MessageList'
import type { Message } from '@/types/models'

vi.mock('../MessageItem', () => ({
  MessageItem: ({ message }: { message: Message }) => (
    <div data-testid={`message-item-${message.id}`}>{message.content}</div>
  ),
}))

function makeMessage(seq: number, content?: string): Message {
  return {
    id: `m-${seq}`,
    sessionId: 'sess-resize',
    sequence: seq,
    role: seq % 2 ? 'user' : 'assistant',
    content: content ?? `消息 ${seq}`,
    timestamp: new Date(Date.now() + seq * 1000).toISOString(),
    status: 'completed',
  } as Message
}

const baseProps: ExtendedMessageListProps = { messages: [], className: '' }

beforeEach(() => {
  stubVirtuosoScrollMethods()
  vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
    cb(0)
    return 0
  })
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('AC-6 尺寸后变不跳（Mock 近似）', () => {
  it('resize_above_viewport_keeps_anchor：跟随态增高钉底稳定；停跟随态视口原位', async () => {
    const messages = Array.from({ length: 50 }, (_, i) => makeMessage(i + 1))
    const view = render(
      withVirtuosoMock(<MessageList {...baseProps} messages={messages} tabId="resize-tab" isGenerating />),
    )
    await flushVirtuosoPin()
    let total = 50
    const scroller = mockVirtuosoScroller(view.container, () => 100 * total)

    // 跟随态：内容增高（流式行追加）→ 窗口钉最新
    view.rerender(
      withVirtuosoMock(
        <MessageList
          {...baseProps}
          messages={[...messages, makeMessage(51)]}
          tabId="resize-tab"
          isGenerating
        />,
      ),
    )
    await act(async () => {})
    expect(mountedRowKeys(view.container)).toContain('m-51')

    // 用户上滚（停跟随）→ 上方行高事后变化（内容替换）→ 视口原位不被拽动
    act(() => {
      scroller.setScrollTop(2000)
      scroller.fireScroll()
    })
    const before = mountedRowKeys(view.container)

    total = 60
    view.rerender(
      withVirtuosoMock(
        <MessageList
          {...baseProps}
          messages={[...messages, makeMessage(51), makeMessage(52)]}
          tabId="resize-tab"
        />,
      ),
    )
    await act(async () => {})

    expect(mountedRowKeys(view.container)).toEqual(before)
    expect(mountedRowKeys(view.container)).not.toContain('m-52')
  })

  it('折叠/展开类行高变化（数据替换）在停跟随态不改变窗口', async () => {
    const messages = Array.from({ length: 40 }, (_, i) => makeMessage(i + 1))
    const view = render(
      withVirtuosoMock(<MessageList {...baseProps} messages={messages} tabId="fold-tab" />),
    )
    await flushVirtuosoPin()
    const scroller = mockVirtuosoScroller(view.container, () => 4000)
    act(() => {
      scroller.setScrollTop(1500)
      scroller.fireScroll()
    })
    const before = mountedRowKeys(view.container)

    // 内容替换（同 id 换新对象 = 行高事后变化的模拟形态）
    const replaced = messages.map((m) => ({ ...m, content: `${m.content}（展开后加长）` }))
    view.rerender(withVirtuosoMock(<MessageList {...baseProps} messages={replaced} tabId="fold-tab" />))
    await act(async () => {})

    expect(mountedRowKeys(view.container)).toEqual(before)
  })
})
