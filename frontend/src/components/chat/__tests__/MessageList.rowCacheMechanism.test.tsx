/** @feature FP-0.2.流式气泡稳定 行元素缓存机制生效 | @ci: frontend-test
 *
 * FE-3 流式渲染路径 AC-3 的**机制层**验收（调度方验收发现补钉）：
 * 既有 `MessageList.streamingRows.test.tsx` 的探针与真实 MessageItem 同契约（memo +
 * 默认浅比较），它只能证明「没有超出 memo 的渲染」——memo 本身已能挡住未变行的
 * 组件函数体，证明不了行元素缓存（引用相等的 React 元素让 React 跳过整棵子树）真的
 * 命中。本文件改用**不套 memo** 的探针：未变行若仍被重建，探针函数体会逐帧重跑，
 * 计数立刻暴露缓存空转（修复前 ctx 每帧新建 → `cached.ctx === ctx` 恒假 → 本文件必红）。
 *
 * 另含 `useMessageRowCache` 的单元断言：字段全等的逐帧新字面量必须拿到同一 ctx 引用，
 * 任一字段变化必须换新引用。
 */

import { act, cleanup, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useShallow } from 'zustand/react/shallow'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { makeStaticMsgFactory } from '../../../stores/__tests__/helpers/storeTestMocks'
import { useMessageRowCache, type MessageRowContext } from '../hooks/useMessageRowCache'
import { MessageList } from '../MessageList'
import { flushVirtuosoPin, stubVirtuosoScrollMethods, withVirtuosoMock } from './helpers/virtuosoTest'
import type { ExtendedMessageListProps } from '../MessageList'
import type { Message } from '@/types/models'

const probe = vi.hoisted(() => ({
  /** 每条消息行的组件函数体执行次数（探针不套 memo：行元素被重建就会重跑） */
  renders: new Map<string, number>(),
}))

vi.mock('../MessageItem', () => ({
  MessageItem: function MessageItemRenderProbe({ message }: { message: Message }) {
    probe.renders.set(message.id, (probe.renders.get(message.id) ?? 0) + 1)
    return <div data-testid={`message-item-${message.id}`}>{message.content}</div>
  },
}))

const PIPELINE_ID = 'pipe-rowcache-mechanism'
const STREAM_ID = 'stream-tail'
const msg = makeStaticMsgFactory('sess-rowcache-mechanism')
const EMPTY_MESSAGES: Message[] = []

/** 与 ChatContainer 同款的数据面：useShallow 取当前管道消息数组后交给 MessageList */
function Harness(props: Pick<ExtendedMessageListProps, 'isGenerating' | 'searchQuery'>) {
  const messages = usePipelineMessageStore(
    useShallow((s) => s.messagesByPipeline[PIPELINE_ID] ?? EMPTY_MESSAGES),
  )
  return withVirtuosoMock(<MessageList messages={messages} className="" {...props} />)
}

/** 一轮历史：user → assistant 结论（两条行） */
function historyRound(i: number): Message[] {
  const seq = i * 2
  const stamp = `2026-12-09T10:${String(i).padStart(2, '0')}:00Z`
  return [
    msg(`u-${i}`, { role: 'user', sequence: seq + 1, content: `提问 ${i}`, timestamp: stamp }),
    msg(`b-${i}`, {
      sequence: seq + 2,
      timestamp: stamp,
      content: `结论 ${i}`,
      parts: [{ type: 'text', content: `结论 ${i}`, state: 'done', sequence: 0 }],
    }),
  ]
}

function seed(rounds: number): void {
  const history = Array.from({ length: rounds }, (_, i) => historyRound(i)).flat()
  const user = msg('u-tail', {
    role: 'user',
    sequence: rounds * 2 + 1,
    content: '继续',
    timestamp: '2026-12-09T11:00:00Z',
  })
  const tail: Message = {
    ...msg(STREAM_ID, {
      sequence: rounds * 2 + 2,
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

function renderDelta(before: Map<string, number>): Array<[string, number]> {
  return [...probe.renders]
    .map(([id, count]) => [id, count - (before.get(id) ?? 0)] as [string, number])
    .filter(([, delta]) => delta !== 0)
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
}

beforeEach(() => {
  probe.renders.clear()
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

describe('行元素缓存机制：无 memo 探针下未变行也不重建（缓存真命中）', () => {
  it.each([3, 30])('历史 %i 个气泡：流式两帧都只有尾行重建，未变行零重建', async (rounds) => {
    seed(rounds)
    render(<Harness isGenerating />)
    await flushVirtuosoPin()

    const mounted = new Map(probe.renders)
    // 窗口化挂载：挂载面 = 窗口子集；流式尾行钉底在窗口内（行元素引用复用
    // 机制保留，FP-MSGLIST-VIRT AC-7 裁定 rowCache 不退役）
    expect(mounted.get(STREAM_ID)).toBe(1)

    streamingIncrement('第一帧')
    expect(renderDelta(mounted)).toEqual([[STREAM_ID, 1]])

    const afterFirstFrame = new Map(probe.renders)
    streamingIncrement('第二帧')
    expect(renderDelta(afterFirstFrame)).toEqual([[STREAM_ID, 1]])
  })

  it('对照：上下文变化（搜索词）时窗口内行照常重建——探针活着，缓存不是"永不失效"', async () => {
    seed(3)
    const { rerender } = render(<Harness isGenerating searchQuery="" />)
    await flushVirtuosoPin()
    streamingIncrement('增量')
    const before = new Map(probe.renders)

    rerender(<Harness isGenerating searchQuery="结论" />)

    const delta = renderDelta(before)
    // 搜索词变化下传到窗口内每一行（窗口外行已卸载，不参与重建计数）
    const windowIds = delta.map(([id]) => id)
    expect(windowIds).toContain(STREAM_ID)
    expect(windowIds.length).toBeGreaterThanOrEqual(3)
    for (const [, count] of delta) expect(count).toBeGreaterThanOrEqual(1)
  })
})

describe('useMessageRowCache：ctx 按字段去重（逐帧新字面量拿同一引用）', () => {
  const seen: MessageRowContext[] = []

  function HookProbe(props: { searchQuery?: string; highlighted: string | null }) {
    const cache = useMessageRowCache({
      isGenerating: true,
      searchQuery: props.searchQuery,
      highlightedMessageId: props.highlighted,
      activePipelineId: 'pipe-x',
    })
    seen.push(cache.ctx)
    return null
  }

  it('字段全等的连续渲染 → 同一 ctx 引用；字段变化 → 换新引用', () => {
    seen.length = 0
    const { rerender } = render(<HookProbe searchQuery="" highlighted={null} />)
    rerender(<HookProbe searchQuery="" highlighted={null} />)
    rerender(<HookProbe searchQuery="" highlighted={null} />)
    expect(seen).toHaveLength(3)
    expect(seen[1]).toBe(seen[0])
    expect(seen[2]).toBe(seen[0])

    rerender(<HookProbe searchQuery="结论" highlighted={null} />)
    expect(seen[3]).not.toBe(seen[0])
    rerender(<HookProbe searchQuery="结论" highlighted={null} />)
    expect(seen[4]).toBe(seen[3])

    rerender(<HookProbe searchQuery="结论" highlighted="m1" />)
    expect(seen[5]).not.toBe(seen[3])
  })
})
