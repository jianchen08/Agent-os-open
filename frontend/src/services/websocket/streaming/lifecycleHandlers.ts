/** 生命周期事件处理器（WS重连补漏 / 系统通知 / 用量更新） 从 initStreamingEvents 中提取的独立处理器函数，降低 index.ts 复杂度。
 *
 * 2026-08 清理：handleStateChange（state_change 事件）已删除——后端无该事件发射源。
 */
import { invalidatePipelineStates } from '@/hooks/queries/usePipelineRunsQuery'
import { useContextUsageStore, type CumulativeUsage } from '@/stores/contextUsageStore'
import { useNotificationStore } from '@/stores/notificationStore'
import { finalizePartsForInterrupt, usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { loggers } from '@/utils/logger'
import { terminatePipeline } from './handlers/utils'
import { resolvePipelineId } from './router'
import type { SystemLevel } from '@/types/messageParts'
import type { Message } from '@/types/models'

/** WS 事件原始载荷（snake_case 信封；字段存在性由消费端逐个收窄，不在信封层猜） */
interface WsEventData {
  type?: string
  data?: Record<string, unknown>
  pipeline_id?: string
  [key: string]: unknown
}

/** 载荷字符串字段读取：非字符串一律空串（展示面字段） */
const eventStr = (value: unknown): string => (typeof value === 'string' ? value : '')

/** 处理 WS 重连补漏。重连时对每个 streaming 管道执行 backfill 增量补漏，
 * 拉回断线期间后端 replay 缓冲累积的消息（useRealtimeEvents 只补激活会话主管道，
 * 子管道/其他会话的 streaming 管道在此统一补漏，避免消息静默丢失）。
 * 补漏成功不弹警告（消息已恢复）；仅补漏失败（或无法确定 threadId）时才提示「可能丢失」。 */
export async function handleReconnected(): Promise<void> {
  const pipelineStore = usePipelineMessageStore.getState()
  const streamingState = pipelineStore.streamingState
  const logger = loggers.sessionStore

  logger.info('[streaming] WS 重连，清理残留状态，streaming 管道数=%d', Object.keys(streamingState).length)

  // 清理残留 streaming thinking parts。
  // 只清「非活跃流式」消息：status==='streaming' 的消息重连后仍在跑（内核活流），
  // 无条件置 done 会让思考卡在内容继续追加时显示完成图标（用户实测缺陷①）——
  // 活跃消息的收口交给下方宽限复查/backfill/90s 兜底。
  const messagesByPipeline = pipelineStore.messagesByPipeline
  for (const [pipelineId, messages] of Object.entries(messagesByPipeline)) {
    const stuckMessages = messages.filter(
      (m) =>
        m.status !== 'streaming' &&
        (m.parts || []).some((p) => p.type === 'thinking' && p.state === 'streaming'),
    )
    for (const msg of stuckMessages) {
      const updatedParts = (msg.parts || []).map((p) =>
        'state' in p && p.state === 'streaming' ? { ...p, state: 'done' as const } : p,
      )
      pipelineStore.updateMessage(pipelineId, msg.id, { parts: updatedParts })
    }
  }

  // 为 streaming 管道补漏（所有管道，不止主管道）。
  // F1：刷新后 streamingState 被 persist merge 重置为 {}，仅靠它会漏掉所有管道（含子管道）。
  // 故取并集——streamingState 里 isStreaming 的 + messagesByPipeline 里有 status==='streaming'
  // 的 assistant 消息的管道（后者在 5min grace 内会从 IndexedDB 恢复，是刷新后唯一的残留信号）。
  const streamingPipelineIdSet = new Set<string>(
    Object.keys(streamingState).filter((pid) => streamingState[pid]?.isStreaming),
  )
  // 无 key 终态补漏（排序键不变量：终态转换必携权威序号）：停止/出错与 WS 断窗
  // 重叠时，本地终态化先于 stream_end 到达且事件丢失——无 seq 终态消息按排序键
  // （缺 seq 恒排末尾）永久垫底，重连是最后对账点（tail 增量按 id/cmid 收敛补 seq）。
  // 只认 user/assistant 终态（completed/interrupted/error/failed）；sending
  // 是 pending 态不进 keyed 排序域；system 通知 seq 缺省是既有形态，不在此触发。
  const TERMINAL_WITH_SEQ = new Set(['completed', 'interrupted', 'error', 'failed'])
  for (const [pid, msgs] of Object.entries(messagesByPipeline)) {
    if (
      msgs.some(
        (m) =>
          (m.role === 'assistant' && m.status === 'streaming') ||
          ((m.role === 'user' || m.role === 'assistant') &&
            m.sequence == null &&
            m.status != null &&
            TERMINAL_WITH_SEQ.has(m.status)),
      )
    ) {
      streamingPipelineIdSet.add(pid)
    }
  }
  const streamingPipelineIds = [...streamingPipelineIdSet]

  // 补漏失败或无法确定 threadId 的管道列表（补漏成功 → 消息已恢复，不打扰用户）
  const failedPipelines: string[] = []
  await Promise.all(
    streamingPipelineIds.map(async (pipelineId) => {
      const threadId = pipelineStore.pipelineSessionMap[pipelineId]
      if (!threadId) {
        failedPipelines.push(pipelineId)
        return
      }
      try {
        const result = await pipelineStore.loadPipelineMessages(pipelineId, {
          threadId,
          mode: 'backfill',
          skipStreamingCheck: true,
        })
        if (!result.ok) failedPipelines.push(pipelineId)
      } catch (err) {
        logger.warn('[streaming] 重连补漏失败 pipeline=%s err=%s', pipelineId.slice(0, 12), String(err))
        failedPipelines.push(pipelineId)
      }
    }),
  )

  // streamingState 中已有旧记录，占位创建/更新失败，AI 回复无法显示。
  //
  // F2 宽限重查：重连≠引擎死亡——服务端管道可能仍在跑
  // （长 LLM 轮），立即把「backfill 后仍 streaming」标成 interrupted 会把活流
  // 误判为中断（真机复现：重连 1s 后标中断、20s 后 new_message 到达才自愈，
  // 期间用户看到假「输出被中断」警告）。改为延迟复查：宽限窗口内内容签名
  // 无任何变化（无 chunk 恢复、无 new_message/stream_end 收尾）且仍 streaming
  // 才标真·丢失；有活动则留给流式收尾事件 / 90s 单消息兜底处理。
  const INTERRUPTED_GRACE_MS = 20_000
  const streamingSig = (msgs: Message[]) =>
    msgs
      .filter((m) => m.role === 'assistant' && m.status === 'streaming')
      .map((m) =>
        `${m.id}:${(m.content || '').length}:${(m.parts || [])
          .map((p) => `${p.type}${('content' in p ? p.content : '').length}`)
          .join(',')}`)
      .join('|')
  const sigAtReconnect = new Map<string, string>()
  for (const pipelineId of streamingPipelineIds) {
    const messages = pipelineStore.messagesByPipeline[pipelineId] || []
    sigAtReconnect.set(pipelineId, streamingSig(messages))
  }
  setTimeout(() => {
    const store = usePipelineMessageStore.getState()
    for (const pipelineId of streamingPipelineIds) {
      const messages = store.messagesByPipeline[pipelineId] || []
      const stillStreaming = messages.filter(
        (m) => m.role === 'assistant' && m.status === 'streaming',
      )
      if (stillStreaming.length === 0) {
        // 宽限窗内已收尾（new_message/stream_end/backfill 任一路径）：
        // 只清 streamingState 残留，不打扰。
        terminatePipeline(pipelineId)
        continue
      }
      if (streamingSig(messages) !== (sigAtReconnect.get(pipelineId) ?? '')) {
        // 活流（chunk 恢复/内容增长）：不标中断，留给收尾事件/90s 兜底。
        continue
      }
      // F2：宽限窗内零活动且仍 streaming = 未能从后端恢复（真·丢失，如服务端
      // 杀流）。标记 interrupted + 追加 warning system part，让用户看到"输出
      // 被中断"而非误以为完成。
      for (const msg of stillStreaming) {
        // 同刀收口在途 part（与 stopStreaming 共用 finalizePartsForInterrupt）：
        // 只改 status 会让残留 streaming 的 thinking part 继续驱动思考卡永续转圈
        // ——早轮孤儿流式消息不受 terminatePipeline 的单消息收口覆盖。
        store.updateMessage(pipelineId, msg.id, {
          status: 'interrupted',
          parts: finalizePartsForInterrupt(msg.parts || []),
        })
        store.appendPart(pipelineId, msg.id, {
          type: 'system',
          content: '（输出被中断，内容可能不完整）',
          level: 'warning',
          notificationType: 'stream_interrupted',
        })
      }
      // 清理 streamingState（只清本管道，不再顺带清 threadId）
      terminatePipeline(pipelineId)
      logger.info('[streaming] 宽限复查无活动，终止残留流式管道 %s', pipelineId.slice(0, 12))
    }
  }, INTERRUPTED_GRACE_MS)

  // 仅补漏失败时提示（此时消息确实可能丢失，需用户手动刷新）
  if (failedPipelines.length > 0) {
    useNotificationStore.getState().addNotification({
      title: '流式消息可能丢失',
      message: `WebSocket 重连期间有 ${failedPipelines.length} 个流式管道可能丢失消息，请检查相关会话或手动刷新`,
      priority: 'high',
      category: 'alert',
      isBlocking: false,
      autoDismissMs: 10000,
      sourceLabel: '系统',
    })
  }
}

/**
 * 处理 SYSTEM_NOTIFICATION 事件（任务完成/失败等系统通知）——系统消息气泡的唯一创建入口。
 * 后端 emit_notification 生成 record_id（唯一 id 来源），事件 payload 带上它；前端用它作
 * 消息 id，与后端落库的 record_id 一致，刷新后按 id 自然去重（与 AI 消息同款 id 契约）。
 */
export function handleSystemNotification(eventData: WsEventData): void {
  const pipelineId = resolvePipelineId(eventData)
  const data = (eventData?.data || eventData) as Record<string, unknown> | undefined
  const content = eventStr(data?.content)
  // 词汇收窄：事件级仅认三档（非法值落 info，不透传任意值进 SystemPart）
  const levelRaw = eventStr(data?.level) || 'info'
  const level = (['info', 'warning', 'error'].includes(levelRaw) ? levelRaw : 'info') as SystemLevel
  const notificationType = eventStr(data?.notificationType)
  const notificationId = eventStr(data?.notification_id)
  // record_id 是后端 emit_notification 生成的【唯一 id 来源】，事件必须携带。
  // 缺失说明后端未正确生成 id —— 直接报错，不做兜底（兜底会掩盖后端 bug，
  // 且无法与 track 落库的 record_id 对齐，导致刷新后重复渲染）。
  const recordId = eventStr(data?.record_id)
  if (!recordId) {
    loggers.websocket.error(
      '[系统通知] record_id 缺失，拒绝创建气泡（后端 emit_notification 必须生成 record_id）: pipeline=%s content=%.40s',
      pipelineId?.slice(0, 12), content.slice(0, 40),
    )
    return
  }

  if (!pipelineId || !content) return

  const pipelineStore = usePipelineMessageStore.getState()

  const existingMsgs = pipelineStore.getMessages(pipelineId)
  // 内存级去重：同一 record_id 的 system 事件只创建一次（防重复投递）。
  // record_id 即消息 id，与后端落库 record_id 一致，刷新时由 initFromAPI 的
  // id 对账（isCoveredByApi）处理流式气泡 vs API 记录的去重。
  const alreadyExists = existingMsgs.some((m) => m.id === recordId)
  if (alreadyExists) return

  loggers.websocket.debug(
    '[MSG-LIFE] 系统通知创建: pipeline=%s content=%.40s',
    pipelineId.slice(0, 12), content.slice(0, 40),
  )

  pipelineStore.addMessage(pipelineId, {
    // id 用后端 record_id（== track 落库 record_id），刷新后 API 返回同 id，
    // isCoveredByApi 按 id 去重，不再产生「流式气泡 + API 记录」两条。
    id: recordId,
    // system 气泡归属该管道的会话（映射缺失挂空串——system 消息无会话导航语义）
    sessionId: pipelineStore.pipelineSessionMap[pipelineId] ?? '',
    role: 'system',
    content,
    timestamp: new Date().toISOString(),
    // seq 只用事件携带的权威值（无则挂空排序末尾，对账纠正）——不本地拼 localMax+1
    sequence: typeof data?.sequence === 'number' ? data.sequence : undefined,
    parts: [
      {
        type: 'system',
        content,
        level,
        notificationType,
        sequence: 0,
      },
    ],
    status: 'completed',
    metadata: {
      record_type: 'system',
      type: 'system',
      sender_type: 'system',
      notification_level: level,
      notification_type: notificationType,
      notification_id: notificationId,
    },
  })
}

/**
 * 处理 COST_UPDATE 事件：写入本轮单轮 token 用量到 contextUsageStore。
 *
 * 后端 track 插件在每轮 llm_call 后推送（tool_execute 轮已跳过），
 * payload = { pipeline_id, total_tokens, input_tokens, output_tokens,
 * cached_tokens, missed_tokens, cache_hit_ratio, cumulative.* }，
 * 均为本轮 API 返回的单轮值（cumulative 为管道累计）。进度条据此按
 * pipeline 实时刷新；cache 维度（命中率/趋势）供上下文用量展示消费。
 *
 * 事件同时是 pipelineStates query 的轮末刷新信号：track 插件与本推送
 * 同点把 track.llm_usage 写入管道 state，输入框指示器从 state 读数
 * （数据不走本事件承载），失效化让 query 立即重拉拿到刚落盘的用量。
 */

/** cache 命中率骤降检测阈值：降幅 ≥30pp 且当前 <70% 视为异常 */
const CACHE_DROP_DELTA = 0.3
const CACHE_DROP_FLOOR = 0.7

/** 已提示骤降未恢复的 pipeline（恢复到 ≥70% 后解除，可再次提示） */
const cacheDropAlerted = new Map<string, boolean>()

/** 命中率骤降检测（task_observability 1b：提示哪轮调用破坏了 cache 前缀） */
function checkCacheDrop(pipelineId: string, prevRatio: number, nextRatio: number): void {
  if (!Number.isFinite(prevRatio) || !Number.isFinite(nextRatio)) return
  if (nextRatio >= CACHE_DROP_FLOOR) {
    cacheDropAlerted.delete(pipelineId)
    return
  }
  const dropped = prevRatio - nextRatio >= CACHE_DROP_DELTA
  if (dropped && !cacheDropAlerted.get(pipelineId)) {
    cacheDropAlerted.set(pipelineId, true)
    useNotificationStore.getState().addNotification({
      category: 'alert',
      title: '缓存命中率骤降',
      message:
        `本轮命中率 ${(nextRatio * 100).toFixed(1)}%（上一轮 ${(prevRatio * 100).toFixed(1)}%）。` +
        '某处输入可能破坏了 cache 前缀，miss 部分将按全价计费。',
      priority: 'normal',
      isBlocking: false,
      sessionId: pipelineId,
      autoDismissMs: 15000,
      sourceLabel: '系统',
    })
    loggers.websocket.warn(
      '[COST_UPDATE] cache 命中率骤降: pipeline=%s %.1f%% → %.1f%%',
      pipelineId, prevRatio * 100, nextRatio * 100,
    )
  }
}

export function handleCostUpdate(eventData: WsEventData): void {
  const pipelineId = resolvePipelineId(eventData)
  if (!pipelineId) return
  const data = (eventData?.data || eventData) as Record<string, unknown> | undefined
  const numOf = (value: unknown): number => (typeof value === 'number' ? value : 0)
  const optNumOf = (value: unknown): number | undefined =>
    typeof value === 'number' ? value : undefined
  const totalTokens = numOf(data?.total_tokens)
  // 后端 tool_execute 轮已过滤，前端再兜底防 0 值覆盖
  if (totalTokens <= 0) return
  const prevUsage = useContextUsageStore.getState().getUsage(pipelineId)
  useContextUsageStore.getState().updateUsage(pipelineId, {
    total_tokens: totalTokens,
    input_tokens: numOf(data?.input_tokens),
    output_tokens: numOf(data?.output_tokens),
    cached_tokens: optNumOf(data?.cached_tokens),
    missed_tokens: optNumOf(data?.missed_tokens),
    cache_hit_ratio: optNumOf(data?.cache_hit_ratio),
    cumulative: data?.cumulative as CumulativeUsage | undefined,
  })
  const nextRatio = data?.cache_hit_ratio
  if (typeof nextRatio === 'number' && prevUsage) {
    checkCacheDrop(pipelineId, prevUsage.hitRatio, nextRatio)
  }
  // FE-10：携带变更管道坐标 → 重拉走 ids= 点拉（只拉变更管道）
  invalidatePipelineStates([pipelineId])
}
