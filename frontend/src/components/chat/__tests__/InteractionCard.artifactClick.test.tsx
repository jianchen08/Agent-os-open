/** @feature FP-INTERACT 交互能力 | @vision V2 全能闭环 | @ci frontend-test */
/**
 * InteractionCard.artifactClick.test.tsx — FP-INTERACT AC-4/AC-5 载体
 *
 * AC-4 产物可直点：五类产物项（file/code/link/page/app）在交互卡上本身即
 * 入口，点击直接打开（不经判断页中转）；screenshot 降级档点击呈现 reason
 * （AC-7 跑不起来的原因写在卡上）。
 *
 * AC-5 未决策可重看：
 * - 未决策条目重新打开后产物入口与需求文案仍在（材料与首次呈现一致）；
 * - 只有提交了选项或自由回复，条目才从交互列表取消（未回复一直留在列表）。
 */

import { act, fireEvent, render, screen } from '@testing-library/react'
import React from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { InteractionCard } from '@/components/chat/InteractionCard'
import { useInteractionStore } from '@/stores/interactionStore'
import type {
  InteractionCardProps,
} from '@/components/chat/InteractionCard'
import type { JudgmentArtifact, PendingInteraction  } from '@/stores/interactionStore'

vi.mock('lucide-react', () => ({
  ArrowRight: () => null,
  Check: () => null,
  Loader2: () => null,
  MessageSquare: () => null,
  X: () => null,
  ExternalLink: () => null,
  FileText: () => null,
  Code: () => null,
  Globe: () => null,
  MonitorPlay: () => null,
  Image: () => null,
  ChevronDown: () => null,
}))

vi.mock('@/components/shared/markdown/MarkdownRenderer', () => ({
  MarkdownRenderer: ({ content }: { content: string }) => (
    <div data-testid="markdown-renderer">{content}</div>
  ),
}))

/** 直点打开产物通道（GlobalInteractionOverlay 注入）的 mock，断言点击行为 */
const openArtifactMock = vi.fn()

function makeInteraction(
  overrides: Partial<PendingInteraction> = {},
): PendingInteraction {
  return {
    requestId: 'req-art',
    mode: 'conversation',
    title: '判断卡: 第二章验收',
    description: '需求描述原文：章节须衔接第一章伏笔且无时间线断裂',
    threadId: 'thread-1',
    tabId: 'tab-1',
    agentId: 'agent-1',
    timestamp: new Date().toISOString(),
    status: 'pending',
    ...overrides,
  }
}

const DIRECT_ARTIFACTS: JudgmentArtifact[] = [
  { kind: 'file', label: '第二章草稿', target: 'docs/novel/ch02.md' },
  { kind: 'code', label: '实现代码', target: 'src/modules/judge.py' },
  { kind: 'link', label: '本地预览', target: 'http://localhost:6390' },
  { kind: 'page', label: '任务页', target: 'pipeline:abc123' },
  { kind: 'app', label: '运行实例', target: 'app:preview' },
]

const DEGRADED_ARTIFACTS: JudgmentArtifact[] = [
  {
    kind: 'screenshot',
    label: '运行截图',
    target: 'shots/app.png',
    reason: '构建失败，运行实例无法启动',
  },
]

function renderCard(
  interactionOverrides: Partial<PendingInteraction> = {},
  propsOverrides: Partial<InteractionCardProps> = {},
) {
  const props: InteractionCardProps = {
    interaction: makeInteraction(interactionOverrides),
    onRespondChoice: vi.fn(),
    onRespondText: vi.fn(),
    onNavigateToTab: vi.fn(),
    onDismiss: vi.fn(),
    isSubmitting: false,
    onOpenArtifact: openArtifactMock,
    ...propsOverrides,
  }
  render(<InteractionCard {...props} />)
  return props
}

describe('AC-4 产物可直点', () => {
  beforeEach(() => {
    openArtifactMock.mockReset()
  })

  it('五类产物项渲染为入口，点击直接触发打开（不经判断页中转）', () => {
    renderCard({ artifacts: DIRECT_ARTIFACTS })

    // 判断材料区在摘要卡上直接可见（无需展开）
    const zone = screen.getByTestId('judgment-artifacts')
    expect(zone).toBeInTheDocument()

    for (const art of DIRECT_ARTIFACTS) {
      const item = screen.getByTestId(`artifact-${art.kind}-${art.target}`)
      expect(item).toBeInTheDocument()
      expect(item.getAttribute('data-artifact-kind')).toBe(art.kind)
      act(() => {
        fireEvent.click(item)
      })
      // 直点契约：点击即打开，target 原样透传，无弹窗/展开中转
      expect(openArtifactMock).toHaveBeenCalledWith(art)
    }
    expect(openArtifactMock).toHaveBeenCalledTimes(DIRECT_ARTIFACTS.length)
  })

  it('直点契约泛化：换一组产物（不同 kind/target 组合）行为一致', () => {
    const other: JudgmentArtifact[] = [
      { kind: 'link', target: 'http://localhost:9999' },
      { kind: 'file', target: 'report.md' },
    ]
    renderCard({ artifacts: other })
    for (const art of other) {
      act(() => {
        fireEvent.click(screen.getByTestId(`artifact-${art.kind}-${art.target}`))
      })
      expect(openArtifactMock).toHaveBeenCalledWith(art)
    }
    expect(openArtifactMock).toHaveBeenCalledTimes(2)
  })

  it('screenshot 降级档点击呈现 reason（AC-7 跑不起来的原因在卡上）', () => {
    renderCard({ artifacts: DEGRADED_ARTIFACTS })
    const item = screen.getByTestId('artifact-screenshot-shots/app.png')
    act(() => {
      fireEvent.click(item)
    })
    // 降级档不做直点打开，点击展示原因
    expect(openArtifactMock).not.toHaveBeenCalled()
    expect(screen.getByText('构建失败，运行实例无法启动')).toBeInTheDocument()
  })
})

describe('AC-5 未决策可重看', () => {
  beforeEach(() => {
    openArtifactMock.mockReset()
    useInteractionStore.setState({ pendingInteractions: [] })
  })

  it('未决策条目重开后产物入口与需求文案仍在（材料与首次一致）', () => {
    const interaction = makeInteraction({ artifacts: DIRECT_ARTIFACTS })
    act(() => {
      useInteractionStore.getState().addInteraction(interaction)
    })

    // 首次呈现：材料在卡上
    const firstPass = () => {
      renderCard({
        artifacts: DIRECT_ARTIFACTS,
      })
    }
    firstPass()
    expect(screen.getByText('需求描述原文：章节须衔接第一章伏笔且无时间线断裂')).toBeInTheDocument()
    expect(screen.getByTestId('artifact-file-docs/novel/ch02.md')).toBeInTheDocument()

    // 用户点开产物但未决策 → 关闭卡（hide：留列表）
    act(() => {
      useInteractionStore.getState().hideInteraction('req-art')
    })
    expect(
      useInteractionStore
        .getState()
        .pendingInteractions.find((i) => i.requestId === 'req-art')?.status,
    ).toBe('dismissed')

    // 重开：置回 pending，材料仍在
    act(() => {
      useInteractionStore.getState().reopenInteraction('req-art')
    })
    const reopened = useInteractionStore
      .getState()
      .pendingInteractions.find((i) => i.requestId === 'req-art')
    expect(reopened?.status).toBe('pending')
    expect(reopened?.artifacts).toEqual(DIRECT_ARTIFACTS)
    expect(reopened?.description).toBe(
      '需求描述原文：章节须衔接第一章伏笔且无时间线断裂',
    )
  })

  it('回复后才从交互列表取消：未回复条目 hide 后仍留列表', () => {
    const interaction = makeInteraction()
    act(() => {
      useInteractionStore.getState().addInteraction(interaction)
    })

    // 未回复就折叠 → 仍在列表（status=dismissed，条目不丢）
    act(() => {
      useInteractionStore.getState().hideInteraction('req-art')
    })
    expect(
      useInteractionStore.getState().pendingInteractions.some(
        (i) => i.requestId === 'req-art',
      ),
    ).toBe(true)

    // 回复（markResponded）→ 清理链物理移除，列表取消
    act(() => {
      useInteractionStore.getState().markResponded('req-art')
    })
    act(() => {
      useInteractionStore.getState().dismissInteraction('req-art')
    })
    expect(
      useInteractionStore.getState().pendingInteractions.some(
        (i) => i.requestId === 'req-art',
      ),
    ).toBe(false)
  })

  it('hide/reopen 幂等与守卫：仅 pending 可折、仅 dismissed 可重开', () => {
    // addInteraction 恒置 pending（store 契约），已回复态直接经 setState 注入
    const interaction = makeInteraction({ status: 'responded' })
    act(() => {
      useInteractionStore.setState({
        pendingInteractions: [interaction],
      })
    })
    // 已回复条目不可折叠（清理链负责移除）
    act(() => {
      useInteractionStore.getState().hideInteraction('req-art')
    })
    expect(
      useInteractionStore.getState().pendingInteractions.find((i) => i.requestId === 'req-art')
        ?.status,
    ).toBe('responded')

    // pending 态条目不能被 reopen 误置（reopen 仅作用于 dismissed）
    act(() => {
      useInteractionStore.getState().reopenInteraction('req-art')
    })
    expect(
      useInteractionStore.getState().pendingInteractions.find((i) => i.requestId === 'req-art')
        ?.status,
    ).toBe('responded')
  })
})
