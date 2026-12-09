// @feature FP-0.2.评审引用交互 现象4：卡片并入草稿文本 | @ci: frontend-test
/**
 * 现象4接线层契约测试：卡片数据模型改造（用户设计裁定：引用/评审内容本质就
 * 是输入框的文本，卡片只是渲染形态——单源 = drafts[draftKey]）。
 *
 * 锁定三层：
 *  1. addCitation：签名与调用链不变（MessageItem/FileCitationContainer 零改动），
 *     内部把块引用文本追加进 drafts（引用入列 = 输入框文本变化，同源）；
 *  2. persist migrate：旧版（citationsByDraftKey 卡片列）刷新恢复 → 自动转写为
 *     drafts 块引用文本，旧键清空（数据不丢）；
 *  3. 重放误清根治：addCitation 后 drafts 非空 → 落定清空的文本快照比对守卫
 *     （textRef.current === outcome.content）不再被空文本满足——纯引用发送后
 *     再入列新卡片，ChatInput 重建重放历史 landed outcome 不再误清卡片。
 */

import { describe, it, expect, beforeEach, vi } from 'vitest'
import { parseCitationBlocks } from '@/utils/citationBlocks'
import type * as chatInputStoreMod from '@/stores/chatInputStore'

vi.mock('@/utils/logger', () => ({
  loggers: { storage: { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() } },
}))

const item = (over: Partial<chatInputStoreMod.CitationItem> = {}) => ({
  kind: 'doc' as const,
  title: 'docs/评审报告.md',
  excerpt: '被引用的摘录文本',
  ...over,
})

describe('现象4：卡片并入草稿文本同一份状态', () => {
  let store: chatInputStoreMod.useChatInputStore

  beforeEach(async () => {
    localStorage.clear()
    vi.resetModules()
    store = (await import('@/stores/chatInputStore')).useChatInputStore
    store.setState({ drafts: {} })
  })

  it('addCitation → drafts[draftKey] 追加块引用文本（引用入列=输入框文本变化，同一份数据）', () => {
    store.getState().saveDraft('k', '已有正文')
    store.getState().addCitation('k', item())

    const draft = store.getState().drafts['k'] ?? ''
    expect(draft).toContain('已有正文')
    expect(draft).toContain('> 【docs/评审报告.md】')
    expect(draft).toContain('> 被引用的摘录文本')
  })

  it('addCitation 带评语 → 评语段落同样进文本（composeCitationEntry 形态）', () => {
    store.getState().addCitation('k', item({ comment: '这里要改' }))
    const draft = store.getState().drafts['k'] ?? ''
    expect(draft).toContain('这里要改')
  })

  it('removeCitation → 从 drafts 文本中移除对应块（其余文本原样保留）', () => {
    store.getState().saveDraft('k', '正文')
    store.getState().addCitation('k', item({ title: 'docs/a.md', excerpt: '甲摘录' }))
    store.getState().addCitation('k', item({ title: 'src/b.py', excerpt: '乙摘录' }))

    // 按 id 移除第二条（卡片 × 语义，调用面不变）：id=解析派生 cb<序号>
    const draft = store.getState().drafts['k'] ?? ''
    const blocks = parseCitationBlocks(draft)
    expect(blocks).toHaveLength(2)
    store.getState().removeCitation('k', blocks[1].id)

    const after = store.getState().drafts['k'] ?? ''
    expect(after).toContain('正文')
    expect(after).toContain('甲摘录')
    expect(after).not.toContain('乙摘录')
  })

  it('clearCitations → 清掉该键文本中的全部引用块（发送落定语义，正文保留）', () => {
    store.getState().saveDraft('k', '正文')
    store.getState().addCitation('k', item({ excerpt: '甲' }))
    store.getState().addCitation('k', item({ excerpt: '乙' }))

    store.getState().clearCitations('k')

    const draft = store.getState().drafts['k'] ?? ''
    expect(draft).toBe('正文')
  })

  it('纯引用入列后 drafts 非空 → 重放误清根治前提（快照守卫必然成立）', () => {
    store.getState().addCitation('k', item())
    expect((store.getState().drafts['k'] ?? '').length).toBeGreaterThan(0)
  })

  it('persist migrate：旧版 citationsByDraftKey 数据恢复 → 转写为 drafts 块引用文本，旧键清空', async () => {
    const { userScopedKey } = await import('@/utils/userScopedStorage')
    const legacy = {
      state: {
        drafts: { k: '旧正文' },
        citationsByDraftKey: {
          k: [
            {
              id: 'legacy-1',
              kind: 'message',
              title: '用户',
              excerpt: '旧卡片摘录',
              createdAt: 1700000000000,
              comment: '旧评语',
            },
          ],
        },
      },
      version: 0,
    }
    localStorage.setItem(userScopedKey('chat-input-drafts'), JSON.stringify(legacy))

    vi.resetModules()
    store = (await import('@/stores/chatInputStore')).useChatInputStore

    const draft = store.getState().drafts['k'] ?? ''
    expect(draft).toContain('旧正文')
    expect(draft).toContain('> 【用户')
    expect(draft).toContain('> 旧卡片摘录')
    expect(draft).toContain('旧评语')
    expect('citationsByDraftKey' in store.getState()).toBe(false)
  })
})
