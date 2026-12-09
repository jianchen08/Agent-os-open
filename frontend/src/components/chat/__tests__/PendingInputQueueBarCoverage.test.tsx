/** @feature FP-T12 前端适配 | @ci: frontend-test */
/**
 * PendingInputQueueBar 覆盖缺口补测（与 PendingInputQueueBar.test.tsx 互补，不重复）
 *
 * 覆盖契约（2026-10-24 用户裁定：队列不做折叠，条目恒常平铺全文显示；
 * 2026-12-09 用户裁定：行形态参考 ZCode 输入框待发送队列——无头部/序号/
 * 时间列，行内只有内容本身）：
 * - 用户来源行不带标签；非用户来源行首带来源标签（trigger→触发器、未知→原样）；
 * - 入队时间收进行内 tooltip，不占文本列；
 * - 删除本条（仅调对应条目）；逐条删空后回到零渲染
 *
 * 测试策略：真实 store（zustand 真实实现）+ 真实组件；仅 mock API 层（外部依赖）。
 */

import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { PendingInputQueueBar } from '@/components/chat/PendingInputQueueBar'
import { usePendingInputStore } from '@/stores/pendingInputStore'
import type * as api from '@/services/api/pipelines'
import type { PendingInputItem } from '@/services/api/pipelines'

// F10 对账钩子消费的 seed 快照（vi.hoisted 保证 mock 工厂可用）
const pendingSeedHolder = vi.hoisted(() => ({ items: [] as PendingInputItem[] }))

vi.mock('@/services/api/pipelines', async (importOriginal) => {
  const actual = await importOriginal<typeof api>()
  return {
    ...actual,
    deletePendingInput: vi.fn().mockResolvedValue(undefined),
    clearPendingInputs: vi.fn().mockResolvedValue(undefined),
    // F10 对账钩子挂载即拉权威列表：返回当前 seed 快照（不被空列表覆盖预置条目）
    fetchPendingInputs: vi.fn(async () => pendingSeedHolder.items),
  }
})

const item = (
  id: string,
  content: string,
  source = 'user',
): PendingInputItem => ({
  id,
  pipeline_id: 'pipe-1',
  content,
  source,
  created_at: '2026-08-26T01:00:00Z',
})

function seed(items: PendingInputItem[], pipelineId = 'pipe-1') {
  pendingSeedHolder.items = items
  usePendingInputStore.getState().syncFromEvent(pipelineId, items)
}

describe('PendingInputQueueBar — 行内来源标注与时间', () => {
  beforeEach(() => {
    usePendingInputStore.setState({ byPipeline: {} })
    vi.clearAllMocks()
  })

  it('用户来源行只有内容本身（无序号/来源标签）；非用户来源行首带标签，未知来源原样透出', () => {
    seed([item('a', '第一条', 'user'), item('b', '第二条', 'trigger'), item('c', '第三条', 'webhook')])
    render(<PendingInputQueueBar pipelineId="pipe-1" />)

    const rows = screen.getByTestId('pending-queue-list').querySelectorAll('li')
    expect(rows).toHaveLength(3)
    // 用户行：行内文本 = 内容本身（行位柄无文本、无序号、无「人」标签、无时间列）
    expect(rows[0].textContent).toBe('第一条')
    expect(rows[1].textContent).toBe('触发器第二条')
    // 未在 SOURCE_LABELS 词表中的来源原样透出
    expect(rows[2].textContent).toBe('webhook第三条')
  })

  it('入队时间收进行内 tooltip：不占文本列，悬停内容可见时间', () => {
    seed([item('a', '内容甲'), item('b', '内容乙')])
    render(<PendingInputQueueBar pipelineId="pipe-1" />)
    expect(screen.getByText('内容甲')).toBeInTheDocument()
    expect(screen.getByText('内容乙')).toBeInTheDocument()
    // 时间不再是文本列
    expect(screen.getByTestId('pending-queue-list').textContent).not.toMatch(/\d{1,2}:\d{2}/)
    // 时间挂在内容块的 title 上（toLocaleTimeString 渲染，只断言存在非空时间文本）
    const contentBlock = screen.getByText('内容甲').closest('[title]')
    expect(contentBlock?.getAttribute('title')).toMatch(/\d{1,2}:\d{2}/)
  })

  it('删除本条只移除对应条目（其余保留）', async () => {
    seed([item('a', '内容甲'), item('b', '内容乙')])
    render(<PendingInputQueueBar pipelineId="pipe-1" />)

    fireEvent.click(screen.getAllByRole('button', { name: '删除本条' })[0])
    await waitFor(() => {
      expect(screen.queryByText('内容甲')).toBeNull()
    })
    expect(screen.getByText('内容乙')).toBeInTheDocument()
  })

  it('逐条删空后回到零渲染', async () => {
    seed([item('a', '内容甲'), item('b', '内容乙')])
    render(<PendingInputQueueBar pipelineId="pipe-1" />)
    expect(screen.getByTestId('pending-queue-bar')).toBeInTheDocument()

    const api = await import('@/services/api/pipelines')
    vi.mocked(api.deletePendingInput).mockImplementation(async (_pid: string, id: string) => {
      pendingSeedHolder.items = pendingSeedHolder.items.filter((x) => x.id !== id)
    })
    fireEvent.click(screen.getAllByRole('button', { name: '删除本条' })[1])
    await waitFor(() => {
      expect(screen.queryByText('内容乙')).toBeNull()
    })
    fireEvent.click(screen.getByRole('button', { name: '删除本条' }))
    await waitFor(() => {
      expect(screen.queryByTestId('pending-queue-bar')).toBeNull()
    })
  })
})
