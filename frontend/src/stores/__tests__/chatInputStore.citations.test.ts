// @feature FP-0.2.评审引用交互 现象4：卡片并入草稿文本 | @ci: frontend-test
/**
 * chatInputStore 引用条目测试（现象4 单源数据模型重写，取代 R5 卡片列口径）。
 *
 * 契约：
 *  - addCitation 把块引用单元追加进 drafts[draftKey]（引用入列=输入框文本变化，
 *    与正文同一份状态；excerpt 入口统一截断 400 字+省略号）；
 *  - removeCitation 按解析 id 精确切除对应块单元（其余文本保留）；
 *  - clearCitations 清整列引用块（正文保留）；
 *  - drafts 随 persist 落盘（partialize，v1）且刷新可往返。
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { parseCitationBlocks } from '@/utils/citationBlocks'
import { userScopedKey } from '@/utils/userScopedStorage'
import type * as chatInputStoreMod from '@/stores/chatInputStore'

vi.mock('@/utils/logger', () => ({
  loggers: { storage: { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() } },
}))

const docItem = (over: Partial<chatInputStoreMod.CitationItem> = {}) => ({
  kind: 'doc' as const,
  title: 'docs/评审报告.md',
  excerpt: '被引用的文字',
  ...over,
})

describe('chatInputStore - 引用条目（现象4 单源：卡片并入草稿文本）', () => {
  let store: chatInputStoreMod.useChatInputStore

  beforeEach(async () => {
    localStorage.clear()
    vi.resetModules()
    store = (await import('@/stores/chatInputStore')).useChatInputStore
    store.setState({ drafts: {} })
  })

  it('addCitation 入列进 drafts 文本；draftKey 隔离（两组有区分度输入互不可见）', () => {
    store.getState().saveDraft('key-a', '甲正文')
    store.getState().addCitation('key-a', docItem({ excerpt: '甲会话引用' }))
    store.getState().addCitation('key-b', docItem({ title: 'src/main.py:L2', excerpt: 'line2' }))

    const draftA = store.getState().drafts['key-a'] ?? ''
    const draftB = store.getState().drafts['key-b'] ?? ''
    expect(draftA).toContain('甲正文')
    expect(draftA).toContain('> 【docs/评审报告.md】')
    expect(draftA).toContain('> 甲会话引用')
    expect(draftB).toContain('> 【src/main.py:L2】')
    expect(draftB).not.toContain('甲会话引用')
    expect(parseCitationBlocks(draftA)).toHaveLength(1)
    expect(parseCitationBlocks(draftB)).toHaveLength(1)
  })

  it('addCitation excerpt 入口截断（400 字+省略号）；comment 空白规范化掉', () => {
    store.getState().addCitation('k', docItem({ excerpt: 'a'.repeat(401), comment: '   ' }))
    const draft = store.getState().drafts['k'] ?? ''
    expect(draft).toContain(`${'a'.repeat(400)}…`)
    expect(parseCitationBlocks(draft)[0]?.comment).toBeUndefined()
  })

  it('removeCitation 按解析 id 精确移除目标块（其余文本与块保留）', () => {
    store.getState().saveDraft('k', '正文')
    store.getState().addCitation('k', docItem({ title: 'docs/a.md', excerpt: 'x1' }))
    store.getState().addCitation('k', docItem({ title: 'src/b.py', excerpt: 'x2' }))
    store.getState().addCitation('k', docItem({ title: 'docs/c.md', excerpt: 'x3' }))

    const draft = store.getState().drafts['k'] ?? ''
    const blocks = parseCitationBlocks(draft)
    expect(blocks).toHaveLength(3)
    store.getState().removeCitation('k', blocks[1]?.id ?? '')

    const after = store.getState().drafts['k'] ?? ''
    expect(after).toContain('正文')
    expect(after).not.toContain('x2')
    expect(parseCitationBlocks(after).map((b) => b.excerpt)).toEqual(['x1', 'x3'])
  })

  it('clearCitations 清整列引用块（正文保留）', () => {
    store.getState().saveDraft('k', '正文')
    store.getState().addCitation('k', docItem({ excerpt: 'm1' }))
    store.getState().addCitation('k', docItem({ excerpt: 'm2' }))

    store.getState().clearCitations('k')

    expect(store.getState().drafts['k']).toBe('正文')
  })

  it('drafts 随 persist 落盘（v1）且重载往返；引用块文本一并往返', async () => {
    store.getState().saveDraft('persist-k', '持久正文')
    store.getState().addCitation('persist-k', docItem({ excerpt: '持久化引用' }))

    const raw = localStorage.getItem(userScopedKey('chat-input-drafts')) || ''
    const parsed = JSON.parse(raw)
    expect(parsed.state.drafts['persist-k']).toContain('> 【docs/评审报告.md】')
    expect(parsed.version).toBe(1)
    expect(parsed.state.citationsByDraftKey).toBeUndefined()

    vi.resetModules()
    const revived = (await import('@/stores/chatInputStore')).useChatInputStore
    const draft = revived.getState().drafts['persist-k'] ?? ''
    expect(draft).toContain('持久正文')
    expect(parseCitationBlocks(draft)).toHaveLength(1)
  })
})
