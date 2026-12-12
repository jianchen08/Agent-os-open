/**
 * 管道消息持久化：裁剪规则 + 分键落盘计划（纯函数 + 每存储实例一份的计划器，
 * 自 pipelineMessageStore 抽出——冻结巨型文件只许缩小不许增长，批次F门禁）。
 *
 * 仅影响落盘数据，内存中的 messagesByPipeline 不受影响；
 * 被淘汰管道刷新后由 API 冷启动重新加载。
 */
import { compareMessages } from '@/utils/messageOrder'
import type { PipelineMessageState, PipelineMeta } from './pipelineMessageState'
import type { Message } from '@/types/models'
import type { PartitionPlan, PartitionStrategy } from '@/utils/indexedDbStorage'
import type { StorageValue } from 'zustand/middleware'

/**
 * 每个管道持久化的最大消息条数（IndexedDB 容量充裕，250 给单会话充足历史缓存）。
 * 内存上限 MAX_MESSAGES_PER_PIPELINE_IN_MEMORY=20000（pipelineMessageMerge.ts）
 * 始终 ≥ 此值，避免「内存裁掉但还想落盘」的矛盾。
 */
const PERSIST_MAX_MESSAGES_PER_PIPELINE = 250

/**
 * 持久化数据的总体积上限（100 MB）。
 * IndexedDB 容量充裕，但仍需上限防止无限增长吃满用户磁盘。
 * 超过时按 LRU 淘汰最不活跃的管道（见 trimMessagesForPersistence），内存数据不动，
 * 被淘汰管道刷新后从 API 重载。
 */
const PERSIST_MAX_TOTAL_BYTES = 100 * 1024 * 1024

/** 导出供测试断言用（生产代码不应依赖具体数值） */
export const _PERSIST_LIMITS = {
  maxMessagesPerPipeline: PERSIST_MAX_MESSAGES_PER_PIPELINE,
  maxTotalBytes: PERSIST_MAX_TOTAL_BYTES,
} as const

/** 单管道落盘裁剪：按 sequence 升序后取最近 N 条（内存中的原数组不动） */
function trimPipelineMessages(msgs: Message[]): Message[] {
  const sorted = [...msgs].sort(compareMessages)
  return sorted.length > PERSIST_MAX_MESSAGES_PER_PIPELINE
    ? sorted.slice(-PERSIST_MAX_MESSAGES_PER_PIPELINE)
    : sorted
}

/**
 * 持久化快照 v2 去重（FE-7；WP-B C14）：msg.content 与其文本 part.content 在
 * 内存里是同一字符串（mapBackendMessageToMessage 构造保证），v1 快照序列化时
 * 各写一份。v2 落盘时 content 非空且与某文本 part 内容相同的消息只落 part 一份
 * （message.content 置 null——编码器独占哨兵，与「真 content 为空」零歧义），
 * 读回时从文本 part 还原——值与共享引用语义都保持（JS 字符串赋值天然共享）。
 * 分信封 v 标记判版本：v1 裸数组形态读路径不变。
 */
type DedupedMessage = Omit<Message, 'content'> & { content: string | null }

function hasDuplicateTextPartContent(m: Message): boolean {
  return (
    typeof m.content === 'string' &&
    m.content !== '' &&
    Array.isArray(m.parts) &&
    m.parts.some((p) => p.type === 'text' && p.content === m.content)
  )
}

/** 落盘形态：content 与文本 part 重复的消息置 null（part 上留唯一一份） */
function dedupeMessageContent(m: Message): DedupedMessage {
  return hasDuplicateTextPartContent(m) ? { ...m, content: null } : m
}

/** 读回形态：null content 从文本 part 还原（哨兵由编码侧构造，无歧义） */
function restoreMessageContent(m: DedupedMessage): Message {
  if (m.content !== null) return { ...m, content: m.content }
  const textPart = Array.isArray(m.parts) ? m.parts.find((p) => p.type === 'text') : undefined
  return { ...m, content: textPart ? textPart.content : '' }
}

/**
 * 获取管道最近活跃时间：取该管道最新一条消息的 timestamp。
 * 无消息或无时间戳返回 0（视为最不活跃，优先淘汰）。
 */
function pipelineLastActiveAt(msgs: Message[]): number {
  let latest = 0
  for (const m of msgs) {
    const t = new Date(m.timestamp).getTime()
    if (!Number.isNaN(t) && t > latest) latest = t
  }
  return latest
}

/** LRU 淘汰的输入：一条非空管道的落盘体积与最近活跃时间（按状态键序排列） */
interface PipelineEntry {
  pid: string
  /** 落盘消息数组的 JSON 字符数 */
  size: number
  lastActiveAt: number
}

/**
 * LRU 淘汰决策（全量重算与分键脏写共用的唯一实现）：
 * 1. 体积未超 PERSIST_MAX_TOTAL_BYTES → 全留（保持传入顺序）；
 * 2. 超限 → 活跃管道强制殿后，其余按最近活跃时间升序；从最活跃开始装填——
 *    活跃管道无论体积都保留，其余管道加入后若导致超限即淘汰。
 */
function selectKeptEntries<E extends PipelineEntry>(
  entries: ReadonlyArray<E>,
  activePipelineId: string | null,
): E[] {
  let total = 0
  for (const entry of entries) total += entry.size
  if (total <= PERSIST_MAX_TOTAL_BYTES) return [...entries]

  const ranked = [...entries].sort((a, b) => {
    if (a.pid === activePipelineId) return 1
    if (b.pid === activePipelineId) return -1
    return a.lastActiveAt - b.lastActiveAt
  })

  const kept: E[] = []
  let bytes = 0
  for (let i = ranked.length - 1; i >= 0; i--) {
    const entry = ranked[i]
    if (entry.pid === activePipelineId || bytes + entry.size <= PERSIST_MAX_TOTAL_BYTES) {
      kept.push(entry)
      bytes += entry.size
    }
  }
  return kept
}

/**
 * 持久化前的完整裁剪：先按单管道条数裁剪，再按全局总体积 LRU 淘汰最不活跃管道。
 * 每条管道只序列化一次——该字符串的长度同时充当体积记账。
 */
export function trimMessagesForPersistence(
  messagesByPipeline: Record<string, Message[]>,
  activePipelineId: string | null,
): Record<string, Message[]> {
  const entries: Array<PipelineEntry & { messages: Message[] }> = []
  for (const [pid, msgs] of Object.entries(messagesByPipeline)) {
    if (!msgs || msgs.length === 0) continue
    const messages = trimPipelineMessages(msgs)
    entries.push({
      pid,
      messages,
      size: JSON.stringify(messages).length,
      lastActiveAt: pipelineLastActiveAt(messages),
    })
  }
  const result: Record<string, Message[]> = {}
  for (const entry of selectKeptEntries(entries, activePipelineId)) result[entry.pid] = entry.messages
  return result
}

/** 持久化快照形态：partialize 落盘的数据域全集（运行时态一律不落盘）。 */
export type PipelineMessagePersistedSnapshot = Pick<
  PipelineMessageState,
  | 'messagesByPipeline'
  | 'pipelines'
  | 'pipelineSessionMap'
  | 'activePipelineId'
  | 'topCursorsByPipeline'
  | 'bottomCursorsByPipeline'
  | 'hasMoreOlderByPipeline'
>

/** 一个管道的落盘内容：裁剪后的消息 + 该管道的元数据 */
interface PipelinePartition {
  pid: string
  messages: Message[]
  /** 只含状态里存在的键（与按保留管道集挑选键同形） */
  meta: Record<string, unknown>
}

/** 单管道元数据投影：五个数据域里属于该管道的条目，状态里没有的键不出现 */
function projectMeta(state: PipelineMessageState, pid: string): Record<string, unknown> {
  const meta: Record<string, unknown> = {}
  const put = (field: string, rec: Record<string, unknown> | undefined): void => {
    if (rec && Object.prototype.hasOwnProperty.call(rec, pid)) meta[field] = rec[pid]
  }
  put('pipeline', state.pipelines)
  put('sessionId', state.pipelineSessionMap)
  put('topCursor', state.topCursorsByPipeline)
  put('bottomCursor', state.bottomCursorsByPipeline)
  put('hasMoreOlder', state.hasMoreOlderByPipeline)
  return meta
}

/** 分区 → 快照：消息与元数据按管道归位，元数据只补回分区里存在的键 */
function assembleSnapshot(
  partitions: ReadonlyArray<PipelinePartition>,
  activePipelineId: string | null,
): PipelineMessagePersistedSnapshot {
  const snapshot: PipelineMessagePersistedSnapshot = {
    messagesByPipeline: {},
    pipelines: {},
    pipelineSessionMap: {},
    activePipelineId,
    topCursorsByPipeline: {},
    bottomCursorsByPipeline: {},
    hasMoreOlderByPipeline: {},
  }
  for (const { pid, messages, meta } of partitions) {
    snapshot.messagesByPipeline[pid] = messages
    if ('pipeline' in meta) snapshot.pipelines[pid] = meta.pipeline as PipelineMeta
    if ('sessionId' in meta) snapshot.pipelineSessionMap[pid] = meta.sessionId as string
    if ('topCursor' in meta) snapshot.topCursorsByPipeline[pid] = meta.topCursor as number
    if ('bottomCursor' in meta) snapshot.bottomCursorsByPipeline[pid] = meta.bottomCursor as number
    if ('hasMoreOlder' in meta) snapshot.hasMoreOlderByPipeline[pid] = meta.hasMoreOlder as boolean
  }
  return snapshot
}

/**
 * 全量重算快照（单键形态的等价物，分键落盘的对照基准）：按条数 + 总体积 LRU
 * 裁剪出保留的管道集合，再统一应用于消息/元数据/游标，保证保留集一致性；
 * 运行时状态不进快照。
 */
export function buildPersistedSnapshot(state: PipelineMessageState): PipelineMessagePersistedSnapshot {
  const keptMessages = trimMessagesForPersistence(state.messagesByPipeline, state.activePipelineId)
  return assembleSnapshot(
    Object.entries(keptMessages).map(([pid, messages]) => ({ pid, messages, meta: projectMeta(state, pid) })),
    state.activePipelineId,
  )
}

// ── 分区按需读回（FE-9） ──────────────────────────────────────────────

/** 分区读回的解析产物：消息（v2 null content 已还原）+ 该管道的落盘元数据 */
export interface HydratedPartition {
  messages: Message[]
  meta: {
    pipeline?: PipelineMeta
    sessionId?: string
    topCursor?: number
    bottomCursor?: number
    hasMoreOlder?: boolean
  }
}

/**
 * 分区信封解析（按需水合读盘专用）：与 assemble 的分区读回同语义——v2 的
 * null content（去重哨兵）从文本 part 还原，v1 直通；messages 非数组的损坏
 * 信封返回 null（调用方按缺失处理，解除 parked 由 API 冷启动兜底）。
 */
export function parsePipelinePartitionEnvelope(raw: unknown): HydratedPartition | null {
  const envelope = (raw ?? {}) as Partial<PartitionEnvelope>
  if (!Array.isArray(envelope.messages)) return null
  const messages =
    envelope.v === 2
      ? (envelope.messages as DedupedMessage[]).map(restoreMessageContent)
      : (envelope.messages as Message[])
  const source = (envelope.meta ?? {}) as Record<string, unknown>
  const meta: HydratedPartition['meta'] = {}
  if ('pipeline' in source) meta.pipeline = source.pipeline as PipelineMeta
  if ('sessionId' in source) meta.sessionId = source.sessionId as string
  if ('topCursor' in source) meta.topCursor = source.topCursor as number
  if ('bottomCursor' in source) meta.bottomCursor = source.bottomCursor as number
  if ('hasMoreOlder' in source) meta.hasMoreOlder = source.hasMoreOlder as boolean
  return { messages, meta }
}

// ── 分键落盘 ──────────────────────────────────────────────────────────

/** 分区信封：size 是 messages 原文的 JSON 字符数（体积记账口径）；v=2 时
 * messages 为 content 去重形态（读回经 restoreMessageContent 还原） */
interface PartitionEnvelope {
  size: number
  v?: 2
  messages: Message[]
  meta: Record<string, unknown>
}

/** 清单：提交指针——版本、活跃管道、分区 id 列表 */
interface Manifest {
  version?: number
  activePipelineId: string | null
  pids: string[]
}

/** 分区基线：落盘时依据的状态切片身份 + 落盘时的体积与活跃时间 */
interface PartitionBaseline {
  tokens: unknown[]
  size: number
  lastActiveAt: number
}

const parseManifest = (raw: unknown): Partial<Manifest> => (raw ?? {}) as Partial<Manifest>

const readPartitionIds = (raw: unknown): string[] => {
  const pids = parseManifest(raw).pids
  return Array.isArray(pids) ? pids.filter((pid): pid is string => typeof pid === 'string') : []
}

const sameTokens = (a: readonly unknown[], b: readonly unknown[]): boolean =>
  a.length === b.length && a.every((value, i) => value === b[i])

const sameOrder = (a: readonly string[], b: readonly string[]): boolean =>
  a.length === b.length && a.every((pid, i) => pid === b[i])

/** 判脏依据的 6 个状态切片：消息数组引用 + 5 个元数据值 */
const tokensOf = (state: PipelineMessageState, pid: string): unknown[] => [
  state.messagesByPipeline?.[pid],
  state.pipelines?.[pid],
  state.pipelineSessionMap?.[pid],
  state.topCursorsByPipeline?.[pid],
  state.bottomCursorsByPipeline?.[pid],
  state.hasMoreOlderByPipeline?.[pid],
]

/**
 * 管道消息的分键策略（每存储实例一份）：一条管道一个分区，清单只记版本 / 活跃
 * 管道 / 分区 id 列表。flush 时只序列化并写出有变更的分区；未变更管道的体积与
 * 活跃时间沿用其分区落盘时的记账。
 *
 * 判脏依据是状态切片按不可变更新：某管道的消息数组引用与 5 个元数据值都没变，
 * 即该分区内容没变。原地修改状态对象（未经 set() 换新引用）不在检测范围内。
 */
export function createPipelinePartitionStrategy(): PartitionStrategy<PipelineMessageState> {
  let baseline = new Map<string, PartitionBaseline>()
  /** 已落盘清单列出的分区 id */
  let listed: readonly string[] = []
  /** 清单列出且确实读到的分区 id——盘上已有、未变则不必重写 */
  let loaded: ReadonlySet<string> = new Set()
  /** 已落盘清单的版本与活跃管道；null = 盘上无清单 */
  let head: Pick<Manifest, 'version' | 'activePipelineId'> | null = null

  /** 分区序列化：消息数组在本轮的唯一一次序列化，其字符数即体积；v2 去重
   * （content 与文本 part 重复的只落 part 一份，读回还原） */
  function serialize(state: PipelineMessageState, pid: string, msgs: Message[]) {
    const trimmed = trimPipelineMessages(msgs)
    const messages = trimmed.map(dedupeMessageContent)
    const messagesJson = JSON.stringify(messages)
    return {
      text: `{"size":${messagesJson.length},"v":2,"messages":${messagesJson},"meta":${JSON.stringify(projectMeta(state, pid))}}`,
      size: messagesJson.length,
      lastActiveAt: pipelineLastActiveAt(trimmed),
    }
  }

  function plan(value: StorageValue<PipelineMessageState>): PartitionPlan {
    const state = value.state
    const messagesByPipeline = state.messagesByPipeline
    // FE-9：只存盘（diskOnly）管道集合——分区在盘面上「只读」，直到重新水合解除
    const parked = state.diskOnlyPids ?? {}
    const next = new Map<string, PartitionBaseline>()
    const fresh = new Map<string, string>()
    const entries: PipelineEntry[] = []
    for (const [pid, msgs] of Object.entries(messagesByPipeline)) {
      if (!msgs || msgs.length === 0) continue
      // 初审洞1：parked 管道水合窗口内「在堆且仍 parked」的活存写不得序列化——
      // 否则只含活存的残缺数组会覆盖盘上完整分区；解除 parked 后 tokens 变化
      // 自然触发一次完整重写
      if (parked[pid]) continue
      const tokens = tokensOf(state, pid)
      const known = baseline.get(pid)
      if (known !== undefined && sameTokens(known.tokens, tokens)) {
        next.set(pid, known)
        entries.push({ pid, size: known.size, lastActiveAt: known.lastActiveAt })
        continue
      }
      const built = serialize(state, pid, msgs)
      const entry = { pid, size: built.size, lastActiveAt: built.lastActiveAt }
      fresh.set(pid, built.text)
      next.set(pid, { tokens, size: built.size, lastActiveAt: built.lastActiveAt })
      entries.push(entry)
    }
    // 初审洞2：parked 管道按已知基线参与体积记账与清单——不在 entries/清单里的话，
    // 首轮 flush 后 `listed` 便失去它，解除 parked（删会话）时 deletes 推不出该
    // 分区，盘面留下永久孤儿。无基线（盘面状态未知）按零体积登记，只保清单。
    for (const pid of Object.keys(parked)) {
      if (next.has(pid)) continue
      const known = baseline.get(pid)
      next.set(pid, known ?? { tokens: [], size: 0, lastActiveAt: 0 })
      entries.push({ pid, size: known?.size ?? 0, lastActiveAt: known?.lastActiveAt ?? 0 })
    }

    const kept = selectKeptEntries(entries, state.activePipelineId)
    const keptPids = new Set(kept.map((entry) => entry.pid))
    const writes: Array<{ id: string; text: string }> = []
    for (const { pid } of entries) {
      if (!keptPids.has(pid)) continue
      // 本轮已序列化的直接写；未变但盘上没有的（被淘汰后重新入选 / 读不到）现补一次。
      // parked 管道（含「在堆仍 parked」的水合窗口）没有可序列化面，恒不写。
      const msgs = messagesByPipeline[pid]
      const text = fresh.get(pid)
        ?? (msgs && !parked[pid] ? (loaded.has(pid) ? null : serialize(state, pid, msgs).text) : null)
      if (text !== null) writes.push({ id: pid, text })
    }

    // 清单里的分区顺序 = 保留集的装填顺序，与单键快照里 messagesByPipeline 的键序同源：
    // rehydrate 后它就是状态键序，参与后续超限裁决里活跃时间并列时的取舍，不能丢。
    // parked 管道经上方基线携带仍在 entries/保留集里，清单不摘除（洞2）。
    const pids = kept.map((entry) => entry.pid)
    // 删除面：不保留、且已解除 parked（删会话 / 重新水合改道）的分区照常清理
    const deletesPlan = listed.filter((pid) => !keptPids.has(pid) && !parked[pid])
    const headChanged =
      head === null ||
      head.version !== value.version ||
      head.activePipelineId !== state.activePipelineId ||
      !sameOrder(listed, pids)
    const plan: PartitionPlan = {
      head: headChanged
        ? JSON.stringify({ version: value.version, activePipelineId: state.activePipelineId, pids })
        : null,
      writes,
      deletes: deletesPlan,
    }
    // 基线提交：本轮已按当前状态定稿（落盘层的写循环串行，下一轮 flush 必在本轮写完之后）
    baseline = next
    listed = pids
    loaded = keptPids
    if (headChanged) head = { version: value.version, activePipelineId: state.activePipelineId }
    return plan
  }

  return {
    readPartitionIds,
    /** 读路径：分区归位成快照，并把读到的内容登记为已落盘基线 */
    assemble: (raw, parts) => {
      const manifest = parseManifest(raw)
      const partitions: PipelinePartition[] = []
      const sizes = new Map<string, number | null>()
      for (const { id, data } of parts) {
        const envelope = (data ?? {}) as Partial<PartitionEnvelope>
        if (!Array.isArray(envelope.messages)) continue
        // v2 分区：null content（去重哨兵）在读回时从文本 part 还原（v1 直通）
        const messages =
          envelope.v === 2
            ? (envelope.messages as DedupedMessage[]).map(restoreMessageContent)
            : envelope.messages
        partitions.push({ pid: id, messages, meta: envelope.meta ?? {} })
        // 信封里的体积不是合法字符数 → 留空，该分区下次 flush 必重写
        sizes.set(
          id,
          typeof envelope.size === 'number' && Number.isFinite(envelope.size) && envelope.size >= 0
            ? envelope.size
            : null,
        )
      }
      const activePipelineId = typeof manifest.activePipelineId === 'string' ? manifest.activePipelineId : null
      const snapshot = assembleSnapshot(partitions, activePipelineId)
      const seeded = new Map<string, PartitionBaseline>()
      for (const { pid, messages } of partitions) {
        const size = sizes.get(pid) ?? null
        seeded.set(pid, {
          tokens: size === null ? [] : tokensOf(snapshot as unknown as PipelineMessageState, pid),
          size: size ?? 0,
          lastActiveAt: pipelineLastActiveAt(messages),
        })
      }
      const version = typeof manifest.version === 'number' ? manifest.version : undefined
      baseline = seeded
      listed = readPartitionIds(raw)
      loaded = new Set(partitions.map((partition) => partition.pid))
      head = { version, activePipelineId }
      return { state: snapshot as unknown as PipelineMessageState, version }
    },
    plan,
    /** removeItem 之后调用：盘上已无本 store 的数据，基线从空开始 */
    reset: () => {
      baseline = new Map()
      listed = []
      loaded = new Set()
      head = null
    },
  }
}
