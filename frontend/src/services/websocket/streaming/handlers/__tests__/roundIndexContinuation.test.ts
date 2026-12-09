/** @feature FP-T12 前端适配 | @ci: frontend-test */
/**
 * stream_start.round_index（内核 per-run 轮次序号，首轮=1）驱动的生成态判定。
 *
 * 契约（2026-12-08 装机两缺陷同源修复——载荷此前无 run 内轮次坐标，前端对
 * 所有 stream_start 一视同仁）：
 * - 停止尾轮：点停落在工具步时，工具被杀后 DSL 回环仍补跑一轮 LLM，由插件把
 *   停止信号折算成 run 终态。该轮 stream_start 属于被停的同一 run（round_index≥2）
 *   ——不得解除「停止中」、不得把生成态重新点亮（「转圈停一下又转几秒」）。
 *   新 run 首轮（round_index=1）照常解除停止中（停止+排队续跑/终态事件丢失
 *   后新发消息两条路径都依赖它）。
 * - 收敛撤销：输出收敛（generation_settled）后同一 run 又开新轮，说明 run 仍在
 *   产出（回环/重试/注入轮）——收敛标记必须让位，否则后续轮出字期间发送键停在
 *   空闲灰态（「明明在输出，发送键是灰的」）。
 * - 旧内核载荷无 round_index：维持既有判定（stream_start 清停止中、不清收敛）。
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

const PID = 'pipe-round-index-001'
const TID = 'thread-round-index-001'
const MSG_R1 = 'msg_round_index_r1'
const MSG_R2 = 'msg_round_index_r2'

function makeEvent(type: string, data: Record<string, any> = {}) {
  return { type, data: { pipeline_id: PID, _threadId: TID, ...data } }
}

describe('stream_start.round_index 生成态判定', () => {
  let store: any
  let markStopRequested: any
  let handleStreamStart: any
  let handlePipelineRoundFinished: any
  let handleTextDelta: any

  beforeEach(async () => {
    store = await resetStreamingStore(PID, TID, PID)
    const utils = await import('@/services/websocket/streaming/handlers/utils')
    const mod = await import('@/services/websocket/streaming/handlers')
    const block = await import('@/services/websocket/streaming/handlers/blockHandler')
    markStopRequested = utils.markStopRequested
    handleStreamStart = mod.handleStreamStart
    handlePipelineRoundFinished = mod.handlePipelineRoundFinished
    handleTextDelta = block.handleTextDelta
    applyStreamStatusMock.mockClear()
  })

  afterEach(() => {
    vi.restoreAllMocks()
    delete (window as any).__pipelineStore
  })

  const stopping = () => !!store.getState().stoppingByPipeline[PID]
  const settled = () => !!store.getState().settledByPipeline[PID]

  /** 真实点停前置：router.handleStopGenerate 的护栏登记 + 停止中置位。 */
  function armStop() {
    markStopRequested(PID, MSG_R1)
    store.getState().setStopping(PID, true)
  }

  describe('停止尾轮（round_index ≥ 2）', () => {
    it('点停后同 run 补跑轮的 stream_start 不解除停止中、不点亮生成态、不建占位', () => {
      armStop()

      handleStreamStart(makeEvent('stream_start', { message_id: MSG_R2, round_index: 2 }))

      expect(stopping()).toBe(true)
      expect(applyStreamStatusMock).not.toHaveBeenCalled()
      expect(
        store.getState().getMessages(PID).find((m: any) => m.id === MSG_R2),
      ).toBeUndefined()
    })

    it('尾轮的迟到增量不点亮流式态，占位按中断语义建（不亮「思考中」气泡）', () => {
      armStop()
      handleStreamStart(makeEvent('stream_start', { message_id: MSG_R2, round_index: 2 }))

      handleTextDelta(makeEvent('text_delta', { message_id: MSG_R2, index: 0, text: '尾' }))

      expect(store.getState().isStreaming(PID)).toBe(false)
      const tail = store.getState().getMessages(PID).find((m: any) => m.id === MSG_R2)
      expect(tail?.status).toBe('interrupted')
    })

    it('尾轮结束的 run 级终态照常收口：停止中落定、注册表标 cancelled', () => {
      armStop()
      handleStreamStart(makeEvent('stream_start', { message_id: MSG_R2, round_index: 3 }))

      handlePipelineRoundFinished(makeEvent('pipeline_round_finished', { cancelled: true }))

      expect(stopping()).toBe(false)
      expect(applyStreamStatusMock).toHaveBeenCalledWith(PID, 'cancelled')
    })

    it('点停后新 run 首轮（round_index=1）照常解除停止中并标 running', () => {
      armStop()

      handleStreamStart(makeEvent('stream_start', { message_id: 'msg_new_run', round_index: 1 }))

      expect(stopping()).toBe(false)
      expect(applyStreamStatusMock).toHaveBeenCalledWith(PID, 'running')
    })

    it('旧内核载荷无 round_index：维持既有判定（stream_start 清停止中）', () => {
      armStop()

      handleStreamStart(makeEvent('stream_start', { message_id: MSG_R2 }))

      expect(stopping()).toBe(false)
      expect(applyStreamStatusMock).toHaveBeenCalledWith(PID, 'running')
    })
  })

  describe('输出收敛后的同 run 续轮', () => {
    it('收敛后同 run 新开一轮（round_index ≥ 2）→ 收敛标记让位', () => {
      store.getState().setGenerationSettled(PID, true)

      handleStreamStart(makeEvent('stream_start', { message_id: MSG_R2, round_index: 2 }))

      expect(settled()).toBe(false)
    })

    it('新 run 首轮（round_index=1）→ 收敛标记让位（上一 run 终态事件丢失时不残留）', () => {
      store.getState().setGenerationSettled(PID, true)

      handleStreamStart(makeEvent('stream_start', { message_id: 'msg_new_run', round_index: 1 }))

      expect(settled()).toBe(false)
    })

    it('旧内核载荷无 round_index：维持「stream_start 不清除收敛」既有契约', () => {
      store.getState().setGenerationSettled(PID, true)

      handleStreamStart(makeEvent('stream_start', { message_id: MSG_R2 }))

      expect(settled()).toBe(true)
    })
  })
})
