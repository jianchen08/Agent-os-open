// @feature: FP-T12 前端连接层/渲染链路 | @ci: frontend-test
/**
 * 可见性门控轮询原语契约（宿主订阅重申 / 待处理输入队列对账 / 审批收件箱兜底
 * 三处裸定时器共用）：页面隐藏期间到点的节拍不发，转回可见立即补发一次并从
 * 该时刻重排节拍；隐藏不足一个周期（没有到点的节拍）则不补。
 *
 * mock 边界：文档可见性与定时器（fake clock）。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { startVisiblePolling } from '@/utils/visiblePolling'

const INTERVAL_MS = 1_000

let ticks: number[] = []
let clockStart = 0

async function advance(ms: number): Promise<void> {
  await vi.advanceTimersByTimeAsync(ms)
}

/** 冲洗零延时回调（受控时钟前进 1ms） */
function flush(): Promise<void> {
  return advance(1)
}

function setVisibility(state: 'visible' | 'hidden'): void {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state })
  document.dispatchEvent(new Event('visibilitychange'))
}

const elapsed = () => Date.now() - clockStart

beforeEach(() => {
  vi.useFakeTimers()
  ticks = []
  clockStart = Date.now()
})

afterEach(() => {
  setVisibility('visible')
  vi.useRealTimers()
})

describe('startVisiblePolling', () => {
  it('页面可见：每个周期一拍', async () => {
    const stop = startVisiblePolling(INTERVAL_MS, () => ticks.push(elapsed()))

    await advance(3 * INTERVAL_MS)

    expect(ticks).toEqual([INTERVAL_MS, 2 * INTERVAL_MS, 3 * INTERVAL_MS])
    stop()
  })

  it('挂载后首个周期内不拍（不在挂载时刻立即执行）', async () => {
    const stop = startVisiblePolling(INTERVAL_MS, () => ticks.push(elapsed()))

    await advance(INTERVAL_MS - 1)
    expect(ticks).toEqual([])

    await flush()
    expect(ticks).toHaveLength(1)
    stop()
  })

  it('隐藏期间到点的节拍不发；回可见立即补一拍，其后从补拍时刻重排', async () => {
    const stop = startVisiblePolling(INTERVAL_MS, () => ticks.push(elapsed()))

    await advance(2_500)
    expect(ticks).toHaveLength(2)
    setVisibility('hidden')
    await advance(10 * INTERVAL_MS)
    expect(ticks).toHaveLength(2)

    setVisibility('visible')
    await flush()
    expect(ticks).toHaveLength(3)
    // 补拍发生在回可见的时刻（2.5s + 10s），不是原节拍相位
    expect(ticks[2]).toBe(2_500 + 10 * INTERVAL_MS)

    await advance(INTERVAL_MS - 2)
    expect(ticks).toHaveLength(3)
    await flush()
    expect(ticks).toHaveLength(4)
    stop()
  })

  it('隐藏不足一个周期：没有到点的节拍，回可见不补，原定节拍照常', async () => {
    const stop = startVisiblePolling(INTERVAL_MS, () => ticks.push(elapsed()))

    await advance(400)
    setVisibility('hidden')
    await advance(400)
    setVisibility('visible')
    await flush()
    expect(ticks).toEqual([])

    await advance(INTERVAL_MS - elapsed())
    expect(ticks).toEqual([INTERVAL_MS])
    stop()
  })

  it('隐藏→可见反复切换：只补「到点的节拍」，不补没到点的窗口', async () => {
    const stop = startVisiblePolling(INTERVAL_MS, () => ticks.push(elapsed()))

    // 第一次：隐藏窗口（0.5s–2.5s）跨过 1.0s 的到点节拍 → 回可见补 1 拍
    await advance(500)
    setVisibility('hidden')
    await advance(2_000)
    setVisibility('visible')
    await flush()
    expect(ticks).toEqual([2_500])

    // 第二次：隐藏窗口（3.0s–3.3s）内没有到点节拍（下一拍在 3.5s）→ 回可见不补
    await advance(500)
    setVisibility('hidden')
    await advance(300)
    setVisibility('visible')
    await flush()
    expect(ticks).toEqual([2_500])

    // 节拍已从补拍时刻重排：下一拍落在 3.5s
    await advance(3_500 - elapsed())
    expect(ticks).toEqual([2_500, 3_500])
    stop()
  })

  it('stop 之后不再发拍；隐藏期挂起的节拍在 stop 后不再补', async () => {
    const stop = startVisiblePolling(INTERVAL_MS, () => ticks.push(elapsed()))

    await advance(1_500)
    setVisibility('hidden')
    await advance(INTERVAL_MS)
    stop()
    setVisibility('visible')
    await advance(5 * INTERVAL_MS)

    expect(ticks).toEqual([INTERVAL_MS])
  })

  it('stop 时尚有待发节拍：该节拍不再发', async () => {
    const stop = startVisiblePolling(INTERVAL_MS, () => ticks.push(elapsed()))

    await advance(INTERVAL_MS / 2)
    stop()
    await advance(3 * INTERVAL_MS)

    expect(ticks).toEqual([])
  })

  it('poll 内同步 stop：本拍已发，但不排下一拍', async () => {
    let stop = () => {}
    stop = startVisiblePolling(INTERVAL_MS, () => {
      ticks.push(elapsed())
      stop()
    })

    await advance(3 * INTERVAL_MS)

    expect(ticks).toEqual([INTERVAL_MS])
  })
})
