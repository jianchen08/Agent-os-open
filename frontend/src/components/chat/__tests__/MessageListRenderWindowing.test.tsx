// @feature: FP-T12 前端连接层/渲染链路 | @ci: frontend-test
/**
 * 消息流渲染窗口化契约测试（FP-MSGLIST-VIRT 终版：真虚拟化窗口挂载）
 *
 * 原方案（content-visibility:auto 视口外跳布局/绘制、DOM 保留）已退役：
 * react-virtuoso 换装后窗口外行整行不挂载（渲染负载与可视窗口成正比的
 * 强口径），滚动跟随/锚点恢复/定位跳转语义由虚拟化四件套保持（见
 * MessageList.virtualization*.test.tsx）。本文件保留窗口内挂载完整性与
 * 内容渲染两项契约。
 */
import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { MessageList } from '../MessageList'
import { withVirtuosoMock } from './helpers/virtuosoTest'
import type { ExtendedMessageListProps } from '../MessageList'
import type { Message } from '@/types/models'

vi.mock('../MessageItem', () => ({
  MessageItem: ({ message }: { message: Message }) => (
    <div data-testid={`message-item-${message.id}`}>{message.content}</div>
  ),
}))

function makeMessage(overrides: Partial<Message> = {}): Message {
  return {
    id: 'msg-1',
    sessionId: 'sess-1',
    sequence: 1,
    role: 'user',
    content: '内容',
    timestamp: new Date().toISOString(),
    status: 'completed',
    ...overrides,
  }
}

const baseProps: ExtendedMessageListProps = {
  messages: [],
  className: '',
}

describe('消息流渲染窗口化', () => {
  it('窗口内消息行全部挂载（虚拟化窗口挂载契约：小数据集 ⊆ 窗口）', () => {
    const messages = [
      makeMessage({ id: 'm1', sequence: 1 }),
      makeMessage({ id: 'm2', sequence: 2, role: 'assistant' }),
      makeMessage({ id: 'm3', sequence: 3 }),
    ]
    const { container } = render(withVirtuosoMock(<MessageList {...baseProps} messages={messages} />))

    // FP-MSGLIST-VIRT：挂载面收窄到窗口（content-visibility 方案已整体退役，
    // 离屏行卸载契约见 MessageList.virtualization.test.tsx）
    const wrappers = container.querySelectorAll('[data-msg-id]')
    expect(wrappers).toHaveLength(3)
    for (const w of wrappers) {
      expect(w.querySelector('[data-testid^="message-item-"]')).not.toBeNull()
    }
  })

  it('窗口化不影响消息内容渲染', () => {
    const messages = [
      makeMessage({ id: 'm1', sequence: 1, content: '第一条' }),
      makeMessage({ id: 'm2', sequence: 2, content: '第二条', role: 'assistant' }),
    ]
    render(withVirtuosoMock(<MessageList {...baseProps} messages={messages} />))
    expect(screen.getByTestId('message-item-m1')).toBeInTheDocument()
    expect(screen.getByTestId('message-item-m2')).toBeInTheDocument()
  })
})
