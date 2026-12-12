/**
 * 消息行元素缓存（FE-3 流式帧零重建）
 *
 * 流式期间 store 每帧只换「正在流式的那条消息」的对象，其余行渲染因子全部
 * 原样——按「消息对象身份 + 行上下文」复用上一帧的 React 元素：引用相等的
 * 元素让 React 直接跳过整棵子树的 reconcile（比 MessageItem 的 memo 浅比较
 * 更早退出，行包装 div 也不再重建），每帧行级工作量从 O(行数) 降到
 * O(变化行数)。
 *
 * 上下文快照由钩子内部按字段去重：任一字段变化才换新对象，字段全等的帧沿用
 * 上一帧快照——缓存条目对 ctx 按引用比对，逐帧新建字面量的调用方也能命中。
 * 纯机制不放 MessageList.tsx（该文件体量约束，新纯逻辑进相邻小文件）。
 */
import { useRef, type ReactNode } from 'react'
import type { Message } from '@/types/models'

/** 行元素依赖的上下文因子全集：任一取值变化，全部缓存行失效（下一帧重建一次） */
export interface MessageRowContext {
  isGenerating: boolean
  searchQuery?: string
  taskId?: string
  onEdit?: (messageId: string, newContent: string) => Promise<void> | void
  onRegenerate?: () => void
  onRollbackTo?: (userMessageId: string) => void
  /** 定位跳转高亮中的消息 id（命中行重建，其余行复用不受影响） */
  highlightedMessageId: string | null
  activePipelineId: string | null
}

/** 普通消息行的缓存条目：键因子之外再加段切换锚点（值参与 MessageItem props） */
export interface PlainRowCacheEntry {
  ctx: MessageRowContext
  isLast: boolean
  isHighlighted: boolean
  anchorBaseSeq: number | null
  row: ReactNode
}

/** 压缩段行的缓存条目：段成员消息逐一同一（成员身份变化即重建） */
export interface CompressionRowCacheEntry {
  ctx: MessageRowContext
  blocks: Message[]
  row: ReactNode
}

export interface MessageRowCache {
  /** 字段全等的帧共用同一快照对象（钩子内部按字段去重） */
  ctx: MessageRowContext
  /** 普通行缓存：键 = 消息对象身份（消息不可变，弱引用随消息对象消亡） */
  plain: WeakMap<Message, PlainRowCacheEntry>
  /** 压缩段行缓存：键 = 段 id（段数量小且有界，随列表卸载重置） */
  compression: Map<string, CompressionRowCacheEntry>
}

/** 上下文快照字段全集（与 MessageRowContext 同源；任一字段 Object.is 变化即换新快照） */
const CTX_FIELDS = [
  'isGenerating',
  'searchQuery',
  'taskId',
  'onEdit',
  'onRegenerate',
  'onRollbackTo',
  'highlightedMessageId',
  'activePipelineId',
] as const satisfies readonly (keyof MessageRowContext)[]

function sameCtx(a: MessageRowContext, b: MessageRowContext): boolean {
  return CTX_FIELDS.every((key) => Object.is(a[key], b[key]))
}

/**
 * 惰性初始化两个缓存容器（React 19 useRef 需显式初值，免每帧空分配用懒初始化）。
 * ctx 按字段去重后返回：字段全等的帧拿到同一对象引用，缓存条目因此可命中；
 * 调用方逐帧新建对象字面量也安全（无需自行 useMemo）。
 */
export function useMessageRowCache(candidate: MessageRowContext): MessageRowCache {
  const plainRef = useRef<WeakMap<Message, PlainRowCacheEntry> | null>(null)
  if (plainRef.current === null) plainRef.current = new WeakMap()
  const compressionRef = useRef<Map<string, CompressionRowCacheEntry> | null>(null)
  if (compressionRef.current === null) compressionRef.current = new Map()
  const ctxRef = useRef<MessageRowContext | null>(null)
  let ctx = ctxRef.current
  if (ctx === null || !sameCtx(ctx, candidate)) {
    ctx = candidate
    ctxRef.current = candidate
  }
  return { ctx, plain: plainRef.current, compression: compressionRef.current }
}

/** 段成员逐一同一（压缩块消息对象不可变，身份相等即内容相等） */
export function sameBlockMembers(a: Message[], b: Message[]): boolean {
  if (a === b) return true
  if (a.length !== b.length) return false
  for (let i = 0; i < a.length; i++) {
    if (a[i] !== b[i]) return false
  }
  return true
}
