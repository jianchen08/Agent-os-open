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

import { useCallback, useEffect, useMemo, useState } from 'react'
import { FullscreenOverlay } from '@/components/layout/FullscreenOverlay'
import { usePipelineStatesQuery } from '@/hooks/queries/usePipelineRunsQuery'
import { globalWS } from '@/services/websocket/GlobalWebSocket'
import { useSessionStore } from '@/stores/sessionStore'
import { useUIStore } from '@/stores/uiStore'
import { type ApprovalItemInput, type GroupTitleResolver } from '@/utils/approvalGroups'
import {
  formatApprovalSourceLine,
  rawPayloadToOriginInput,
  resolvePipelineDisplayName,
  resolvePipelineTitle,
  resolveSessionTitle,
} from '@/utils/interactionOrigin'
import { ApprovalGroupList } from './ApprovalGroupList'
import { DeclaredWidgetLayer } from './DeclaredWidgetLayer'
import { useApprovalQueue } from './useApprovalQueue'
import type { WidgetDeclaration } from '@/services/schema/ContributionRegistry'

/** 注入声明宿主接口 */
export interface SchemaFullscreenHostProps {
  /** 注入声明（缺省读 contributionRegistry.getAllWidgets()，即生产消费链路） */
  declarations?: WidgetDeclaration[]
  /** 目标空间（缺省 fullscreen） */
  space?: string
}

/** 底部操作栏（按 mode 提供交互，提交走既有真实通道；SF-5 从宿主抽出） */
function ApprovalActionBar({
  current,
  isSubmitting,
  onSubmit,
}: {
  current: ApprovalItemInput
  isSubmitting: boolean
  onSubmit: (result: string, extra?: Record<string, unknown>) => void
}) {
  const [draft, setDraft] = useState('')
  return (
    <div className="flex flex-col gap-2 border-t px-4 py-3">
      {current.mode === 'choice' && (
        <div className="flex flex-wrap gap-2">
          {(current.options ?? []).map((opt) => (
            <button
              key={opt.id}
              type="button"
              onClick={() => onSubmit(opt.id)}
              disabled={isSubmitting}
              className="bg-primary/10 text-primary hover:bg-primary/20 rounded-md px-4 py-2 text-sm disabled:opacity-50"
            >
              {opt.label}
            </button>
          ))}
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
              onSubmit(draft, { feedback: draft })
              setDraft('')
            }}
            disabled={isSubmitting || !draft.trim()}
            className="bg-primary text-primary-foreground hover:bg-primary/90 self-end rounded-md px-4 py-2 text-sm disabled:opacity-50"
          >
            提交
          </button>
        </div>
      )}

      {current.mode === 'review' && (
        <div className="flex justify-end gap-2">
          {(() => {
            // review 的批准/拒绝落为两个声明 semantics 的标准选项（ADR 2026-10-01）：
            // 按语义查卡面选项提交 id，不再自造 approved/rejected 固定词；
            // 卡面未声明对应语义 → 按钮禁用（fail-closed，契约违约可见）
            const denyOption = (current.options ?? []).find((o) => o.semantics === 'deny')
            const approveOption = (current.options ?? []).find(
              (o) => o.semantics === 'approve_once',
            )
            const missingHint = '该审批未提供此操作选项，已禁用'
            return (
              <>
                <button
                  type="button"
                  onClick={() => denyOption && onSubmit(denyOption.id)}
                  disabled={isSubmitting || !denyOption}
                  title={!denyOption ? missingHint : undefined}
                  className="bg-destructive/10 text-destructive hover:bg-destructive/20 rounded-md px-4 py-2 text-sm disabled:opacity-50"
                >
                  拒绝
                </button>
                <button
                  type="button"
                  onClick={() => approveOption && onSubmit(approveOption.id)}
                  disabled={isSubmitting || !approveOption}
                  title={!approveOption ? missingHint : undefined}
                  className="bg-primary text-primary-foreground hover:bg-primary/90 rounded-md px-4 py-2 text-sm disabled:opacity-50"
                >
                  {isSubmitting ? '提交中...' : '批准'}
                </button>
              </>
            )
          })()}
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
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [submittingId, setSubmittingId] = useState<string | null>(null)
  // 审批列表主动入口（可见性修复）：GlobalInteractionOverlay 控制栏「审批列表」按钮写入。
  // true 时即使队列空也渲染浮层空态（用户可主动打开列表等待/查看新审批），
  // 且卡片正常态让位为徽标（GlobalInteractionOverlay 互斥），z-[100] 列表不再被
  // z-[10000] 卡片盖住。
  const approvalListOpen = useUIStore((s) => s.approvalListOpen)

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

  const current = queue.find((i) => i.requestId === selectedId) ?? null

  // 审批面挂载 pipelineStates 查询（P4，审查实拍证据：缓存实际可达但此前无消费方
  // → resolver 读到空缓存 → 组头冻结在回退链；refetchInterval=false 免轮询）
  const { data: pipelineStates } = usePipelineStatesQuery(false)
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
    async (result: string, extra?: Record<string, unknown>) => {
      if (!current || (submittingId && submittingId !== current.requestId)) return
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
        // review 的 decision（approved/rejected）放 selected_option，附 reason。
        globalWS.sendInteractionResponse(threadId, current.requestId, {
          response_type: 'answered',
          selected_option: result,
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

  // 空态：队列空且入口未开不渲染（批量处理体验——批完即隐，v3 同款）；
  // 入口态（approvalListOpen）下渲染空态分组列表——用户主动打开的列表不因暂无待决消失
  if (!current && !approvalListOpen) return null

  const handleExit = () => {
    useUIStore.getState().setApprovalListOpen(false)
    if (current) removeItem(current.requestId)
  }
  const isSubmitting = submittingId === current?.requestId

  return (
    <FullscreenOverlay isActive title={current?.title ?? '审批列表'} onExit={handleExit}>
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
          />
        )}
      </div>
    </FullscreenOverlay>
  )
}
