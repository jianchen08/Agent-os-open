/**
 * react-virtuoso jsdom 测试基建（FP-MSGLIST-VIRT design.md §7.7 实测口径）
 *
 * Mock 上下文把 viewportHeight/固定行高喂进 virtuoso 真实状态机——窗口数、翻页
 * 触发、跟随态机、跳转定位同步可测；真实几何（变高收敛、物理不跳）jsdom 无布局
 * 引擎，由 bench 真浏览器复核（AC-1 内存行 / AC-6 几何行的裁决载体）。
 *
 * 实测行为约束（4.18.25）：
 *  - initialTopMostItemIndex 在 jsdom 不定位 → 首载钉底断言走组件显式
 *    scrollToIndex 路径（生产同路径）；
 *  - 库不回写 DOM scrollTop → 滚动断言用挂载行集合 / rangeChanged 留痕；
 *  - atBottomStateChange 有 50ms 防抖 → 需 fake timers 推进；
 *  - 前插补偿走 Element.scrollBy → jsdom 缺，须 prototype 桩；
 *  - virtuoso 读 offsetHeight（非 clientHeight）做滚动度量。
 */
import { act } from '@testing-library/react'
import { VirtuosoMockContext } from 'react-virtuoso'
import type { ReactElement } from 'react'

/** Mock 视口常量：viewport 200px / 行高 100px → 可视 2 行 */
export const VIRTUOSO_TEST_VIEWPORT = { viewportHeight: 200, itemHeight: 100 }

/** Mock 上下文下的窗口行数上限（可视 2 + overscan 300px→3 行） */
export const VIRTUOSO_WINDOW_ROWS = 5

/** 用 Mock 视口包裹被测组件 */
export function withVirtuosoMock(ui: ReactElement): ReactElement {
  return (
    <VirtuosoMockContext.Provider value={VIRTUOSO_TEST_VIEWPORT}>
      {ui}
    </VirtuosoMockContext.Provider>
  )
}

/**
 * 冲刷首定位重试链（组件的 setTimeout(0) 有界重试，见 MessageList
 * ensureInitialLocation）：initial 渲染冲刷期内 scrollToIndex 被库静默吞掉
 * （Mock 实测），宏任务节拍的重试在挂载后跑若干轮即收敛。
 */
export async function flushVirtuosoPin(): Promise<void> {
  await act(async () => {
    // 60ms > 库内 atBottom/定位回调的 50ms 防抖窗：钉底引发的状态事件在真实
    // 定时器域内消化完，避免与后续 fake timers 安排的防抖事件抢跑
    await new Promise((resolve) => setTimeout(resolve, 60))
  })
}

/**
 * jsdom 缺 Element.scrollBy/scrollTo（virtuoso 前插补偿与程序滚动路径需要），
 * prototype 桩一次即可（idempotent）。返回 scrollBy 调用记录数组供前插补偿断言。
 */
export function stubVirtuosoScrollMethods(): Array<ScrollToOptions> {
  const holder = stubVirtuosoScrollMethods as unknown as { calls?: Array<ScrollToOptions> }
  if (!holder.calls) {
    holder.calls = []
    Object.defineProperty(Element.prototype, 'scrollBy', {
      configurable: true,
      writable: true,
      value: function scrollBy(this: Element, options: ScrollToOptions) {
        holder.calls!.push(options)
      },
    })
  }
  holder.calls.length = 0
  if (!Element.prototype.scrollTo) {
    Object.defineProperty(Element.prototype, 'scrollTo', {
      configurable: true,
      writable: true,
      value: function scrollTo() {},
    })
  }
  return holder.calls
}

/**
 * 给 virtuoso scroller 根元素 mock 滚动度量（库读 offsetHeight/scrollHeight/
 * scrollTop，jsdom 恒 0）。返回 scrollTop 可写控制柄；滚动后对 el 派发 scroll
 * 事件驱动库状态机。
 */
export function mockVirtuosoScroller(
  container: HTMLElement,
  scrollHeight: () => number,
): { el: HTMLElement; setScrollTop: (v: number) => void; getScrollTop: () => number; fireScroll: () => void } {
  const el = container.querySelector<HTMLElement>('[data-virtuoso-scroller]')
  if (!el) throw new Error('virtuoso scroller not found')
  let scrollTop = 0
  Object.defineProperty(el, 'scrollHeight', { configurable: true, get: scrollHeight })
  Object.defineProperty(el, 'offsetHeight', { configurable: true, get: () => 200 })
  // clientHeight：组件快路径守卫（scroll/跟随判定）读它，jsdom 恒 0 须 mock
  Object.defineProperty(el, 'clientHeight', { configurable: true, get: () => 200 })
  Object.defineProperty(el, 'scrollTop', {
    configurable: true,
    get: () => scrollTop,
    set: (v: number) => {
      scrollTop = v
    },
  })
  return {
    el,
    setScrollTop: (v: number) => {
      scrollTop = v
    },
    getScrollTop: () => scrollTop,
    fireScroll: () => {
      // bubbles 必开：React 委托的 onScroll（快路径）与旧测试 fireEvent.scroll
      // 同口径；virtuoso 自身的原生 listener 两种口径都可达
      el.dispatchEvent(new Event('scroll', { bubbles: true }))
    },
  }
}

/** 挂载行 key 有序集合（data-item-index 升序），窗口断言用 */
export function mountedRowKeys(container: HTMLElement): string[] {
  return [...container.querySelectorAll('[data-item-index]')].map((el) => {
    const row = el.querySelector('[data-msg-id]')
    return row?.getAttribute('data-msg-id') ?? ''
  })
}

/** 挂载行的绝对 index（data-item-index）有序集合，prepend 身份稳定断言用 */
export function mountedAbsoluteIndexes(container: HTMLElement): number[] {
  return [...container.querySelectorAll('[data-item-index]')].map((el) =>
    Number(el.getAttribute('data-item-index')),
  )
}
