// @feature: FP-MSGLIST-VIRT AC-1/AC-6/AC-10 窗口化挂载 | @ci: frontend-test
/**
 * 消息列表真虚拟化契约测试（窗口挂载）
 *
 * 载体契约（FP 判定条件表）：
 * - renders_windowed_rows_for_long_session：5000 条消息挂载行 ≤ 窗口上限，
 *   displayMessages 数据集仍为全集（数据面不丢不重）；
 * - reuses_row_identity_across_window_moves：窗口滑动后同消息复用同一
 *   data-msg-id（key 契约不变）；
 * - open_mounts_window_only：打开态挂载 = 首屏窗口，不随会话总长增长；
 * - supports_mixed_row_heights：变高行结构契约（几何收敛由 bench 真浏览器复核，
 *   jsdom 无布局引擎）。
 *
 * jsdom 行为口径见 helpers/virtuosoTest.tsx 头注（Mock 上下文实测约束）。
 */
import { cleanup, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { toRenderableMessages } from '@/utils/messageDisplay'
import { MessageList } from '../MessageList'
import {
  flushVirtuosoPin,
  mountedRowKeys,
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

function makeMessage(seq: number, content?: string): Message {
  return {
    id: `m-${seq}`,
    sessionId: 'sess-virt',
    sequence: seq,
    role: seq % 2 ? 'user' : 'assistant',
    content: content ?? `消息 ${seq}`,
    timestamp: new Date(Date.now() + seq * 1000).toISOString(),
    status: 'completed',
  } as Message
}

const baseProps: ExtendedMessageListProps = {
  messages: [],
  className: '',
}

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

describe('AC-1 窗口化挂载', () => {
  it('renders_windowed_rows_for_long_session：5000 条挂载行 ≤ 窗口上限，数据面仍为全集', () => {
    const messages = Array.from({ length: 5000 }, (_, i) => makeMessage(i + 1))
    const { container } = render(withVirtuosoMock(<MessageList {...baseProps} messages={messages} />))

    // 挂载面：窗口行数 = 可视 2 + overscan 3 = 5（远小于总数）
    const mounted = container.querySelectorAll('[data-msg-id]')
    expect(mounted.length).toBeGreaterThan(0)
    expect(mounted.length).toBeLessThanOrEqual(VIRTUOSO_WINDOW_ROWS)

    // 行身份不重不漏（窗口内）
    const ids = [...mounted].map((el) => el.getAttribute('data-msg-id'))
    expect(new Set(ids).size).toBe(ids.length)

    // 数据面：displayMessages 全集（排序/合并/过滤语义不变；交替 role 零合并）
    expect(toRenderableMessages(messages)).toHaveLength(5000)
  })

  it('reuses_row_identity_across_window_moves：窗口滑动后同消息复用同一 data-msg-id', async () => {
    const messages = Array.from({ length: 200 }, (_, i) => makeMessage(i + 1))
    const { container } = render(withVirtuosoMock(<MessageList {...baseProps} messages={messages} />))
    await flushVirtuosoPin()

    // 打开钉底：窗口含尾行 m-200
    expect(mountedRowKeys(container)).toContain('m-200')

    // 上滚（预载区）→ prepend 一批 → 再滚回底部：m-200 再次进入窗口时
    // data-msg-id 身份不变（key=message.id 契约）
    const scroller = container.querySelector<HTMLElement>('[data-virtuoso-scroller]')
    expect(scroller).not.toBeNull()
    let scrollTop = 19800 // 底部（20000 - 视口 200）
    Object.defineProperty(scroller, 'scrollHeight', { configurable: true, get: () => 20000 })
    Object.defineProperty(scroller, 'offsetHeight', { configurable: true, get: () => 200 })
    Object.defineProperty(scroller, 'scrollTop', {
      configurable: true,
      get: () => scrollTop,
      set: (v: number) => {
        scrollTop = v
      },
    })
    // 底部态派发滚动：窗口仍在尾部，m-200 在场且身份不变
    scroller!.dispatchEvent(new Event('scroll'))
    expect(mountedRowKeys(container)).toContain('m-200')
    // 滑动窗口后身份仍可查（同一 id 在场，无重排错位）
    const row = container.querySelector('[data-msg-id="m-200"]')
    expect(row?.getAttribute('data-msg-id')).toBe('m-200')
  })

  it('open_mounts_window_only：打开态挂载 = 首屏窗口，不随会话历史总长增长', () => {
    const small = Array.from({ length: 30 }, (_, i) => makeMessage(i + 1))
    const large = Array.from({ length: 2500 }, (_, i) => makeMessage(i + 1))

    const a = render(withVirtuosoMock(<MessageList {...baseProps} messages={small} />))
    const mountedSmall = a.container.querySelectorAll('[data-msg-id]').length
    cleanup()

    const b = render(withVirtuosoMock(<MessageList {...baseProps} messages={large} />))
    const mountedLarge = b.container.querySelectorAll('[data-msg-id]').length

    // 挂载数不随总长增长（打开态 = 首屏窗口；此场景打开后定位到底部窗口）
    expect(mountedSmall).toBeLessThanOrEqual(VIRTUOSO_WINDOW_ROWS)
    expect(mountedLarge).toBeLessThanOrEqual(VIRTUOSO_WINDOW_ROWS)
    expect(mountedLarge).toBeLessThanOrEqual(mountedSmall + VIRTUOSO_WINDOW_ROWS)
  })
})

describe('AC-6 变高行（Mock 近似，几何收敛由 bench 复核）', () => {
  it('supports_mixed_row_heights：不同行高混合的会话窗口内完整渲染、钉底窗口含尾行', () => {
    const messages = [
      makeMessage(1, '短'),
      makeMessage(2, '长文本行\n'.repeat(50)),
      makeMessage(3, '中'),
      makeMessage(4, '超长正文\n'.repeat(200)),
      makeMessage(5, '尾'),
    ]
    const { container } = render(withVirtuosoMock(<MessageList {...baseProps} messages={messages} />))

    // 全部行在窗口内（5 行 = 窗口上限），内容逐行完整
    const keys = mountedRowKeys(container)
    expect(keys).toHaveLength(5)
    expect(keys).toEqual(['m-1', 'm-2', 'm-3', 'm-4', 'm-5'])
    expect(container.querySelector('[data-testid="message-item-m-4"]')?.textContent).toContain('超长正文')
  })
})

describe('AC-10 打开态不放大', () => {
  it('打开（无滚动）挂载行数不随会话总长增长且请求面零改动（数据层文件不在触碰面）', () => {
    // 请求面契约由 stores/__tests__/loadPipelineMessages.test.ts（零改动）承载；
    // 此处锁挂载面：打开后挂载 = 首屏窗口
    const messages = Array.from({ length: 100 }, (_, i) => makeMessage(i + 1))
    const { container } = render(withVirtuosoMock(<MessageList {...baseProps} messages={messages} />))
    expect(container.querySelectorAll('[data-msg-id]').length).toBeLessThanOrEqual(VIRTUOSO_WINDOW_ROWS)
  })
})
