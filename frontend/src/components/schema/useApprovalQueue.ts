// @feature: FP-0.2.四 前端Schema | @vision: V2 全能闭环 | @ci: frontend-test
/**
 * useApprovalQueue — 审批队列数据源编排 hook（审查 SF-5：从 SchemaFullscreenHost
 * 宿主组件抽出，宿主回归渲染/交互编排）。
 *
 * 职责（数据源两源合并，设计 §5.7 / §5.8.4）：
 * 1. 声明收集：space="fullscreen" 且 trigger="on_event:xxx" 的 widget 声明
 *    （contributionRegistry，注册表版本号订阅收晚装载声明）
 * 2. WS 实时入队：为每个触发事件名订阅 globalWS，事件到达 → wsEventToApprovalInput
 *    归一 → mergeApprovalItems 字段级合并（requestId 去重）
 * 3. inbox 存量对账：挂载拉一次（端点不可达降级空合并，不阻断 WS 实时通道）；
 *    MF-3（审查）：订阅 approval_inbox_changed（后端 ticket 写面广播，commit
 *    3587f3b2ef）重触发对账——面板挂载后新建/决策的审批不再只能靠挂载时
 *    一次性拉取
 */

import { useEffect, useState, useSyncExternalStore } from 'react'
import { API_ENDPOINTS } from '@/constants/api'
import { INTERACTION_PENDING_POLL_INTERVAL_MS } from '@/hooks/useInteractionHandler'
import apiClient from '@/services/api/client'
import { contributionRegistry } from '@/services/schema/ContributionRegistry'
import { globalWS } from '@/services/websocket/GlobalWebSocket'
import {
  inboxResponseToItems,
  mergeApprovalItems,
  type ApprovalCategory,
  type ApprovalItemInput,
} from '@/utils/approvalGroups'
import { startVisiblePolling } from '@/utils/visiblePolling'
import type { WidgetDeclaration } from '@/services/schema/ContributionRegistry'

/** 结构化选项（提交契约：只提交 id，label 仅展示，semantics 驱动 review 标准按钮） */
export interface SchemaChoiceOption {
  id: string
  label: string
  semantics?: string
}

/** 事件驱动浮层的标准化条目（WS approval.created 原始形状） */
export interface SchemaEventItem {
  /** 命中的声明 ID */
  declarationId: string
  /** 触发事件名 */
  eventName: string
  /** 原始事件 payload（合并进声明 props 传给 widget） */
  payload: Record<string, unknown>
  /** 请求 ID（去重 / 提交回执） */
  requestId: string
  title: string
  mode: 'review' | 'choice' | 'conversation'
  options: SchemaChoiceOption[]
}

/** 从声明 trigger（"on_event:xxx"）求值事件名；非 on_event 触发返回 null */
export function parseEventTrigger(trigger: string | undefined): string | null {
  if (!trigger) return null
  const m = /^on_event:(.+)$/.exec(trigger)
  return m ? m[1] : null
}

/** 收集指定 space 下 trigger=on_event:* 的声明（可注入，测试隔离） */
export function collectFullscreenEventDeclarations(
  declarations: WidgetDeclaration[],
  space = 'fullscreen',
): Array<{ declaration: WidgetDeclaration; eventName: string }> {
  const out: Array<{ declaration: WidgetDeclaration; eventName: string }> = []
  for (const d of declarations) {
    if (d.space && d.space !== space) continue
    const eventName = parseEventTrigger(d.trigger)
    if (eventName) out.push({ declaration: d, eventName })
  }
  return out
}

/** 从原始事件数据提取 payload（兼容 data 嵌套与扁平两种封装） */
function extractRawPayload(rawData: Record<string, unknown>): Record<string, unknown> {
  return (rawData.data as Record<string, unknown>) || rawData
}

/** 结构化选项解析：choice_options 优先（id/label/semantics），旧 options 字符串数组
 * 按 id=索引回退（旧 _build_options 的既定形状）——保证升级窗口期旧卡可点 */
function parseChoiceOptions(data: Record<string, unknown>): SchemaChoiceOption[] {
  const detailed = data.choice_options
  if (Array.isArray(detailed)) {
    return detailed
      .filter((o): o is Record<string, unknown> => typeof o === 'object' && o !== null)
      .map((o, i) => ({
        id: typeof o.id === 'string' && o.id ? o.id : String(i),
        label: typeof o.label === 'string' ? o.label : String(o.label ?? ''),
        ...(typeof o.semantics === 'string' && o.semantics ? { semantics: o.semantics } : {}),
      }))
  }
  const legacy = data.options
  if (Array.isArray(legacy)) {
    return legacy.map((label, i) => ({
      id: String(i),
      label: typeof label === 'string' ? label : String(label ?? ''),
    }))
  }
  return []
}

/** 事件 payload → 标准化条目（与后端 approval.created payload 对齐） */
export function toSchemaEventItem(
  declarationId: string,
  eventName: string,
  rawData: Record<string, unknown>,
): SchemaEventItem | null {
  const data = extractRawPayload(rawData)
  const requestId = (data.request_id as string) || (data.approval_id as string)
  if (!requestId) return null
  const mode = (data.mode as SchemaEventItem['mode']) || 'review'
  return {
    declarationId,
    eventName,
    payload: data,
    requestId,
    title:
      (data.title as string) ||
      (data.summary as string) ||
      (data.message as string) ||
      (mode === 'choice' ? '请选择' : mode === 'conversation' ? '请回复' : '审阅请求'),
    mode,
    options: parseChoiceOptions(data),
  }
}

function payloadStr(d: Record<string, unknown>, k: string): string | undefined {
  const v = d[k]
  return typeof v === 'string' && v ? v : undefined
}

/** WS payload 的 category/blocking 后端已随事件下发（MF-1 后端半，commit
 *  3587f3b2ef）——缺失留 undefined 由 inbox 对账经 mergeApprovalItems 字段级
 *  补齐；伪造具体值（generic/false）会把字段永久锁死，阻断补齐。 */
function toCategory(v: unknown): ApprovalCategory | undefined {
  return v === 'decision' || v === 'permission' || v === 'generic' ? v : undefined
}

/** WS 标准化条目 → 分组派生条目（来源坐标字段映射；缺项由 resolver 解析链兜底） */
function wsEventToApprovalInput(item: SchemaEventItem): ApprovalItemInput {
  const d = item.payload
  return {
    requestId: item.requestId,
    title: item.title,
    payload: d,
    declarationId: item.declarationId,
    eventName: item.eventName,
    mode: item.mode,
    options: item.options,
    category: toCategory(d.category),
    blocking: typeof d.blocking === 'boolean' ? d.blocking : undefined,
    status: 'pending',
    createdAt: payloadStr(d, 'created_at'),
    deadlineAt: payloadStr(d, 'deadline_at'),
    sessionId: payloadStr(d, 'session_id'),
    threadId: payloadStr(d, 'thread_id'),
    pipelineId: payloadStr(d, 'pipeline_id'),
    agentName: payloadStr(d, 'agent_name'),
    agentLevel: payloadStr(d, 'agent_level'),
  }
}

export interface UseApprovalQueueOptions {
  /** 注入声明（缺省读 contributionRegistry.getAllWidgets()，即生产消费链路） */
  declarations?: WidgetDeclaration[]
  /** 目标空间（缺省 fullscreen） */
  space?: string
}

/** 审批队列数据源编排（声明收集 + WS 实时 + inbox 对账 + 变更广播重拉） */
export function useApprovalQueue({ declarations, space = 'fullscreen' }: UseApprovalQueueOptions) {
  const [eventDecls, setEventDecls] = useState<
    Array<{ declaration: WidgetDeclaration; eventName: string }>
  >([])
  const [queue, setQueue] = useState<ApprovalItemInput[]>([])
  // inbox 重拉触发器（MF-3：approval_inbox_changed 广播 → 递增 → 对账 effect 重跑）
  const [inboxTick, setInboxTick] = useState(0)

  // 声明收集（trigger 求值 + space 过滤）。getAllWidgets() 每次返回新数组引用，
  // 只在依赖变化时重算，避免订阅 effect 反复重挂。注册表版本号订阅：装载晚于
  // 挂载时 effect 重跑收声明（非响应式单例直读不订阅则永空，同 DeclaredWidgetLayer）
  const widgetStoreVersion = useSyncExternalStore(
    (listener) => contributionRegistry.subscribe(listener),
    () => contributionRegistry.getVersion(),
  )
  useEffect(() => {
    const decls = declarations ?? contributionRegistry.getAllWidgets()
    setEventDecls(collectFullscreenEventDeclarations(decls, space))
  }, [declarations, space, widgetStoreVersion])

  // 为每个触发事件名注册订阅；事件到达 → 审批条目入队（两源合并去重）
  useEffect(() => {
    const handlers = new Map<string, (raw: Record<string, unknown>) => void>()
    for (const { declaration, eventName } of eventDecls) {
      const handler = (raw: Record<string, unknown>) => {
        const item = toSchemaEventItem(declaration.id, eventName, raw)
        if (!item) return
        setQueue((prev) => mergeApprovalItems(prev, [wsEventToApprovalInput(item)]))
      }
      handlers.set(eventName, handler)
      globalWS.subscribe(eventName, handler)
    }
    return () => {
      for (const [eventName, handler] of handlers) {
        globalWS.unsubscribe(eventName, handler)
      }
    }
  }, [eventDecls])

  // inbox 存量对账（§5.7）：有声明才拉（无声明不动作），与 WS 实时两源合并。
  // MF-3：approval_inbox_changed 广播 → inboxTick 递增 → 本 effect 重跑重拉——
  // 面板挂载后新建（含权限类）/决策回写的审批经后端 ticket 写面广播到达。
  // 假设：inbox ticket 统一挂首个 fullscreen 声明（当前唯一消费者 approval_panel）；
  // 多声明场景 ticket 的 declarationId 归属需后端在 ticket 中携带后再精确化。
  // 端点不可达降级空合并——WS 实时通道仍在，读面失败不阻断审批主链。
  useEffect(() => {
    if (eventDecls.length === 0) return
    let cancelled = false
    const declId = eventDecls[0]?.declaration.id ?? 'approval_panel'
    apiClient
      .get<{ pipelines?: unknown }>(API_ENDPOINTS.INTERACTION.INBOX)
      .then((resp) => {
        if (cancelled) return
        setQueue((prev) => mergeApprovalItems(prev, inboxResponseToItems(resp.data, declId)))
      })
      .catch((err: unknown) => {
        // 降级契约（与后端 inbox 读面镜像）：拉取失败不崩、不打断 WS 实时流；
        // warn 级留痕供排障（不弹用户提示，审查 SF-4）
        console.warn('[approval] inbox 对账失败（降级为仅 WS 实时）:', err)
      })
    // 兜底轮询（列表可见性修复）：approval_inbox_changed 事件当前无后端广播方，
    // 挂载后新建的审批（权限类不经 approval.created 事件）此前只能靠「恰好挂载时
    // 在场」的首拉可见——WS 首事件丢失即永久不可见。轮询与卡片通道
    // （useInteractionHandler INTERACTION_PENDING_POLL_INTERVAL_MS）同源同频；
    // 与 approval_inbox_changed 事件重拉幂等（mergeApprovalItems 按 requestId 去重），
    // 后端若补上广播，两者并存互不冲突。页面隐藏期间不发（无人观看的空转
    // 请求），转回可见立即补一次；WS 实时入队不受可见性影响。
    const stopPolling = startVisiblePolling(INTERACTION_PENDING_POLL_INTERVAL_MS, () =>
      setInboxTick((t) => t + 1),
    )
    return () => {
      cancelled = true
      stopPolling()
    }
  }, [eventDecls, inboxTick])

  // MF-3 订阅 + M2a修复（NF-1）：后端 ticket 写面广播（创建/决策/超时统一经
  // _persist_ticket emit，payload 携带 ticket_id + status + inbox_rev）。
  // 已决（status 非 pending）→ 按 ticket_id 定点移除（设计 §5.8.4「已决两处
  // 同时移除（不整表重拉）」）——已决不计数、不灰化留位、不复活；
  // pending（新建）→ inboxTick 递增重拉对账（挂载后新建可见，MF-3 语义保留）；
  // payload 异常形状（缺 ticket_id/status）→ 保守重拉不丢变更。
  useEffect(() => {
    if (eventDecls.length === 0) return
    const handler = (rawData: Record<string, unknown>) => {
      const data = (rawData.data as Record<string, unknown>) || rawData
      const ticketId = typeof data.ticket_id === 'string' && data.ticket_id ? data.ticket_id : ''
      const status = typeof data.status === 'string' ? data.status : ''
      if (ticketId && status && status !== 'pending') {
        setQueue((prev) => prev.filter((p) => p.requestId !== ticketId))
        return
      }
      setInboxTick((t) => t + 1)
    }
    globalWS.subscribe('approval_inbox_changed', handler)
    return () => globalWS.unsubscribe('approval_inbox_changed', handler)
  }, [eventDecls])

  return { eventDecls, queue, setQueue }
}
