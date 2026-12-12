// @feature: FP-MSGLIST-VIRT AC-2 跟随底部与方向仲裁 | @ci: frontend-test
/**
 * 流式钉底语义（followOutput + atBottomThreshold 40px 等价迁移）
 *
 * 载体契约：
 * - first_visit_pins_bottom_without_cached_state：无缓存打开 → 窗口钉最新消息；
 * - stops_following_on_user_scroll_up：距底超阈值上滚后追加不拽视口；
 * - resumes_following_within_threshold_and_follows_stream：滚回阈值内恢复跟随，
 *   流式增长帧持续钉底。
 *
 * atBottomStateChange 有 50ms 防抖（库实测）→ fake timers 推进；窗口断言用
 * 挂载行集合（Mock 上下文不回写 DOM scrollTop）。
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

function makeMessage(seq: number, overrides: Partial<Message> = {}): Message {
  return {
    id: `m-${seq}`,
    sessionId: 'sess-follow',
    sequence: seq,
    role: seq % 2 ? 'user' : 'assistant',
    content: `消息 ${seq}`,
    timestamp: new Date(Date.now() + seq * 1000).toISOString(),
    status: 'completed',
    ...overrides,
  } as Message
}

const baseProps: ExtendedMessageListProps = { messages: [], className: '' }

/** 100 条 × 100px + 视口 200 = 滚动域 10000px */
const SCROLL_HEIGHT = 10000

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
  vi.useRealTimers()
})

/** 挂载 + 冲刷首定位 + 注入滚动度量；返回滚动控制柄 */
async function mountPinned(messages: Message[], extraProps: Partial<ExtendedMessageListProps> = {}) {
  const view = render(
    withVirtuosoMock(<MessageList {...baseProps} messages={messages} tabId="follow-tab" {...extraProps} />),
  )
  await flushVirtuosoPin()
  const scroller = mockVirtuosoScroller(view.container, () => SCROLL_HEIGHT)
  return { view, scroller }
}

describe('AC-2 跟随底部与方向仲裁', () => {
  it('first_visit_pins_bottom_without_cached_state：无缓存打开窗口钉最新消息', async () => {
    const messages = Array.from({ length: 100 }, (_, i) => makeMessage(i + 1))
    const { view } = await mountPinned(messages)
    const keys = mountedRowKeys(view.container)
    expect(keys).toContain('m-100')
    expect(keys).not.toContain('m-1')
  })

  it('stops_following_on_user_scroll_up：距底超阈值上滚后，追加新消息不改变视口', async () => {
    const messages = Array.from({ length: 100 }, (_, i) => makeMessage(i + 1))
    const { view, scroller } = await mountPinned(messages)
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })

    // 用户上滚到距底 6800px（>40px 阈值）→ 跟随暂停，窗口随滚动移动到中部
    act(() => {
      scroller.setScrollTop(3000)
      scroller.fireScroll()
    })
    // 推进 atBottomStateChange 的 50ms 防抖
    act(() => {
      vi.advanceTimersByTime(60)
    })
    // 窗口已随滚动离开尾部（不再钉底）
    expect(mountedRowKeys(view.container)).toContain('m-31')
    expect(mountedRowKeys(view.container)).not.toContain('m-100')

    // 记录上滚后的窗口
    const before = mountedRowKeys(view.container)

    // 追加新消息（流式帧）：跟随已暂停 → 视口不拽到底部
    view.rerender(
      withVirtuosoMock(
        <MessageList
          {...baseProps}
          messages={[...messages, makeMessage(101)]}
          tabId="follow-tab"
        />,
      ),
    )
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20)
    })
    // 视口未被拽回底部（窗口不因追加而变成含 m-101 的尾部窗口）
    expect(mountedRowKeys(view.container)).toEqual(before)
    expect(mountedRowKeys(view.container)).not.toContain('m-101')
  })

  it('resumes_following_within_threshold_and_follows_stream：回底阈值内恢复跟随并持续钉底', async () => {
    const messages = Array.from({ length: 100 }, (_, i) => makeMessage(i + 1))
    const { view, scroller } = await mountPinned(messages)
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })

    // 上滚 → 暂停跟随
    act(() => {
      scroller.setScrollTop(3000)
      scroller.fireScroll()
      vi.advanceTimersByTime(60)
    })
    expect(mountedRowKeys(view.container)).not.toContain('m-1')

    // 滚回距底 20px（≤40px 阈值）→ 恢复跟随
    act(() => {
      scroller.setScrollTop(9780)
      scroller.fireScroll()
      vi.advanceTimersByTime(60)
    })

    // 追加消息（流式）：恢复跟随 → 窗口钉到最新
    view.rerender(
      withVirtuosoMock(
        <MessageList
          {...baseProps}
          messages={[...messages, makeMessage(101)]}
          tabId="follow-tab"
          isGenerating
        />,
      ),
    )
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20)
    })
    expect(mountedRowKeys(view.container)).toContain('m-101')
  })

  it('回到底部浮钮：不在底部出现、点击回底并恢复跟随', async () => {
    const messages = Array.from({ length: 100 }, (_, i) => makeMessage(i + 1))
    const { view, scroller } = await mountPinned(messages)
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })

    // 底部：浮钮不出现
    expect(screenQueryButton(view.container)).toBe(false)

    // 上滚 → 防抖后浮钮出现
    act(() => {
      scroller.setScrollTop(3000)
      scroller.fireScroll()
      vi.advanceTimersByTime(60)
    })
    expect(screenQueryButton(view.container)).toBe(true)

    // 点击：回底 + 跟随恢复 + 浮钮消失
    act(() => {
      view.container
        .querySelector<HTMLElement>('[data-testid="message-list-scroll-to-bottom"]')!
        .click()
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60)
    })
    expect(screenQueryButton(view.container)).toBe(false)
    // 跟随已恢复：追加继续钉底
    view.rerender(
      withVirtuosoMock(
        <MessageList {...baseProps} messages={[...messages, makeMessage(101)]} tabId="follow-tab" />,
      ),
    )
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20)
    })
    expect(mountedRowKeys(view.container)).toContain('m-101')
  })

  it('用户发送（乐观 user sending）强制回底：此前上滑位置不保留', async () => {
    const messages = Array.from({ length: 100 }, (_, i) => makeMessage(i + 1))
    const { view, scroller } = await mountPinned(messages)
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })

    // 上滚翻历史
    act(() => {
      scroller.setScrollTop(3000)
      scroller.fireScroll()
      vi.advanceTimersByTime(60)
    })

    // 用户发送：乐观 user 气泡（status sending）落列 → 强制回底
    view.rerender(
      withVirtuosoMock(
        <MessageList
          {...baseProps}
          messages={[...messages, makeMessage(101, { role: 'user', status: 'sending' })]}
          tabId="follow-tab"
        />,
      ),
    )
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20)
    })
    expect(mountedRowKeys(view.container)).toContain('m-101')

    // 对照：触发器注入（status completed）不回底
    act(() => {
      scroller.setScrollTop(3000)
      scroller.fireScroll()
      vi.advanceTimersByTime(60)
    })
    const before = mountedRowKeys(view.container)
    view.rerender(
      withVirtuosoMock(
        <MessageList
          {...baseProps}
          messages={[...messages, makeMessage(101, { role: 'user', status: 'sending' }), makeMessage(102, { role: 'user', status: 'completed' })]}
          tabId="follow-tab"
        />,
      ),
    )
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20)
    })
    expect(mountedRowKeys(view.container)).toEqual(before)
  })
})

function screenQueryButton(container: HTMLElement): boolean {
  return container.querySelector('[data-testid="message-list-scroll-to-bottom"]') !== null
}
