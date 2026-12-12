// @feature: FP-0.2.二 前端持久化内存修复 | @ci: frontend-test
/**
 * createPersistThrottle 节流窗契约（fake timers）。
 *
 * 消息缓存的 flush 全部经本节流器排队：窗口长度、尾随合并、强制落盘三条语义
 * 构成「store set() 之后多久落盘、会不会丢」的全部口径，任何落盘布局改动都不得改变。
 */
import { describe, it, expect, afterEach, vi } from 'vitest'
import { createPersistThrottle } from '@/utils/persistThrottle'

/** 节流窗与强制落盘上限（与 persistThrottle.ts 常量同值；此处是契约的另一端） */
const WINDOW_MS = 1000
const MAX_WAIT_MS = 5000

describe('createPersistThrottle 节流窗', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  function setup() {
    vi.useFakeTimers()
    const writes: Array<[string, string]> = []
    return { writes, throttle: createPersistThrottle((name: string, value: string) => { writes.push([name, value]) }) }
  }

  it('首次 schedule 后 flush 不早于 1s 节流窗，到点恰好一次', () => {
    const { writes, throttle } = setup()
    throttle.schedule('a', 'v1')
    vi.advanceTimersByTime(WINDOW_MS - 1)
    expect(writes).toEqual([])
    vi.advanceTimersByTime(1)
    expect(writes).toEqual([['a', 'v1']])
    vi.advanceTimersByTime(WINDOW_MS * 3)
    expect(writes).toEqual([['a', 'v1']])
  })

  it('窗内多次写入合并为一次、落最后一次（尾随 flush 不丢）', () => {
    const { writes, throttle } = setup()
    throttle.schedule('a', 'v1')
    vi.advanceTimersByTime(600)
    throttle.schedule('a', 'v2')
    vi.advanceTimersByTime(399)
    expect(writes).toEqual([])
    vi.advanceTimersByTime(1)
    expect(writes).toEqual([['a', 'v2']])
  })

  it('窗口结束后的写入重新开窗：上一窗已落盘的不重写，新值在下一个 1s 窗到点落盘', () => {
    const { writes, throttle } = setup()
    throttle.schedule('a', 'v1')
    vi.advanceTimersByTime(WINDOW_MS)
    throttle.schedule('a', 'v2')
    vi.advanceTimersByTime(WINDOW_MS - 1)
    expect(writes).toEqual([['a', 'v1']])
    vi.advanceTimersByTime(1)
    expect(writes).toEqual([['a', 'v1'], ['a', 'v2']])
  })

  it('持续高频写入：距开窗已达 5s 时在下一次 schedule 强制落盘（后台定时器被节流也不无限推迟）', () => {
    const { writes, throttle } = setup()
    throttle.schedule('a', 'v1')
    // 只推进时钟、不触发定时器——模拟后台页里 1s 定时器被浏览器推迟
    vi.setSystemTime(Date.now() + MAX_WAIT_MS)
    throttle.schedule('a', 'v2')
    expect(writes).toEqual([['a', 'v2']])
    vi.advanceTimersByTime(WINDOW_MS * 2)
    expect(writes).toEqual([['a', 'v2']])
  })

  it('cancel 清掉挂起写入后不再落盘', () => {
    const { writes, throttle } = setup()
    throttle.schedule('a', 'v1')
    throttle.cancel()
    vi.advanceTimersByTime(MAX_WAIT_MS * 2)
    expect(writes).toEqual([])
  })
})
