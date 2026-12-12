/**
 * GlobalInteractionOverlay - 全局交互浮层组件
 *
 * 显示所有待处理的人类交互请求，支持：
 * - 多卡片堆叠展示
 * - 长内容滚动
 * - 最小化为右下角徽标（含审批等待倒计时）
 * - 全局可见（不依赖当前所在页面）
 * - 卡片停靠屏幕底部居中（ADR 2026-09-29）：遮罩仅视觉半透明、不拦截指针；
 *   展开卡允许覆盖输入区——卡片用户可控（决策即消 / 收起成徽标 / 关闭 / ESC），
 *   遮挡属瞬态自致状态，不为此迁移卡片位置。右下角悬浮锚定 composer 上缘的
 *   BUG-43 方案经用户裁定回退（被否方案，见 docs/decisions/ 该 ADR）。
 */

import { useCallback, useEffect, useState } from 'react'
import { createPortal } from 'react-dom'
import { X, Minimize2, ChevronLeft, ChevronRight, Inbox } from '@/assets/icons'
import { toast } from '@/components/ui/sonner'
import { useInteractionHandler } from '@/hooks/useInteractionHandler'
import { useInteractionStore } from '@/stores/interactionStore'
import { useSessionStore } from '@/stores/sessionStore'
import { useUIStore } from '@/stores/uiStore'
import { approvalDeadlineMs, formatRemaining } from '@/utils/approvalCountdown'
import { openArtifact } from '@/utils/artifactOpener'
import { resolveInteractionOriginLabel } from '@/utils/interactionOrigin'
import { logger } from '@/utils/logger'
import { InteractionCard } from './InteractionCard'
import type { PendingInteraction } from '@/stores/interactionStore'

/** 收起徽标文案：审批等待取最近到期的剩余时间，无时限交互保持计数文案 */
function useMinimizedBadgeText(items: PendingInteraction[]): string {
  // 与卡内倒计时同门禁：仅有时限等待（timeoutSeconds>0）的交互参与倒计时
  const deadlines = items
    .filter((item) => (item.timeoutSeconds ?? 0) > 0)
    .map((item) => approvalDeadlineMs(item))
    .filter((d): d is number => d != null)
  const minDeadline = deadlines.length > 0 ? Math.min(...deadlines) : null

  const [now, setNow] = useState(() => Date.now())

  useEffect(() => {
    if (minDeadline == null) return
    setNow(Date.now())
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [minDeadline])

  if (minDeadline == null) return `${items.length} 个待处理交互`
  const remaining = Math.max(0, Math.ceil((minDeadline - now) / 1000))
  return `${items.length} 项待决策 ${formatRemaining(remaining)}`
}

export function GlobalInteractionOverlay() {
  const pendingInteractions = useInteractionStore((s) => s.pendingInteractions)
  const isMinimized = useInteractionStore((s) => s.isMinimized)
  const toggleMinimized = useInteractionStore((s) => s.toggleMinimized)
  // FP-INTERACT AC-5：用户关闭未决卡 = 折叠（留列表可重看），非物理移除
  const hideInteraction = useInteractionStore((s) => s.hideInteraction)
  const reopenInteraction = useInteractionStore((s) => s.reopenInteraction)
  const activeSessionId = useSessionStore((s) => s.activeSessionId)
  // 审批分组列表入口（可见性修复）：控制栏按钮打开全屏分组列表；打开期间卡片
  // 正常态让位为收起徽标——全屏列表 z-[100] 低于卡片 z-[10000]，不让位则列表
  // 永远被卡片盖住（用户只见单卡不见分组列表的直接原因之一）
  const approvalListOpen = useUIStore((s) => s.approvalListOpen)
  const setApprovalListOpen = useUIStore((s) => s.setApprovalListOpen)

  const { respondChoice, respondConversation, navigateToTab } = useInteractionHandler(
    activeSessionId ?? undefined,
  )

  const [submittingId, setSubmittingId] = useState<string | null>(null)
  const [currentIndex, setCurrentIndex] = useState(0)

  // 过滤出 pending 状态的交互
  const pendingItems = pendingInteractions.filter((i) => i.status === 'pending')
  // AC-5 未决策可重看：被折叠（dismissed）的未决条目仍在列表，徽标提供重看入口
  const hiddenItems = pendingInteractions.filter((i) => i.status === 'dismissed')
  const undecidedItems = [...pendingItems, ...hiddenItems]

  const currentInteraction = pendingItems[currentIndex] || null

  const badgeText = useMinimizedBadgeText(undecidedItems)

  // 自动重置索引（当交互数量变化时）
  useEffect(() => {
    if (currentIndex >= pendingItems.length) {
      setCurrentIndex(Math.max(0, pendingItems.length - 1))
    }
  }, [pendingItems.length, currentIndex])

  const handleRespondChoice = useCallback(
    async (optionId: string) => {
      if (!currentInteraction) return
      if (submittingId && submittingId !== currentInteraction.requestId) return
      setSubmittingId(currentInteraction.requestId)
      try {
        // 契约（ADR 2026-10-01）：前端只提交选项 id——label 词形在 human 归一点
        // 虽可收敛，但 label 重复时选错项的风险在提交端即应消除（与 InteractionCard 同契约）
        await respondChoice(currentInteraction.requestId, optionId)
      } catch (error) {
        logger.module('InteractionOverlay').error('交互选项响应发送失败', { error })
        toast.error('交互响应发送失败，请重试')
      } finally {
        setSubmittingId(null)
      }
    },
    [currentInteraction, respondChoice, submittingId],
  )

  const handleRespondText = useCallback(
    async (text: string) => {
      if (!currentInteraction) return
      if (submittingId && submittingId !== currentInteraction.requestId) return
      setSubmittingId(currentInteraction.requestId)
      try {
        await respondConversation(currentInteraction.requestId, text)
      } catch (error) {
        logger.module('InteractionOverlay').error('交互文字响应发送失败', { error })
        toast.error('交互响应发送失败，请重试')
      } finally {
        setSubmittingId(null)
      }
    },
    [currentInteraction, respondConversation, submittingId],
  )

  const handleNavigateToTab = useCallback(async () => {
    if (!currentInteraction) return
    if (submittingId && submittingId !== currentInteraction.requestId) return
    setSubmittingId(currentInteraction.requestId)
    try {
      await navigateToTab(
        currentInteraction.requestId,
        currentInteraction.pipelineId || currentInteraction.threadId,
        currentInteraction.title,
        currentInteraction.agentLevel,
      )
    } catch (error) {
      logger.module('InteractionOverlay').error('交互跳转响应发送失败', { error })
      toast.error('交互响应发送失败，请重试')
    } finally {
      setSubmittingId(null)
    }
  }, [currentInteraction, navigateToTab, submittingId])

  const handleDismiss = useCallback(() => {
    if (!currentInteraction) return
    // AC-5 未决策可重看：关闭未决卡仅折叠（dismissed 留列表），回复后由
    // 清理链物理移除——未回复条目不因关闭丢失
    hideInteraction(currentInteraction.requestId)
  }, [currentInteraction, hideInteraction])

  const handlePrev = useCallback(() => {
    setCurrentIndex((prev) => (prev > 0 ? prev - 1 : prev))
  }, [])

  const handleNext = useCallback(() => {
    setCurrentIndex((prev) => (prev < pendingItems.length - 1 ? prev + 1 : prev))
  }, [pendingItems.length])

  // ESC 关闭当前交互
  useEffect(() => {
    if (!currentInteraction) return

    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        hideInteraction(currentInteraction.requestId)
      }
    }
    document.addEventListener('keydown', handleKeyDown)
    return () => document.removeEventListener('keydown', handleKeyDown)
  }, [currentInteraction, hideInteraction])

  // 收起徽标：最小化态，或审批分组列表打开期间（卡片让位，z 序互斥）；
  // AC-5：全部未决卡都被折叠时以徽标承载重看入口（点击恢复折叠条目）
  const showBadge = isMinimized
    ? undecidedItems.length > 0
    : approvalListOpen
      ? pendingItems.length > 0
      : hiddenItems.length > 0 && pendingItems.length === 0
  if (showBadge) {
    if (undecidedItems.length === 0) return null

    return createPortal(
      <button
        type="button"
        className="bg-primary text-primary-foreground hover:bg-primary/90 fixed right-4 bottom-4 z-[10000] flex cursor-pointer items-center gap-2 rounded-full px-4 py-2 shadow-lg transition-colors"
        onClick={() => {
          // 徽标点击退出当前让位形态：列表入口态复位 / 最小化恢复卡片；
          // AC-5：重开全部折叠的未决条目（材料原样，重看不丢）
          if (approvalListOpen) setApprovalListOpen(false)
          if (isMinimized) toggleMinimized()
          for (const item of hiddenItems) reopenInteraction(item.requestId)
        }}
      >
        <span className="text-sm font-medium">{badgeText}</span>
      </button>,
      document.body,
    )
  }

  // 正常状态：显示交互卡片（底部停靠居中，ADR 2026-09-29）
  if (!currentInteraction) return null

  return createPortal(
    <div className="pointer-events-none fixed inset-x-0 bottom-0 z-[10000] flex justify-center">
      {/* 底部遮罩（BUG-14 遮挡收敛）：仅视觉半透明、不拦截指针——待审批不阻塞
          用户其他操作（侧栏/停止按钮等保持可点击），仅阻塞该工具执行本身 */}
      <div className="pointer-events-none absolute inset-0 bg-[var(--overlay-bg)]" />

      {/* 交互卡片容器（底部停靠；BUG-40 长选项卡在视口内自适应加宽，
          w-full + mx-4 保证宽度至多 视口-32px，max-w-4xl 封顶） */}
      <div
        data-testid="interaction-overlay-panel"
        className="pointer-events-auto relative z-10 mx-4 mt-2 mb-4 w-full max-w-4xl"
      >
        {/* 控制栏 */}
        <div className="mb-2 flex items-center justify-between">
          {/* 导航按钮 */}
          <div className="flex items-center gap-2">
            <button
              onClick={handlePrev}
              disabled={currentIndex === 0}
              className="bg-background/80 border-border/50 hover:bg-background flex h-8 w-8 items-center justify-center rounded-full border shadow-sm backdrop-blur-sm transition-colors disabled:cursor-not-allowed disabled:opacity-30"
              title="上一个"
            >
              <ChevronLeft className="h-icon-md w-icon-md" />
            </button>
            <span className="text-muted-foreground min-w-[60px] text-center text-sm">
              {currentIndex + 1} / {pendingItems.length}
            </span>
            <button
              onClick={handleNext}
              disabled={currentIndex === pendingItems.length - 1}
              className="bg-background/80 border-border/50 hover:bg-background flex h-8 w-8 items-center justify-center rounded-full border shadow-sm backdrop-blur-sm transition-colors disabled:cursor-not-allowed disabled:opacity-30"
              title="下一个"
            >
              <ChevronRight className="h-icon-md w-icon-md" />
            </button>
          </div>

          {/* 操作按钮 */}
          <div className="flex items-center gap-2">
            {/* AC-5 未决策可重看：仍有待处理卡时折叠条目的重看入口——
                徽标只在全部折叠后出现，多卡场景靠此按钮一键重开 */}
            {hiddenItems.length > 0 && (
              <button
                onClick={() => {
                  for (const item of hiddenItems) reopenInteraction(item.requestId)
                }}
                className="bg-background/80 border-border/50 hover:bg-background flex h-8 items-center justify-center rounded-full border px-3 text-xs shadow-sm backdrop-blur-sm transition-colors"
                title="重看折叠的交互"
              >
                折叠 {hiddenItems.length}
              </button>
            )}
            <button
              onClick={() => setApprovalListOpen(true)}
              className="bg-background/80 border-border/50 hover:bg-background flex h-8 w-8 items-center justify-center rounded-full border shadow-sm backdrop-blur-sm transition-colors"
              title="审批列表"
            >
              <Inbox className="h-icon-md w-icon-md" />
            </button>
            <button
              onClick={toggleMinimized}
              className="bg-background/80 border-border/50 hover:bg-background flex h-8 w-8 items-center justify-center rounded-full border shadow-sm backdrop-blur-sm transition-colors"
              title="最小化"
            >
              <Minimize2 className="h-icon-md w-icon-md" />
            </button>
            <button
              onClick={handleDismiss}
              className="bg-background/80 border-border/50 hover:bg-background flex h-8 w-8 items-center justify-center rounded-full border shadow-sm backdrop-blur-sm transition-colors"
              title="关闭"
            >
              <X className="h-icon-md w-icon-md" />
            </button>
          </div>
        </div>

        {/* 交互卡片：底部停靠下 80vh 上限自留 20vh 头部余量，长内容卡不越窗口上缘 */}
        <div
          data-testid="interaction-overlay-card"
          className="bg-background max-h-[80vh] overflow-y-auto rounded-lg shadow-2xl"
        >
          <InteractionCard
            interaction={currentInteraction}
            onOpenArtifact={(artifact) => {
              void openArtifact(artifact)
            }}
            originLabel={resolveInteractionOriginLabel(currentInteraction)}
            onRespondChoice={handleRespondChoice}
            onRespondText={handleRespondText}
            onNavigateToTab={handleNavigateToTab}
            onDismiss={handleDismiss}
            isSubmitting={submittingId === currentInteraction.requestId}
          />
        </div>
      </div>
    </div>,
    document.body,
  )
}
