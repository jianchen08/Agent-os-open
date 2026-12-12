// @feature: FP-0.2.二 前端持久化内存修复 | @ci: frontend-test
/**
 * createDeferredIndexedDbStorage 分键形态（第二参 partitions）——通用落盘层契约。
 *
 * 物理布局（键一律经 userScopedKey 账户命名空间化）：
 *   旧单键   改动前的整份快照。只读不写；迁移落定（分键与清单都写完）后删除。
 *   清单键   提交指针：版本 + 策略的全局小字段 + 分区 id 列表。每轮最后写。
 *   分区键   每分区一个，存分区原文。先于清单写——清单指向的分区一定已落盘。
 *
 * mock 边界：idb-keyval（内存桩）与定时器（fake timers）；断言键级读写序列。
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { gate, settle } from './helpers/idbKeyvalMock'
import type { PartitionStrategy } from '@/utils/indexedDbStorage'
import type { StorageValue } from 'zustand/middleware'

const idb = await vi.hoisted(async () => (await import('./helpers/idbKeyvalMock')).createIdbKeyvalMock())
vi.mock('idb-keyval', () => ({ get: idb.get, set: idb.set, del: idb.del, createStore: idb.createStore }))

const NAME = 'fe2-partitioned-demo'

interface DemoState {
  parts: Record<string, string>
  note: string | null
}
type DemoValue = StorageValue<DemoState>
interface DemoHead {
  version?: number
  note: string | null
  ids: string[]
}

/** 测试替身策略：parts 每键一分区、note 进清单、按值判脏。通用层只依赖协议，
 *  不关心策略怎么判脏。 */
function demoStrategy(): PartitionStrategy<DemoState> {
  let written: Record<string, string> = {}
  let head: DemoHead | null = null
  const parseHead = (raw: unknown) => raw as DemoHead
  return {
    readPartitionIds: (raw) => parseHead(raw).ids,
    assemble: (raw, parts) => {
      const parsed = parseHead(raw)
      const state: DemoState = { parts: {}, note: parsed.note }
      for (const { id, data } of parts) state.parts[id] = data as string
      written = { ...state.parts }
      head = { version: parsed.version, note: parsed.note, ids: parsed.ids }
      return { state, version: parsed.version }
    },
    plan: (current) => {
      const ids = Object.keys(current.state.parts)
      const headChanged =
        head === null ||
        head.note !== current.state.note ||
        head.ids.length !== ids.length ||
        head.ids.some((id, i) => id !== ids[i])
      const plan = {
        head: headChanged
          ? JSON.stringify({ version: current.version, note: current.state.note, ids } satisfies DemoHead)
          : null,
        writes: ids
          .filter((id) => written[id] !== current.state.parts[id])
          .map((id) => ({ id, text: JSON.stringify(current.state.parts[id]) })),
        deletes: Object.keys(written).filter((id) => !(id in current.state.parts)),
      }
      // 与真实策略同口径：计划即定稿（落盘层的写循环串行，下一轮必在本轮写完之后）
      written = { ...current.state.parts }
      head = { version: current.version, note: current.state.note, ids }
      return plan
    },
    reset: () => {
      written = {}
      head = null
    },
  }
}

const value = (parts: Record<string, string>, note: string | null = null, version = 1): DemoValue => ({
  state: { parts, note },
  version,
})

async function boot() {
  vi.resetModules()
  const [storageMod, scopeMod] = await Promise.all([
    import('@/utils/indexedDbStorage'),
    import('@/utils/userScopedStorage'),
  ])
  const make = () =>
    storageMod.createDeferredIndexedDbStorage<DemoState>(undefined, demoStrategy)
  return { storageMod, make, key: scopeMod.userScopedKey, setCacheUserId: scopeMod.setCacheUserId }
}

const advance = async (ms: number): Promise<void> => {
  await vi.advanceTimersByTimeAsync(ms)
  await settle()
}

const setKeys = (): string[] => idb.opsOf('set').map((op) => op.key)
const delKeys = (): string[] => idb.opsOf('del').map((op) => op.key)

/** 分区键按内容识别：存着指定分区值的那个键（夹具内分区值互不相同） */
function partitionKeyOf(text: string): string {
  const hit = [...idb.data.entries()].find(([, stored]) => stored === JSON.stringify(text))
  if (hit === undefined) throw new Error(`找不到内容为 ${text} 的分区`)
  return hit[0]
}

describe('createDeferredIndexedDbStorage 分键形态', () => {
  beforeEach(() => {
    idb.data.clear()
    idb.ops.length = 0
    idb.get.mockClear()
    idb.set.mockClear()
    idb.del.mockClear()
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('旧单键迁移：读旧值原样返回 → 首次 flush 写分区与清单后删旧单键 → 再次启动不再读旧单键', async () => {
    const { make, key } = await boot()
    const base = key(NAME)
    const legacy = value({ a: '旧-a' }, '旧-note')
    idb.data.set(base, JSON.stringify(legacy))
    const storage = make()

    expect(await storage.getItem(NAME)).toStrictEqual(legacy)
    expect(idb.del).not.toHaveBeenCalled()

    storage.setItem(NAME, legacy)
    await advance(1000)
    const manifestKey = setKeys().at(-1)!
    expect(setKeys()).toEqual([partitionKeyOf('旧-a'), manifestKey])
    expect(JSON.parse(idb.data.get(manifestKey)!)).toEqual({ version: 1, note: '旧-note', ids: ['a'] })
    expect(delKeys()).toEqual([base])
    expect(idb.data.has(base)).toBe(false)

    // 再次启动（同一盘面、新实例）：只读清单与分区，旧单键零读取、零删除
    idb.ops.length = 0
    expect(await make().getItem(NAME)).toStrictEqual(legacy)
    expect(idb.opsOf('get').map((op) => op.key)).toEqual([manifestKey, partitionKeyOf('旧-a')])
    expect(delKeys()).toEqual([])
  })

  it('迁移幂等：没有旧单键时读缺省、不产生任何删除，也不报错', async () => {
    const { make, key } = await boot()
    const storage = make()
    expect(await storage.getItem(NAME)).toBeNull()

    storage.setItem(NAME, value({ a: 'a-1' }))
    await advance(1000)
    expect(delKeys()).toEqual([])
    expect(JSON.parse(idb.data.get(setKeys().at(-1)!)!)).toEqual({ version: 1, note: null, ids: ['a'] })
    expect(setKeys()).not.toContain(key(NAME))
  })

  it('一个实例服务多个 name：登记值与策略基线按 name 分槽，互不串扰', async () => {
    const { storageMod, key } = await boot()
    const storage = storageMod.createDeferredIndexedDbStorage<DemoState>(undefined, demoStrategy)
    const west = value({ a: '西-a' }, '西')
    const east = value({ a: '东-a' }, '东')
    storage.setItem('fe2-west', west)
    storage.setItem('fe2-east', east)
    await advance(1000)

    expect(await storage.getItem('fe2-west')).toStrictEqual(west)
    expect(await storage.getItem('fe2-east')).toStrictEqual(east)
    // 各自的分区落在各自的命名空间下（一个 name 的状态不会写到另一个 name 的键上）
    expect(partitionKeyOf('西-a').startsWith(key('fe2-west'))).toBe(true)
    expect(partitionKeyOf('东-a').startsWith(key('fe2-east'))).toBe(true)

    idb.ops.length = 0
    storage.setItem('fe2-east', value({ a: '东-b' }, '东'))
    await advance(1000)
    expect(idb.ops).toEqual([{ op: 'set', key: partitionKeyOf('东-b'), chars: JSON.stringify('东-b').length }])
    expect(await storage.getItem('fe2-west')).toStrictEqual(west)
  })

  it('无事可做的 flush 零 I/O：同一值重复登记不产生任何读写删', async () => {
    const { make } = await boot()
    const storage = make()
    storage.setItem(NAME, value({ a: 'a-1', b: 'b-1' }))
    await advance(1000)
    expect(setKeys()).toHaveLength(3)

    idb.ops.length = 0
    storage.setItem(NAME, value({ a: 'a-1', b: 'b-1' }))
    await advance(1000)
    expect(idb.ops).toEqual([])
  })

  it('只变更一个分区：恰好写它的分区键 1 个，清单与其他分区不重写', async () => {
    const { make } = await boot()
    const storage = make()
    storage.setItem(NAME, value({ a: 'a-1', b: 'b-1' }))
    await advance(1000)
    const keyA = partitionKeyOf('a-1')
    const keyB = partitionKeyOf('b-1')

    idb.ops.length = 0
    storage.setItem(NAME, value({ a: 'a-2', b: 'b-1' }))
    await advance(1000)
    expect(idb.ops).toEqual([{ op: 'set', key: keyA, chars: JSON.stringify('a-2').length }])
    expect(idb.data.get(keyA)).toBe(JSON.stringify('a-2'))
    expect(idb.data.get(keyB)).toBe(JSON.stringify('b-1'))
  })

  it('分区消失：清单列出但读不到（写清单前崩溃）→ 按缺失跳过不报错，下次 flush 只补写它', async () => {
    const { make } = await boot()
    const storage = make()
    storage.setItem(NAME, value({ a: 'a-1', b: 'b-1' }))
    await advance(1000)
    const keyA = partitionKeyOf('a-1')
    const manifestKey = setKeys().at(-1)!
    idb.data.delete(keyA)

    const again = make()
    expect(await again.getItem(NAME)).toStrictEqual(value({ b: 'b-1' }))

    idb.ops.length = 0
    again.setItem(NAME, value({ a: 'a-1', b: 'b-1' }))
    await advance(1000)
    expect(setKeys()).toEqual([keyA])
    expect(JSON.parse(idb.data.get(keyA)!)).toBe('a-1')
    expect(await make().getItem(NAME)).toStrictEqual(value({ a: 'a-1', b: 'b-1' }))
    expect(JSON.parse(idb.data.get(manifestKey)!).ids).toEqual(['a', 'b'])
  })

  it('分区损坏：读不出 JSON 的分区按缺失跳过并告警，其余分区照常装配', async () => {
    const { make } = await boot()
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
    const storage = make()
    storage.setItem(NAME, value({ a: 'a-1', b: 'b-1' }))
    await advance(1000)
    idb.data.set(partitionKeyOf('a-1'), '{坏 JSON')

    expect(await make().getItem(NAME)).toStrictEqual(value({ b: 'b-1' }))
    expect(warn).toHaveBeenCalledTimes(1)
  })

  it('removeItem：取消挂起的写入，删清单列出的全部分区 + 清单 + 旧单键；策略基线清空后下次 flush 全量重写', async () => {
    const { make, key } = await boot()
    const base = key(NAME)
    const storage = make()
    storage.setItem(NAME, value({ a: 'a-1', b: 'b-1' }))
    await advance(1000)
    const persistedKeys = setKeys()
    idb.data.set(base, JSON.stringify(value({ old: 'x' })))

    storage.setItem(NAME, value({ a: 'a-2', b: 'b-2' }))
    storage.removeItem(NAME)
    await advance(3000)
    expect(setKeys()).toEqual(persistedKeys)
    expect([...delKeys()].sort()).toEqual([...persistedKeys, base].sort())
    expect(idb.data.size).toBe(0)

    idb.ops.length = 0
    storage.setItem(NAME, value({ a: 'a-3' }))
    await advance(1000)
    expect(setKeys()).toHaveLength(2)
    expect(JSON.parse(idb.data.get(partitionKeyOf('a-3'))!)).toBe('a-3')
    expect(JSON.parse(idb.data.get(setKeys().at(-1)!)!).ids).toEqual(['a'])
  })

  it('串行队列：上一轮写未落定时到点的 flush 排在其后，并取最新登记值（旧值不覆盖新值）', async () => {
    const { make } = await boot()
    const storage = make()
    const held = gate(idb.set.getMockImplementation()!)
    idb.set.mockImplementationOnce(held.wrap)

    storage.setItem(NAME, value({ a: '旧-a', b: '旧-b' }))
    await advance(1000)
    expect(idb.set).toHaveBeenCalledTimes(1)

    const newer = value({ a: '新-a', b: '新-b' })
    storage.setItem(NAME, newer)
    await advance(1000)
    expect(idb.set).toHaveBeenCalledTimes(1)

    held.open()
    await settle()
    expect(idb.set).toHaveBeenCalledTimes(5)
    expect(JSON.parse(idb.data.get(partitionKeyOf('新-a'))!)).toBe('新-a')
    expect(JSON.parse(idb.data.get(partitionKeyOf('新-b'))!)).toBe('新-b')
    expect(await make().getItem(NAME)).toStrictEqual(newer)
  })

  it('水合未落定前不 flush：等 getItem 结束后再按最新值计划', async () => {
    const { make } = await boot()
    const held = gate(idb.get.getMockImplementation()!)
    idb.get.mockImplementationOnce(held.wrap)
    const storage = make()

    const reading = storage.getItem(NAME)
    storage.setItem(NAME, value({ a: '水合中登记' }))
    await advance(1500)
    expect(idb.set).not.toHaveBeenCalled()

    held.open()
    expect(await reading).toBeNull()
    await settle()
    expect(idb.set).toHaveBeenCalledTimes(2)
    expect(await make().getItem(NAME)).toStrictEqual(value({ a: '水合中登记' }))
  })

  it('键在 flush 起点一次解析：写循环挂起期间账户身份翻转，本轮写入仍落原命名空间', async () => {
    const { make, key, setCacheUserId } = await boot()
    setCacheUserId('u-fe2-before')
    const namespace = key(NAME)
    const held = gate(idb.set.getMockImplementation()!)
    idb.set.mockImplementationOnce(held.wrap)
    try {
      const storage = make()
      storage.setItem(NAME, value({ a: 'a-1', b: 'b-1' }))
      await advance(1000)
      setCacheUserId('u-fe2-after')
      expect(key(NAME)).not.toBe(namespace)

      held.open()
      await settle()
      expect(idb.set).toHaveBeenCalledTimes(3)
      for (const [k] of idb.set.mock.calls) expect(k.startsWith(namespace)).toBe(true)
    } finally {
      setCacheUserId(null)
    }
  })

  it('IndexedDB 写失败转内存降级：旧单键不从 IndexedDB 删除，本页读写走内存且值不丢', async () => {
    const { make, key } = await boot()
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
    const base = key(NAME)
    const storage = make()
    idb.data.set(base, JSON.stringify(value({ a: '旧-a' })))
    expect(await storage.getItem(NAME)).toStrictEqual(value({ a: '旧-a' }))

    idb.set.mockRejectedValueOnce(new Error('QuotaExceededError'))
    const next = value({ a: 'a-1', b: 'b-1' })
    storage.setItem(NAME, next)
    await advance(1000)
    expect(delKeys()).toEqual([])
    expect(idb.data.has(base)).toBe(true)
    expect(warn).toHaveBeenCalledTimes(1)
    expect(await storage.getItem(NAME)).toStrictEqual(next)
  })

  it('单轮 flush 内部抛错：留痕后放弃本轮，不阻断后续 flush', async () => {
    const { storageMod, make } = await boot()
    const error = vi.spyOn(console, 'error').mockImplementation(() => undefined)
    const strategy = demoStrategy()
    const plan = strategy.plan
    let first = true
    strategy.plan = (current) => {
      if (first) {
        first = false
        throw new Error('plan 炸了')
      }
      return plan(current)
    }
    const storage = storageMod.createDeferredIndexedDbStorage<DemoState>(undefined, () => strategy)
    storage.setItem(NAME, value({ a: 'a-1' }))
    await advance(1000)
    expect(error).toHaveBeenCalledTimes(1)
    expect(idb.set).not.toHaveBeenCalled()

    storage.setItem(NAME, value({ a: 'a-2' }))
    await advance(1000)
    expect(error).toHaveBeenCalledTimes(1)
    expect(await make().getItem(NAME)).toStrictEqual(value({ a: 'a-2' }))
  })
})
