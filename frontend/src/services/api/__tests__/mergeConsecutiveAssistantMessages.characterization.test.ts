/** @feature FP-0.2.流式气泡稳定 合并层输出基准（重构前固化） | @ci: frontend-test
 *
 * mergeConsecutiveAssistantMessages 特征测试（FE-3 流式渲染路径，AC-1）
 *
 * 目的：在合并层改为「按消息身份缓存」之前固化现状输出。两道基准：
 * 1. 快照——四组有区分度的夹具 + 四组边界夹具，输出逐字段留痕；注入面另拍
 *    「调用后的源 part」（现状契约：tool 结果就地落在源 part 对象上）；
 * 2. 差分——冻结的基线算法（baselineMerge，重构前逐字拷贝）对种子化随机消息流
 *    及其逐步演变做逐字段深相等对照（toStrictEqual：连 undefined 值键也算）。
 *
 * baselineMerge 只读：它是「重构前后行为等价」的对照物，随实现同步修改即失效。
 */

import { describe, expect, it } from 'vitest'
import { mergeConsecutiveAssistantMessages } from '@/services/api/session'
import { makeStaticMsgFactory } from '../../../stores/__tests__/helpers/storeTestMocks'
import type { MessagePart } from '@/types/messageParts'
import type { Message } from '@/types/models'

// ---------------------------------------------------------------------------
// 冻结基线算法（2026-12-10 重构前 session.ts 逐字拷贝，只读）
// ---------------------------------------------------------------------------

function baselineDedupePartSequences(partsByMessage: MessagePart[][]): MessagePart[] {
  const result: MessagePart[] = []
  const seen = new Set<number>()
  let maxSeq = 0
  for (const group of partsByMessage) {
    for (const p of group) {
      const seq = p.sequence
      if (seq != null && !seen.has(seq)) {
        seen.add(seq)
        if (seq > maxSeq) maxSeq = seq
        result.push(p)
      } else {
        maxSeq += 1
        while (seen.has(maxSeq)) maxSeq += 1
        seen.add(maxSeq)
        p.sequence = maxSeq
        result.push(p)
      }
    }
  }
  return result
}

function baselineMerge(messages: Message[]): Message[] {
  if (messages.length <= 1) return messages
  const absorbed: Message[] = []
  let i = 0
  while (i < messages.length) {
    const msg = messages[i]
    if (msg.role !== 'assistant') {
      absorbed.push(msg)
      i++
      continue
    }
    const assistant = { ...msg, parts: msg.parts ? [...msg.parts] : undefined }
    const toolParts = (assistant.parts || []).filter(
      (p: any): p is any => p.type === 'tool_call',
    )
    i++
    const toolMessages: Message[] = []
    while (i < messages.length && messages[i].role === 'tool') {
      const tm = messages[i]
      const tcId = tm.toolCallId
      if (tcId) {
        const target = toolParts.find((p: any) => p.callId === tcId)
        if (target) {
          target.result = tm.toolResult
          target.error = tm.toolError
          const failed = !!tm.toolError || (tm.status as string) === 'failed'
          target.state = failed ? 'error' : 'done'
          target.durationMs = tm.durationMs ?? target.durationMs
          target.resultData = tm.toolResultData ?? target.resultData
          target.containerTaskId = tm.containerTaskId ?? target.containerTaskId
        }
      }
      toolMessages.push(tm)
      i++
    }
    absorbed.push(assistant, ...toolMessages)
  }
  const result: Message[] = []
  let j = 0
  while (j < absorbed.length) {
    const msg = absorbed[j]
    if (msg.role !== 'assistant') {
      result.push(msg)
      j++
      continue
    }
    const groupStart = j
    while (j < absorbed.length && (absorbed[j].role === 'assistant' || absorbed[j].role === 'tool')) {
      j++
    }
    const group = absorbed.slice(groupStart, j)
    if (group.length === 1) {
      result.push(group[0])
      continue
    }
    const first = group[0]
    const mergedContent = group
      .filter((m) => m.role === 'assistant')
      .map((m) => m.content)
      .filter((c) => c?.trim())
      .join('\n\n')
    const partsByMessage = group.map((m) => (m.parts || []).map((p: any) => ({ ...p })))
    const mergedParts = baselineDedupePartSequences(partsByMessage)
    if (!mergedContent && mergedParts.length === 0) {
      for (const m of group) result.push(m)
      continue
    }
    result.push({
      ...first,
      content: mergedContent,
      parts: mergedParts.length > 0 ? mergedParts : undefined,
    } as Message)
  }
  return result
}

// ---------------------------------------------------------------------------
// 夹具
// ---------------------------------------------------------------------------

const SESSION_ID = 'sess-characterization'
const msg = makeStaticMsgFactory(SESSION_ID)

function toolMsg(id: string, overrides: Partial<Message> = {}): Message {
  return msg(id, { role: 'tool', ...overrides })
}

/** 夹具 A：assistant 与 tool 交错（多轮工具调用的冷路径历史形态） */
function fixtureInterleaved(): Message[] {
  return [
    msg('u-1', { role: 'user', sequence: 1, content: '查一下天气并保存' }),
    msg('a-1', {
      sequence: 2,
      parts: [
        { type: 'tool_call', callId: 'tc-1', name: 'lookup', args: { q: 'weather' }, state: 'streaming', sequence: 0 },
      ],
    }),
    toolMsg('t-1', {
      sequence: 3,
      content: '晴 25°C',
      toolCallId: 'tc-1',
      toolName: 'lookup',
      toolResult: '晴 25°C',
      toolResultData: { temp: 25 },
      durationMs: 120,
      containerTaskId: 'ct-1',
    }),
    msg('a-2', {
      sequence: 4,
      content: '天气已查到',
      parts: [
        { type: 'text', content: '天气已查到', state: 'done', sequence: 0 },
        { type: 'tool_call', callId: 'tc-2', name: 'save', args: {}, state: 'streaming', sequence: 1 },
      ],
    }),
    toolMsg('t-2', {
      sequence: 5,
      toolCallId: 'tc-2',
      toolName: 'save',
      toolError: 'E_TIMEOUT',
      status: 'failed',
      durationMs: 30,
    }),
    toolMsg('t-3', {
      sequence: 6,
      content: '孤儿结果',
      toolCallId: 'tc-orphan',
      toolName: 'noop',
      toolResult: '孤儿结果',
    }),
    msg('a-3', {
      sequence: 7,
      content: '总结',
      parts: [
        { type: 'thinking', content: '想一想', state: 'done', sequence: 0 },
        { type: 'text', content: '总结', state: 'done', sequence: 1 },
      ],
    }),
  ]
}

/** 夹具 B：单条 assistant */
function fixtureSingleAssistant(): Message[] {
  return [
    msg('u-1', { role: 'user', sequence: 1, content: '你好' }),
    msg('a-1', {
      sequence: 2,
      content: '你好！',
      parts: [
        { type: 'thinking', content: '打个招呼', state: 'done', sequence: 0 },
        { type: 'text', content: '你好！', state: 'done', sequence: 1 },
      ],
    }),
  ]
}

/** 夹具 C：以 assistant 结尾（同一次响应拆成两条、无 tool） */
function fixtureEndingWithAssistant(): Message[] {
  return [
    msg('u-1', { role: 'user', sequence: 1, content: '介绍你自己' }),
    msg('a-1', { sequence: 2, content: '第一部分' }),
    msg('a-2', {
      sequence: 3,
      content: '第二部分',
      parts: [{ type: 'text', content: '第二部分', state: 'done', sequence: 0 }],
    }),
  ]
}

/** 流式占位（与 store 的 buildTransientPlaceholder 同构：无 sequence、无 parentId 之外的权威字段） */
function streamingPlaceholder(): Message {
  return {
    id: 's-1',
    sessionId: SESSION_ID,
    role: 'assistant',
    content: '正在生成',
    timestamp: '2026-01-01T00:00:05Z',
    status: 'streaming',
    _lastUpdated: 1765231200000,
    parts: [{ type: 'text', content: '正在生成', state: 'streaming' }],
  } as Message
}

/** 夹具 D：含流式中的末条消息（刷新后历史 + 直跟其后的流式占位，同组） */
function fixtureWithStreamingTail(): Message[] {
  return [
    msg('u-1', { role: 'user', sequence: 1, content: '继续' }),
    msg('a-1', {
      sequence: 2,
      content: '先查',
      parts: [
        { type: 'text', content: '先查', state: 'done', sequence: 0 },
        { type: 'tool_call', callId: 'tc-1', name: 'lookup', args: {}, state: 'streaming', sequence: 1 },
      ],
    }),
    toolMsg('t-1', {
      sequence: 3,
      content: '结果',
      toolCallId: 'tc-1',
      toolName: 'lookup',
      toolResult: '结果',
      durationMs: 8,
    }),
    msg('a-2', {
      sequence: 4,
      content: '已完成正文',
      parts: [{ type: 'text', content: '已完成正文', state: 'done', sequence: 0 }],
    }),
    streamingPlaceholder(),
  ]
}

/** 边界 E：空合并组回退（两条都无正文、无 part → 成员原样入列） */
function fixtureEmptyGroup(): Message[] {
  return [msg('a-1', { sequence: 1 }), msg('a-2', { sequence: 2, content: '   ' })]
}

/** 边界 F：重复 toolCallId / 无匹配 / 无 id 的 tool 消息 */
function fixtureDuplicateCallIds(): Message[] {
  return [
    msg('a-1', {
      sequence: 1,
      parts: [
        { type: 'tool_call', callId: 'tc-1', name: 'a', args: {}, state: 'streaming', sequence: 0 },
        { type: 'tool_call', callId: 'tc-1', name: 'b', args: {}, state: 'streaming', sequence: 1 },
        { type: 'tool_call', callId: 'tc-2', name: 'c', args: {}, state: 'streaming', sequence: 2 },
      ],
    }),
    toolMsg('t-1', { sequence: 2, toolCallId: 'tc-1', toolResult: 'r1', durationMs: 5 }),
    toolMsg('t-2', { sequence: 3, toolCallId: 'tc-1', toolResult: 'r2' }),
    toolMsg('t-3', { sequence: 4, toolCallId: 'tc-404', toolResult: '无匹配' }),
    toolMsg('t-4', { sequence: 5, content: '无 id 的 tool' }),
  ]
}

/** 边界 G：非 assistant/tool 消息分隔各组（首个 assistant 之前的 tool 原样） */
function fixtureSeparatedByOtherRoles(): Message[] {
  return [
    toolMsg('t-lead', { sequence: 1, content: '首条 tool' }),
    msg('a-1', { sequence: 2, content: '第一轮' }),
    msg('sys-1', { role: 'system', sequence: 3, content: '系统通知' }),
    msg('a-2', { sequence: 4, content: '第二轮' }),
    msg('u-1', { role: 'user', sequence: 5, content: '追问' }),
  ]
}

/** 调用后的源 assistant part（注入面：tool 结果就地落在源 part 对象上） */
function assistantSourceParts(input: Message[]): Array<{ id: string; parts: MessagePart[] | undefined }> {
  return input
    .filter((m) => m.role === 'assistant')
    .map((m) => ({ id: m.id, parts: m.parts }))
}

// ---------------------------------------------------------------------------
// 快照基准
// ---------------------------------------------------------------------------

describe('mergeConsecutiveAssistantMessages 特征（重构前固化的现状输出）', () => {
  it('夹具 A：assistant 与 tool 交错', () => {
    const input = fixtureInterleaved()
    expect(mergeConsecutiveAssistantMessages(input)).toMatchInlineSnapshot(`
      [
        {
          "content": "查一下天气并保存",
          "id": "u-1",
          "parentId": null,
          "role": "user",
          "sequence": 1,
          "sessionId": "sess-characterization",
          "status": "completed",
          "timestamp": "2026-01-01T00:00:00Z",
        },
        {
          "content": "天气已查到

      总结",
          "id": "a-1",
          "parentId": null,
          "parts": [
            {
              "args": {
                "q": "weather",
              },
              "callId": "tc-1",
              "containerTaskId": "ct-1",
              "durationMs": 120,
              "error": undefined,
              "name": "lookup",
              "result": "晴 25°C",
              "resultData": {
                "temp": 25,
              },
              "sequence": 0,
              "state": "done",
              "type": "tool_call",
            },
            {
              "content": "天气已查到",
              "sequence": 1,
              "state": "done",
              "type": "text",
            },
            {
              "args": {},
              "callId": "tc-2",
              "containerTaskId": undefined,
              "durationMs": 30,
              "error": "E_TIMEOUT",
              "name": "save",
              "result": undefined,
              "resultData": undefined,
              "sequence": 2,
              "state": "error",
              "type": "tool_call",
            },
            {
              "content": "想一想",
              "sequence": 3,
              "state": "done",
              "type": "thinking",
            },
            {
              "content": "总结",
              "sequence": 4,
              "state": "done",
              "type": "text",
            },
          ],
          "role": "assistant",
          "sequence": 2,
          "sessionId": "sess-characterization",
          "status": "completed",
          "timestamp": "2026-01-01T00:00:00Z",
        },
      ]
    `)
    expect(assistantSourceParts(input)).toMatchInlineSnapshot(`
      [
        {
          "id": "a-1",
          "parts": [
            {
              "args": {
                "q": "weather",
              },
              "callId": "tc-1",
              "containerTaskId": "ct-1",
              "durationMs": 120,
              "error": undefined,
              "name": "lookup",
              "result": "晴 25°C",
              "resultData": {
                "temp": 25,
              },
              "sequence": 0,
              "state": "done",
              "type": "tool_call",
            },
          ],
        },
        {
          "id": "a-2",
          "parts": [
            {
              "content": "天气已查到",
              "sequence": 0,
              "state": "done",
              "type": "text",
            },
            {
              "args": {},
              "callId": "tc-2",
              "containerTaskId": undefined,
              "durationMs": 30,
              "error": "E_TIMEOUT",
              "name": "save",
              "result": undefined,
              "resultData": undefined,
              "sequence": 1,
              "state": "error",
              "type": "tool_call",
            },
          ],
        },
        {
          "id": "a-3",
          "parts": [
            {
              "content": "想一想",
              "sequence": 0,
              "state": "done",
              "type": "thinking",
            },
            {
              "content": "总结",
              "sequence": 1,
              "state": "done",
              "type": "text",
            },
          ],
        },
      ]
    `)
  })

  it('夹具 B：单条 assistant', () => {
    const input = fixtureSingleAssistant()
    expect(mergeConsecutiveAssistantMessages(input)).toMatchInlineSnapshot(`
      [
        {
          "content": "你好",
          "id": "u-1",
          "parentId": null,
          "role": "user",
          "sequence": 1,
          "sessionId": "sess-characterization",
          "status": "completed",
          "timestamp": "2026-01-01T00:00:00Z",
        },
        {
          "content": "你好！",
          "id": "a-1",
          "parentId": null,
          "parts": [
            {
              "content": "打个招呼",
              "sequence": 0,
              "state": "done",
              "type": "thinking",
            },
            {
              "content": "你好！",
              "sequence": 1,
              "state": "done",
              "type": "text",
            },
          ],
          "role": "assistant",
          "sequence": 2,
          "sessionId": "sess-characterization",
          "status": "completed",
          "timestamp": "2026-01-01T00:00:00Z",
        },
      ]
    `)
    expect(assistantSourceParts(input)).toMatchInlineSnapshot(`
      [
        {
          "id": "a-1",
          "parts": [
            {
              "content": "打个招呼",
              "sequence": 0,
              "state": "done",
              "type": "thinking",
            },
            {
              "content": "你好！",
              "sequence": 1,
              "state": "done",
              "type": "text",
            },
          ],
        },
      ]
    `)
  })

  it('夹具 C：以 assistant 结尾', () => {
    const input = fixtureEndingWithAssistant()
    expect(mergeConsecutiveAssistantMessages(input)).toMatchInlineSnapshot(`
      [
        {
          "content": "介绍你自己",
          "id": "u-1",
          "parentId": null,
          "role": "user",
          "sequence": 1,
          "sessionId": "sess-characterization",
          "status": "completed",
          "timestamp": "2026-01-01T00:00:00Z",
        },
        {
          "content": "第一部分

      第二部分",
          "id": "a-1",
          "parentId": null,
          "parts": [
            {
              "content": "第二部分",
              "sequence": 0,
              "state": "done",
              "type": "text",
            },
          ],
          "role": "assistant",
          "sequence": 2,
          "sessionId": "sess-characterization",
          "status": "completed",
          "timestamp": "2026-01-01T00:00:00Z",
        },
      ]
    `)
    expect(assistantSourceParts(input)).toMatchInlineSnapshot(`
      [
        {
          "id": "a-1",
          "parts": undefined,
        },
        {
          "id": "a-2",
          "parts": [
            {
              "content": "第二部分",
              "sequence": 0,
              "state": "done",
              "type": "text",
            },
          ],
        },
      ]
    `)
  })

  it('夹具 D：含流式中的末条消息', () => {
    const input = fixtureWithStreamingTail()
    expect(mergeConsecutiveAssistantMessages(input)).toMatchInlineSnapshot(`
      [
        {
          "content": "继续",
          "id": "u-1",
          "parentId": null,
          "role": "user",
          "sequence": 1,
          "sessionId": "sess-characterization",
          "status": "completed",
          "timestamp": "2026-01-01T00:00:00Z",
        },
        {
          "content": "先查

      已完成正文

      正在生成",
          "id": "a-1",
          "parentId": null,
          "parts": [
            {
              "content": "先查",
              "sequence": 0,
              "state": "done",
              "type": "text",
            },
            {
              "args": {},
              "callId": "tc-1",
              "containerTaskId": undefined,
              "durationMs": 8,
              "error": undefined,
              "name": "lookup",
              "result": "结果",
              "resultData": undefined,
              "sequence": 1,
              "state": "done",
              "type": "tool_call",
            },
            {
              "content": "已完成正文",
              "sequence": 2,
              "state": "done",
              "type": "text",
            },
            {
              "content": "正在生成",
              "sequence": 3,
              "state": "streaming",
              "type": "text",
            },
          ],
          "role": "assistant",
          "sequence": 2,
          "sessionId": "sess-characterization",
          "status": "completed",
          "timestamp": "2026-01-01T00:00:00Z",
        },
      ]
    `)
    expect(assistantSourceParts(input)).toMatchInlineSnapshot(`
      [
        {
          "id": "a-1",
          "parts": [
            {
              "content": "先查",
              "sequence": 0,
              "state": "done",
              "type": "text",
            },
            {
              "args": {},
              "callId": "tc-1",
              "containerTaskId": undefined,
              "durationMs": 8,
              "error": undefined,
              "name": "lookup",
              "result": "结果",
              "resultData": undefined,
              "sequence": 1,
              "state": "done",
              "type": "tool_call",
            },
          ],
        },
        {
          "id": "a-2",
          "parts": [
            {
              "content": "已完成正文",
              "sequence": 0,
              "state": "done",
              "type": "text",
            },
          ],
        },
        {
          "id": "s-1",
          "parts": [
            {
              "content": "正在生成",
              "state": "streaming",
              "type": "text",
            },
          ],
        },
      ]
    `)
  })

  it('边界 E：空合并组回退为成员原样', () => {
    const input = fixtureEmptyGroup()
    expect(mergeConsecutiveAssistantMessages(input)).toMatchInlineSnapshot(`
      [
        {
          "content": "",
          "id": "a-1",
          "parentId": null,
          "parts": undefined,
          "role": "assistant",
          "sequence": 1,
          "sessionId": "sess-characterization",
          "status": "completed",
          "timestamp": "2026-01-01T00:00:00Z",
        },
        {
          "content": "   ",
          "id": "a-2",
          "parentId": null,
          "parts": undefined,
          "role": "assistant",
          "sequence": 2,
          "sessionId": "sess-characterization",
          "status": "completed",
          "timestamp": "2026-01-01T00:00:00Z",
        },
      ]
    `)
  })

  it('边界 F：重复 toolCallId / 无匹配 / 无 id 的 tool 消息', () => {
    const input = fixtureDuplicateCallIds()
    expect(mergeConsecutiveAssistantMessages(input)).toMatchInlineSnapshot(`
      [
        {
          "content": "",
          "id": "a-1",
          "parentId": null,
          "parts": [
            {
              "args": {},
              "callId": "tc-1",
              "containerTaskId": undefined,
              "durationMs": 5,
              "error": undefined,
              "name": "a",
              "result": "r2",
              "resultData": undefined,
              "sequence": 0,
              "state": "done",
              "type": "tool_call",
            },
            {
              "args": {},
              "callId": "tc-1",
              "name": "b",
              "sequence": 1,
              "state": "streaming",
              "type": "tool_call",
            },
            {
              "args": {},
              "callId": "tc-2",
              "name": "c",
              "sequence": 2,
              "state": "streaming",
              "type": "tool_call",
            },
          ],
          "role": "assistant",
          "sequence": 1,
          "sessionId": "sess-characterization",
          "status": "completed",
          "timestamp": "2026-01-01T00:00:00Z",
        },
      ]
    `)
    expect(assistantSourceParts(input)).toMatchInlineSnapshot(`
      [
        {
          "id": "a-1",
          "parts": [
            {
              "args": {},
              "callId": "tc-1",
              "containerTaskId": undefined,
              "durationMs": 5,
              "error": undefined,
              "name": "a",
              "result": "r2",
              "resultData": undefined,
              "sequence": 0,
              "state": "done",
              "type": "tool_call",
            },
            {
              "args": {},
              "callId": "tc-1",
              "name": "b",
              "sequence": 1,
              "state": "streaming",
              "type": "tool_call",
            },
            {
              "args": {},
              "callId": "tc-2",
              "name": "c",
              "sequence": 2,
              "state": "streaming",
              "type": "tool_call",
            },
          ],
        },
      ]
    `)
  })

  it('边界 G：非 assistant/tool 消息分隔各组', () => {
    const input = fixtureSeparatedByOtherRoles()
    expect(mergeConsecutiveAssistantMessages(input)).toMatchInlineSnapshot(`
      [
        {
          "content": "首条 tool",
          "id": "t-lead",
          "parentId": null,
          "role": "tool",
          "sequence": 1,
          "sessionId": "sess-characterization",
          "status": "completed",
          "timestamp": "2026-01-01T00:00:00Z",
        },
        {
          "content": "第一轮",
          "id": "a-1",
          "parentId": null,
          "parts": undefined,
          "role": "assistant",
          "sequence": 2,
          "sessionId": "sess-characterization",
          "status": "completed",
          "timestamp": "2026-01-01T00:00:00Z",
        },
        {
          "content": "系统通知",
          "id": "sys-1",
          "parentId": null,
          "role": "system",
          "sequence": 3,
          "sessionId": "sess-characterization",
          "status": "completed",
          "timestamp": "2026-01-01T00:00:00Z",
        },
        {
          "content": "第二轮",
          "id": "a-2",
          "parentId": null,
          "parts": undefined,
          "role": "assistant",
          "sequence": 4,
          "sessionId": "sess-characterization",
          "status": "completed",
          "timestamp": "2026-01-01T00:00:00Z",
        },
        {
          "content": "追问",
          "id": "u-1",
          "parentId": null,
          "role": "user",
          "sequence": 5,
          "sessionId": "sess-characterization",
          "status": "completed",
          "timestamp": "2026-01-01T00:00:00Z",
        },
      ]
    `)
  })

  it('边界 H：空数组与单条消息原数组透传', () => {
    const empty: Message[] = []
    expect(mergeConsecutiveAssistantMessages(empty)).toBe(empty)

    const single = [msg('a-1', { sequence: 1, content: '只有我' })]
    expect(mergeConsecutiveAssistantMessages(single)).toBe(single)
  })
})

// ---------------------------------------------------------------------------
// 差分基准：种子化随机消息流
// ---------------------------------------------------------------------------

/** 种子化 PRNG（mulberry32）：随机流可复现，失败可按种子重放 */
function mulberry32(seed: number): () => number {
  let a = seed >>> 0
  return () => {
    a = (a + 0x6d2b79f5) >>> 0
    let t = a
    t = Math.imul(t ^ (t >>> 15), t | 1)
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

function pick<T>(rand: () => number, items: readonly T[]): T {
  return items[Math.floor(rand() * items.length)]
}

function int(rand: () => number, maxExclusive: number): number {
  return Math.floor(rand() * maxExclusive)
}

const CALL_IDS = ['tc-1', 'tc-2', 'tc-3', ''] as const
const PART_STATES = ['streaming', 'done'] as const
const TOOL_CALL_STATES = ['streaming', 'calling', 'done', 'error', 'cancelled'] as const

function randomText(rand: () => number): string {
  return pick(rand, ['', '  ', '\n', '正文', '回答', `x`.repeat(1 + int(rand, 6))])
}

function randomParts(rand: () => number): MessagePart[] | undefined {
  if (rand() < 0.35) return undefined
  const parts: MessagePart[] = []
  const count = int(rand, 4)
  for (let k = 0; k < count; k++) {
    // 小值域 sequence：跨消息同值冲突（续接分支）高频出现
    const sequence = rand() < 0.6 ? { sequence: int(rand, 5) } : {}
    const kind = pick(rand, ['text', 'thinking', 'tool_call', 'system'] as const)
    if (kind === 'text') {
      parts.push({ type: 'text', content: randomText(rand), state: pick(rand, PART_STATES), ...sequence })
    } else if (kind === 'thinking') {
      parts.push({
        type: 'thinking',
        content: randomText(rand),
        state: pick(rand, PART_STATES),
        ...(rand() < 0.3 ? { durationMs: int(rand, 50) } : {}),
        ...sequence,
      })
    } else if (kind === 'tool_call') {
      parts.push({
        type: 'tool_call',
        callId: pick(rand, CALL_IDS),
        name: 'tool',
        args: {},
        state: pick(rand, TOOL_CALL_STATES),
        ...(rand() < 0.2 ? { result: randomText(rand) } : {}),
        ...(rand() < 0.2 ? { resultData: { ok: true } } : {}),
        ...(rand() < 0.2 ? { error: 'E_PART' } : {}),
        ...(rand() < 0.2 ? { durationMs: int(rand, 99) } : {}),
        ...(rand() < 0.2 ? { containerTaskId: 'ct-part' } : {}),
        ...sequence,
      })
    } else {
      parts.push({
        type: 'system',
        content: randomText(rand),
        level: pick(rand, ['info', 'warning', 'error'] as const),
        notificationType: 'task_notification',
        ...sequence,
      })
    }
  }
  return parts
}

function randomMessage(rand: () => number, n: number): Message {
  const role = pick(rand, ['user', 'assistant', 'assistant', 'tool', 'system'] as const)
  const base = {
    id: `m-${n}`,
    sessionId: SESSION_ID,
    role,
    timestamp: `2026-12-09T00:00:${String(n % 60).padStart(2, '0')}Z`,
    ...(rand() < 0.85 ? { sequence: n } : {}),
    // 稀有的显式 undefined：覆盖 content 可空分支（c?.trim()）
    ...(rand() < 0.05 ? {} : { content: randomText(rand) }),
    ...(rand() < 0.5 ? { status: pick(rand, ['completed', 'streaming', 'failed'] as const) } : {}),
  }
  if (role === 'tool') {
    return {
      ...base,
      ...(rand() < 0.8 ? { toolCallId: pick(rand, [...CALL_IDS, 'tc-404']) } : {}),
      toolName: 'tool',
      ...(rand() < 0.5 ? { toolResult: randomText(rand) } : {}),
      ...(rand() < 0.3 ? { toolError: 'E_FAIL' } : {}),
      ...(rand() < 0.3 ? { toolResultData: { ok: true } } : {}),
      ...(rand() < 0.3 ? { durationMs: int(rand, 100) } : {}),
      ...(rand() < 0.2 ? { containerTaskId: 'ct-1' } : {}),
    } as Message
  }
  if (role === 'assistant') {
    const parts = randomParts(rand)
    return {
      ...base,
      ...(parts !== undefined ? { parts } : {}),
      ...(rand() < 0.1 ? { error: { message: 'boom' } as never } : {}),
      ...(rand() < 0.05 ? { toolCallId: 'tc-1' } : {}),
      ...(rand() < 0.05 ? { toolResultData: { stray: 1 } } : {}),
    } as Message
  }
  return base as Message
}

function randomMessages(rand: () => number, count: number): Message[] {
  return Array.from({ length: count }, (_, n) => randomMessage(rand, n))
}

/** 消息流演变一步：追加 / 替换 / 删除 / 相邻换位 / 流式增量 */
function evolve(rand: () => number, live: Message[], nextId: number): void {
  const op =
    live.length === 0 ? 'append' : pick(rand, ['append', 'replace', 'remove', 'swap', 'stream'] as const)
  const at = int(rand, live.length)
  switch (op) {
    case 'append':
      live.push(randomMessage(rand, nextId))
      return
    case 'replace':
      live[at] = randomMessage(rand, nextId)
      return
    case 'remove':
      live.splice(at, 1)
      return
    case 'swap':
      if (at + 1 < live.length) {
        [live[at], live[at + 1]] = [live[at + 1], live[at]]
      }
      return
    case 'stream': {
      // 流式增量：只有正在变的那条换新对象，其余保持身份（store 不可变更新的形态）
      const target = live[at]
      live[at] = {
        ...target,
        _lastUpdated: nextId,
        parts: (target.parts ?? []).map((p) =>
          p.type === 'text' || p.type === 'thinking'
            ? { ...p, content: p.content + 'Δ', state: 'streaming' as const }
            : p,
        ),
      }
    }
  }
}

/** live 交给被测实现、其结构化克隆交给基线：输出与「调用后的输入」两侧都逐字段深相等 */
function expectSameAsBaseline(live: Message[]): void {
  const reference = structuredClone(live)
  const expected = baselineMerge(reference)
  const actual = mergeConsecutiveAssistantMessages(live)
  expect(actual).toStrictEqual(expected)
  expect(live).toStrictEqual(reference)
}

describe('mergeConsecutiveAssistantMessages 与冻结基线逐字段深相等（差分）', () => {
  it.each([1, 2, 3, 4, 5])('随机消息流（种子 %i）', (seed) => {
    const rand = mulberry32(seed)
    for (let caseIndex = 0; caseIndex < 60; caseIndex++) {
      expectSameAsBaseline(randomMessages(rand, int(rand, 12)))
    }
  })

  it.each([11, 12, 13])('消息流逐步演变：追加/替换/删除/换位/流式增量（种子 %i）', (seed) => {
    const rand = mulberry32(seed)
    const live = randomMessages(rand, int(rand, 6))
    for (let step = 0; step < 80; step++) {
      expectSameAsBaseline(live)
      evolve(rand, live, 1000 + step)
    }
  })
})
