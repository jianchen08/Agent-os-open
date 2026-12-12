// @feature: FP-0.2.二 前端持久化内存修复 | @ci: frontend-test
/**
 * pipelineMessageStore 的 persist 接线（分键落盘）在真实 store 上的行为测试。
 *
 * 走真实 zustand persist 水合链（getItem → merge → set(replace)）与真实节流 flush；
 * mock 边界仅限网络（apiClient / session API）与 IndexedDB（idb-keyval 内存桩）。
 *
 * 期望值出处：旧快照 + merge 契约（rehydrate 一律丢弃 streaming 消息、运行时态
 * 不信任持久化值），或盘面原文（原生 JSON 反解）。
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { userScopedKey } from '@/utils/userScopedStorage'
import { msg } from './helpers/pipelinePersistenceBaseline'
import { settle } from '../../utils/__tests__/helpers/idbKeyvalMock'
import type { PipelineMessageState, PipelineMeta } from '@/stores/pipelineMessageState'
import type * as pipelineMessageStoreMod from '@/stores/pipelineMessageStore'
import type { StorageValue } from 'zustand/middleware'

const idb = await vi.hoisted(async () =>
  (await import('../../utils/__tests__/helpers/idbKeyvalMock')).createIdbKeyvalMock())
vi.mock('idb-keyval', () => ({ get: idb.get, set: idb.set, del: idb.del, createStore: idb.createStore }))

vi.mock('@/utils/logger', async () => (await import('./helpers/storeTestMocks')).loggerMockSmall())
vi.mock('@/services/api/session', async () => (await import('./helpers/storeTestMocks')).apiSessionMockFull())
vi.mock('@/utils/retry', async () => (await import('./helpers/storeTestMocks')).retryMockBase())

const NAME = 'pipeline-messages'
const BASE = userScopedKey(NAME)
const P1 = 'pipe-legacy-1'
const P2 = 'pipe-legacy-2'

const at = (minute: number) => `2026-03-01T00:${String(minute).padStart(2, '0')}:00Z`

const metaOf = (pid: string, unreadCount = 0): PipelineMeta => ({
  pipelineId: pid,
  sessionId: `sess-${pid}`,
  level: 1,
  tabId: null,
  agentName: '小汐',
  status: 'idle',
  parentId: null,
  unreadCount,
})

/** 改动前落盘形态的快照：P1 含一条 streaming 暂态，P2 两条已完成消息 */
function legacyPayload(): StorageValue<PipelineMessageState> {
  return {
    version: 1,
    state: {
      messagesByPipeline: {
        [P1]: [
          msg('l1', { sequence: 1, timestamp: at(1) }),
          msg('l2', { sequence: 2, timestamp: at(2), status: 'streaming', content: '半截' }),
          msg('l3', { sequence: 3, timestamp: at(3) }),
        ],
        [P2]: [msg('r1', { sequence: 1, timestamp: at(1), role: 'user', content: '问' }), msg('r2', { sequence: 2, timestamp: at(2) })],
      },
      pipelines: { [P1]: metaOf(P1, 4), [P2]: metaOf(P2) },
      pipelineSessionMap: { [P1]: 'sess-1', [P2]: 'sess-2' },
      activePipelineId: P2,
      topCursorsByPipeline: { [P1]: 1, [P2]: 1 },
      bottomCursorsByPipeline: { [P1]: 3, [P2]: 2 },
      hasMoreOlderByPipeline: { [P1]: true, [P2]: false },
    } as unknown as PipelineMessageState,
  }
}

/** 水合后应当可见的内存状态：旧快照去掉 streaming 消息；运行时态取缺省 */
function hydratedExpectation(): PipelineMessageState {
  const { state } = legacyPayload()
  return {
    ...state,
    messagesByPipeline: {
      [P1]: [msg('l1', { sequence: 1, timestamp: at(1) }), msg('l3', { sequence: 3, timestamp: at(3) })],
      [P2]: state.messagesByPipeline[P2],
    },
    streamingState: {},
    reconciledByPipeline: {},
  }
}

type Store = typeof pipelineMessageStoreMod.usePipelineMessageStore

/** 7 个数据域 + 两个被强制重置的运行时态（水合等价性的比较面） */
function persistedFace(state: PipelineMessageState) {
  return JSON.parse(
    JSON.stringify({
      messagesByPipeline: state.messagesByPipeline,
      pipelines: state.pipelines,
      pipelineSessionMap: state.pipelineSessionMap,
      activePipelineId: state.activePipelineId,
      topCursorsByPipeline: state.topCursorsByPipeline,
      bottomCursorsByPipeline: state.bottomCursorsByPipeline,
      hasMoreOlderByPipeline: state.hasMoreOlderByPipeline,
      streamingState: state.streamingState,
      reconciledByPipeline: state.reconciledByPipeline,
    }),
  ) as unknown
}

/** 模拟一次启动：新模块实例走完整水合链 */
async function bootStore(): Promise<Store> {
  vi.resetModules()
  const mod = await import('@/stores/pipelineMessageStore')
  await settle()
  expect(mod.usePipelineMessageStore.persist.hasHydrated()).toBe(true)
  return mod.usePipelineMessageStore
}

const advance = async (ms = 1000): Promise<void> => {
  await vi.advanceTimersByTimeAsync(ms)
  await settle()
}

/** 本 store 的落盘键：清单与分区都在 BASE 命名空间下；同库其他 store 的读写不计 */
const owned = (op: 'set' | 'get' | 'del') => idb.opsOf(op).filter((entry) => entry.key.startsWith(BASE))
const setKeys = (): string[] => owned('set').map((op) => op.key)
const delKeys = (): string[] => owned('del').map((op) => op.key)
/** 盘上含指定消息 id 的原文 */
const textHolding = (id: string): string | undefined =>
  [...idb.data.values()].find((text) => text.includes(`"${id}"`))

describe('pipelineMessageStore persist 接线（分键落盘）', () => {
  beforeEach(() => {
    idb.data.clear()
    idb.ops.length = 0
    idb.get.mockClear()
    idb.set.mockClear()
    idb.del.mockClear()
    localStorage.clear()
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('AC-5 store set() 后 flush 不早于 1s 节流窗；窗内的尾随 flush 不丢', async () => {
    const store = await bootStore()
    const actions = store.getState()
    actions.registerPipeline(metaOf(P2))
    actions.addMessage(P2, msg('m1', { sequence: 1, timestamp: at(1) }))

    await advance(999)
    expect(setKeys()).toEqual([])

    await advance(1)
    expect(textHolding('m1')).toBeDefined()
    expect(setKeys().length).toBeGreaterThan(0)

    // 落盘后再改：开启新窗口，同样不早于 1s
    idb.ops.length = 0
    store.getState().addMessage(P2, msg('m2', { sequence: 2, timestamp: at(2) }))
    store.getState().addMessage(P2, msg('m3', { sequence: 3, timestamp: at(3) }))
    await advance(999)
    expect(setKeys()).toEqual([])

    // 尾随 flush 落的是窗内最后一次写入之后的完整状态（三条消息都在、按序）——
    // 只看原文里的先后，不绑定落盘信封形态
    await advance(1)
    const text = textHolding('m3')
    expect(text).toBeDefined()
    const positions = ['m1', 'm2', 'm3'].map((id) => text!.indexOf(`"${id}"`))
    expect(positions.every((index) => index >= 0)).toBe(true)
    expect(positions).toEqual([...positions].sort((a, b) => a - b))
    expect(setKeys()).toHaveLength(1)
  })

  it('AC-3 旧单键启动：水合出的内存状态 = 旧快照去掉 streaming 消息；首个 flush 后删旧单键；再启动只读分键', async () => {
    idb.data.set(BASE, JSON.stringify(legacyPayload()))
    const store = await bootStore()
    expect(persistedFace(store.getState())).toStrictEqual(persistedFace(hydratedExpectation()))
    expect(owned('get').map((op) => op.key)).toContain(BASE)
    expect(delKeys()).toEqual([])

    // 任何 set() 都会排一次 flush：写分键与清单，然后把旧单键删掉
    store.getState().setCompressing(P2, true)
    await advance()
    expect(textHolding('l1')).toBeDefined()
    expect(textHolding('r1')).toBeDefined()
    expect(delKeys()).toEqual([BASE])
    expect(idb.data.has(BASE)).toBe(false)

    // 再启动：旧单键零读取，水合状态不变
    idb.ops.length = 0
    const again = await bootStore()
    expect(owned('get').map((op) => op.key)).not.toContain(BASE)
    expect(persistedFace(again.getState())).toStrictEqual(persistedFace(hydratedExpectation()))
  })

  it('刷新后首个 flush 不全量重写：水合出的管道与盘面按引用对齐，未变更管道零写入', async () => {
    idb.data.set(BASE, JSON.stringify(legacyPayload()))
    const first = await bootStore()
    first.getState().setCompressing(P2, true)
    await advance()
    expect(idb.data.has(BASE)).toBe(false)

    const second = await bootStore()
    idb.ops.length = 0
    second.getState().setCompressing(P2, true)
    second.getState().setRoundQueueDepth(P1, 3)
    await advance(5000)
    expect(idb.ops).toEqual([])
    expect(persistedFace(second.getState())).toStrictEqual(persistedFace(hydratedExpectation()))
  })

  it('水合丢弃 streaming 消息的管道：盘面残留分区在首个 flush 重写一次，其余管道不动', async () => {
    idb.data.set(BASE, JSON.stringify(legacyPayload()))
    const page1 = await bootStore()
    await advance()
    // 第一页：P2 流式中落盘（快照原样含 streaming 暂态）
    page1.getState().addMessage(P2, msg('live', { timestamp: at(9), status: 'streaming', content: '进行中' }))
    await advance()
    const textBefore = textHolding('live')
    expect(textBefore).toBeDefined()

    // 刷新：merge 丢弃 streaming 消息 → P2 内存与盘面不一致 → 只重写 P2
    idb.ops.length = 0
    const page2 = await bootStore()
    expect(page2.getState().getMessages(P2).map((m) => m.id)).toEqual(['r1', 'r2'])
    page2.getState().setCompressing(P1, true)
    await advance()
    expect(setKeys()).toHaveLength(1)
    expect(setKeys()[0]).not.toBe(BASE)
    expect(idb.data.get(setKeys()[0])).not.toContain('live')
    expect(textHolding('l1')).toBeDefined()
    expect(delKeys()).toEqual([])
    expect(persistedFace((await bootStore()).getState())).toStrictEqual(persistedFace(hydratedExpectation()))
  })

  it('persist.clearStorage()：删清单列出的分区 + 清单 + 旧单键；挂起的写入不再落回', async () => {
    idb.data.set(BASE, JSON.stringify(legacyPayload()))
    const store = await bootStore()
    store.getState().setCompressing(P2, true)
    await advance()
    const written = setKeys()
    expect(written.length).toBeGreaterThan(1)
    expect(idb.data.has(BASE)).toBe(false)

    store.getState().addMessage(P2, msg('挂起', { timestamp: at(9) }))
    store.persist.clearStorage()
    await advance(3000)
    expect(setKeys()).toEqual(written)
    expect([...new Set(delKeys())].sort()).toEqual([...written, BASE].sort())
    expect([...idb.data.keys()]).toEqual([])
  })

  it('登出序列（transitionCacheUser 同序）：clearStorage 后同步落匿名——删除命中调用时的身份，旧账户键零残留，后续写入只落匿名命名空间', async () => {
    // 注意：bootStore 会 vi.resetModules()，身份注册表须取重置后的同一实例
    vi.resetModules()
    const scope = await import('@/utils/userScopedStorage')
    scope.setCacheUserId('u-alpha')
    const mod = await import('@/stores/pipelineMessageStore')
    await settle()
    const store = mod.usePipelineMessageStore
    store.getState().registerPipeline(metaOf(P2))
    store.getState().addMessage(P2, msg('m1', { sequence: 1, timestamp: at(1) }))
    await advance()
    expect(scope.userScopedKey(NAME).startsWith('ag-u:u-alpha:')).toBe(true)
    const alphaKeys = [...idb.data.keys()].filter((k) => k.startsWith('ag-u:u-alpha:'))
    expect(alphaKeys.length).toBeGreaterThan(1)

    // 与 transitionCacheUser(null) 同序：purge（clearStorage）→ 同步翻转 → 重置内存
    idb.ops.length = 0
    store.persist.clearStorage()
    scope.setCacheUserId(null)
    store.setState(mod.PIPELINE_MESSAGE_ACCOUNT_RESET)
    await advance(3000)

    expect([...idb.data.keys()].filter((k) => k.startsWith('ag-u:u-alpha:'))).toEqual([])
    // 重置后的空状态也落盘（清单清空分区），且只落匿名命名空间
    expect([...idb.data.keys()].every((k) => k.startsWith('ag-anon:'))).toBe(true)
    expect(idb.data.has(scope.userScopedKey(`${NAME}::manifest`))).toBe(true)
  })

  it('匿名首登（无 purge 的身份翻转）：setCacheUserId 后内存重置同步覆盖登记值——匿名期内容不落到新身份命名空间', async () => {
    vi.resetModules()
    const scope = await import('@/utils/userScopedStorage')
    scope.setCacheUserId(null)
    const mod = await import('@/stores/pipelineMessageStore')
    await settle()
    const store = mod.usePipelineMessageStore
    // 匿名期写入并推进节流窗（匿名命名空间落盘成立）
    store.getState().registerPipeline(metaOf(P2))
    store.getState().addMessage(P2, msg('anon-1', { sequence: 1, timestamp: at(1) }))
    await advance()
    expect(idb.data.has(scope.userScopedKey(`${NAME}::manifest`))).toBe(true)

    // 匿名首登：previous=null → 不 purge；setCacheUserId + 重置内存（同步 setState
    // 触发 persist setItem 覆盖登记值）——节流窗内挂着的匿名 flush 被覆盖
    idb.ops.length = 0
    scope.setCacheUserId('u-beta')
    store.setState(mod.PIPELINE_MESSAGE_ACCOUNT_RESET)
    await advance(3000)

    // 重置后的空状态允许落一份空清单，但匿名期内容不得落进新身份命名空间
    const betaKeys = [...idb.data.keys()].filter((k) => k.startsWith('ag-u:u-beta:'))
    expect(betaKeys.some((k) => k.includes('::p:'))).toBe(false)
    for (const k of betaKeys) expect(idb.data.get(k)).not.toContain('anon-1')
    expect(textHolding('anon-1')).toBeDefined()
  })
})
