/** @feature FP-0.2.流式气泡稳定 消息列表渲染/滚动定位回归 | FP-MSGLIST-VIRT 契约重签 | @ci: frontend-test */
/**
 * MessageList 组件测试（虚拟化换装后重签）
 *
 * 验证消息列表的渲染逻辑与滚动语义（FP-MSGLIST-VIRT AC-2/3/5 载体适配）：
 * - 空消息列表显示占位符 / 骨架 / 错误态
 * - 有消息时正确渲染消息项（数据面排序/合并契约不变）
 * - 首次钉底、切 Tab 锚点/快照恢复、底部追加跟随（窗口/回调断言口径）
 * - 预载区翻页触发与链式续载（rangeChanged 驱动）
 *
 * 注：滚动断言用挂载行集合 / 回调留痕——Mock 上下文下库不回写 DOM scrollTop
 * （helpers/virtuosoTest.tsx 头注实测口径）；overflow-anchor 纯 CSS 靠浏览器实测。
 */

import { act, render, screen, cleanup } from '@testing-library/react'
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { MessageList } from '../MessageList'
import {
  flushVirtuosoPin,
  mountedRowKeys,
  mockVirtuosoScroller,
  stubVirtuosoScrollMethods,
  withVirtuosoMock,
} from './helpers/virtuosoTest'
import type { ExtendedMessageListProps } from '../MessageList'
import type { Message } from '@/types/models'

// Mock MessageItem（避免深入渲染依赖）
vi.mock('../MessageItem', () => ({
  MessageItem: ({
    message,
    isLast,
    isGenerating,
  }: {
    message: Message
    isLast: boolean
    isGenerating: boolean
  }) => (
    <div data-testid={`message-item-${message.id}`}>
      <span>{message.content}</span>
      {isGenerating && isLast && <span data-testid="generating-indicator">生成中</span>}
    </div>
  ),
}))

/** 创建测试用 Message 对象 */
function makeMessage(overrides: Partial<Message> = {}): Message {
  return {
    id: 'msg-001',
    sessionId: 'sess-001',
    sequence: 1,
    role: 'assistant',
    content: '测试消息内容',
    timestamp: new Date().toISOString(),
    status: 'completed',
    ...overrides,
  }
}

beforeEach(() => {
  // rAF 同步执行（与其他 virtuoso 测试文件同口径）：快照取样与库内
  // totalListHeight 发布链在同一 tick 落地，首定位链的确认重试才能拿到新高度
  stubVirtuosoScrollMethods()
  vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
    cb(0)
    return 0
  })
})

afterEach(() => {
  vi.unstubAllGlobals()
})

/**
 * 可手动触发回调的 ResizeObserver mock（保留：组件仍可能注册库外观察者）
 */

describe('MessageList', () => {
  const defaultProps: ExtendedMessageListProps = {
    messages: [],
    isGenerating: false,
    className: '',
  }

  describe('空消息列表', () => {
    it('显示空状态占位符', () => {
      render(withVirtuosoMock(<MessageList {...defaultProps} messages={[]} />))
      expect(screen.getByTestId('message-list-empty')).toBeInTheDocument()
    })

    it('空状态包含引导文案', () => {
      render(withVirtuosoMock(<MessageList {...defaultProps} messages={[]} />))
      expect(screen.getByText('开始新的对话')).toBeInTheDocument()
      expect(screen.getByText(/发送消息开始与 AI 助手交流/)).toBeInTheDocument()
    })
  })

  describe('有消息的列表', () => {
    it('渲染消息列表容器', () => {
      const messages = [makeMessage({ id: 'msg-1' })]
      render(withVirtuosoMock(<MessageList {...defaultProps} messages={messages} />))
      expect(screen.getByTestId('message-list')).toBeInTheDocument()
    })

    it('渲染多条消息', () => {
      // 用交替 role（user/assistant/user）避免连续 assistant 被渲染层
      // mergeConsecutiveAssistantMessages 合并成 1 条气泡，真正验证"渲染多条"。
      const messages = [
        makeMessage({ id: 'msg-1', role: 'user', content: '消息一' }),
        makeMessage({ id: 'msg-2', role: 'assistant', content: '消息二' }),
        makeMessage({ id: 'msg-3', role: 'user', content: '消息三' }),
      ]
      render(withVirtuosoMock(<MessageList {...defaultProps} messages={messages} />))

      expect(screen.getByTestId('message-item-msg-1')).toBeInTheDocument()
      expect(screen.getByTestId('message-item-msg-2')).toBeInTheDocument()
      expect(screen.getByTestId('message-item-msg-3')).toBeInTheDocument()
    })

    it('事件乱序到达仍按 sequence 时序渲染（DSH orderedVisible 同款兜底）', () => {
      // 模拟事件到达顺序 ≠ 时序：seq=3 先到、seq=1/2 后到（且时间戳不同步）
      const messages = [
        makeMessage({ id: 'm3', role: 'user', content: '第三条（先到）', sequence: 3, timestamp: new Date(Date.now() + 1000).toISOString() }),
        makeMessage({ id: 'm1', role: 'user', content: '第一条', sequence: 1 }),
        makeMessage({ id: 'm2', role: 'assistant', content: '第二条', sequence: 2 }),
      ]
      const { container } = render(withVirtuosoMock(<MessageList {...defaultProps} messages={messages} />))

      const order = [...container.querySelectorAll('[data-msg-id]')].map((el) => el.getAttribute('data-msg-id'))
      expect(order).toEqual(['m1', 'm2', 'm3'])
    })

    it('无 sequence 消息按 timestamp 排序，且排在有 sequence 消息之后', () => {
      const base = Date.now()
      const messages = [
        makeMessage({ id: 'no-seq-late', role: 'user', content: '无seq晚', sequence: undefined, timestamp: new Date(base + 5000).toISOString() }),
        makeMessage({ id: 's2', role: 'assistant', content: 'seq2', sequence: 2, timestamp: new Date(base).toISOString() }),
        makeMessage({ id: 's1', role: 'user', content: 'seq1', sequence: 1, timestamp: new Date(base).toISOString() }),
        makeMessage({ id: 'no-seq-early', role: 'user', content: '无seq早', sequence: undefined, timestamp: new Date(base + 1000).toISOString() }),
      ]
      const { container } = render(withVirtuosoMock(<MessageList {...defaultProps} messages={messages} />))

      const order = [...container.querySelectorAll('[data-msg-id]')].map((el) => el.getAttribute('data-msg-id'))
      expect(order).toEqual(['s1', 's2', 'no-seq-early', 'no-seq-late'])
    })

    it('多轮工具调用消息流渲染：user + 单一合并 assistant 气泡（回归）', () => {
      // 对应用户反馈 bug：多轮工具调用中 AI 消息只剩一条、tool 消息不显示。
      const messages = [
        makeMessage({ id: 'u1', role: 'user', content: '查天气', sequence: 1 }),
        makeMessage({
          id: 'a1',
          role: 'assistant',
          content: '',
          sequence: 2,
          parts: [
            {
              type: 'tool_call',
              callId: 'tc-1',
              name: 'get_weather',
              args: {},
              state: 'done',
              sequence: 0,
            },
          ] as any,
        }),
        makeMessage({
          id: 't1',
          role: 'tool',
          content: '北京晴',
          sequence: 3,
          toolCallId: 'tc-1',
          toolName: 'get_weather',
          toolResult: '北京晴',
        }),
        makeMessage({
          id: 'a2',
          role: 'assistant',
          content: '今天晴，查明天？',
          sequence: 4,
          parts: [
            { type: 'text', content: '今天晴，查明天？', state: 'done', sequence: 0 },
            {
              type: 'tool_call',
              callId: 'tc-2',
              name: 'get_weather',
              args: {},
              state: 'done',
              sequence: 1,
            },
          ] as any,
        }),
        makeMessage({
          id: 't2',
          role: 'tool',
          content: '明天多云',
          sequence: 5,
          toolCallId: 'tc-2',
          toolName: 'get_weather',
          toolResult: '明天多云',
        }),
        makeMessage({
          id: 'a3',
          role: 'assistant',
          content: '明天多云，带外套',
          sequence: 6,
          parts: [{ type: 'text', content: '明天多云，带外套', state: 'done', sequence: 0 }] as any,
        }),
      ]
      render(withVirtuosoMock(<MessageList {...defaultProps} messages={messages} />))

      // ★ 现行契约：u1 + 合并后的单一 assistant 气泡（以组内首条 a1 为载体）
      expect(screen.getByTestId('message-item-u1')).toBeInTheDocument()
      expect(screen.getByTestId('message-item-a1')).toBeInTheDocument()
      // tool / 后续 assistant 不再作为独立消息项渲染（被合并进 a1 的 parts）
      expect(screen.queryByTestId('message-item-t1')).not.toBeInTheDocument()
      expect(screen.queryByTestId('message-item-a2')).not.toBeInTheDocument()
      expect(screen.queryByTestId('message-item-t2')).not.toBeInTheDocument()
      expect(screen.queryByTestId('message-item-a3')).not.toBeInTheDocument()

      // 合并气泡包含各轮 assistant 的文本内容
      const mergedBubble = screen.getByTestId('message-item-a1')
      expect(mergedBubble).toHaveTextContent('今天晴，查明天？')
      expect(mergedBubble).toHaveTextContent('明天多云，带外套')
    })

    it('最后一条消息 isLast 为 true', () => {
      const messages = [makeMessage({ id: 'msg-1' }), makeMessage({ id: 'msg-2' })]
      render(withVirtuosoMock(<MessageList {...defaultProps} messages={messages} isGenerating={true} />))

      // 最后一条消息应有生成指示器
      expect(screen.getByTestId('generating-indicator')).toBeInTheDocument()
    })
  })

  describe('isGenerating 状态', () => {
    // 现行契约：stream_start 到达前 store 里只有乐观 user 消息、无 assistant
    // 消息，此窗口期不渲染"思考中"气泡——思考指示由 assistant 消息存在后的
    // MessageItem 承担；发送失败反馈由 send_timeout 的错误气泡承担。
    it('最后一条是 user 且 isGenerating=true 时也不渲染思考占位气泡', () => {
      const messages = [makeMessage({ id: 'msg-1', role: 'user', content: '你好' })]
      const { container } = render(
        withVirtuosoMock(<MessageList {...defaultProps} messages={messages} isGenerating={true} />),
      )

      expect(container.textContent).not.toContain('思考中')
    })

    it('isGenerating=false 时不显示思考中', () => {
      const messages = [makeMessage({ id: 'msg-1', role: 'user', content: '你好' })]
      const { container } = render(
        withVirtuosoMock(<MessageList {...defaultProps} messages={messages} isGenerating={false} />),
      )

      expect(container.textContent).not.toContain('思考中')
    })
  })

  describe('自定义 props', () => {
    it('className 被传递到容器', () => {
      const messages = [makeMessage({ id: 'msg-1' })]
      const { container } = render(
        withVirtuosoMock(<MessageList {...defaultProps} messages={messages} className="custom-class" />),
      )
      const listEl = container.querySelector('.custom-class')
      expect(listEl).toBeInTheDocument()
    })

    it('相邻消息间距收紧：非末条 paddingBottom 用收紧的 gap 变量，末条为 0', () => {
      // FP-MSGLIST-VIRT：margin → padding 迁移（库内 item 测量几何不含 margin；
      // 同变量同视觉，类契约随刀重签）
      const messages = [
        makeMessage({ id: 'msg-a', sequence: 1, role: 'user' }),
        makeMessage({ id: 'msg-b', sequence: 2, role: 'assistant' }),
      ]
      render(withVirtuosoMock(<MessageList {...defaultProps} messages={messages} />))
      const first = screen.getByTestId('message-item-msg-a').parentElement as HTMLElement
      const last = screen.getByTestId('message-item-msg-b').parentElement as HTMLElement
      expect(first.className).toContain('pb-[var(--layout-chatpanel-message-gap,6px)]')
      expect(first.className).not.toContain('pb-0')
      expect(last.className).toContain('pb-0')
    })
  })

  describe('滚动行为', () => {
    afterEach(() => {
      cleanup()
    })

    /** 挂载（Mock 上下文）+ 冲刷首定位 + 注入滚动度量 */
    async function mountList(
      tabId: string,
      messages: Message[],
      scrollHeight: number,
      extraProps: Record<string, unknown> = {},
    ) {
      const view = render(
        withVirtuosoMock(
          <MessageList {...defaultProps} messages={messages} tabId={tabId} {...(extraProps as any)} />,
        ),
      )
      const scroller = mockVirtuosoScroller(view.container, () => scrollHeight)
      return { view, scroller }
    }

    it('无缓存时首次加载钉到最底部（窗口含尾行，不含首行）', async () => {
      const messages = [
        makeMessage({ id: 'm1', sequence: 1 }),
        makeMessage({ id: 'm2', sequence: 2, role: 'user' }),
        makeMessage({ id: 'm3', sequence: 3 }),
        makeMessage({ id: 'm4', sequence: 4, role: 'user' }),
        makeMessage({ id: 'm5', sequence: 5 }),
        makeMessage({ id: 'm6', sequence: 6, role: 'user' }),
        makeMessage({ id: 'm7', sequence: 7 }),
        makeMessage({ id: 'm8', sequence: 8, role: 'user' }),
      ]
      const { container } = render(
        withVirtuosoMock(<MessageList {...defaultProps} messages={messages} tabId="no-cache" />),
      )
      await flushVirtuosoPin()
      const keys = mountedRowKeys(container)
      expect(keys).toContain('m8')
      expect(keys).not.toContain('m1')
    })

    it('卸载后重新挂载同一 Tab 恢复缓存的滚动位置（锚点行级）', async () => {
      const messages = Array.from({ length: 10 }, (_, i) =>
        makeMessage({ id: `m${i + 1}`, sequence: i + 1, role: i % 2 ? 'assistant' : 'user' }),
      )
      const tabId = 'restore'

      // 第一次挂载：钉底后用户上滚到中部 → 卸载采样锚点
      const first = render(
        withVirtuosoMock(<MessageList {...defaultProps} messages={messages} tabId={tabId} />),
      )
      await flushVirtuosoPin()
      const scroller = mockVirtuosoScroller(first.container, () => 1000)
      act(() => {
        scroller.setScrollTop(400)
        scroller.fireScroll()
      })
      first.unmount()

      // 重新挂载同一 Tab：窗口恢复到离开时的锚点行（不再钉底）
      const second = render(
        withVirtuosoMock(<MessageList {...defaultProps} messages={messages} tabId={tabId} />),
      )
      await flushVirtuosoPin()
      const keys = mountedRowKeys(second.container)
      // 锚点行 = 离开时视口首行（m5，offset 4000/100）在窗口内；尾行 m10 不在
      expect(keys).toContain('m5')
      expect(keys).not.toContain('m10')
    })

    it('切换到不同 Tab 不受其他 Tab 缓存影响（无缓存即钉底）', async () => {
      const messages = Array.from({ length: 10 }, (_, i) =>
        makeMessage({ id: `m${i + 1}`, sequence: i + 1, role: i % 2 ? 'assistant' : 'user' }),
      )

      // Tab A 滚到中部后卸载
      const a = render(
        withVirtuosoMock(<MessageList {...defaultProps} messages={messages} tabId="tab-A" />),
      )
      await flushVirtuosoPin()
      const scrollerA = mockVirtuosoScroller(a.container, () => 10000)
      act(() => {
        scrollerA.setScrollTop(4000)
        scrollerA.fireScroll()
      })
      a.unmount()

      // 切到全新的 Tab B：无缓存 → 钉底
      const b = render(
        withVirtuosoMock(<MessageList {...defaultProps} messages={messages} tabId="tab-B" />),
      )
      await flushVirtuosoPin()
      expect(mountedRowKeys(b.container)).toContain('m10')
    })

    it('消息未加载完（空态）切走，缓存初值语义为底部：重进钉底且保持跟随', async () => {
      const tabId = 'empty-leave'
      const messages = Array.from({ length: 8 }, (_, i) =>
        makeMessage({ id: `m${i + 1}`, sequence: i + 1, role: i % 2 ? 'assistant' : 'user' }),
      )

      // 第一次挂载时消息尚未加载（渲染空态占位），用户直接切走
      const empty = render(withVirtuosoMock(<MessageList {...defaultProps} messages={[]} tabId={tabId} />))
      empty.unmount()

      // 消息加载完成后的重进：缓存无定位信息（0）应等价"钉在底部"
      const view = render(
        withVirtuosoMock(<MessageList {...defaultProps} messages={messages} tabId={tabId} />),
      )
      await flushVirtuosoPin()
      expect(mountedRowKeys(view.container)).toContain('m8')

      // 底部即跟随：后续内容增长继续钉底（跟随未被恢复分支误关）
      const scroller = mockVirtuosoScroller(view.container, () => 800)
      view.rerender(
        withVirtuosoMock(
          <MessageList {...defaultProps} messages={[...messages, makeMessage({ id: 'm9', sequence: 9, role: 'user' })]} tabId={tabId} />,
        ),
      )
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 10))
      })
      expect(mountedRowKeys(view.container)).toContain('m9')
      void scroller
    })

    it('距顶一个视口内即提前触发加载更早（无需触到顶）', async () => {
      const onLoadMore = vi.fn()
      const messages = Array.from({ length: 30 }, (_, i) =>
        makeMessage({ id: `m${i + 1}`, sequence: i + 1, role: i % 2 ? 'assistant' : 'user' }),
      )
      const { scroller } = await mountList('preload', messages, 5000, { hasMore: true, onLoadMore })

      // 距顶 180px：预载区（渲染范围首行距列表首 ≤4 行）触发
      act(() => {
        scroller.setScrollTop(180)
        scroller.fireScroll()
      })
      expect(onLoadMore).toHaveBeenCalled()

      // 预载区外不追加触发（回中部滚动态）
      const calls = onLoadMore.mock.calls.length
      act(() => {
        scroller.setScrollTop(1000)
        scroller.fireScroll()
      })
      expect(onLoadMore.mock.calls.length).toBe(calls)
    })

    it('底部追加新消息时跟随到底部（窗口含新尾行）', async () => {
      const messages = [
        makeMessage({ id: 'm1', sequence: 1, role: 'user' }),
        makeMessage({ id: 'm2', sequence: 2 }),
      ]
      const { view } = await mountList('append', messages, 1000)
      expect(mountedRowKeys(view.container)).toContain('m2')

      // 追加新消息（底部；跟随中）
      view.rerender(
        withVirtuosoMock(
          <MessageList
            {...defaultProps}
            messages={[...messages, makeMessage({ id: 'm3', sequence: 3, role: 'user' })]}
            tabId="append"
          />,
        ),
      )
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 10))
      })
      expect(mountedRowKeys(view.container)).toContain('m3')
    })

    it('无手势上滑（滚动条拖拽/键盘滚动）后流式内容变化不钉底', async () => {
      const messages = [
        makeMessage({ id: 'm1', sequence: 1, role: 'user' }),
        makeMessage({ id: 'm2', sequence: 2 }),
      ]
      const { view, scroller } = await mountList('drag-up', messages, 1200, { isGenerating: true })

      // 流式内容增长：跟随状态下排队钉底
      view.rerender(
        withVirtuosoMock(
          <MessageList
            {...defaultProps}
            messages={[...messages, makeMessage({ id: 'm3', sequence: 3, role: 'user' })]}
            isGenerating
            tabId="drag-up"
          />,
        ),
      )
      // 滚动条拖拽/键盘滚动没有 wheel/touchstart 手势事件，只有 scroll 事件——
      // 快路径按距底阈值同步停跟随（与旧方向判定同效）
      act(() => {
        scroller.setScrollTop(300)
        scroller.fireScroll()
      })
      const before = mountedRowKeys(view.container)
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 10))
      })

      // 不被拉回底部
      expect(mountedRowKeys(view.container)).toEqual(before)
    })

    it('内容收缩（initFromAPI 重建条数减少）跟随态下钉回底部', async () => {
      const messages = [
        makeMessage({ id: 'm1', sequence: 1, role: 'user' }),
        makeMessage({ id: 'm2', sequence: 2 }),
        makeMessage({ id: 'm3', sequence: 3, role: 'user' }),
      ]
      const { view } = await mountList('clamp', messages, 1000)
      expect(mountedRowKeys(view.container)).toContain('m3')

      // 重建使内容收缩（合并气泡条数减少），跟随态下视口落新底部
      const rebuilt = [
        makeMessage({ id: 'm-merged', sequence: 2, role: 'user' }),
        makeMessage({ id: 'm-merged2', sequence: 3 }),
      ]
      view.rerender(
        withVirtuosoMock(
          <MessageList {...defaultProps} messages={rebuilt} tabId="clamp" />,
        ),
      )
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 10))
      })

      // 跟随未被误停：窗口落新底部（含重建后的尾行）
      expect(mountedRowKeys(view.container)).toContain('m-merged2')
    })

    it('用户上滑翻历史后滚回底部附近（距底≤40px），恢复跟随', async () => {
      const messages = Array.from({ length: 12 }, (_, i) =>
        makeMessage({ id: `m${i + 1}`, sequence: i + 1, role: i % 2 ? 'assistant' : 'user' }),
      )
      const { view, scroller } = await mountList('recover', messages, 1200)
      vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
      try {
        // 上滑到中部 → 停跟随（快路径）
        act(() => {
          scroller.setScrollTop(300)
          scroller.fireScroll()
          vi.advanceTimersByTime(60)
        })
        // 滚回底部附近（距底 20px ≤ 40 恢复阈值）→ 恢复跟随（atBottom 防抖事件）
          act(() => {
          scroller.setScrollTop(1180)
          scroller.fireScroll()
          vi.advanceTimersByTime(60)
        })

        // 追加内容 → 窗口钉新尾行
        view.rerender(
          withVirtuosoMock(
            <MessageList
              {...defaultProps}
              messages={[...messages, makeMessage({ id: 'm13', sequence: 13, role: 'user' })]}
              tabId="recover"
            />,
          ),
        )
        await act(async () => {
          await vi.advanceTimersByTimeAsync(20)
        })
        expect(mountedRowKeys(view.container)).toContain('m13')
      } finally {
        vi.useRealTimers()
      }
    })

    it('滚回到恢复阈值外（距底>40px）不恢复跟随（阈值收紧回归锁）', async () => {
      const messages = Array.from({ length: 12 }, (_, i) =>
        makeMessage({ id: `m${i + 1}`, sequence: i + 1, role: i % 2 ? 'assistant' : 'user' }),
      )
      const { view, scroller } = await mountList('recover-far', messages, 1200)
      vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
      try {
        // 上滑到中部 → 停跟随
        act(() => {
          scroller.setScrollTop(400)
          scroller.fireScroll()
          vi.advanceTimersByTime(60)
        })
        const before = mountedRowKeys(view.container)

        // 下移但距底仍有 400px（>40 阈值）→ 不恢复
        act(() => {
          scroller.setScrollTop(600)
          scroller.fireScroll()
          vi.advanceTimersByTime(60)
        })

        // 追加内容 → 不被钉底拽回
        view.rerender(
          withVirtuosoMock(
            <MessageList
              {...defaultProps}
              messages={[...messages, makeMessage({ id: 'm13', sequence: 13, role: 'user' })]}
              tabId="recover-far"
            />,
          ),
        )
        await act(async () => {
          await vi.advanceTimersByTimeAsync(20)
        })
        expect(mountedRowKeys(view.container)).not.toContain('m13')
        expect(mountedRowKeys(view.container)).not.toEqual([])
        void before
      } finally {
        vi.useRealTimers()
      }
    })

    it('底部阈值区内上滑（触摸动量首帧）跟随不被同事件恢复，不被拽回', async () => {
      // 真机"上滑被钉底压回"根因回归锁：距底 50px（>40 阈值）即停跟随，
      // 随后的内容变化不把视图拽回
      const messages = Array.from({ length: 12 }, (_, i) =>
        makeMessage({ id: `m${i + 1}`, sequence: i + 1, role: i % 2 ? 'assistant' : 'user' }),
      )
      const { view, scroller } = await mountList('momentum-pause', messages, 1200)
      vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
      try {
        // 上滑首帧：距底 60px（>40 阈值，模拟触摸动量首帧离底）
        act(() => {
          scroller.setScrollTop(940)
          scroller.fireScroll()
          vi.advanceTimersByTime(60)
        })
        const before = mountedRowKeys(view.container)

        // 内容变化（渲染窗口化改高/流式增长）——跟随已暂停，不拽回
        view.rerender(
          withVirtuosoMock(
            <MessageList
              {...defaultProps}
              messages={[...messages, makeMessage({ id: 'm13', sequence: 13, role: 'user' })]}
              tabId="momentum-pause"
            />,
          ),
        )
        await act(async () => {
          await vi.advanceTimersByTimeAsync(20)
        })

        // 不拽回：窗口起点不动（追加行经 overscan 预挂进窗口属正常预载，非拽底）
        expect(mountedRowKeys(view.container)[0]).toBe(before[0])
        // 距底超出恢复阈值：「回到底部」浮钮出现
        expect(screen.getByTestId('message-list-scroll-to-bottom')).toBeInTheDocument()
      } finally {
        vi.useRealTimers()
      }
    })

    it('回到底部浮钮：超阈值出现，点击平滑回底并恢复跟随', async () => {
      const messages = Array.from({ length: 12 }, (_, i) =>
        makeMessage({ id: `m${i + 1}`, sequence: i + 1, role: i % 2 ? 'assistant' : 'user' }),
      )
      const { view, scroller } = await mountList('scroll-btn', messages, 1200)
      vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
      try {
        // 在底部：浮钮不出现
        expect(screen.queryByTestId('message-list-scroll-to-bottom')).not.toBeInTheDocument()

        // 上滑翻历史 → 浮钮出现
        act(() => {
          scroller.setScrollTop(300)
          scroller.fireScroll()
          vi.advanceTimersByTime(60)
        })
        expect(screen.getByTestId('message-list-scroll-to-bottom')).toBeInTheDocument()

        // 点击：回底 + 恢复跟随 + 浮钮消失
        act(() => {
          screen.getByTestId('message-list-scroll-to-bottom').click()
        })
        await act(async () => {
          await vi.advanceTimersByTimeAsync(60)
        })
        expect(screen.queryByTestId('message-list-scroll-to-bottom')).not.toBeInTheDocument()

        // 跟随已恢复：内容增长仍钉底（回底落点不被打断）
        view.rerender(
          withVirtuosoMock(
            <MessageList
              {...defaultProps}
              messages={[...messages, makeMessage({ id: 'm13', sequence: 13, role: 'user' })]}
              tabId="scroll-btn"
            />,
          ),
        )
        await act(async () => {
          await vi.advanceTimersByTimeAsync(20)
        })
        expect(mountedRowKeys(view.container)).toContain('m13')
      } finally {
        vi.useRealTimers()
      }
    })

    it('回底平滑滚动受阻兜底：800ms 未到底直接钉底', async () => {
      const messages = Array.from({ length: 12 }, (_, i) =>
        makeMessage({ id: `m${i + 1}`, sequence: i + 1, role: i % 2 ? 'assistant' : 'user' }),
      )
      const { view, scroller } = await mountList('snap-guard', messages, 1200)
      vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
      try {
        // 上滑翻历史 → 浮钮出现 → 点击回底
        act(() => {
          scroller.setScrollTop(300)
          scroller.fireScroll()
          vi.advanceTimersByTime(60)
        })
        act(() => {
          screen.getByTestId('message-list-scroll-to-bottom').click()
        })

        // 800ms 兜底：重发钉底意图（未到底转硬钉）
        act(() => {
          vi.advanceTimersByTime(800)
        })
        // 兜底后窗口落到底部（Mock 合成滚动按标称测量发布）
        expect(mountedRowKeys(view.container)).toContain('m12')
      } finally {
        vi.useRealTimers()
      }
    })

    it('流式结束后仍在跟随，300ms 收尾钉底覆盖最终渲染高度', async () => {
      const messages = Array.from({ length: 12 }, (_, i) =>
        makeMessage({ id: `m${i + 1}`, sequence: i + 1, role: i % 2 ? 'assistant' : 'user' }),
      )
      const view = render(
        withVirtuosoMock(
          <MessageList {...defaultProps} messages={messages} isGenerating tabId="end-pin" />,
        ),
      )
      await flushVirtuosoPin()
      vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
      mockVirtuosoScroller(view.container, () => 1200)
      try {
        // 流式结束，最终 markdown 渲染使内容变高
        view.rerender(
          withVirtuosoMock(
            <MessageList {...defaultProps} messages={messages} isGenerating={false} tabId="end-pin" />,
          ),
        )
        act(() => {
          vi.advanceTimersByTime(400)
        })

        // 收尾钉底落到最终底部（窗口含尾行）
        expect(mountedRowKeys(view.container)).toContain('m12')
      } finally {
        vi.useRealTimers()
      }
    })

    it('流式结束后用户已上滑，300ms 收尾钉底放行用户位置', async () => {
      const messages = Array.from({ length: 12 }, (_, i) =>
        makeMessage({ id: `m${i + 1}`, sequence: i + 1, role: i % 2 ? 'assistant' : 'user' }),
      )
      const view = render(
        withVirtuosoMock(
          <MessageList {...defaultProps} messages={messages} isGenerating tabId="end-stay" />,
        ),
      )
      await flushVirtuosoPin()
      vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
      const scroller = mockVirtuosoScroller(view.container, () => 1200)
      try {
        // 流式结束（跟随中 → 排队收尾钉底），收尾窗口内用户上滑翻历史
        view.rerender(
          withVirtuosoMock(
            <MessageList {...defaultProps} messages={messages} isGenerating={false} tabId="end-stay" />,
          ),
        )
        act(() => {
          scroller.setScrollTop(300)
          scroller.fireScroll()
          vi.advanceTimersByTime(400)
        })

        // 收尾钉底不把视图拉回底部
        expect(mountedRowKeys(view.container)).not.toContain('m12')
        expect(mountedRowKeys(view.container)).toContain('m1')
      } finally {
        vi.useRealTimers()
      }
    })
  })

  describe('消息定位跳转（jumpTarget）', () => {
    afterEach(() => {
      cleanup()
    })

    it('jumpTarget 命中已加载消息：滚动到目标（居中）、高亮并消费清除', async () => {
      const messages = Array.from({ length: 30 }, (_, i) =>
        makeMessage({ id: `msg-${i + 1}`, sequence: i + 1, role: i % 2 ? 'assistant' : 'user' }),
      )
      const onJumpConsumed = vi.fn()
      const view = render(
        withVirtuosoMock(<MessageList {...defaultProps} messages={messages} tabId="jump-hit" />),
      )
      await flushVirtuosoPin()
      mockVirtuosoScroller(view.container, () => 3000)

      view.rerender(
        withVirtuosoMock(
          <MessageList
            {...defaultProps}
            messages={messages}
            tabId="jump-hit"
            jumpTarget={{ sequence: 15 }}
            onJumpConsumed={onJumpConsumed}
          />,
        ),
      )
      // 冲刷跳转重试链
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 10))
      })

      // 目标行入窗 + 高亮 + 一次性消费
      expect(mountedRowKeys(view.container)).toContain('msg-15')
      const anchor = view.container.querySelector('[data-msg-id="msg-15"]')
      expect(anchor?.className).toContain('message-jump-highlight')
      expect(onJumpConsumed).toHaveBeenCalledTimes(1)
    })

    it('jumpTarget 未命中已加载消息：不滚动、不消费（留待翻页拉取后重试）', async () => {
      const messages = [makeMessage({ id: 'msg-1', sequence: 1, role: 'user' })]
      const onJumpConsumed = vi.fn()
      const view = render(
        withVirtuosoMock(
          <MessageList
            {...defaultProps}
            messages={messages}
            tabId="jump-miss"
            jumpTarget={{ sequence: 99 }}
            onJumpConsumed={onJumpConsumed}
          />,
        ),
      )
      await flushVirtuosoPin()

      expect(onJumpConsumed).not.toHaveBeenCalled()
      // 窗口保持钉底
      expect(mountedRowKeys(view.container)).toContain('msg-1')
    })

    it('定位后内容变化不钉底（停止跟随），用户停在目标位置', async () => {
      const messages = Array.from({ length: 30 }, (_, i) =>
        makeMessage({ id: `msg-${i + 1}`, sequence: i + 1, role: i % 2 ? 'assistant' : 'user' }),
      )
      const view = render(
        withVirtuosoMock(<MessageList {...defaultProps} messages={messages} tabId="jump-stay" />),
      )
      await flushVirtuosoPin()
      mockVirtuosoScroller(view.container, () => 3000)

      view.rerender(
        withVirtuosoMock(
          <MessageList
            {...defaultProps}
            messages={messages}
            tabId="jump-stay"
            jumpTarget={{ sequence: 15 }}
            onJumpConsumed={() => {}}
          />,
        ),
      )
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 10))
      })
      expect(mountedRowKeys(view.container)).toContain('msg-15')

      // 内容变高（新消息追加）——定位已停跟随，窗口停在目标位置
      view.rerender(
        withVirtuosoMock(
          <MessageList
            {...defaultProps}
            messages={[...messages, makeMessage({ id: 'msg-31', sequence: 31, role: 'user' })]}
            tabId="jump-stay"
          />,
        ),
      )
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 10))
      })

      expect(mountedRowKeys(view.container)).toContain('msg-15')
      expect(mountedRowKeys(view.container)).not.toContain('msg-31')
    })
  })

  describe('段视图换装滚动保持与切会话锚点恢复', () => {
    afterEach(() => {
      usePipelineMessageStore.setState({
        activePipelineId: null,
        segmentViewByPipeline: {},
      })
      cleanup()
    })

    it('列表挂载即刷新该管道的段清单（分支切换器的数据源：boot 恢复路径不经过任何加载入口）', async () => {
      // 用户实证：重试多次 + F5 仍无左右切换按钮——装机包实证 fetchSegments 仅
      // 两处调用点（loadPipelineMessages + 段激活 ack），boot 恢复路径两处都
      // 不执行。本列表是「该管道内容正在显示」的边界——挂载即拉清单。
      const fetchSegments = vi.fn().mockResolvedValue(undefined)
      usePipelineMessageStore.setState({
        activePipelineId: 'pipe-seg',
        fetchSegments: fetchSegments as never,
      })
      const { container } = render(
        withVirtuosoMock(
          <MessageList
            {...defaultProps}
            messages={[makeMessage({ id: 'msg-1', sequence: 1 })]}
            tabId="seg-fetch"
          />,
        ),
      )
      await flushVirtuosoPin()
      expect(container).toBeInTheDocument()
      expect(fetchSegments).toHaveBeenCalledWith('pipe-seg')
    })

    it('换装窗口（‹i/n› 切分支）内内容变化不钉底，视口保持原位；用户滚动后交还控制权', async () => {
      // 乐观段视图标记在场 = 换装窗口（后缀整段换 id 重挂载进行中）
      usePipelineMessageStore.setState({
        activePipelineId: 'pipe-hold',
        segmentViewByPipeline: { 'pipe-hold': { baseSeq: 2, segmentId: 'seg-gen2' } },
      })

      const messages = [
        makeMessage({ id: 'msg-1', sequence: 1, role: 'user' }),
        makeMessage({ id: 'msg-2', sequence: 2 }),
      ]
      const view = render(
        withVirtuosoMock(<MessageList {...defaultProps} messages={messages} tabId="seg-hold" />),
      )
      await flushVirtuosoPin()
      mockVirtuosoScroller(view.container, () => 1200)

      // 乐观换装：后缀换 id（新 React 元素）+ 内容变高；跟随态被换装窗口挂起
      const swapped = [
        makeMessage({ id: 'msg-1', sequence: 1, role: 'user' }),
        makeMessage({ id: 'gen2-a', sequence: 2 }),
      ]
      view.rerender(
        withVirtuosoMock(<MessageList {...defaultProps} messages={swapped} tabId="seg-hold" />),
      )
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 10))
      })

      // 换装窗口内钉底挂起：窗口未跳到新尾行（前缀行不动的零位移语义）
      const duringHold = mountedRowKeys(view.container)
      expect(duringHold).not.toContain('gen2-b')

      // 段激活对账完成（标记清除）→ 双 rAF 解除 → 后续内容变化恢复钉底
      usePipelineMessageStore.setState({ segmentViewByPipeline: {} })
      const grown = [...swapped, makeMessage({ id: 'gen2-b', sequence: 3, role: 'user' })]
      view.rerender(
        withVirtuosoMock(<MessageList {...defaultProps} messages={grown} tabId="seg-hold" />),
      )
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 20))
      })
      expect(mountedRowKeys(view.container)).toContain('gen2-b')
    })

    it('卸载拆除期幽灵 scroll 事件（零尺寸）不污染卸载缓存', async () => {
      // 20 行：锚点窗口（起点 m4）与钉底窗口（含尾行 m20）可分辨
      const messages = Array.from({ length: 20 }, (_, i) =>
        makeMessage({ id: `m${i + 1}`, sequence: i + 1, role: i % 2 ? 'assistant' : 'user' }),
      )
      const { container, unmount } = render(
        withVirtuosoMock(<MessageList {...defaultProps} messages={messages} tabId="ghost-guard" />),
      )
      await flushVirtuosoPin()
      // 用户滚到中部（锚点采样）
      const scroller = mockVirtuosoScroller(container, () => 2000)
      act(() => {
        scroller.setScrollTop(300)
        scroller.fireScroll()
      })

      // 模拟拆除：React 清空消息 DOM → 零尺寸 + 幽灵 scroll 事件（先于 unmount cleanup）
      const ghost = container.querySelector<HTMLElement>('[data-virtuoso-scroller]')!
      Object.defineProperty(ghost, 'scrollHeight', { configurable: true, get: () => 0 })
      Object.defineProperty(ghost, 'clientHeight', { configurable: true, get: () => 0 })
      ghost.dispatchEvent(new Event('scroll', { bubbles: true }))
      unmount()

      // 重进：恢复用户离开的位置（锚点语义），而非幽灵事件写入的垃圾值
      const second = render(
        withVirtuosoMock(<MessageList {...defaultProps} messages={messages} tabId="ghost-guard" />),
      )
      await flushVirtuosoPin()
      // 锚点行在窗口内且未被幽灵事件改成钉底（尾行 m20 不在窗口）
      const keys = mountedRowKeys(second.container)
      expect(keys).toContain('m4')
      expect(keys).not.toContain('m20')
    })

    it('重进按锚点行恢复：不再被占位估计 scrollHeight 低估钳到顶部', async () => {
      const tabId = 'anchor-restore'
      // 30 行：锚点（msg-3）与钉底窗口（含 msg-30）可分辨
      const messages = Array.from({ length: 30 }, (_, i) =>
        makeMessage({ id: `msg-${i}`, sequence: i + 1, role: i % 2 ? 'assistant' : 'user' }),
      )

      // 第一次进入：钉底后上滑到顶部附近（视口首行 msg-3）后切走
      const first = render(
        withVirtuosoMock(<MessageList {...defaultProps} messages={messages} tabId={tabId} />),
      )
      await flushVirtuosoPin()
      const scroller = mockVirtuosoScroller(first.container, () => 3000)
      act(() => {
        scroller.setScrollTop(200)
        scroller.fireScroll()
      })
      first.unmount()

      // 重进：锚点行恢复（行级；旧实现的像素级逐帧收敛由库 scrollToIndex + 确认重试承载）
      const second = render(
        withVirtuosoMock(<MessageList {...defaultProps} messages={messages} tabId={tabId} />),
      )
      await flushVirtuosoPin()

      const keys = mountedRowKeys(second.container)
      // 锚点行 = 离开时视口首行（offset 200/100 → 序位 2）：窗口落在锚点附近
      // （overscan 上方预载区可多挂更早的行，属虚拟化正常预载）
      expect(keys.some((k) => ['msg-2', 'msg-3', 'msg-4'].includes(k))).toBe(true)
      // 未被钉底：尾行不在窗口（旧占位估计 bug 会让恢复被钳到顶/底）
      expect(keys).not.toContain('msg-29')
    })
  })
})
