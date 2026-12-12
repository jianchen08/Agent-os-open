// @feature: FP-0.2.二 前端持久化内存修复 | @ci: frontend-test
// 调度方独立验收探针（不入库）：登出/切户清缓存是否命中调用时的身份命名空间。
// 契约出处：frontend/src/services/auth/cacheBoundary.ts purgeAll 注释——
// “必须在身份翻转前调用（旧身份在场时 clearStorage 才命中旧账户的键）”。
import { describe, it, expect, afterEach, vi } from 'vitest'
import { settle } from './helpers/idbKeyvalMock'
import type { PartitionStrategy } from '@/utils/indexedDbStorage'
import type { StorageValue } from 'zustand/middleware'

const idb = await vi.hoisted(async () => (await import('./helpers/idbKeyvalMock')).createIdbKeyvalMock())
vi.mock('idb-keyval', () => ({ get: idb.get, set: idb.set, del: idb.del, createStore: idb.createStore }))

const NAME = 'accept-purge-demo'
interface DemoState {
  parts: Record<string, string>
}
type DemoValue = StorageValue<DemoState>

function demoStrategy(): PartitionStrategy<DemoState> {
  let written: Record<string, string> = {}
  return {
    readPartitionIds: (raw) => (raw as { ids: string[] }).ids,
    assemble: (raw, parts) => {
      const state: DemoState = { parts: {} }
      for (const { id, data } of parts) state.parts[id] = data as string
      written = { ...state.parts }
      return { state, version: (raw as { version: number }).version }
    },
    plan: (current) => {
      const ids = Object.keys(current.state.parts)
      const plan = {
        head: JSON.stringify({ version: current.version, ids }),
        writes: ids
          .filter((id) => written[id] !== current.state.parts[id])
          .map((id) => ({ id, text: JSON.stringify(current.state.parts[id]) })),
        deletes: Object.keys(written).filter((id) => !(id in current.state.parts)),
      }
      written = { ...current.state.parts }
      return plan
    },
    reset: () => {
      written = {}
    },
  }
}

afterEach(() => {
  vi.useRealTimers()
})

describe('登出/切户清缓存的身份命名空间', () => {
  it('对照：removeItem 时身份不变 → 该身份的清单与分区全部删除', async () => {
    vi.useFakeTimers()
    vi.resetModules()
    const [storageMod, scopeMod] = await Promise.all([
      import('@/utils/indexedDbStorage'),
      import('@/utils/userScopedStorage'),
    ])
    scopeMod.setCacheUserId('u-alpha')
    const storage = storageMod.createDeferredIndexedDbStorage<DemoState>(undefined, demoStrategy)
    storage.setItem(NAME, { state: { parts: { a: 'x', b: 'y' } }, version: 1 } satisfies DemoValue)
    await vi.advanceTimersByTimeAsync(1000)
    await settle()
    const before = [...idb.data.keys()].filter((k) => k.startsWith('ag-u:u-alpha:')).sort()
    expect(before.length).toBeGreaterThan(0)

    storage.removeItem(NAME)
    await settle()

    expect([...idb.data.keys()].filter((k) => k.startsWith('ag-u:u-alpha:'))).toEqual([])
  })

  it.each([
    { label: '登出（purgeAll 后同步落匿名）', next: null },
    { label: '切户（purgeAll 后同步落 u-beta）', next: 'u-beta' },
  ])('$label：删除必须命中调用时的身份命名空间', async ({ next }) => {
    vi.useFakeTimers()
    idb.data.clear()
    vi.resetModules()
    const [storageMod, scopeMod] = await Promise.all([
      import('@/utils/indexedDbStorage'),
      import('@/utils/userScopedStorage'),
    ])
    scopeMod.setCacheUserId('u-alpha')
    const storage = storageMod.createDeferredIndexedDbStorage<DemoState>(undefined, demoStrategy)
    storage.setItem(NAME, { state: { parts: { a: 'x', b: 'y' } }, version: 1 } satisfies DemoValue)
    await vi.advanceTimersByTimeAsync(1000)
    await settle()
    const before = [...idb.data.keys()].filter((k) => k.startsWith('ag-u:u-alpha:')).sort()
    expect(before.length).toBeGreaterThan(0)

    // 与 transitionCacheUser 同序：先 purge（clearStorage → removeItem），紧接着同步翻转身份
    storage.removeItem(NAME)
    scopeMod.setCacheUserId(next)
    await settle()

    const leftover = [...idb.data.keys()].filter((k) => k.startsWith('ag-u:u-alpha:')).sort()
    expect(leftover).toEqual([])
  })
})
