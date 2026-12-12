// @feature: FP-0.2.〇 管道引擎 | @vision: V6 可即用 | @ci: frontend-test
/**
 * DOM 断言（任务 ffdb6d087487 验收3）：generation_settled 到达后「执行中」
 * 从 DOM 消失；run 级终态回填不闪回；链尾 drain 保持执行中。
 * 真实链路：WS handler → pipelineMessageStore（settled）+ runs 缓存（applyStreamStatus）
 * → deriveIsGenerating 单点判定 → 气泡内 ToolTailActivity 渲染（2026-11-26 执行中指示回气泡内，载具随迁）。runs 快照是外部
 * 服务端状态（TanStack query），测试内以可控替身承载并保留真实写路径。
 */
import { act, render, screen } from '@testing-library/react'
import { useEffect, useState } from 'react'
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { usePipelineRunsQuery } from '@/hooks/queries/usePipelineRunsQuery'
import { deriveIsGenerating } from '@/lib/generationState'
import {
  handleGenerationSettled,
  handlePipelineRoundFinished,
  handleStreamStart,
} from '@/services/websocket/streaming/handlers/streamHandler'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { ComposerSendButton } from '../ComposerSendButton'
import { ToolTailActivity } from '../ToolTailActivity'
import type { ReactNode } from 'react'

const PID = 'pipe-dom-assert'

const runs = vi.hoisted(() => ({
  record: {
    'pipe-dom-assert': {
      pipeline_id: 'pipe-dom-assert',
      run_id: 'r-dom',
      status: 'running',
      started_at: '2026-01-01T00:00:00Z',
    },
  } as Record<string, any>,
  listeners: new Set<() => void>(),
}))

vi.mock('@/hooks/queries/usePipelineRunsQuery', () => ({
  usePipelineRunsQuery: () => {
    const [, tick] = useState(0)
    useEffect(() => {
      const fn = () => tick((x) => x + 1)
      runs.listeners.add(fn)
      return () => {
        runs.listeners.delete(fn)
      }
    }, [])
    return { data: runs.record }
  },
  updatePipelineRunsCache: (updater: (prev: Record<string, any>) => Record<string, any>) => {
    runs.record = updater(runs.record)
    runs.listeners.forEach((l) => l())
  },
  readPipelineRuns: () => runs.record,
  readPipelineStates: () => ({}),
  // 输入区小组件的单管道点拉（FE-10）：挂起态
  usePipelineStateDetailQuery: () => ({ data: undefined }),
  invalidatePipelineRuns: () => {},
  invalidatePipelineStates: () => {},
}))

function Probe(): ReactNode {
  const { data } = usePipelineRunsQuery()
  const settled = usePipelineMessageStore((s) => s.settledByPipeline?.[PID] ?? false)
  const queueDepth = usePipelineMessageStore((s) => s.roundQueueDepthByPipeline?.[PID] ?? 0)
  const streaming = deriveIsGenerating({
    runStatus: data?.[PID]?.status,
    settled,
    roundQueueDepth: queueDepth,
  })
  return <ToolTailActivity streaming={streaming} streamAnchorMs={1_000} />
}

const settledEvent = { type: 'generation_settled', data: { pipeline_id: PID, _threadId: 'thread-x' } }

describe('generation_settled → 执行中指示 DOM 切换', () => {
  beforeEach(() => {
    act(() => {
      runs.record[PID] = { ...runs.record[PID], status: 'running' }
      usePipelineMessageStore.getState().setGenerationSettled(PID, false)
      usePipelineMessageStore.getState().setRoundQueueDepth(PID, 0)
    })
  })

  it('settled 前显示「执行中」→ 事件到达后从 DOM 消失（runs 仍 running 的真实窗口）', () => {
    render(<Probe />)
    expect(screen.getByTestId('tool-tail-activity')).toBeTruthy()
    expect(screen.getByText('执行中')).toBeTruthy()

    act(() => handleGenerationSettled(settledEvent))

    expect(screen.queryByTestId('tool-tail-activity')).toBeNull()
    expect(screen.queryByText('执行中')).toBeNull()
  })

  it('run 级终态回填（round_finished→completed 写缓存）后仍消失——真值回填同值无闪烁', () => {
    render(<Probe />)
    act(() => handleGenerationSettled(settledEvent))
    expect(screen.queryByText('执行中')).toBeNull()

    // 真实接线：handler 内 applyStreamStatus('completed') → updatePipelineRunsCache
    act(() =>
      handlePipelineRoundFinished({
        type: 'pipeline_round_finished',
        data: { pipeline_id: PID, failed: false },
      }),
    )
    expect(runs.record[PID].status).toBe('completed')
    expect(screen.queryByText('执行中')).toBeNull()
  })

  it('settled 但链尾 drain（queue_depth>0）→ 指示保持（收尾快照语义不破坏）', () => {
    render(<Probe />)
    act(() => handleGenerationSettled(settledEvent))
    act(() => usePipelineMessageStore.getState().setRoundQueueDepth(PID, 2))
    expect(screen.getByText('执行中')).toBeTruthy()
  })
})

/** 发送键三态探针：与 ChatContainer 同款合成（stoppingLive 短路 → 单点判定），
 *  断言用户所见——「执行中=红色停止键」「空闲=灰色发送键」。 */
function ComposerProbe(): ReactNode {
  const { data } = usePipelineRunsQuery()
  const settled = usePipelineMessageStore((s) => s.settledByPipeline?.[PID] ?? false)
  const queueDepth = usePipelineMessageStore((s) => s.roundQueueDepthByPipeline?.[PID] ?? 0)
  const stoppingActive = usePipelineMessageStore((s) => s.stoppingByPipeline?.[PID] ?? false)
  const runStatus = data?.[PID]?.status
  const stoppingLive =
    stoppingActive && runStatus !== 'completed' && runStatus !== 'failed' && runStatus !== 'cancelled'
  const isExecuting = stoppingLive
    ? false
    : deriveIsGenerating({ runStatus, settled, roundQueueDepth: queueDepth })
  return (
    <ComposerSendButton
      sendInFlight={false}
      isExecuting={isExecuting}
      hasInputContent={false}
      canSend={false}
      onStopGenerate={() => {}}
      onSend={() => {}}
    />
  )
}

const streamStartOf = (messageId: string, roundIndex?: number) => ({
  type: 'stream_start',
  data: { pipeline_id: PID, _threadId: 'thread-x', message_id: messageId, round_index: roundIndex },
})

describe('发送键三态 × stream_start.round_index（2026-12-08 装机两缺陷）', () => {
  beforeEach(() => {
    act(() => {
      runs.record[PID] = { ...runs.record[PID], status: 'running' }
      usePipelineMessageStore.getState().setGenerationSettled(PID, false)
      usePipelineMessageStore.getState().setRoundQueueDepth(PID, 0)
      usePipelineMessageStore.getState().setStopping(PID, false)
    })
  })

  it('输出收敛后同一 run 又开新轮 → 发送键回到停止态（不再停在灰色发送键出字）', () => {
    render(<ComposerProbe />)
    expect(screen.getByTestId('chat-stop-button')).toBeTruthy()

    act(() => handleGenerationSettled(settledEvent))
    expect(screen.getByTestId('chat-send-button')).toBeTruthy()
    expect((screen.getByTestId('chat-send-button') as HTMLButtonElement).disabled).toBe(true)

    act(() => handleStreamStart(streamStartOf('a_round2', 2)))

    expect(screen.getByTestId('chat-stop-button')).toBeTruthy()
    expect(screen.queryByTestId('chat-send-button')).toBeNull()
  })

  it('点停后的同 run 补跑轮（停止尾轮）→ 不复活停止键/执行中，终态事件后回到发送键', () => {
    render(<ComposerProbe />)
    act(() => usePipelineMessageStore.getState().setStopping(PID, true))
    expect(screen.getByTestId('chat-send-button')).toBeTruthy()

    act(() => handleStreamStart(streamStartOf('a_tail', 2)))
    expect(screen.queryByTestId('chat-stop-button')).toBeNull()
    expect(screen.getByTestId('chat-send-button')).toBeTruthy()

    act(() =>
      handlePipelineRoundFinished({
        type: 'pipeline_round_finished',
        data: { pipeline_id: PID, cancelled: true },
      }),
    )
    expect(screen.getByTestId('chat-send-button')).toBeTruthy()
  })

  it('点停后新 run 首轮（round_index=1）→ 照常回到停止态（停止+排队续跑不受尾轮判定误伤）', () => {
    render(<ComposerProbe />)
    act(() => usePipelineMessageStore.getState().setStopping(PID, true))
    expect(screen.getByTestId('chat-send-button')).toBeTruthy()

    act(() => handleStreamStart(streamStartOf('a_new_run', 1)))

    expect(screen.getByTestId('chat-stop-button')).toBeTruthy()
  })
})
