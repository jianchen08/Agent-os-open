/**
 * 管道消息持久化裁剪语义的基准件（测试共用，生产码不引用）。
 *
 * - legacySnapshot：改动前 pipelineMessagePersistence.ts 裁剪逻辑的逐字冻结副本
 *   （来源 commit 9a4eafb1f），只读不改——生产实现在任何状态上都必须与它逐字段一致。
 * - 夹具：四组有区分度的输入（未超限 / 单管道超 250 条 / 总量超 100MB /
 *   活跃时间并列的键序对照），特征测试固化期望与新布局的等价性测试共用同一份。
 */
import { _PERSIST_LIMITS } from '@/stores/pipelineMessagePersistence'
import { PIPELINE_MESSAGE_ACCOUNT_RESET } from '@/stores/pipelineMessageState'
import { compareMessages } from '@/utils/messageOrder'
import type { PipelineMessageState, PipelineMeta } from '@/stores/pipelineMessageState'
import type { Message } from '@/types/models'

/** 单字符消息体的 JSON 体积远小于上限，大夹具用 40MB 级内容把总量顶过 100MB */
export const MB = 1024 * 1024

/** JSON 往返后的值（落盘再读回的等价性比较面：undefined 字段与键序之外的差异都会显形） */
export type Json = null | boolean | number | string | Json[] | { [key: string]: Json }

export const json = (value: unknown): Json => JSON.parse(JSON.stringify(value)) as Json

// ── 基准实现（冻结副本，只读） ─────────────────────────────────────────

function legacyTrimByCount(mp: Record<string, Message[]>): Record<string, Message[]> {
  const result: Record<string, Message[]> = {}
  for (const [pipelineId, msgs] of Object.entries(mp)) {
    if (!msgs || msgs.length === 0) continue
    const sorted = [...msgs].sort(compareMessages)
    result[pipelineId] =
      sorted.length > _PERSIST_LIMITS.maxMessagesPerPipeline
        ? sorted.slice(-_PERSIST_LIMITS.maxMessagesPerPipeline)
        : sorted
  }
  return result
}

function legacyEstimateBytes(mp: Record<string, Message[]>): number {
  let total = 0
  for (const msgs of Object.values(mp)) {
    if (!msgs || msgs.length === 0) continue
    total += JSON.stringify(msgs).length
  }
  return total
}

function legacyLastActiveAt(msgs: Message[] | undefined): number {
  if (!msgs || msgs.length === 0) return 0
  let latest = 0
  for (const m of msgs) {
    const t = new Date(m.timestamp).getTime()
    if (!Number.isNaN(t) && t > latest) latest = t
  }
  return latest
}

function legacyTrim(mp: Record<string, Message[]>, activePipelineId: string | null) {
  const maxTotal = _PERSIST_LIMITS.maxTotalBytes
  const byCount = legacyTrimByCount(mp)
  if (legacyEstimateBytes(byCount) <= maxTotal) return byCount
  const ranked = Object.entries(byCount).sort((a, b) => {
    if (a[0] === activePipelineId) return 1
    if (b[0] === activePipelineId) return -1
    return legacyLastActiveAt(a[1]) - legacyLastActiveAt(b[1])
  })
  const kept: Record<string, Message[]> = {}
  let bytes = 0
  for (let i = ranked.length - 1; i >= 0; i--) {
    const [pid, msgs] = ranked[i]
    const size = JSON.stringify(msgs).length
    if (pid === activePipelineId || bytes + size <= maxTotal) {
      kept[pid] = msgs
      bytes += size
    }
  }
  return kept
}

/** 改动前 buildPersistedSnapshot 的冻结副本（7 个数据域 + 按保留集过滤元数据） */
export function legacySnapshot(state: PipelineMessageState) {
  const keptMessages = legacyTrim(state.messagesByPipeline, state.activePipelineId)
  const keptPids = new Set(Object.keys(keptMessages))
  const pickByKey = <V>(rec: Record<string, V> | undefined): Record<string, V> => {
    if (!rec) return {}
    const out: Record<string, V> = {}
    for (const [k, v] of Object.entries(rec)) {
      if (keptPids.has(k)) out[k] = v
    }
    return out
  }
  return {
    messagesByPipeline: keptMessages,
    pipelines: pickByKey(state.pipelines),
    pipelineSessionMap: pickByKey(state.pipelineSessionMap),
    activePipelineId: state.activePipelineId,
    topCursorsByPipeline: pickByKey(state.topCursorsByPipeline),
    bottomCursorsByPipeline: pickByKey(state.bottomCursorsByPipeline),
    hasMoreOlderByPipeline: pickByKey(state.hasMoreOlderByPipeline),
  }
}
// ── 夹具 ──────────────────────────────────────────────────────────────

/** 秒级时间戳（确定性；夹具内唯一即可） */
export const T = (second: number) => `2026-03-01T00:00:${String(second % 60).padStart(2, '0')}Z`

export function msg(id: string, over: Partial<Message> = {}): Message {
  return {
    id,
    sessionId: 'sess-1',
    role: 'assistant',
    content: 'x',
    timestamp: T(0),
    parentId: null,
    status: 'completed',
    ...over,
  } as Message
}

const meta = (pipelineId: string, unreadCount = 0): PipelineMeta => ({
  pipelineId,
  sessionId: 'sess-1',
  level: 1,
  tabId: null,
  agentName: '小汐',
  status: 'idle',
  parentId: null,
  unreadCount,
})

/** 夹具 1（未超限）：乱序输入、无 sequence（timestamp→id 判序）、本地流式暂态、
 *  空管道、无元数据管道、只有元数据没有消息的管道、嵌套 parts / metadata。 */
export function underLimitState(): PipelineMessageState {
  return {
    ...PIPELINE_MESSAGE_ACCOUNT_RESET,
    activePipelineId: 'p-main',
    messagesByPipeline: {
      'p-main': [
        msg('m3', { sequence: 3, timestamp: T(3) }),
        msg('m1', {
          sequence: 1,
          timestamp: T(1),
          role: 'user',
          content: '你好 "引号" \\ 反斜杠 😀 <tag>&amp;</tag> 😀',
        }),
        msg('m2', {
          sequence: 2,
          timestamp: T(2),
          parts: [
            { type: 'thinking', content: '想一想', state: 'done', sequence: 0 },
            { type: 'text', content: '答复', state: 'done', sequence: 1 },
            {
              type: 'tool_call',
              callId: 'c1',
              name: 'bash',
              args: { cmd: 'ls' },
              state: 'done',
              result: 'ok',
              resultData: { rows: [1, 2] },
              sequence: 2,
            },
          ],
          metadata: { model: 'm', nested: { a: [null, true, -0.5] } },
        }),
      ],
      'p-sub': [msg('n-b', { timestamp: T(5) }), msg('n-a', { timestamp: T(5) }), msg('n-c', { timestamp: T(1) })],
      'p-mixed': [
        msg('k10', { sequence: 10, timestamp: T(10) }),
        msg('k2', { sequence: 2, timestamp: T(10) }),
        msg('k-local', { timestamp: T(11), status: 'streaming', content: '部分' }),
      ],
      'p-empty': [],
      'p-nometa': [msg('x1', { sequence: 1, timestamp: T(1) })],
    },
    pipelines: { 'p-main': meta('p-main', 3), 'p-sub': meta('p-sub'), 'p-metaonly': meta('p-metaonly', 7) },
    pipelineSessionMap: { 'p-main': 'sess-1', 'p-sub': 'sess-2', 'p-metaonly': 'sess-3' },
    topCursorsByPipeline: { 'p-main': 1, 'p-sub': 0, 'p-metaonly': 9 },
    bottomCursorsByPipeline: { 'p-main': 3, 'p-sub': 5, 'p-metaonly': 9 },
    hasMoreOlderByPipeline: { 'p-main': true, 'p-sub': false, 'p-metaonly': true },
  } as unknown as PipelineMessageState
}

/** 夹具 2（单管道超 250 条）：300 条乱序输入 + 一条小管道（对照：小管道不受影响） */
export function overCountState(): PipelineMessageState {
  const big: Message[] = []
  for (let i = 300; i >= 1; i--) big.push(msg(`b${String(i).padStart(3, '0')}`, { sequence: i, timestamp: T(i) }))
  return {
    ...PIPELINE_MESSAGE_ACCOUNT_RESET,
    activePipelineId: 'p-big',
    messagesByPipeline: {
      'p-big': big,
      'p-small': [msg('s2', { sequence: 2, timestamp: T(2) }), msg('s1', { sequence: 1, timestamp: T(1) })],
    },
    pipelines: { 'p-big': meta('p-big'), 'p-small': meta('p-small', 1) },
    pipelineSessionMap: { 'p-big': 'sess-big', 'p-small': 'sess-small' },
    topCursorsByPipeline: { 'p-big': 1, 'p-small': 1 },
    bottomCursorsByPipeline: { 'p-big': 300, 'p-small': 2 },
    hasMoreOlderByPipeline: { 'p-big': true, 'p-small': false },
  } as unknown as PipelineMessageState
}

/** 大消息：content 为 repeat 个 'A'（JSON 体积 ≈ repeat + 固定包裹） */
export const bigMsg = (id: string, ts: string, repeat: number): Message => msg(id, { sequence: 1, timestamp: ts, content: 'A'.repeat(repeat) })

/** 夹具 3（总量超 100MB）：4 × 40MB，活跃管道时间旧但体积最大 */
export function overTotalState(): PipelineMessageState {
  return {
    ...PIPELINE_MESSAGE_ACCOUNT_RESET,
    activePipelineId: 'pipe-active',
    messagesByPipeline: {
      'pipe-old': [bigMsg('o1', '2025-01-01T00:00:00Z', 40 * MB)],
      'pipe-mid': [bigMsg('mi1', '2025-06-01T00:00:00Z', 40 * MB)],
      'pipe-new': [bigMsg('n1', '2025-12-01T00:00:00Z', 40 * MB)],
      'pipe-active': [bigMsg('a1', '2025-03-01T00:00:00Z', 40 * MB)],
    },
    pipelineSessionMap: { 'pipe-old': 's', 'pipe-mid': 's', 'pipe-new': 's', 'pipe-active': 's' },
  } as unknown as PipelineMessageState
}

/** 夹具 4（总量超限 + 活跃时间并列）：tie-a / tie-b 同为 34MB 且 timestamp 相同，
 *  fresh 40MB 更新。谁入选取决于状态键序里靠后的那条（稳定排序保留键序，装填
 *  从最活跃开始）——键序是这两个有区分度输入之间的唯一差别。 */
export function overTotalTieState(tieOrder: 'tie-a-first' | 'tie-b-first'): PipelineMessageState {
  const tieAt = '2025-06-01T00:00:00Z'
  const a = [bigMsg('ta', tieAt, 34 * MB)]
  const b = [bigMsg('tb', tieAt, 34 * MB)]
  const fresh = [bigMsg('fr', '2025-12-01T00:00:00Z', 40 * MB)]
  return {
    ...PIPELINE_MESSAGE_ACCOUNT_RESET,
    activePipelineId: null,
    messagesByPipeline:
      tieOrder === 'tie-a-first' ? { 'tie-a': a, 'tie-b': b, fresh } : { 'tie-b': b, 'tie-a': a, fresh },
  } as unknown as PipelineMessageState
}
