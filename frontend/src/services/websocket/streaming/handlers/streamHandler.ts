/** 流式事件处理器（start / end / error） 正文/思考/工具增量已迁移到 8 事件
 * 协议（blockHandler.ts，方案 2026-08-26 定稿）：stream_chunk / thinking_*
 * 旧事件退役，本模块只保留内核生命周期事件（stream_start / stream_end /
 * stream_error）与收尾清理。 */
import { invalidatePipelineStates } from '@/hooks/queries/usePipelineRunsQuery'
import { useAgentTabStore } from '@/stores/agentTabStore'
import { useContextUsageStore } from '@/stores/contextUsageStore'
import { useNotificationStore } from '@/stores/notificationStore'
import { usePipelineMessageStore as pipelineStore } from '@/stores/pipelineMessageStore'
import { usePipelineRegistryStore } from '@/stores/pipelineRegistryStore'
import { useSessionListStore } from '@/stores/sessionListStore'
import { loggers } from '@/utils/logger'
import { isPipelineRelevant, resolvePipelineId } from '../router'
import {
  clearBlockStateForMessage,
  flushBlockBuffers,
} from './blockHandler'
import {
  asErrorObject,
  clearStopRequested,
  ensureStreamingPlaceholder,
  extractMessageId,
  extractRoundIndex,
  extractThreadId,
  mergeStreamingParts,
  noteFreshStreamStart,
  noteStopTailRound,
  sweepEmptyStreamingPlaceholders,
  terminatePipeline,
} from './utils'
import type { StreamEvent } from './utils'
import type { ErrorSource } from '@/types/api'
import type { Message } from '@/types/models'
import type { NotificationAction } from '@/types/notification'

const _debugLogger = loggers.websocket

/** 立即刷写块协议残留缓冲（正文/思考 delta）。streamEnd / streamError /
 * 手动 Stop（router.tsx）必须在收尾前调用，保证末尾 delta 不丢。 */
export function flushStreamChunkBuffer(): void {
  flushBlockBuffers()
}

/** 处理流式开始事件 */
export function handleStreamStart(eventData: StreamEvent) {
  const pipelineId = resolvePipelineId(eventData)
  if (!pipelineId) {
    // pipeline_id 为空时 warn 并 return，_threadId 不参与消息路由
    _debugLogger.warn(
      `[STREAM_START] pipeline_id missing, discarding event: _threadId=%s msgId=%s`,
      eventData._threadId?.slice(0, 12),
      extractMessageId(eventData)?.slice(0, 12),
    )
    return
  }
  const messageId = extractMessageId(eventData)
  if (!messageId) return
  // run 内轮次序号（per-run 从 1 递增；旧内核载荷缺席 → 维持既有判定）：
  // 1 = 新 run 首轮，≥2 = 同一 run 的后续轮。
  const roundIndex = extractRoundIndex(eventData)

  // 停止尾轮（2026-12-08）：点停落在工具步时，工具被杀后 DSL 回环仍补跑一轮
  // LLM，由插件把停止信号折算成 run 终态——该轮属于被停的同一 run，不是新回合：
  // 不得解除「停止中」、不得把生成态重新点亮（「转圈停一下又转几秒」的来源）。
  // 护栏改押尾轮消息，其迟到增量同样压制。新 run 首轮（round_index=1）不走本支。
  if (
    roundIndex != null &&
    roundIndex > 1 &&
    pipelineStore.getState().stoppingByPipeline?.[pipelineId]
  ) {
    noteStopTailRound(pipelineId, messageId)
    return
  }

  // 停止护栏解除判定：新轮次（不同 message_id）说明内核已在跑下一轮，护栏放行。
  noteFreshStreamStart(pipelineId, messageId)

  // 新一轮开始：上一轮收尾快照（队列深度/停止中）失效——本轮实际状态由后续
  // 事件重建（queue_depth 下一次 round_finished 刷新；stream_start 即证明链在跑）。
  pipelineStore.getState().setRoundQueueDepth(pipelineId, 0)
  pipelineStore.getState().setStopping(pipelineId, false)
  // 输出收敛标记让位：载荷带轮次序号即引擎真实开出的 LLM 轮，run 仍在产出——
  // 同 run 续轮 = 收敛后的回环/重试/注入轮，首轮 = 新 run。旧内核载荷无
  // round_index 时维持「stream_start 不清除」（单次体幽灵轮防复亮）。
  if (roundIndex != null) {
    pipelineStore.getState().setGenerationSettled(pipelineId, false)
  }

  // 管道注册表实时同步：running（在相关性门控之前——面板要展示未打开/未注册的管道）
  usePipelineRegistryStore.getState().applyStreamStatus(pipelineId, 'running')

  // 相关性门控：非关注 pipeline（非活跃/未注册/未开 Tab）的事件直接丢弃，
  // 不创建占位消息、不写 store。pipeline 仅由前端主动注册（如 agentHandler
  // 在用户实际打开/创建子任务时 registerPipeline），后端广播的事件不再触发注册。
  if (!isPipelineRelevant(pipelineId)) {
    _debugLogger.info(
      `[STREAM_START] drop irrelevant pipeline event: pipelineId=%s`,
      pipelineId.slice(0, 12),
    )
    return
  }

  const threadId = extractThreadId(eventData)

  const currentActivePipelineId = pipelineStore.getState().activePipelineId
  _debugLogger.info(
    `[STREAM_START] pipelineId=${pipelineId.slice(0, 12)} threadId=${threadId?.slice(0, 12) || 'null'} msgId=${messageId.slice(0, 12)} activePipelineId=${currentActivePipelineId?.slice(0, 12) || 'null'}`,
  )

  // 入口占位行（ADR 2026-11-06-round-entry-slot-placeholder）：内核在引擎迭代
  // 开始即落占位行并保留权威槽位，stream_start payload 内层的 sequence 就是它
  // ——占位气泡从第一毫秒起有权威排序坐标。事件信封顶层的 sequence 是全局
  // 事件计数器（非消息 seq），严禁消费；payload 无 sequence（旧内核/降级世界）
  // 时维持既有挂空回落，stream_end final_sequence / new_message 权威值到达后
  // 由对账纠正。
  const messageSequence = eventData?.data?.sequence
  ensureStreamingPlaceholder(
    pipelineId,
    messageId,
    threadId,
    typeof messageSequence === 'number' && Number.isFinite(messageSequence)
      ? messageSequence
      : undefined,
  )

  if (currentActivePipelineId === pipelineId) return

  const agentTabStore = useAgentTabStore.getState()
  const activeTab = agentTabStore.getActiveTab()
  if (activeTab?.pipelineRunId === pipelineId) {
    pipelineStore.getState().activatePipeline(pipelineId)
  }
}

/** 处理流式结束事件 */
export function handleStreamEnd(eventData: StreamEvent) {
  // 先刷写缓冲区中的残留 chunk，再进行最终合并，避免数据丢失
  flushStreamChunkBuffer()

  const pipelineId = resolvePipelineId(eventData)
  const threadId = extractThreadId(eventData)
  const messageId = extractMessageId(eventData)

  _debugLogger.info(
    `[STREAM_END] pipelineId=${pipelineId?.slice(0, 12) || 'null'} threadId=${threadId?.slice(0, 12) || 'null'} msgId=${messageId?.slice(0, 12) || 'null'} activePipelineId=${pipelineStore.getState().activePipelineId?.slice(0, 12) || 'null'}`,
  )

  if (pipelineId) {
    // 引擎逐轮发射 stream_end（一轮 = 一条消息）：轮收尾 ≠ 整次执行结束。
    // 多轮执行的工具轮间在此终止生成态，会把"执行中"误判回"空闲"——
    // busy 发送分支失效，乐观气泡与待发队列同屏（互斥破坏）。生成态的
    // 终止信号是 run 级 pipeline_round_finished / stream_error，此处只做
    // 当轮消息收尾。
    if (messageId) {
      // 清理块协议累积状态（正文/思考 delta 已 flush，残留缓冲丢弃——权威内容由
      // 下方 mergeStreamingParts / 对账兜底）
      clearBlockStateForMessage(pipelineId, messageId)
      const msgs = pipelineStore.getState().getMessages(pipelineId)
      const msg = msgs.find((m) => m.id === messageId)

      if (msg) {
        // msg 存在：合并后端权威 parts/sequence，收尾占位。
        // 同步后端权威 sequence（final_sequence）：stream_start 不携带消息 seq，
        // 占位 seq 挂空，stream_end 携带 final_sequence 在此
        // 同步权威值——对账（isCoveredByApi 按 id/cmid）与排序才正确。
        const finalSeq = eventData?.data?.final_sequence ?? eventData?.final_sequence
        if (finalSeq != null && finalSeq !== msg.sequence) {
          pipelineStore.getState().updateMessage(pipelineId, messageId, {
            sequence: finalSeq,
          })
        }

        // 合并而非覆盖：本地有实质内容就优先保留本地，serverParts 仅作兜底（详见 mergeStreamingParts）。
        // stream_end 的 parts 是末轮快照（可能只有 tool_call 或只有 text，残缺），
        // 本地已按真实时序累积了完整 parts（text→tool_call→text）时优先保留本地，
        // server 快照只用于补充本地缺失的权威增量（如断线期间丢失的 chunk）。
        const serverParts = eventData?.data?.parts
        const localParts = msg.parts || []
        if (serverParts && Array.isArray(serverParts) && serverParts.length > 0) {
          const fullContent = eventData?.data?.full_content
          const { parts: finalParts, content } = mergeStreamingParts(
            localParts, serverParts, fullContent, msg.content,
          )
          const updatePayload: Partial<Message> = {
            parts: finalParts,
            content,
            status: 'completed',
          }
          pipelineStore.getState().updateMessage(pipelineId, messageId, updatePayload)
        } else {
          // fallback: 后端未发 parts，走原有 finalizeMessage
          const hasContent = (msg.content || '').length > 0 || (msg.parts || []).length > 0
          if (hasContent) {
            pipelineStore.getState().finalizeMessage(pipelineId, messageId)
            if (msg.status === 'streaming') {
              pipelineStore.getState().updateMessage(pipelineId, messageId, {
                status: 'completed',
              })
            }
          } else {
            // 空轮次收尾：stream_end 前未收到 new_message 的占位是「本轮无产出」
            // （引擎轮次模型：init/exit 等无消息轮次照常发 stream_end），该消息未
            // 持久化、也不参与重放。run 仍在流式（生成态唯一终止信号是 run 级事件
            // pipeline_round_finished / stream_error）→ 占位保留：「思考中」指示
            // 跨轮无缝延续，下一轮 stream_start 的 orphan 清理同事件内删旧建新
            // （无消失窗口）；撑到 run 终止由 sweepEmptyStreamingPlaceholders
            // 清扫。生成态已不在（事件乱序/终止先行）→ 就地移除防残留。真实
            // 「整轮无回复」由 stream_error (NO_ASSISTANT_REPLY) 显式通知，此处
            // 不补空回复提示（旧形态会为每个前处理轮次弹一次「回复内容为空」通知）。
            if (pipelineStore.getState().isStreaming(pipelineId)) {
              _debugLogger.info(
                '[STREAM_END] 空轮次无消息，run 仍在跑，占位保留（下一轮接手）: pipeline=%s msgId=%s',
                pipelineId.slice(0, 12), messageId.slice(0, 12),
              )
            } else {
              _debugLogger.warn(
                '[STREAM_END] 空轮次无消息，移除占位: pipeline=%s msgId=%s',
                pipelineId.slice(0, 12), messageId.slice(0, 12),
              )
              const current = pipelineStore.getState().getMessages(pipelineId)
              if (current.find((m) => m.id === messageId)) {
                pipelineStore.getState().removeMessage(pipelineId, messageId)
              }
            }
          }
        }
      } else {
        // stream_end 找不到本地消息：说明 stream_start/chunk 在断线期间丢失，本地无对应占位。
        // 后端已完成并持久化，由重连/重进入时的统一重新加载（useRealtimeEvents 的 initFromAPI
        // 对账）拉取权威内容。此处不主动发请求（handler 是纯事件处理，不触发 HTTP）。
        _debugLogger.warn(
          '[STREAM_END] 本地无对应消息（断线期间 stream_start 丢失），将由重新加载对账: pipeline=%s msgId=%s',
          pipelineId?.slice(0, 12), messageId?.slice(0, 12),
        )
      }
    }

  } else {
    // 「清别人状态」已废除：缺 pipeline_id 的终止事件无法定位归属
    // 管道——不拿 activePipelineId 顶替（可能误杀活跃管道的流式）、不拿
    // threadId 当管道清。记 error 等对账补正（90s 单消息超时兜底仍在）。
    _debugLogger.error(
      `[STREAM_END] pipeline_id 缺失，跳过清理（不用 activePipelineId 顶替）: _threadId=%s msgId=%s`,
      threadId?.slice(0, 12) || 'null',
      messageId?.slice(0, 12) || 'null',
    )
    return
  }

  const usage = eventData?.usage || eventData?.data?.usage
  if (usage && typeof usage === 'object') {
    useContextUsageStore.getState().updateUsage(pipelineId, usage as Record<string, unknown>)
  }

  // REQ-28: 首次 AI 回复完成后自动重命名会话
  if (threadId && pipelineId) {
    useSessionListStore.getState().autoRenameSessionIfNeeded(threadId, pipelineId)
  }
}

/** 管道失败卡短窗去重：run_failed 与 stream_error 在 ENGINE_RUN_FAILED 场景
 * 两事件同现（run_failed 在引擎出口先发、stream_error 在 ws 收尾后发），
 * 同管道短窗内只弹一张失败卡——先到者弹卡记时，后到者静默（消息级失败
 * 标记与注册表更新不受去重影响）。窗口须覆盖两事件的最大间隔抖动。 */
const FAILURE_CARD_DEDUP_MS = 15_000
const failureCardAt = new Map<string, number>()

function shouldSuppressFailureCard(pipelineId: string): boolean {
  const at = failureCardAt.get(pipelineId)
  return at != null && Date.now() - at < FAILURE_CARD_DEDUP_MS
}

function noteFailureCard(pipelineId: string): void {
  failureCardAt.set(pipelineId, Date.now())
  if (failureCardAt.size > 100) {
    const cutoff = Date.now() - FAILURE_CARD_DEDUP_MS
    for (const [pid, at] of failureCardAt) {
      if (at < cutoff) failureCardAt.delete(pid)
    }
  }
}

/** 失败卡重试动作补丁（P-26）：统一错误信封 retryable=true（可重试失败，如
 * 限流/服务不可用，语义真值 config/kernel/error_codes.json）时卡片附「重新发送」
 * 动作 + 会话坐标——动作经 NotificationCenter 按 payload.retrySessionId 分发，
 * 只定位到对应会话（重发是用户语义动作，只定位不代发）。无会话坐标不挂
 * （挂了也路由不到）。旧形态字符串 error 无信封 → 无动作。 */
function retryActionPatch(
  errorMsg: unknown,
  threadId: string | undefined,
): { sessionId: string; actions: NotificationAction[] } | undefined {
  const retryable =
    typeof errorMsg === 'object' &&
    errorMsg !== null &&
    (errorMsg as { retryable?: unknown }).retryable === true
  if (!retryable || !threadId) return undefined
  return {
    sessionId: threadId,
    actions: [
      {
        id: 'retry-resend',
        label: '重新发送',
        action: 'custom',
        payload: { retrySessionId: threadId },
      },
    ],
  }
}

/** 处理流式错误事件 */
export function handleStreamError(eventData: StreamEvent) {  // 先刷写缓冲区，确保错误前的内容不丢失
  flushStreamChunkBuffer()

  const pipelineId = resolvePipelineId(eventData)

  // 只清事件明确归属的管道；缺失即记 error 跳过（不拿 threadId 顶替）
  if (pipelineId) {
    // 标记管道已终止（错误），防止 ensureStreamingPlaceholder 重新启动
    terminatePipeline(pipelineId)
    // 停止护栏收口：run 级失败终止，护栏使命完成
    clearStopRequested(pipelineId)
    // 收尾快照清空：错误终态不再保留队列深度/停止中标记
    pipelineStore.getState().setStopping(pipelineId, false)
    pipelineStore.getState().setGenerationSettled(pipelineId, false)
    pipelineStore.getState().setRoundQueueDepth(pipelineId, 0)
    // 管道注册表实时同步：failed
    usePipelineRegistryStore.getState().applyStreamStatus(pipelineId, 'failed')
  } else {
    _debugLogger.error(
      '[STREAM_ERROR] pipeline_id 缺失，跳过清理: _threadId=%s',
      extractThreadId(eventData)?.slice(0, 12) || 'null',
    )
  }

  if (!pipelineId) return

  // 统一错误信封（config/kernel/error_codes.json）：error 可能为对象（{code, message,
  // source, retryable}）或旧形态字符串——提前提取供消息落元数据与通知渲染。
  const errorMsg = eventData?.data?.error || eventData?.error || '流式响应异常'
  const errorObj = asErrorObject(errorMsg)
  // error 为对象时提取 message 保留具体信息，不再降级成通用文案（错误透传收口）。
  const errorText =
    typeof errorMsg === 'string'
      ? errorMsg
      : typeof errorObj?.message === 'string'
        ? errorObj.message
        : '生成过程中发生错误，请重试'
  // 通知标题按错误码归因，不再一律「流式响应错误」（内核 NO_ASSISTANT_REPLY
  // 携带 LLM 真实失败原因，标题应与之一致而非笼统归为流式问题）。
  const errorCode = typeof errorObj?.code === 'string' ? errorObj.code : undefined
  const errorTitleByCode: Record<string, string> = {
    NO_ASSISTANT_REPLY: '模型调用失败',
    ENGINE_RUN_FAILED: '任务执行失败',
  }

  const messageId = extractMessageId(eventData)
  if (messageId) {
    // 清理块协议累积状态（错误终止：残留缓冲丢弃，内容由对账/重试补回）
    clearBlockStateForMessage(pipelineId, messageId)
    // error 为对象时落消息顶层 error 字段（source 渲染来源标签、retryable
    // 驱动重试）；旧形态字符串不落（渲染端已按 status='error' 展示文案）。
    const errorEnvelope = errorObj
      ? {
          code: typeof errorObj.code === 'string' ? errorObj.code : 'UNKNOWN',
          message: typeof errorObj.message === 'string' ? errorObj.message : errorText,
          source: errorObj.source,
          retryable: errorObj.retryable,
        }
      : undefined
    pipelineStore.getState().updateMessage(pipelineId, messageId, {
      status: 'error',
      ...(errorEnvelope ? { error: errorEnvelope } : {}),
    } as Partial<Message>)

    // 将所有 streaming 状态的 part 标记为 done/error
    const store = pipelineStore.getState()
    const msg = store.getMessages(pipelineId).find((m) => m.id === messageId)
    if (msg?.parts) {
      msg.parts.forEach((p, i) => {
        if (p.type === 'text' || p.type === 'thinking') {
          if (p.state === 'streaming') {
            store.updatePart(pipelineId, messageId, i, { state: 'done' })
          }
        }
        if (p.type === 'tool_call') {
          if (p.state === 'streaming' || p.state === 'calling') {
            store.updatePart(pipelineId, messageId, i, { state: 'error' })
          }
        }
      })
    }
  }

  if (shouldSuppressFailureCard(pipelineId)) {
    // 同管道失败卡刚弹过（run_failed 先到）：stream_error 不再重复弹卡，
    // 消息级失败标记（上方 updateMessage）照常生效。
    return
  }
  noteFailureCard(pipelineId)
  useNotificationStore.getState().addNotification({
    title: (errorCode && errorTitleByCode[errorCode]) || '流式响应错误',
    message: errorText,
    priority: 'high',
    category: 'error',
    isBlocking: false,
    // 统一错误信封来源（config/kernel/error_codes.json）：通知中心渲染来源标签
    errorSource:
      typeof errorObj?.source === 'string' ? (errorObj.source as ErrorSource) : undefined,
    // P-26：retryable=true 时附「重新发送」动作 + 会话坐标（定位不代发）
    ...(retryActionPatch(errorMsg, extractThreadId(eventData)) ?? {}),
  })
}

/** 输出收敛（generation_settled，任务 ffdb6d087487）：llm_core 纯文本轮完成时直发
 *  （早于 post 链）——生成观感先行消除，不等 run 级终态。工具轮间不发（llm_core
 *  门控）；链尾 drain 由 queue_depth 判定不受影响。不清除口在此：settled 只置真。
 *  清除由 run 终态三出口（round_finished/stream_error/run_failed）与新输入
 *  （user_message_confirmed）承担。 */
export function handleGenerationSettled(eventData: { data?: { pipeline_id?: string } }) {
  const pipelineId = resolvePipelineId(eventData)
  if (!pipelineId) return
  pipelineStore.getState().setGenerationSettled(pipelineId, true)
}

/** 处理 run 级收尾事件（pipeline_round_finished）——生成态的唯一成功终止信号。
 *
 * 引擎逐轮发射 stream_end（一轮 = 一条消息），轮收尾不代表整次执行结束：
 * stream_end 只收尾当轮消息，不得据此终止生成态——工具轮间误终止会让执行中
 * 发送分支失效（乐观气泡与待发队列同屏互斥破坏）。终止生成态由本事件承载，
 * 失败路径 stream_error 已先行终止（此处再终止幂等）。
 */
export function handlePipelineRoundFinished(eventData: StreamEvent) {
  const pipelineId = resolvePipelineId(eventData)
  if (!pipelineId) {
    _debugLogger.error(
      '[ROUND_FINISHED] pipeline_id 缺失，跳过清理: _threadId=%s',
      extractThreadId(eventData)?.slice(0, 12) || 'null',
    )
    return
  }
  const failed = eventData?.data?.failed === true
  const cancelled = eventData?.data?.cancelled === true
  const queueDepthRaw = Number(eventData?.data?.queue_depth)
  const queueDepth = Number.isFinite(queueDepthRaw) && queueDepthRaw > 0 ? queueDepthRaw : 0
  // 终态清扫在 terminate 之前：空轮次占位在 run 期间被 stream_end 保留
  // （「思考中」指示跨轮延续），run 终止后即成孤儿；先移除才不会被
  // stopStreaming 标 interrupted（渲染「生成已中断」假象）。
  sweepEmptyStreamingPlaceholders(pipelineId)
  terminatePipeline(pipelineId)
  // 停止护栏收口：run 级终止信号到达，护栏使命完成（下一轮不再压制）。
  clearStopRequested(pipelineId)
  // 收尾快照：队列深度 >0 = 链尾 drain 还要继续消费（前端不得显示空闲）；
  // 停止中标记随终止事件清除。
  pipelineStore.getState().setRoundQueueDepth(pipelineId, queueDepth)
  pipelineStore.getState().setGenerationSettled(pipelineId, false)
  pipelineStore.getState().setStopping(pipelineId, false)
  // cancelled = 用户停止导致的终态（有产出的中断消息 status=interrupted），
  // 不再显示成 completed。
  usePipelineRegistryStore.getState().applyStreamStatus(
    pipelineId,
    failed ? 'failed' : cancelled ? 'cancelled' : 'completed',
  )
}

/** run_failed 事件最小形态（streaming.json 契约条目 run_failed：载荷字段
 * pipeline_id/thread_id（信封转写 _threadId）/status/stop_reason/error/run_id，
 * 可选键宽容）。 */
interface RunFailedEvent {
  data?: {
    pipeline_id?: string
    _threadId?: string
    status?: string
    stop_reason?: string | null
    error?: string | null
    run_id?: string
  }
  _threadId?: string
}

/** 供应商失败契约 code → 人话摘要（语义对齐后端 llm/exceptions.py 分类面：
 * 后端只透传 [llm_failure code=..] 原文，中文摘要在呈现面落地）。 */
const LLM_FAILURE_CODE_LABELS: Record<string, string> = {
  service_down: '上游服务暂不可用',
  rate_limit: '供应商限流或额度耗尽',
  quota: '供应商额度耗尽',
  auth: '认证失败（API Key 无效或未授权）',
  bad_request: '请求被供应商拒绝',
}

const MCP_NOISE_MARKER = 'MCP protocol error: '
const CONN_REFUSED_RE = /dial tcp\s+([^\s":]+):(\d+)/i

/**
 * 管道失败通知人话化（呈现面，2026-11-06 用户裁定「报错把插件说成工具」）：
 * 内核出口错误是「MCP 传输包装 + 插件失败契约原文」的多层拼接（如 ``MCP call
 * failed: tool call failed: … MCP protocol error: [0] llm.complete_stream 工具
 * 执行失败: [llm_failure code=…] …``），头部全是传输腔，根因沉底。处理：
 * ① 取最后一跳 ``MCP protocol error`` 之后的根因（与后端 llm_core
 *   ``_strip_transport_noise`` 同口径——该剥噪只在内层生效，外层内核包装无人剥）；
 * ② 「工具执行失败」→「插件调用失败」（0.2 一切皆插件：失败的工具即插件能力面）；
 * ③ ``[llm_failure code=X]`` → 中文分类摘要；拨号拒绝族（dial tcp host:port）
 *   追加「拒绝连接（网关上游未运行或不可达）」人话；其余尾随截断防卡片刷屏。
 * 未命中已知形态原样透传（ADR 2026-10-27 归因透传不丢失），仅截 200 字。
 */
export function humanizePipelineError(raw: string): string {
  let text = raw
  const lastNoise = text.lastIndexOf(MCP_NOISE_MARKER)
  if (lastNoise >= 0) text = text.slice(lastNoise + MCP_NOISE_MARKER.length)
  text = text.replace(/^\[\d+\]\s*/, '').replace(/工具执行失败/g, '插件调用失败')
  const codeMatch = text.match(/\[llm_failure code=([a-z_]+)\]/)
  if (!codeMatch) return text.length > 200 ? `${text.slice(0, 200)}…` : text
  const label = LLM_FAILURE_CODE_LABELS[codeMatch[1]] ?? '上游调用失败'
  const refused = text.match(CONN_REFUSED_RE)
  if (refused) {
    return `LLM 插件调用失败：${label}——${refused[1]}:${refused[2]} 拒绝连接（网关上游未运行或不可达）`
  }
  const after = text.slice(text.indexOf(codeMatch[0]) + codeMatch[0].length).trim()
  const cause = after ? `——${after.slice(0, 120)}` : ''
  return `LLM 插件调用失败：${label}${cause}`
}

/** 处理 run 级失败终态镜像事件（run_failed）——管道异常退出通知卡的唯一信号源。
 *
 * 内核 run 终态单点镜像（ADR 2026-09-28-run-failure-frontend-notification）：
 * 引擎 Err 防御路径与 stop_reason 署名失败（tool_fail_loop/duplicate_loop 等
 * FAILED_STOP_REASONS——「被插件判定终止」类异常退出）此前对前端完全静默，
 * 本事件补通知链路。经 index.ts 绕过相关性门控直订（后台/未注册管道的失败
 * 正是要通知的场景）。
 *
 * 副作用：注册表标 failed + streamingState 收尾（幂等）+ runs/states 失效化；
 * 通知 id 以 run_id 派生（事件进 thread 级重放缓冲，重放不重复弹卡）；
 * 与聊天路径 stream_error 的双弹窗由 FAILURE_CARD_DEDUP 短窗去重兜住。
 */
export function handleRunFailed(eventData: RunFailedEvent) {
  const pipelineId = resolvePipelineId(eventData)
  if (!pipelineId) {
    _debugLogger.error(
      '[RUN_FAILED] pipeline_id 缺失，跳过处理: _threadId=%s',
      eventData?.data?._threadId?.slice(0, 12) || eventData?._threadId?.slice(0, 12) || 'null',
    )
    return
  }
  const data = eventData?.data || {}
  const threadId = data._threadId || eventData?._threadId
  const runId = typeof data.run_id === 'string' && data.run_id ? data.run_id : 'unknown'
  const stopReason = typeof data.stop_reason === 'string' && data.stop_reason ? data.stop_reason : ''

  _debugLogger.warn(
    '[RUN_FAILED] pipelineId=%s runId=%s stopReason=%s',
    pipelineId.slice(0, 12), runId.slice(0, 12), stopReason || '(unsigned)',
  )

  // 终态清扫与 pipeline_round_finished 同理（run 级终止的两个出口），先于
  // terminate 防空占位被标 interrupted。
  sweepEmptyStreamingPlaceholders(pipelineId)
  terminatePipeline(pipelineId)
  pipelineStore.getState().setStopping(pipelineId, false)
  pipelineStore.getState().setGenerationSettled(pipelineId, false)
  pipelineStore.getState().setRoundQueueDepth(pipelineId, 0)
  usePipelineRegistryStore.getState().applyStreamStatus(pipelineId, 'failed')
  // FE-10：携带变更管道坐标 → 重拉走 ids= 点拉（只拉变更管道）
  invalidatePipelineStates([pipelineId])

  if (shouldSuppressFailureCard(pipelineId)) return
  noteFailureCard(pipelineId)
  // 错误透传（ADR 2026-10-27-pipeline-error-notification-channel）：卡片正文
  // 携带管道坐标 + 内核随事件出口的首条插件错误（humanizePipelineError 剥外层
  // MCP 包装并人话化；根因原文仍全量落库，会话详情页可查），通知归因到
  // 「哪条管道、为什么」——不再是无归因的「管道异常退出」。
  const errorText = typeof data.error === 'string' && data.error.trim() ? data.error.trim() : ''
  const pipelineTag = `管道 ${pipelineId.slice(0, 8)}`
  const failureCause = errorText
    ? humanizePipelineError(errorText)
    : stopReason
      ? `停止原因 ${stopReason}`
      : ''
  useNotificationStore.getState().addNotification({
    id: `run-failed-${pipelineId}-${runId}`,
    title: '管道运行失败',
    message: failureCause
      ? `${pipelineTag} 运行失败：${failureCause}（点击可定位到对应会话查看详情）`
      : `${pipelineTag} 异常退出（点击可定位到对应会话查看详情）`,
    priority: 'high',
    category: 'error',
    isBlocking: false,
    sessionId: threadId,
    sourceLabel: '系统',
  })
}

/** 处理插件执行错误事件（非终止信号）
 *
 * 引擎 warn+继续的插件失败（result.error / invoker Err）经 plugin_error 事件
 * 送达——消息本身正常收尾（new_message/stream_end 照常），此处只弹通知中心
 * （errorSource=plugin），不标记消息失败、不终止管道。统一错误信封
 * （config/kernel/error_codes.json）：code 缺省 PLUGIN_EXEC_FAILED，retryable=false。
 */
export function handlePluginError(eventData: StreamEvent) {
  const pipelineId = resolvePipelineId(eventData)
  if (!pipelineId) {
    _debugLogger.warn(
      '[PLUGIN_ERROR] pipeline_id 缺失，跳过通知: _threadId=%s',
      extractThreadId(eventData)?.slice(0, 12) || 'null',
    )
    return
  }

  const errorMsg = eventData?.data?.error || eventData?.error
  const errorObj = asErrorObject(errorMsg)
  const errorText =
    typeof errorMsg === 'string'
      ? errorMsg
      : typeof errorObj?.message === 'string'
        ? errorObj.message
        : '插件执行失败'
  const code = typeof errorObj?.code === 'string' ? errorObj.code : 'PLUGIN_EXEC_FAILED'
  const pluginId = eventData?.data?.plugin_id || eventData?.plugin_id

  _debugLogger.warn(
    '[PLUGIN_ERROR] pipelineId=%s plugin=%s code=%s msg=%s',
    pipelineId.slice(0, 12),
    pluginId || 'unknown',
    code,
    errorText,
  )

  useNotificationStore.getState().addNotification({
    title: '插件执行失败',
    message: pluginId ? `插件 ${pluginId} 执行失败：${errorText}` : `插件执行失败：${errorText}`,
    priority: 'normal',
    category: 'error',
    isBlocking: false,
    errorSource: 'plugin',
    // P-26：信封 retryable=true 时同款附「重新发送」动作（内核现值恒 false，
    // 消费信封元数据而非硬编码内核现值）
    ...(retryActionPatch(errorMsg, extractThreadId(eventData)) ?? {}),
  })
}
