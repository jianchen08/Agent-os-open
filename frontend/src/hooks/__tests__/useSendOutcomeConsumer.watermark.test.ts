// @feature FP-0.2.评审引用交互 现象4：重放水位线 | @ci: frontend-test
/**
 * 发送终局消费重放水位线（现象4 根治）回归测试。
 *
 * 场景（用户实测）：纯引用消息发送落定（content='' 的历史 landed outcome 留存
 * store）→ 用户再入列新引用卡片 → 切会话（ChatInput 因 key 重建卸载）→ 切回
 * 重挂载 → 旧版从 0 重放历史 landed outcome，空文本守卫 `'' === ''` 恒通过 →
 * clearComposer 误清新卡片。修复：挂载基线 = 现存最大 outcome id，历史终局
 * 不重放。
 */

import { renderHook } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useSendOutcomeConsumer } from '@/hooks/useSendOutcomeConsumer'
import { useChatInputStore } from '@/stores/chatInputStore'

const KEY = 'watermark-k'

/** 造一条历史 landed outcome（content='' = 纯引用消息受理快照） */
function seedHistoricalLanded() {
  useChatInputStore.setState((s) => ({
    sendOutcomes: [
      ...s.sendOutcomes,
      { id: 1, clientMessageId: 'cmid-old', pipelineId: 'pipe-1', kind: 'landed' as const, content: '', draftKey: KEY },
    ],
  }))
}

beforeEach(() => {
  localStorage.clear()
  useChatInputStore.setState({
    drafts: {},
    sendInFlightByPipeline: {},
    sendOutcomes: [],
  })
})

describe('useSendOutcomeConsumer 重放水位线（现象4：切会话重建不误清新卡片）', () => {
  it('挂载前已存在的历史 landed outcome（content 为空串）→ 不重放、不清草稿', () => {
    seedHistoricalLanded()
    useChatInputStore.getState().addCitation(KEY, {
      kind: 'doc',
      title: 'docs/a.md',
      excerpt: '切会话前新入列的卡片',
    })

    const onLanded = vi.fn()
    renderHook(() =>
      useSendOutcomeConsumer({ draftKey: KEY, textRef: { current: '' }, onLanded, onError: vi.fn() }),
    )

    expect(onLanded).not.toHaveBeenCalled()
    expect(useChatInputStore.getState().drafts[KEY]).toContain('切会话前新入列的卡片')
  })

  it('挂载后到达的新 landed outcome（文本未变）→ 照常消费清空（活路径不回归）', () => {
    const onLanded = vi.fn()
    const textRef = { current: '正文' }
    renderHook(() =>
      useSendOutcomeConsumer({ draftKey: KEY, textRef, onLanded, onError: vi.fn() }),
    )

    useChatInputStore.getState().beginSend('pipe-1', 'cmid-1', '正文', KEY)
    useChatInputStore.getState().landSendByCmid('cmid-1')

    expect(onLanded).toHaveBeenCalledTimes(1)
  })

  it('挂载后到达的 landed outcome 但文本已被改写 → 守卫挡住不清（既有语义保持）', () => {
    const onLanded = vi.fn()
    const textRef = { current: '用户改过的新文本' }
    renderHook(() =>
      useSendOutcomeConsumer({ draftKey: KEY, textRef, onLanded, onError: vi.fn() }),
    )

    useChatInputStore.getState().beginSend('pipe-1', 'cmid-1', '发送时旧文本', KEY)
    useChatInputStore.getState().landSendByCmid('cmid-1')

    expect(onLanded).not.toHaveBeenCalled()
  })
})
