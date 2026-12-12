/** @feature FP-0.2.流式气泡稳定 流式帧内合并层的身份稳定与工作量上界 | @ci: frontend-test
 *
 * FE-3 流式渲染路径 AC-2 / AC-5（合并层 toRenderableMessages）。
 *
 * 「一帧」= store 里只有流式尾消息换了新对象之后的一次求值。增量经真实 store 动作
 * appendToPart 产生：「未变消息保持对象身份」是 store 不可变更新的既有形态，这里按
 * 真实路径驱动而不是手写一个理想化的数组。
 *
 * 两组区分输入：流式消息自成一组（它前面是 user 消息，对话续问的常态）与流式消息
 * 和历史同组（刷新恢复后流式占位直跟历史 assistant，整组重算的最坏形态）。
 */

import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { toRenderableMessages } from '@/utils/messageDisplay'
import { makeStaticMsgFactory } from '../../stores/__tests__/helpers/storeTestMocks'
import type { Message } from '@/types/models'

const PIPELINE_ID = 'pipe-streaming-frames'
const STREAM_ID = 'stream-tail'
const SESSION_ID = 'sess-streaming-frames'
const msg = makeStaticMsgFactory(SESSION_ID)

/** 单条历史 assistant 的正文长度（未变正文要足够长，join 上界才有区分度） */
const HISTORY_TEXT = '历史正文。'.repeat(80)
const TOOL_RESULT_TEXT = '工具结果。'.repeat(80)
/** 基准规模：一轮 = user + assistant(声明工具) + tool + assistant(结论)，历史 assistant 共 2×轮数 */
const ROUNDS = 3

/**
 * join 字符总量上界 = JOIN_BUDGET_FACTOR × 正在变化消息的正文长度。
 * 依据：合并层对「正在变化的那条」每帧至多做两遍其正文长度的连接（自身入组一遍、
 * 与同组前一成员拼接一遍）；任何未变消息的正文进入 join 都必然超出这个上界——
 * 夹具里未变正文总长是流式正文的数十倍以上（下方夹具自检守住这一点）。
 */
const JOIN_BUDGET_FACTOR = 2

/** 取当前帧：与 MessageList 的求值入口同一个函数、同一份 store 数组 */
function currentFrame(): Message[] {
  return toRenderableMessages(usePipelineMessageStore.getState().messagesByPipeline[PIPELINE_ID])
}

/** 流式增量一帧：只有流式尾消息换新对象（真实 store 动作） */
function streamingIncrement(delta: string): void {
  usePipelineMessageStore.getState().appendToPart(PIPELINE_ID, STREAM_ID, 0, delta)
}

/** 正在变化的消息正文长度（流式 text part 的累计内容） */
function streamingTextLength(): number {
  const part = usePipelineMessageStore
    .getState()
    .messagesByPipeline[PIPELINE_ID].find((m) => m.id === STREAM_ID)?.parts?.[0]
  return typeof part?.content === 'string' ? part.content.length : 0
}

/** 一帧内 Array.prototype.join 被喂入的字符总量 */
function measureJoinChars(frame: () => void): number {
  const original = Array.prototype.join
  let chars = 0
  Array.prototype.join = function (this: unknown[], separator?: string): string {
    for (const item of this) {
      if (typeof item === 'string') chars += item.length
    }
    return original.call(this, separator)
  } as typeof original
  try {
    frame()
  } finally {
    Array.prototype.join = original
  }
  return chars
}

/** 给消息的 content 装读取计数（getter）：一帧内「这些消息的正文被读了多少次」 */
function countContentReads(messages: Message[]): () => number {
  let reads = 0
  for (const m of messages) {
    const value = m.content
    Object.defineProperty(m, 'content', {
      enumerable: true,
      configurable: true,
      get: () => {
        reads += 1
        return value
      },
    })
  }
  return () => reads
}

/** 相对上一帧新出现的渲染行数：行对象换了引用，或其 parts 数组换了引用 */
function countNewRows(previous: Message[], current: Message[]): number {
  let fresh = 0
  for (let i = 0; i < current.length; i++) {
    if (current[i] !== previous[i] || current[i]?.parts !== previous[i]?.parts) fresh += 1
  }
  return fresh
}

/** 一轮历史：后三条（assistant 声明 → tool 结果 → assistant 结论）合并为一个气泡 */
function historyRound(i: number): Message[] {
  const seq = i * 4
  const stamp = `2026-12-09T10:${String(i).padStart(2, '0')}:00Z`
  return [
    msg(`u-${i}`, { role: 'user', sequence: seq + 1, content: `提问 ${i}`, timestamp: stamp }),
    msg(`a-${i}`, {
      sequence: seq + 2,
      content: HISTORY_TEXT,
      timestamp: stamp,
      parts: [
        { type: 'tool_call', callId: `tc-${i}`, name: 'lookup', args: {}, state: 'streaming', sequence: 0 },
      ],
    }),
    msg(`t-${i}`, {
      role: 'tool',
      sequence: seq + 3,
      content: TOOL_RESULT_TEXT,
      timestamp: stamp,
      toolCallId: `tc-${i}`,
      toolName: 'lookup',
      toolResult: TOOL_RESULT_TEXT,
      durationMs: i + 1,
    }),
    msg(`b-${i}`, {
      sequence: seq + 4,
      content: HISTORY_TEXT,
      timestamp: stamp,
      parts: [{ type: 'text', content: HISTORY_TEXT, state: 'done', sequence: 0 }],
    }),
  ]
}

/** 流式尾消息（占位形态：无 sequence、status=streaming、单个 streaming text part） */
function streamingTail(): Message {
  return {
    id: STREAM_ID,
    sessionId: SESSION_ID,
    role: 'assistant',
    content: '流式正文',
    timestamp: '2026-12-09T12:00:00Z',
    status: 'streaming',
    parts: [{ type: 'text', content: '流式正文', state: 'streaming' }],
  } as Message
}

/** 落种：rounds 轮历史 + 流式尾消息；sharesGroup=true 时流式消息直跟历史（同组） */
function seed(rounds: number, sharesGroup: boolean): void {
  const history = Array.from({ length: rounds }, (_, i) => historyRound(i)).flat()
  const separator = sharesGroup
    ? []
    : [msg('u-tail', { role: 'user', sequence: rounds * 4 + 1, content: '继续', timestamp: '2026-12-09T11:00:00Z' })]
  usePipelineMessageStore.setState({
    messagesByPipeline: { [PIPELINE_ID]: [...history, ...separator, streamingTail()] },
    activePipelineId: PIPELINE_ID,
  } as never)
}

const VARIANTS: ReadonlyArray<readonly [label: string, sharesGroup: boolean]> = [
  ['流式消息自成一组', false],
  ['流式消息与历史同组', true],
]

beforeEach(() => {
  usePipelineMessageStore.setState({ messagesByPipeline: {}, activePipelineId: null } as never)
})

afterEach(() => {
  usePipelineMessageStore.setState({ messagesByPipeline: {}, activePipelineId: null } as never)
})

describe('流式一帧：未变 assistant 行身份稳定（AC-2）', () => {
  it.each(VARIANTS)('%s：未变 assistant 行及其 parts 数组与上一帧引用相等', (_label, sharesGroup) => {
    seed(ROUNDS, sharesGroup)
    const frame1 = currentFrame()
    // 夹具自检：assistant 行 = 每轮历史一个气泡；流式消息自成一组时再多一行
    const streamingRows = sharesGroup ? 0 : 1
    expect(frame1.filter((row) => row.role === 'assistant').length).toBe(ROUNDS + streamingRows)

    streamingIncrement('增量')
    const frame2 = currentFrame()

    expect(frame2).toHaveLength(frame1.length)
    frame1.slice(0, -1).forEach((row, index) => {
      if (row.role !== 'assistant') return
      expect(frame2[index], `行 ${row.id}`).toBe(row)
      expect(frame2[index]?.parts, `行 ${row.id} 的 parts`).toBe(row.parts)
    })
    // 尾行确实变了（帧不是空转）
    expect(frame2[frame2.length - 1]).not.toBe(frame1[frame1.length - 1])
  })

  it('变化落在历史中段：只有所在那一行换新，其余行引用不变', () => {
    seed(ROUNDS, false)
    const frame1 = currentFrame()
    const changed = frame1.findIndex((row) => row.id === 'a-1')

    usePipelineMessageStore.getState().updateMessage(PIPELINE_ID, 'b-1', {
      content: '被改写的历史正文',
      parts: [{ type: 'text', content: '被改写的历史正文', state: 'done', sequence: 0 }],
    })
    const frame2 = currentFrame()

    expect(frame2[changed]?.content).toContain('被改写的历史正文')
    frame1.forEach((row, index) => {
      if (index === changed) return
      expect(frame2[index], `行 ${row.id}`).toBe(row)
    })
  })

  it('没有任何消息变化的重复求值：零新行对象', () => {
    seed(ROUNDS, false)
    const frame1 = currentFrame()
    const frame1Again = currentFrame()
    expect(countNewRows(frame1, frame1Again)).toBe(0)
    frame1Again.forEach((row, index) => expect(row).toBe(frame1[index]))
  })

  it('tool 结果更新（换新 tool 消息对象）：身份元组校验打破缓存命中，注入值跟随新结果', () => {
    // 缓存可靠性的反证钉子（FE-2 写入点审计核实项）：就地注入让 part 对象非严格
    // 不可变，但注入字段是身份已校验 tool 元组的纯派生——派生源一变，store 不可变
    // 更新必让 tool 消息换新对象，命中条件（对象身份元组）必失效。此用例若出现
    // 「命中缓存带回旧注入值」即失败。
    seed(ROUNDS, false)
    const frame1 = currentFrame()
    const partBefore = frame1.find((row) => row.id === 'a-0')?.parts?.find((p) => p.type === 'tool_call')
    // 夹具自检：首帧已把 t-0 的结果就地注入 tool_call part（现状契约）
    expect(partBefore?.result).toBe(TOOL_RESULT_TEXT)

    // store 不可变更新：tool 消息换新对象（toolResult 变），store 里的 part 对象不动
    usePipelineMessageStore.getState().updateMessage(PIPELINE_ID, 't-0', {
      toolResult: '更新后的结果',
      content: '更新后的结果',
    })
    const frame2 = currentFrame()
    const rowAfter = frame2.find((row) => row.id === 'a-0')
    const partAfter = rowAfter?.parts?.find((p) => p.type === 'tool_call')

    expect(rowAfter, 'a-0 行随 tool 结果更新换新对象').not.toBe(frame1.find((row) => row.id === 'a-0'))
    expect(partAfter?.result, '注入值跟随新 tool 消息').toBe('更新后的结果')
    expect(partAfter?.state).toBe('done')
  })
})

describe('流式一帧：未变消息所在分组不发生全文 join（AC-2）', () => {
  it.each(VARIANTS)('%s：join 字符总量不超过正在变化消息正文长度的小常数倍', (_label, sharesGroup) => {
    seed(ROUNDS, sharesGroup)
    currentFrame()
    streamingIncrement('增量')

    const changedLength = streamingTextLength()
    // 夹具自检：未变正文远重于上界，上界一旦被历史 join 命中就会破
    const historyChars = usePipelineMessageStore
      .getState()
      .messagesByPipeline[PIPELINE_ID].filter((m) => m.id !== STREAM_ID)
      .reduce((sum, m) => sum + m.content.length, 0)
    expect(historyChars).toBeGreaterThan(JOIN_BUDGET_FACTOR * changedLength * 10)

    const joinChars = measureJoinChars(currentFrame)
    expect(joinChars, `${_label}：帧内 join 字符总量`).toBeLessThanOrEqual(JOIN_BUDGET_FACTOR * changedLength)
  })

  it.each(VARIANTS)('%s：未变消息的正文在帧内一次都不被读取', (_label, sharesGroup) => {
    seed(ROUNDS, sharesGroup)
    currentFrame()
    const historyMessages = usePipelineMessageStore
      .getState()
      .messagesByPipeline[PIPELINE_ID].filter((m) => m.id !== STREAM_ID)
    const contentReads = countContentReads(historyMessages)

    streamingIncrement('增量')
    const readsBeforeFrame = contentReads()
    const frame = currentFrame()

    // join 只是全文重做的一种写法；换成分次拼接同样要读历史正文——这里直接卡读取本身
    expect(contentReads(), `${_label}：帧内读取未变正文的次数`).toBe(readsBeforeFrame)
    expect(frame.length).toBeGreaterThan(0)
  })
})

describe('流式一帧：单帧新建的消息对象数与规模无关（AC-5）', () => {
  it.each(VARIANTS)('%s：历史 assistant n 条与 10×n 条，单帧新行数相等', (_label, sharesGroup) => {
    const scales = [ROUNDS, ROUNDS * 10].map((rounds) => {
      seed(rounds, sharesGroup)
      const historyAssistants = usePipelineMessageStore
        .getState()
        .messagesByPipeline[PIPELINE_ID].filter((m) => m.role === 'assistant' && m.id !== STREAM_ID).length
      const frame1 = currentFrame()
      streamingIncrement('增量')
      return { historyAssistants, newRows: countNewRows(frame1, currentFrame()) }
    })
    // 夹具自检：两组规模的历史 assistant 条数确为 10 倍
    expect(scales[1]?.historyAssistants, `${_label}：历史 assistant 条数`).toBe(
      scales[0]?.historyAssistants ? scales[0].historyAssistants * 10 : 0,
    )
    expect(scales[1]?.newRows, `${_label}：两组规模的单帧新行数`).toBe(scales[0]?.newRows)
    // 上界依据：一帧只有一条消息在变，含它的渲染行至多一行
    expect(scales[1]?.newRows, `${_label}：单帧新行数上界`).toBeLessThanOrEqual(1)
  })
})
