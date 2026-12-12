// @feature: FP-T12 前端连接层/渲染链路 | @ci: frontend-test
/**
 * 长会话（5000 条）消息列表渲染测试（内存封顶 20000 + 渲染窗口化配套）
 *
 * 数据层封顶提到 20000 后（原 2000 触发即关闸已废除），单管道内存桶可容纳
 * 5000+ 条消息——本测试证明该规模下 MessageList 可完整渲染、消息不丢不重、
 * 挂载面收窄到虚拟化窗口（react-virtuoso：窗口外行不挂载，渲染负载与可视
 * 窗口成正比而非总条数），并留痕挂载/追加重渲耗时（jsdom 数字仅供横向对比，
 * 真机读数由 FP-MSGLIST-VIRT 刀 3 bench 承担）。
 */
import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { toRenderableMessages } from '@/utils/messageDisplay'
import { MessageList } from '../MessageList'
import {
  flushVirtuosoPin,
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
    sessionId: 'sess-long',
    sequence: seq,
    role: seq % 2 ? 'user' : 'assistant',
    content: `消息 ${seq}`,
    timestamp: new Date(Date.now() + seq * 1000).toISOString(),
    status: 'completed',
  } as Message
}

const baseProps: ExtendedMessageListProps = {
  messages: [],
  className: '',
}

describe('MessageList 长会话（5000 条）', () => {
  it('5000 条窗口挂载：挂载行 ≤ 窗口上限、数据面全集不丢不重，追加重渲可承受', async () => {
    const messages = Array.from({ length: 5000 }, (_, i) => makeMessage(i + 1))
    const t0 = performance.now()
    const { container, rerender } = render(
      withVirtuosoMock(<MessageList {...baseProps} messages={messages} />),
    )
    await flushVirtuosoPin()
    const mountMs = performance.now() - t0

    // 挂载面（FP-MSGLIST-VIRT AC-1）：视口外消息行不进 DOM，窗口 = 可视 + overscan
    const wrappers = container.querySelectorAll('[data-msg-id]')
    expect(wrappers.length).toBeGreaterThan(0)
    expect(wrappers.length).toBeLessThanOrEqual(VIRTUOSO_WINDOW_ROWS)
    // 窗口钉最新消息（首载钉底）
    expect(wrappers[wrappers.length - 1].getAttribute('data-msg-id')).toBe('m-5000')

    // 数据面不丢不重：displayMessages 全集（排序/合并/过滤语义不变；
    // 交替 role 零合并，merge/过滤不得吞掉独立 user/assistant 轮次）
    const rendered = toRenderableMessages(messages)
    expect(rendered).toHaveLength(5000)
    expect(new Set(rendered.map((m) => m.id)).size).toBe(5000)

    // 追加一条新消息（模拟长会话持续对话的单次重渲负载）
    const t1 = performance.now()
    rerender(withVirtuosoMock(<MessageList {...baseProps} messages={[...messages, makeMessage(5001)]} />))
    await flushVirtuosoPin()
    const rerenderMs = performance.now() - t1
    // 窗口仍是窗口 + 钉到新尾行
    expect(container.querySelectorAll('[data-msg-id]').length).toBeLessThanOrEqual(VIRTUOSO_WINDOW_ROWS)
    expect(screen.getByTestId('message-item-m-5001')).toBeInTheDocument()

    // 耗时留痕（jsdom 无布局引擎，数字供横向对比；不设紧阈值防 CI 抖动）
    console.info(
      `[MessageList.longSession] 5000 条 mount=${mountMs.toFixed(0)}ms, 追加1条重渲=${rerenderMs.toFixed(0)}ms`,
    )
    // 宽上界防退化（超 30s 说明渲染复杂度失控）
    expect(mountMs).toBeLessThan(30_000)
    expect(rerenderMs).toBeLessThan(30_000)
  })
})
