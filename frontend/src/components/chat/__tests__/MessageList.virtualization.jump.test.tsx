// @feature: FP-MSGLIST-VIRT AC-4 定位跳转 | @ci: frontend-test
/**
 * jumpTarget 定位（sequence → 居中 + 高亮 + 停跟随 + 一次性消费）
 *
 * 载体契约：
 * - jumps_to_sequence_centered_and_stops_following：目标行进入视口居中、携带
 *   高亮、跟随置否、onJumpConsumed 一次；
 * - jumps_to_row_outside_mounted_window：目标行远在挂载窗口外仍可达
 *   （库 scrollToIndex 原生承载）；
 * - 未命中（sequence 未在已加载消息中）不消费——翻页拉取后重试（MessageList
 *   语义原样，此处复验）。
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

function makeMessage(seq: number): Message {
  return {
    id: `m-${seq}`,
    sessionId: 'sess-jump',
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

describe('AC-4 定位跳转', () => {
  it('jumps_to_sequence_centered_and_stops_following：目标行入窗、高亮、停跟随、一次消费', async () => {
    const messages = Array.from({ length: 100 }, (_, i) => makeMessage(i + 1))
    const onJumpConsumed = vi.fn()
    const view = render(
      withVirtuosoMock(
        <MessageList {...baseProps} messages={messages} tabId="jump-tab" />,
      ),
    )
    await flushVirtuosoPin()
    const scroller = mockVirtuosoScroller(view.container, () => 10000)

    // 注入跳转目标（sequence 50）
    view.rerender(
      withVirtuosoMock(
        <MessageList
          {...baseProps}
          messages={messages}
          tabId="jump-tab"
          jumpTarget={{ sequence: 50 }}
          onJumpConsumed={onJumpConsumed}
        />,
      ),
    )
    // 冲刷跳转重试链（setTimeout(0) 节拍）
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 10))
    })

    // 目标行进入窗口 + 高亮标记 + 一次性消费
    const keys = mountedRowKeys(view.container)
    expect(keys).toContain('m-50')
    const row = view.container.querySelector('[data-msg-id="m-50"]')
    expect(row?.className).toContain('message-jump-highlight')
    expect(onJumpConsumed).toHaveBeenCalledTimes(1)

    // 停跟随：跳转后追加消息不把视图拽回底部
    view.rerender(
      withVirtuosoMock(
        <MessageList
          {...baseProps}
          messages={[...messages, makeMessage(101)]}
          tabId="jump-tab"
        />,
      ),
    )
    // 60ms 冲刷：追加引发的 atBottomStateChange 走 50ms 防抖
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 60))
    })
    expect(mountedRowKeys(view.container)).toContain('m-50')
    expect(mountedRowKeys(view.container)).not.toContain('m-101')

    // 浮钮随停跟随出现（不在底部）
    expect(view.container.querySelector('[data-testid="message-list-scroll-to-bottom"]')).not.toBeNull()
    void scroller
  })

  it('jumps_to_row_outside_mounted_window：窗口外目标仍可达', async () => {
    const messages = Array.from({ length: 3000 }, (_, i) => makeMessage(i + 1))
    const onJumpConsumed = vi.fn()
    const view = render(
      withVirtuosoMock(
        <MessageList
          {...baseProps}
          messages={messages}
          tabId="jump-far-tab"
          jumpTarget={{ sequence: 2500 }}
          onJumpConsumed={onJumpConsumed}
        />,
      ),
    )
    await flushVirtuosoPin()
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 10))
    })

    // 远窗口目标行按需挂载进窗口并消费
    const keys = mountedRowKeys(view.container)
    expect(keys).toContain('m-2500')
    expect(onJumpConsumed).toHaveBeenCalledTimes(1)
  })

  it('未命中已加载消息：不滚动、不消费（留待翻页后重试）', async () => {
    const messages = [makeMessage(1)]
    const onJumpConsumed = vi.fn()
    const view = render(
      withVirtuosoMock(
        <MessageList
          {...baseProps}
          messages={messages}
          tabId="jump-miss-tab"
          jumpTarget={{ sequence: 999 }}
          onJumpConsumed={onJumpConsumed}
        />,
      ),
    )
    await flushVirtuosoPin()
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 10))
    })

    expect(onJumpConsumed).not.toHaveBeenCalled()
    // 窗口仍在钉底位置（含尾行 m-1）
    expect(mountedRowKeys(view.container)).toContain('m-1')
  })
})
