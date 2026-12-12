// @feature: FP-MSGLIST-VIRT AC-3 向上翻页与链式续载 | @ci: frontend-test
/**
 * prepend 不跳 + 链式续载（firstItemIndex 库内补偿 + rangeChanged 预载区判定）
 *
 * 载体契约：
 * - prepends_page_without_viewport_jump：前插一批后既有行绝对 index 稳定
 *   （firstItemIndex 同帧递减，data-item-index 不变），补偿 scrollBy 下发；
 * - chains_preload_until_has_more_false：一批落位仍在预载区自动续载；
 *   空批（条数零增长）不续载。
 *
 * overflow-anchor 二选一裁定：CSS anchor 已禁（单一补偿源=库内 firstItemIndex），
 * 补偿经由 Element.scrollBy 下发（jsdom 由 helper 桩并记录调用）。
 */
import { act, cleanup, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { MessageList } from '../MessageList'
import {
  flushVirtuosoPin,
  mountedAbsoluteIndexes,
  mockVirtuosoScroller,
  stubVirtuosoScrollMethods,
  VIRTUOSO_WINDOW_ROWS,
  withVirtuosoMock,
} from './helpers/virtuosoTest'
import type { ExtendedMessageListProps } from '../MessageList'
import type { Message } from '@/types/models'

vi.mock('../MessageItem', () => ({
  MessageItem: ({ message }: { message: Message }) => (
    <div data-testid={`message-item-${message.id}`}>{message.content}</div>
  ),
}))

function makeMessage(seq: number): Message {
  return {
    id: `m-${seq}`,
    sessionId: 'sess-prepend',
    sequence: seq,
    role: seq % 2 ? 'user' : 'assistant',
    content: `消息 ${seq}`,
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

describe('AC-3 向上翻页与链式续载', () => {
  it('prepends_page_without_viewport_jump：前插后既有行绝对 index 稳定 + 补偿 scrollBy 下发', async () => {
    const messages = Array.from({ length: 60 }, (_, i) => makeMessage(i + 1))
    const scrollCalls = stubVirtuosoScrollMethods()
    const view = render(
      withVirtuosoMock(
        <MessageList {...baseProps} messages={messages} hasMore onLoadMore={() => {}} />,
      ),
    )
    await flushVirtuosoPin()
    const scroller = mockVirtuosoScroller(view.container, () => 6000)

    // 滚到预载区：窗口移到列表头部（m-1 在窗口内）
    act(() => {
      scroller.setScrollTop(0)
      scroller.fireScroll()
    })

    const keysOf = () =>
      [...view.container.querySelectorAll('[data-item-index]')].map((el) => ({
        idx: Number(el.getAttribute('data-item-index')),
        key: el.querySelector('[data-msg-id]')?.getAttribute('data-msg-id'),
      }))

    // 前插前：旧首行 m-1 的绝对 index = 1e6
    expect(keysOf().find((k) => k.key === 'm-1')?.idx).toBe(1_000_000)

    // 前插 50 条：firstItemIndex 1e6 → 1e6-50；顶部窗口落到新批次（Mock 下
    // 补偿 scrollBy 为桩，DOM scrollTop 不动，窗口即新首行）
    const firstBatch = Array.from({ length: 50 }, (_, i) => makeMessage(i - 49))
    const grown = [...firstBatch, ...messages]
    view.rerender(
      withVirtuosoMock(
        <MessageList {...baseProps} messages={grown} hasMore onLoadMore={() => {}} />,
      ),
    )
    await act(async () => {})

    const afterKeys = keysOf()
    console.info('[dbg pre] keys after prepend:', JSON.stringify(afterKeys))
    expect(afterKeys.find((k) => k.key === 'm--49')?.idx).toBe(999_950)

    // 滚回 m-1 所在位（前插高度 5000px）：m-1 再次入窗且绝对 index 仍 1e6
    // ——行身份跨窗口移动稳定（无重排错位）
    act(() => {
      scroller.setScrollTop(5000)
      scroller.fireScroll()
    })
    expect(keysOf().find((k) => k.key === 'm-1')?.idx).toBe(1_000_000)

    // 窗口仍为窗口（不膨胀到全量）
    expect(mountedAbsoluteIndexes(view.container).length).toBeLessThanOrEqual(VIRTUOSO_WINDOW_ROWS + 4)

    // 补偿：库经 scrollBy 下发前插位移（正数 = 视口下移抵消插入高度）
    expect(scrollCalls.length).toBeGreaterThan(0)
  })

  it('chains_preload_until_has_more_false：落位仍在预载区自动续载，空批不续载', async () => {
    const onLoadMore = vi.fn()
    const messages = Array.from({ length: 30 }, (_, i) => makeMessage(i + 1))
    const view = render(
      withVirtuosoMock(
        <MessageList {...baseProps} messages={messages} tabId="chain-tab" hasMore onLoadMore={onLoadMore} />,
      ),
    )
    await flushVirtuosoPin()
    let total = 30
    const scroller = mockVirtuosoScroller(view.container, () => 100 * total)

    // 顶部打开（滚到顶）：预载区边沿触发第一批
    act(() => {
      scroller.setScrollTop(0)
      scroller.fireScroll()
    })
    expect(onLoadMore).toHaveBeenCalledTimes(1)

    // 第一批落位（prepend 50 条，仍在预载区无后续滚动事件）→ 自动续载第二批
    const firstBatch = Array.from({ length: 50 }, (_, i) => makeMessage(i - 49))
    const grown = [...firstBatch, ...messages]
    total = grown.length
    act(() => {
      view.rerender(
        withVirtuosoMock(
          <MessageList {...baseProps} messages={grown} tabId="chain-tab" hasMore onLoadMore={onLoadMore} />,
        ),
      )
    })
    expect(onLoadMore).toHaveBeenCalledTimes(2)

    // 第二批落位为空批（条数零增长，has_more 仍 true）→ 不续载
    act(() => {
      view.rerender(
        withVirtuosoMock(
          <MessageList {...baseProps} messages={grown} tabId="chain-tab" hasMore onLoadMore={onLoadMore} />,
        ),
      )
    })
    expect(onLoadMore).toHaveBeenCalledTimes(2)
  })

  it('has_more=false 停止：预载区内落位不续载', async () => {
    const onLoadMore = vi.fn()
    const messages = Array.from({ length: 30 }, (_, i) => makeMessage(i + 1))
    const view = render(
      withVirtuosoMock(
        <MessageList {...baseProps} messages={messages} tabId="nomore-tab" hasMore onLoadMore={onLoadMore} />,
      ),
    )
    await flushVirtuosoPin()
    const scroller = mockVirtuosoScroller(view.container, () => 3000)

    // 顶批触发后 hasMore 翻假：不再续载
    act(() => {
      scroller.setScrollTop(0)
      scroller.fireScroll()
    })
    expect(onLoadMore).toHaveBeenCalledTimes(1)

    act(() => {
      view.rerender(
        withVirtuosoMock(
          <MessageList {...baseProps} messages={messages} tabId="nomore-tab" onLoadMore={onLoadMore} />,
        ),
      )
    })
    expect(onLoadMore).toHaveBeenCalledTimes(1)
  })
})
