/**
 * TanStack Query 持久化 persister（IndexedDB）
 *
 * 把 query cache 落 IndexedDB，页面刷新后恢复缓存实现「秒开 + 后台刷新」。
 * 与消息缓存（utils/indexedDbStorage.ts）共用 app-db 库但 key 独立，互不影响。
 *
 * 写入时机：尾随去抖——窗口内的多次缓存变化合并为窗口结束时的一次写入；窗口
 * 未结束时页面隐藏/关闭即立即落盘（尾随写不丢）。
 *
 * 负载：轮询型 query 不进持久化负载（见 VOLATILE_QUERY_KEYS），其余 query 与
 * 缓存内容一致；恢复路径与写入时机无关，刷新后照常 hydrate。
 *
 * 容错语义：IndexedDB 写失败（隐私模式/配额）时静默降级为本次会话无持久化，
 * 不阻断业务（刷新后回到无缓存首次加载，等同消息缓存的内存降级策略）。
 */

import { createAsyncStoragePersister } from '@tanstack/query-async-storage-persister'
import { get, set, del, createStore } from 'idb-keyval'
import { queryKeys } from '@/services/query/queryKeys'
import { userScopedKey } from '@/utils/userScopedStorage'
import type { PersistedClient, Persister } from '@tanstack/react-query-persist-client'

const idbStore = createStore('app-db', 'kv')

/** 持久缓存键统一走账户命名空间（隔离执法点①）：queryPersister 的 key 选项
 * 是业务名，落盘/读取经 userScopedKey 注入账户前缀——切户后旧账户 query 缓存
 * 对新账户不可达（App.tsx 启动即 hydrate 全量 query 缓存先于认证，不隔离则
 * 旧账户会话/任务列表闪现）。 */
async function getItem(key: string): Promise<string | null> {
  try {
    return (await get<string>(userScopedKey(key), idbStore)) ?? null
  } catch {
    return null
  }
}

async function setItem(key: string, value: string): Promise<void> {
  try {
    await set(userScopedKey(key), value, idbStore)
  } catch {
    // 静默降级：持久化失败仅丢失刷新后的缓存秒开，不影响运行时数据
  }
}

async function removeItem(key: string): Promise<void> {
  try {
    await del(userScopedKey(key), idbStore)
  } catch {
    // 同上，删除失败无业务影响
  }
}

/** 导出供容错单测：IndexedDB 不可用时三操作均不抛、不阻断业务 */
export const queryPersisterStorage = { getItem, setItem, removeItem }

const CACHE_KEY = 'tanstack-query-cache'

/** 尾随去抖窗口 */
const PERSIST_DEBOUNCE_MS = 1000

/** 不持久化的轮询型 query：定时全量重拉的快照，落盘即过期，却占持久化负载的大头 */
const VOLATILE_QUERY_KEYS: ReadonlyArray<readonly unknown[]> = [
  queryKeys.pipelineStates,
  queryKeys.pipelineAllTasks,
]

/** 前缀匹配的轮询型 query（带参子键，键长不定）：states 详情按需点拉等
 *  （FE-10）——按管道分条的快照同样落盘即过期 */
const VOLATILE_QUERY_KEY_PREFIXES: ReadonlyArray<readonly unknown[]> = [
  queryKeys.pipelineStateDetailPrefix,
]

const storagePersister = createAsyncStoragePersister({
  key: CACHE_KEY,
  storage: { getItem, setItem, removeItem },
  // 写入时机由下方去抖器掌握，库内节流关闭
  throttleTime: 0,
})

function isVolatileQuery(queryKey: readonly unknown[]): boolean {
  const exact = VOLATILE_QUERY_KEYS.some(
    (volatile) => volatile.length === queryKey.length && volatile.every((part, i) => part === queryKey[i]),
  )
  if (exact) return true
  return VOLATILE_QUERY_KEY_PREFIXES.some(
    (prefix) =>
      queryKey.length > prefix.length && prefix.every((part, i) => part === queryKey[i]),
  )
}

/** 剔除轮询型 query 后的持久化负载（无轮询型 query 时原样返回） */
function toPersistable(client: PersistedClient): PersistedClient {
  const queries = client.clientState.queries
  if (!queries.some((query) => isVolatileQuery(query.queryKey))) return client
  return {
    ...client,
    clientState: {
      ...client.clientState,
      queries: queries.filter((query) => !isVolatileQuery(query.queryKey)),
    },
  }
}

/** 挂起写入：窗口内多次 persistClient 只保留最后一次快照；storageKey 定格快照
 * 所属的账户命名空间。resolvers 是各次 persistClient 返回的 Promise 的放行点。 */
let pending: {
  client: PersistedClient
  storageKey: string
  resolvers: Array<() => void>
} | null = null
let timer: ReturnType<typeof setTimeout> | null = null

/** 把挂起写入落盘（无挂起时无操作） */
function flush(): void {
  if (timer !== null) {
    clearTimeout(timer)
    timer = null
  }
  if (!pending) return
  const { client, storageKey, resolvers } = pending
  pending = null
  const settle = (): void => {
    for (const resolve of resolvers) resolve()
  }
  // 账户命名空间已翻转（切户/登出）：挂起快照属于旧账户，不写入新命名空间
  if (storageKey !== userScopedKey(CACHE_KEY)) {
    settle()
    return
  }
  // 写失败已由存储层静默降级，落盘与否都放行等待方
  void Promise.resolve(storagePersister.persistClient(client)).then(settle, settle)
}

/** 丢弃挂起写入（删除缓存后不得被尾随写回） */
function cancelPending(): void {
  if (timer !== null) {
    clearTimeout(timer)
    timer = null
  }
  const resolvers = pending?.resolvers ?? []
  pending = null
  for (const resolve of resolvers) resolve()
}

if (typeof document !== 'undefined') {
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') flush()
  })
}
if (typeof window !== 'undefined') {
  window.addEventListener('pagehide', () => flush())
}

export const queryPersister: Persister = {
  /** 返回的 Promise 在该次快照落盘后 resolve */
  persistClient(client: PersistedClient): Promise<void> {
    const snapshot = toPersistable(client)
    if (pending) {
      pending.client = snapshot
      pending.storageKey = userScopedKey(CACHE_KEY)
    } else {
      pending = { client: snapshot, storageKey: userScopedKey(CACHE_KEY), resolvers: [] }
      timer = setTimeout(flush, PERSIST_DEBOUNCE_MS)
    }
    const queued = pending
    return new Promise<void>((resolve) => {
      queued.resolvers.push(resolve)
    })
  },
  restoreClient: async () => storagePersister.restoreClient(),
  removeClient(): Promise<void> {
    cancelPending()
    return Promise.resolve(storagePersister.removeClient())
  },
}
