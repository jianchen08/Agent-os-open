// @feature FP-0.2.评审引用交互 现象4：卡片切会话不丢 | @ci: frontend-test
/**
 * 现象4（用户实测反馈）复现与契约测试：引用/评审卡片切会话丢失。
 *
 * 用户设计裁定：卡片内容本质是输入框的文本（同源），只是渲染形态不同——
 * 草稿文本按 draftKey 隔离切会话不丢，卡片必须同等不丢（单源=drafts 文本
 * 内嵌块引用单元，卡片=解析渲染形态）。
 *
 * 本套件锁定：
 *  - store 层：引用块文本随 drafts 按 draftKey 隔离，切会话不动数据，切回即见；
 *  - 接线层：入列键（activeTabId || activeSessionId）与渲染键（同一表达式）
 *    同源——切换往返后 CitationCardRow 复现。
 */

import { render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { CitationCardRow } from '@/components/chat/CitationCardRow'
import { useAgentTabStore } from '@/stores/agentTabStore'
import { useChatInputStore } from '@/stores/chatInputStore'
import { useSessionStore } from '@/stores/sessionStore'

/** 会话切换模拟：与 sessionListStore.setActiveSession 同序（先 initSessionTabs
 *  换 activeTabId，再换 activeSessionId）；无 tab 面数据时 activeTabId 直接置位 */
function switchSession(target: 'A' | 'B') {
  const tabId = `main-sess-${target}`
  useAgentTabStore.setState({ activeTabId: tabId, currentSessionId: `sess-${target}` })
  useSessionStore.setState({ activeSessionId: `sess-${target}` })
}

beforeEach(() => {
  useChatInputStore.setState({ drafts: {} })
  useAgentTabStore.setState({ activeTabId: 'main-sess-A', currentSessionId: 'sess-A' })
  useSessionStore.setState({ activeSessionId: 'sess-A' })
})

afterEach(() => {
  localStorage.clear()
})

describe('现象4：引用/评审卡片切会话不丢（数据同源契约）', () => {
  it('入列（会话A）→ 切到B（卡片行随 draftKey 隔离不显示）→ 切回A → 卡片仍在', () => {
    useChatInputStore.getState().addCitation('main-sess-A', {
      kind: 'doc',
      title: 'docs/评审报告.md',
      excerpt: '甲会话的引用',
    })

    const { rerender } = render(<CitationCardRow draftKey="main-sess-A" />)
    expect(screen.getByTestId('citation-card-row')).toBeInTheDocument()

    // 切到会话 B：渲染键换到 main-sess-B——B 无卡片（隔离），但 A 的文本必须原样保留
    switchSession('B')
    rerender(<CitationCardRow draftKey="main-sess-B" />)
    expect(screen.queryByTestId('citation-card-row')).toBeNull()
    expect(useChatInputStore.getState().drafts['main-sess-A']).toContain('甲会话的引用')

    // 切回会话 A：draftKey 回到 main-sess-A——卡片必须复现（用户实测此处丢失）
    switchSession('A')
    rerender(<CitationCardRow draftKey="main-sess-A" />)
    expect(screen.getByTestId('citation-card-row')).toBeInTheDocument()
    expect(screen.getByText(/甲会话的引用/)).toBeInTheDocument()
  })

  it('卡片与草稿文本同源：同 draftKey 同存同 persist 域（同一份状态）', () => {
    // 同键写入：正文草稿 + 引用条目——用户裁定它们是同一份状态（引用块内嵌文本）
    useChatInputStore.getState().saveDraft('main-sess-A', '正文草稿')
    useChatInputStore.getState().addCitation('main-sess-A', {
      kind: 'doc',
      title: 'docs/a.md',
      excerpt: '摘录',
    })

    switchSession('B')
    switchSession('A')

    const draft = useChatInputStore.getState().drafts['main-sess-A'] ?? ''
    expect(draft).toContain('正文草稿')
    expect(draft).toContain('> 【docs/a.md】')
  })

  it('发送落定清列语义保持：clearCitations 只清本会话键的引用块（切会话零波及）', () => {
    useChatInputStore.getState().addCitation('main-sess-A', {
      kind: 'doc',
      title: 'docs/a.md',
      excerpt: 'A 的引用',
    })
    useChatInputStore.getState().addCitation('main-sess-B', {
      kind: 'doc',
      title: 'docs/b.md',
      excerpt: 'B 的引用',
    })

    useChatInputStore.getState().clearCitations('main-sess-A')

    expect(useChatInputStore.getState().drafts['main-sess-A'] ?? '').not.toContain('A 的引用')
    expect(useChatInputStore.getState().drafts['main-sess-B']).toContain('B 的引用')
  })
})
