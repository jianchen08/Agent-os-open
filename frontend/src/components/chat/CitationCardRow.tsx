/**
 * 引用卡片条目——输入框 / 消息气泡 / 待发送队列三面同一张卡。
 *
 * 「引用/评审」内容的显示形态（现象4 数据模型，用户裁定：卡片内容本质就是
 * 输入框的文本，卡片只是渲染形态）：引用块单元（utils/citationBlocks 解析产物）
 * 渲染为单行卡片条目——kind 图标+徽章色档 + 来源标签 + 摘录前缀省略（CSS
 * truncate）+ 评语文本后置（muted 色系、自身截断、hover 全文）。
 *
 * 一卡三面（2026-12-09 用户裁定：引用渲染统一成输入框里的卡片条目这一种）：
 * 输入框 CitationCardRow（可 × 移除——removeCitation 按解析 id 切除文本中的
 * 对应块单元）/ 消息气泡 MessageBubbleContent（peek）/ 待发送队列行
 * PendingInputQueueBar（peek）渲染的是同一个 CitationCard。
 *
 * peek：卡片只显示摘录前缀，完整摘录+评语+来源经浮窗复看（CitationFloatBar
 * peek 形态，与选区浮条同一套浮窗）——hover 打开、移开关闭（桌面）；点击
 * toggle（移动端无 hover 同通道）。
 *
 * 与消息流 ReferenceChip 是两条通道（实时选中镜像 vs 已定格入列条目），语义不同
 * 不做物理合并，仅风格对齐；kind 判定随解析产物（citationBlocks.kindOf，
 * citationKind 同源）。
 *
 * 容器内形态：输入框实例的行挂在宿主输入框容器内部（ChatInput 输入容器 /
 * FullscreenComposer 正文输入容器）顶部，行自带底部分隔线与正文输入分隔；
 * className 透传宿主预留位（ChatInput 用 pr-10 让出右上角展开/收起悬浮钮）。
 *
 * 截断预算（登记）：评语 max-w-[40%] shrink-0，摘录 flex-1 min-w-0 吃剩余宽。
 * 显示层截短：摘录渲染截短至 CARD_EXCERPT_DISPLAY_MAX_CHARS，存储层快照
 * （store 入口 400 字截断）不变，发送=文本原文直发。
 *
 * 多条折叠策略：超高滚动（overflow-y-auto + 封高类 scrollMaxClass）。
 */

import { useRef, useState } from 'react'
import { X } from '@/assets/icons'
import { cn } from '@/lib/utils'
import { useChatInputStore } from '@/stores/chatInputStore'
import { parseCitationBlocks, type ParsedCitationBlock } from '@/utils/citationBlocks'
import { citationKindMeta } from '@/utils/citationCardVisual'
import { CitationFloatBar } from './CitationFloatBar'

/**
 * 卡片摘录显示层截短阈值（R7 Bug③，R8 收紧至前几个字符量级）：显示截短只在
 * 渲染层做，存储文本不变——发送=文本原文直发。
 */
export const CARD_EXCERPT_DISPLAY_MAX_CHARS = 16

/** 显示层截短：超阈值取前 N 字符加省略号（≤阈值原样显示） */
function displayExcerpt(excerpt: string): string {
  if (excerpt.length <= CARD_EXCERPT_DISPLAY_MAX_CHARS) return excerpt
  return `${excerpt.slice(0, CARD_EXCERPT_DISPLAY_MAX_CHARS)}…`
}

/** 单张卡片条目（单行：图标+徽章+来源+摘录+评语+可选 ×）。
 *  onRemove 缺省 = 只读卡片（消息气泡 / 待发送队列行：条目级操作在宿主自身）；
 *  peek = 悬停/点击浮出完整内容（全文只在浮窗，卡片恒为单行截短形态）。 */
export function CitationCard({
  block,
  onRemove,
  peek = false,
}: {
  block: ParsedCitationBlock
  onRemove?: () => void
  peek?: boolean
}) {
  const meta = citationKindMeta(block.kind)
  const Icon = meta.icon
  const [peekOpen, setPeekOpen] = useState(false)
  const [peekAnchor, setPeekAnchor] = useState<{ x: number; y: number } | null>(null)
  const cardRef = useRef<HTMLDivElement | null>(null)

  const openPeek = () => {
    const rect = cardRef.current?.getBoundingClientRect()
    if (rect) {
      setPeekAnchor({ x: rect.left + rect.width / 2, y: Math.max(rect.top - 8, 56) })
    }
    setPeekOpen(true)
  }
  const closePeek = () => setPeekOpen(false)
  const togglePeek = () => {
    if (peekOpen) closePeek()
    else openPeek()
  }

  return (
    <>
      <div
        ref={cardRef}
        data-testid="citation-card"
        data-card-id={block.id}
        data-kind={block.kind}
        role={peek ? 'button' : undefined}
        tabIndex={peek ? 0 : undefined}
        onMouseEnter={peek ? openPeek : undefined}
        onMouseLeave={peek ? closePeek : undefined}
        onClick={peek ? togglePeek : undefined}
        className={cn(
          'border-border/40 bg-background/60 flex min-w-0 items-center gap-1.5 rounded-md border px-2 py-1 text-xs',
          peek && 'cursor-pointer',
        )}
        title={`${meta.label} · ${block.sourceLabel}${block.comment ? ` · ${block.comment}` : ''}`}
      >
        <Icon className="text-muted-foreground h-icon-sm w-icon-sm shrink-0" />
        <span
          data-testid="citation-card-kind-badge"
          className={cn('shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium', meta.badgeClass)}
        >
          {meta.label}
        </span>
        <span className="text-muted-foreground max-w-32 shrink-0 truncate">
          {block.sourceLabel}
        </span>
        <span
          data-testid="citation-card-excerpt"
          className="min-w-0 flex-1 truncate whitespace-nowrap"
        >
          {displayExcerpt(block.excerpt)}
        </span>
        {block.comment && (
          <span
            data-testid="citation-card-comment"
            className="text-muted-foreground border-border/40 max-w-[40%] shrink-0 truncate whitespace-nowrap border-l pl-1.5"
            title={block.comment}
          >
            {block.comment}
          </span>
        )}
        {onRemove && (
          <button
            type="button"
            onClick={onRemove}
            className={cn(
              'text-muted-foreground hover:bg-destructive/20 hover:text-destructive',
              'flex h-icon-md w-icon-md shrink-0 items-center justify-center rounded',
            )}
            title="移除引用"
            aria-label={`移除引用 ${block.sourceLabel}`}
            data-testid="citation-card-remove"
          >
            <X className="h-icon-xs w-icon-xs" />
          </button>
        )}
      </div>
      {peek && peekOpen && peekAnchor && (
        <CitationFloatBar
          positioning="fixed"
          position={peekAnchor}
          peek={{
            sourceLabel: block.sourceLabel,
            excerpt: block.excerpt,
            ...(block.comment ? { comment: block.comment } : {}),
          }}
          onClose={closePeek}
        />
      )}
    </>
  )
}

/**
 * 引用卡片行（输入框实例；draftKey 定位草稿文本，解析块引用单元渲染；空列不
 * 渲染；className 透传宿主预留位）。scrollMaxClass：行自身封高类——默认
 * max-h-24（主输入框侧登记值），全屏浮窗实例传 max-h-32（长卡片限高防顶出）。
 */
export function CitationCardRow({
  draftKey,
  className,
  scrollMaxClass = 'max-h-24',
}: {
  draftKey?: string
  className?: string
  /** 行自身封高类（twMerge 覆盖默认 max-h-24） */
  scrollMaxClass?: string
}) {
  const draftText = useChatInputStore((s) => (draftKey ? s.drafts[draftKey] : undefined))
  const removeCitation = useChatInputStore((s) => s.removeCitation)

  if (!draftKey || !draftText) return null
  const cards = parseCitationBlocks(draftText)
  if (cards.length === 0) return null

  return (
    <div
      data-testid="citation-card-row"
      className={cn('border-border/40 overflow-y-auto border-b', scrollMaxClass, className)}
    >
      <div className="flex flex-col gap-1 px-2 py-1.5">
        {cards.map((block) => (
          <CitationCard
            key={block.id}
            block={block}
            onRemove={() => removeCitation(draftKey, block.id)}
          />
        ))}
      </div>
    </div>
  )
}
