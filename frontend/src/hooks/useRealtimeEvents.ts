/** useRealtimeEvents Hook 订阅实时 WebSocket 事件并路由到 layout mode store 进行展示。 */

import { useEffect } from 'react'
import { WS_LOCAL_EVENTS, WS_SERVER_EVENTS } from '@/constants/websocket'
import { invalidatePipelineAllTasks } from '@/hooks/queries/useAllTasksQuery'
import {
  readLongTermTasks,
  updateLongTermTasksCache,
  invalidateLongTermTasks,
} from '@/hooks/queries/useLongTermTasksQuery'
import {
  invalidatePipelineRuns,
  invalidatePipelineStates,
} from '@/hooks/queries/usePipelineRunsQuery'
import { invalidateSessions, readSessions  } from '@/hooks/queries/useSessionsQuery'
import { notifyPipelineMessage } from '@/lib/systemNotifier'
import * as tokenLifecycle from '@/services/auth/tokenLifecycle'
import { subscribeConnectionRebuilt } from '@/services/connectionSelfHeal'
import { globalWS } from '@/services/websocket/GlobalWebSocket'
import { extractThreadId, rearmStreamWatchdog } from '@/services/websocket/streaming/handlers/utils'
import { useChatInputStore } from '@/stores/chatInputStore'
import { useLayoutModeStore } from '@/stores/layoutModeStore'
import { useLongTermTaskStore } from '@/stores/longTermTaskStore'
import { useNotificationStore } from '@/stores/notificationStore'
import { usePendingInputStore } from '@/stores/pendingInputStore'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { useSessionStore } from '@/stores/sessionStore'
import { mainPipelineIdOf } from '@/utils/mappers'
import type { PendingInputItem } from '@/services/api/pipelines'

/** Hook to subscribe to real-time WebSocket events and update the layout store. Call once in a top-level component (e.g. FiveSpaceHomePage). */
export function useRealtimeEvents(): void {
  const bumpWorkspaceDataVersion = useLayoutModeStore((s) => s.bumpWorkspaceDataVersion)

  useEffect(() => {
    // 防抖用时间戳记录，跟踪上次 fetchMessages 调用时间
    const lastFetchTimeRef = { current: 0 }

    /**
     * 段清单刷新调度（分支切换器可见性）：管道跑完一轮后刷新该管道的段清单。
     * 新段由重新生成/回退/编辑重发产生（内核冻结被换后缀），这些动作都伴随
     * 一轮对话——轮次结束即新段已落库，是最早可安全取清单的时点。
     * 去抖 300ms：一次执行可能连发多轮（多轮工具调用各发一次），合并为一次请求。
     */
    const SEGMENTS_REFRESH_DEBOUNCE_MS = 300
    const segmentsRefreshTimers = new Map<string, ReturnType<typeof setTimeout>>()
    const scheduleSegmentsRefresh = (pipelineId: string) => {
      const pending = segmentsRefreshTimers.get(pipelineId)
      if (pending) clearTimeout(pending)
      segmentsRefreshTimers.set(
        pipelineId,
        setTimeout(() => {
          segmentsRefreshTimers.delete(pipelineId)
          void usePipelineMessageStore.getState().fetchSegments(pipelineId)
        }, SEGMENTS_REFRESH_DEBOUNCE_MS),
      )
    }

    /** WS 重连后重新加载当前会话消息，1 秒防抖避免频繁调用。 流式事件（stream_start 等）由 streaming/index.ts 统一处理，此处不重复订阅。 */
    const handleWsReconnect = () => {
      // 连接已恢复：清除连接类存量通知（2026-11-18 批次 3）——断连/重连失败
      // 条目与「服务请求失败」「连接通道已重建」常驻条目随恢复一并解除，
      // 不留需要逐条手动关的死通知。
      useNotificationStore.getState().clearConnectionErrorNotifications()
      // 重连后补拉管道运行快照（断线期间的 stream_* 增量丢失，以快照对账）。
      // query 化：invalidate runs/states——活跃订阅自动重拉，替代原 store.fetch()。
      // 事件路径「先 invalidate 再取」强制新鲜：staleTime 窗口内直接 fetchQuery
      // 会拿旧缓存，必须失效后由订阅重拉。
      invalidatePipelineRuns()
      invalidatePipelineStates()
      // 断线期间可能有管道出生（任务提交/子任务派发）——会话列表无出生事件源，
      // 唯有在此失效重拉，否则 pipelineIds 陈旧导致任务管道跳转报"找不到"。
      invalidateSessions()
      // 长期任务列表同样可能错过断线期间的状态迁移（无全量出生/变更事件源），
      // 重连即失效重拉，不等 5s 兜底轮询。
      invalidateLongTermTasks()
      // 任务面板全量任务列表同权补漏（中间态推送腿单帧不兜底断窗，面板缓存
      // 只靠 30s 轮询——断线窗口内迁移的状态不在此对账就多滞后一个周期）。
      invalidatePipelineAllTasks()
      // 防抖：1 秒内不重复调用 fetchMessages
      const now = Date.now()
      if (now - lastFetchTimeRef.current < 1000) {
        return
      }
      lastFetchTimeRef.current = now

      const { activeSessionId } = useSessionStore.getState()
      const sessions = readSessions()
      if (!activeSessionId) return
      // 只补当前会话的【主管道】（映射真值 pipelineIds[0]），
      // 不对 session.pipelineIds 全部扇出。
      // 子管道的消息在用户切到对应 tab 时按需加载。
      const session = sessions.find((s) => s.id === activeSessionId)
      const mainPipelineId = session ? mainPipelineIdOf(session) : undefined
      if (!mainPipelineId) return

      // 走 backfill（after_sequence 尾部游标读）而非 init（全量替换）：
      // 0.2 消息分页契约由内核持读面（游标已下推存储层）——backfill
      // 是 O(增量窗口) 的查询，重连补漏秒级；init 全量替换会丢弃刷新前
      // 的一切本地状态，重连场景不需要。
      usePipelineMessageStore
        .getState()
        .loadPipelineMessages(mainPipelineId, {
          threadId: activeSessionId,
          mode: 'backfill',
          skipStreamingCheck: true,
        })
        .then((result) => {
          if (!result.ok) {
            useNotificationStore.getState().addNotification({
              title: '消息同步失败',
              message: 'WebSocket 重连后消息同步失败，请手动刷新页面',
              priority: 'high',
              category: 'error',
              isBlocking: false,
              autoDismissMs: 8000,
              sourceLabel: '系统',
            })
          }
        })
    }

    // 2026-08 清理：execution_start/progress/output/done/cancelled、
    // sub_agent_created/waiting_input/completed、schema_updated 的订阅已删除——
    // 后端（kernel ws_session.rs / capability_router.rs 事件族 + 插件 event-bus.emit
    // 全集）无这些事件名的发射源，订阅是死代码。

    // Task lifecycle handlers

    // 订阅 task_status_update，触发工作区刷新并更新长期任务缓存中的任务状态
    // （query 化：已存在 → updateLongTermTasksCache 单任务增量，零请求；
    //   不存在 → invalidateLongTermTasks，活跃订阅自动重拉替代原 fetchTasks 全量）
    const handleTaskStatusUpdate = (rawData: Record<string, unknown>) => {
      const data = (rawData.data as Record<string, unknown>) || rawData
      const taskId = (data.task_id || data.taskId) as string | undefined
      const newStatus = data.new_status as string | undefined
      const currentPhase = data.current_phase as string | undefined

      if (taskId && newStatus) {
        const exists = readLongTermTasks().some((t) => t.id === taskId)
        if (exists) {
          const updates: Record<string, unknown> = { status: newStatus }
          if (currentPhase) {
            updates.currentPhase = currentPhase
          }
          const errorMsg = data.error as string | undefined
          if (errorMsg) {
            updates.error = errorMsg
          }
          updateLongTermTasksCache((prev) =>
            prev.map((t) => (t.id === taskId ? { ...t, ...updates } : t)),
          )
        } else {
          invalidateLongTermTasks()
        }
      }

      invalidatePipelineAllTasks()
      bumpWorkspaceDataVersion()
    }

    const handleTaskDeleted = (rawData: Record<string, unknown>) => {
      const data = (rawData.data as Record<string, unknown>) || rawData
      const taskId = (data.task_id || data.taskId) as string | undefined

      if (taskId) {
        // query 化：store.deleteTask 内部写 query cache（移除任务 + 清 activeTaskId）
        useLongTermTaskStore.getState().deleteTask(taskId)
        // X18-F1（P-139）：通知中心里带该 taskId 的条目一并摘除（残留只能
        // 点击空路由，留驻到刷新）
        useNotificationStore.getState().pruneForTarget({ taskId })
      }

      bumpWorkspaceDataVersion()
    }

    /** 处理 TaskService 状态机变更事件（running/completed/failed 等切换） */
    const handleTaskStatusChanged = () => {
      bumpWorkspaceDataVersion()
    }

    /**
     * 后台任务终态通知（P-19/U-1 前端订阅腿）：task_completed/task_cancelled/
     * task_failed WS 帧（后端投递腿 = tasks 插件 frontend.emit →
     * session.emit_event，按用户全部连接扇出——不看该任务也收得到）。
     * 防打扰门控：任务管道正是当前活跃管道 = 用户正看着会话收尾（完成态在
     * 消息流里可见），不弹；其余（后台/他 Tab）入通知中心，点击经 taskId
     * 路由任务面板（OBS-R259-1 既有面）。稳定 id = task-terminal-<task_id>-<status>：
     * WS 重连重放同帧按「同 id 更新不新增」去重（badge 不增长、不重弹）。
     * task_failed（P-129 失败通知）：失败帧负载另含失败归因（error /
     * failure_class / failure_reason，后端空串不携带），归因非空入文案；
     * 失败是用户必须看见的异常终态，高优 + error 分类（run_failed 通知卡
     * 同款口径）。
     */
    const handleTaskTerminalNotice = (eventData: {
      data?: Record<string, unknown>
    }) => {
      const data = eventData?.data || {}
      const taskId = typeof data.task_id === 'string' ? data.task_id : ''
      const pipelineId = typeof data.pipeline_id === 'string' ? data.pipeline_id : ''
      const status =
        data.status === 'completed' || data.status === 'cancelled' || data.status === 'failed'
          ? data.status
          : ''
      // 终态真值已变：先对账面板数据源（runs 快照 + 面板全量任务缓存只靠
      // 30s 轮询兜底，终态事件是后端主动推送的状态变更，不消费即显示滞后
      // 一个周期），对账与通知门控无关（活跃管道不弹通知也要对账）。
      invalidatePipelineRuns()
      invalidatePipelineAllTasks()
      // 无锚点（路由/去重键缺失）或未知状态：不通知——降级成无路由的裸提示
      // 只是噪音，终态以任务面板权威投影为准
      if (!taskId || !status) return
      if (pipelineId && pipelineId === usePipelineMessageStore.getState().activePipelineId) {
        return
      }
      const title = typeof data.title === 'string' ? data.title.trim() : ''
      const label = title || `任务 ${taskId.slice(0, 12)}`
      if (status === 'failed') {
        const errorText =
          typeof data.error === 'string' && data.error.trim()
            ? data.error.trim()
            : typeof data.failure_reason === 'string' && data.failure_reason.trim()
              ? data.failure_reason.trim()
              : ''
        useNotificationStore.getState().addNotification({
          id: `task-terminal-${taskId}-failed`,
          title: '后台任务失败',
          message: errorText ? `${label}失败：${errorText}。` : `${label}已失败。`,
          priority: 'high',
          category: 'error',
          isBlocking: false,
          autoDismissMs: 8000,
          taskId,
          sourceLabel: '后台任务',
        })
        return
      }
      useNotificationStore.getState().addNotification({
        id: `task-terminal-${taskId}-${status}`,
        title: status === 'completed' ? '后台任务已完成' : '后台任务已取消',
        message: `${label}已${status === 'completed' ? '完成' : '取消'}。`,
        priority: 'normal',
        category: status === 'completed' ? 'success' : 'info',
        isBlocking: false,
        autoDismissMs: 8000,
        taskId,
        sourceLabel: '后台任务',
      })
    }

    /**
     * 触发器异常交付通知（X24-F1/P-71）：trigger_fired WS 帧（后端投递腿 =
     * triggers_ext FrontendEmitter → session.emit_event，仅 delivery=failed/
     * skipped 出帧；sent 不出帧——正常交付已由聊天注入通道可见，重复触达只是
     * 噪音）。触发器注入失败无重试无补偿（P-61 关联），此前前端零消费，失败
     * 触发器在用户眼里与从未触发无异——高优 error 通知是唯一可见面。
     * 载荷 {trigger_id, name, pipeline_id, delivery, failure?}（failure 非空
     * 才携带）。稳定 id = trigger-fired-<trigger_id>-<delivery>：同帧重放按
     * 「同 id 更新不新增」去重。不携 taskId 路由坐标（触发器无单实体路由面板，
     * 防点击空路由）；缺 trigger_id 或未知 delivery → 不通知（降级裸提示只是
     * 噪音，交付真相以触发器面板/内核日志为准）。
     */
    const handleTriggerFired = (eventData: { data?: Record<string, unknown> }) => {
      const data = eventData?.data || {}
      const triggerId = typeof data.trigger_id === 'string' ? data.trigger_id : ''
      const delivery = data.delivery
      if (!triggerId || (delivery !== 'failed' && delivery !== 'skipped')) return
      const name = typeof data.name === 'string' ? data.name.trim() : ''
      const label = name || `触发器 ${triggerId.slice(0, 12)}`
      const failure = typeof data.failure === 'string' ? data.failure.trim() : ''
      useNotificationStore.getState().addNotification({
        id: `trigger-fired-${triggerId}-${delivery}`,
        title: delivery === 'failed' ? '触发器投递失败' : '触发器投递被跳过',
        message: failure ? `${label}投递异常：${failure}。` : `${label}投递异常，本轮消息未送达目标会话。`,
        priority: 'high',
        category: 'error',
        isBlocking: false,
        autoDismissMs: 8000,
        sourceLabel: '触发器',
      })
    }

    /**
     * 个人助理 direct 日程到点提醒：mode_personal PimDirectNotifier 经
     * frontend.emit 出帧（零 LLM 消耗），应用内通知 + OS 原生系统通知双路触达。
     */
    const handlePimReminder = (eventData: { data?: Record<string, unknown> }) => {
      const data = eventData?.data || {}
      const entity =
        typeof data.entity === 'string' && data.entity.trim() ? data.entity.trim() : 'todo'
      const itemId = typeof data.item_id === 'string' ? data.item_id.trim() : ''
      const title = typeof data.title === 'string' ? data.title.trim() : ''
      const occurrence = typeof data.occurrence === 'string' ? data.occurrence.trim() : ''
      if (!itemId || !title) return
      // 幂等键仅在带 occurrence 时成立（同一条目到点时刻唯一）；无 occurrence 的
      // 帧不含稳定时刻，固定字面量键会永久占死同条目后续提醒，故不传键
      // （通知中心走短窗指纹兜底，系统通知按 notifyPipelineMessage 缺省不去重）
      const dedupeId = occurrence ? `pim-reminder-${entity}-${itemId}-${occurrence}` : undefined
      const message = occurrence ? `${title}（到点：${occurrence}）` : title
      const threadId =
        typeof data.thread_id === 'string' && data.thread_id
          ? data.thread_id
          : typeof data._threadId === 'string' && data._threadId
            ? data._threadId
            : undefined
      useNotificationStore.getState().addNotification({
        ...(dedupeId ? { id: dedupeId } : {}),
        title: '日程提醒',
        message,
        priority: 'high',
        category: 'info',
        isBlocking: false,
        autoDismissMs: 0,
        sourceLabel: '日程提醒',
      })
      void notifyPipelineMessage({
        notifyWorthy: true,
        title: '日程提醒',
        body: message,
        threadId,
        ...(dedupeId ? { dedupeKey: dedupeId } : {}),
      })
    }

    // Subscribe to all events

    // WebSocket lifecycle（仅重连时补漏，首次连接由 setActiveSession 负责加载）
    globalWS.subscribe(WS_LOCAL_EVENTS.RECONNECTED, handleWsReconnect)

    // 通知出队冲刷（批次 5）：notify_judge 判定 worthy 打标晚于 new_message 帧
    // （post 时序错位，管道空闲即补发 notify_flush）。立即弹；dedupeKey=message_id
    // 与帧链路共用幂等记账（押单后的重放/补发不双弹）。body 空（无摘要）由
    // notifyPipelineMessage 静默降级。
    const handleNotifyFlush = (eventData: Record<string, unknown>) => {
      const info = (eventData?.data as Record<string, unknown>) || eventData || {}
      void notifyPipelineMessage({
        notifyWorthy: true,
        title: '灵汐',
        body: typeof info.title === 'string' ? info.title : '',
        threadId: typeof info.thread_id === 'string' ? info.thread_id : undefined,
        dedupeKey: typeof info.message_id === 'string' ? info.message_id : undefined,
      })
    }
    globalWS.subscribe(WS_SERVER_EVENTS.NOTIFY_FLUSH, handleNotifyFlush)

    // 连接池毒化自愈广播（2026-11-18 装机事故批次 2/3）：主进程探活内核健康后
    // 重建 Electron 网络连接池并推送（net:self-heal:rebuilt），常驻通知告知
    // 用户通道已重建、正在重连；重连成功（WS_RECONNECTED）时随连接类存量一并
    // 清除。无 electronAPI（浏览器/移动壳）→ no-op。
    const unsubConnectionRebuilt = subscribeConnectionRebuilt(() => {
      useNotificationStore.getState().addNotification({
        title: '连接通道已重建，正在重连',
        message: '检测到连接通道异常，桌面壳已重建网络连接池，正在重新连接内核。',
        priority: 'high',
        category: 'error',
        isBlocking: false,
        mergeKey: 'conn-self-heal',
        sourceLabel: '系统',
      })
    })

    // Task lifecycle events
    // （task_status_update：tasks 插件中间态推送腿已接线，经 frontend.emit 出帧；
    //   task_status_changed 仍无发射源——订阅保留）
    globalWS.subscribe(WS_SERVER_EVENTS.TASK_STATUS_UPDATE, handleTaskStatusUpdate)
    globalWS.subscribe(WS_SERVER_EVENTS.TASK_STATUS_CHANGED, handleTaskStatusChanged)
    globalWS.subscribe(WS_SERVER_EVENTS.TASK_DELETED, handleTaskDeleted)
    globalWS.subscribe(WS_SERVER_EVENTS.TASK_COMPLETED, handleTaskTerminalNotice)
    globalWS.subscribe(WS_SERVER_EVENTS.TASK_CANCELLED, handleTaskTerminalNotice)
    globalWS.subscribe(WS_SERVER_EVENTS.TASK_FAILED, handleTaskTerminalNotice)
    globalWS.subscribe(WS_SERVER_EVENTS.TRIGGER_FIRED, handleTriggerFired)
    globalWS.subscribe(WS_SERVER_EVENTS.PIM_REMINDER, handlePimReminder)

    /**
     * 发送失败透传（任何错误都必须让用户看见）：
     * user_input 断线排队超 TTL（连接迟迟未恢复）/ 内核 user_input_ack(ok:false)
     * 拒收 → 乐观 user 消息标 failed、停止流式态。错误呈现走操作点（输入框报错）
     * 与通知中心高优告警，不向消息流插 system 气泡——消息流只承载对话与生成
     * 结果，发送失败不是一轮生成，落进气泡只会显示误导性的「生成失败」。
     */
    const handleUserInputSendTimeout = (eventData: {
      data?: {
        thread_id?: string
        pipeline_id?: string
        client_message_id?: string
        reason?: string
        /** ADR 2026-09-29：true=内核 user_input_ack(ok:false) 透传——消息已达服务器被拒收，文案不谎报"后端无记录" */
        serverAware?: boolean
      }
    }) => {
      const info = eventData?.data || {}
      const pipelineId = info.pipeline_id || ''
      const cmid = info.client_message_id || ''
      const reason = info.reason || '连接断开，消息未送达'
      const serverAware = info.serverAware === true

      const ps = usePipelineMessageStore.getState()
      if (pipelineId) {
        if (cmid) {
          // [来源: docs/decisions/2026-08-22-streaming-protocol-rewrite.md]：
          // 乐观 user 在主数组（单一消息数组），发送失败标记 failed
          // （可重试，复用 cmid 幂等重发）——消息不消失、位置不丢
          ps.updateMessage(pipelineId, cmid, { status: 'failed' })
        }
        ps.stopStreaming(pipelineId)
      }

      useNotificationStore.getState().addNotification({
        title: '消息发送失败',
        message: serverAware
          ? `${reason}，请重试或检查会话状态。`
          : `${reason}，请检查连接状态后重新发送。`,
        priority: 'high',
        category: 'error',
        isBlocking: false,
        // 发送失败常驻（2026-11-18 装机事故批次 3）：断连期逐条撤回通知
        // 10s 即逝，用户只看到气泡消失不知根因。同 mergeKey 合并高频失败
        // （毒化期 77 次重连只更新一条）；各消息的 failed 态与会话内气泡
        // 重试按钮承载逐条恢复，通知恒需用户手动关闭（不随重连自动清，
        // 避免用户尚未重发就丢提醒）。
        mergeKey: 'msg-send-failed',
        sourceLabel: '系统',
      })
    }
    globalWS.subscribe(WS_LOCAL_EVENTS.USER_INPUT_SEND_TIMEOUT, handleUserInputSendTimeout)

    /**
     * 入站路由错误回执（ADR 2026-09-29 回执契约的前端半边）：非 user_input 帧
     * 被内核拒绝（regenerate 目标缺失、segment_activate 运行中等）时内核回
     * route_error 帧。fail-closed 拒绝必须让用户看见——只写内核日志 = 用户侧
     * 静默（装机 2026-10-16 实证：回退/编辑重发被拒全程无反馈）。
     */
    const handleRouteError = (eventData: {
      data?: { message_type?: string; thread_id?: string; error?: string }
    }) => {
      const info = eventData?.data || {}
      useNotificationStore.getState().addNotification({
        title: '操作未被服务器接受',
        message: `${info.message_type || '请求'}被拒绝：${info.error || '未知错误'}`,
        priority: 'high',
        category: 'error',
        isBlocking: false,
        autoDismissMs: 10000,
        sourceLabel: '系统',
      })
    }
    globalWS.subscribe(WS_SERVER_EVENTS.ROUTE_ERROR, handleRouteError)

    /**
     * pending 输入队列同步（ADR-2026-08-26）：内核入队/消费/修改/删除时推送
     * 全量列表，前端据此刷新队列条（执行中发送的消息在等待窗口内可见可管理）。
     * action="returned"（用户裁定 2026-09-11）：停止生成时内核同步清队列并把
     * 退回条目随事件发还——回填输入框（追加语义，保留已有草稿）+ 清空队列条。
     */
    const handlePendingInputsChanged = (eventData: {
      data?: {
        pipeline_id?: string
        action?: string
        items?: unknown[]
        consumed_messages?: unknown[]
      }
    }) => {
      const data = eventData?.data
      const pipelineId = data?.pipeline_id
      // 队列消费 = 新 run 起点：清上轮 settled 滞留（ffdb6d087487；直跑路径由
      // user_message_confirmed 同款承担）
      if (pipelineId) usePipelineMessageStore.getState().setGenerationSettled(pipelineId, false)
      if (!pipelineId) return
      const items = (data?.items ?? []) as PendingInputItem[]
      // 轮边界注入消费（docs/working/待输入队列轮边界注入_台账.md R2）：注入
      // 消息走与正常发送同一条认领链——consumed 事件逐条携带权威 record
      // （指纹 record_id/seq/原文），claimUserMessage 裁决 upgrade/insert，
      // 气泡终态必携排序键（无 seq 消息按排序键永久垫底的根因修复）。
      // 链级 drain 消费路径恒不带该字段，认领链路不受扰。
      const consumedMessages = (data?.consumed_messages ?? []) as Array<{
        client_message_id?: string
        id?: string
        sequence?: number
        content?: unknown
      }>
      for (const rec of consumedMessages) {
        if (!rec.client_message_id || !rec.id) continue
        usePipelineMessageStore.getState().claimUserMessage(pipelineId, rec.client_message_id, {
          id: rec.id,
          content: rec.content,
          sequence: rec.sequence,
        })
      }
      if (data?.action === 'returned') {
        // 只回填用户消息：trigger/task/system 来源的条目（如子任务完成通知）
        // 不是用户输入，退回输入框只会刷屏——丢弃。内核同刀（2026-10-27）只
        // 退回 user 来源，System 条目（regenerate 重跑等）留队交 drain 消费，
        // 队列条以权威 GET 收敛而非乐观清空。
        const contents = items
          .filter((item) => item.source === 'user')
          .map((item) => item.content)
          .filter((c): c is string => Boolean(c))
          .join('\n')
        if (contents) useChatInputStore.getState().requestInsert(contents)
        void usePendingInputStore.getState().load(pipelineId)
        return
      }
      usePendingInputStore.getState().syncFromEvent(pipelineId, items)
    }
    globalWS.subscribe(WS_SERVER_EVENTS.PENDING_INPUTS_CHANGED, handlePendingInputsChanged)

    /**
     * user 消息早回执（聊天消息流权威化设计真值 docs/working/聊天消息流权威化重设计_20261027.md
     * 不变量 1）：直跑 run 起手消息落库后内核即时下发权威认领载荷——气泡只认
     * 引擎确认（与正常发送/队列消费同一条 claimUserMessage 认领链，候选缺失
     * 即 insert 补插），替代乐观气泡的可见性职责。
     */
    const handleUserMessageConfirmed = (eventData: {
      data?: {
        pipeline_id?: string
        client_message_id?: string
        record?: { id?: string; sequence?: number; content?: unknown }
      }
    }) => {
      const data = eventData?.data
      const pipelineId = data?.pipeline_id
      const cmid = data?.client_message_id
      if (!pipelineId || !cmid) return
      // 直跑新输入 = 新 run 起点：清上轮 settled 滞留（ffdb6d087487）
      usePipelineMessageStore.getState().setGenerationSettled(pipelineId, false)
      usePipelineMessageStore.getState().claimUserMessage(pipelineId, cmid, {
        id: data.record?.id,
        content: data.record?.content,
        sequence: data.record?.sequence,
      })
    }
    globalWS.subscribe(WS_SERVER_EVENTS.USER_MESSAGE_CONFIRMED, handleUserMessageConfirmed)

    /**
     * 消息截断权威事件（不变量 3）：重新生成/回退/编辑重发的内核截断落库完成
     * 后按 seq 收敛本地视图——前端不做乐观截断/改写，本事件是唯一收敛源。
     * 段清单同刀刷新（截断产生新冻结段，‹i/n› 切换器即时可见）。
     */
    const handleMessagesTruncated = (eventData: {
      data?: {
        pipeline_id?: string
        truncate_before_seq?: number
        updated_messages?: Array<{ sequence?: number; content?: unknown }>
      }
    }) => {
      const data = eventData?.data
      const pipelineId = data?.pipeline_id
      const before = data?.truncate_before_seq
      if (!pipelineId || typeof before !== 'number') return
      usePipelineMessageStore
        .getState()
        .applyTruncation(pipelineId, before, data?.updated_messages)
      scheduleSegmentsRefresh(pipelineId)
    }
    globalWS.subscribe(WS_SERVER_EVENTS.MESSAGES_TRUNCATED, handleMessagesTruncated)

    /**
     * 轮次收尾兜底对账（2026-10-19 装机实证：consumed 事件丢失窗口——WS 重连
     * 重放溢出/effect 重挂载——会让队列条永久陈旧，消息已执行但条目还挂着）。
     * 队列视图此前纯事件驱动无对账，本 handler 在整次执行终止信号上对"本地
     * 队列非空"的管道做一次 GET 对账（幂等，消费真相以后端为准）。代价：仅
     * 队列非空的管道发一次请求；stream_error 路径 round_finished 同样发射
     * （emit_round_finished_event failed=true 幂等兜底），失败收尾同样收敛。
     */
    const handleRoundFinishedQueueReconcile = (eventData: {
      data?: { pipeline_id?: string }
    }) => {
      const pipelineId = eventData?.data?.pipeline_id
      if (!pipelineId) return
      // 无条件对账（2026-10-29）：本地队列为空时也必须拉一次——漏接 enqueued
      // 事件的唯一自愈通道；条件化会永久掩盖「条目已入队但前端不知道」。
      void usePendingInputStore.getState().load(pipelineId)
      // 段清单刷新（分支切换器可见性）：重新生成/回退/编辑重发都会把被换后缀
      // 冻结为新段（内核 freeze_segment op），这些动作都跑一轮对话——轮次结束
      // 即新段已落库。此刻刷新清单，‹i/n› 切换器随即可见。此前段清单只在
      // 「打开会话」与「段激活 ack」两处刷新，重新生成产生的新段前端永不知晓
      // → 切换器在会话生命周期内不出现（用户实证：重试多次仍无切换按钮）。
      scheduleSegmentsRefresh(pipelineId)
      // 轮次结束 = 该管道本轮不可能还在压缩中：清除「压缩中」标记（兜底
      // 清除路径——压缩进程被引擎超时丢弃时不会有 compression_ended）。
      usePipelineMessageStore.getState().setCompressing(pipelineId, false)
    }
    globalWS.subscribe(WS_SERVER_EVENTS.PIPELINE_ROUND_FINISHED, handleRoundFinishedQueueReconcile)

    /**
     * 压缩开始 / 结束（context_window_guard 经 frontend.emit 透传）：
     * 上下文压缩是分钟级同步调用（实测 6~18 分钟），期间管道不产出任何流式
     * 内容——只显示通用「思考中」用户无法区分「模型在思考」与「正在压缩」，
     * 压缩卡死时也无从判断（用户裁定 2026-10-28）。据此把等待指示器切成
     * 「压缩中」，压缩结束（成功或失败）再切回。
     *
     * 必达性：compression_ended 在压缩进程被引擎超时丢弃时不会到达，故另有
     * 轮次结束兜底清除（上）。
     *
     * 看门狗衔接：压缩期间 90s 流式看门狗不掐流式态（占位气泡保留「压缩中」），
     * 压缩结束后按新预算重新计时——压缩后的模型等待期拿完整周期。
     */
    const handleCompressionStarted = (eventData: { data?: { pipeline_id?: string } }) => {
      const pipelineId = eventData?.data?.pipeline_id
      if (!pipelineId) return
      usePipelineMessageStore.getState().setCompressing(pipelineId, true)
    }
    const handleCompressionEnded = (eventData: { data?: { pipeline_id?: string } }) => {
      const pipelineId = eventData?.data?.pipeline_id
      if (!pipelineId) return
      usePipelineMessageStore.getState().setCompressing(pipelineId, false)
      rearmStreamWatchdog(pipelineId)
    }
    globalWS.subscribe(WS_SERVER_EVENTS.COMPRESSION_STARTED, handleCompressionStarted)
    globalWS.subscribe(WS_SERVER_EVENTS.COMPRESSION_ENDED, handleCompressionEnded)

    /**
     * 上下文压缩无产出（context_window_guard 经 frontend.emit 透传）：
     * 压缩失败不阻塞管线（fail-open 降级），但上下文会持续膨胀——后端
     * 已按故障周期去重（连续失败只推一次，成功后复位），前端照常弹通知。
     *
     * 常驻（autoDismissMs: 0）：压缩本身要跑一分半以上，8 秒即消失、又不进
     * 通知中心的浮条，用户离开屏幕就永远看不到（2026-10-28、2026-12-08 两次
     * 装机实证）。常驻报错会展开通知面板，用户关闭才消失。message 是后端给出
     * 的具体原因（哪一块解析失败 / 没有可压缩内容 / 调用失败）。
     */
    const handleCompressionFailed = (eventData: {
      data?: { thread_id?: string; pipeline_id?: string; message?: string }
    }) => {
      const data = eventData?.data || {}
      useNotificationStore.getState().addNotification({
        title: '上下文压缩失败',
        message: data.message || '会话继续但上下文将持续膨胀，建议关注会话状态或新建会话。',
        priority: 'high',
        category: 'error',
        isBlocking: false,
        autoDismissMs: 0,
        sourceLabel: '上下文压缩',
      })
    }
    globalWS.subscribe(WS_SERVER_EVENTS.COMPRESSION_FAILED, handleCompressionFailed)

    /**
     * 压缩波次完成（context_window_guard 压缩成功时 frontend.emit 透传）：
     * 压缩以 set(seq, 块/null) ops 原地重写 message_slots → 内容寻址指纹变异，
     * 前端跨压缩持有的 recordId 过期（回退/编辑重发出站 wire id miss）。
     * 收到后按 API 权威全量对账刷新（fetchMessages 无游标 → initFromAPI：
     * id/cmid/recordId 三键收敛，API 权威版自带新指纹；飞行中窗口保护在途
     * 消息不被误清）。去抖 500ms：事件在插件 execute 内发出、槽位 ops 由引擎
     * 在 execute 返回后落库，立即拉取的快照可能早于改写落库；同管道连续波次
     * 也合并为一次。流式中不跳过——压缩正发生在管道运行内，这是唯一对账时机
     * （loadPipelineMessages/reconcileFromAPI 的流式跳过语义在此不适用）。
     */
    const COMPRESSION_RECONCILE_DEBOUNCE_MS = 500
    const compressionReconcileTimers = new Map<string, ReturnType<typeof setTimeout>>()
    const handleCompressionApplied = (eventData: {
      data?: { thread_id?: string; pipeline_id?: string }
    }) => {
      const pipelineId = eventData?.data?.pipeline_id || ''
      const threadId = eventData?.data?.thread_id || ''
      if (!pipelineId || !threadId) {
        console.warn('[COMPRESSION_APPLIED] 坐标缺失，跳过对账', eventData?.data)
        return
      }
      const pending = compressionReconcileTimers.get(pipelineId)
      if (pending) clearTimeout(pending)
      compressionReconcileTimers.set(
        pipelineId,
        setTimeout(() => {
          compressionReconcileTimers.delete(pipelineId)
          usePipelineMessageStore
            .getState()
            .fetchMessages(pipelineId, { threadId })
            .catch(() => {
              // 对账失败 = 旧指纹残留，回退/编辑重发可能失败（内核账本回溯兜底）
              // ——必须让用户可见，静默会把故障留到操作失败那一刻才暴露。
              useNotificationStore.getState().addNotification({
                title: '压缩后消息对账失败',
                message: '上下文压缩后消息同步失败，回退/编辑重发可能失败，建议刷新页面重试。',
                priority: 'normal',
                category: 'error',
                isBlocking: false,
                autoDismissMs: 8000,
                sourceLabel: '上下文压缩',
              })
            })
        }, COMPRESSION_RECONCILE_DEBOUNCE_MS),
      )
    }
    globalWS.subscribe(WS_SERVER_EVENTS.COMPRESSION_APPLIED, handleCompressionApplied)

    /**
     * 段激活 ack（消息段模型 §5.1 WS 面：‹i/n› 多代切换 / 多端激活的对账事件）。
     * 服务端按后缀语义整段替换落库后推送，防抖 500ms 复用压缩对账
     * compressionReconcileTimers 模式：替换落库与事件发出存在竞态窗口，立即
     * 拉取的快照可能早于写库；多端连续激活合并为一次。对账 = 消息全量重拉
     * （initFromAPI 按 id/cmid/recordId 三键权威替换，乐观段视图被启用序列
     * 覆盖）+ 段清单刷新（激活会把切换前后缀冻结为新段，spanIndex 随之增长）
     * + 清乐观标记。对账失败必须可见：乐观视图与权威序列分叉会一直留存。
     */
    const SEGMENT_RECONCILE_DEBOUNCE_MS = 500
    const segmentReconcileTimers = new Map<string, ReturnType<typeof setTimeout>>()
    const handleSegmentActivated = (eventData: {
      data?: { thread_id?: string; pipeline_id?: string; segment_id?: string; _threadId?: string }
      _threadId?: string
    }) => {
      const pipelineId = eventData?.data?.pipeline_id || ''
      // 内核 emit_event 统一封装的会话坐标是 data._threadId（与流式族同口径，
      // 复用 extractThreadId 提取）；插件 frontend.emit 形态才携带 thread_id。
      const threadId = extractThreadId(eventData) || eventData?.data?.thread_id || ''
      const segmentId = eventData?.data?.segment_id || ''
      if (!pipelineId || !threadId) {
        console.warn('[SEGMENT_ACTIVATED] 坐标缺失，跳过对账', eventData?.data)
        return
      }
      const pending = segmentReconcileTimers.get(pipelineId)
      if (pending) clearTimeout(pending)
      segmentReconcileTimers.set(
        pipelineId,
        setTimeout(() => {
          segmentReconcileTimers.delete(pipelineId)
          const ps = usePipelineMessageStore.getState()
          Promise.all([
            ps.fetchMessages(pipelineId, { threadId }),
            ps.fetchSegments(pipelineId),
          ])
            .then(() => {
              // 段视图标记保留（=「当前在看第几代」）：ack 的段与本地标记一致时，
              // 服务端启用序列就是这一代，标记是准确的，清掉反而把 ‹/› 的落点
              // 重置回最新归档代——同一代内容与当前代逐字节相同时（重试后模型
              // 给出同样回复），下一次 ‹ 又落回它 →「往前翻永远翻到同一代」
              // 死循环（用户实证：反复前翻仍是同一气泡）。
              // 仅当 ack 的段与本地标记不同（他端切换/本地乐观态已失效）才清。
              const marker = usePipelineMessageStore.getState().segmentViewByPipeline[pipelineId]
              if (!marker || marker.segmentId !== segmentId) {
                ps.clearSegmentView(pipelineId)
              }
            })
            .catch(() => {
              useNotificationStore.getState().addNotification({
                title: '对话版本切换对账失败',
                message: '版本切换后消息同步失败，建议刷新页面查看当前启用的内容。',
                priority: 'normal',
                category: 'error',
                isBlocking: false,
                autoDismissMs: 8000,
                sourceLabel: '对话版本',
              })
            })
        }, SEGMENT_RECONCILE_DEBOUNCE_MS),
      )
    }
    globalWS.subscribe(WS_SERVER_EVENTS.SEGMENT_ACTIVATED, handleSegmentActivated)

    /**
     * 被超限踢旧（同账号连接数已满，最旧连接被替换，code=4000）：本页已永久
     * 失联且不再自动重连——必须明示用户，否则页面静默装死、消息全黑洞。
     * 多前端连接下配额内并存不踢（ADR 2026-10-01），仅连接数超上限时触发。
     */
    const handleKickedByReplacement = () => {
      useNotificationStore.getState().addNotification({
        title: '连接数已满，本页连接被替换',
        message: '同一账号的前端连接数已达上限，最旧连接（本页）被替换，本页已停止接收消息。请关闭多余前端页面，或刷新本页重新接管连接。',
        priority: 'high',
        category: 'error',
        isBlocking: false,
        autoDismissMs: 0, // 常驻：静默装死比打扰更糟
        sourceLabel: '系统',
      })
    }
    globalWS.subscribe(WS_LOCAL_EVENTS.KICKED_BY_REPLACEMENT, handleKickedByReplacement)

    // visibility 回前台主动重连：浏览器后台时节流 setInterval 心跳 + uvicorn ws_ping_timeout
    // 会掐断连接，但 onclose 可能在标签页冻结期间被延迟。回前台时主动检测：连接已断则重连，
    // 重连成功后 onopen 自动发 reconnected → 上方 handleWsReconnect 自动追新（fan-out 复用）。
    // 连接仍活着则不动（说明 WS 一直收消息，状态本就最新）。
    const handleVisibilityChange = () => {
      if (document.visibilityState !== 'visible') return
      if (globalWS.status === 'connected') return
      // 被 4000 踢旧（本页已被超限踢旧替换）：不自动重连，避免重连后再超限
      // 循环（connect() 内部同样拦截，此处显式短路 + 留痕便于排查）
      if (globalWS.wasKickedByReplacement()) {
        console.warn('[useRealtimeEvents] 本页被超限踢旧(code=4000)，回前台不自动重连（刷新页面可恢复）')
        return
      }
      // 「用前保证新鲜」（tokenLifecycle 唯一实现）：未过期直接返回当前 token；
      // 已过期先刷新，刷新失败返回 null——绝不用过期 token 硬连（4001 → 重连风暴），
      // 交由 GlobalWebSocket 既有重连机制退避处理（它有 isAuthFailureFromError
      // 判断，瞬时故障不登出）。
      void tokenLifecycle
        .ensureFreshToken()
        .then((token) => {
          if (token) {
            globalWS.connect(token)
          }
        })
        .catch(() => {
          // refresh 失败：不主动连，不登出，交给 GlobalWebSocket 既有重连兜底
        })
    }
    document.addEventListener('visibilitychange', handleVisibilityChange)

    return () => {
      // WebSocket lifecycle
      globalWS.unsubscribe(WS_LOCAL_EVENTS.RECONNECTED, handleWsReconnect)
      unsubConnectionRebuilt()
      document.removeEventListener('visibilitychange', handleVisibilityChange)

      // Task lifecycle events
      globalWS.unsubscribe(WS_SERVER_EVENTS.TASK_STATUS_UPDATE, handleTaskStatusUpdate)
      globalWS.unsubscribe(WS_SERVER_EVENTS.TASK_STATUS_CHANGED, handleTaskStatusChanged)
      globalWS.unsubscribe(WS_SERVER_EVENTS.TASK_DELETED, handleTaskDeleted)
      globalWS.unsubscribe(WS_SERVER_EVENTS.TASK_COMPLETED, handleTaskTerminalNotice)
      globalWS.unsubscribe(WS_SERVER_EVENTS.TASK_CANCELLED, handleTaskTerminalNotice)
      globalWS.unsubscribe(WS_SERVER_EVENTS.TASK_FAILED, handleTaskTerminalNotice)
      globalWS.unsubscribe(WS_SERVER_EVENTS.TRIGGER_FIRED, handleTriggerFired)
      globalWS.unsubscribe(WS_SERVER_EVENTS.PIM_REMINDER, handlePimReminder)
      globalWS.unsubscribe(WS_LOCAL_EVENTS.USER_INPUT_SEND_TIMEOUT, handleUserInputSendTimeout)
      globalWS.unsubscribe(WS_SERVER_EVENTS.NOTIFY_FLUSH, handleNotifyFlush)
      globalWS.unsubscribe(WS_SERVER_EVENTS.ROUTE_ERROR, handleRouteError)
      globalWS.unsubscribe(WS_SERVER_EVENTS.PENDING_INPUTS_CHANGED, handlePendingInputsChanged)
      globalWS.unsubscribe(
        WS_SERVER_EVENTS.PIPELINE_ROUND_FINISHED,
        handleRoundFinishedQueueReconcile,
      )
      for (const timer of segmentsRefreshTimers.values()) clearTimeout(timer)
      segmentsRefreshTimers.clear()
      globalWS.unsubscribe(WS_SERVER_EVENTS.COMPRESSION_FAILED, handleCompressionFailed)
      globalWS.unsubscribe(WS_SERVER_EVENTS.COMPRESSION_STARTED, handleCompressionStarted)
      globalWS.unsubscribe(WS_SERVER_EVENTS.COMPRESSION_ENDED, handleCompressionEnded)
    globalWS.unsubscribe(WS_SERVER_EVENTS.COMPRESSION_APPLIED, handleCompressionApplied)
    for (const timer of compressionReconcileTimers.values()) clearTimeout(timer)
    compressionReconcileTimers.clear()
    globalWS.unsubscribe(WS_SERVER_EVENTS.SEGMENT_ACTIVATED, handleSegmentActivated)
    for (const timer of segmentReconcileTimers.values()) clearTimeout(timer)
    segmentReconcileTimers.clear()
      globalWS.unsubscribe(WS_LOCAL_EVENTS.KICKED_BY_REPLACEMENT, handleKickedByReplacement)
    }
  }, [bumpWorkspaceDataVersion])
}
