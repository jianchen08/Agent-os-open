// @feature: FP-0.2.四 前端Schema | @vision: V2 全能闭环 | @ci: frontend-test
/**
 * ApprovalGroupList.test.tsx — 三层分组列表面板（审批非阻塞 M2a）
 *
 * 覆盖验收面：默认全展开（无点击即见全部条目）、决策/权限两类混排徽标、
 * 兜底分组（无会话管道 →「独立任务」）、汇总计数、「只看待决策」拍平
 * （来源小字=管道在前·会话带前缀在后）、折叠仅用户主动且不持久化。
 */
import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { ApprovalGroupList } from '@/components/schema/ApprovalGroupList'
import type { ApprovalItemInput, GroupTitleResolver } from '@/utils/approvalGroups'

const resolver: GroupTitleResolver = {
  sessionTitle: (i) =>
    i.sessionId === 's-1' ? '灵汐重构' : i.sessionId === 's-2' ? '写小说' : '',
  pipelineLabel: (i) =>
    i.pipelineId === 'p-a' ? 'L1 编排' : i.pipelineId === 'p-orphan' ? '独立管道' : '',
}

/** 构造条目（缺省合法值，测试只覆盖关心的字段）。
 *  生产形态对齐（M2a 修复轮用户裁定「修数据源不换判据」）：决策 blocking:false
 *  （非阻塞队列）/ 权限 blocking:true（须当场处理）——与 human/service.py
 *  create_choice_request 按 category 派生的数据源同构。 */
function mk(over: Partial<ApprovalItemInput> & { requestId: string }): ApprovalItemInput {
  return {
    title: `条目-${over.requestId}`,
    category: 'decision',
    blocking: false,
    status: 'pending',
    sessionId: '',
    threadId: '',
    pipelineId: '',
    ...over,
  }
}

const baseItems: ApprovalItemInput[] = [
  mk({ requestId: 'd-1', sessionId: 's-1', pipelineId: 'p-a' }),
  mk({ requestId: 'pm-1', sessionId: 's-1', pipelineId: 'p-a', category: 'permission', blocking: true }),
  mk({ requestId: 'd-2', sessionId: 's-2', pipelineId: 'p-b' }),
  mk({ requestId: 'orphan-1', sessionId: '', threadId: '', pipelineId: 'p-orphan' }),
]

describe('ApprovalGroupList 默认全展开（§5.9）', () => {
  it('初始渲染：无任何点击，全部组头与全部条目行均可见', () => {
    render(<ApprovalGroupList items={baseItems} resolver={resolver} onSelect={vi.fn()} />)
    // 会话组头（L1）与管道组头（L2）全可见
    expect(screen.getByTestId('approval-session-s-1')).toBeTruthy()
    expect(screen.getByTestId('approval-session-s-2')).toBeTruthy()
    expect(screen.getByTestId('approval-pipeline-p-a')).toBeTruthy()
    // 全部条目行（L3）无需展开操作即可见
    expect(screen.getByTestId('approval-item-d-1')).toBeTruthy()
    expect(screen.getByTestId('approval-item-pm-1')).toBeTruthy()
    expect(screen.getByTestId('approval-item-d-2')).toBeTruthy()
    expect(screen.getByTestId('approval-item-orphan-1')).toBeTruthy()
    // 初始按钮为「全部折叠」（= 当前全展开态的证据）
    expect(screen.getByTestId('approval-collapse-all').textContent).toContain('全部折叠')
  })

  it('折叠仅用户主动：点会话组头只收起该组，其余组不受影响；再点恢复', () => {
    render(<ApprovalGroupList items={baseItems} resolver={resolver} onSelect={vi.fn()} />)
    fireEvent.click(screen.getByTestId('approval-session-s-1'))
    expect(screen.queryByTestId('approval-item-d-1')).toBeNull()
    expect(screen.queryByTestId('approval-item-pm-1')).toBeNull()
    // 其他组不受影响
    expect(screen.getByTestId('approval-item-d-2')).toBeTruthy()
    expect(screen.getByTestId('approval-item-orphan-1')).toBeTruthy()
    // 再点恢复（不持久化语义：状态仅存组件内）
    fireEvent.click(screen.getByTestId('approval-session-s-1'))
    expect(screen.getByTestId('approval-item-d-1')).toBeTruthy()
  })

  it('「全部折叠」一键收起全部，按钮翻转为「全部展开」；点回恢复全展开', () => {
    render(<ApprovalGroupList items={baseItems} resolver={resolver} onSelect={vi.fn()} />)
    fireEvent.click(screen.getByTestId('approval-collapse-all'))
    expect(screen.queryByTestId('approval-item-d-1')).toBeNull()
    expect(screen.queryByTestId('approval-item-orphan-1')).toBeNull()
    expect(screen.getByTestId('approval-collapse-all').textContent).toContain('全部展开')
    fireEvent.click(screen.getByTestId('approval-collapse-all'))
    expect(screen.getByTestId('approval-item-d-1')).toBeTruthy()
  })
})

describe('ApprovalGroupList 两类审批混排与徽标（§5.8.3）', () => {
  it('决策/权限徽标并存；权限条目带「须当场处理」', () => {
    render(<ApprovalGroupList items={baseItems} resolver={resolver} onSelect={vi.fn()} />)
    const row = screen.getByTestId('approval-item-pm-1')
    expect(row.textContent).toContain('权限')
    expect(row.textContent).toContain('须当场处理')
    const dRow = screen.getByTestId('approval-item-d-1')
    expect(dRow.textContent).toContain('决策')
    expect(dRow.textContent).not.toContain('须当场处理')
  })

  it('汇总条分栏计数：待决策 4 · 决策 3 · 权限 1', () => {
    render(<ApprovalGroupList items={baseItems} resolver={resolver} onSelect={vi.fn()} />)
    const summary = screen.getByTestId('approval-summary')
    expect(summary.textContent).toContain('待决策 4')
    expect(summary.textContent).toContain('决策 3')
    expect(summary.textContent).toContain('权限 1')
  })

  it('组头「待决策 N」徽标按组内待决数显示', () => {
    render(<ApprovalGroupList items={baseItems} resolver={resolver} onSelect={vi.fn()} />)
    const badges = screen.getAllByTestId('approval-session-pending-badge')
    const texts = badges.map((b) => b.textContent).join('|')
    expect(texts).toContain('待决策 2') // s-1 组（d-1 + pm-1）
    expect(texts).toContain('待决策 1') // s-2 组与独立任务组
  })
})

describe('ApprovalGroupList 兜底分组（§四 边界）', () => {
  it('无会话条目归「独立任务」组且默认展开', () => {
    render(<ApprovalGroupList items={baseItems} resolver={resolver} onSelect={vi.fn()} />)
    expect(screen.getByTestId('approval-session-__orphan__').textContent).toContain('独立任务')
    expect(screen.getByTestId('approval-item-orphan-1')).toBeTruthy()
    // 兜底组头用管道显示名（resolver 解析），不暴露裸 hex
    expect(screen.getByTestId('approval-pipeline-p-orphan').textContent).toContain('独立管道')
  })
})

describe('ApprovalGroupList 只看待决策拍平（§5.3）', () => {
  it('开启后拍平单层并滤除已决条目，来源小字=管道在前·会话带前缀在后', () => {
    const items = [
      mk({ requestId: 'keep-1', sessionId: 's-1', pipelineId: 'p-a' }),
      mk({ requestId: 'gone', sessionId: 's-1', pipelineId: 'p-a', status: 'denied' }),
    ]
    render(<ApprovalGroupList items={items} resolver={resolver} onSelect={vi.fn()} />)
    fireEvent.click(screen.getByTestId('approval-pending-only-toggle'))
    expect(screen.getByTestId('approval-item-keep-1')).toBeTruthy()
    expect(screen.queryByTestId('approval-item-gone')).toBeNull()
    // 拍平视图无组头（单层）
    expect(screen.queryByTestId('approval-session-s-1')).toBeNull()
    // 来源小字口径（用户裁定 2026-11-22）
    expect(screen.getByText('L1 编排 · 会话：灵汐重构')).toBeTruthy()
  })

  it('关闭开关恢复三层分组视图', () => {
    render(<ApprovalGroupList items={baseItems} resolver={resolver} onSelect={vi.fn()} />)
    const toggle = screen.getByTestId('approval-pending-only-toggle')
    fireEvent.click(toggle)
    expect(screen.queryByTestId('approval-session-s-1')).toBeNull()
    fireEvent.click(toggle)
    expect(screen.getByTestId('approval-session-s-1')).toBeTruthy()
  })
})

describe('ApprovalGroupList 选中联动', () => {
  it('点条目行上抛 onSelect（携带条目）；选中行高亮', () => {
    const onSelect = vi.fn()
    render(
      <ApprovalGroupList
        items={baseItems}
        resolver={resolver}
        selectedRequestId="d-2"
        onSelect={onSelect}
      />,
    )
    fireEvent.click(screen.getByTestId('approval-item-d-2'))
    expect(onSelect).toHaveBeenCalledWith(expect.objectContaining({ requestId: 'd-2' }))
    expect(screen.getByTestId('approval-item-d-2').className).toContain('bg-primary/10')
    expect(screen.getByTestId('approval-item-d-1').className).not.toContain('bg-primary/10')
  })
})

describe('SF-7 组头 aria-expanded（可访问性）', () => {
  it('会话与管道组头按钮 aria-expanded 如实反映展开态', () => {
    render(<ApprovalGroupList items={baseItems} resolver={resolver} onSelect={vi.fn()} />)
    const sessionHeader = screen.getByTestId('approval-session-s-1')
    expect(sessionHeader.getAttribute('aria-expanded')).toBe('true')
    fireEvent.click(sessionHeader)
    expect(sessionHeader.getAttribute('aria-expanded')).toBe('false')
    fireEvent.click(sessionHeader)
    expect(sessionHeader.getAttribute('aria-expanded')).toBe('true')
    const pipeHeader = screen.getByTestId('approval-pipeline-p-a')
    expect(pipeHeader.getAttribute('aria-expanded')).toBe('true')
    fireEvent.click(pipeHeader)
    expect(pipeHeader.getAttribute('aria-expanded')).toBe('false')
  })
})

describe('SF-6 键盘导航（§5.5：↑/↓ 移动选中 + Enter 确认）', () => {
  // 展示序 = compareItems 排序（pending → 权限先行 → blocking）→ [k2, k1, k3]
  const kbItems = [
    mk({ requestId: 'k1', sessionId: 's-1', pipelineId: 'p-a' }),
    mk({ requestId: 'k2', sessionId: 's-1', pipelineId: 'p-a', category: 'permission', blocking: true }),
    mk({ requestId: 'k3', sessionId: 's-2', pipelineId: 'p-b' }),
  ]

  it('ArrowDown/ArrowUp 按展示顺序移动选中并上抛 onSelect', () => {
    const onSelect = vi.fn()
    render(
      <ApprovalGroupList
        items={kbItems}
        resolver={resolver}
        selectedRequestId="k1"
        onSelect={onSelect}
      />,
    )
    const list = screen.getByTestId('approval-group-list')
    fireEvent.keyDown(list, { key: 'ArrowDown' })
    expect(onSelect).toHaveBeenLastCalledWith(expect.objectContaining({ requestId: 'k3' }))
    fireEvent.keyDown(list, { key: 'ArrowUp' })
    expect(onSelect).toHaveBeenLastCalledWith(expect.objectContaining({ requestId: 'k1' }))
    fireEvent.keyDown(list, { key: 'ArrowUp' })
    expect(onSelect).toHaveBeenLastCalledWith(expect.objectContaining({ requestId: 'k2' }))
  })

  it('ArrowUp 在首位不上抛越界（停在首条）；Enter 上抛当前选中', () => {
    const onSelect = vi.fn()
    render(
      <ApprovalGroupList
        items={kbItems}
        resolver={resolver}
        selectedRequestId="k2"
        onSelect={onSelect}
      />,
    )
    const list = screen.getByTestId('approval-group-list')
    fireEvent.keyDown(list, { key: 'ArrowUp' })
    expect(onSelect).toHaveBeenLastCalledWith(expect.objectContaining({ requestId: 'k2' }))
    fireEvent.keyDown(list, { key: 'Enter' })
    expect(onSelect).toHaveBeenLastCalledWith(expect.objectContaining({ requestId: 'k2' }))
  })
})

