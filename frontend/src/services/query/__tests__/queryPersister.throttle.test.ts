/** @feature FP-T12 前端适配 | @ci frontend-test */
/**
 * queryPersister 写入节流与负载裁剪
 *
 * 验证：尾随去抖（窗口内多次缓存变化合并为一次 IndexedDB 写入；隐藏/关闭前尾随
 * 写不丢）、轮询型 query 不进负载且其余 query 与库默认脱水深相等、恢复路径不变、
 * 切户后旧账户的挂起写不落入新命名空间。
 * 驱动面走真实链路：QueryClient + persistQueryClientSubscribe + fake-indexeddb，
 * 仅对 idb-keyval 的 set 打透传 spy 计写入次数。
 *
 * 假时钟下 IndexedDB 靠被伪造的 setImmediate 推进：读写须「先起 promise、再推进
 * 定时器」（settle），直接 await 会死锁。
 */
import fakeIndexedDB from 'fake-indexeddb'
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from 'vitest'
import { queryKeys } from '@/services/query/queryKeys'
import type { PersistedClient } from '@tanstack/react-query-persist-client'
import type * as idbKeyval from 'idb-keyval'

;(globalThis as { indexedDB?: unknown }).indexedDB = fakeIndexedDB

const POLLING_KEYS = [queryKeys.pipelineStates, queryKeys.pipelineAllTasks]

/** 取一代全新的 persister 模块实例（同代取 react-query 与命名空间模块）。
 * idb-keyval 的 set 换成透传 spy：每代独立计数，上一代实例（其生命周期监听仍
 * 挂在 document/window 上）的写入不计入本代。 */
async function loadPersister() {
  vi.resetModules()
  let setSpy!: Mock<typeof idbKeyval.set>
  vi.doMock('idb-keyval', async () => {
    const actual = await vi.importActual<typeof idbKeyval>('idb-keyval')
    setSpy = vi.fn(actual.set)
    return { ...actual, set: setSpy }
  })
  const persisterMod = await import('@/services/query/queryPersister')
  const scopedMod = await import('@/utils/userScopedStorage')
  const reactQuery = await import('@tanstack/react-query')
  const persistClient = await import('@tanstack/react-query-persist-client')
  return {
    persister: persisterMod.queryPersister,
    setSpy,
    setCacheUserId: scopedMod.setCacheUserId,
    reactQuery,
    persistClient,
  }
}

type Ctx = Awaited<ReturnType<typeof loadPersister>>
let ctx: Ctx

/** 在假时钟下等一次 IndexedDB 读落定（顺带触发其间到点的定时器） */
async function readPersisted(): Promise<PersistedClient | undefined> {
  const reading = Promise.resolve(ctx.persister.restoreClient())
  await vi.runAllTimersAsync()
  return reading
}

/** 在假时钟下等一次缓存删除落定 */
async function clearPersisted(): Promise<void> {
  const clearing = Promise.resolve(ctx.persister.removeClient())
  await vi.runAllTimersAsync()
  await clearing
}

/** 测试用 QueryClient：关闭查询垃圾回收（gcTime Infinity）。「跑完所有定时器」
 * 时 5 分钟后的 GC 移除事件本身也是一次缓存变化，会 fake 出与被测行为无关的写入。 */
function newClient(): InstanceType<typeof ctx.reactQuery.QueryClient> {
  return new ctx.reactQuery.QueryClient({ defaultOptions: { queries: { gcTime: Infinity } } })
}

function setVisibility(state: 'visible' | 'hidden'): void {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state })
  document.dispatchEvent(new Event('visibilitychange'))
}

beforeEach(async () => {
  vi.useFakeTimers()
  localStorage.clear()
  ctx = await loadPersister()
  // 每例干净 IndexedDB（fake-indexeddb 全局实例跨例共享）
  ctx.setSpy.mockClear()
  await clearPersisted()
  ctx.setSpy.mockClear()
})

afterEach(async () => {
  // 各代实例的挂起写一律落定，防跨用例串写；再卸掉假时钟（未到点的定时器随之作废）
  window.dispatchEvent(new Event('pagehide'))
  await vi.runAllTimersAsync()
  delete (document as { visibilityState?: unknown }).visibilityState
  vi.useRealTimers()
})

describe('queryPersister 写入节流（尾随去抖）', () => {
  it('1s 内 10 次缓存变化只落盘 1 次，落盘的是最后一次状态', async () => {
        const queryClient = newClient()
    const unsubscribe = ctx.persistClient.persistQueryClientSubscribe({
      queryClient,
      persister: ctx.persister,
      buster: 'debounce',
    })

    // 10 次变化分布在 1s 内（0ms…900ms）
    for (let i = 1; i <= 10; i++) {
      queryClient.setQueryData(queryKeys.sessions, [{ id: `s${i}` }])
      if (i < 10) await vi.advanceTimersByTimeAsync(100)
    }
    expect(ctx.setSpy).not.toHaveBeenCalled()

    await vi.runOnlyPendingTimersAsync()
    expect(ctx.setSpy).toHaveBeenCalledTimes(1)
    // 窗口结束后无新变化：不再写
    await vi.advanceTimersByTimeAsync(60_000)
    expect(ctx.setSpy).toHaveBeenCalledTimes(1)

    const restored = await readPersisted()
    const target = newClient()
    ctx.reactQuery.hydrate(target, restored!.clientState)
    expect(target.getQueryData(queryKeys.sessions)).toEqual([{ id: 's10' }])
    unsubscribe()
  })

  it('窗口未结束时页面隐藏（visibilitychange→hidden）：尾随写立即落盘且到点不重复写', async () => {
        const queryClient = newClient()
    const unsubscribe = ctx.persistClient.persistQueryClientSubscribe({
      queryClient,
      persister: ctx.persister,
      buster: 'hidden',
    })
    queryClient.setQueryData(queryKeys.sessions, [{ id: 's1' }])
    await vi.advanceTimersByTimeAsync(400)
    queryClient.setQueryData(queryKeys.agents, [{ id: 'a1' }])
    expect(ctx.setSpy).not.toHaveBeenCalled()

    setVisibility('hidden')
    await vi.runAllTimersAsync()
    expect(ctx.setSpy).toHaveBeenCalledTimes(1)

    const restored = await readPersisted()
    const target = newClient()
    ctx.reactQuery.hydrate(target, restored!.clientState)
    expect(target.getQueryData(queryKeys.sessions)).toEqual([{ id: 's1' }])
    expect(target.getQueryData(queryKeys.agents)).toEqual([{ id: 'a1' }])

    // 被提前落盘的尾随写到点不再写第二次
    await vi.advanceTimersByTimeAsync(60_000)
    expect(ctx.setSpy).toHaveBeenCalledTimes(1)
    unsubscribe()
  })

  it('窗口未结束时页面关闭（pagehide）：尾随写立即落盘', async () => {
        const queryClient = newClient()
    const unsubscribe = ctx.persistClient.persistQueryClientSubscribe({
      queryClient,
      persister: ctx.persister,
      buster: 'pagehide',
    })
    queryClient.setQueryData(queryKeys.sessions, [{ id: 'last' }])
    expect(ctx.setSpy).not.toHaveBeenCalled()

    window.dispatchEvent(new Event('pagehide'))
    await vi.runAllTimersAsync()
    expect(ctx.setSpy).toHaveBeenCalledTimes(1)

    const restored = await readPersisted()
    expect(restored?.buster).toBe('pagehide')
    expect(restored?.clientState.queries.map((q) => q.queryKey)).toEqual([queryKeys.sessions])
    unsubscribe()
  })

  it('无挂起写时隐藏/关闭不产生写入', async () => {
    setVisibility('hidden')
    window.dispatchEvent(new Event('pagehide'))
    await vi.runAllTimersAsync()
    expect(ctx.setSpy).not.toHaveBeenCalled()
  })

  it('persistClient 的返回 Promise 在落盘完成后才 resolve', async () => {
    const { dehydrate } = ctx.reactQuery
    const queryClient = newClient()
    queryClient.setQueryData(queryKeys.sessions, [{ id: 's1' }])
    let settled = false
    const saving = Promise.resolve(
      ctx.persister.persistClient({ buster: 'await', timestamp: 1, clientState: dehydrate(queryClient) }),
    ).then(() => {
      settled = true
    })

    await vi.advanceTimersByTimeAsync(500)
    expect(settled).toBe(false)

    // 跑完全部定时器：去抖窗到点 + 其后 IndexedDB 写入的异步链
    await vi.runAllTimersAsync()
    await saving
    expect(settled).toBe(true)
    expect(ctx.setSpy).toHaveBeenCalledTimes(1)
  })

  it('removeClient 取消挂起写：删除后不被尾随写回', async () => {
    const { dehydrate } = ctx.reactQuery
    const queryClient = newClient()
    queryClient.setQueryData(queryKeys.sessions, [{ id: 's1' }])
    void ctx.persister.persistClient({
      buster: 'removed',
      timestamp: 1,
      clientState: dehydrate(queryClient),
    })

    await clearPersisted()

    expect(ctx.setSpy).not.toHaveBeenCalled()
    await expect(readPersisted()).resolves.toBeUndefined()
  })
})

describe('queryPersister 负载裁剪（轮询型 query 不持久化）', () => {
  it('轮询型 query 不进持久化负载；其余 query 与库默认脱水深相等', async () => {
    const { dehydrate } = ctx.reactQuery
    const queryClient = newClient()
    queryClient.setQueryData(queryKeys.pipelineStates, { 'p-1': { status: 'running' } })
    queryClient.setQueryData(queryKeys.pipelineAllTasks, [{ id: 'task-1', status: 'queued' }])
    // 清单外的同族轮询快照：保持持久化
    queryClient.setQueryData(queryKeys.pipelineRuns, { 'p-1': { status: 'succeeded' } })
    queryClient.setQueryData(queryKeys.sessions, [{ id: 's-1', title: '会话一' }])
    queryClient.setQueryData(queryKeys.agentsManager('de'), [{ id: 'a-1' }])
    // 库默认全量脱水 = 裁剪前的负载
    const reference = dehydrate(queryClient)

    const saving = ctx.persistClient.persistQueryClientSave({
        queryClient,
        persister: ctx.persister,
        buster: 'trim',
    })
    await vi.runAllTimersAsync()
    await saving

    const restored = await readPersisted()
    const keyOf = (queryKey: readonly unknown[]) => JSON.stringify(queryKey)
    const volatile = new Set(POLLING_KEYS.map(keyOf))
    const persistedKeys = restored!.clientState.queries.map((q) => keyOf(q.queryKey))
    for (const pollingKey of POLLING_KEYS) {
      expect(persistedKeys).not.toContain(keyOf(pollingKey))
    }
    expect(restored!.clientState.queries).toEqual(
      reference.queries.filter((q) => !volatile.has(keyOf(q.queryKey))),
    )
    expect(restored!.clientState.mutations).toEqual(reference.mutations)
    expect(restored!.buster).toBe('trim')
  })

  it('恢复路径不变：hydrate 到新 QueryClient 后非轮询数据可读、轮询型不可见', async () => {
    const { hydrate } = ctx.reactQuery
    const source = newClient()
    source.setQueryData(queryKeys.sessions, [{ id: 's-1', title: '会话一' }])
    source.setQueryData(queryKeys.pipelineStates, { 'p-1': { status: 'running' } })
    const saving = ctx.persistClient.persistQueryClientSave({
        queryClient: source,
        persister: ctx.persister,
        buster: 'restore',
    })
    await vi.runAllTimersAsync()
    await saving

    const restored = await readPersisted()
    expect(restored).toBeDefined()
    const target = newClient()
    hydrate(target, restored!.clientState)
    expect(target.getQueryData(queryKeys.sessions)).toEqual([{ id: 's-1', title: '会话一' }])
    expect(target.getQueryData(queryKeys.pipelineStates)).toBeUndefined()
  })
})

describe('queryPersister 挂起写的账户归属', () => {
  it.each([
    { label: '切户 u-alpha→u-beta', next: 'u-beta' },
    { label: '登出 u-alpha→匿名', next: null },
  ])('$label：旧账户的挂起写到点不落盘；新身份下的变化照常落盘', async ({ next }) => {
    const queryClient = newClient()
    const unsubscribe = ctx.persistClient.persistQueryClientSubscribe({
      queryClient,
      persister: ctx.persister,
      buster: 'flip',
    })

    ctx.setCacheUserId('u-alpha')
    queryClient.setQueryData(queryKeys.sessions, [{ id: 'alpha-private' }])
    // 与生产翻转同序（cacheBoundary.purgeAll）：翻转前先清内存查询缓存
    queryClient.removeQueries()
    ctx.setCacheUserId(next)
    await vi.runAllTimersAsync()
    expect(ctx.setSpy).not.toHaveBeenCalled()
    await expect(readPersisted()).resolves.toBeUndefined()
    // 旧账户的键也不被挂起写复活
    ctx.setCacheUserId('u-alpha')
    await expect(readPersisted()).resolves.toBeUndefined()
    ctx.setCacheUserId(next)

    queryClient.setQueryData(queryKeys.agents, [{ id: 'fresh' }])
    await vi.runOnlyPendingTimersAsync()
    expect(ctx.setSpy).toHaveBeenCalledTimes(1)
    const restored = await readPersisted()
    expect(restored!.clientState.queries.map((q) => q.queryKey)).toEqual([queryKeys.agents])
    unsubscribe()
  })
})
