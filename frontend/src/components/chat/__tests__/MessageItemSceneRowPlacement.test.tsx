// @feature: FP-0.2.工具尾活性 工具尾部活性指示 | @ci: frontend-test
/**
 * 任务现场入口与消息操作组同行（用户需求 2026-11-22：任务现场按钮与气泡下的
 * 复制按钮排在同一行）。
 *
 * 断行为（三条不可省）：
 * - scene-status-entry 与复制按钮、消息时间戳共享同一个行容器（metaRow）= 同行；
 * - 入口不再在气泡盒（data-bubble）内部——旧「气泡内独立状态行」形态退役；
 * - 最后一条 AI 气泡的入口在场（taskId 传入即渲染，终态任务同样可达现场）。
 * MessageActions 用轻桩替身：本测试锚定 MessageItem 的布局归属，不测其内部。
 */
import { screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { renderWithProviders } from '@/test/renderWithProviders'
import { MessageItem } from '../MessageItem'
import type { TextPart } from '@/types/messageParts'
import type { Message } from '@/types/models'

vi.mock('@/components/chat/LobeChatMarkdown', async () => (await import('./helpers/messageItemMocks')).lobeMarkdownStubMock())
vi.mock('@/stores/sessionStore', async () => (await import('./helpers/messageItemMocks')).sessionStoreActiveMock())

// 可变 store 桩（与 ToolTail 测试同款）
const pendingInteractions: Array<Record<string, unknown>> = []
vi.mock('@/stores/interactionStore', () => ({
  useInteractionStore: (sel: (s: { pendingInteractions: unknown[] }) => unknown) =>
    sel({ pendingInteractions }),
}))

vi.mock('@/hooks/queries/useAgentsQuery', () => ({
  useAgentsQuery: () => ({ data: [] }),
}))
vi.mock('@/services/errorReporting', async () => (await import('./helpers/messageItemMocks')).errorReportingMock())
vi.mock('@/services/fileLoaderRegistry', async () => (await import('./helpers/messageItemMocks')).attachmentOpenerMock())
// 片段渲染桩掉：布局断言不依赖片段本体
vi.mock('@/components/chat/MessageContentRenderer', () => ({ default: () => null }))
// MessageActions 轻桩：只提供「复制」按钮锚点，保持真实 DOM 结构（无 hover 门控组）
vi.mock('@/components/chat/MessageActions', () => ({
  MessageActions: () => (
    <button type="button" title="复制" aria-label="复制">
      复制
    </button>
  ),
}))

function makeMessage(overrides: Partial<Message> = {}): Message {
  return {
    id: 'm-1',
    sessionId: 'session-1',
    sequence: 1,
    role: 'assistant',
    content: '你好',
    timestamp: new Date().toISOString(),
    parentId: null,
    status: 'completed',
    parts: [{ type: 'text', content: '你好', state: 'done' } as TextPart],
    ...overrides,
  } as Message
}

/** 从节点向上找「同时包含 a 与 b 的最近祖先」（jsdom 无 CSS 排版，同行 = 同行容器） */
function nearestRowContaining(a: Element, b: Element): Element | null {
  let row: Element | null = a.parentElement
  while (row && !(row.contains(b) && row.contains(a))) row = row.parentElement
  return row
}

/** 节点是否位于气泡盒（data-bubble）内部 */
function insideBubble(el: Element): boolean {
  let n: Element | null = el
  while (n) {
    if (n.getAttribute('data-bubble')) return true
    n = n.parentElement
  }
  return false
}

describe('任务现场入口与消息操作组同行', () => {
  it('scene-status-entry 与复制按钮、时间戳共享同一行容器（metaRow）', () => {
    renderWithProviders(
      <MessageItem message={makeMessage()} isLast isGenerating={false} taskId="pipe-1" />,
    )
    const entry = screen.getByTestId('scene-status-entry')
    const copy = screen.getByTitle('复制')
    const time = screen.getByTestId('message-time')

    const row = nearestRowContaining(entry, copy)
    expect(row).not.toBeNull()
    // 同行容器必须是行级容器（metaRow）：其内部不含气泡盒——若入口仍在气泡内，
    // 最近公共祖先会一路走到包含气泡的消息根节点，此断言即失败
    expect(row!.querySelector('[data-bubble]')).toBeNull()
    expect(row!.contains(time)).toBe(true)
  })

  it('入口不在气泡盒内部（旧「气泡内独立状态行」形态退役）', () => {
    renderWithProviders(
      <MessageItem message={makeMessage()} isLast isGenerating={false} taskId="pipe-1" />,
    )
    expect(insideBubble(screen.getByTestId('scene-status-entry'))).toBe(false)
  })

  it('非最后消息不渲染现场入口（不抢历史消息版面）', () => {
    renderWithProviders(
      <MessageItem message={makeMessage()} isLast={false} isGenerating={false} taskId="pipe-1" />,
    )
    expect(screen.queryByTestId('scene-status-entry')).toBeNull()
  })

  it('状态行容器不带纵向位移（与复制/重试按钮同一水平线；像素级由浏览器截图复核）', () => {
    renderWithProviders(
      <MessageItem message={makeMessage()} isLast isGenerating={false} taskId="pipe-1" />,
    )
    const entry = screen.getByTestId('scene-status-entry')
    const rowRoot = entry.closest('[data-testid="task-scene-status-row"]')
    expect(rowRoot).not.toBeNull()
    // 独立行时代的 mt-2 已退役：状态行与操作按钮垂直居中同行，不再整体下坠
    expect(rowRoot!.className).not.toMatch(/(^|\s)mt-/)
  })
})
