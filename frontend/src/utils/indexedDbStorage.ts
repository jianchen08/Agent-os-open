/**
 * IndexedDB 持久化 storage adapter
 *
 * 为 zustand persist 提供 StateStorage（getItem/setItem/removeItem），
 * 数据落 IndexedDB（GB 级容量、异步不阻塞 UI），替代 localStorage 存大体积消息缓存。
 *
 * 设计要点：
 * - 复用 persistThrottle 节流：流式高频写入合并为最后一次落盘。
 * - 容错降级：IndexedDB 不可用（隐私模式 / Safari 极端限制）时回退到内存 Map，
 *   业务不阻断（语义等同 localStorage 配额耗尽的容错：丢失仅限本次会话，刷新后从 API 重载）。
 */

import { get, set, del, createStore } from 'idb-keyval'
import { createJSONStorage } from 'zustand/middleware'
import { createPersistThrottle } from './persistThrottle'
import { userScopedKey } from './userScopedStorage'
import type { PersistStorage, StorageValue } from 'zustand/middleware'

/** 复用的 IndexedDB keyval store 句柄（库名 / store 名固定） */
const idbStore = createStore('app-db', 'kv')

/** 内存降级存储：IndexedDB 不可用时的回退（仅本次会话有效，刷新丢失） */
const memoryFallback = new Map<string, string>()
let useMemoryFallback = false

/** 标记并返回是否已进入内存降级模式（首次失败时记一次日志） */
function markMemoryFallback(): void {
  if (useMemoryFallback) return
  useMemoryFallback = true
  console.warn(
    '[indexedDbStorage] IndexedDB 不可用，消息缓存降级为内存模式（刷新后从 API 重新加载）',
  )
}

// 容错原语按物理键操作：分键落盘的写循环跨多个 await，键必须由调用方在循环起点
// 一次解析（账户身份在 await 之间翻转时，旧身份的写入不得漂移到新身份命名空间）。

/** 容错 get：IndexedDB 失败则读内存降级 */
async function safeGetByKey(key: string): Promise<string | null> {
  if (useMemoryFallback) return memoryFallback.get(key) ?? null
  try {
    const val = await get<string>(key, idbStore)
    return val ?? null
  } catch {
    markMemoryFallback()
    return memoryFallback.get(key) ?? null
  }
}

/** 容错 set：IndexedDB 失败则写内存降级 */
async function safeSetByKey(key: string, value: string): Promise<void> {
  if (useMemoryFallback) {
    memoryFallback.set(key, value)
    return
  }
  try {
    await set(key, value, idbStore)
  } catch {
    markMemoryFallback()
    memoryFallback.set(key, value)
  }
}

/** 容错 del：IndexedDB 失败则删内存降级 */
async function safeDelByKey(key: string): Promise<void> {
  if (useMemoryFallback) {
    memoryFallback.delete(key)
    return
  }
  try {
    await del(key, idbStore)
  } catch {
    markMemoryFallback()
    memoryFallback.delete(key)
  }
}

/** 容错 get：键经 userScopedKey 注入账户命名空间（隔离执法点①）——消息缓存按登录
 *  账户隔离，切户后读不到旧账户缓存。 */
async function safeGet(name: string): Promise<string | null> {
  return safeGetByKey(userScopedKey(name))
}

/** 容错 set：键经 userScopedKey 注入账户命名空间 */
async function safeSet(name: string, value: string): Promise<void> {
  await safeSetByKey(userScopedKey(name), value)
}

/** 容错 del：键经 userScopedKey 注入账户命名空间 */
async function safeDel(name: string): Promise<void> {
  await safeDelByKey(userScopedKey(name))
}

/** 节流器：窗口内多次 setItem 合并为最后一次落盘（流式高频写入合并） */
const throttle = createPersistThrottle((name, value) => safeSet(name, value))

/**
 * zustand persist 可用的 StateStorage（经 createJSONStorage 包装，
 * 自动处理 JSON 序列化 / 反序列化）。
 *
 * - getItem：异步读取，失败降级内存。
 * - setItem：走节流（trailing 合并），避免流式逐次落盘。
 * - removeItem：取消挂起的节流写入后删除，防止 remove 后又被 trailing 写回。
 */
export const indexedDbStorage = createJSONStorage(() => ({
  getItem: (name) => safeGet(name),
  setItem: (name, value) => {
    throttle.schedule(name, value)
  },
  removeItem: (name) => {
    throttle.cancel()
    void safeDel(name)
  },
}))

/** 分区原文解析后的值（读路径交给策略装配） */
export interface PartitionRecord {
  /** 分区 id */
  id: string
  /** 分区原文解析出的 JSON 值 */
  data: unknown
}

/** 一次 flush 的落盘计划（策略在 flush 时计算） */
export interface PartitionPlan {
  /** 清单原文；null = 与已落盘清单一致，无需重写 */
  head: string | null
  /** 需写入的分区（全文） */
  writes: ReadonlyArray<{ id: string; text: string }>
  /** 需删除的分区 id */
  deletes: readonly string[]
}

/**
 * 分键策略：把一个 store 的落盘值切成「清单 + 若干分区」并反向装配。
 * 清单是提交指针（版本 / 全局小字段 / 分区 id 列表），分区各自成键——
 * flush 只写有变更的分区，不再整份重写。
 */
export interface PartitionStrategy<S> {
  /** 清单 → 需加载的分区 id */
  readPartitionIds(head: unknown): string[]
  /** 清单 + 已读到的分区 → 落盘值；读不到的分区不在 parts 里 */
  assemble(head: unknown, parts: ReadonlyArray<PartitionRecord>): StorageValue<S>
  /** flush 时计算本轮落盘计划 */
  plan(value: StorageValue<S>): PartitionPlan
  /** 清空策略内的已落盘基线（removeItem 后调用） */
  reset(): void
}

/** 清单键与分区键：均接在 store 的账户命名空间键之后 */
const MANIFEST_SUFFIX = '::manifest'
const PARTITION_PREFIX = '::p:'
const manifestKeyOf = (base: string): string => base + MANIFEST_SUFFIX
const partitionKeyOf = (base: string, id: string): string => base + PARTITION_PREFIX + id

/**
 * 延迟序列化的 PersistStorage（大快照 store 专用，2026-11-12 内存修复）。
 *
 * zustand persist 在每次 setState 都会调 storage.setItem，经 createJSONStorage
 * 的路径会同步 JSON.stringify 整个快照——流式高频写入（每帧文本追加 +
 * tool_progress 直写）下每秒数十次全量序列化，GB 级短命大字符串分配是渲染
 * 进程内存突刺（250MB→2.4GB）的主因。本 factory 把序列化挪到节流 flush 时：
 * setItem 只登记最新快照引用（零拷贝零序列化），到点统一落盘。
 *
 * 两种落盘布局：
 * - 不传 partitions：finalize 在 flush 时执行，整份快照序列化成单键。
 * - 传 partitions（策略工厂，每个 store name 各建一份策略）：按策略分键。落盘顺序
 *   固定为「删淘汰分区 → 写变更分区 → 写清单 → 删旧单键」——清单是提交指针且最后写，
 *   任何一步中断时盘上要么是上一份完整状态、要么是清单指向的分区全部已落盘的状态；
 *   读到清单列出但缺失的分区按缺失处理，下次 flush 补写。首次水合若读到的是单键
 *   形态的旧快照，写完分键后删除它。
 *
 * 每个 store name 的登记值、水合与分键基线互不串扰。
 */
export function createDeferredIndexedDbStorage<S>(
  finalize: (value: StorageValue<S>) => StorageValue<S> = (value) => value,
  partitions: (() => PartitionStrategy<S>) | null = null,
): PersistStorage<S> {
  if (partitions !== null) return createPartitionedStorage(partitions)
  const throttle = createPersistThrottle((name: string, value: StorageValue<S>) => {
    void safeSet(name, JSON.stringify(finalize(value)))
  })
  return {
    getItem: async (name: string) => {
      const raw = await safeGet(name)
      return raw === null ? null : (JSON.parse(raw) as StorageValue<S>)
    },
    setItem: (name: string, value: StorageValue<S>) => {
      // 只登记引用：序列化与落盘延迟到节流 flush（见函数头注释）
      throttle.schedule(name, value)
    },
    removeItem: (name: string) => {
      throttle.cancel()
      void safeDel(name)
    },
  }
}

/** 分键布局下每个 store name 一份的状态 */
interface PartitionSlot<S> {
  strategy: PartitionStrategy<S>
  /** 最近一次登记的值。flush 执行时取它而不是节流缓冲里的旧值：排队等水合 / 等上一轮
   *  写完期间状态可能已前进，旧值会把已删除的分区写回去 */
  latest: StorageValue<S> | null
  /** 在途的水合读取；flush 必须等它落定（基线以读到的盘面为准） */
  hydrating: Promise<void> | null
  /** 已落盘清单原文（null = 无清单）——removeItem 据此找到要删的分区 */
  manifestRaw: string | null
  /** 本次水合读到的是单键形态的旧快照：分键写完后删除它 */
  legacyPending: boolean
}

/** 逐出前的强制 flush 句柄（每 name 一份，分键存储创建 slot 时登记）——
 *  flushPartitionedStorageNow 按名取用；FE-9 的「逐出先落盘」前置。 */
const partitionedFlushHandles = new Map<string, () => Promise<void>>()

/**
 * 强制把该 store 挂起的落盘写完（FE-9 逐出前置）：节流缓冲立刻排空进写队列，
 * 并等待共享写队列到达本次排空作业的末尾——返回即盘面已持有调用时点之前
 * 的全部变更。未登记（非分键 store / 从未触碰）立即返回。
 */
export async function flushPartitionedStorageNow(name: string): Promise<void> {
  const flushNow = partitionedFlushHandles.get(name)
  if (flushNow) await flushNow()
}

/**
 * 按需读一个分区原文（FE-9 水合读侧）：只存盘的管道在打开/收到事件时由
 * pipelineMessageCache 读回单个分区，不再走整份快照水合。键布局与分键落盘
 * 同源（清单键 + 分区前缀）；读不到（含旧单键形态、分区缺失）返回 null。
 */
export async function readStoredPartitionRaw(name: string, id: string): Promise<string | null> {
  const base = userScopedKey(name)
  return safeGetByKey(partitionKeyOf(base, id))
}

function createPartitionedStorage<S>(createStrategy: () => PartitionStrategy<S>): PersistStorage<S> {
  const slots = new Map<string, PartitionSlot<S>>()
  const slotOf = (name: string): PartitionSlot<S> => {
    let slot = slots.get(name)
    if (slot === undefined) {
      slot = {
        strategy: createStrategy(),
        latest: null,
        hydrating: null,
        manifestRaw: null,
        legacyPending: false,
      }
      slots.set(name, slot)
      partitionedFlushHandles.set(name, () => flushNowFor(name))
    }
    return slot
  }
  /** 串行写队列（全部 name 共用）：一轮 flush 是多步异步写，两轮交错会让旧内容覆盖新
   *  内容；removeItem 也排在这条队列上，保证删除之后不再有本页发起的写回 */
  let queue: Promise<void> = Promise.resolve()

  const enqueue = (slot: PartitionSlot<S>, job: () => Promise<void>): void => {
    queue = queue
      .then(() => slot.hydrating)
      .then(job)
      .catch((error: unknown) => {
        // 一轮作业（flush / removeItem）中途抛错：留痕并放弃剩余步骤，队列不断裂。
        // 已写入盘面的部分不回滚；flush 的基线在计划期已提交，被放弃的变更不自动
        // 重试，等同该轮写失败丢本轮（与单键版 IndexedDB 写失败的容错语义一致）
        console.error('[indexedDbStorage] 落盘作业失败，本轮放弃', error)
      })
  }

  async function read(name: string, slot: PartitionSlot<S>): Promise<StorageValue<S> | null> {
    const base = userScopedKey(name)
    const headRaw = await safeGetByKey(manifestKeyOf(base))
    if (headRaw === null) {
      slot.manifestRaw = null
      const legacyRaw = await safeGetByKey(base)
      slot.legacyPending = legacyRaw !== null
      return legacyRaw === null ? null : (JSON.parse(legacyRaw) as StorageValue<S>)
    }
    slot.manifestRaw = headRaw
    const head: unknown = JSON.parse(headRaw)
    const ids = slot.strategy.readPartitionIds(head)
    const texts = await Promise.all(ids.map((id) => safeGetByKey(partitionKeyOf(base, id))))
    const parts: PartitionRecord[] = []
    texts.forEach((text, index) => {
      if (text === null) return
      try {
        parts.push({ id: ids[index], data: JSON.parse(text) as unknown })
      } catch (error) {
        // 损坏的分区按缺失处理：装配结果里没有它，下次 flush 会重写
        console.warn(`[indexedDbStorage] 分区原文损坏，按缺失处理：${ids[index]}`, error)
      }
    })
    return slot.strategy.assemble(head, parts)
  }

  /** 一轮 flush 作业（节流 trailing 与逐出强制 flushNowFor 共用同一份写逻辑） */
  async function runFlushJob(name: string): Promise<void> {
    const slot = slotOf(name)
    if (slot.latest === null) return
    const base = userScopedKey(name)
    const plan = slot.strategy.plan(slot.latest)
    if (plan.head === null && plan.writes.length === 0 && plan.deletes.length === 0 && !slot.legacyPending) {
      return
    }
    for (const id of plan.deletes) await safeDelByKey(partitionKeyOf(base, id))
    for (const write of plan.writes) await safeSetByKey(partitionKeyOf(base, write.id), write.text)
    if (plan.head !== null) {
      await safeSetByKey(manifestKeyOf(base), plan.head)
      slot.manifestRaw = plan.head
    }
    // 旧单键只在分键与清单都写完后删除；写失败转内存降级时不会动 IndexedDB 上的它
    if (slot.legacyPending && slot.manifestRaw !== null) {
      await safeDelByKey(base)
      slot.legacyPending = false
    }
  }

  /** 本实例自己的节流窗口：窗口内只登记最新值，到点排一次落盘 */
  const flushThrottle = createPersistThrottle<StorageValue<S>>((name: string) => {
    enqueue(slotOf(name), () => runFlushJob(name))
  })

  /** 强制 flush：排空节流缓冲进写队列，并等待队列到达本次作业末尾（返回即盘面
   *  已持有调用时点之前的全部变更）。后续 trailing 到点再跑一次 plan，零变更零写。 */
  const flushNowFor = async (name: string): Promise<void> => {
    const slot = slotOf(name)
    flushThrottle.flush()
    await enqueue(slot, async () => {})
  }

  return {
    getItem: (name: string) => {
      const slot = slotOf(name)
      const job = read(name, slot)
      slot.hydrating = job.then(
        () => undefined,
        () => undefined,
      )
      return job
    },
    setItem: (name: string, value: StorageValue<S>) => {
      slotOf(name).latest = value
      flushThrottle.schedule(name, value)
    },
    removeItem: (name: string) => {
      flushThrottle.cancel()
      const slot = slotOf(name)
      slot.latest = null
      // 键在调用时同步解析（与 flush「作业起点一次解析」同口径，但解析点在调用方
      // 同步栈上）：transitionCacheUser 的 purgeAll 在身份翻转前同步调用本方法，
      // 排队作业若等到翻转后才解析键，删除会打到新身份命名空间、旧账户数据残留
      const base = userScopedKey(name)
      enqueue(slot, async () => {
        if (slot.manifestRaw !== null) {
          for (const id of slot.strategy.readPartitionIds(JSON.parse(slot.manifestRaw))) {
            await safeDelByKey(partitionKeyOf(base, id))
          }
          await safeDelByKey(manifestKeyOf(base))
        }
        slot.manifestRaw = null
        slot.legacyPending = false
        slot.strategy.reset()
        await safeDelByKey(base)
      })
    },
  }
}
