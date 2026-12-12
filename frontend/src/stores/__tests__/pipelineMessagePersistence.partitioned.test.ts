// @feature: FP-0.2.二 前端持久化内存修复 | @ci: frontend-test
/**
 * 管道消息持久化分键策略（createPipelinePartitionStrategy）经真实落盘层的行为测试。
 *
 * 判据：每 flush 每条管道至多序列化 1 次；按管道脏写；体积记账取自已序列化文本；
 * 写放大有界；多轮 flush 后的盘面恒等于基准实现对当前状态的全量重算。
 *
 * 盘面信封字段是落盘契约的一部分，本测试直接读取：
 *   清单   { version, activePipelineId, pids }
 *   分区   { size, messages, meta }
 *
 * mock 边界：idb-keyval（内存桩）与定时器（fake timers）。期望值出处：夹具性质
 * （由盘面原文用原生 JSON.stringify 反推）或基准实现 legacySnapshot（改动前裁剪
 * 逻辑的逐字冻结副本）。
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { _PERSIST_LIMITS } from '@/stores/pipelineMessagePersistence'
import { PIPELINE_MESSAGE_ACCOUNT_RESET } from '@/stores/pipelineMessageState'
import { MB, bigMsg, json, legacySnapshot, msg } from './helpers/pipelinePersistenceBaseline'
import { settle } from '../../utils/__tests__/helpers/idbKeyvalMock'
import type { PipelineMessageState, PipelineMeta } from '@/stores/pipelineMessageState'
import type { Message } from '@/types/models'
import type { PersistStorage } from 'zustand/middleware'

const idb = await vi.hoisted(async () =>
  (await import('../../utils/__tests__/helpers/idbKeyvalMock')).createIdbKeyvalMock())
vi.mock('idb-keyval', () => ({ get: idb.get, set: idb.set, del: idb.del, createStore: idb.createStore }))

const NAME = 'pipeline-messages'
const nativeStringify: (value: unknown) => string = JSON.stringify

type MessageStorage = PersistStorage<PipelineMessageState>

/** 新模块实例 + 一个 storage 工厂（每次 make() = 一个新实例 = 模拟一次启动） */
async function boot() {
  vi.resetModules()
  const [storageMod, persistenceMod, scopeMod] = await Promise.all([
    import('@/utils/indexedDbStorage'),
    import('@/stores/pipelineMessagePersistence'),
    import('@/utils/userScopedStorage'),
  ])
  const make = (): MessageStorage =>
    storageMod.createDeferredIndexedDbStorage<PipelineMessageState>(
      undefined,
      persistenceMod.createPipelinePartitionStrategy,
    )
  return { make, base: scopeMod.userScopedKey(NAME) }
}

const advance = async (ms = 1000): Promise<void> => {
  await vi.advanceTimersByTimeAsync(ms)
  await settle()
}

const write = (storage: MessageStorage, state: PipelineMessageState): void => {
  storage.setItem(NAME, { state, version: 1 })
}
/** 模拟一次启动后的内存状态：新实例读同一盘面（rehydrate） */
const hydrated = async (make: () => MessageStorage): Promise<PipelineMessageState> => {
  const value = await make().getItem(NAME)
  expect(value).not.toBeNull()
  return value!.state
}

// ── 盘面读取 ──────────────────────────────────────────────────────────

interface PartitionOnDisk {
  key: string
  size: number
  messages: Message[]
  meta: Record<string, unknown>
}
interface HeadOnDisk {
  version: number
  activePipelineId: string | null
  pids: string[]
}

function disk(base: string) {
  let manifestKey: string | null = null
  let head: HeadOnDisk | null = null
  const partitions = new Map<string, PartitionOnDisk>()
  for (const [key, text] of idb.data) {
    if (!key.startsWith(base)) continue
    const parsed = JSON.parse(text) as Record<string, unknown>
    if (Array.isArray(parsed.pids)) {
      manifestKey = key
      head = parsed as unknown as HeadOnDisk
    } else if (Array.isArray(parsed.messages)) {
      partitions.set(key, {
        key,
        size: parsed.size as number,
        messages: parsed.messages as Message[],
        meta: (parsed.meta ?? {}) as Record<string, unknown>,
      })
    }
  }
  return { manifestKey, head, partitions }
}

/** 分区键按内容识别：消息里含指定 id 的那个分区 */
function partitionKeyHolding(base: string, id: string): string {
  for (const partition of disk(base).partitions.values()) {
    if (partition.messages.some((m) => m.id === id)) return partition.key
  }
  throw new Error(`盘上没有含消息 ${id} 的分区`)
}

/** 盘面总字符数（各分区消息数组的 JSON 长度之和——与基准实现的体积口径同式） */
const diskTotalBytes = (base: string) =>
  [...disk(base).partitions.values()].reduce((sum, partition) => sum + nativeStringify(partition.messages).length, 0)

// ── 序列化记账 ────────────────────────────────────────────────────────

interface StringifyCall {
  arg: unknown
  chars: number
}

function trackStringify(): StringifyCall[] {
  const calls: StringifyCall[] = []
  vi.spyOn(JSON, 'stringify').mockImplementation(((value: unknown) => {
    const text = nativeStringify(value)
    calls.push({ arg: value, chars: text.length })
    return text
  }) as typeof JSON.stringify)
  return calls
}

/** 以某条消息对象为哨兵：参数数组里含它的序列化次数 = 该管道消息数组的序列化次数 */
const serializationsOf = (calls: StringifyCall[], sentinel: Message): number =>
  calls.filter((call) => Array.isArray(call.arg) && call.arg.includes(sentinel)).length

// ── 状态夹具 ──────────────────────────────────────────────────────────

const at = (minute: number) => `2026-03-01T00:${String(minute).padStart(2, '0')}:00Z`

function metaOf(pid: string, unreadCount = 0): PipelineMeta {
  return {
    pipelineId: pid,
    sessionId: `sess-${pid}`,
    level: 1,
    tabId: null,
    agentName: '小汐',
    status: 'idle',
    parentId: null,
    unreadCount,
  }
}

function stateOf(messagesByPipeline: Record<string, Message[]>): PipelineMessageState {
  return { ...PIPELINE_MESSAGE_ACCOUNT_RESET, messagesByPipeline } as PipelineMessageState
}

/** 给每条管道配齐元数据（pipelines / 归属 / 游标 / hasMoreOlder） */
function withMeta(state: PipelineMessageState, pids: string[]): PipelineMessageState {
  const pipelines: Record<string, PipelineMeta> = {}
  const pipelineSessionMap: Record<string, string> = {}
  const topCursorsByPipeline: Record<string, number> = {}
  const bottomCursorsByPipeline: Record<string, number> = {}
  const hasMoreOlderByPipeline: Record<string, boolean> = {}
  for (const pid of pids) {
    pipelines[pid] = metaOf(pid)
    pipelineSessionMap[pid] = `sess-${pid}`
    topCursorsByPipeline[pid] = 1
    bottomCursorsByPipeline[pid] = 9
    hasMoreOlderByPipeline[pid] = true
  }
  return {
    ...state,
    pipelines,
    pipelineSessionMap,
    topCursorsByPipeline,
    bottomCursorsByPipeline,
    hasMoreOlderByPipeline,
  }
}

/** 三条小管道 A（活跃）/ B / C，各 count 条消息；sentinels[pid] 是该管道的哨兵消息对象 */
function threePipelines(count = 3) {
  const messagesByPipeline: Record<string, Message[]> = {}
  const sentinels: Record<string, Message> = {}
  for (const pid of ['A', 'B', 'C']) {
    messagesByPipeline[pid] = Array.from({ length: count }, (_, i) =>
      msg(`${pid}-${i}`, { sequence: i + 1, timestamp: at(i), content: `${pid} 正文 ${i}` }),
    )
    sentinels[pid] = messagesByPipeline[pid][0]
  }
  return { state: withMeta(stateOf(messagesByPipeline), ['A', 'B', 'C']), messagesByPipeline, sentinels }
}

/** 确定性随机源（mulberry32） */
function rngOf(seed: number): () => number {
  let a = seed >>> 0
  return () => {
    a = (a + 0x6d2b79f5) >>> 0
    let t = a
    t = Math.imul(t ^ (t >>> 15), t | 1)
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

function randomState(rng: () => number): PipelineMessageState {
  const messagesByPipeline: Record<string, Message[]> = {}
  const pids: string[] = []
  const pipelineCount = 1 + Math.floor(rng() * 5)
  for (let p = 0; p < pipelineCount; p++) {
    const pid = `p${p}`
    // 含空管道（0 条）与超 250 条两种边界
    const n = rng() < 0.15 ? 0 : Math.floor(rng() * 280)
    const msgs: Message[] = []
    for (let i = 0; i < n; i++) {
      const sequence = rng() < 0.15 ? undefined : Math.floor(rng() * 1000) + 1
      msgs.push(
        msg(`m-${p}-${i}`, {
          ...(sequence !== undefined ? { sequence } : {}),
          timestamp: at(Math.floor(rng() * 60)),
          role: rng() < 0.3 ? 'user' : 'assistant',
          content: rng() < 0.2 ? `正文 "${Math.floor(rng() * 100)}" 😀` : 'x',
          status: rng() < 0.1 ? 'streaming' : 'completed',
          ...(rng() < 0.2 ? { parts: [{ type: 'text', content: 'p', state: 'done', sequence: 0 }] } : {}),
          ...(rng() < 0.2 ? { metadata: { k: rng() } } : {}),
        }),
      )
    }
    messagesByPipeline[pid] = msgs
    pids.push(pid)
  }
  const state = withMeta(stateOf(messagesByPipeline), pids.filter(() => rng() < 0.8))
  return { ...state, activePipelineId: rng() < 0.7 ? pids[Math.floor(rng() * pids.length)] : null }
}

/** 一步不可变变更（与 store 的更新方式同构：换新数组 / 换新元数据对象 / 增删管道） */
function mutate(state: PipelineMessageState, rng: () => number, counter: { n: number }): PipelineMessageState {
  const pids = Object.keys(state.messagesByPipeline)
  const messagesByPipeline = { ...state.messagesByPipeline }
  const next = { ...state, messagesByPipeline }
  const roll = Math.floor(rng() * 8)
  if (roll === 0) {
    const pid = `new-${counter.n++}`
    messagesByPipeline[pid] = [msg(`n-${pid}`, { sequence: 4000 + counter.n, timestamp: at(59) })]
    return withMeta(next, [pid])
  }
  if (pids.length === 0) return next
  const pid = pids[Math.floor(rng() * pids.length)]
  const msgs = messagesByPipeline[pid] ?? []
  switch (roll) {
    case 1:
      messagesByPipeline[pid] = [...msgs, msg(`a-${counter.n++}`, { sequence: 5000 + counter.n, timestamp: at(59) })]
      break
    case 2:
      messagesByPipeline[pid] = msgs.slice(0, -1)
      break
    case 3:
      if (msgs.length > 0) {
        messagesByPipeline[pid] = msgs.map((m, i) => (i === 0 ? { ...m, content: `改-${counter.n++}` } : m))
      }
      break
    case 4:
      return {
        ...next,
        pipelines: { ...state.pipelines, [pid]: { ...metaOf(pid), unreadCount: Math.floor(rng() * 10) } },
      }
    case 5:
      return { ...next, topCursorsByPipeline: { ...state.topCursorsByPipeline, [pid]: Math.floor(rng() * 100) } }
    case 6:
      return { ...next, activePipelineId: rng() < 0.5 ? null : pids[Math.floor(rng() * pids.length)] }
    default:
      delete messagesByPipeline[pid]
  }
  return next
}

describe('管道消息持久化分键策略', () => {
  beforeEach(() => {
    idb.data.clear()
    idb.ops.length = 0
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('AC-1 一次 flush 内每条管道的消息恰好序列化 1 次（未超限 / 总量超限 两种输入）', async () => {
    const small = threePipelines()
    const giantMessages = {
      g1: [bigMsg('g1', at(1), 40 * MB)],
      g2: [bigMsg('g2', at(2), 40 * MB)],
      g3: [bigMsg('g3', at(3), 40 * MB)],
    }
    const cases: Array<{ label: string; state: PipelineMessageState; sentinels: Array<[string, Message]> }> = [
      { label: '未超限', state: small.state, sentinels: Object.entries(small.sentinels) },
      {
        label: '总量超限',
        state: stateOf(giantMessages),
        sentinels: Object.entries(giantMessages).map(([pid, msgs]) => [pid, msgs[0]]),
      },
    ]
    for (const { label, state, sentinels } of cases) {
      const { make } = await boot()
      const storage = make()
      const calls = trackStringify()
      write(storage, state)
      await advance()
      for (const [pid, sentinel] of sentinels) {
        expect(serializationsOf(calls, sentinel), `${label}：管道 ${pid} 的序列化次数`).toBe(1)
      }
      vi.restoreAllMocks()
    }
  }, 60000)

  it('AC-2 只变更管道 A 的消息 → 恰好写 A 的分键 1 个；其他分区与清单不写、不删', async () => {
    const { make, base } = await boot()
    const { state, messagesByPipeline } = threePipelines()
    const storage = make()
    write(storage, state)
    await advance()
    const keyA = partitionKeyHolding(base, 'A-0')
    expect(disk(base).partitions.size).toBe(3)

    idb.ops.length = 0
    write(storage, {
      ...state,
      messagesByPipeline: {
        ...messagesByPipeline,
        A: [...messagesByPipeline.A, msg('A-新', { sequence: 99, timestamp: at(59) })],
      },
    })
    await advance()
    const sets = idb.opsOf('set')
    expect(sets).toHaveLength(1)
    expect(sets[0].key).toBe(keyA)
    expect(idb.opsOf('del')).toEqual([])
    expect(disk(base).partitions.get(keyA)!.messages.map((m) => m.id)).toContain('A-新')
  })

  it('只改活跃管道 / 只改某管道元数据 / 清空某管道：分别只动清单、只动该分区、删该分区并重写清单', async () => {
    const { make, base } = await boot()
    const { state, messagesByPipeline } = threePipelines()
    const storage = make()
    write(storage, state)
    await advance()
    const keyA = partitionKeyHolding(base, 'A-0')
    const keyB = partitionKeyHolding(base, 'B-0')
    const keyC = partitionKeyHolding(base, 'C-0')
    const manifestKey = disk(base).manifestKey
    expect(manifestKey).not.toBeNull()
    const activeB = { ...state, activePipelineId: 'B' }

    idb.ops.length = 0
    write(storage, activeB)
    await advance()
    expect(idb.opsOf('set').map((op) => op.key)).toEqual([manifestKey])
    expect(JSON.parse(idb.data.get(manifestKey!)!).activePipelineId).toBe('B')

    const unread = { ...activeB, pipelines: { ...state.pipelines, C: { ...state.pipelines.C, unreadCount: 7 } } }
    idb.ops.length = 0
    write(storage, unread)
    await advance()
    expect(idb.opsOf('set').map((op) => op.key)).toEqual([keyC])
    expect(disk(base).partitions.get(keyC)!.meta.pipeline).toMatchObject({ unreadCount: 7 })

    idb.ops.length = 0
    write(storage, { ...unread, messagesByPipeline: { ...messagesByPipeline, B: [] } })
    await advance()
    expect(idb.opsOf('del').map((op) => op.key)).toEqual([keyB])
    expect(idb.opsOf('set').map((op) => op.key)).toEqual([manifestKey])
    expect([...disk(base).partitions.keys()].sort()).toEqual([keyA, keyC].sort())
    expect(disk(base).head!.pids.slice().sort()).toEqual(['A', 'C'])
  })

  it('AC-6 体积记账取自已序列化文本：分区 size = 其 messages 原文的 JSON 长度；未超限时全部保留且不超上限', async () => {
    const { make, base } = await boot()
    const { state } = threePipelines(40)
    const storage = make()
    write(storage, state)
    await advance()
    let total = 0
    for (const partition of disk(base).partitions.values()) {
      expect(partition.size).toBe(nativeStringify(partition.messages).length)
      total += partition.size
    }
    expect(disk(base).head!.pids.slice().sort()).toEqual(['A', 'B', 'C'])
    expect(total).toBe(diskTotalBytes(base))
    expect(total).toBeLessThanOrEqual(_PERSIST_LIMITS.maxTotalBytes)
  })

  it('AC-6 rehydrate 后总量仍超限：LRU 淘汰在零消息序列化下完成（体积与活跃时间取自分区的落盘记账）', async () => {
    const { make, base } = await boot()
    const first = make()
    write(first, { ...stateOf({ giant: [bigMsg('giant', at(1), 120 * MB)] }), activePipelineId: 'giant' })
    await advance()
    expect(disk(base).head!.pids).toEqual(['giant'])
    const keyGiant = partitionKeyHolding(base, 'giant')

    // 刷新：新实例水合出内存状态；活跃管道换成 small 后 giant 不再受保护
    const second = make()
    const state = await hydrated(() => second)
    const giant = state.messagesByPipeline.giant
    const calls = trackStringify()
    write(second, {
      ...state,
      activePipelineId: 'small',
      messagesByPipeline: {
        ...state.messagesByPipeline,
        small: [msg('s-1', { sequence: 1, timestamp: at(2) })],
      },
    })
    await advance()

    expect(serializationsOf(calls, giant[0])).toBe(0)
    expect(idb.opsOf('del').map((op) => op.key)).toEqual([keyGiant])
    expect(disk(base).head!.pids).toEqual(['small'])
    expect(diskTotalBytes(base)).toBeLessThanOrEqual(_PERSIST_LIMITS.maxTotalBytes)
    expect(json((await hydrated(make)).messagesByPipeline)).toStrictEqual({
      small: [json(msg('s-1', { sequence: 1, timestamp: at(2) }))],
    })
  }, 60000)

  it('AC-7 写放大上界：单管道变更的一次 flush，序列化字符总量 ≤ 该管道快照字符数 + 它自己的元数据信封', async () => {
    const { make, base } = await boot()
    const { state, messagesByPipeline } = threePipelines(40)
    const storage = make()
    write(storage, state)
    await advance()

    // 固定小开销的来源：被改管道自己的 meta 段（pipelines[pid] / 归属 / 双游标 /
    // hasMoreOlder 组成的小对象）。清单不重写（分区集合与活跃管道未变），其余管道零序列化。
    const calls = trackStringify()
    idb.ops.length = 0
    write(storage, {
      ...state,
      messagesByPipeline: {
        ...messagesByPipeline,
        A: [...messagesByPipeline.A, msg('A-追加', { sequence: 99, timestamp: at(59), content: '追加正文' })],
      },
    })
    await advance()
    const serialized = calls.reduce((sum, call) => sum + call.chars, 0)
    const partition = disk(base).partitions.get(partitionKeyHolding(base, 'A-追加'))!
    const snapshotChars = nativeStringify(partition.messages).length
    const metaEnvelopeChars = nativeStringify(partition.meta).length

    expect(idb.opsOf('set')).toHaveLength(1)
    expect(serialized).toBeGreaterThanOrEqual(snapshotChars)
    expect(serialized).toBeLessThanOrEqual(snapshotChars + metaEnvelopeChars)
    expect(metaEnvelopeChars).toBeLessThan(1024)
  })

  it('AC-4 多轮脏写后的盘面 ≡ 基准实现的全量重算（20 个随机状态 × 8 步不可变变更，含空管道与超 250 条）', async () => {
    for (let seed = 1; seed <= 20; seed++) {
      const rng = rngOf(seed)
      const counter = { n: 0 }
      const { make } = await boot()
      const storage = make()
      let state = randomState(rng)
      for (let step = 0; step < 8; step++) {
        write(storage, state)
        await advance()
        expect(json(await hydrated(make)), `seed=${seed} step=${step}`).toStrictEqual(json(legacySnapshot(state)))
        state = mutate(state, rng, counter)
      }
    }
  }, 120000)

  it('AC-4 超限动态：淘汰 → 重新入选补写 → 再淘汰 → 活跃强制保留，每一步盘面 ≡ 基准实现', async () => {
    const { make, base } = await boot()
    const storage = make()
    const step = async (state: PipelineMessageState, note: string, kept: string[]) => {
      write(storage, state)
      await advance()
      expect(json(await hydrated(make)), note).toStrictEqual(json(legacySnapshot(state)))
      expect(diskTotalBytes(base), `${note}：总量`).toBeLessThanOrEqual(_PERSIST_LIMITS.maxTotalBytes)
      expect(disk(base).head!.pids.slice().sort(), `${note}：保留集`).toEqual(kept)
    }
    const big = (id: string, minute: number, mb: number) => [bigMsg(id, at(minute), mb * MB)]

    // 34 + 34 + 40 MB 超限：最旧的 old 被淘汰
    let state = stateOf({ old: big('o', 1, 34), mid: big('m', 2, 34), fresh: big('f', 3, 40) })
    await step(state, '超限淘汰', ['fresh', 'mid'])

    // fresh 缩成 1 条：总量回到限内，old 重新入选（它未变但盘上已无分区 → 补写）
    state = {
      ...state,
      messagesByPipeline: { ...state.messagesByPipeline, fresh: [msg('f-small', { sequence: 2, timestamp: at(4) })] },
    }
    await step(state, '重新入选', ['fresh', 'mid', 'old'])

    // mid 涨到 70MB 且最新：34 + 70 MB 再超限，old（最旧）再被淘汰
    state = { ...state, messagesByPipeline: { ...state.messagesByPipeline, mid: big('m', 5, 70) } }
    await step(state, '再次淘汰', ['fresh', 'mid'])

    // 切活跃到 old：活跃管道强制保留并先占额度，70MB 的 mid 反被挤出
    state = { ...state, activePipelineId: 'old' }
    await step(state, '活跃强制保留', ['fresh', 'old'])
  }, 120000)
})
