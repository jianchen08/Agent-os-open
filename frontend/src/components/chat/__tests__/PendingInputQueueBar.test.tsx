// @feature: FP-0.2.四 前端Schema | @ci: frontend-test
/**
 * PendingInputQueueBar 组件测试
 *
 * 覆盖：快照引用稳定性（空队列不触发 useSyncExternalStore 无限循环）、
 * 空队列零渲染、恒常平铺（无折叠、无头部，全文显示不省略）、三个行尾操作
 * （立即发送/回到输入框/删除，无需先展开）、退回/删除的出队行为、
 * 行形态（行位柄 + 「↑ 立即」）、引用卡片条目（与气泡/输入框同一张卡）。
 * 排队条目是排队期唯一视图（2026-10-26 用户裁定）：气泡在引擎消费
 * （consumed 事件认领链补插）时才出现，队列行不承担气泡同步职责。
 */

import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { PendingInputQueueBar } from '@/components/chat/PendingInputQueueBar'
import { useChatInputStore } from '@/stores/chatInputStore'
import { usePendingInputStore } from '@/stores/pendingInputStore'
import type * as api from '@/services/api/pipelines'
import type { PendingInputItem } from '@/services/api/pipelines'

vi.mock('@/services/api/pipelines', async (importOriginal) => {
  const actual = await importOriginal<typeof api>()
  return {
    ...actual,
    updatePendingInput: vi.fn().mockResolvedValue(undefined),
    deletePendingInput: vi.fn().mockResolvedValue(undefined),
    clearPendingInputs: vi.fn().mockResolvedValue(undefined),
    fetchPendingInputs: vi.fn().mockResolvedValue([]),
  }
})

const item = (
  id: string,
  content: string,
  source: 'user' | 'trigger' = 'user',
  cmid?: string,
): PendingInputItem => ({
  id,
  pipeline_id: 'pipe-1',
  content,
  source,
  created_at: '2026-08-26T01:00:00Z',
  ...(cmid ? { client_message_id: cmid } : {}),
})

describe('PendingInputQueueBar', () => {
  beforeEach(async () => {
    // clearAllMocks 不重置 mockImplementation——先清调用历史，再落回默认实现，
    // 防前一用例的内核模拟列表（闭包可变数组）泄漏到后续用例的对账拉取
    const api = await import('@/services/api/pipelines')
    vi.clearAllMocks()
    vi.mocked(api.fetchPendingInputs).mockResolvedValue([])
    vi.mocked(api.deletePendingInput).mockResolvedValue(undefined as never)
    usePendingInputStore.setState({ byPipeline: {} })
    useChatInputStore.setState({ pendingInsert: null })
  })

  it('空队列：渲染不抛 Maximum update depth（快照引用稳定）且零渲染', () => {
    expect(() => render(<PendingInputQueueBar pipelineId="pipe-1" />)).not.toThrow()
    expect(screen.queryByTestId('pending-queue-bar')).toBeNull()
  })

  it('恒常平铺：所有条目逐行全文显示，无折叠、无头部（条目数/清空队列不渲染）', () => {
    usePendingInputStore.getState().syncFromEvent('pipe-1', [
      item('a', '第一条完整内容不说半句', 'user', 'cmid-a'),
      item('b', '第二条全文也直接可见', 'trigger'),
    ])
    render(<PendingInputQueueBar pipelineId="pipe-1" />)
    expect(screen.getByTestId('pending-queue-bar')).toBeInTheDocument()
    // 无「展开」交互、无头部：条目内容直接全文呈现（非截断预览）
    expect(screen.getByText('第一条完整内容不说半句')).toBeInTheDocument()
    expect(screen.getByText('第二条全文也直接可见')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /条待处理/ })).toBeNull()
    expect(screen.queryByRole('button', { name: '清空队列' })).toBeNull()
    expect(screen.getByTestId('pending-queue-list').querySelectorAll('li')).toHaveLength(2)
  })

  it('长文多行内容整条平铺：保留换行、不截断成单行预览', () => {
    const long = `第一行\n${'长'.repeat(200)}\n末行`
    usePendingInputStore.getState().syncFromEvent('pipe-1', [item('a', long)])
    render(<PendingInputQueueBar pipelineId="pipe-1" />)

    const content = screen.getByText(/第一行.*末行/)
    expect(content.textContent).toBe(long)
    expect(content.className).toContain('whitespace-pre-wrap')
    expect(content.className).not.toContain('truncate')
  })

  it('行形态：每行带行位柄（纯标记，不进无障碍树）与「↑ 立即」立即发送', () => {
    usePendingInputStore.getState().syncFromEvent('pipe-1', [
      item('a', '第一条', 'user', 'cmid-a'),
      item('b', '第二条', 'user', 'cmid-b'),
    ])
    render(<PendingInputQueueBar pipelineId="pipe-1" onForceSend={vi.fn()} />)

    const grips = screen
      .getByTestId('pending-queue-list')
      .querySelectorAll('svg.grip-vertical-icon')
    expect(grips).toHaveLength(2)
    grips.forEach((grip) => expect(grip).toHaveAttribute('aria-hidden', 'true'))
    // 立即发送带可见文字「立即」（与上箭头同一按钮），不是纯图标
    expect(screen.getByRole('button', { name: '立即发送第 1 条' })).toHaveTextContent('立即')
  })

  it('三个操作按钮无需展开即可见：回到输入框 / 立即发送 / 删除本条', () => {
    usePendingInputStore
      .getState()
      .syncFromEvent('pipe-1', [item('a', '第一条', 'user', 'cmid-a')])
    const onForceSend = vi.fn()
    render(<PendingInputQueueBar pipelineId="pipe-1" onForceSend={onForceSend} />)
    expect(screen.getByRole('button', { name: '回到输入框修改' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '立即发送第 1 条' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '删除本条' })).toBeInTheDocument()
    // 立即发送直接可点（不再「点一下才出现」）
    fireEvent.click(screen.getByRole('button', { name: '立即发送第 1 条' }))
    expect(onForceSend).toHaveBeenCalledWith('a')
  })

  it('未注入 onForceSend（无强发编排的宿主）→ 不渲染立即发送，其余操作照常', () => {
    usePendingInputStore
      .getState()
      .syncFromEvent('pipe-1', [item('a', '第一条', 'user', 'cmid-a')])
    render(<PendingInputQueueBar pipelineId="pipe-1" />)
    expect(screen.queryByRole('button', { name: /立即发送/ })).toBeNull()
    expect(screen.getByRole('button', { name: '回到输入框修改' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '删除本条' })).toBeInTheDocument()
  })

  it('回到输入框：该条出队回填输入框（与停止退回同通道）', async () => {
    // F10 对账钩子挂载即拉内核权威列表：mock 模拟真实内核——delete 真实改列表，
    // 任何 load/删除时序交错下结果都收敛到同一终态
    const api = await import('@/services/api/pipelines')
    const kernelList = [
      item('a', '第一条', 'user', 'cmid-a'),
      item('b', '第二条', 'user', 'cmid-b'),
    ]
    vi.mocked(api.fetchPendingInputs).mockImplementation(async () => [...kernelList])
    vi.mocked(api.deletePendingInput).mockImplementation(async (_pid: string, id: string) => {
      const i = kernelList.findIndex((x) => x.id === id)
      if (i >= 0) kernelList.splice(i, 1)
      return undefined as never
    })
    usePendingInputStore
      .getState()
      .syncFromEvent('pipe-1', [item('a', '第一条', 'user', 'cmid-a'), item('b', '第二条', 'user', 'cmid-b')])
    render(<PendingInputQueueBar pipelineId="pipe-1" />)
    await waitFor(() => {
      expect(usePendingInputStore.getState().byPipeline['pipe-1']).toHaveLength(2)
    })
    fireEvent.click(screen.getAllByRole('button', { name: '回到输入框修改' })[0])

    // 内容进入输入框桥接（与停止退回同通道）
    expect(useChatInputStore.getState().pendingInsert).toBe('第一条')
    // 条目从队列删除（先出队再改再发）
    expect(api.deletePendingInput).toHaveBeenCalledWith('pipe-1', 'a')
    await waitFor(() => {
      expect(usePendingInputStore.getState().byPipeline['pipe-1']).toHaveLength(1)
    })
  })

  it('删除本条：出队', async () => {
    const api = await import('@/services/api/pipelines')
    usePendingInputStore
      .getState()
      .syncFromEvent('pipe-1', [item('a', '第一条', 'user', 'cmid-a')])
    render(<PendingInputQueueBar pipelineId="pipe-1" />)
    fireEvent.click(screen.getByRole('button', { name: '删除本条' }))
    await waitFor(() => {
      expect(api.deletePendingInput).toHaveBeenCalledWith('pipe-1', 'a')
      expect(usePendingInputStore.getState().byPipeline['pipe-1']).toHaveLength(0)
    })
  })

  it('删除失败：条目留在队列（对账收敛，无未处理拒绝崩溃）', async () => {
    const api = await import('@/services/api/pipelines')
    // mock 自洽：DELETE 失败 = 条目仍在内核队列，GET 对账权威列表同样返回该条
    vi.mocked(api.deletePendingInput).mockRejectedValueOnce(new Error('network down'))
    vi.mocked(api.fetchPendingInputs).mockResolvedValue([item('a', '第一条', 'user', 'cmid-a')])
    usePendingInputStore
      .getState()
      .syncFromEvent('pipe-1', [item('a', '第一条', 'user', 'cmid-a')])
    render(<PendingInputQueueBar pipelineId="pipe-1" />)
    fireEvent.click(screen.getByRole('button', { name: '删除本条' }))
    await waitFor(() => {
      expect(api.deletePendingInput).toHaveBeenCalled()
    })
    // 等一个微任务让 rejection 路径走完：条目保留、无未处理拒绝崩溃
    await new Promise((r) => setTimeout(r, 0))
    expect(usePendingInputStore.getState().byPipeline['pipe-1']).toHaveLength(1)
  })

  // 装机实测（2026-12-08）：运行中发送的带引用消息在队列行里以 `> 【路径】` 原文
  // 平铺——气泡与输入框均已卡片化，队列行是唯一残留的原文面。卡片是文本的渲染
  // 形态，条目原文不改写。2026-12-09 用户裁定：三面统一成输入框里的卡片条目。
  describe('引用卡片条目（与气泡/输入框同一张卡）', () => {
    const CITATION =
      '这个不是已经没有了吗？为什么还要写\n\n> 【D:\\myproject\\x\\docs\\req\\M-ENGINE.md】\n> task_reminder / task_evaluate'

    /** 渲染并等挂载对账（F10 GET）落定：mock 模拟内核权威列表含该条，对账回写
     *  收在 act 内——断言面不受异步回写扰动（默认 mock 回空列表会清掉条目） */
    const renderSettled = async (content: string, id = 'a') => {
      const api = await import('@/services/api/pipelines')
      const entry = item(id, content, 'user', `cmid-${id}`)
      vi.mocked(api.fetchPendingInputs).mockResolvedValue([entry])
      usePendingInputStore.getState().syncFromEvent('pipe-1', [entry])
      render(<PendingInputQueueBar pipelineId="pipe-1" />)
      await waitFor(() => {
        expect(usePendingInputStore.getState().byPipeline['pipe-1']).toHaveLength(1)
      })
    }

    it('块引用渲染为卡片条目（kind 徽章/来源/摘录前缀可见）+ 正文全文；不出现 > 【…】原文', async () => {
      await renderSettled(CITATION)

      const card = screen.getByTestId('citation-card')
      expect(card).toHaveAttribute('data-kind', 'doc')
      expect(screen.getByText('文档')).toBeInTheDocument()
      expect(within(card).getByText('D:\\myproject\\x\\docs\\req\\M-ENGINE.md')).toBeInTheDocument()
      // 单行截短形态（与输入框卡片同款）：摘录只显示前 16 字 + 省略号
      const excerpt = within(card).getByTestId('citation-card-excerpt')
      expect(excerpt.textContent).toBe('task_reminder / …')
      expect(excerpt.textContent).toHaveLength(17)
      expect(excerpt.className).toContain('truncate')
      expect(screen.getByText('这个不是已经没有了吗？为什么还要写')).toBeInTheDocument()
      expect(screen.queryByText(/> 【/)).toBeNull()
    })

    it('摘录全文经 peek 复看：悬停卡片浮出完整摘录+来源，移开关闭', async () => {
      await renderSettled(CITATION)

      const card = screen.getByTestId('citation-card')
      fireEvent.mouseEnter(card)
      const peek = screen.getByTestId('citation-peek')
      expect(peek).toHaveTextContent('task_reminder / task_evaluate')
      expect(peek).toHaveTextContent('D:\\myproject\\x\\docs\\req\\M-ENGINE.md')

      fireEvent.mouseLeave(card)
      expect(screen.queryByTestId('citation-peek')).toBeNull()
    })

    it('长摘录/评语：卡片恒为单行条目（评语后置带全文 title），全文经 peek 复看；多张卡片按出现序平铺', async () => {
      const longExcerpt = '摘录'.repeat(40)
      const longComment = '评语'.repeat(30)
      const content =
        `正文\n\n> 【docs/设计.md】\n> ${longExcerpt}\n\n${longComment}\n\n` +
        '> 【D:\\myproject\\x\\src\\main.py】\n> print(1)'
      await renderSettled(content)

      const cards = screen.getAllByTestId('citation-card')
      expect(cards.map((c) => c.getAttribute('data-kind'))).toEqual(['doc', 'code'])
      const [doc, code] = cards as [HTMLElement, HTMLElement]
      // 长摘录：显示前 16 字 + 省略号（与输入框卡片同阈值；中文按字符计不按字节）
      const docExcerpt = within(doc).getByTestId('citation-card-excerpt')
      expect(docExcerpt.textContent).toBe('摘录'.repeat(8) + '…')
      expect(docExcerpt.textContent).not.toContain('摘录'.repeat(9))
      expect(docExcerpt.className).toContain('truncate')
      // 评语后置于摘录之后，单行截断 + title 全文
      const docComment = within(doc).getByTestId('citation-card-comment')
      expect(docComment.textContent).toBe(longComment)
      expect(docComment).toHaveAttribute('title', longComment)
      expect(
        docExcerpt.compareDocumentPosition(docComment) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy()
      // 短摘录（≤阈值）原样显示
      expect(within(code).getByTestId('citation-card-excerpt').textContent).toBe('print(1)')
      expect(screen.getByText('正文')).toBeInTheDocument()
      expect(screen.queryByText(/> 【/)).toBeNull()

      fireEvent.mouseEnter(doc)
      const peek = screen.getByTestId('citation-peek')
      expect(peek).toHaveTextContent(longExcerpt)
      expect(peek).toHaveTextContent(longComment)
    })

    it('卡片化不改写条目原文：回到输入框回填的仍是完整原文（引用块随文本回填）', async () => {
      const api = await import('@/services/api/pipelines')
      await renderSettled(CITATION)
      fireEvent.click(screen.getByRole('button', { name: '回到输入框修改' }))
      expect(useChatInputStore.getState().pendingInsert).toBe(CITATION)
      await waitFor(() => {
        expect(api.deletePendingInput).toHaveBeenCalledWith('pipe-1', 'a')
      })
    })
  })
})
