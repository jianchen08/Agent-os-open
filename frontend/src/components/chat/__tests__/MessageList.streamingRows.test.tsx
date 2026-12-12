/** @feature FP-0.2.流式气泡稳定 流式帧内历史行零重渲染 | @ci: frontend-test
 *
 * FE-3 流式渲染路径 AC-3。
 *
 * 渲染计数探针与真实 MessageItem 同契约：memo + 默认浅比较——它计的是「memo 没
 * 拦住、组件函数体真的又跑了一遍」的次数。帧经真实 store 动作 appendToPart 产生，
 * 数据面走 ChatContainer 同款选择器（useShallow 取当前管道的消息数组）。
 */

import { act, cleanup, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useShallow } from 'zustand/react/shallow'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { makeStaticMsgFactory } from '../../../stores/__tests__/helpers/storeTestMocks'
import { MessageList } from '../MessageList'
import { flushVirtuosoPin, stubVirtuosoScrollMethods, withVirtuosoMock } from './helpers/virtuosoTest'
import type { ExtendedMessageListProps } from '../MessageList'
import type { Message } from '@/types/models'

const probe = vi.hoisted(() => ({
  /** 每条消息行的组件函数体执行次数 */
  renders: new Map<string, number>(),
  /** 每条消息行最近一次渲染收到的 isLast */
  isLastSeen: new Map<string, boolean>(),
}))

vi.mock('../MessageItem', async () => {
  const { memo } = await import('react')
  return {
    MessageItem: memo(function MessageItemRenderProbe({
      message,
      isLast,
    }: {
      message: Message
      isLast: boolean
    }) {
      probe.renders.set(message.id, (probe.renders.get(message.id) ?? 0) + 1)
      probe.isLastSeen.set(message.id, isLast)
      return <div data-testid={`message-item-${message.id}`}>{message.content}</div>
    }),
  }
})

const PIPELINE_ID = 'pipe-streaming-rows'
const STREAM_ID = 'stream-tail'
const msg = makeStaticMsgFactory('sess-streaming-rows')
const EMPTY_MESSAGES: Message[] = []

/** 与 ChatContainer 同款的数据面：useShallow 取当前管道消息数组后交给 MessageList */
function Harness(props: Pick<ExtendedMessageListProps, 'isGenerating' | 'searchQuery'>) {
  const messages = usePipelineMessageStore(
    useShallow((s) => s.messagesByPipeline[PIPELINE_ID] ?? EMPTY_MESSAGES),
  )
  return withVirtuosoMock(<MessageList messages={messages} className="" {...props} />)
}

/** 一轮历史：user → assistant 声明工具 → tool 结果 → assistant 结论（后三条渲染为一个气泡） */
function historyRound(i: number): Message[] {
  const seq = i * 4
  const stamp = `2026-12-09T10:${String(i).padStart(2, '0')}:00Z`
  return [
    msg(`u-${i}`, { role: 'user', sequence: seq + 1, content: `提问 ${i}`, timestamp: stamp }),
    msg(`a-${i}`, {
      sequence: seq + 2,
      timestamp: stamp,
      parts: [{ type: 'tool_call', callId: `tc-${i}`, name: 'lookup', args: {}, state: 'streaming', sequence: 0 }],
    }),
    msg(`t-${i}`, {
      role: 'tool',
      sequence: seq + 3,
      timestamp: stamp,
      toolCallId: `tc-${i}`,
      toolName: 'lookup',
      toolResult: `结果 ${i}`,
    }),
    msg(`b-${i}`, {
      sequence: seq + 4,
      timestamp: stamp,
      content: `结论 ${i}`,
      parts: [{ type: 'text', content: `结论 ${i}`, state: 'done', sequence: 0 }],
    }),
  ]
}

/** 落种：rounds 轮历史 + 一条 user + 流式尾消息（status=streaming、单个 streaming text part） */
function seed(rounds: number): void {
  const history = Array.from({ length: rounds }, (_, i) => historyRound(i)).flat()
  const user = msg('u-tail', {
    role: 'user',
    sequence: rounds * 4 + 1,
    content: '继续',
    timestamp: '2026-12-09T11:00:00Z',
  })
  const tail: Message = {
    ...msg(STREAM_ID, {
      sequence: rounds * 4 + 2,
      content: '流式正文',
      timestamp: '2026-12-09T12:00:00Z',
    }),
    status: 'streaming',
    parts: [{ type: 'text', content: '流式正文', state: 'streaming' }],
  }
  usePipelineMessageStore.setState({
    messagesByPipeline: { [PIPELINE_ID]: [...history, user, tail] },
    activePipelineId: PIPELINE_ID,
  } as never)
}

function streamingIncrement(delta: string): void {
  act(() => {
    usePipelineMessageStore.getState().appendToPart(PIPELINE_ID, STREAM_ID, 0, delta)
  })
}

function renderCounts(): Map<string, number> {
  return new Map(probe.renders)
}

/** 两次快照之间，各消息行新增的渲染次数（只列非零项，按消息 id 升序） */
function renderDelta(before: Map<string, number>): Array<[string, number]> {
  return [...probe.renders]
    .map(([id, count]) => [id, count - (before.get(id) ?? 0)] as [string, number])
    .filter(([, delta]) => delta !== 0)
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
}

beforeEach(() => {
  probe.renders.clear()
  probe.isLastSeen.clear()
  stubVirtuosoScrollMethods()
  vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
    cb(0)
    return 0
  })
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  usePipelineMessageStore.setState({ messagesByPipeline: {}, activePipelineId: null } as never)
})

describe('流式更新一帧：历史消息行的 MessageItem 渲染次数为 0（AC-3）', () => {
  it.each([3, 30])('历史 %i 个气泡：只有流式尾行重渲染，连续两帧皆然', async (rounds) => {
    seed(rounds)
    render(<Harness isGenerating />)
    await flushVirtuosoPin()

    const mounted = renderCounts()
    // 窗口化挂载（AC-7 语义不回退）：挂载面 = 窗口子集，流式尾行钉底在窗口内
    expect(mounted.get(STREAM_ID)).toBe(1)

    streamingIncrement('第一帧')
    expect(renderDelta(mounted)).toEqual([[STREAM_ID, 1]])

    const afterFirstFrame = renderCounts()
    streamingIncrement('第二帧')
    expect(renderDelta(afterFirstFrame)).toEqual([[STREAM_ID, 1]])
  })

  it('对照：改了会下传到每一行的 prop（搜索词），窗口内历史行照常重渲染——探针活着', async () => {
    seed(3)
    const { rerender } = render(<Harness isGenerating searchQuery="" />)
    await flushVirtuosoPin()
    streamingIncrement('增量')
    const before = renderCounts()

    rerender(<Harness isGenerating searchQuery="结论" />)

    const delta = renderDelta(before)
    // 搜索词变化下传到窗口内每一行（窗口外行已卸载，不参与重渲计数）
    const windowIds = delta.map(([id]) => id)
    expect(windowIds).toContain('stream-tail')
    expect(windowIds.length).toBeGreaterThanOrEqual(3)
    for (const [, count] of delta) expect(count).toBeGreaterThanOrEqual(1)
  })

  it('流式期间追加新消息：原尾行按 isLast 翻转重渲染一次，其余历史行仍为 0', async () => {
    seed(3)
    render(<Harness isGenerating />)
    await flushVirtuosoPin()
    expect(probe.isLastSeen.get(STREAM_ID)).toBe(true)

    const before = renderCounts()
    act(() => {
      usePipelineMessageStore.getState().addMessage(
        PIPELINE_ID,
        msg('u-next', {
          role: 'user',
          sequence: 100,
          content: '追问',
          timestamp: '2026-12-09T12:00:01Z',
        }),
      )
    })

    expect(probe.isLastSeen.get(STREAM_ID)).toBe(false)
    expect(renderDelta(before)).toEqual([['stream-tail', 1], ['u-next', 1]])
  })
})
