// @feature: FP-0.2.二 前端持久化内存修复 | @ci: frontend-test
/**
 * 持久化快照 v2 去重（FP-PSLIST / FE-7，WP-B C14）策略直测：msg.content 与
 * 文本 part.content 重复的消息落盘只写 part 一份（content 置 null 哨兵），
 * assemble 读回还原；v1 裸分区形态直通；真「content 为空」消息不被误还原。
 */
import { describe, it, expect } from 'vitest'
import { createPipelinePartitionStrategy } from '@/stores/pipelineMessagePersistence'
import type { PipelineMessageState } from '@/stores/pipelineMessageState'
import type { Message } from '@/types/models'
import type { StorageValue } from 'zustand/middleware'

const pid = 'p-dedup'

const message = (over: Partial<Message> & { id: string }): Message => ({
  sessionId: 'sess-1',
  role: 'assistant',
  content: '',
  timestamp: '2026-12-10T00:00:00Z',
  ...over,
})

const stateWith = (messages: Message[]): PipelineMessageState =>
  ({
    messagesByPipeline: { [pid]: messages },
    pipelines: {},
    pipelineSessionMap: {},
    activePipelineId: pid,
    topCursorsByPipeline: {},
    bottomCursorsByPipeline: {},
    hasMoreOlderByPipeline: {},
  }) as unknown as PipelineMessageState

const planOnce = (messages: Message[]) => {
  const strategy = createPipelinePartitionStrategy()
  const state = stateWith(messages)
  const plan = strategy.plan({ version: 1, state } as unknown as StorageValue<PipelineMessageState>)
  expect(plan.writes).toHaveLength(1)
  return JSON.parse(plan.writes[0].text) as { size: number; v?: number; messages: Message[]; meta: Record<string, unknown> }
}

const reassemble = (envelope: unknown) => {
  const strategy = createPipelinePartitionStrategy()
  return strategy.assemble({}, [{ id: pid, data: envelope }])
}

/** 内存形态：content 与文本 part 同串（mapBackendMessageToMessage 构造保证） */
const shared = (id: string, content: string): Message =>
  message({
    id,
    content,
    parts: [
      { type: 'thinking', content: '想', state: 'done', sequence: 0 },
      { type: 'text', content, state: 'done', sequence: 1 },
    ],
  } as Partial<Message> & { id: string })

describe('持久化快照 v2 去重', () => {
  it('落盘：重复 content 置 null（part 上唯一一份），envelope 标 v=2，size = 去重后原文长度', () => {
    const envelope = planOnce([shared('m1', '同一份文本'), message({ id: 'm2', content: '独立内容' })])
    expect(envelope.v).toBe(2)
    const m1 = envelope.messages.find((m) => m.id === 'm1') as unknown as { content: string | null }
    expect(m1.content).toBeNull()
    expect((m1.parts as Array<{ content: string }>)[1].content).toBe('同一份文本')
    const m2 = envelope.messages.find((m) => m.id === 'm2')
    expect(m2?.content).toBe('独立内容')
    expect(envelope.size).toBe(JSON.stringify(envelope.messages).length)
    expect(envelope.size).toBeLessThan(JSON.stringify([shared('m1', '同一份文本'), message({ id: 'm2', content: '独立内容' })]).length)
  })

  it('读回：null content 从文本 part 还原，值与引用共享语义保持', () => {
    const envelope = planOnce([shared('m1', '同一份文本')])
    const { state } = reassemble(envelope) as { state: PipelineMessageState }
    const restored = state.messagesByPipeline[pid][0]
    expect(restored.content).toBe('同一份文本')
    const textPart = restored.parts?.find((p) => p.type === 'text') as { content: string }
    expect(restored.content).toBe(textPart.content)
  })

  it('真「content 为空串」的消息不被误还原（null 哨兵与空串零歧义）', () => {
    const emptyWithPart = message({
      id: 'm-empty',
      content: '',
      parts: [{ type: 'text', content: 'part 独有', state: 'done', sequence: 0 }],
    })
    const envelope = planOnce([emptyWithPart])
    expect((envelope.messages[0] as unknown as { content: string | null }).content).toBe('')
    const { state } = reassemble(envelope) as { state: PipelineMessageState }
    expect(state.messagesByPipeline[pid][0].content).toBe('')
  })

  it('v1 裸分区（无 v 标记）直通：不改写 content', () => {
    const legacy = {
      size: 2,
      messages: [message({ id: 'm1', content: '' }), shared('m2', '原样保留')],
    }
    const { state } = reassemble(legacy) as { state: PipelineMessageState }
    expect(state.messagesByPipeline[pid][0].content).toBe('')
    expect(state.messagesByPipeline[pid][1].content).toBe('原样保留')
  })

  it('往返等价：混合形态消息数组 plan→assemble 后与输入逐字段一致', () => {
    const input = [
      shared('m1', '同串'),
      message({ id: 'm2', content: '独立' }),
      message({ id: 'm3', content: '' }),
      shared('m4', ''),
    ]
    const envelope = planOnce(input)
    const { state } = reassemble(envelope) as { state: PipelineMessageState }
    expect(state.messagesByPipeline[pid]).toStrictEqual(input)
  })
})
