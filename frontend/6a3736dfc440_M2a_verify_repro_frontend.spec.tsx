// @feature FP-0.2.四 前端Schema | @ci frontend-test
/**
 * 6a3736dfc440 M2a 修复轮功能验证 · 最小复现脚本（前端语义面）
 *
 * 独立验证 M2a 修复轮的两大功能语义（不复跑实现方自产测试，独立取数）：
 *   场景 1  权限审批行：渲染「权限」徽标 + 「须当场处理」；同组待决项内排在决策审批之前
 *   场景 2  决策审批行：渲染「决策」徽标；无「须当场处理」
 *   场景 3  缺省分类（generic）行：无「须当场处理」
 *   场景 4  NF-1 三症状：已决广播 → 定点移除（不计入「待决策 N」/不灰化留位/对账重拉不复活）
 *   场景 5  NF-3 新建可见性保留：pending 广播 → 触发 inbox 重拉对账 → 挂载后新建条目入列
 *   场景 6  排序契约：同组待决项 permission 恒在 decision 之前（两种数据形态都验）
 *
 * 数据来源：场景 1/2/3/6 的输入是**真实后端产出的 ticket 形态**（由
 * docs/working/6a3736dfc440_M2a_verify_repro.py 落盘的真实夹具），
 * 经 inboxTicketToItem 归一化后送进渲染层/排序层——不手写假数据
 * （手写失真夹具正是上轮 NF-2 的成因）。
 *
 * 运行（需先跑后端脚本产出夹具）：
 *   python3 "docs/working/6a3736dfc440_M2a_verify_repro.py"
 *   cd frontend && npx vitest run --config "6a3736dfc440_vitest.repro.config.ts"
 *
 * 落位说明：本 spec 落 frontend/ 根（而非 frontend/tests/）——① 裸包导入
 * （react/jsx-dev-runtime）需就近解析 frontend/node_modules；② 文件名用
 * .spec.tsx 而非 .test.tsx——仓内默认 vitest 车道只收 src/**|tests/** 下的
 * *.test.{ts,tsx}，本验证 spec 不混入既有测试车道（验证方不改签发测试树）。
 */

import { act, render, renderHook, screen, waitFor } from '@testing-library/react'
import { existsSync, readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ApprovalGroupList } from '@/components/schema/ApprovalGroupList'
import { useApprovalQueue } from '@/components/schema/useApprovalQueue'
import {
  countByCategory,
  groupApprovalTickets,
  inboxTicketToItem,
  mergeApprovalItems,
  type ApprovalItemInput,
  type GroupTitleResolver,
} from '@/utils/approvalGroups'
import type { WidgetDeclaration } from '@/services/schema/ContributionRegistry'

// globalWS：捕获订阅 handler，测试内手动触发（外部依赖 mock——非内部协作者）
const handlers = new Map<string, (raw: Record<string, unknown>) => void>()
vi.mock('@/services/websocket/GlobalWebSocket', () => ({
  globalWS: {
    subscribe: vi.fn((event: string, handler: (raw: Record<string, unknown>) => void) => {
      handlers.set(event, handler)
    }),
    unsubscribe: vi.fn((event: string) => {
      handlers.delete(event)
    }),
  },
}))

// apiClient：inbox 对账拉取 mock（外部依赖 mock）
const { apiClientGet } = vi.hoisted(() => ({
  apiClientGet: vi.fn(() => Promise.resolve({ data: { pipelines: [] } })),
}))
vi.mock('@/services/api/client', () => ({
  default: { get: apiClientGet },
  apiClient: { get: apiClientGet },
}))

/** 与 approval/plugin.json ui_schema 对齐的声明（触发面 = on_event:approval.created） */
const approvalDecl: WidgetDeclaration = {
  id: 'approval_panel',
  type: 'review_document',
  space: 'fullscreen',
  trigger: 'on_event:approval.created',
  props: {},
}

/** 声明数组须为模块级常量（引用稳定）：renderHook 回调每渲染新建数组会让
 *  useApprovalQueue 的 [declarations] effect 反复重跑 → setEventDecls → 重渲染
 *  → 无限循环（OOM）。生产侧 SchemaFullscreenHost 传的是稳定 prop 引用。 */
const DECLARATIONS: WidgetDeclaration[] = [approvalDecl]

const resolver: GroupTitleResolver = {
  sessionTitle: (i) => (i.sessionId === 's-verify' ? '验证会话' : ''),
  pipelineLabel: (i) => (i.pipelineId === 'p-verify' ? '验证管道' : ''),
}

/** 真实后端夹具（由后端复现脚本产出）——找不到即失败（不静默降级到手写假数据） */
function loadFixture(): Record<string, Record<string, unknown>> {
  const candidates = [
    resolve(process.cwd(), '../docs/working/6a3736dfc440_M2a_tickets_fixture.json'),
    resolve(process.cwd(), 'docs/working/6a3736dfc440_M2a_tickets_fixture.json'),
  ]
  const hit = candidates.find((p) => existsSync(p))
  if (!hit) {
    throw new Error(
      '真实后端夹具缺失：请先运行 python3 "docs/working/6a3736dfc440_M2a_verify_repro.py" 产出夹具',
    )
  }
  const parsed = JSON.parse(readFileSync(hit, 'utf-8')) as {
    tickets: Record<string, Record<string, unknown>>
  }
  return parsed.tickets
}

/** 真实 ticket → 前端分组条目（走生产归一化函数 inboxTicketToItem） */
function toItem(ticket: Record<string, unknown>): ApprovalItemInput {
  const item = inboxTicketToItem(ticket, 'approval_panel')
  if (!item) throw new Error(`ticket 归一化失败：${String(ticket.ticket_id)}`)
  return item
}

/** DOM 中的条目行顺序（data-testid 前缀序） */
function rowOrder(): string[] {
  return Array.from(document.querySelectorAll('[data-testid^="approval-item-"]')).map(
    (el) => el.getAttribute('data-testid') ?? '',
  )
}

describe('场景 1/2/3/6 · 真实后端 ticket → 徽标渲染与排序契约', () => {
  it('场景1：权限审批行渲染「权限」徽标 + 「须当场处理」，并排在同组决策审批之前', () => {
    const tickets = loadFixture()
    const perm = toItem(tickets.permission)
    const dec = toItem(tickets.decision)

    // 前置：真实后端语义（ticket 归一化后 blocking/category 保持同构）
    expect(perm.category).toBe('permission')
    expect(perm.blocking).toBe(true)
    expect(dec.category).toBe('decision')
    expect(dec.blocking).toBe(false)

    render(<ApprovalGroupList items={[dec, perm]} resolver={resolver} onSelect={vi.fn()} />)

    const permRow = screen.getByTestId(`approval-item-${perm.requestId}`)
    const decRow = screen.getByTestId(`approval-item-${dec.requestId}`)
    // 徽标 + 「须当场处理」
    expect(permRow.textContent).toContain('权限')
    expect(permRow.textContent).toContain('须当场处理')
    // 同组对照：决策行无「须当场处理」（提示只在权限行出现）
    expect(decRow.textContent).toContain('决策')
    expect(decRow.textContent).not.toContain('须当场处理')
    // 排序：同组待决项内权限恒在决策之前（输入顺序故意给反序，防「巧合通过」）
    const order = rowOrder()
    expect(order.indexOf(`approval-item-${perm.requestId}`)).toBeLessThan(
      order.indexOf(`approval-item-${dec.requestId}`),
    )
  })

  it('场景2：决策审批行渲染「决策」徽标且无「须当场处理」', () => {
    const tickets = loadFixture()
    const dec = toItem(tickets.decision)
    render(<ApprovalGroupList items={[dec]} resolver={resolver} onSelect={vi.fn()} />)
    const decRow = screen.getByTestId(`approval-item-${dec.requestId}`)
    expect(decRow.textContent).toContain('决策')
    expect(decRow.textContent).not.toContain('须当场处理')
  })

  it('场景3：缺省分类（generic）行无「须当场处理」（提示只在权限行出现）', () => {
    const tickets = loadFixture()
    const generic = toItem(tickets.default)
    expect(generic.category).toBe('generic')
    expect(generic.blocking).toBe(false)
    render(<ApprovalGroupList items={[generic]} resolver={resolver} onSelect={vi.fn()} />)
    const row = screen.getByTestId(`approval-item-${generic.requestId}`)
    expect(row.textContent).not.toContain('须当场处理')
    // 汇总条也不计入权限栏（「须当场处理」语义边界）
    expect(screen.getByTestId('approval-summary').textContent).not.toContain('权限')
  })

  it('场景6：排序契约在两种数据形态下都成立（permission 恒在 decision 之前）', () => {
    const tickets = loadFixture()
    const perm = toItem(tickets.permission)
    const dec = toItem(tickets.decision)

    // 形态一：新生产形态（决策 blocking=false / 权限 blocking=true）——真实后端产出
    const groupsNew = groupApprovalTickets([dec, perm])
    const orderNew = groupsNew[0].pipelines.flatMap((p) => p.items.map((i) => i.requestId))
    expect(orderNew.indexOf(perm.requestId)).toBeLessThan(orderNew.indexOf(dec.requestId))

    // 形态二：旧生产形态（两类 blocking 恒 true —— 数据源修复前的历史形态）
    const oldShape = [
      { ...dec, blocking: true },
      { ...perm, blocking: true },
    ] as ApprovalItemInput[]
    const groupsOld = groupApprovalTickets(oldShape)
    const orderOld = groupsOld[0].pipelines.flatMap((p) => p.items.map((i) => i.requestId))
    expect(orderOld.indexOf(perm.requestId)).toBeLessThan(orderOld.indexOf(dec.requestId))
  })
})

describe('场景 4/5 · 审批队列 hook：定点移除（NF-1）与新建可见性（NF-3）', () => {
  beforeEach(() => {
    handlers.clear()
    apiClientGet.mockReset()
    apiClientGet.mockResolvedValue({ data: { pipelines: [] } })
  })

  it('场景4：已决广播 → 该条目定点移除（不计数 / 不灰化留位 / 对账重拉不复活）', async () => {
    const { result } = renderHook(() => useApprovalQueue({ declarations: DECLARATIONS }))
    await waitFor(() => expect(handlers.get('approval_inbox_changed')).toBeTruthy())

    // 用户视角：一条待决审批进入队列（WS 实时路径）
    act(() => {
      handlers.get('approval.created')?.({
        request_id: 't-gone',
        title: '待决审批',
        options: ['批准', '拒绝'],
        mode: 'choice',
        category: 'decision',
        blocking: false,
      })
    })
    await waitFor(() => expect(result.current.queue.map((i) => i.requestId)).toContain('t-gone'))
    expect(countByCategory(result.current.queue).pendingTotal).toBe(1)

    const inboxCallsBefore = apiClientGet.mock.calls.length

    // 远端裁决回写广播（payload 携带 ticket_id + 新状态）
    act(() => {
      handlers.get('approval_inbox_changed')?.({ ticket_id: 't-gone', status: 'approved' })
    })

    // 症状1：不再计入「待决策 N」
    expect(result.current.queue.map((i) => i.requestId)).not.toContain('t-gone')
    expect(countByCategory(result.current.queue).pendingTotal).toBe(0)
    // 症状2：不灰化留位（条目整体消失，非保留为已决灰行）
    expect(result.current.queue.find((i) => i.requestId === 't-gone')).toBeUndefined()
    // 定点移除 = 不整表重拉
    expect(apiClientGet.mock.calls.length).toBe(inboxCallsBefore)

    // 症状3：对账重拉不复活（后端已决未消费窗口带回该条目 → 仍不入队）
    apiClientGet.mockResolvedValue({
      data: {
        pipelines: [
          {
            pipeline_id: 'p-verify',
            tickets: [{ ticket_id: 't-gone', title: '待决审批', status: 'approved' }],
          },
        ],
      },
    })
    act(() => {
      handlers.get('approval_inbox_changed')?.({ ticket_id: 't-other', status: 'pending' })
    })
    await waitFor(() => expect(apiClientGet.mock.calls.length).toBeGreaterThan(inboxCallsBefore))
    expect(result.current.queue.map((i) => i.requestId)).not.toContain('t-gone')
  })

  it('场景5：pending 广播 → 触发 inbox 重拉对账，挂载后新建的审批条目入列（MF-3 语义不被破坏）', async () => {
    const { result } = renderHook(() => useApprovalQueue({ declarations: DECLARATIONS }))
    await waitFor(() => expect(handlers.get('approval_inbox_changed')).toBeTruthy())

    // 挂载时对账（首次拉取）——此时后端还没有该条目
    await waitFor(() => expect(apiClientGet.mock.calls.length).toBeGreaterThan(0))
    expect(result.current.queue.map((i) => i.requestId)).not.toContain('t-new')

    // 挂载后新建 → 后端广播 pending → 前端重拉对账 → 条目入列
    apiClientGet.mockResolvedValue({
      data: {
        pipelines: [
          {
            pipeline_id: 'p-verify',
            tickets: [{ ticket_id: 't-new', title: '挂载后新建', status: 'pending' }],
          },
        ],
      },
    })
    const callsBefore = apiClientGet.mock.calls.length
    act(() => {
      handlers.get('approval_inbox_changed')?.({ ticket_id: 't-new', status: 'pending' })
    })
    await waitFor(() => expect(apiClientGet.mock.calls.length).toBeGreaterThan(callsBefore))
    await waitFor(() => expect(result.current.queue.map((i) => i.requestId)).toContain('t-new'))
  })

  it('补充场景S2：广播 payload 异常形状（缺 ticket_id/status）→ 保守重拉不丢变更、不误删条目', async () => {
    const { result } = renderHook(() => useApprovalQueue({ declarations: DECLARATIONS }))
    await waitFor(() => expect(handlers.get('approval_inbox_changed')).toBeTruthy())

    act(() => {
      handlers.get('approval.created')?.({
        request_id: 't-keep',
        title: '待决审批',
        options: ['批准', '拒绝'],
        mode: 'choice',
      })
    })
    await waitFor(() => expect(result.current.queue.map((i) => i.requestId)).toContain('t-keep'))

    const callsBefore = apiClientGet.mock.calls.length
    // 异常 payload：无 ticket_id / 无 status → 不能定点移除（无从得知移除谁）→ 走重拉
    act(() => {
      handlers.get('approval_inbox_changed')?.({ something: 'unexpected' })
    })
    await waitFor(() => expect(apiClientGet.mock.calls.length).toBeGreaterThan(callsBefore))
    // 未误删既有待决条目
    expect(result.current.queue.map((i) => i.requestId)).toContain('t-keep')
  })

  it('补充场景S3：已决条目作为「新条目」到达时不入队（不复活）', () => {
    const merged = mergeApprovalItems(
      [{ requestId: 'other', status: 'pending' }] as ApprovalItemInput[],
      [{ requestId: 'r-gone', status: 'denied' }] as ApprovalItemInput[],
    )
    expect(merged.map((i) => i.requestId)).toEqual(['other'])
  })
})
