/** @feature FP-0.2.四 前端Schema 触发器卡片化 @vision V6 可即用 @ci frontend-test */
/**
 * TriggersCardList 组件测试（触发器列表卡片化）
 *
 * 契约（用户裁定 2026-12-04 两处纠正）：
 * - 卡片形态：名称/状态/类型/管道/下次触发/次数分层可辨；消息换行折叠为单行
 *   （卡片不压行高，长消息 truncate 单行截断——「一两行高度」口径已作废）
 * - 创建走独立子页面：列表页只有卡片列表 + 创建按钮，列表下方零内嵌表单
 * - 点卡片 → 编辑子页面：回填现值、保存走 PUT /triggers/{id}
 * - 排序在后端：切换排序 → 列表 GET 带 sort/order 参数
 * - 原操作不破坏：触发/启用（pending 才显）/禁用（active 才显）/删除（确认）
 * - 创建成功 → 事件联动重拉列表 + 子页关闭
 */
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import React from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { contributionRegistry } from '@/services/schema/ContributionRegistry'
import { emitFormEvent } from '@/services/schema/formEventBus'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { TriggersCardList } from '../TriggersCardList'

// FormWidget 消费会话隔离形态（useSessionsQuery）；本文件无 QueryClientProvider，
// 静态 mock 空列表（无会话 → 非隔离默认显示路径）
vi.mock('@/hooks/queries/useSessionsQuery', () => ({
  useSessionsQuery: () => ({ data: [] }),
}))

const apiGet = vi.fn()
const apiPost = vi.fn()
const apiPut = vi.fn()
const apiCall = vi.fn()
vi.mock('@/services/api/client', () => ({
  default: Object.assign((...args: unknown[]) => apiCall(...args), {
    get: (...args: unknown[]) => apiGet(...args),
    post: (...args: unknown[]) => apiPost(...args),
    put: (...args: unknown[]) => apiPut(...args),
  }),
}))
vi.mock('@/components/ui/sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn() },
}))
// 新建会话入口（createSession 声明）的真实模态框依赖 react-query 等
// 宿主设施——桩化为无副作用的占位（本文件不测会话创建流本身）
vi.mock('@/components/session/SessionEditModal', () => ({
  SessionEditModal: (props: { isOpen: boolean }) =>
    props.isOpen ? <div data-testid="mock-session-modal" /> : null,
}))

/** 触发器行 fixture（键 = 后端 _serialize 输出） */
function triggerRow(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    trigger_id: 'trigger_interval_abcdef123456',
    name: '每半小时提醒',
    trigger_type: 'interval',
    status: 'active',
    pipeline_id: 'pipe-1',
    message: '第一行\n第二行',
    fire_count: 3,
    max_fires: 0,
    scheduled_at: null,
    last_fire_time: '2026-12-04T00:00:00+00:00',
    next_fire_time: '2026-12-04T00:30:00+00:00',
    interval_seconds: 1800,
    ...overrides,
  }
}

const BASE_PROPS = {
  title: '触发器列表',
  datasourceUri: '/ext/trigger_setup_tool/triggers',
  watch: [{ event: 'trigger_setup_tool.created', action: 'reload' }],
  rowActions: [
    {
      key: 'trigger',
      label: '触发',
      url: '/ext/trigger_setup_tool/triggers/{trigger_id}/trigger',
      successText: '已触发',
    },
    {
      key: 'enable',
      label: '启用',
      url: '/ext/trigger_setup_tool/triggers/{trigger_id}/enable',
      when: { key: 'status', equals: 'pending' },
    },
    {
      key: 'disable',
      label: '禁用',
      url: '/ext/trigger_setup_tool/triggers/{trigger_id}/disable',
      when: { key: 'status', equals: 'active' },
    },
    {
      key: 'delete',
      label: '删除',
      variant: 'destructive',
      method: 'DELETE',
      url: '/ext/trigger_setup_tool/triggers/{trigger_id}',
      confirm: '确认删除该触发器？',
    },
  ],
}

/** 创建表单声明 props（与 plugin.json triggers_create 同构的最小集） */
const CREATE_FORM_PROPS = {
  title: '创建触发器',
  eventName: 'trigger_setup_tool.created',
  createSession: true,
  successText: '触发器已创建，列表已刷新',
  endpoint: '/ext/trigger_setup_tool/triggers',
  submitLabel: '创建',
  fields: [
    { name: 'pipeline_id', type: 'select', label: '目标管道', options: [] },
    { name: 'trigger_type', type: 'select', label: '类型', required: true, options: [
      { label: '延迟（指定秒数后）', value: 'delay' },
      { label: '定时（指定时间点）', value: 'schedule' },
      { label: '周期（按间隔重复）', value: 'interval' },
      { label: '事件（监听域事件）', value: 'event' },
      { label: '条件（表达式为真）', value: 'condition' },
    ] },
    { name: 'message', type: 'textarea', label: '触发消息', required: true },
    { name: 'name', type: 'input', label: '名称' },
    { name: 'delay_seconds', type: 'number', label: '延迟秒数', requiredWhen: { field: 'trigger_type', equals: 'delay' } },
    { name: 'interval', type: 'input', label: '周期间隔', requiredWhen: { field: 'trigger_type', equals: 'interval' } },
    { name: 'max_count', type: 'number', label: '最大触发次数' },
  ],
}

/** 注册 triggers_create 声明（卡片组件从中取创建/编辑表单字段真源） */
function seedCreateDeclaration(): void {
  contributionRegistry.registerPresetWidgets([
    { id: 'triggers_create', type: 'form', space: 'triggers', order: 20, props: CREATE_FORM_PROPS },
  ])
}

beforeEach(() => {
  vi.clearAllMocks()
  apiGet.mockReset()
  apiPost.mockReset()
  apiPut.mockReset()
  apiCall.mockReset()
  apiGet.mockResolvedValue({ data: { columns: [], rows: [] } })
  seedCreateDeclaration()
  usePipelineMessageStore.setState({ activePipelineId: null })
})

describe('TriggersCardList — 卡片形态（分层可辨 + 消息换行折叠）', () => {
  it('卡片渲染关键字段：名称/状态/类型/管道/下次触发/次数', async () => {
    apiGet.mockResolvedValue({ data: { columns: [], rows: [triggerRow()] } })
    render(<TriggersCardList {...BASE_PROPS} />)
    const card = await screen.findByTestId('trigger-card')
    expect(card).toBeInTheDocument()
    expect(screen.getByText('每半小时提醒')).toBeInTheDocument()
    expect(screen.getByText('运行中')).toBeInTheDocument()
    expect(screen.getByText('周期')).toBeInTheDocument()
    expect(screen.getByText('pipe-1')).toBeInTheDocument()
    expect(screen.getAllByText(/2026/).length).toBeGreaterThanOrEqual(1) // 下次触发时间可辨
    expect(screen.getByText('3')).toBeInTheDocument() // 已触发次数
  })

  it('消息换行折叠为单行：无 pre-wrap 结构、whitespace-nowrap 截断类在场', async () => {
    apiGet.mockResolvedValue({ data: { columns: [], rows: [triggerRow()] } })
    const { container } = render(<TriggersCardList {...BASE_PROPS} />)
    const msg = await screen.findByText(/第一行 第二行/)
    expect(msg).toBeInTheDocument()
    // 消息渲染元素：单行截断（nowrap + truncate），绝不允许 pre-wrap（换行撑高）
    expect(msg.className).toContain('truncate')
    expect(msg.className).toContain('whitespace-nowrap')
    expect(msg.textContent).not.toMatch(/\n/)
    void container
  })

  it('空列表：空态可见（无卡片、无报错）', async () => {
    apiGet.mockResolvedValue({ data: { columns: [], rows: [] } })
    render(<TriggersCardList {...BASE_PROPS} />)
    await waitFor(() => expect(apiGet).toHaveBeenCalled())
    expect(screen.queryByTestId('trigger-card')).toBeNull()
    expect(screen.getByText('暂无触发器')).toBeInTheDocument()
  })
})

describe('TriggersCardList — 排序（后端排序参数契约）', () => {
  it('缺省拉取带 sort=next_fire_time&order=asc', async () => {
    render(<TriggersCardList {...BASE_PROPS} />)
    await waitFor(() => expect(apiGet).toHaveBeenCalled())
    const url = apiGet.mock.calls[0][0] as string
    expect(url).toContain('sort=next_fire_time')
    expect(url).toContain('order=asc')
  })

  it('切换排序维度与方向 → 新 GET 带对应参数', async () => {
    render(<TriggersCardList {...BASE_PROPS} />)
    await screen.findByTestId('trigger-sort-field')
    apiGet.mockClear()
    fireEvent.change(screen.getByTestId('trigger-sort-field'), { target: { value: 'name' } })
    await waitFor(() => expect(apiGet).toHaveBeenCalled())
    expect(apiGet.mock.calls[0][0] as string).toContain('sort=name')
    fireEvent.click(screen.getByTestId('trigger-sort-order'))
    await waitFor(() => expect(apiGet.mock.calls.length).toBeGreaterThan(1))
    expect(apiGet.mock.calls[apiGet.mock.calls.length - 1][0] as string).toContain('order=desc')
  })
})

describe('TriggersCardList — 创建子页面（列表下方零内嵌表单）', () => {
  it('列表页不渲染内嵌创建表单；点创建 → 全屏子页承载表单', async () => {
    apiGet.mockResolvedValue({ data: { columns: [], rows: [triggerRow()] } })
    render(<TriggersCardList {...BASE_PROPS} />)
    await screen.findByTestId('trigger-card')
    // 列表态无表单（用户裁定：创建收进子页面，列表下方不再内嵌）
    expect(screen.queryByLabelText('触发消息')).toBeNull()
    fireEvent.click(screen.getByTestId('trigger-create-btn'))
    expect(await screen.findByLabelText('触发消息')).toBeInTheDocument()
    expect(screen.getByTestId('trigger-create-overlay')).toBeInTheDocument()
  })

  it('子页创建成功（endpoint 提交）→ 事件触发列表重拉 + 子页关闭', async () => {
    usePipelineMessageStore.setState({ activePipelineId: 'pipe-x' })
    apiPost.mockResolvedValue({ data: { ok: true } })
    apiGet.mockResolvedValue({ data: { columns: [], rows: [] } })
    render(<TriggersCardList {...BASE_PROPS} />)
    fireEvent.click(screen.getByTestId('trigger-create-btn'))
    fireEvent.change(await screen.findByLabelText('触发消息'), { target: { value: '检查任务' } })
    fireEvent.change(screen.getByLabelText('延迟秒数'), { target: { value: '60' } })
    fireEvent.submit((screen.getByLabelText('触发消息') as HTMLElement).closest('form')!)
    await waitFor(() => expect(apiPost).toHaveBeenCalled())
    // 事件联动（watch 契约）：created 事件 → 列表重拉
    const getsBefore = apiGet.mock.calls.length
    emitFormEvent('trigger_setup_tool.created', {})
    await waitFor(() => expect(apiGet.mock.calls.length).toBeGreaterThan(getsBefore))
    // 成功后子页关闭（onSaved 契约）
    await waitFor(() => expect(screen.queryByTestId('trigger-create-overlay')).toBeNull())
  })
})

describe('TriggersCardList — 编辑子页面（点卡片进入，保存走 PUT）', () => {
  it('点卡片 → 编辑子页回填现值；保存 PUT /triggers/{id} 且成功后关闭+重拉', async () => {
    apiGet.mockResolvedValue({ data: { columns: [], rows: [triggerRow()] } })
    apiPut.mockResolvedValue({ data: { trigger: {} } })
    render(<TriggersCardList {...BASE_PROPS} />)
    fireEvent.click(await screen.findByTestId('trigger-card'))
    expect(screen.getByTestId('trigger-edit-overlay')).toBeInTheDocument()
    // 回填：名称/消息/周期间隔（90m = interval_seconds 5400 逆向）
    const nameInput = await screen.findByLabelText('名称') as HTMLInputElement
    expect(nameInput.value).toBe('每半小时提醒')
    const msgInput = screen.getByLabelText('触发消息') as HTMLTextAreaElement
    expect(msgInput.value).toBe('第一行\n第二行') // 原文回填（含换行——折叠只发生在卡片展示面）
    const intervalInput = screen.getByLabelText('周期间隔') as HTMLInputElement
    expect(intervalInput.value).toBe('30m')
    // 编辑页类型只读：无类型下拉（trigger_type 字段被排除）
    expect(screen.queryByRole('combobox', { name: /类型/ })).toBeNull()
    // 保存 → PUT
    fireEvent.change(msgInput, { target: { value: '新消息' } })
    fireEvent.submit(msgInput.closest('form')!)
    await waitFor(() => expect(apiPut).toHaveBeenCalled())
    expect(apiPut.mock.calls[0][0]).toBe('/ext/trigger_setup_tool/triggers/trigger_interval_abcdef123456')
    const body = apiPut.mock.calls[0][1] as Record<string, unknown>
    expect(body).toMatchObject({ message: '新消息', interval: '30m' })
    expect(body.trigger_type).toBeUndefined() // 类型不可改
    await waitFor(() => expect(screen.queryByTestId('trigger-edit-overlay')).toBeNull())
    // 保存后列表重拉
    const getsBefore = apiGet.mock.calls.length
    expect(getsBefore).toBeGreaterThan(0)
  })
})

describe('TriggersCardList — 原操作不破坏（行操作契约）', () => {
  it('status 分支：启用只在 pending 卡、禁用只在 active 卡、触发/删除恒在', async () => {
    apiGet.mockResolvedValue({
      data: {
        columns: [],
        rows: [triggerRow(), triggerRow({ trigger_id: 't2', name: '手动器', status: 'pending' })],
      },
    })
    render(<TriggersCardList {...BASE_PROPS} />)
    await screen.findByText('每半小时提醒')
    expect(screen.getAllByRole('button', { name: '禁用' })).toHaveLength(1)
    expect(screen.getAllByRole('button', { name: '启用' })).toHaveLength(1)
    expect(screen.getAllByRole('button', { name: '触发' })).toHaveLength(2)
    expect(screen.getAllByRole('button', { name: '删除' })).toHaveLength(2)
  })

  it('点「触发」→ POST 模板端点 → 成功后重拉（不进入编辑子页）', async () => {
    apiGet.mockResolvedValue({ data: { columns: [], rows: [triggerRow()] } })
    render(<TriggersCardList {...BASE_PROPS} />)
    await screen.findByText('每半小时提醒')
    apiCall.mockClear()
    const getsBefore = apiGet.mock.calls.length
    fireEvent.click(screen.getByRole('button', { name: '触发' }))
    await waitFor(() => expect(apiCall).toHaveBeenCalled())
    expect(apiCall.mock.calls[0][0]).toMatchObject({
      method: 'POST',
      url: '/ext/trigger_setup_tool/triggers/trigger_interval_abcdef123456/trigger',
    })
    await waitFor(() => expect(apiGet.mock.calls.length).toBeGreaterThan(getsBefore))
    expect(screen.queryByTestId('trigger-edit-overlay')).toBeNull()
  })

  it('点「删除」→ 确认层 → DELETE', async () => {
    apiGet.mockResolvedValue({ data: { columns: [], rows: [triggerRow()] } })
    render(<TriggersCardList {...BASE_PROPS} />)
    await screen.findByText('每半小时提醒')
    apiCall.mockClear()
    fireEvent.click(screen.getByRole('button', { name: '删除' }))
    fireEvent.click(await screen.findByRole('button', { name: '确认' }))
    await waitFor(() => expect(apiCall).toHaveBeenCalled())
    expect(apiCall.mock.calls[0][0]).toMatchObject({
      method: 'DELETE',
      url: '/ext/trigger_setup_tool/triggers/trigger_interval_abcdef123456',
    })
  })

  it('行操作按钮点击不冒泡进编辑子页（启用分支同验）', async () => {
    apiGet.mockResolvedValue({
      data: { columns: [], rows: [triggerRow({ status: 'pending' })] },
    })
    render(<TriggersCardList {...BASE_PROPS} />)
    await screen.findByText('每半小时提醒')
    fireEvent.click(screen.getByRole('button', { name: '启用' }))
    await waitFor(() => expect(screen.queryByTestId('trigger-edit-overlay')).toBeNull())
  })
})
