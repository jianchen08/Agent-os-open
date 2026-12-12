/**
 * 消息列表组件（窗口挂载版）
 *
 * 显示消息列表，支持自动滚动、分页加载和加载状态。滚动容器由 react-virtuoso
 * 承载：任何消息规模下实际进 DOM 的消息行 = 可视窗口 ± overscan 缓冲，滚动/
 * 翻页/跳转时行按需挂载与卸载；数据层（store、翻页协议、缓存卸载）零改动。
 * 设计真值：docs/req/M-FRONTEND/FP-MSGLIST-VIRT/（FP + design.md §七 实施映射）。
 *
 * 滚动职责设计（最小职责原则，语义自原生滚动版等价迁移）：
 *   1. MessageItem 已用 React.memo 包裹（见 MessageItem.tsx）；本组件行元素缓存
 *      （useMessageRowCache）让流式帧内未变行引用复用、整树跳过 reconcile。
 *   2. 本组件保留的滚动职责与承载机制：
 *      - 首次进入钉底 / 切 Tab 快照+锚点恢复 → useLayoutEffect 显式
 *        scrollToIndex（jsdom 与真浏览器同路径；不用 initialTopMostItemIndex——
 *        实测其与 data 组合在 Mock 上下文整列表卡死在 initial 定位）+
 *        restoreStateFrom（库 StateSnapshot）；
 *      - 用户发消息/流式期间跟随底部 → followOutput（库内 isAtBottom 门控）+
 *        totalListHeightChanged 兜底（内容增高跟随）；
 *      - 到顶触发加载更多 + 链式续载 → rangeChanged 预载区判定 + 自写守卫；
 *      - 段视图换装（‹i/n› 分支切换）→ 换装窗口挂起跟随，视口保持原位；
 *      - 向上加载更多（prepend）不跳 → 库内 firstItemIndex 补偿（单一补偿源，
 *        CSS overflow-anchor 已禁用）。
 */

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { Virtuoso, type ListRange, type StateSnapshot, type VirtuosoHandle } from 'react-virtuoso'
import { AlertCircle, ChevronDown, Loader2, RefreshCw } from '@/assets/icons'
import { cn } from '@/lib/utils'
import { useAgentTabStore } from '@/stores/agentTabStore'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { toRenderableMessages } from '@/utils/messageDisplay'
import { collectSegmentSwitcherAnchors } from '@/utils/segmentAnchor'
import { AwaitingReplyShell } from './AwaitingReplyShell'
import { readCompressionRef } from './CompressionOriginalsButton'
import { sameBlockMembers, useMessageRowCache } from './hooks/useMessageRowCache'
import { MessageItem } from './MessageItem'
import {
  MESSAGE_STYLE_METADATA_KEY,
  PluginMessageCard,
  resolveMessageStyle,
} from './PluginMessageCard'
import { SegmentOriginals } from './SegmentOriginals'
import { resolveStreamDisplayAnchorMs } from './streamAnchor'
import type { MessageListProps } from './types'
import type { Message } from '@/types/models'

/**
 * 每个 Tab 的滚动位置缓存
 *
 * 切换 Tab 时 MessageList 因 key 变化被销毁重建（见 ChatContainer 的
 * <MessageList key={activeTabId || sessionId}>），卸载前把离开时的定位点写入
 * 这里，重新挂载时读出恢复。内存级缓存，不跨页面刷新。
 *
 * 定位点三级（虚拟化迁移，AC-5）：库状态快照（ranges+scrollTop，真浏览器像素级
 * 精度）→ 锚点行 key（rangeChanged 首行同步采样，行级精度，覆盖快照 rAF 取样
 * 未及卸载的窗口）→ 距底距离（0=底部）。快照在 jsdom Mock 上下文下退化为标称值
 * （scrollTop 恒 0），恢复判定按 scrollTop>0 过滤后回落锚点行——两条路径同一套
 * 用户可见语义（恢复到离开时的阅读位置）。
 */
interface ScrollRestorePoint {
  /** 库状态快照（getState 取样）；null = 未取样/不可用 */
  snapshot: StateSnapshot | null
  /** 离开时视口首行的行 key；null = 跟随底部/未采样 */
  anchorId: string | null
  /** 离开时的距底距离（0=底部；在底部语义的合法缺省） */
  distanceFromBottom: number
}
const scrollRestoreCache = new Map<string, ScrollRestorePoint>()

/** 空锚点表（spanIndex 无段/无活跃管道时复用同一实例，避免 useMemo 每轮新建） */
const EMPTY_SEGMENT_ANCHORS: ReadonlyMap<string, number> = new Map()

/**
 * firstItemIndex 基准：官方文档要求正数（prepend 时递减）。取大基数为整场
 * 会话生命周期的前插预留空间；整组替换（切管道/initFromAPI 重建）时复位。
 */
const FIRST_ITEM_INDEX_BASE = 1_000_000

/** overscan 缓冲（px，双向）：窗口 = 可视行 + 缓冲行；jsdom 测试窗口数随此定值 */
const OVERSCAN_PX = 300

/** 顶部预载区行数：渲染范围首行距列表首行 ≤ 该值即触发加载更早消息 */
const PRELOAD_ROWS = 4

/**
 * 跟随恢复阈值：距底 ≤40px 视为"在底部"（成熟配方 20~50px 取中）。滚回阈值内
 * 恢复跟随；超出即出现「回到底部」浮钮。直接作为 virtuoso atBottomThreshold——
 * 底部态判定与旧方向仲裁的恢复阈值同值，语义不变。不可放宽——旧 150px 阈值会在
 * 上滑首帧把刚暂停的跟随在同一次滚动事件里恢复回去（真机"上滑被压回"根因）。
 */
const FOLLOW_RESTORE_DISTANCE_PX = 40

/** 距底距离的"离开底部"记录值（精确值由快照承载，本值仅作恢复分支判定） */
const AWAY_FROM_BOTTOM_DISTANCE = FOLLOW_RESTORE_DISTANCE_PX + 1

/**
 * 消息列表组件属性扩展
 */
export interface ExtendedMessageListProps extends MessageListProps {
  /** 是否还有更多消息 */
  hasMore?: boolean
  /** 是否正在加载更多 */
  isLoadingMore?: boolean
  /** 加载更多回调 */
  onLoadMore?: () => void
  /** 会话ID */
  sessionId?: string
  /** 当前 Tab ID，用于缓存/恢复滚动位置 */
  tabId?: string
  /** 当前 Tab 关联的任务 ID，用于工具卡片打开文件解析工作区 */
  taskId?: string
  /** 编辑重发回调（下传给 MessageItem） */
  onEdit?: (messageId: string, newContent: string) => Promise<void> | void
  /** 重新生成回调（最后一条 assistant 消息上「重新生成」触发） */
  onRegenerate?: () => void
  /** 回退回调（user 消息「回退」确认后触发，参数为目标 user 消息 ID） */
  onRollbackTo?: (userMessageId: string) => void
  /** 等待 AI 响应壳锚点（ADR 2026-11-17-awaiting-reply-render-shell）：
   *  >0 = 直跑 user 气泡已落定、AI 真气泡（stream_start）未出现，消息尾渲染
   *  思考中壳补齐 AI 侧即时反馈；0/缺省 = 不渲染。上游 ChatContainer 已收敛
   *  流式中/排队两条件，此处只补「尾消息确为本次发送的 user 消息」一门。 */
  awaitingReplySince?: number
}

/** 渲染行描述：key 是虚拟化行身份（prepend 稳定），node 为缓存的行元素 */
interface MessageRow {
  key: string
  node: ReactNode
}

/**
 * 消息列表组件（窗口挂载，react-virtuoso 承载）
 */
export const MessageList = ({
  messages,
  isGenerating = false,
  className = '',
  hasMore = false,
  isLoadingMore = false,
  onLoadMore,
  searchQuery,
  tabId,
  taskId,
  sessionId,
  onEdit,
  onRegenerate,
  onRollbackTo,
  awaitingReplySince = 0,
  jumpTarget,
  onJumpConsumed,
}: ExtendedMessageListProps) => {
  /**
   * 渲染用消息：先按权威时序排序，再合并连续 assistant 为一个气泡
   * （工具调用链显示为一条消息），流水线单一真值在 utils/messageDisplay
   * （与压缩段原文还原共用，保证「段成员显示与压缩前一致」）。
   *
   * 排序兜底（[来源: deepseek-harness-rc8 chat-snapshot-builder.orderedVisible]）：
   * 渲染顺序 = sequence→timestamp→id 时序，与事件到达顺序解耦——流式事件乱序/
   * 延迟到达（通知、注入消息、跨管道交错）不会让新到达的气泡挤到错误位置。
   * store 保持原始 sequence 保证 before_sequence 翻页正常（数据层不重排、
   * 渲染层排序，彻底解耦）。挂载面窗口化不改变本数据集：它是全量数据面
   * （排序/合并/过滤语义不变），虚拟化只收窄「进 DOM 的行」。
   */
  const displayMessages = useMemo(
    () => toRenderableMessages(messages),
    [messages],
  )

  /**
   * 压缩块按段归组（消息段模型 §5.1 展示层）：segmentId → 块消息组。
   * 判据纯数据面：块消息自带 compression_ref.segment_id（写入方契约），
   * 不依赖段清单拉取成败——清单失败时小条照常归组，仅原文取不到。
   */
  const compressionGroups = useMemo(() => {
    const groups = new Map<string, Message[]>()
    for (const m of displayMessages) {
      const ref = readCompressionRef(m)
      if (!ref) continue
      const group = groups.get(ref.segmentId)
      if (group) group.push(m)
      else groups.set(ref.segmentId, [m])
    }
    return groups
  }, [displayMessages])

  /** 段成员原文行：冻结副本只读——UI id 无服务端落点，操作钮不给入口 */
  const renderMemberRow = useCallback(
    (message: Message) => (
      <div data-msg-id={message.id}>
        <MessageItem
          message={message}
          isLast={false}
          searchQuery={searchQuery}
          taskId={taskId}
          readOnly
        />
      </div>
    ),
    [searchQuery, taskId],
  )

  /**
   * 待定位消息的渲染项 id（displayMessages 合并后组内首条即定位锚）。
   * 定位键是 sequence：消息 id 在合并/重建中不稳定，sequence 是管道内权威序号。
   */
  const jumpMessageId = useMemo(() => {
    if (!jumpTarget) return undefined
    const target = displayMessages.find((m) => m.sequence === jumpTarget.sequence)
    return target?.id
  }, [jumpTarget, displayMessages])

  /** 消息段模型：活跃管道的段索引（spanIndex 低频变更，订阅开销可忽略） */
  const activePipelineId = usePipelineMessageStore((s) => s.activePipelineId)
  const spanIndex = usePipelineMessageStore((s) => s.spanIndex)
  /** 当前管道消息加载失败标记（X1-F1）：会话切换加载失败时消息区渲染错误态 */
  const activePipelineLoadError = usePipelineMessageStore((s) =>
    activePipelineId ? (s.loadErrorByPipeline[activePipelineId] ?? false) : false,
  )
  /** 当前管道首屏消息加载中（会话切换 GET await 窗口）：渲染骨架而非空态文案 */
  const activePipelineInitialLoading = usePipelineMessageStore((s) =>
    activePipelineId ? (s.initialLoadingByPipeline[activePipelineId] ?? false) : false,
  )
  /** 本 Tab 子管道消息加载中（agentTabStore.tabMessagesLoading 的唯一 UI 消费点）：
   *  子 Tab 首屏 GET 期间同样骨架，不闪「开始新的对话」空态 */
  const tabMessagesLoading = useAgentTabStore((s) =>
    tabId ? (s.tabMessagesLoading[tabId] ?? false) : false,
  )
  /** 「重新加载」：复用统一加载入口 loadPipelineMessages（mode 默认 auto）；
   *  成功后失败标记由其成功路径清除，错误态随现有状态流自然消失。 */
  const handleRetryLoad = useCallback(() => {
    if (!activePipelineId || !sessionId) return
    void usePipelineMessageStore
      .getState()
      .loadPipelineMessages(activePipelineId, { threadId: sessionId })
  }, [activePipelineId, sessionId])
  /** 本管道的乐观段视图标记（‹i/n› 换装窗口判定，见 segmentSwapHoldRef） */
  const segmentView = usePipelineMessageStore((s) =>
    activePipelineId ? s.segmentViewByPipeline[activePipelineId] : undefined,
  )

  /**
   * ‹i/n› 多代切换器锚点（messageId → 锚点 base_seq）：每个替换点只标其覆盖
   * 范围内序列最晚的 assistant（轮末条），且锚点段数 >1 才显示（多代可切换）。
   */
  const segmentSwitcherAnchors = useMemo(() => {
    const segments = activePipelineId ? spanIndex[activePipelineId] : undefined
    if (!segments || segments.length === 0) return EMPTY_SEGMENT_ANCHORS
    return collectSegmentSwitcherAnchors(displayMessages, segments)
  }, [displayMessages, spanIndex, activePipelineId])

  /**
   * 段清单随列表挂载刷新（分支切换器的数据源）。
   *
   * 段清单此前只有两处拉取：loadPipelineMessages 与段激活 ack。boot 恢复路径
   * 两处都不执行——消息从 IndexedDB 缓存恢复（桶非空 → initSessionTabs 的
   * 「桶非空即不加载」判定跳过 loadPipelineMessages；且 restoreActiveSession
   * 因「持久化选中已有效」直接返回，不走 setActiveSession）→ 段清单永不拉 →
   * ‹i/n› 切换器不渲染（用户实证：重试多次 + F5 仍无切换按钮；装机包实证
   * fetchSegments 仅两处调用点）。
   *
   * 本列表是「该管道内容正在显示」的边界——在此拉清单，覆盖全部显示路径
   * （boot 恢复 / 切 Tab / 切会话）。非阻塞、失败降级为空清单（fetchSegments
   * 内部），不影响消息主链路。
   */
  useEffect(() => {
    if (!activePipelineId) return
    void usePipelineMessageStore.getState().fetchSegments(activePipelineId)
  }, [activePipelineId])

  const virtuosoRef = useRef<VirtuosoHandle | null>(null)
  /** scroller DOM 引用持有人（回底动画窗的距底判定读真实几何） */
  const scrollerRefHolder = useRef<HTMLElement | null>(null)
  /**
   * 是否"跟随底部"——决定流式/新内容时是否把视图钉在底部。
   * 初始 true（看最新消息）；用户滚离底部（超出 atBottomThreshold）→ false；
   * 滚回阈值内 → true。真值翻转源 = atBottomStateChange（50ms 防抖）；实时防拽
   * 回由 virtuoso followOutput 的内部 isAtBottom 门控承担（未防抖）。
   */
  const isFollowingBottom = useRef(true)
  /** 首次定位是否完成（首载钉底/恢复只做一次；完成前不跑内容增高跟随） */
  const initialScrollDone = useRef(false)
  const prevGenerating = useRef(false)
  /** 上一帧消息数量，用于判断是新消息追加还是 prepend 历史 */
  const lastMessageCount = useRef(messages.length)
  /** 消息数量镜像（回调内读取当帧值，避免闭包过期） */
  const messagesLenRef = useRef(messages.length)
  messagesLenRef.current = messages.length
  /**
   * 段视图换装（‹i/n› 分支切换）窗口内挂起全部程序性跟随：换装把 base_seq 之后的
   * 消息整段换 id 重挂载，视口四周内容高度剧变；此时跟随会把视口拽离原位（切
   * 分支滚动跳动根因）。基座 = 前缀行 key 不变（同 key 同节点），scrollTop 不动
   * = 视口内容零位移。用户回底动作（浮钮/滚回阈值内）即恢复跟随。
   */
  const segmentSwapHoldRef = useRef(false)
  /**
   * 首挂载时读取一次的 Tab 缓存（initialTopMostItemIndex 是 initial-only prop，
   * 必须在首帧就拿到恢复意图；后续恢复定位走 useLayoutEffect 显式 scrollToIndex）。
   */
  const initialRestoreRef = useRef<ScrollRestorePoint | null>(
    tabId ? (scrollRestoreCache.get(tabId) ?? null) : null,
  )
  /** 快照恢复仅在其 scrollTop 有真实值时启用（jsdom Mock 下退化为 0 → 走锚点） */
  const [restoreStateFrom] = useState<StateSnapshot | undefined>(() => {
    const snap = initialRestoreRef.current?.snapshot
    return snap && snap.scrollTop > 0 ? snap : undefined
  })
  /**
   * 最近一次采样的视口首行 key（rangeChanged 实时记录，跟随底部时置空），
   * 卸载时并入 scrollRestoreCache 作锚点行恢复坐标。
   */
  const lastScrollAnchorRef = useRef<{ id: string } | null>(null)
  /** 库状态快照取样（getState 异步回调落地处，卸载时写入缓存） */
  const snapshotRef = useRef<StateSnapshot | null>(null)
  /** 快照取样 rAF 排队标记 */
  const snapshotCaptureQueuedRef = useRef(false)
  /** 最近一次距底距离（atBottomStateChange 维护；0=底部，卸载缓存末端回退坐标） */
  const lastDistanceFromBottomRef = useRef(0)
  /** 预载区在位标记（rangeChanged 边沿判定：新进区立即触发，区内续载看条数增长） */
  const inPreloadZoneRef = useRef(false)
  /** 上一次触发续载时的消息总数（链式续载防空批死循环守卫） */
  const lastChainLoadCount = useRef(0)
  /** 上一次触发续载时的渲染范围首行（同一 range 分步收敛去重） */
  const lastTriggerStartRef = useRef<number | null>(null)
  /** 定位跳转高亮中的消息 id（CSS 过渡淡出，无定时清除） */
  const [highlightedMessageId, setHighlightedMessageId] = useState<string | null>(null)
  /** 「回到底部」浮钮可见性：不在底部即出现（跟随暂停的可见反馈与一键回底） */
  const [showScrollToBottom, setShowScrollToBottom] = useState(false)
  /** 「回到底部」平滑滚动进行中：抑制浮钮中途复现 + 用户反向滚动打断判定 */
  const scrollToBottomAnimRef = useRef(false)
  /** 回底动画窗内最近一次距底距离（用户反向滚动的方向判定参照） */
  const animDistanceRef = useRef(0)
  /** 消息 id → 所在行 key（压缩段成员行归属段卡行；普通行 = 自身 id） */
  const memberIndexRef = useRef<Map<string, string>>(new Map())

  /** 渲染单个消息项（index 基于 displayMessages，仅用于 isLast 判定） */
  const renderItem = useCallback(
    (message: Message, index: number, total: number) => {
      const isLast = index === total - 1
      const isHighlighted = message.id === highlightedMessageId
      // 流式总耗时锚点（2026-11-06 用户裁定）：仅流式尾消息解析（O(1) 门槛，
      // 非尾消息不付 O(n) 前扫），值 = 触发消息发出时刻与 run 执行起点中较新者
      // （重新生成/回退/编辑重发靠 run 起点归位，2026-11-07 用户纠偏），
      // 圈消失计时同葬
      const isStreamingTail = isGenerating && isLast && message.role === 'assistant'
      const streamAnchorMs = isStreamingTail
        ? resolveStreamDisplayAnchorMs(displayMessages, message.id, activePipelineId)
        : null
      return (
        <div
          className={cn(
            'group',
            isHighlighted && 'message-jump-highlight',
            // 对话列居中上限（--chat-content-max-w）：宽视口下行长收敛；窄于上限
            // （移动端/分屏）时 w-full 铺满零变化。与输入区同一变量保持同轴。
            'mx-auto w-full max-w-[var(--chat-content-max-w)]',
            // 相邻间距：非末行收紧（--layout-chatpanel-message-gap）、末行归零。
            // 用 padding 而非 margin——虚拟化 item 测量几何不含 margin
            // （官方约束），padding 计入测量，prepend 补偿与跳转定位零漂移。
            isLast ? 'pb-0' : 'pb-[var(--layout-chatpanel-message-gap,6px)]',
          )}
          data-msg-id={message.id}
        >
          <MessageItem
            message={message}
            isLast={isLast}
            isGenerating={isGenerating && isLast}
            searchQuery={searchQuery}
            taskId={taskId}
            onEdit={onEdit}
            onRegenerate={onRegenerate}
            onRollbackTo={onRollbackTo}
            segmentSwitcherBaseSeq={segmentSwitcherAnchors.get(message.id) ?? null}
            streamAnchorMs={streamAnchorMs}
          />
        </div>
      )
    },
    [
      isGenerating,
      searchQuery,
      taskId,
      onEdit,
      onRegenerate,
      onRollbackTo,
      highlightedMessageId,
      segmentSwitcherAnchors,
      displayMessages,
      activePipelineId,
    ],
  )

  /**
   * 渲染行：压缩块消息按段归组——段首块槽位原位渲染「段成员原文 + 压缩
   * 分界卡」（2026-10-17 用户裁定两则）：原文与压缩前显示一致；分界卡落位
   * =被压区间消息之后、未压缩消息之前（压缩/未压缩的分界线），同段其余
   * 块跳过（由一支卡统一代表）；普通消息原样渲染。声明缺失（registry 无
   * 此样式）整组回退普通渲染——与消息卡「声明禁用同源消失」语义同型。
   *
   * 行元素复用（useMessageRowCache）：流式帧内未变行直接复用上一帧的 React
   * 元素——引用相等的元素让 React 跳过整棵子树 reconcile（比 MessageItem 的
   * memo 浅比较更早退出，行包装 div 也不再重建），每帧行级工作量
   * O(行数) → O(变化行数)。流式尾行不入缓存：它的 streamAnchorMs 依赖
   * 全清单扫描与 run 起点活值，必须逐帧重算。
   *
   * 窗口化承载：行身份（key）= 消息 id / 压缩段 id，经 computeItemKey 下发为
   * React key；node 经 itemContent 下发。行集合同帧推导 firstItemIndex 前插
   * 补偿（见下方 firstItemIndex 块）。
   */
  const rowCache = useMessageRowCache({
    isGenerating,
    searchQuery,
    taskId,
    onEdit,
    onRegenerate,
    onRollbackTo,
    highlightedMessageId,
    activePipelineId,
  })
  const rowsRef = useRef<MessageRow[]>([])
  const rows = useMemo(() => {
    const { ctx, plain, compression } = rowCache
    const emitted = new Set<string>()
    const out: MessageRow[] = []
    const memberIndex = new Map<string, string>()
    const total = displayMessages.length
    displayMessages.forEach((message, index) => {
      const ref = readCompressionRef(message)
      const styleId = message.metadata?.[MESSAGE_STYLE_METADATA_KEY]
      const style =
        ref && typeof styleId === 'string' ? resolveMessageStyle(styleId) : null
      if (!ref || !style) {
        const isLast = index === total - 1
        const isHighlighted = message.id === highlightedMessageId
        const anchorBaseSeq = segmentSwitcherAnchors.get(message.id) ?? null
        memberIndex.set(message.id, message.id)
        const cached = plain.get(message)
        if (
          cached &&
          cached.ctx === ctx &&
          cached.isLast === isLast &&
          cached.isHighlighted === isHighlighted &&
          cached.anchorBaseSeq === anchorBaseSeq
        ) {
          out.push({ key: message.id, node: cached.row })
          return
        }
        const row = renderItem(message, index, total)
        // 流式尾行的耗时锚点含活值（run 起点），永不入缓存
        if (!(ctx.isGenerating && isLast && message.role === 'assistant')) {
          plain.set(message, { ctx, isLast, isHighlighted, anchorBaseSeq, row })
        }
        out.push({ key: message.id, node: row })
        return
      }
      if (emitted.has(ref.segmentId)) return
      emitted.add(ref.segmentId)
      const key = `compression-segment:${ref.segmentId}`
      const blocks = compressionGroups.get(ref.segmentId) ?? [message]
      for (const block of blocks) memberIndex.set(block.id, key)
      const cachedSeg = compression.get(ref.segmentId)
      if (cachedSeg && cachedSeg.ctx === ctx && sameBlockMembers(cachedSeg.blocks, blocks)) {
        out.push({ key, node: cachedSeg.row })
        return
      }
      const row = (
        <div
          className="group mx-auto w-full max-w-[var(--chat-content-max-w)] pb-[var(--layout-chatpanel-message-gap,6px)]"
        >
          {/* 被压原文还原（宿主装配面）：段取数 + 只读行挂载，在分界卡上方 */}
          <SegmentOriginals
            segmentId={ref.segmentId}
            sessionId={blocks[0]?.sessionId ?? ''}
            renderMember={renderMemberRow}
          />
          {/* 卡面（渲染本体）归插件：同段块内容由宿主路由合并为一份下行载荷，
              卡内解析 <compressed>/<current_state> 两标签；fit=auto 折叠成
              一行分界条、展开随内容长高（webview.resize 通用上行桥） */}
          <PluginMessageCard
            instanceKey={key}
            styleId={styleId as string}
            fit="auto"
            message={{
              content: blocks.map((b) => String(b.content ?? '')).join('\n'),
              metadata: blocks[0].metadata,
            }}
          />
        </div>
      )
      compression.set(ref.segmentId, { ctx, blocks, row })
      out.push({ key, node: row })
    })
    memberIndexRef.current = memberIndex
    return out
  }, [rowCache, displayMessages, compressionGroups, renderMemberRow, renderItem, segmentSwitcherAnchors, highlightedMessageId])
  rowsRef.current = rows

  /**
   * firstItemIndex 前插补偿（同帧原子下发）：渲染期比对行首 key——前插 N 行
   * （旧首 key 出现在新 rows 位置 N）→ base -= N，既有行绝对 index 不变，库内
   * 补偿保持视口不跳；旧首 key 消失（initFromAPI 重建/切管道整组替换）或空集
   * 过渡 → 复位基准。ref 渲染期更新按输入幂等（同帧重跑无二次变更）。
   */
  const firstItemIndexRef = useRef(FIRST_ITEM_INDEX_BASE)
  const prevFirstKeyRef = useRef<string | null>(null)
  const firstKey = rows[0]?.key ?? null
  if (firstKey !== prevFirstKeyRef.current) {
    const oldKey = prevFirstKeyRef.current
    prevFirstKeyRef.current = firstKey
    if (oldKey !== null && firstKey !== null) {
      const pos = rows.findIndex((r) => r.key === oldKey)
      if (pos > 0) firstItemIndexRef.current -= pos
      else firstItemIndexRef.current = FIRST_ITEM_INDEX_BASE
    } else {
      firstItemIndexRef.current = FIRST_ITEM_INDEX_BASE
    }
  }
  const firstItemIndex = firstItemIndexRef.current

  /** 行 key → 行位（数组位，非绝对 index）：跳转/锚点恢复定位用 */
  const rowPositionByKey = useCallback((key: string): number => {
    return rowsRef.current.findIndex((r) => r.key === key)
  }, [])

  /**
   * 行位定位（align 语义见调用点）。index 传数组相对位：库内 scrollToIndex 以
   * totalCount-1 钳制 index（实测），firstItemIndex 偏移由 range 机器承载——
   * 绝对 index 会被钳到末行。
   */
  const scrollToRow = useCallback((position: number, align: 'start' | 'center' | 'end' = 'center') => {
    const handle = virtuosoRef.current
    if (!handle || position < 0) return
    handle.scrollToIndex({ index: position, align })
  }, [])

  /** 底部定位（'LAST' 由库解析为末行，免追 absolute index） */
  const scrollToLast = useCallback((behavior: 'auto' | 'smooth' = 'auto') => {
    virtuosoRef.current?.scrollToIndex({ index: 'LAST', align: 'end', behavior })
  }, [])

  /**
   * 回底定位意图：followOutput 之外的所有程序性回底（浮钮/用户发送/流式收尾/
   * 内容增高跟随）统一走「意图 + 确认重试」——一次性 scrollToIndex 在渲染
   * 冲刷期被库静默吞掉（Mock 实测），确认源 = 渲染范围覆盖末行。
   */
  const lastIntentRef = useRef<{ behavior: 'auto' | 'smooth' } | null>(null)
  const lastDoneRef = useRef(true)
  const lastAttemptsRef = useRef(0)
  const lastTimerRef = useRef<number | null>(null)
  const ensureLastLocationRef = useRef<() => void>(() => {})

  const ensureLastLocation = useCallback(() => {
    const intent = lastIntentRef.current
    if (!intent || lastDoneRef.current) return
    const range = lastRangeRef.current
    const lastIndex = firstItemIndexRef.current + rowsRef.current.length - 1
    if (range && range.endIndex >= lastIndex) {
      lastDoneRef.current = true
      lastIntentRef.current = null
      return
    }
    if (lastAttemptsRef.current >= 30) {
      lastDoneRef.current = true
      lastIntentRef.current = null
      return
    }
    virtuosoRef.current?.scrollToIndex({
      index: 'LAST',
      align: 'end',
      behavior: lastAttemptsRef.current === 0 ? intent.behavior : 'auto',
    })
    lastAttemptsRef.current++
    lastTimerRef.current = window.setTimeout(() => ensureLastLocationRef.current(), 0)
  }, [])
  ensureLastLocationRef.current = ensureLastLocation

  /** 装载回底意图并启动确认重试 */
  const armLastLocation = useCallback((behavior: 'auto' | 'smooth' = 'auto') => {
    lastIntentRef.current = { behavior }
    lastDoneRef.current = false
    lastAttemptsRef.current = 0
    ensureLastLocation()
  }, [ensureLastLocation])


  /**
   * 底部态翻转（atBottomStateChange，50ms 防抖）：进入底部 → 恢复跟随 + 浮钮
   * 隐藏（旧「距底≤40px 恢复」语义）；离开底部 → 暂停跟随 + 浮钮出现（旧方向
   * 仲裁的停跟随 + 浮钮显隐等价迁移）。回底动画窗内不改跟随态（arrival 事件即
   * 确认），用户打断由 scroller onScroll 方向判定处理（见 handleScrollerScroll）。
   */
  const handleAtBottomChange = useCallback((atBottom: boolean) => {
    lastDistanceFromBottomRef.current = atBottom
      ? 0
      : Math.max(lastDistanceFromBottomRef.current, AWAY_FROM_BOTTOM_DISTANCE)
    if (atBottom) {
      if (!scrollToBottomAnimRef.current) isFollowingBottom.current = true
      scrollToBottomAnimRef.current = false
      setShowScrollToBottom(false)
      return
    }
    if (scrollToBottomAnimRef.current) return // 回底动画进行中，保持按钮隐藏
    isFollowingBottom.current = false
    setShowScrollToBottom(true)
  }, [])

  /**
   * scroller 原生 scroll 快路径：距底距离同步入账 + 超阈值即时暂停跟随。
   *
   * atBottomStateChange 有 50ms 防抖（库实测），防抖窗内流式/前插引发的
   * 内容增高会把过期跟随态兑现成 scrollToLast 拽底（前插后跳底根因）——
   * 旧实现的 onScroll 方向仲裁是同步的，此快路径恢复同等时序。暂停只有
   * 单向（离开底部）；回底恢复走 atBottomStateChange 慢路径（程序性滚动
   * 不会误恢复跟随）。
   *
   * 回底动画窗内：距底距离不增反增 → 用户反向滚动打断平滑回底，交还控制权。
   * 平滑回底本体只让距底单调变小，方向判定零误伤。
   */
  const handleScrollerScroll = useCallback((e: React.UIEvent<HTMLDivElement>) => {
    const el = e.currentTarget
    if (el.scrollHeight === 0 || el.clientHeight === 0) return
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight
    lastDistanceFromBottomRef.current = distance
    if (distance > FOLLOW_RESTORE_DISTANCE_PX && isFollowingBottom.current) {
      isFollowingBottom.current = false
      if (!scrollToBottomAnimRef.current) setShowScrollToBottom(true)
    }
    if (!scrollToBottomAnimRef.current) return
    if (distance > animDistanceRef.current + 1) {
      scrollToBottomAnimRef.current = false
      isFollowingBottom.current = false
      setShowScrollToBottom(true)
    }
    animDistanceRef.current = distance
  }, [])

  /** 「回到底部」浮钮动作：恢复跟随 + 平滑滚到最底（成熟配方B标准三件套） */
  const handleScrollToBottom = useCallback(() => {
    isFollowingBottom.current = true
    scrollToBottomAnimRef.current = true
    setShowScrollToBottom(false)
    const scroller = scrollerRefHolder.current
    animDistanceRef.current = scroller
      ? scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight
      : Number.POSITIVE_INFINITY
    armLastLocation('smooth')
    // 平滑滚动受阻兜底（渲染帧挂起/平滑滚动失效的环境动画不推进）：
    // 800ms 后仍未到底则直接钉底；用户中途上滑（打断已置 anim=false）则放行其位置
    window.setTimeout(() => {
      if (!scrollToBottomAnimRef.current) return
      scrollToBottomAnimRef.current = false
      if (isFollowingBottom.current) armLastLocation('auto')
    }, 800)
  }, [armLastLocation])

  /**
   * scroller 原生挂载：快路径以原生 listener 注册（早于库自身 listener——
   * rangeChanged 锚点采样读取跟随态时，快路径已同步翻转完毕）。
   */
  const nativeScrollHandlerRef = useRef<((e: Event) => void) | null>(null)
  const attachScrollerRef = useCallback((el: HTMLElement | Window | null) => {
    if (nativeScrollHandlerRef.current && scrollerRefHolder.current) {
      scrollerRefHolder.current.removeEventListener('scroll', nativeScrollHandlerRef.current)
    }
    scrollerRefHolder.current = el instanceof HTMLElement ? el : null
    if (el instanceof HTMLElement && nativeScrollHandlerRef.current) {
      el.addEventListener('scroll', nativeScrollHandlerRef.current)
    }
  }, [])
  nativeScrollHandlerRef.current = handleScrollerScroll as unknown as (e: Event) => void

  /** 快照取样（rAF 节流）：rangeChanged 高频路径上每帧至多一次 getState */
  const scheduleSnapshotCapture = useCallback(() => {
    if (snapshotCaptureQueuedRef.current) return
    snapshotCaptureQueuedRef.current = true
    requestAnimationFrame(() => {
      snapshotCaptureQueuedRef.current = false
      virtuosoRef.current?.getState((state) => {
        snapshotRef.current = state
      })
    })
  }, [])

  /**
   * 首定位意图与确认重试：scrollToIndex 在 initial 渲染冲刷期内被库内 initial
   * 定位机制静默吞掉（Mock 实测：冲刷期内三连发全部无效，冲刷期后单发即达）——
   * 单发不可靠。这里存「定位意图」：rangeChanged/总高变化作确认源（目标行进入
   * 渲染窗口即裁定完成），未确认时按宏任务节拍有界重发（上限 30 次，防库侧
   * 持续吞调用时死循环）。
   */
  const initialLocationIntentRef = useRef<
    { kind: 'restore' } | { kind: 'row'; key: string } | { kind: 'last' } | null
  >(null)
  const initialLocationDoneRef = useRef(false)
  const initialLocationAttemptsRef = useRef(0)
  /** 快照恢复的降级坐标（锚点行 key；快照迟迟不落位时降级用） */
  const restoreFallbackRef = useRef<string | null>(null)
  const initialLocationTimerRef = useRef<number | null>(null)
  const lastRangeRef = useRef<ListRange | null>(null)
  const ensureInitialLocationRef = useRef<() => void>(() => {})

  const ensureInitialLocation = useCallback(() => {
    const intent = initialLocationIntentRef.current
    if (!intent || initialLocationDoneRef.current) return
    const scheduleRetry = () => {
      if (initialLocationAttemptsRef.current >= 30) {
        initialLocationDoneRef.current = true
        return
      }
      initialLocationAttemptsRef.current++
      initialLocationTimerRef.current = window.setTimeout(() => ensureInitialLocationRef.current(), 0)
    }
    if (intent.kind === 'restore') {
      // 快照恢复确认制：scroller scrollTop 落为正值才算库接管完成
      const scroller = scrollerRefHolder.current
      if (scroller && scroller.scrollTop > 0) {
        initialLocationDoneRef.current = true
        return
      }
      if (initialLocationAttemptsRef.current >= 10) {
        // 快照迟迟不落位（restoreStateFrom 不回写 DOM 的环境/真机极端受阻）：
        // 降级锚点行恢复；无锚点行则钉底（距底 0 的出口语义）
        initialLocationAttemptsRef.current = 0
        const fallback = restoreFallbackRef.current
        if (fallback && rowPositionByKey(fallback) >= 0) {
          initialLocationIntentRef.current = { kind: 'row', key: fallback }
        } else {
          isFollowingBottom.current = true
          initialLocationIntentRef.current = { kind: 'last' }
        }
        return
      }
      initialLocationAttemptsRef.current++
      initialLocationTimerRef.current = window.setTimeout(() => ensureInitialLocationRef.current(), 0)
      return
    }
    if (intent.kind === 'row') {
      const pos = rowPositionByKey(intent.key)
      if (pos < 0) {
        // 锚点行已不存在（重建/压缩/删除）：放弃恢复，交由跟随态自洽
        initialLocationDoneRef.current = true
        return
      }
      const abs = firstItemIndexRef.current + pos
      const range = lastRangeRef.current
      if (range && range.startIndex <= abs && abs <= range.endIndex) {
        initialLocationDoneRef.current = true
        return
      }
      scrollToRow(pos, 'start')
      scheduleRetry()
      return
    }
    // kind === 'last'
    const lastIndex = firstItemIndexRef.current + rowsRef.current.length - 1
    const range = lastRangeRef.current
    if (range && range.endIndex >= lastIndex) {
      initialLocationDoneRef.current = true
      return
    }
    scrollToLast('auto')
    scheduleRetry()
  }, [rowPositionByKey, scrollToRow, scrollToLast])
  ensureInitialLocationRef.current = ensureInitialLocation

  /**
   * 跳转定位意图：jump 的 scrollToIndex 同样受「冲刷期内调用被吞」时序约束，
   * 与首定位共用「意图 + 确认重试」机制（目标行进入渲染窗口即裁定完成）。
   */
  const jumpIntentRef = useRef<{ abs: number } | null>(null)
  const jumpDoneRef = useRef(false)
  const jumpAttemptsRef = useRef(0)
  const jumpTimerRef = useRef<number | null>(null)
  const ensureJumpLocationRef = useRef<() => void>(() => {})

  const ensureJumpLocation = useCallback(() => {
    const intent = jumpIntentRef.current
    if (!intent || jumpDoneRef.current) return
    // 确认口径用绝对 index（base + 相对位）；下发用相对位（见 scrollToRow 注）
    const abs = firstItemIndexRef.current + intent.abs
    const range = lastRangeRef.current
    if (range && range.startIndex <= abs && abs <= range.endIndex) {
      jumpDoneRef.current = true
      return
    }
    if (jumpAttemptsRef.current >= 30) {
      jumpDoneRef.current = true
      return
    }
    virtuosoRef.current?.scrollToIndex({ index: intent.abs, align: 'center' })
    jumpAttemptsRef.current++
    jumpTimerRef.current = window.setTimeout(() => ensureJumpLocationRef.current(), 0)
  }, [])
  ensureJumpLocationRef.current = ensureJumpLocation


  /**
   * 预载区判定与翻页触发（rangeChanged，替代旧 onScroll 的 isNearTop）：
   * 渲染范围首行距列表首行 ≤ PRELOAD_ROWS 即在预载区。新进区（边沿）立即触发
   * 一批；区内持续在位时仅在条数增长（上一批落位）后续载下一批——覆盖"甩到顶
   * 后停住自动续载"链式语义；空批（has_more=true 但 0 条）不增长即不续载，
   * 防死循环。翻页协议零改动（onLoadMore → store before_sequence limit=50）。
   * 不用 startReached：其回调有 50ms 防抖且前插落位后不重发，链式续载不可依赖。
   */
  const handleRangeChanged = useCallback(
    (range: ListRange) => {
      lastRangeRef.current = range
      ensureInitialLocation()
      ensureJumpLocation()
      ensureLastLocation()
      const inZone = range.startIndex <= firstItemIndexRef.current + PRELOAD_ROWS
      const wasInZone = inPreloadZoneRef.current
      inPreloadZoneRef.current = inZone
      if (!inZone) {
        lastTriggerStartRef.current = null
      } else if (initialLocationDoneRef.current && hasMore && !isLoadingMore && onLoadMore) {
        // 首定位完成前不触发（挂载瞬间渲染范围从顶部起步，先于钉底——旧实现
        // onScroll 驱动天然无此窗口，虚拟化下须显式门控防打开即误翻页）
        // 一次滚动到达的渲染范围会在库内分步收敛（同一滚动多次 rangeChanged）：
        // 同一 range.start 只触发一次；新 start（更靠前的窗口）须是新进区边沿
        // 或条数增长（上一批落位）才续载——空批零增长即止（防死循环守卫）
        const unchanged = range.startIndex === lastTriggerStartRef.current
        if (!unchanged && (!wasInZone || messagesLenRef.current > lastChainLoadCount.current)) {
          lastChainLoadCount.current = messagesLenRef.current
          lastTriggerStartRef.current = range.startIndex
          onLoadMore()
        }
      }
      // 锚点行采样（视口首行）：跟随底部时置空（卸载缓存按距底 0=底部语义恢复）
      const row = rowsRef.current[range.startIndex - firstItemIndexRef.current]
      lastScrollAnchorRef.current =
        !isFollowingBottom.current && row ? { id: row.key } : null
      scheduleSnapshotCapture()
    },
    [
      hasMore,
      isLoadingMore,
      onLoadMore,
      scheduleSnapshotCapture,
      ensureInitialLocation,
      ensureJumpLocation,
      ensureLastLocation,
    ],
  )

  /**
   * 内容高度变化跟随（旧 contentRef ResizeObserver 钉底等价）：流式增长/
   * markdown 异步渲染/折叠展开使总高变化时，跟随态下钉回底部。首定位完成前
   * 不动作（避免与 initialTopMostItemIndex/恢复定位抢滚动）；换装窗口挂起。
   */
  const handleTotalListHeightChanged = useCallback(() => {
    if (!initialScrollDone.current) return
    // 首定位/跳转/回底未确认前，总高变化回调兼作重试驱动（scrollToIndex 早发被吞的兜底）
    ensureInitialLocation()
    ensureJumpLocation()
    ensureLastLocation()
    if (segmentSwapHoldRef.current) return
    if (!isFollowingBottom.current) return
    // 存量意图（跳转/首定位）在途时不回底：意图间互斥，避免多链拉扯
    if (jumpIntentRef.current || !initialLocationDoneRef.current) return
    if (!lastIntentRef.current) armLastLocation('auto')
  }, [ensureInitialLocation, ensureJumpLocation, ensureLastLocation, armLastLocation])

  /** followOutput 三重门：库内 isAtBottom（未防抖）∧ 本组件用户意图 ∧ 非换装窗 */
  const followOutput = useCallback((atBottom: boolean) => {
    if (segmentSwapHoldRef.current) return false
    // 首定位/恢复意图在途：让位（恢复落位前不钉底，避免盖掉快照/锚点行定位）
    if (!initialLocationDoneRef.current) return false
    if (!isFollowingBottom.current || !atBottom) return false
    return 'auto'
  }, [])

  const computeItemKey = useCallback((_index: number, row: MessageRow) => row.key, [])
  const itemContent = useCallback((_index: number, row: MessageRow) => row.node, [])

  /** 加载更多头部（原 contentRef 内首个块，等价迁移） */
  const HeaderComponent = useCallback(() => {
    if (!hasMore) return null
    return (
      <div className="mx-auto w-full max-w-[var(--chat-content-max-w)]">
        <div className="flex items-center justify-center py-4">
          {isLoadingMore ? (
            <div className="text-muted-foreground flex items-center gap-2">
              <Loader2 className="h-icon-md w-icon-md animate-spin" />
              <span className="text-sm">加载历史消息...</span>
            </div>
          ) : (
            <div className="text-muted-foreground text-sm">向上滚动加载更多</div>
          )}
        </div>
      </div>
    )
  }, [hasMore, isLoadingMore])

  /**
   * 尾部（原 contentRef 内尾块等价迁移）：等待 AI 响应壳（ADR
   * 2026-11-17-awaiting-reply-render-shell）：直跑 user 气泡已上屏、AI 真气泡
   * （stream_start）未出现的三阶段缝隙窗口，消息尾渲染思考中壳补齐 AI 侧即时
   * 反馈；stream_start 同 commit 替换。只认尾消息确为本次发送的 user 消息
   * （历史浏览/触发器注入不亮壳）。底垫 h-icon-md 同在。
   */
  const FooterComponent = useCallback(() => {
    return (
      <div className="mx-auto w-full max-w-[var(--chat-content-max-w)]">
        {(() => {
          if (awaitingReplySince <= 0) return null
          const last = messages[messages.length - 1]
          if (!last || last.role !== 'user') return null
          if (last.status === 'failed' || last.status === 'error') return null
          return <AwaitingReplyShell since={awaitingReplySince} />
        })()}
        <div className="h-icon-md" />
      </div>
    )
  }, [awaitingReplySince, messages])

  const components = useMemo(
    () => ({
      Header: HeaderComponent,
      Footer: FooterComponent,
    }),
    [HeaderComponent, FooterComponent],
  )

  /**
   * 段视图换装窗口：乐观换装标记在场 = 后缀消息整段换 id 重挂载进行中，挂起
   * 全部程序性跟随（视口保持绝对 scrollTop 不动 = 前缀行不动的零位移语义）。
   * 标记清除（segment_activated 对账完成，键稳定无重挂载）后双 rAF 解除，躲过
   * 清除同帧的 observer 回调；用户回底动作经浮钮/滚回阈值内恢复跟随。
   */
  useLayoutEffect(() => {
    if (segmentView) {
      segmentSwapHoldRef.current = true
      return
    }
    let cancelled = false
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        if (!cancelled) segmentSwapHoldRef.current = false
      })
    })
    return () => {
      cancelled = true
    }
  }, [segmentView])

  /**
   * 首次加载：登记恢复意图或钉底意图（ensureInitialLocation 承载实际定位）
   *
   * 有缓存 → 快照（restoreStateFrom prop 异步恢复）或锚点行定位（行级，
   * align start）；无缓存（或缓存=底部语义/锚点行缺失）→ 钉到底部（看最新
   * 消息）+ 跟随态置真。
   *
   * 不用 initialTopMostItemIndex：实测其与 data 组合在 Mock 上下文整列表卡死
   * 在 initial 定位（items 恒空 + visibility:hidden）。显式 scrollToIndex 在
   * 行尺寸未测时被库静默吞掉——由「意图 + 确认重试」机制兜底（见
   * ensureInitialLocation）；真浏览器首帧形态由刀 3 bench 复核。
   */
  useLayoutEffect(() => {
    if (messages.length === 0 || initialScrollDone.current) return
    initialScrollDone.current = true

    const cached = initialRestoreRef.current
    if (restoreStateFrom) {
      // 快照恢复期间跟随态让位（恢复落位前不钉底）；落点在底部时由
      // atBottomStateChange 慢路径重新置真
      restoreFallbackRef.current = cached?.anchorId ?? null
      isFollowingBottom.current = false
      initialLocationIntentRef.current = { kind: 'restore' }
      ensureInitialLocation()
      return
    }

    if (cached?.anchorId && rowPositionByKey(cached.anchorId) >= 0) {
      // 锚点恢复即翻历史意图：跟随态置否
      isFollowingBottom.current = false
      initialLocationIntentRef.current = { kind: 'row', key: cached.anchorId }
      ensureInitialLocation()
      return
    }
    // 无缓存（或缓存=底部语义/锚点行缺失）→ 钉底 + 恢复跟随
    isFollowingBottom.current = true
    initialLocationIntentRef.current = { kind: 'last' }
    ensureInitialLocation()
  }, [messages.length, restoreStateFrom, rowPositionByKey, ensureInitialLocation])

  /**
   * 底部追加新消息 → 用户发送意图强制回底
   *
   * 仅在已首次定位后检测：尾条为本次发送的乐观 user 气泡（status='sending'；
   * 触发器/HTTP 注入的 user 气泡是权威消息 status='completed'，得以区分）=
   * 回底意图，强制钉底并恢复跟随——此前翻历史的位置不保留，与主流聊天应用
   * 一致。普通追加（流式/权威消息）由 followOutput 承载，此处不动作。
   */
  useEffect(() => {
    if (initialScrollDone.current && messages.length > lastMessageCount.current) {
      const lastMessage = messages[messages.length - 1]
      const isUserSend =
        lastMessage?.role === 'user' && lastMessage?.status === 'sending'
      if (isUserSend) {
        isFollowingBottom.current = true
        scrollToBottomAnimRef.current = false
        setShowScrollToBottom(false)
        armLastLocation('auto')
      }
    }
    lastMessageCount.current = messages.length
  }, [messages, armLastLocation])

  /** 流式结束后钉底一次（跟随判定放定时器内：收尾窗口内用户上移则放行其位置） */
  useEffect(() => {
    if (prevGenerating.current && !isGenerating && isFollowingBottom.current) {
      const timer = setTimeout(() => {
        if (!segmentSwapHoldRef.current && isFollowingBottom.current) {
          armLastLocation('auto')
        }
      }, 300)
      prevGenerating.current = isGenerating
      return () => clearTimeout(timer)
    }
    prevGenerating.current = isGenerating
  }, [isGenerating, armLastLocation])

  /**
   * 定位跳转消息：滚动到目标消息并短暂高亮。
   *
   * 触发条件（缺一不可）：
   * - 有 jumpTarget（Sidebar 消息命中点击写入 uiStore）；
   * - 目标 sequence 已在当前已加载消息中且落在渲染行内（未加载 → 由上层
   *   hasMore 翻页拉取后再次进入本 effect，不消费）；
   * - 定位即翻历史意图：跟随态置否，避免流式/内容变化把视图拉回。
   *
   * 目标在挂载窗口外由库 scrollToIndex 原生承载（窗口化下行按需挂载后定位，
   * 与旧全量挂载的 DOM 查询定位等价）；压缩段成员行经 memberIndex 归属段卡行。
   */
  useEffect(() => {
    if (!jumpTarget || !jumpMessageId) return
    const rowKey = memberIndexRef.current.get(jumpMessageId)
    const pos = rowKey ? rowPositionByKey(rowKey) : -1
    if (pos < 0) return
    // 停止跟随底部：定位是用户意图，后续内容变化不得把视图拉回底部
    isFollowingBottom.current = false
    jumpIntentRef.current = { abs: pos }
    jumpDoneRef.current = false
    jumpAttemptsRef.current = 0
    ensureJumpLocation()
    // 高亮标记：CSS 过渡淡出，不需要 JS 定时移除
    setHighlightedMessageId(jumpMessageId)
    // 消费完成：一次性跳转目标已定位，清除避免 Tab 来回切换重复定位
    onJumpConsumed?.()
  }, [jumpTarget, jumpMessageId, onJumpConsumed, rowPositionByKey, ensureJumpLocation])

  /**
   * 组件卸载时缓存当前滚动定位点（供下次切换回来恢复）
   *
   * 读 rangeChanged/getState 实时记录的 ref（快照 + 视口首行锚点 + 距底距离），
   * 而不读 DOM：切 Tab 卸载时 React 先清空消息 DOM（scrollHeight/scrollTop 归 0），
   * 再跑 cleanup，此时读 DOM 全是垃圾值。距底距离经 atBottomStateChange 维护，
   * 初值 0 恰是合法语义"钉在底部"——消息未加载就切走（从未定位/滚动）落缓存 0，
   * 重进恢复即钉底，不会把 0 当成"顶部"。
   */
  useEffect(() => {
    return () => {
      // 首定位/跳转重试链随卸载终止（组件实例私有，跨实例定时器不串扰）
      if (initialLocationTimerRef.current !== null) {
        window.clearTimeout(initialLocationTimerRef.current)
        initialLocationTimerRef.current = null
      }
      if (jumpTimerRef.current !== null) {
        window.clearTimeout(jumpTimerRef.current)
        jumpTimerRef.current = null
      }
      if (lastTimerRef.current !== null) {
        window.clearTimeout(lastTimerRef.current)
        lastTimerRef.current = null
      }
      if (tabId) {
        scrollRestoreCache.set(tabId, {
          snapshot: snapshotRef.current,
          anchorId: lastScrollAnchorRef.current?.id ?? null,
          distanceFromBottom: lastDistanceFromBottomRef.current,
        })
      }
    }
  }, [tabId])

  /** 切换会话时重置初始滚动标记 */
  useEffect(() => {
    if (lastMessageCount.current === 0) {
      initialScrollDone.current = false
    }
  }, [tabId])

  /** 空状态 / 加载中 / 加载失败态渲染（hooks 全部在上方声明完毕） */
  // data-chat-flow-region：消息流区边界标记（ContextUsageIndicator 等输入区
  // 浮窗据此夹紧定位——浮窗只落在消息流区内）。四个渲染态根节点同标记。
  if (messages.length === 0) {
    // X1-F1：当前管道加载失败时渲染错误态而非欢迎空态——空态会让用户误以为
    // 消息丢失；错误提示 + 重新加载按钮给用户可见反馈与手动自愈入口。
    if (activePipelineLoadError) {
      return (
        <div
          className={`flex flex-1 items-center justify-center ${className}`}
          data-testid="message-list-load-error"
          data-chat-flow-region=""
        >
          <div className="text-muted-foreground text-center">
            <AlertCircle className="mx-auto mb-3 h-12 w-12 opacity-50" />
            <p>消息加载失败</p>
            <p className="mt-1 text-xs">网络异常或服务暂不可用，消息并未丢失</p>
            <button
              type="button"
              onClick={handleRetryLoad}
              data-testid="message-list-retry-load"
              className="mt-4 inline-flex items-center gap-1.5 rounded-md border px-4 py-1.5 text-sm transition-colors hover:bg-muted"
            >
              <RefreshCw className="h-icon-sm w-icon-sm" />
              重新加载
            </button>
          </div>
        </div>
      )
    }
    // 首屏消息 GET 进行中（会话切换/子 Tab 首载）：骨架占位而非空态文案——
    // 空 ≠ 加载（OBS-R258-1 四态约定），「开始新的对话」只在确认无消息后出现
    if (activePipelineInitialLoading || tabMessagesLoading) {
      return (
        <div
          className={cn('flex flex-1 flex-col', className)}
          data-testid="message-list-initial-loading"
          data-chat-flow-region=""
        >
          <div className="mx-auto w-full max-w-[var(--chat-content-max-w)] space-y-4 px-4 py-6">
            {['w-[80%]', 'w-[60%]', 'w-[72%]', 'w-[48%]'].map((widthClass, i) => (
              <div
                key={i}
                className={cn(
                  'bg-muted animate-pulse rounded-lg px-4 py-3',
                  widthClass,
                  i % 2 === 1 && 'ml-auto',
                )}
              />
            ))}
          </div>
        </div>
      )
    }
    return (
      <div
        className={`flex flex-1 items-center justify-center ${className}`}
        data-testid="message-list-empty"
        data-chat-flow-region=""
      >
        <div className="text-muted-foreground text-center">
          <div className="mb-4 text-4xl">{'\uD83D\uDCAC'}</div>
          <p>开始新的对话</p>
          <p className="mt-1 text-sm">发送消息开始与 AI 助手交流</p>
        </div>
      </div>
    )
  }

  return (
    <div className={cn('relative flex min-h-0 flex-col', className)} data-chat-flow-region="">
      <Virtuoso
        ref={virtuosoRef}
        // scroller 根元素：自定义 props 覆盖库硬编码 testid（实测 4.18.25 展开
        // 序在后）；overflow-anchor:none = 禁 CSS 滚动锚定，prepend 补偿单一
        // 源在库内 firstItemIndex（二选一裁定，见 design.md §四/§七）
        className="min-h-0 w-full flex-1 [overflow-anchor:none]"
        data-testid="message-list"
        data={rows}
        firstItemIndex={firstItemIndex}
        restoreStateFrom={restoreStateFrom}
        computeItemKey={computeItemKey}
        itemContent={itemContent}
        components={components}
        followOutput={followOutput}
        atBottomThreshold={FOLLOW_RESTORE_DISTANCE_PX}
        atBottomStateChange={handleAtBottomChange}
        rangeChanged={handleRangeChanged}
        totalListHeightChanged={handleTotalListHeightChanged}
        increaseViewportBy={{ top: OVERSCAN_PX, bottom: OVERSCAN_PX }}
        scrollerRef={attachScrollerRef}
      />

      {/* 「回到底部」浮钮（成熟配方B，全端通用）：跟随暂停且已离开底部阈值区
          时出现，点按平滑回底并恢复跟随。纯图标圆形小浮钮（标准聊天位），悬浮
          于滚动容器右下角不参与文档流；无障碍名 aria-label 承载。 */}
      {showScrollToBottom && (
        <button
          type="button"
          onClick={handleScrollToBottom}
          aria-label="回到底部"
          title="回到底部"
          className="bg-background/95 text-muted-foreground hover:bg-muted hover:text-foreground absolute bottom-3 right-3 z-10 flex h-9 w-9 items-center justify-center rounded-full border shadow-md backdrop-blur transition-colors"
          data-testid="message-list-scroll-to-bottom"
        >
          <ChevronDown className="h-icon-md w-icon-md" />
        </button>
      )}
    </div>
  )
}
