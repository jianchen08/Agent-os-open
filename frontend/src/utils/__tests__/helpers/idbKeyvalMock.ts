import { vi } from 'vitest'

export interface IdbOp {
  op: 'get' | 'set' | 'del'
  key: string
  /** set 写入的字符数（get/del 恒 0） */
  chars: number
}

/** idb-keyval 最小内存桩：纯 Promise 微任务落定（可配 fake timers），记录每次 get/set/del。
 *
 * get/set/del 是带默认实现的 vi.fn——失败注入用 mockRejectedValueOnce；阻塞用
 * mockImplementationOnce 包一层闸门后再调回 getMockImplementation()。 */
export function createIdbKeyvalMock() {
  const data = new Map<string, string>()
  const ops: IdbOp[] = []
  const get = vi.fn(async (key: string): Promise<string | undefined> => {
    ops.push({ op: 'get', key, chars: 0 })
    return data.get(key)
  })
  const set = vi.fn(async (key: string, value: string): Promise<void> => {
    ops.push({ op: 'set', key, chars: value.length })
    data.set(key, value)
  })
  const del = vi.fn(async (key: string): Promise<void> => {
    ops.push({ op: 'del', key, chars: 0 })
    data.delete(key)
  })
  const opsOf = (op: IdbOp['op']): IdbOp[] => ops.filter((entry) => entry.op === op)
  return { data, ops, get, set, del, opsOf, createStore: () => ({}) }
}

export type IdbKeyvalMock = ReturnType<typeof createIdbKeyvalMock>

/** 微任务排空：串行写队列里每个 await 一步，给足轮数让整条链落定 */
export async function settle(turns = 200): Promise<void> {
  for (let i = 0; i < turns; i++) await Promise.resolve()
}

/** 把一个异步操作拦在闸门后：open() 之前调用方挂起，之后转调原实现 */
export function gate<A extends unknown[], R>(fn: (...args: A) => Promise<R>) {
  let open!: () => void
  const released = new Promise<void>((resolve) => {
    open = resolve
  })
  return {
    open,
    wrap: async (...args: A): Promise<R> => {
      await released
      return fn(...args)
    },
  }
}
