/**
 * PendingInputQueueBar——管道待处理输入队列行（ADR-2026-08-26）
 *
 * 位置：输入框容器内顶部（ChatInput topSlot，与引用卡片行同属容器内条目行）。
 * 管道执行中发送的消息在此排队；消费激活后进主消息流（stream_start 接管）。
 * 空队列零渲染。
 *
 * 行形态（2026-12-09 用户裁定，参考 ZCode 输入框待发送队列）：
 * - 每行 = 行位柄 + 内容全文 + 行尾操作：「↑ 立即」立即发送（停止当前回复，
 *   本条优先发出）/ 回到输入框（出队回填，改完直接重发）/ 删除本条；
 * - 不做折叠、无头部：条目恒常平铺、全文显示不省略（排队中的消息用户必须
 *   一眼看全）；带引用的消息按卡片条目渲染（与气泡/输入框同一张卡）；
 * - 行序即发送序（内核 FIFO）。行位柄只是排队位标记：内核队列没有重排原语
 *   （仅强发 = 目标重排至队首），故不做拖拽重排；
 * - 非用户来源条目（触发器/任务等注入）行首带来源标签，用户来源不带；
 * - 排队条目是排队期唯一视图：气泡在引擎消费该条（consumed 事件携带权威
 *   record 走认领链补插）时才出现在消息流，队列行不再承担气泡同步职责
 */
import { ArrowUp, GripVertical, Pencil, Trash2 } from '@/assets/icons'
import { Button } from '@/components/ui/button'
import { usePendingInputResync } from '@/hooks/usePendingInputResync'
import { useChatInputStore } from '@/stores/chatInputStore'
import { usePendingInputStore } from '@/stores/pendingInputStore'
import { splitContentCitations } from '@/utils/citationBlocks'
import { CitationCard } from './CitationCardRow'
import type { PendingInputItem } from '@/services/api/pipelines'

/** 空队列快照必须是模块级常量：zustand v5 裸 useSyncExternalStore 只做 Object.is
 * 比较，selector 内联 `?? []` 每次产生新数组引用 → forceStoreRerender 无限循环
 * （同 ChatContainer EMPTY_MESSAGES 范式）。 */
const EMPTY_ITEMS: PendingInputItem[] = []

/** 条目正文单元（全文显示，不省略） */
const CONTENT_CLASS = 'whitespace-pre-wrap break-words'

/**
 * 队列行内容面：卡片条目 + 正文——卡片是文本的渲染形态，与输入框
 * CitationCardRow、气泡 MessageBubbleContent 是同一张卡。只读：排队中的消息
 * 须一眼看全（摘录全文经卡片 peek 复看）。条目原文不改写（回到输入框回填/
 * 随消息落库走的仍是 item.content 全文）。
 */
function PendingInputContent({ content }: { content: string }) {
  const { cards, rest } = splitContentCitations(content)
  if (cards.length === 0) return <div className={CONTENT_CLASS}>{content}</div>
  return (
    <>
      <div className="flex flex-col gap-1">
        {cards.map((block) => (
          <CitationCard key={block.id} block={block} peek />
        ))}
      </div>
      {rest.trim().length > 0 && <div className={CONTENT_CLASS}>{rest}</div>}
    </>
  )
}

/** 非用户来源标签（用户来源不带标签） */
const SOURCE_LABELS: Record<string, string> = {
  trigger: '触发器',
  task: '任务',
  http: 'HTTP',
  system: '系统',
}

export interface PendingInputQueueBarProps {
  /** 当前标签管道 ID（主标签=主管道，子标签=子管道） */
  pipelineId: string
  /** 立即发送回调（停止当前回复并优先发送本条；编排由上层注入——
   *  组合 DELETE 摘出 + 停止 + 正常发送，需要会话级发送上下文） */
  onForceSend?: (inputId: string) => void
}

export function PendingInputQueueBar({ pipelineId, onForceSend }: PendingInputQueueBarProps) {
  const items = usePendingInputStore((s) => s.byPipeline[pipelineId] ?? EMPTY_ITEMS)
  const remove = usePendingInputStore((s) => s.remove)
  // F10 对账：断线期间 consumed/deleted 事件丢失会让条目永久挂显示——挂载 /
  // WS 重连 / 有界轮询三通道 GET 全量覆盖本地镜像（已消费条目后端已删，天然收敛）。
  // 空队列也启用：漏接 enqueued 时本地永远为空，条件化对账等于没有自愈通道。
  usePendingInputResync(pipelineId)

  if (items.length === 0) return null

  /** DELETE 失败不本地出队（条目仍在内核队列，挂显示由 F10 对账收敛）。
   *  [OBS-R258-1 登记] 此处故意不上报：失败语义=条目原样保留，出队真相
   *  以后端权威列表为准，错误弹窗只会重复打扰（对账通道已兜显示一致性）。 */
  const dropEntry = (action: Promise<void>) => {
    action.catch(() => {
      // 删除失败：条目留在队列（DELETE 未生效，本地镜像不许领先内核）
    })
  }

  // 修改=退回输入框：该条出队 + 内容回填输入框（追加语义，与停止退回同通道）
  const returnToInput = (item: PendingInputItem) => {
    useChatInputStore.getState().requestInsert(item.content)
    dropEntry(remove(pipelineId, item.id))
  }

  const removeOne = (item: PendingInputItem) => {
    dropEntry(remove(pipelineId, item.id))
  }

  return (
    // pr-10 让出右上角展开/收起悬浮钮位（与引用卡片行同款预留）：滚动区收在
    // 预留位内侧，溢出时滚动条不压悬浮钮
    <div data-testid="pending-queue-bar" className="border-border/40 border-b pr-10">
      <ul
        data-testid="pending-queue-list"
        aria-label={`待发送队列，共 ${items.length} 条`}
        className="flex max-h-60 flex-col gap-0.5 overflow-y-auto py-1.5 pl-2"
      >
        {items.map((item, idx) => (
          <li key={item.id} className="flex items-start gap-2 rounded-md px-1.5 py-1">
            <GripVertical
              aria-hidden="true"
              className="text-muted-foreground mt-0.5 h-icon-sm w-icon-sm shrink-0"
            />
            {item.source !== 'user' && (
              <span className="border-border/60 text-foreground mt-0.5 shrink-0 rounded border px-1 py-0.5 text-[10px]">
                {SOURCE_LABELS[item.source] ?? item.source}
              </span>
            )}
            <div
              className="text-foreground flex min-w-0 flex-1 flex-col gap-1 text-sm"
              title={new Date(item.created_at).toLocaleTimeString()}
            >
              <PendingInputContent content={item.content} />
            </div>
            <div className="flex shrink-0 items-center gap-0.5">
              {onForceSend && (
                <Button
                  variant="outline"
                  size="xs"
                  className="gap-1 px-1.5"
                  onClick={() => onForceSend(item.id)}
                  title="立即发送（停止当前回复并优先发送本条）"
                  aria-label={`立即发送第 ${idx + 1} 条`}
                >
                  <ArrowUp className="h-icon-xs w-icon-xs" />
                  {/* 窄屏只留图标（行尾操作组让宽给内容），无障碍名由 aria-label 承载 */}
                  <span className="hidden sm:inline">立即</span>
                </Button>
              )}
              <Button
                variant="ghost"
                size="icon-xs"
                className="text-muted-foreground hover:text-foreground"
                onClick={() => returnToInput(item)}
                title="回到输入框修改（改完直接重新发送）"
                aria-label="回到输入框修改"
              >
                <Pencil className="h-icon-xs w-icon-xs" />
              </Button>
              <Button
                variant="ghost"
                size="icon-xs"
                className="text-muted-foreground hover:text-destructive"
                onClick={() => removeOne(item)}
                title="删除本条"
                aria-label="删除本条"
              >
                <Trash2 className="h-icon-xs w-icon-xs" />
              </Button>
            </div>
          </li>
        ))}
      </ul>
    </div>
  )
}
