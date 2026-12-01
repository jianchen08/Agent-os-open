/** @feature FP-0.2.流式气泡稳定 执行态真值源 | @ci: frontend-test */
/**
 * 90s 流式看门狗的压缩豁免（2026-11-24）
 *
 * 装机实证（管道 7fb38fe89e82，2026-11-24 10:01）：上下文压缩发生在轮次
 * 开始之后、LLM 首块之前——prepare 步内的分钟级同步调用，整段无流式产出。
 * 看门狗把「消息挂 streaming 超 90s」一律判为断流强收尾，于是「压缩中」
 * 占位气泡在第 90s 被撤，其后到 LLM 开始输出之间整段空白。
 *
 * 契约：
 * - 压缩中（compressingByPipeline[pipeline]=true）看门狗不掐流式态，
 *   占位气泡与「压缩中」全程保留；
 * - compression_ended 后按新预算重新计时（rearmStreamWatchdog）：压缩后
 *   的模型等待期拿完整的 90s，而非沿用压缩前的剩余预算；
 * - 无压缩时既有护栏不变：90s 仍是强收尾判定点。
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { resetStreamingStore } from './helpers/streamingStoreKit'

vi.mock('@/utils/logger', async () => (await import('../../../../../stores/__tests__/helpers/storeTestMocks')).loggerMockFull())

vi.mock('@/services/api/session', async () => (await import('../../../../../stores/__tests__/helpers/storeTestMocks')).apiSessionMockFull())

vi.mock('@/utils/retry', async () => (await import('../../../../../stores/__tests__/helpers/storeTestMocks')).retryMockBase())

const applyStreamStatusMock = vi.fn()
vi.mock('@/stores/pipelineRegistryStore', () => ({
  usePipelineRegistryStore: {
    getState: () => ({ applyStreamStatus: applyStreamStatusMock }),
  },
}))

const PIPELINE_ID = 'pipe-watchdog-compression-001'
const MESSAGE_ID = 'msg_watchdog_compression_01'
const THREAD_ID = 'thread-watchdog-compression-001'
const WATCHDOG_MS = 90_000

function makeEvent(eventType: string, data: Record<string, any>) {
  return {
    type: eventType,
    data: {
      pipeline_id: PIPELINE_ID,
      _threadId: THREAD_ID,
      ...data,
    },
  }
}

describe('90s 流式看门狗的压缩豁免', () => {
  let usePipelineMessageStore: any
  let handleStreamStart: any
  let rearmStreamWatchdog: any

  beforeEach(async () => {
    vi.useFakeTimers()
    usePipelineMessageStore = await resetStreamingStore(PIPELINE_ID, THREAD_ID, PIPELINE_ID)
    const mod = await import('@/services/websocket/streaming/handlers')
    handleStreamStart = mod.handleStreamStart
    rearmStreamWatchdog = mod.rearmStreamWatchdog
    applyStreamStatusMock.mockClear()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
    delete (window as any).__pipelineStore
  })

  const isStreaming = () =>
    usePipelineMessageStore.getState().streamingState[PIPELINE_ID]?.isStreaming ?? false
  const isCompressing = () => usePipelineMessageStore.getState().isCompressing(PIPELINE_ID)
  const placeholderStatus = () =>
    usePipelineMessageStore.getState().getMessages(PIPELINE_ID).find((m: any) => m.id === MESSAGE_ID)?.status
  const setCompressing = (on: boolean) =>
    usePipelineMessageStore.getState().setCompressing(PIPELINE_ID, on)
  const elapse = (ms: number) => vi.advanceTimersByTime(ms)

  it('压缩期间看门狗不掐流式态（占位气泡保留「压缩中」渲染条件）', () => {
    handleStreamStart(makeEvent('stream_start', { message_id: MESSAGE_ID }))
    setCompressing(true)

    elapse(WATCHDOG_MS + 1)

    expect(isStreaming()).toBe(true)
    expect(placeholderStatus()).toBe('streaming')
    expect(isCompressing()).toBe(true)
  })

  it('压缩跨越多个 90s 周期仍不掐（分钟级压缩全程保留）', () => {
    handleStreamStart(makeEvent('stream_start', { message_id: MESSAGE_ID }))
    setCompressing(true)

    elapse(WATCHDOG_MS * 5)

    expect(isStreaming()).toBe(true)
    expect(placeholderStatus()).toBe('streaming')
  })

  it('对照：无压缩时 90s 照常强收尾（既有断流护栏不变）', () => {
    handleStreamStart(makeEvent('stream_start', { message_id: MESSAGE_ID }))

    elapse(WATCHDOG_MS - 1)
    expect(isStreaming()).toBe(true)
    elapse(1)

    expect(isStreaming()).toBe(false)
  })

  it('压缩结束重新计时：新预算未到点不掐，到点才恢复护栏', () => {
    handleStreamStart(makeEvent('stream_start', { message_id: MESSAGE_ID }))
    setCompressing(true)
    elapse(WATCHDOG_MS * 2 + 30_000) // 压缩 3.5 分钟，早已越过原 90s 判定点
    setCompressing(false)
    rearmStreamWatchdog(PIPELINE_ID)

    elapse(WATCHDOG_MS - 1)
    expect(isStreaming()).toBe(true)
    elapse(1)
    expect(isStreaming()).toBe(false)
  })

  it('压缩结束后消息已收尾（轮间生成态）：重置的看门狗维持生成态', () => {
    handleStreamStart(makeEvent('stream_start', { message_id: MESSAGE_ID }))
    setCompressing(true)
    elapse(WATCHDOG_MS)
    setCompressing(false)
    // 压缩后该轮无产出即收尾（消息 completed），run 仍在跑
    usePipelineMessageStore.getState().updateMessage(PIPELINE_ID, MESSAGE_ID, { status: 'completed' })
    rearmStreamWatchdog(PIPELINE_ID)

    elapse(WATCHDOG_MS + 1)

    expect(isStreaming()).toBe(true)
  })

  it('压缩已结束而 ended 事件丢失：续期重查在下个周期恢复护栏（不留永久豁免）', () => {
    handleStreamStart(makeEvent('stream_start', { message_id: MESSAGE_ID }))
    setCompressing(true)
    elapse(WATCHDOG_MS + 60_000) // 首个判定点已续期一次，全程压缩中
    // 轮次终态兜底清除「压缩中」（无 compression_ended）
    setCompressing(false)

    elapse(WATCHDOG_MS)

    expect(isStreaming()).toBe(false)
  })

  it('非流式管道上重置看门狗零副作用', () => {
    rearmStreamWatchdog(PIPELINE_ID)

    elapse(WATCHDOG_MS * 2)

    expect(isStreaming()).toBe(false)
    expect(usePipelineMessageStore.getState().getMessages(PIPELINE_ID)).toEqual([])
  })
})
