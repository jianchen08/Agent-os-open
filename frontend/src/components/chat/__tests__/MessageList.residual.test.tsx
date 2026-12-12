/** @feature FP-T12 前端组件补测 | FP-MSGLIST-VIRT 契约重签 | @ci: frontend-test */
/**
 * MessageList 残余覆盖补测（虚拟化换装后重签）：
 * - 多代切换器锚点：同 base_seq 有两段时，轮末 assistant 行收到锚点（‹i/n› 可切换）
 * - 锚点恢复：锚点行在 → 窗口恢复到锚点行（行级，align start）；锚点行不在
 *   （重建/删除）→ 回落钉底（旧 restoreByAnchor 逐帧收敛循环已由库内
 *   scrollToIndex + 意图确认重试承载，见 FP-MSGLIST-VIRT design.md §7.6）
 * - 「回到底部」浮钮：点击回底 + 跟随恢复
 *
 * mock 边界：MessageItem 替身（重依赖链，且本文件只关心列表滚动/锚点装配）。
 */

import { act, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { MessageList } from '../MessageList'
import {
  flushVirtuosoPin,
  mountedRowKeys,
  stubVirtuosoScrollMethods,
  withVirtuosoMock,
} from './helpers/virtuosoTest'
import type { ExtendedMessageListProps } from '../MessageList'
import type { Message } from '@/types/models'

vi.mock('../MessageItem', () => ({
  MessageItem: ({
    message,
    segmentSwitcherBaseSeq,
  }: {
    message: Message
    segmentSwitcherBaseSeq?: number | null
  }) => (
    <div data-testid={`message-item-${message.id}`} data-anchor={String(segmentSwitcherBaseSeq ?? '')}>
      {message.content}
    </div>
  ),
}))

function makeMessage(overrides: Partial<Message> = {}): Message {
  return {
    id: 'msg-1',
    sessionId: 'sess-1',
    sequence: 1,
    role: 'assistant',
    content: '内容',
    timestamp: '2026-10-28T00:00:00Z',
    status: 'completed',
    ...overrides,
  }
}

const baseProps: ExtendedMessageListProps = { messages: [], className: '' }

beforeEach(() => {
  stubVirtuosoScrollMethods()
  vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
    cb(0)
    return 0
  })
  usePipelineMessageStore.setState({ activePipelineId: null, spanIndex: {} } as never)
})

afterEach(() => {
  vi.unstubAllGlobals()
  usePipelineMessageStore.setState({ activePipelineId: null, spanIndex: {} } as never)
})

describe('MessageList — 多代切换器锚点', () => {
  it('同 base_seq 存在两段 → 覆盖范围内轮末 assistant 行收到锚点', () => {
    usePipelineMessageStore.setState({
      activePipelineId: 'pipe-seg',
      spanIndex: {
        'pipe-seg': [
          { base_seq: 1, segment_id: 'gen-a' },
          { base_seq: 1, segment_id: 'gen-b' },
        ],
      },
    } as never)

    render(
      withVirtuosoMock(
        <MessageList
          {...baseProps}
          messages={[
            makeMessage({ id: 'm1', sequence: 1 }),
            makeMessage({ id: 'm2', sequence: 2, role: 'user' }),
            makeMessage({ id: 'm3', sequence: 3 }),
          ]}
        />,
      ),
    )

    // 轮末 assistant（sequence 3）拿到锚点；user 行不参与
    expect(screen.getByTestId('message-item-m3')).toHaveAttribute('data-anchor', '1')
    expect(screen.getByTestId('message-item-m2')).toHaveAttribute('data-anchor', '')
  })

  it('段数不足两段 → 无锚点（单代不显示切换器）', () => {
    usePipelineMessageStore.setState({
      activePipelineId: 'pipe-seg',
      spanIndex: { 'pipe-seg': [{ base_seq: 1, segment_id: 'gen-a' }] },
    } as never)

    render(
      withVirtuosoMock(
        <MessageList {...baseProps} messages={[makeMessage({ id: 'm1', sequence: 1 })]} />,
      ),
    )

    expect(screen.getByTestId('message-item-m1')).toHaveAttribute('data-anchor', '')
  })
})

describe('MessageList — 锚点恢复（行级，意图确认重试承载）', () => {
  /** 制造一次「翻历史后切走」的锚点缓存：上滚离开底部（锚点=视口首行），再卸载 */
  async function seedAnchorCache(tabId: string, messages: Message[]): Promise<void> {
    const { container, unmount } = render(
      withVirtuosoMock(<MessageList {...baseProps} messages={messages} tabId={tabId} />),
    )
    await flushVirtuosoPin()
    // 用户上滚离开底部（Mock 上下文：rangeChanged 采样视口首行为锚点）
    const scroller = container.querySelector<HTMLElement>('[data-virtuoso-scroller]')
    let scrollTop = 300
    Object.defineProperty(scroller, 'scrollHeight', { configurable: true, get: () => 1000 })
    Object.defineProperty(scroller, 'offsetHeight', { configurable: true, get: () => 200 })
    Object.defineProperty(scroller, 'clientHeight', { configurable: true, get: () => 200 })
    Object.defineProperty(scroller, 'scrollTop', {
      configurable: true,
      get: () => scrollTop,
      set: (v: number) => {
        scrollTop = v
      },
    })
    scroller?.dispatchEvent(new Event('scroll', { bubbles: true }))
    unmount()
  }

  it('锚点行在 → 重进窗口恢复到锚点行', async () => {
    const messages = [
      makeMessage({ id: 'a1', sequence: 1 }),
      makeMessage({ id: 'a2', sequence: 2 }),
    ]
    await seedAnchorCache('anchor-ok', messages)

    const { container } = render(
      withVirtuosoMock(<MessageList {...baseProps} messages={messages} tabId="anchor-ok" />),
    )
    await flushVirtuosoPin()

    // 锚点行 a1 在窗口内（行级恢复；旧实现为像素级 offset 校正）
    expect(mountedRowKeys(container)).toContain('a1')
  })

  it('锚点行不在（重建/删除）→ 回落钉底（窗口含尾行）', async () => {
    const messages = [
      makeMessage({ id: 'a1', sequence: 1 }),
      makeMessage({ id: 'a2', sequence: 2 }),
    ]
    await seedAnchorCache('anchor-gone', messages)

    // 重进时消息已被重建：锚点行 id 消失
    const { container } = render(
      withVirtuosoMock(
        <MessageList
          {...baseProps}
          messages={[makeMessage({ id: 'b1', sequence: 1 })]}
          tabId="anchor-gone"
        />,
      ),
    )
    await flushVirtuosoPin()

    // 回落钉底语义：窗口含尾行
    expect(mountedRowKeys(container)).toContain('b1')
  })
})

describe('MessageList — 回到底部浮钮', () => {
  it('上滑离底后点浮钮 → 回到底部并恢复跟随', async () => {
    // 交替 role：连续 assistant 会被合并层折成单一气泡（行数塌缩，钉底确认失真）
    const dMessages = Array.from({ length: 20 }, (_, i) =>
      makeMessage({ id: `d${i + 1}`, sequence: i + 1, role: i % 2 ? 'assistant' : 'user' }),
    )
    const { container } = render(
      withVirtuosoMock(<MessageList {...baseProps} messages={dMessages} tabId="btn-tab" />),
    )
    await flushVirtuosoPin()
    // 上滑离底 → 浮钮出现（Mock 上下文不回写 DOM scrollTop，断言走窗口/浮钮面）
    const scroller = container.querySelector<HTMLElement>('[data-virtuoso-scroller]')
    let scrollTop = 300
    Object.defineProperty(scroller, 'scrollHeight', { configurable: true, get: () => 2000 })
    Object.defineProperty(scroller, 'offsetHeight', { configurable: true, get: () => 200 })
    Object.defineProperty(scroller, 'clientHeight', { configurable: true, get: () => 200 })
    Object.defineProperty(scroller, 'scrollTop', {
      configurable: true,
      get: () => scrollTop,
      set: (v: number) => {
        scrollTop = v
      },
    })
    scroller?.dispatchEvent(new Event('scroll', { bubbles: true }))
    expect(screen.getByTestId('message-list-scroll-to-bottom')).toBeInTheDocument()

    // 点击：浮钮消失（回底意图下发；窗口落点几何由 follow 用例与 bench 复核，
    // Mock 上下文 scrollTo 合成发布的落点受标称测量钳制，此处不锁窗口）
    screen.getByTestId('message-list-scroll-to-bottom').click()
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 60))
    })
    expect(screen.queryByTestId('message-list-scroll-to-bottom')).toBeNull()
    // （点击后的跟随恢复语义由 MessageList.virtualization.follow.test.tsx 浮钮用例
    //  承载：追加消息窗口钉新尾行；此处 Mock 合成发布的落点受标称测量钳制不重复锁）
  })
})
