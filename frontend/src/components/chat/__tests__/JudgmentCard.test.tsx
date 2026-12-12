/** @feature FP-INTERACT 交互能力 | @vision V2 全能闭环 | @ci frontend-test */
/**
 * JudgmentCard.test.tsx — FP-INTERACT AC-2/AC-3/AC-6 载体
 *
 * AC-2 判断页结构：判断页含需求描述、判定条件、产物三区，由摘要卡展开进入。
 * AC-3 原文可见：判断页展示需求描述原文且无折叠入口（展开即见，无二次点击）。
 * AC-6 队列不遮上下文：needs_human 队列呈现为模态框/浮窗，断言非整页形态。
 */

import { QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, within } from '@testing-library/react'
import React from 'react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { InteractionCard } from '@/components/chat/InteractionCard'
import { JudgmentMaterialsPage as JudgmentCard } from '@/components/chat/InteractionMaterials'
import { SchemaFullscreenHost } from '@/components/schema/SchemaFullscreenHost'
import { queryClient } from '@/services/query/queryClient'
import { useInteractionStore } from '@/stores/interactionStore'
import type { WidgetDeclaration } from '@/services/schema/ContributionRegistry'
import type { PendingInteraction } from '@/stores/interactionStore'

vi.mock('lucide-react', () => new Proxy({}, { get: () => () => null }))

vi.mock('@/components/shared/markdown/MarkdownRenderer', () => ({
  MarkdownRenderer: ({ content }: { content: string }) => (
    <div data-testid="markdown-renderer">{content}</div>
  ),
}))

const handlers = new Map<string, (raw: Record<string, unknown>) => void>()
vi.mock('@/services/websocket/GlobalWebSocket', () => ({
  globalWS: {
    subscribe: vi.fn((event: string, handler: (raw: Record<string, unknown>) => void) => {
      handlers.set(event, handler)
    }),
    unsubscribe: vi.fn((event: string) => {
      handlers.delete(event)
    }),
    sendInteractionResponse: vi.fn(),
    sendApproval: vi.fn(),
  },
}))

vi.mock('@/services/api/client', () => {
  const get = vi.fn(() => Promise.resolve({ data: { pipelines: [] } }))
  return { default: { get }, apiClient: { get } }
})

const REQ_TEXT = '需求描述原文：章节须衔接第一章伏笔且无时间线断裂——此句为原文本身，不得转述'
const CRITERIA_TEXT = '判定条件：AC-2 三区齐备且原文不可折叠'

function makeInteraction(
  overrides: Partial<PendingInteraction> = {},
): PendingInteraction {
  return {
    requestId: 'req-judge',
    mode: 'conversation',
    title: '判断卡: 第二章验收',
    description: REQ_TEXT,
    judgmentCriteria: CRITERIA_TEXT,
    artifacts: [
      { kind: 'file', label: '第二章草稿', target: 'docs/novel/ch02.md' },
      { kind: 'screenshot', label: '运行截图', target: 'shots/app.png', reason: '构建失败' },
    ],
    threadId: 'thread-1',
    tabId: 'tab-1',
    agentId: 'agent-1',
    timestamp: new Date().toISOString(),
    status: 'pending',
    ...overrides,
  }
}

function renderSummaryCard(interaction: PendingInteraction) {
  render(<InteractionCard interaction={interaction} onOpenArtifact={vi.fn()} />)
}

describe('AC-2 判断页结构（摘要卡 → 展开判断页）', () => {
  it('摘要卡默认收起判断页；点击展开入口后判断页三区齐备', () => {
    renderSummaryCard(makeInteraction())

    // 摘要卡（双层结构外层）：默认无判断页
    expect(screen.queryByTestId('judgment-page')).not.toBeInTheDocument()
    expect(screen.getByTestId('judgment-toggle')).toBeInTheDocument()

    // 展开进入判断页：三区一页看全
    fireEvent.click(screen.getByTestId('judgment-toggle'))
    const page = screen.getByTestId('judgment-page')
    expect(within(page).getByTestId('judgment-requirement')).toBeInTheDocument()
    expect(within(page).getByTestId('judgment-criteria')).toBeInTheDocument()
    expect(within(page).getByTestId('judgment-page-artifacts')).toBeInTheDocument()

    // 展开后再次点击收起（双层可往返）
    fireEvent.click(screen.getByTestId('judgment-toggle'))
    expect(screen.queryByTestId('judgment-page')).not.toBeInTheDocument()
  })

  it('只有判定条件无产物（或反之）同样可展开：三区按声明呈现', () => {
    renderSummaryCard(makeInteraction({ artifacts: undefined }))
    fireEvent.click(screen.getByTestId('judgment-toggle'))
    const page = screen.getByTestId('judgment-page')
    expect(within(page).getByTestId('judgment-requirement')).toBeInTheDocument()
    expect(within(page).getByTestId('judgment-criteria')).toBeInTheDocument()
    expect(within(page).queryByTestId('judgment-page-artifacts')).not.toBeInTheDocument()
  })
})

describe('AC-3 原文可见（不可折叠）', () => {
  it('shows_requirement_text：判断页展示需求描述原文', () => {
    render(<JudgmentCard interaction={makeInteraction()} />)
    const page = screen.getByTestId('judgment-page')
    expect(within(page).getByText(REQ_TEXT)).toBeInTheDocument()
    expect(within(page).getByText(CRITERIA_TEXT)).toBeInTheDocument()
  })

  it('无折叠入口：需求原文区展开即见，区域内无任何折叠/展开按钮', () => {
    renderSummaryCard(makeInteraction())
    fireEvent.click(screen.getByTestId('judgment-toggle'))
    const reqZone = screen.getByTestId('judgment-requirement')
    // 原文区内不允许出现折叠入口（不可折叠契约：展开即见，无二次点击）
    expect(within(reqZone).queryAllByRole('button')).toHaveLength(0)
  })

  it('原文不因展开状态丢失：收起判断页再展开，原文逐字一致', () => {
    renderSummaryCard(makeInteraction())
    fireEvent.click(screen.getByTestId('judgment-toggle'))
    fireEvent.click(screen.getByTestId('judgment-toggle'))
    fireEvent.click(screen.getByTestId('judgment-toggle'))
    const page = screen.getByTestId('judgment-page')
    expect(within(page).getByText(REQ_TEXT)).toBeInTheDocument()
  })
})

describe('AC-6 queue_is_modal（队列不遮上下文）', () => {
  const approvalDecl: WidgetDeclaration = {
    id: 'approval_panel',
    type: 'review_document',
    space: 'fullscreen',
    trigger: 'on_event:approval.created',
    props: {},
  }

  beforeEach(() => {
    handlers.clear()
    queryClient.clear()
    useInteractionStore.setState({ pendingInteractions: [] })
  })

  function renderHost(ui: React.ReactElement) {
    return render(
      <MemoryRouter>
        <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>
      </MemoryRouter>,
    )
  }

  it('queue_is_modal：needs_human 队列为浮窗形态，非整页', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)

    const handler = handlers.get('approval.created')
    expect(handler).toBeTruthy()
    const { act } = await import('@testing-library/react')
    act(() =>
      handler!({
        request_id: 'req-queue',
        title: '待决策审批',
        options: [{ id: 'a', label: '批准' }],
        mode: 'choice',
      }),
    )

    // 队列面板出现（浮窗容器）
    const panel = await screen.findByTestId('queue-floating-panel')
    expect(panel).toBeInTheDocument()

    // 非整页契约（jsdom 可判定形态）：浮窗尺寸小于视口——整页容器的
    // inset-0/100% 在此断言下无处遁形
    const style = panel.style
    expect(style.position).toBe('fixed')
    expect(parseInt(style.width, 10)).toBeLessThan(window.innerWidth)
    expect(parseInt(style.height, 10)).toBeLessThan(window.innerHeight)
  })

  it('浮窗形态下队列条目与操作栏仍可用（复用同一交互面）', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)
    const handler = handlers.get('approval.created')!
    const { act } = await import('@testing-library/react')
    act(() =>
      handler({
        request_id: 'req-queue-2',
        title: '待决策审批二',
        options: [{ id: 'a', label: '批准' }],
        mode: 'choice',
      }),
    )
    expect(await screen.findByTestId('queue-floating-panel')).toBeInTheDocument()
    expect(screen.getByTestId('approval-item-req-queue-2')).toBeInTheDocument()
  })
})
