// @feature: FP-0.2.四 前端Schema | @vision: V2 全能闭环 | @ci: frontend-test
/**
 * approvalGroups — 审批三层分组派生纯函数（审批非阻塞 M2a）
 *
 * 设计真值：docs/working/3a9cc256c6d7_审批非阻塞方案设计.md
 * - §5.1 三层结构（会话 → 管道 → 条目）与标题解析链
 * - §5.2 排序（组：待决数降序→最近活动降序；条目：pending 优先→权限先行
 *   （category 权，权限审批恒排同组待决项之前）→blocking 恒最前
 *   →deadline 升序→created_at 升序）
 * - §5.3 汇总计数与「只看待决策」拍平（来源小字口径见 flattenPendingGroups）
 * - §5.8.3 category 徽标（decision/permission/generic）与 blocking 排序特权
 * - §5.9 默认全展开（本模块不管折叠——折叠状态归渲染层，派生层无状态）
 * - §5.7 数据来源：inbox 端点归一化（只走 inbox，不读 pipeline_state）
 *
 * 本模块零 React / Store / fetch 依赖：标题解析经 GroupTitleResolver 注入
 * （宿主传缓存感知实现，测试传桩），保证纯函数可单测。
 */

/** 审批分类（与后端 ticket.category 对齐：human/service.py _make_ticket） */
export type ApprovalCategory = 'decision' | 'permission' | 'generic'

/** ticket 状态封闭枚举（设计 §四 状态机，不含 timeout→approved） */
export type ApprovalItemStatus =
  | 'pending'
  | 'approved'
  | 'denied'
  | 'replied'
  | 'expired'
  | 'withdrawn'
  | 'cancelled'

/** 结构化选项（提交契约：只提交 id，label 仅展示，semantics 驱动 review 标准按钮） */
export interface ApprovalOption {
  id: string
  label: string
  semantics?: string
}

/**
 * 分组派生输入条目（WS approval.created 与 inbox ticket 归一化后的统一形状）。
 * 除 requestId 外全部可选——字段缺失按 pending/generic/无坐标降级，不崩。
 */
export interface ApprovalItemInput {
  /** 请求 ID（=ticket_id，去重 / 提交回执） */
  requestId: string
  /** 条目标题 */
  title?: string
  /** 原始载荷（详情区 widget props 合并用） */
  payload?: Record<string, unknown>
  /** 命中的声明 ID */
  declarationId?: string
  mode?: 'review' | 'choice' | 'conversation'
  options?: ApprovalOption[]
  category?: ApprovalCategory
  /** 正在阻塞工具调用（权限审批）——§5.8.3 恒排同组待决最前 */
  blocking?: boolean
  status?: ApprovalItemStatus
  createdAt?: string
  deadlineAt?: string
  sessionId?: string
  threadId?: string
  pipelineId?: string
  agentName?: string
  agentLevel?: string
  /** 触发事件名（WS 通道条目携带；inbox 条目缺省） */
  eventName?: string
}

/** 标题解析器（宿主注入缓存感知实现；测试注入桩） */
export interface GroupTitleResolver {
  /** 会话标题：会话缓存解析（interactionOrigin 链） */
  sessionTitle: (item: ApprovalItemInput) => string
  /** 管道显示名：管道标题（state.title）→ 管道元数据 agent 名 */
  pipelineLabel: (item: ApprovalItemInput) => string
}

/** 兜底分组标题（§四：不属于任何会话的管道 → 「独立任务」） */
export const ORPHAN_SESSION_TITLE = '独立任务'

/** 兜底会话/无名管道的内部键（不出现在 UI） */
const ORPHAN_SESSION_KEY = '__orphan__'
const NO_PIPELINE_KEY = '__none__'

/** 管道子组（L2） */
export interface ApprovalPipelineGroup {
  pipelineId: string
  /** 组头显示名：管道标题（用户裁定 2026-11-22 主标识）→ agent 名 → 截短 id */
  label: string
  items: ApprovalItemInput[]
}

/** 会话组（L1） */
export interface ApprovalSessionGroup {
  /** 会话键（sessionId || threadId；兜底组 = 内部键） */
  key: string
  title: string
  /** 兜底组（不属于任何会话） */
  orphan: boolean
  /** 组内待决数（徽标） */
  pendingCount: number
  /** 组内最近活动（ms，排序用；全缺 0） */
  lastActivityMs: number
  pipelines: ApprovalPipelineGroup[]
}

/** ID 截短（辅助信息用；不作为主标题——设计 §1.2 不暴露裸 hex） */
function shortId(id: string): string {
  return id.slice(0, 8)
}

/** 会话键截短回退（带省略号，表明是截断非全名） */
function truncateKey(key: string): string {
  return key.length > 8 ? `${shortId(key)}…` : key
}

function statusRank(status?: ApprovalItemStatus): number {
  return !status || status === 'pending' ? 0 : 1
}

function blockingRank(blocking?: boolean): number {
  return blocking ? 0 : 1
}

/** category 排序权（§5.8.3 权限恒排同组待决项之前）：permission=0 / 其余=1。
 *  blocking 打平（数据源修复前两类恒 true 的生产形态）时由 category 保区分度 */
function categoryRank(category?: ApprovalCategory): number {
  return category === 'permission' ? 0 : 1
}

/** deadline 比较值：缺失/非法 → Infinity（无 deadline 排后，§5.2） */
function deadlineTs(v?: string): number {
  if (!v) return Infinity
  const t = Date.parse(v)
  return Number.isFinite(t) ? t : Infinity
}

/** createdAt 比较值：缺失/非法 → 0（最早，排后） */
function createdAtTs(v?: string): number {
  if (!v) return 0
  const t = Date.parse(v)
  return Number.isFinite(t) ? t : 0
}

/** 条目排序（§5.2 + §5.8.3）：pending 优先 → 权限先行（category 权，权限审批
 *  恒排同组待决项之前——blocking 在数据源修复前的生产形态两类恒 true 打平，
 *  由 category 保区分度）→ blocking 恒最前 → deadline 升序 → created 升序；
 *  纯比较器，可复用（键盘导航展示序同源） */
export function compareItems(a: ApprovalItemInput, b: ApprovalItemInput): number {
  const r1 = statusRank(a.status) - statusRank(b.status)
  if (r1 !== 0) return r1
  const r2 = categoryRank(a.category) - categoryRank(b.category)
  if (r2 !== 0) return r2
  const r3 = blockingRank(a.blocking) - blockingRank(b.blocking)
  if (r3 !== 0) return r3
  const r4 = deadlineTs(a.deadlineAt) - deadlineTs(b.deadlineAt)
  if (r4 !== 0) return r4
  const r5 = createdAtTs(a.createdAt) - createdAtTs(b.createdAt)
  if (r5 !== 0) return r5
  return a.requestId < b.requestId ? -1 : a.requestId > b.requestId ? 1 : 0
}

const DEFAULT_RESOLVER: GroupTitleResolver = { sessionTitle: () => '', pipelineLabel: () => '' }

/**
 * 三层分组派生（§5.1）：条目 → 会话组 → 管道子组 → 条目。
 * 无 sessionId/threadId 的条目归「独立任务」兜底组（§四 边界）。
 * 组排序：待决数降序 → 最近活动降序 → 键名升序（确定性 tiebreak，§5.2）。
 */
export function groupApprovalTickets(
  items: ApprovalItemInput[],
  resolver: GroupTitleResolver = DEFAULT_RESOLVER,
): ApprovalSessionGroup[] {
  interface SessionAcc {
    key: string
    orphan: boolean
    pipelines: Map<string, ApprovalItemInput[]>
  }
  const sessions = new Map<string, SessionAcc>()
  for (const item of items) {
    const sessionKey = item.sessionId || item.threadId || ''
    const sk = sessionKey || ORPHAN_SESSION_KEY
    let acc = sessions.get(sk)
    if (!acc) {
      acc = { key: sk, orphan: !sessionKey, pipelines: new Map() }
      sessions.set(sk, acc)
    }
    const pk = item.pipelineId || NO_PIPELINE_KEY
    const bucket = acc.pipelines.get(pk)
    if (bucket) bucket.push(item)
    else acc.pipelines.set(pk, [item])
  }

  const groups: ApprovalSessionGroup[] = []
  for (const acc of sessions.values()) {
    const all = [...acc.pipelines.values()].flat()
    const pendingCount = all.filter((i) => statusRank(i.status) === 0).length
    const lastActivityMs = all.reduce((max, i) => Math.max(max, createdAtTs(i.createdAt)), 0)
    const title = acc.orphan
      ? ORPHAN_SESSION_TITLE
      : resolver.sessionTitle(all[0]) || truncateKey(acc.key)
    const pipelines: ApprovalPipelineGroup[] = [...acc.pipelines.entries()].map(
      ([pk, list]) => ({
        pipelineId: pk === NO_PIPELINE_KEY ? '' : pk,
        // L2 组头取名（用户裁定 2026-11-22：管道标题=用户可读主标识，agent 名
        // 次之，12 位 hex 永不主位）：resolver（state.title → 管道元数据 agent 名）
        // → agentName 快照 → 截短 id（SF-1：快照字段已退役，解析链单一真值）
        label:
          resolver.pipelineLabel(list[0]) ||
          list.find((i) => i.agentName)?.agentName ||
          (pk === NO_PIPELINE_KEY ? '' : shortId(pk)) ||
          '未指名管道',
        items: [...list].sort(compareItems),
      }),
    )
    groups.push({ key: acc.key, title, orphan: acc.orphan, pendingCount, lastActivityMs, pipelines })
  }
  return groups.sort((a, b) => {
    if (a.pendingCount !== b.pendingCount) return b.pendingCount - a.pendingCount
    if (a.lastActivityMs !== b.lastActivityMs) return b.lastActivityMs - a.lastActivityMs
    return a.key < b.key ? -1 : a.key > b.key ? 1 : 0
  })
}

/** 分类徽标（§5.8.3）：decision=决策/info，permission=权限/warning，其余=交互/neutral */
export function categoryBadge(category?: string): {
  label: string
  tone: 'info' | 'warning' | 'neutral'
} {
  if (category === 'decision') return { label: '决策', tone: 'info' }
  if (category === 'permission') return { label: '权限', tone: 'warning' }
  return { label: '交互', tone: 'neutral' }
}

/** 汇总计数（§5.3/§5.8.3）：分栏只计待决条目 */
export interface ApprovalCategoryCounts {
  pendingTotal: number
  decision: number
  permission: number
  generic: number
}

export function countByCategory(items: ApprovalItemInput[]): ApprovalCategoryCounts {
  let pendingTotal = 0
  let decision = 0
  let permission = 0
  let generic = 0
  for (const item of items) {
    if (statusRank(item.status) !== 0) continue
    pendingTotal += 1
    const c = item.category ?? 'generic'
    if (c === 'decision') decision += 1
    else if (c === 'permission') permission += 1
    else generic += 1
  }
  return { pendingTotal, decision, permission, generic }
}

/** 来源段组装（SF-3 单一真值）：管道在前主位、会话带「会话：」前缀在后、空段滤除。
 *  flattenPendingGroups（拍平来源小字）与 interactionOrigin.formatApprovalSourceLine
 *  （详情顶栏来源行）同源复用——口径变更单点生效（2026-11-22 裁定曾需同改两处） */
export function formatApprovalSourceParts(pipelineLabel: string, sessionTitle: string): string[] {
  return [pipelineLabel, sessionTitle ? `会话：${sessionTitle}` : ''].filter(Boolean)
}

/** 「只看待决策」拍平条目（§5.3）：单层 pending + 来源小字
 *  （管道标题在前主位 · 会话归属带「会话：」前缀在后，用户裁定 2026-11-22） */
export interface FlatPendingEntry {
  item: ApprovalItemInput
  sourceLabel: string
}

export function flattenPendingGroups(
  items: ApprovalItemInput[],
  resolver: GroupTitleResolver,
): FlatPendingEntry[] {
  return items
    .filter((i) => statusRank(i.status) === 0)
    .sort(compareItems)
    .map((i) => {
      // 来源小字（用户裁定 2026-11-22）：管道标题在前主位，会话标题后置
      // 带「会话：」前缀作归属说明——不是 agent 名主位，也不是管道塞末尾
      const sessionTitle = resolver.sessionTitle(i)
      const parts = formatApprovalSourceParts(resolver.pipelineLabel(i), sessionTitle)
      return { item: i, sourceLabel: parts.join(' · ') }
    })
}

/** 已决状态 → 展示词（与 human/server.py _DECISION_WORDS 同口径） */
const STATUS_LABELS: Record<string, string> = {
  approved: '已批准',
  denied: '已拒绝',
  replied: '已回复',
  expired: '已过期',
  withdrawn: '已撤回',
  cancelled: '已取消',
}

export function statusLabel(status?: ApprovalItemStatus): string {
  if (!status || status === 'pending') return ''
  return STATUS_LABELS[status] ?? status
}

/** ticket.options 归一化：[{id,label}] 直取；字符串数组按索引回退（旧形状防御） */
function normalizeTicketOptions(raw: unknown): ApprovalOption[] {
  if (!Array.isArray(raw)) return []
  return raw.map((o, i) => {
    if (typeof o === 'string') return { id: String(i), label: o }
    if (o && typeof o === 'object') {
      const obj = o as Record<string, unknown>
      const id = typeof obj.id === 'string' && obj.id ? obj.id : String(i)
      return { id, label: typeof obj.label === 'string' ? obj.label : String(obj.label ?? '') }
    }
    return { id: String(i), label: '' }
  })
}

function str(v: unknown): string | undefined {
  return typeof v === 'string' && v ? v : undefined
}

/**
 * inbox ticket → 分组条目（§5.7 数据归一化单点）。
 * payload 保留 ticket 本体（详情区 props 合并）；补 request_id 镜像键
 * （interactionOrigin 的 rawPayloadToOriginInput 按 snake 键读取来源段）。
 * mode 推断：有 options 即 choice（操作按钮集合由 options 决定，§5.8.3 不写死）。
 */
export function inboxTicketToItem(
  ticket: Record<string, unknown>,
  declarationId: string,
): ApprovalItemInput | null {
  const ticketId = str(ticket.ticket_id)
  if (!ticketId) return null
  const options = normalizeTicketOptions(ticket.options)
  const rawCategory = str(ticket.category)
  const category: ApprovalCategory =
    rawCategory === 'decision' || rawCategory === 'permission' ? rawCategory : 'generic'
  const rawStatus = str(ticket.status)
  const status: ApprovalItemStatus =
    rawStatus && rawStatus !== 'pending' ? (rawStatus as ApprovalItemStatus) : 'pending'
  return {
    requestId: ticketId,
    title: str(ticket.title) || '审批请求',
    payload: { ...ticket, request_id: str(ticket.request_id) ?? ticketId },
    declarationId,
    mode: options.length > 0 ? 'choice' : 'review',
    options,
    category,
    blocking: ticket.blocking === true,
    status,
    createdAt: str(ticket.created_at),
    deadlineAt: str(ticket.deadline_at),
    sessionId: str(ticket.session_id),
    threadId: str(ticket.thread_id),
    pipelineId: str(ticket.pipeline_id),
    agentName: str(ticket.agent_name),
    agentLevel: str(ticket.agent_level),
  }
}

/**
 * inbox 端点响应 → 条目数组：按 pipelines 分组展平全部 ticket。
 * 异常形状（缺 pipelines / 非数组 tickets / 非字典 ticket）逐级降级为跳过，
 * 端点降级契约（读面不崩）在前端镜像为空数组。
 */
export function inboxResponseToItems(resp: unknown, declarationId: string): ApprovalItemInput[] {
  const pipelines = (resp as { pipelines?: unknown } | null | undefined)?.pipelines
  if (!Array.isArray(pipelines)) return []
  const out: ApprovalItemInput[] = []
  for (const p of pipelines) {
    const tickets = (p as { tickets?: unknown } | null)?.tickets
    if (!Array.isArray(tickets)) continue
    for (const t of tickets) {
      if (!t || typeof t !== 'object') continue
      const item = inboxTicketToItem(t as Record<string, unknown>, declarationId)
      if (item) out.push(item)
    }
  }
  return out
}

/** 两源合并（§5.7：WS 实时 + inbox 存量对账）。语义两级：
 *  ① 已决条目=移除信号（NF-1，§5.8.4「已决两处同时移除」）——incoming 中
 *  status 非 pending 的条目：prev 命中同 id 即剪除（远端裁决回写→已决不计数
 *  不灰化），且后续同 id 不再字段合并/入队（本端裁决后对账重拉不复活）；
 *  ② pending 条目 = 先入队者字段优先的字段级合并：同 requestId 时保留先入队
 *  条目的已有值，undefined 字段由后到版本补齐（真实时序：WS 简版先入队 →
 *  inbox 对账补齐 category/blocking 等完整字段，徽标/计数/排序不再被 WS 缺
 *  字段版本永久锁死）；新条目追加在后。 */
export function mergeApprovalItems(
  prev: ApprovalItemInput[],
  incoming: ApprovalItemInput[],
): ApprovalItemInput[] {
  const decidedIds = new Set<string>()
  for (const item of incoming) {
    if (item.status && item.status !== 'pending') decidedIds.add(item.requestId)
  }
  const merged = decidedIds.size > 0 ? prev.filter((p) => !decidedIds.has(p.requestId)) : [...prev]
  const indexById = new Map<string, number>()
  merged.forEach((item, idx) => indexById.set(item.requestId, idx))
  const seenIds = new Set(indexById.keys())
  for (const item of incoming) {
    if (decidedIds.has(item.requestId)) continue
    const idx = indexById.get(item.requestId)
    if (idx === undefined) {
      if (seenIds.has(item.requestId)) continue
      seenIds.add(item.requestId)
      indexById.set(item.requestId, merged.length)
      merged.push(item)
      continue
    }
    // 字段级合并：先入队者的已定义字段不覆盖，undefined 字段由 incoming 补齐
    // （ApprovalItemInput 无索引签名，字段扫描需经 unknown 取 Record 视图）
    const existing = merged[idx] as unknown as Record<string, unknown>
    const incomingRec = item as unknown as Record<string, unknown>
    const filled: Record<string, unknown> = { ...existing }
    for (const key of Object.keys(incomingRec)) {
      const v = incomingRec[key]
      if (v !== undefined && existing[key] === undefined) filled[key] = v
    }
    merged[idx] = filled as unknown as ApprovalItemInput
  }
  return merged
}
