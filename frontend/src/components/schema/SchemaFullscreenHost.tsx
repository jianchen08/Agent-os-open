/**
 * SchemaFullscreenHost — ui_schema 声明驱动的全屏浮层宿主（架构 §5.3 落点）
 *
 * 让「声明 → 实现」链路长出全屏交互界面，替换硬编码审批浮层：
 * 1. 数据源编排（声明收集 / WS 实时入队 / inbox 对账 / approval_inbox_changed
 *    重拉，设计 §5.7 / §5.8.4）委托 useApprovalQueue hook（审查 SF-5：宿主
 *    回归渲染与交互编排，数据面单点收敛在 hook）
 * 2. 布局 = 左侧「会话 → 管道 → 条目」三层分组列表（ApprovalGroupList，默认全
 *    展开）+ 右侧详情区（DeclaredWidgetLayer 渲染声明 widget，payload 并入 props）
 *    + 底部操作栏（ApprovalActionBar）按 mode 提交，提交走既有真实通道：
 *    choice / conversation / review → globalWS.sendInteractionResponse
 *    （内核 ws 路由白名单只收 interaction_response，不收 type:'approval'——
 *    review 走 sendApproval 会被内核 RouteOutcome::Ignored 静默丢弃）
 *
 * 来源行（用户裁定 2026-11-22）：「来源：<管道标题> · 会话：<会话标题>」——
 * 管道标题（state.title）主位，会话标题带「会话：」前缀作归属；不显示裸
 * 12 位 hex 管道 ID（设计 §1.2）；agent 名在 L2 管道组头可见。
 *
 * 扩展点语义：任何插件声明 fullscreen + on_event 的 widget，无需手写前端即可
 * 长出全屏面板。approval/plugin.json 的 approval_panel（review_document，
 * trigger: "on_event:approval.created"）即首个消费者。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { PIPELINE_STATES_FALLBACK_INTERVAL } from '@/constants/query'
import { usePipelineStatesQuery } from '@/hooks/queries/usePipelineRunsQuery'
import { navigateToPipeline, prepareConversationNavigation } from '@/services/pipelineNavigator'
import { globalWS } from '@/services/websocket/GlobalWebSocket'
import { useSessionStore } from '@/stores/sessionStore'
import { useUIStore } from '@/stores/uiStore'
import {
  withDefaultInputOption,
  type ApprovalActionOption,
} from '@/utils/approvalActionOptions'
import { type ApprovalItemInput, type GroupTitleResolver } from '@/utils/approvalGroups'
import { blockReplyIfTaskFinished } from '@/utils/finishedTaskReplyGuard'
import {
  formatApprovalSourceLine,
  rawPayloadToOriginInput,
  resolvePipelineDisplayName,
  resolvePipelineTitle,
  resolveSessionTitle,
} from '@/utils/interactionOrigin'
import { ApprovalGroupList } from './ApprovalGroupList'
import { DeclaredWidgetLayer } from './DeclaredWidgetLayer'
import { InteractionQueuePanel } from './InteractionQueuePanel'
import { useApprovalQueue } from './useApprovalQueue'
import type { WidgetDeclaration } from '@/services/schema/ContributionRegistry'

/** 注入声明宿主接口 */
export interface SchemaFullscreenHostProps {
  /** 注入声明（缺省读 contributionRegistry.getAllWidgets()，即生产消费链路） */
  declarations?: WidgetDeclaration[]
  /** 目标空间（缺省 fullscreen） */
  space?: string
}

/** 选项按钮样式：语义只影响视觉，文案一律取声明 label（AC-14） */
function optionButtonClass(option: ApprovalActionOption): string {
  if (option.type === 'input') {
    return 'border-border text-foreground hover:bg-muted rounded-md border px-4 py-2 text-sm disabled:opacity-50'
  }
  if (option.semantics === 'deny') {
    return 'bg-destructive/10 text-destructive hover:bg-destructive/20 rounded-md px-4 py-2 text-sm disabled:opacity-50'
  }
  if (option.semantics?.startsWith('approve') || option.semantics?.startsWith('grant_write')) {
    return 'bg-primary text-primary-foreground hover:bg-primary/90 rounded-md px-4 py-2 text-sm disabled:opacity-50'
  }
  return 'bg-primary/10 text-primary hover:bg-primary/20 rounded-md px-4 py-2 text-sm disabled:opacity-50'
}

/** 底部操作栏：声明选项 + 默认输入选项 + 进入对话（AC-14/AC-15） */
function ApprovalActionBar({
  current,
  isSubmitting,
  onSubmit,
  onEnterConversation,
}: {
  current: ApprovalItemInput
  isSubmitting: boolean
  /** result=null 表示提交输入选项：走自由文本应答，不作为 selected_option */
  onSubmit: (result: string | null, extra?: Record<string, unknown>) => void
  onEnterConversation: () => void
}) {
  const [draft, setDraft] = useState('')
  const [inputOpen, setInputOpen] = useState(false)
  const options = useMemo(() => withDefaultInputOption(current.options), [current.options])
  const inputOption = options.find((o) => o.type === 'input')
  const showOptions = current.mode !== 'conversation'

  // 切换到另一条票据：收起输入框并清空草稿，避免把上一条的回复带到新票据
  useEffect(() => {
    setDraft('')
    setInputOpen(false)
  }, [current.requestId])

  const submitInput = () => {
    const text = draft.trim()
    if (!text || isSubmitting) return
    onSubmit(null, { feedback: text })
    setDraft('')
    setInputOpen(false)
  }

  return (
    <div className="flex flex-col gap-2 border-t px-4 py-3">
      {showOptions && (
        <div className="flex flex-wrap items-center gap-2">
          {options.map((option) =>
            option.type === 'input' ? (
              <button
                key={option.id}
                type="button"
                onClick={() => setInputOpen(true)}
                disabled={isSubmitting}
                className={optionButtonClass(option)}
                aria-expanded={inputOpen}
              >
                {option.label}
              </button>
            ) : (
              <button
                key={option.id}
                type="button"
                onClick={() => onSubmit(option.id)}
                disabled={isSubmitting}
                className={optionButtonClass(option)}
              >
                {option.label}
              </button>
            ),
          )}
          <span className="bg-border mx-1 h-6 w-px" aria-hidden="true" />
          <button
            type="button"
            onClick={onEnterConversation}
            disabled={isSubmitting}
            className="text-muted-foreground hover:bg-muted hover:text-foreground rounded-md px-4 py-2 text-sm disabled:opacity-50"
          >
            进入对话
          </button>
        </div>
      )}

      {showOptions && inputOpen && inputOption && (
        <div className="flex flex-col gap-2">
          <textarea
            aria-label="输入内容"
            className="border-border text-foreground bg-background h-24 w-full rounded-md border p-3 text-sm"
            placeholder={inputOption.placeholder}
            rows={inputOption.rows}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            disabled={isSubmitting}
            autoFocus
          />
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => {
                setInputOpen(false)
                setDraft('')
              }}
              disabled={isSubmitting}
              className="text-muted-foreground hover:bg-muted hover:text-foreground rounded-md px-4 py-2 text-sm disabled:opacity-50"
            >
              取消
            </button>
            <button
              type="button"
              onClick={submitInput}
              disabled={isSubmitting || !draft.trim()}
              className="bg-primary text-primary-foreground hover:bg-primary/90 rounded-md px-4 py-2 text-sm disabled:opacity-50"
            >
              提交输入
            </button>
          </div>
        </div>
      )}

      {current.mode === 'conversation' && (
        <div className="flex gap-2">
          <textarea
            className="border-border text-foreground bg-background h-24 flex-1 rounded-md border p-3 text-sm"
            placeholder="请输入回复..."
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            disabled={isSubmitting}
          />
          <button
            type="button"
            onClick={() => {
              onSubmit(null, { feedback: draft })
              setDraft('')
            }}
            disabled={isSubmitting || !draft.trim()}
            className="bg-primary text-primary-foreground hover:bg-primary/90 self-end rounded-md px-4 py-2 text-sm disabled:opacity-50"
          >
            提交
          </button>
          <button
            type="button"
            onClick={onEnterConversation}
            disabled={isSubmitting}
            className="text-muted-foreground hover:bg-muted hover:text-foreground self-end rounded-md px-4 py-2 text-sm disabled:opacity-50"
          >
            进入对话
          </button>
        </div>
      )}
    </div>
  )
}

/** 全屏声明浮层宿主（M2a：三层分组列表 + 详情区 + 操作栏） */
export function SchemaFullscreenHost({
  declarations,
  space = 'fullscreen',
}: SchemaFullscreenHostProps) {
  // 数据源编排委托（SF-5）：声明收集 + WS 实时入队 + inbox 对账
  // + approval_inbox_changed 重拉（MF-3 前端半，见 useApprovalQueue）
  const { eventDecls, queue, setQueue } = useApprovalQueue({ declarations, space })
  const navigate = useNavigate()
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [submittingId, setSubmittingId] = useState<string | null>(null)
  // 审批列表主动入口（可见性修复）：GlobalInteractionOverlay 控制栏「审批列表」按钮写入。
  // true 时即使队列空也渲染浮层空态（用户可主动打开列表等待/查看新审批），
  // 且卡片正常态让位为徽标（GlobalInteractionOverlay 互斥），z-[100] 列表不再被
  // z-[10000] 卡片盖住。
  const approvalListOpen = useUIStore((s) => s.approvalListOpen)
  // 浮窗缩小态：用户点「缩小」后不再自动弹回（缩小 ≠ 丢弃审批，条目保留）；
  // 主动打开审批列表或切换到新条目时复位，重新呈现浮窗。
  const [minimized, setMinimized] = useState(false)
  // 已见过的待决票据 id：用于识别「新审批到达」→ 默认展开/选中（AC-15）。
  // null = 首帧尚未收到队列，首轮不当作新到达（默认展开由初始态承担）。
  const knownPendingRef = useRef<Set<string> | null>(null)

  // 选中自动校正：选中条目消失（已处理/移除）→ 回落首条待决；无选中 → 选中首条待决
  useEffect(() => {
    const firstPending = queue.find((i) => !i.status || i.status === 'pending') ?? queue[0]
    if (!firstPending) {
      if (selectedId !== null) setSelectedId(null)
      return
    }
    if (!selectedId || !queue.some((i) => i.requestId === selectedId)) {
      setSelectedId(firstPending.requestId)
    }
  }, [queue, selectedId])

  // 新审批到达（AC-15）：阻塞权限恒展开并选中（工具调用正在等答复）；
  // 决策类仅在浮窗缩小态展开并选中，浮窗已展开时不打断用户当前查看的票据。
  useEffect(() => {
    const pending = queue.filter((i) => !i.status || i.status === 'pending')
    const known = knownPendingRef.current
    knownPendingRef.current = new Set(pending.map((i) => i.requestId))
    if (known === null) return
    const fresh = pending.filter((i) => !known.has(i.requestId))
    if (fresh.length === 0) return
    const blocking = fresh.find((i) => i.blocking)
    if (blocking) {
      setMinimized(false)
      setSelectedId(blocking.requestId)
      return
    }
    if (minimized) {
      setMinimized(false)
      setSelectedId(fresh[0].requestId)
    }
  }, [queue, minimized])

  const current = queue.find((i) => i.requestId === selectedId) ?? null

  // 显式打开审批列表 / 当前条目切换 → 解除缩小态（新审批仍会自动弹出）
  useEffect(() => {
    if (approvalListOpen) setMinimized(false)
  }, [approvalListOpen])
  useEffect(() => {
    setMinimized(false)
  }, [current?.requestId])

  // 审批面挂载 pipelineStates 索引查询（P4，审查实拍证据：缓存实际可达但此前无
  // 消费方 → resolver 读到空缓存 → 组头冻结在回退链）。FE-10：本组件挂在所有
  // 受保护路由，是索引的常驻观察者兼 5min 单一低频兜底承载（防丢事件）；新鲜度
  // 由状态变更事件失效化承担，30s 轮询不回潮
  const { data: pipelineStates } = usePipelineStatesQuery(PIPELINE_STATES_FALLBACK_INTERVAL)
  // 标题解析器（缓存感知）：会话标题走 interactionOrigin 解析链；管道名 =
  // state.title（任务级标题，主标识）→ 管道元数据 agent 名，绝不回退裸 hex。
  // 依赖 [pipelineStates]：缓存数据到达即换 resolver 引用 → groups memo 重算，
  // L2 组头从回退链（agent 名）热更新为管道标题
  const resolver = useMemo<GroupTitleResolver>(() => {
    // void 引用使 pipelineStates 成为真实依赖：缓存数据到达 → resolver 引用
    // 更换 → groups memo 重算（P4：L2 组头从回退链热更新为管道标题）
    void pipelineStates
    return {
      sessionTitle: (item) => resolveSessionTitle(rawPayloadToOriginInput(item.payload)),
      pipelineLabel: (item) =>
        resolvePipelineTitle(item.pipelineId) || resolvePipelineDisplayName(item.pipelineId),
    }
  }, [pipelineStates])

  // 来源行（用户裁定 2026-11-22）：管道标题在前主位 · 会话标题带「会话：」前缀在后
  const sourceLine = current
    ? formatApprovalSourceLine(rawPayloadToOriginInput(current.payload))
    : ''

  const removeItem = useCallback(
    (requestId: string) => {
      setQueue((prev) => prev.filter((p) => p.requestId !== requestId))
    },
    [setQueue],
  )

  /** 当前命中的声明（props 合并条目 payload 后传给 widget） */
  const activeDecl = useMemo(() => {
    if (!current) return null
    const found = eventDecls.find((e) => e.declaration.id === current.declarationId)
    if (!found) return null
    return {
      ...found.declaration,
      props: { ...found.declaration.props, ...current.payload },
    }
  }, [current, eventDecls])

  const handleSubmit = useCallback(
    async (result: string | null, extra?: Record<string, unknown>) => {
      if (!current || (submittingId && submittingId !== current.requestId)) return
      // 收尾闸（FP-TASK AC-21）：目标管道的任务 completed/failed → 提交不出站、
      // 条目留在列（可关闭，或由后端超时摘除），弹引导通知
      if (blockReplyIfTaskFinished(current.pipelineId)) return
      setSubmittingId(current.requestId)
      try {
        // 路由键只取条目自身坐标（与卡片通道 respondChoice 同契约）：交互响应按
        // request_id 解析、thread_id 决定回执广播线程——条目来自其它会话/管道时
        // 用 activeSessionId 会把回执广播到错误线程（跨会话审批可点但不达）。
        const sid = useSessionStore.getState().activeSessionId
        const threadId =
          (typeof current.payload?.thread_id === 'string' ? current.payload.thread_id : '') ||
          (typeof current.payload?.run_id === 'string' ? current.payload.run_id : '') ||
          sid ||
          'approval'
        // review 与 choice 统一走 interaction_response：内核 ws 白名单
        // （kernel session router）只接受 interaction_response，type:'approval' 会被忽略。
        // 输入选项（result=null）走既有自由文本应答：feedback 携带原文，不带
        // selected_option——后端落「已回复」，阻塞权限按拒绝裁决（AC-14）。
        // feedback 是权限审批消费方（security_check 软拦截）既有的自由文本读面。
        globalWS.sendInteractionResponse(threadId, current.requestId, {
          response_type: 'answered',
          ...(result ? { selected_option: result } : {}),
          feedback: extra?.feedback,
          reason: (extra?.reason as string) ?? '',
        })
        removeItem(current.requestId)
      } finally {
        setSubmittingId(null)
      }
    },
    [current, submittingId, removeItem],
  )

  // 进入对话（AC-15）：只收起浮窗 + 走既有全局管道导航进入对应会话/主页。
  // 不得复用卡片通道 navigateToTab——它会提交 approved 作为到达信号，审批票
  // 不能因为「看一眼对话」被结算。无 pipeline 坐标时仅回聊天主页。
  const handleEnterConversation = useCallback(async () => {
    if (!current) return
    setMinimized(true)
    useUIStore.getState().setApprovalListOpen(false)

    prepareConversationNavigation(navigate)

    const pipelineId = current.pipelineId
    if (!pipelineId) return
    let agentLevel: 1 | 2 | 3 = 2
    const level = (current.agentLevel ?? '').toUpperCase()
    if (level === 'L1' || level === '1') agentLevel = 1
    else if (level === 'L3' || level === '3') agentLevel = 3
    await navigateToPipeline(pipelineId, {
      agentName: current.title || current.agentName || '对话',
      agentLevel,
    })
  }, [current, navigate])

  // 空态：队列空且入口未开不渲染（批量处理体验——批完即隐，v3 同款）；
  // 入口态（approvalListOpen）下渲染空态分组列表——用户主动打开的列表不因暂无待决消失
  // 缩小态：用户主动收起后不自动弹回（条目保留，可经审批列表入口再展开）
  if (minimized && !approvalListOpen) return null
  if (!current && !approvalListOpen) return null

  const handleMinimize = () => {
    // 缩小只关浮窗：待决策条目保留在队列，可经审批列表入口再展开；
    // 不在这里摘除 current（缩小 ≠ 丢弃审批）。
    setMinimized(true)
    useUIStore.getState().setApprovalListOpen(false)
  }
  const isSubmitting = submittingId === current?.requestId

  return (
    <InteractionQueuePanel title={current?.title ?? '审批列表'} onMinimize={handleMinimize}>
      <div className="flex h-full flex-col">
        {/* 顶栏：来源行（管道标题主位 · 会话归属）+ 模式/事件标识 */}
        <div className="flex items-center justify-between gap-3 border-b px-4 py-2">
          {sourceLine ? (
            <span
              className="text-muted-foreground max-w-[50vw] truncate text-xs"
              title={sourceLine}
            >
              来源：{sourceLine}
            </span>
          ) : (
            <span />
          )}
          <span className="text-muted-foreground shrink-0 text-xs">
            {current ? current.mode : ''}
            {current?.eventName ? ` · ${current.eventName}` : ''}
          </span>
        </div>

        {/* 主体：左侧三层分组列表（默认全展开）+ 右侧详情区 */}
        <div className="flex min-h-0 flex-1">
          <aside className="border-border/50 w-80 shrink-0 overflow-hidden border-r">
            <ApprovalGroupList
              items={queue}
              resolver={resolver}
              selectedRequestId={current?.requestId ?? null}
              onSelect={(item) => setSelectedId(item.requestId)}
            />
          </aside>
          <div className="min-h-0 min-w-0 flex-1 overflow-auto p-4">
            {activeDecl ? (
              <DeclaredWidgetLayer space={space} declarations={[activeDecl]} />
            ) : current ? (
              <div className="text-muted-foreground flex h-full items-center justify-center text-sm">
                暂无 widget 声明
                {current.eventName ? `（trigger: on_event:${current.eventName}）` : ''}
              </div>
            ) : (
              <div className="text-muted-foreground flex h-full items-center justify-center text-sm">
                暂无待处理审批——新审批到达时自动入列
              </div>
            )}
          </div>
        </div>

        {/* 通用操作栏（按 mode 提供交互，提交走既有真实通道）；入口空态无条目不渲染 */}
        {current && (
          <ApprovalActionBar
            current={current}
            isSubmitting={isSubmitting}
            onSubmit={handleSubmit}
            onEnterConversation={handleEnterConversation}
          />
        )}
      </div>
    </InteractionQueuePanel>
  )
}
