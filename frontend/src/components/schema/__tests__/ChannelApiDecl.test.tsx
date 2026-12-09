/** @feature FP-0.2.四 前端Schema 触发器声明契约 @vision V6 可即用 @ci frontend-test */
/**
 * triggers 触发器声明契约测试（B1：TriggersPage 声明化替代 → 2026-12-04 卡片化改造）
 *
 * 读 trigger_setup_tool plugin.json（生产声明，channel_api 退役后随域迁入）
 * → 装载 → 断言声明契约（triggers_table 行操作/watch + triggers_create 表单
 * 字段契约 + 页面承载者）。列表/行操作渲染行为已随卡片化改造迁至
 * TriggersCardList.test.tsx（生产承载件），本文件保留声明契约与创建表单流
 * （经生产承载件 TriggersCardList 的创建子页面驱动）。
 *
 * 契约与后端锁步（http_api.py）：行字段 trigger_id/status（非 id/enabled）；
 * 创建表单字段 = trigger_setup 工具入参（trigger_type/message/pipeline_id…），
 * pipeline_id 选项拉 /ext/trigger_setup_tool/pipelines。
 */
import fs from 'node:fs'
import path from 'node:path'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import React from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { TriggersCardList } from '@/components/schema/widgets/TriggersCardList'
import { contributionRegistry } from '@/services/schema/ContributionRegistry'
import { initializeWidgets } from '@/services/schema/registerWidgets'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { useSessionListStore } from '@/stores/sessionListStore'

// FormWidget 现消费会话隔离形态（useSessionsQuery）计算权限档显示默认；
// 本文件无 QueryClientProvider，静态 mock 空列表（无会话 → 非隔离默认显示路径）
vi.mock('@/hooks/queries/useSessionsQuery', () => ({
  useSessionsQuery: () => ({ data: [] }),
}))

const apiGet = vi.fn()
const apiPost = vi.fn()
const apiCall = vi.fn()
vi.mock('@/services/api/client', () => ({
  default: Object.assign(
    (...args: unknown[]) => apiCall(...args),
    {
      get: (...args: unknown[]) => apiGet(...args),
      post: (...args: unknown[]) => apiPost(...args),
    },
  ),
}))
vi.mock('@/components/ui/sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn() },
}))
// 新建会话入口（createSession 声明）打开的真实模态框依赖 react-query 等
// 宿主设施——桩化并暴露保存按钮驱动 onSave 回调
vi.mock('@/components/session/SessionEditModal', () => ({
  SessionEditModal: (props: { isOpen: boolean; onSave: (...args: unknown[]) => void }) =>
    props.isOpen ? (
      <button
        type="button"
        data-testid="mock-session-modal-save"
        onClick={() => props.onSave(null, '触发目标会话', null, { fieldMetadata: {} })}
      >
        mock保存
      </button>
    ) : null,
}))

const PLUGIN = JSON.parse(
  fs.readFileSync(
    path.resolve(__dirname, '../../../../../plugins/shared/triggers_ext/plugin.json'),
    'utf-8',
  ),
) as {
  id: string
  name: string
  ui_schema?: { widgets: Array<Record<string, unknown>> }
  contributes?: { pages: Array<Record<string, unknown>> }
}

beforeEach(() => {
  vi.clearAllMocks()
  apiGet.mockReset()
  apiCall.mockReset()
  apiGet.mockResolvedValue({ data: {} })
  apiCall.mockResolvedValue({ data: { ok: true } })
  usePipelineMessageStore.setState({ activePipelineId: null })
  initializeWidgets()
  contributionRegistry.loadFromSchema({
    agents: [{ id: PLUGIN.id, ui_schema: PLUGIN.ui_schema }],
    plugin_configs: [],
    plugin_contributes: [
      { plugin_id: PLUGIN.id, plugin_name: PLUGIN.name, contributes: PLUGIN.contributes },
    ],
  })
})

/** 打开创建子页面（卡片化后创建表单收进独立子页，列表下方零内嵌表单） */
async function openCreateOverlay(): Promise<void> {
  render(<TriggersCardList space="triggers" />)
  fireEvent.click(await screen.findByTestId('trigger-create-btn'))
  await screen.findByLabelText('触发消息')
}

describe('trigger_setup_tool 触发器声明（B1 + 卡片化）', () => {
  it('声明存在：triggers_table（列+rowActions+watch）与 triggers_create（form 契约字段）；页面承载者 = triggers_card_list', () => {
    const widgets = contributionRegistry.getAllWidgets()
    const table = widgets.find((w) => w.id === 'triggers_table')
    expect(table?.type).toBe('table')
    const tableProps = table?.props as {
      columns?: Array<{ key: string }>
      rowActions?: Array<{ key: string; url: string; when?: { key: string; equals?: unknown } }>
      watch?: Array<{ event: string; action: string }>
    } | undefined
    // 行操作 URL 模板用真实行字段 trigger_id（_serialize 键）；启停按 status 分支
    expect(tableProps?.rowActions).toHaveLength(4)
    for (const action of tableProps?.rowActions ?? []) {
      expect(action.url).toContain('{trigger_id}')
    }
    const enable = tableProps?.rowActions?.find((a) => a.key === 'enable')
    expect(enable?.when).toEqual({ key: 'status', equals: 'pending' })
    const disable = tableProps?.rowActions?.find((a) => a.key === 'disable')
    expect(disable?.when).toEqual({ key: 'status', equals: 'active' })
    // 创建成功 → 卡片列表重拉（G3 声明联动，卡片承载件消费同一 watch 契约）
    expect(tableProps?.watch).toEqual([
      { event: 'trigger_setup_tool.created', action: 'reload' },
    ])
    // 声明列优先（curated 视图，键与 _serialize 输出对齐）
    expect(tableProps?.columns?.map((c) => c.key)).toEqual(
      expect.arrayContaining(['name', 'trigger_type', 'status', 'pipeline_id']),
    )

    const form = widgets.find((w) => w.id === 'triggers_create')
    expect(form?.type).toBe('form')
    const formProps = form?.props as {
      eventName?: string
      createSession?: boolean
      fields?: Array<{
        name: string
        datasourceUri?: string
        required?: boolean
        requiredWhen?: { field: string; equals: string }
      }>
      endpoint?: string
    } | undefined
    expect(formProps?.endpoint).toBe('/ext/trigger_setup_tool/triggers')
    expect(formProps?.eventName).toBe('trigger_setup_tool.created')
    // 无激活管道时提供「新建会话」入口（模态框复用会话创建流）
    expect(formProps?.createSession).toBe(true)
    const fields = formProps?.fields ?? []
    // 创建表单字段 = trigger_setup 工具入参（后端契约），管道选项走 /pipelines
    expect(fields.find((f) => f.name === 'trigger_type')?.required).toBe(true)
    expect(fields.find((f) => f.name === 'message')?.required).toBe(true)
    expect(fields.find((f) => f.name === 'pipeline_id')?.datasourceUri).toBe(
      '/ext/trigger_setup_tool/pipelines',
    )
    // 类型专属参数条件必填（requiredWhen 与工具入参语义锁步：X 类型必填 x 参数）
    const conditional: Record<string, { field: string; equals: string }> = {}
    for (const f of fields) {
      if (f.requiredWhen) conditional[f.name] = f.requiredWhen
    }
    expect(conditional).toEqual({
      delay_seconds: { field: 'trigger_type', equals: 'delay' },
      schedule_time: { field: 'trigger_type', equals: 'schedule' },
      interval: { field: 'trigger_type', equals: 'interval' },
      event_type: { field: 'trigger_type', equals: 'event' },
      condition: { field: 'trigger_type', equals: 'condition' },
    })

    // 页面承载者：卡片化改造后 = triggers_card_list（widget_stage 平铺承载退役）
    const page = contributionRegistry.getPages().find((p) => p.id === 'triggers')
    expect(page?.path).toBe('/triggers')
    expect(page?.widget).toBe('triggers_card_list')
  })

  it('创建子页面：填消息提交（类型预选首项）→ 切类型再提交（body=工具入参契约）', async () => {
    // 目标管道留空 → 载荷回落当前激活管道（BUG-22：无激活管道的提交已被
    // FormWidget 本地拦截，payload 契约锚在「有激活管道」场景）
    usePipelineMessageStore.setState({ activePipelineId: 'pipe-x' })
    apiPost.mockResolvedValue({ data: { ok: true } })
    apiGet.mockResolvedValue({ data: { columns: [], rows: [] } })
    await openCreateOverlay()

    // 类型 select 值缺省时落首选项（RJSF/antd 既有语义）——delay 类型须带
    // delay_seconds（requiredWhen 条件必填），填消息+延迟秒数后可提交
    fireEvent.change(screen.getByLabelText('触发消息'), { target: { value: '检查任务状态' } })
    fireEvent.change(screen.getByLabelText('延迟秒数'), { target: { value: '60' } })
    fireEvent.submit((screen.getByLabelText('触发消息') as HTMLElement).closest('form')!)
    await waitFor(() => expect(apiPost).toHaveBeenCalled())
    const body = apiPost.mock.calls[0][1] as Record<string, unknown>
    expect(body).toMatchObject({
      trigger_type: 'delay',
      message: '检查任务状态',
      delay_seconds: 60,
      pipeline_id: 'pipe-x',
    })

    // 创建成功 → 子页自动关闭（onSaved 契约，卡片化后创建收进独立子页）
    await waitFor(() => expect(screen.queryByLabelText('触发消息')).toBeNull())
    // 重开子页做第二轮：切类型（antd Select：mouseDown 展开 → 点选项）→
    // 提交体跟随切换；interval 类型须带 interval（requiredWhen 条件必填）
    fireEvent.click(screen.getByTestId('trigger-create-btn'))
    await screen.findByLabelText('触发消息')
    // 重开子页 = 全新表单实例，必填字段重新填写
    fireEvent.change(screen.getByLabelText('触发消息'), { target: { value: '检查任务状态' } })
    fireEvent.mouseDown(screen.getByRole('combobox', { name: /类型/ }))
    await waitFor(() => expect(screen.getByText('周期（按间隔重复）')).toBeInTheDocument())
    fireEvent.click(screen.getByText('周期（按间隔重复）'))
    fireEvent.change(screen.getByLabelText('周期间隔'), { target: { value: '5m' } })
    fireEvent.submit((screen.getByLabelText('触发消息') as HTMLElement).closest('form')!)
    await waitFor(() => expect(apiPost.mock.calls.length).toBe(2))
    const [url, body2] = apiPost.mock.calls[1]
    expect(url).toBe('/ext/trigger_setup_tool/triggers')
    expect(body2).toMatchObject({
      trigger_type: 'interval',
      message: '检查任务状态',
      interval: '5m',
      pipeline_id: 'pipe-x',
    })
  })

  it('条件必填提醒：类型=延迟缺延迟秒数 → 提交被拦且字段级提示可见', async () => {
    apiPost.mockResolvedValue({ data: { ok: true } })
    apiGet.mockResolvedValue({ data: { columns: [], rows: [] } })
    await openCreateOverlay()

    fireEvent.change(screen.getByLabelText('触发消息'), { target: { value: '检查任务状态' } })
    fireEvent.submit((screen.getByLabelText('触发消息') as HTMLElement).closest('form')!)
    expect(await screen.findByText('延迟秒数不能为空')).toBeInTheDocument()
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('无激活管道 → 创建子页提供「新建会话」入口，模态框保存走 createSession 流', async () => {
    const createSessionMock = vi.fn().mockResolvedValue({ id: 's1', title: '触发目标会话' })
    useSessionListStore.setState({ createSession: createSessionMock })
    apiGet.mockResolvedValue({ data: { columns: [], rows: [] } })
    await openCreateOverlay()

    fireEvent.click(screen.getByRole('button', { name: '新建会话' }))
    // 桩化模态框暴露保存按钮 → 驱动 onSave 回调（title/agent/插件表单产物）
    fireEvent.click(screen.getByTestId('mock-session-modal-save'))
    await waitFor(() =>
      expect(createSessionMock).toHaveBeenCalledWith('触发目标会话', {
        agentId: undefined,
        fieldMetadata: {},
      }),
    )
  })

  it('已有激活管道 → 创建子页不再显示「新建会话」入口', async () => {
    usePipelineMessageStore.setState({ activePipelineId: 'p-active' })
    apiGet.mockResolvedValue({ data: { columns: [], rows: [] } })
    await openCreateOverlay()
    expect(screen.queryByRole('button', { name: '新建会话' })).not.toBeInTheDocument()
  })

  it('管道下拉选项拉 /ext/trigger_setup_tool/pipelines（options 信封）', async () => {
    apiGet.mockResolvedValue({ data: { columns: [], rows: [] } })
    await openCreateOverlay()
    await waitFor(() =>
      expect(apiGet).toHaveBeenCalledWith('/ext/trigger_setup_tool/pipelines'),
    )
  })
})
