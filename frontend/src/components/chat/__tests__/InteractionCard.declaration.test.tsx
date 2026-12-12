/**
 * @feature FP-INTERACT | @vision V2全能闭环 | @ci frontend-test
 *
 * SR-F8 载体二（行为面）：交互卡的卡型 / 产物入口 / 按钮集合均由递送方声明；
 * 新增一类交互卡时 frontend/src 零改动（插件侧加声明即渲染）。
 *
 * 分层：
 * 1. 卡型与区块由声明驱动（应绿）：interaction_modes 词表声明切换 → 区块渲染
 *    切换（用无数据形状增强的维度 text_input/navigate 做纯声明性质断言）；
 *    新卡型（非内置三模式）纯声明注册即渲染。
 * 2. 产物入口由声明驱动（当前实现预期红）：SR-F8 要求产物入口可见性由声明
 *    控制——数据只是载荷，声明词缺席 → 零渲染零按钮（SR-F7 声明禁用即消失）。
 *    P3 实现把产物入口写成宿主数据驱动：artifacts/judgmentCriteria 载荷在场
 *    即渲染宿主固定组件（JudgmentCard/ArtifactList），无任何声明通道。
 *    负向组把违规变成机械红色证据；正向组当前假绿（数据驱动恰好命中渲染，
 *    恰是违规形态本身），返工后转为语义正确的契约锁定。
 *
 * 契约锚（返工按此实现）：产物入口声明词 = 'artifacts'（宿主词汇表扩展——
 * 提供词汇≠为插件专名写组件）；产物入口可见性 = 声明含词 ∧ 载荷在场。
 * 「设计师觉得这个卡长得对不对」属审美判断，不可代码判定，不在此判据内
 * （按三元组降级链归人类执行）。
 */

import { render, screen } from '@testing-library/react'
import React from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { InteractionCard } from '@/components/chat/InteractionCard'
import { loadInteractionModes } from '@/utils/interactionModes'
import type { JudgmentArtifact, PendingInteraction } from '@/stores/interactionStore'

vi.mock('@/components/shared/markdown/MarkdownRenderer', () => ({
  MarkdownRenderer: () => null,
}))

/** 递送方声明（ui.interaction_modes，与生产 /api/v1/schema tools[].ui 同形态） */
type ModeDecl = { mode: string; features: string[] }

function loadDecls(decls: ModeDecl[]): void {
  loadInteractionModes([{ ui: { interaction_modes: decls } }])
}

/** 产物载荷（两组有区分度：file 与 link） */
const ART_FILE: JudgmentArtifact = { kind: 'file', label: '产物A', target: 'a.py' }
const ART_LINK: JudgmentArtifact = { kind: 'link', label: '产物B', target: 'http://x' }

function makeInteraction(overrides: Partial<PendingInteraction> = {}): PendingInteraction {
  return {
    requestId: 'r1',
    mode: 'choice',
    title: '交互请求',
    description: '描述文本',
    threadId: 'th-1',
    tabId: 'tab-1',
    agentId: 'agent-1',
    timestamp: '2026-12-01T00:00:00Z',
    status: 'pending',
    ...overrides,
  }
}

function renderCard(interaction: PendingInteraction) {
  return render(
    <InteractionCard
      interaction={interaction}
      onRespondChoice={vi.fn()}
      onRespondText={vi.fn()}
      onNavigateToTab={vi.fn()}
      onDismiss={vi.fn()}
      isSubmitting={false}
    />,
  )
}

/** 自定义卡型绕过 mode 封闭联合——类型面未收录自定义 mode 本身就是
 * 「宿主对卡型封闭」的信号之一（违规证据见编排报告） */
const modeOf = (m: string) => m as PendingInteraction['mode']

beforeEach(() => {
  // 隔离：清插件声明段，每用例从白纸装载
  loadInteractionModes([])
})

describe('SR-F8 载体二 · 卡型由递送方声明驱动（词表机制，应绿）', () => {
  it('声明切换 → 区块渲染切换（text_input/navigate 双组性质断言）', () => {
    loadDecls([
      { mode: 'm_text', features: ['text_input'] },
      { mode: 'm_nav', features: ['navigate'] },
    ])
    // 组1：声明 text_input → 输入框在，「进入对话」不在
    const r1 = renderCard(makeInteraction({ requestId: 'r1', mode: modeOf('m_text') }))
    expect(screen.getByRole('textbox')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '进入对话' })).not.toBeInTheDocument()
    r1.unmount()
    // 组2：同数据形状，声明切到 navigate → 反之（渲染跟随声明，不跟随数据）
    renderCard(makeInteraction({ requestId: 'r2', mode: modeOf('m_nav') }))
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '进入对话' })).toBeInTheDocument()
  })

  it('宿主未声明未知 mode → 通用兜底（message + text_input），零插件丘认知', () => {
    // 未装载任何声明：未注册 mode 落宿主词汇表兜底（宿主只提供词汇与容器）
    renderCard(makeInteraction({ requestId: 'r1', mode: modeOf('totally_unknown') }))
    expect(screen.getByRole('textbox')).toBeInTheDocument()
  })
})

describe('SR-F8 载体二 · 新增一类交互卡 frontend/src 零改动（纯声明注册，应绿）', () => {
  it('非内置新卡型：声明 + 载荷 → 区块按声明渲染（两组区分度卡型）', () => {
    loadDecls([
      { mode: 'custom_review_v1', features: ['message', 'options'] },
      { mode: 'custom_review_v2', features: ['suggestions'] },
    ])
    // 组1：v1 选项卡型
    const r1 = renderCard(
      makeInteraction({
        requestId: 'r1',
        mode: modeOf('custom_review_v1'),
        options: [{ id: 'opt1', label: '选项一' }],
      }),
    )
    expect(screen.getByTestId('options-list')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '选项一' })).toBeInTheDocument()
    r1.unmount()
    // 组2：v2 快捷回复卡型——不同词组合，同一机制，零宿主改动
    renderCard(
      makeInteraction({ requestId: 'r2', mode: modeOf('custom_review_v2'), suggestions: ['建议A'] }),
    )
    expect(screen.getByRole('button', { name: '建议A' })).toBeInTheDocument()
    expect(screen.queryByTestId('options-list')).not.toBeInTheDocument()
  })
})

describe('SR-F8 载体二 · 产物入口由递送方声明（当前实现预期红）', () => {
  it('负向：声明不含产物入口词 + 载荷带产物 → 产物入口零渲染（SR-F7 禁用即消失）', () => {
    loadDecls([{ mode: 'judgment_card', features: ['message'] }])
    renderCard(
      makeInteraction({ requestId: 'r1', mode: modeOf('judgment_card'), artifacts: [ART_FILE, ART_LINK] }),
    )
    // SR-F8 契约：可见性 = 声明含 'artifacts' 词 ∧ 载荷在场；声明缺席 → 零渲染。
    // 当前实现数据驱动（载荷在场即渲染宿主 JudgmentCard/ArtifactList）→ 红。
    expect(screen.queryByTestId('judgment-artifacts')).not.toBeInTheDocument()
  })

  it('负向：产物入口配套按钮集合（展开判断页）同样受声明门控 → 声明缺席零按钮', () => {
    loadDecls([{ mode: 'judgment_card', features: ['message'] }])
    renderCard(
      makeInteraction({ requestId: 'r1', mode: modeOf('judgment_card'), artifacts: [ART_FILE] }),
    )
    // 按钮集合由递送方声明：声明缺席 → 判断页展开入口零按钮。当前实现渲染 → 红。
    expect(screen.queryByTestId('judgment-toggle')).not.toBeInTheDocument()
  })

  it('正向：声明含产物入口词 + 载荷 → 产物入口与直点按钮集合渲染（契约锁定面）', () => {
    loadDecls([{ mode: 'evidence_review', features: ['message', 'artifacts'] }])
    renderCard(
      makeInteraction({
        requestId: 'r1',
        mode: modeOf('evidence_review'),
        artifacts: [ART_FILE, ART_LINK],
      }),
    )
    // 当前实现该组假绿（数据驱动恰好命中渲染，恰是违规形态）——返工后
    // 转为声明驱动语义的契约锁定：入口渲染 + 每个声明产物一个直点按钮。
    expect(screen.getByTestId('judgment-artifacts')).toBeInTheDocument()
    expect(screen.getByTestId('artifact-file-a.py')).toBeInTheDocument()
    expect(screen.getByTestId('artifact-link-http://x')).toBeInTheDocument()
  })

  it('性质：产物入口可见性随声明切换（同载荷、声明含词/缺词 → 渲染切换）', () => {
    loadDecls([
      { mode: 'with_art', features: ['message', 'artifacts'] },
      { mode: 'without_art', features: ['message'] },
    ])
    // 声明缺词 → 零渲染（当前实现渲染 → 红）
    const r1 = renderCard(makeInteraction({ requestId: 'r1', mode: modeOf('without_art'), artifacts: [ART_FILE] }))
    expect(screen.queryByTestId('judgment-artifacts')).not.toBeInTheDocument()
    r1.unmount()
    // 声明含词 → 渲染（当前实现因数据驱动也渲染——假绿，返工后语义归位）
    renderCard(makeInteraction({ requestId: 'r2', mode: modeOf('with_art'), artifacts: [ART_FILE] }))
    expect(screen.getByTestId('judgment-artifacts')).toBeInTheDocument()
  })
})
