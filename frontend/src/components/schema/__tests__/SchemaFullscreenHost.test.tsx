/** @feature FP-0.2.四 前端Schema | @ci: frontend-test */
/* @ac: AC-14 审批操作面选项与默认输入；@ac: AC-15 浮窗默认展开与进入对话 */
/**
 * SchemaFullscreenHost.test.tsx
 *
 * 验证「声明 → 实现」链路在全屏空间的落点：
 * 1. trigger 求值（on_event:xxx → 事件名）与声明收集（space 过滤）
 * 2. 事件到达 → 打开 FullscreenOverlay → 声明 widget 渲染（payload 并入 props）
 * 3. 提交走既有真实通道（choice / review → sendInteractionResponse；内核 ws 白名单不收 type:'approval'）
 * 4. 去重 / 关闭 / 队列导航
 */

import { QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import React from 'react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { SchemaFullscreenHost } from '@/components/schema/SchemaFullscreenHost'
import {
  collectFullscreenEventDeclarations,
  parseEventTrigger,
  toSchemaEventItem,
} from '@/components/schema/useApprovalQueue'
import { INTERACTION_PENDING_POLL_INTERVAL_MS } from '@/hooks/useInteractionHandler'
import { queryClient } from '@/services/query/queryClient'
import { queryKeys } from '@/services/query/queryKeys'
import { initializeWidgets } from '@/services/schema/registerWidgets'
import { useNotificationStore } from '@/stores/notificationStore'
import { useUIStore } from '@/stores/uiStore'
import type { WidgetDeclaration } from '@/services/schema/ContributionRegistry'

// 副作用：把真实 widget 组件注册进 WidgetRegistry 单例（review_document 等），
// 让「声明 → 实现」链路在测试里真实解析。

// globalWS：捕获订阅 handler，测试内手动触发；send 方法记调用
const handlers = new Map<string, (raw: Record<string, unknown>) => void>()
const sendInteractionResponseMock = vi.fn()
const sendApprovalMock = vi.fn()

vi.mock('@/services/websocket/GlobalWebSocket', () => ({
  globalWS: {
    subscribe: vi.fn((event: string, handler: (raw: Record<string, unknown>) => void) => {
      handlers.set(event, handler)
    }),
    unsubscribe: vi.fn((event: string) => {
      handlers.delete(event)
    }),
    sendInteractionResponse: (...args: unknown[]) => sendInteractionResponseMock(...args),
    sendApproval: (...args: unknown[]) => sendApprovalMock(...args),
  },
}))

// sessionStore：避免真实 store 依赖（zustand store = hook + getState 静态方法）
const sessionState = { activeSessionId: 'session-1' }
vi.mock('@/stores/sessionStore', () => ({
  useSessionStore: Object.assign(() => sessionState, { getState: () => sessionState }),
}))

// apiClient：inbox 对账拉取 mock（默认空 inbox；用例内 mockResolvedValueOnce 注入存量）
const { apiClientGet } = vi.hoisted(() => ({
  apiClientGet: vi.fn(() => Promise.resolve({ data: { pipelines: [] } })),
}))
vi.mock('@/services/api/client', () => ({
  default: { get: apiClientGet },
  apiClient: { get: apiClientGet },
}))

// 全局管道导航：进入对话按钮的承接面（不发交互应答，只导航）
const { navigateToPipelineMock, prepareConversationNavigationMock } = vi.hoisted(() => ({
  navigateToPipelineMock: vi.fn(() => Promise.resolve(true)),
  prepareConversationNavigationMock: vi.fn(),
}))
vi.mock('@/services/pipelineNavigator', () => ({
  navigateToPipeline: navigateToPipelineMock,
  prepareConversationNavigation: prepareConversationNavigationMock,
}))

/** 与 approval/plugin.json ui_schema 对齐的声明 */
const approvalDecl: WidgetDeclaration = {
  id: 'approval_panel',
  type: 'review_document',
  space: 'fullscreen',
  trigger: 'on_event:approval.created',
  props: { diff_view: true, annotation: true },
}

function fireApprovalCreated(payload: Record<string, unknown>) {
  const handler = handlers.get('approval.created')
  if (!handler) throw new Error('approval.created handler 未注册')
  act(() => handler(payload))
}

/** 包 QueryClientProvider + Router：宿主挂 usePipelineStatesQuery（P4）需
 *  query client 上下文、进入对话需 useNavigate。用应用单例 client——与
 *  readPipelineStates() 同一张缓存（生产同源，hook 写入的正是 resolver 读的）；
 *  用例间 queryClient.clear() 防缓存串扰。 */
function renderHost(ui: React.ReactElement, initialEntries: string[] = ['/']) {
  return render(
    <MemoryRouter initialEntries={initialEntries}>
      <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>
    </MemoryRouter>,
  )
}

describe('trigger 求值与声明收集', () => {
  it('parseEventTrigger: on_event:xxx 提取事件名，其余返回 null', () => {
    expect(parseEventTrigger('on_event:approval.created')).toBe('approval.created')
    expect(parseEventTrigger('on_route_signal:wait')).toBeNull()
    expect(parseEventTrigger(undefined)).toBeNull()
  })

  it('collectFullscreenEventDeclarations: 只收 fullscreen + on_event 声明', () => {
    const decls: WidgetDeclaration[] = [
      approvalDecl,
      {
        id: 'workspace_panel',
        type: 'table',
        space: 'workspace',
        trigger: 'on_event:approval.created',
      },
      { id: 'no_trigger', type: 'table', space: 'fullscreen' },
    ]
    const collected = collectFullscreenEventDeclarations(decls)
    expect(collected).toHaveLength(1)
    expect(collected[0].eventName).toBe('approval.created')
    expect(collected[0].declaration.id).toBe('approval_panel')
  })

  it('toSchemaEventItem: 兼容扁平与 data 嵌套封装，缺 request_id 返回 null', () => {
    const flat = toSchemaEventItem('approval_panel', 'approval.created', {
      request_id: 'req-1',
      title: '请选择',
      options: ['批准', '拒绝'],
      mode: 'choice',
    })
    expect(flat?.requestId).toBe('req-1')
    expect(flat?.mode).toBe('choice')
    // 旧 options 字符串数组按 id=索引回退（提交契约：结构化 {id,label}）
    expect(flat?.options).toEqual([
      { id: '0', label: '批准' },
      { id: '1', label: '拒绝' },
    ])

    const structured = toSchemaEventItem('approval_panel', 'approval.created', {
      request_id: 'req-s',
      mode: 'choice',
      choice_options: [
        { id: 'yes', label: '同意', semantics: 'approve_once' },
        { id: 'no', label: '不同意', semantics: 'deny' },
      ],
    })
    expect(structured?.options).toEqual([
      { id: 'yes', label: '同意', semantics: 'approve_once' },
      { id: 'no', label: '不同意', semantics: 'deny' },
    ])

    const nested = toSchemaEventItem('approval_panel', 'approval.created', {
      data: { approval_id: 'req-2', mode: 'review' },
    })
    expect(nested?.requestId).toBe('req-2')
    expect(nested?.mode).toBe('review')

    expect(toSchemaEventItem('approval_panel', 'approval.created', { title: '无 id' })).toBeNull()
  })
})

describe('SchemaFullscreenHost 组件', () => {
  beforeAll(() => {
    initializeWidgets()
  })

  beforeEach(() => {
    handlers.clear()
    sendInteractionResponseMock.mockClear()
    sendApprovalMock.mockClear()
    navigateToPipelineMock.mockClear()
    prepareConversationNavigationMock.mockClear()
    useUIStore.getState().setApprovalListOpen(false)
  })

  it('事件到达 → 打开全屏浮层并渲染声明 widget（payload 并入 props）', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)

    fireApprovalCreated({
      request_id: 'req-1',
      title: '请审阅版本差异',
      options: ['批准', '拒绝'],
      mode: 'choice',
      artifacts: [
        { id: 'art-1', title: '小说第一章', content: '新版本内容', baselineContent: '旧版本内容' },
      ],
      annotations: [],
    })

    // 全屏浮层出现（顶栏标题 + 列表条目行同名，断言至少一处）
    expect((await screen.findAllByText('请审阅版本差异')).length).toBeGreaterThan(0)
    expect(screen.getByTestId('fullscreen-toolbar')).toBeTruthy()

    // 声明 widget 被渲染（DeclaredWidgetLayer 的 ResolvedItem testid）
    expect(screen.getByTestId('declared-widget-approval_panel')).toBeTruthy()
    // payload 并入 props 后，widget 读到真实制品
    expect(screen.getByText('小说第一章')).toBeTruthy()
  })

  it('choice 模式：点击选项 → sendInteractionResponse（真实 human 通道），提交后浮层关闭', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)

    fireApprovalCreated({
      request_id: 'req-1',
      title: '请选择',
      options: ['批准', '拒绝'],
      mode: 'choice',
      run_id: 'run-42',
    })

    const approveBtn = await screen.findByRole('button', { name: '批准' })
    act(() => approveBtn.click())

    // 提交契约（ADR 2026-10-01）：只提交选项 id（旧字符串 options 按 id=索引回退）；
    // 路由键只取条目自身坐标（可见性修复：与卡片通道 respondChoice 同契约）
    expect(sendInteractionResponseMock).toHaveBeenCalledWith(
      'run-42',
      'req-1',
      expect.objectContaining({ response_type: 'answered', selected_option: '0' }),
    )
    // 提交后条目移除 → 浮层关闭
    expect(screen.queryByTestId('fullscreen-toolbar')).toBeNull()
  })

  it('choice 模式（结构化 choice_options）：提交声明 id 而非 label', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)

    fireApprovalCreated({
      request_id: 'req-3',
      title: '请选择',
      mode: 'choice',
      run_id: 'run-8',
      choice_options: [
        { id: 'yes', label: '同意', semantics: 'approve_once' },
        { id: 'no', label: '不同意', semantics: 'deny' },
      ],
    })

    const yesBtn = await screen.findByRole('button', { name: '同意' })
    act(() => yesBtn.click())

    expect(sendInteractionResponseMock).toHaveBeenCalledWith(
      'run-8',
      'req-3',
      expect.objectContaining({ response_type: 'answered', selected_option: 'yes' }),
    )
  })

  it('review 模式：按声明 label 渲染选项，点击提交声明 id（内核不收 type:approval）', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)

    fireApprovalCreated({
      request_id: 'req-2',
      title: '文档审阅',
      mode: 'review',
      run_id: 'run-7',
      choice_options: [
        { id: 'approve-opt', label: '同意发布', semantics: 'approve_once' },
        { id: 'reject-opt', label: '驳回', semantics: 'deny' },
      ],
    })

    // 不硬编码批准/拒绝：文案取声明 label；默认「输入」与「进入对话」并存
    expect(await screen.findByRole('button', { name: '同意发布' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '输入' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '进入对话' })).toBeTruthy()

    const rejectBtn = await screen.findByRole('button', { name: '驳回' })
    act(() => rejectBtn.click())

    expect(sendInteractionResponseMock).toHaveBeenCalledWith(
      'run-7',
      'req-2',
      expect.objectContaining({ response_type: 'answered', selected_option: 'reject-opt' }),
    )
    // 修复回归断言：不再使用内核会静默忽略的 sendApproval
    expect(sendApprovalMock).not.toHaveBeenCalled()
    expect(screen.queryByTestId('fullscreen-toolbar')).toBeNull()
  })

  it('review 模式：声明选项即契约，无 approve/deny 语义也可提交（不自造固定词形）', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)

    fireApprovalCreated({
      request_id: 'req-4',
      title: '文档审阅',
      mode: 'review',
      run_id: 'run-9',
      choice_options: [{ id: 'x', label: '仅展示' }],
    })

    const onlyOption = await screen.findByRole('button', { name: '仅展示' })
    expect(onlyOption).toBeEnabled()
    act(() => onlyOption.click())
    expect(sendInteractionResponseMock).toHaveBeenCalledWith(
      'run-9',
      'req-4',
      expect.objectContaining({ response_type: 'answered', selected_option: 'x' }),
    )
  })

  it('默认输入选项与声明文案：输入恒在场，空文本不可提交', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)

    fireApprovalCreated({
      request_id: 'req-input',
      title: '选择处理方式',
      mode: 'choice',
      run_id: 'run-input',
      choice_options: [
        { id: 'once', label: '仅本次', semantics: 'approve_once' },
        { id: 'deny', label: '拒绝', semantics: 'deny' },
      ],
    })

    expect(await screen.findByRole('button', { name: '仅本次' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '拒绝' })).toBeTruthy()
    const inputBtn = screen.getByRole('button', { name: '输入' })
    expect(inputBtn).toBeTruthy()
    expect(screen.getByRole('button', { name: '进入对话' })).toBeTruthy()

    act(() => inputBtn.click())
    const textarea = await screen.findByLabelText('输入内容')
    expect(textarea).toBeTruthy()
    expect(screen.getByRole('button', { name: '提交输入' })).toBeDisabled()

    // 取消输入：收起文本框并丢弃草稿，不提交任何应答
    fireEvent.change(textarea, { target: { value: '草稿' } })
    act(() => screen.getByRole('button', { name: '取消' }).click())
    expect(screen.queryByLabelText('输入内容')).toBeNull()
    expect(sendInteractionResponseMock).not.toHaveBeenCalled()
  })

  it('输入选项提交文本回复：answered + feedback，不带 selected_option', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)

    fireApprovalCreated({
      request_id: 'req-reply',
      title: '需要说明',
      mode: 'choice',
      run_id: 'run-reply',
      choice_options: [{ id: 'ok', label: '批准', semantics: 'approve_once' }],
    })

    act(() => screen.getByRole('button', { name: '输入' }).click())
    const textarea = await screen.findByLabelText('输入内容')
    fireEvent.change(textarea, { target: { value: '先不要执行，改为只读检查' } })
    act(() => screen.getByRole('button', { name: '提交输入' }).click())

    expect(sendInteractionResponseMock).toHaveBeenCalledTimes(1)
    const [, , payload] = sendInteractionResponseMock.mock.calls[0]
    expect(payload).toMatchObject({
      response_type: 'answered',
      feedback: '先不要执行，改为只读检查',
    })
    expect(payload).not.toHaveProperty('selected_option')
  })

  it('新审批自动展开并选中：缩小态收到新票后浮窗恢复并切到新票', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)

    fireApprovalCreated({
      request_id: 'req-old',
      title: '旧审批',
      mode: 'choice',
      run_id: 'run-old',
      choice_options: [{ id: 'old', label: '旧选项' }],
    })
    expect(await screen.findByRole('button', { name: '旧选项' })).toBeTruthy()

    act(() => screen.getByRole('button', { name: '缩小' }).click())
    expect(screen.queryByTestId('fullscreen-toolbar')).toBeNull()

    fireApprovalCreated({
      request_id: 'req-new',
      title: '新审批',
      mode: 'choice',
      run_id: 'run-new',
      choice_options: [{ id: 'new', label: '新选项' }],
    })

    expect(await screen.findByRole('button', { name: '新选项' })).toBeTruthy()
    expect(screen.getByTestId('fullscreen-toolbar')).toBeTruthy()
  })

  it('进入对话不提交审批应答：只导航到对应管道，浮窗收起且无返回审批', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)

    fireApprovalCreated({
      request_id: 'req-chat',
      title: '进入会话测试',
      mode: 'choice',
      run_id: 'run-chat',
      pipeline_id: 'pipe-chat',
      agent_level: 'L3',
      choice_options: [{ id: 'ok', label: '批准', semantics: 'approve_once' }],
    })

    const enterBtn = await screen.findByRole('button', { name: '进入对话' })
    act(() => enterBtn.click())

    await waitFor(() =>
      expect(navigateToPipelineMock).toHaveBeenCalledWith('pipe-chat', {
        agentName: '进入会话测试',
        agentLevel: 3,
      }),
    )
    expect(sendInteractionResponseMock).not.toHaveBeenCalled()
    expect(screen.queryByTestId('fullscreen-toolbar')).toBeNull()
    expect(screen.queryByText('返回审批')).toBeNull()
  })

  it('进入对话无管道坐标：只回聊天主页，不导航不提交', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />, ['/other'])

    fireApprovalCreated({
      request_id: 'req-chat-none',
      title: '无管道票据',
      mode: 'choice',
      run_id: 'run-chat-none',
      choice_options: [{ id: 'ok', label: '批准', semantics: 'approve_once' }],
    })

    act(() => screen.getByRole('button', { name: '进入对话' }).click())
    await waitFor(() => expect(screen.queryByTestId('fullscreen-toolbar')).toBeNull())
    expect(navigateToPipelineMock).not.toHaveBeenCalled()
    expect(sendInteractionResponseMock).not.toHaveBeenCalled()
  })

  it('新阻塞权限审批恒展开并选中（即使浮窗已展开且在看别的票）', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)

    fireApprovalCreated({
      request_id: 'req-normal',
      title: '普通审批',
      mode: 'choice',
      run_id: 'run-normal',
      choice_options: [{ id: 'normal', label: '普通选项' }],
    })
    expect(await screen.findByRole('button', { name: '普通选项' })).toBeTruthy()

    fireApprovalCreated({
      request_id: 'req-perm',
      title: '权限审批',
      mode: 'choice',
      run_id: 'run-perm',
      category: 'permission',
      blocking: true,
      choice_options: [{ id: 'once', label: '权限选项' }],
    })

    expect(await screen.findByRole('button', { name: '权限选项' })).toBeTruthy()
    expect(screen.getByTestId('fullscreen-toolbar')).toBeTruthy()
  })


  it('缩小后条目保留：审批列表入口可再展开同一条票据', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)

    fireApprovalCreated({
      request_id: 'req-keep',
      title: '保留测试',
      mode: 'choice',
      run_id: 'run-keep',
      choice_options: [{ id: 'ok', label: '保留选项' }],
    })
    expect(await screen.findByTestId('approval-item-req-keep')).toBeTruthy()

    act(() => screen.getByRole('button', { name: '缩小' }).click())
    expect(screen.queryByTestId('fullscreen-toolbar')).toBeNull()

    act(() => useUIStore.getState().setApprovalListOpen(true))
    expect(await screen.findByTestId('fullscreen-toolbar')).toBeTruthy()
    expect(screen.getByTestId('approval-item-req-keep')).toBeTruthy()
  })


  it('同一 requestId 去重：重复事件只入队一次', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)

    fireApprovalCreated({ request_id: 'req-1', title: '第一次', options: ['a'], mode: 'choice' })
    fireApprovalCreated({ request_id: 'req-1', title: '重复', options: ['a'], mode: 'choice' })

    // 队列仅 1 条：列表渲染单条条目行（首入队版本胜出），旧翻页计数已退役
    expect(await screen.findByTestId('approval-item-req-1')).toBeTruthy()
    expect(screen.queryByText('重复')).toBeNull()
    expect(screen.queryByText('1 / 1')).toBeNull()
  })

  it('无 fullscreen + on_event 声明时，不订阅事件、不弹浮层', () => {
    renderHost(
      <SchemaFullscreenHost
        declarations={[
          { id: 'p', type: 'table', space: 'workspace', trigger: 'on_event:approval.created' },
        ]}
      />,
    )
    // 该声明 space=workspace，不满足 fullscreen 收集条件 → 不订阅 approval.created
    expect(handlers.has('approval.created')).toBe(false)
    expect(screen.queryByTestId('fullscreen-toolbar')).toBeNull()
  })
})

describe('inbox 存量对账（两源合并，§5.7）', () => {
  beforeEach(() => {
    apiClientGet.mockResolvedValue({ data: { pipelines: [] } })
  })

  it('inbox ticket 与 WS 实时条目按 requestId 去重合并，仅存量条目补入', async () => {
    apiClientGet.mockResolvedValueOnce({
      data: {
        pipelines: [
          {
            pipeline_id: 'p-9',
            tickets: [
              {
                ticket_id: 'req-1',
                title: '存量重复',
                status: 'pending',
                options: [{ id: '0', label: 'a' }],
              },
              {
                ticket_id: 't-inbox',
                title: '仅存量',
                status: 'pending',
                options: [{ id: '0', label: 'b' }],
              },
            ],
          },
        ],
      },
    })
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)
    fireApprovalCreated({ request_id: 'req-1', title: '第一次', options: ['a'], mode: 'choice' })
    expect(await screen.findByTestId('approval-item-t-inbox')).toBeTruthy()
    expect(screen.getByTestId('approval-item-req-1')).toBeTruthy()
    expect(screen.queryByText('存量重复')).toBeNull()
  })

  it('inbox 拉取失败降级：WS 实时通道不受影响', async () => {
    apiClientGet.mockRejectedValueOnce(new Error('network down'))
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)
    fireApprovalCreated({
      request_id: 'req-deg',
      title: '降级可用',
      options: ['a'],
      mode: 'choice',
    })
    expect(await screen.findByTestId('approval-item-req-deg')).toBeTruthy()
  })
})

describe('审查修复回归（MF-1 前端半：两源字段补齐；P4：组头标题热更新）', () => {
  beforeEach(() => {
    handlers.clear()
    apiClientGet.mockReset()
    apiClientGet.mockResolvedValue({ data: { pipelines: [] } })
    queryClient.clear()
  })

  it('MF-1：WS 先入队（payload 无 category）→ inbox 对账补齐 → 徽标「决策」而非「交互」', async () => {
    apiClientGet.mockImplementation((url: unknown) => {
      if (String(url).includes('/pipelines/state')) {
        return Promise.resolve({ data: { items: [] } })
      }
      return Promise.resolve({
        data: {
          pipelines: [
            {
              pipeline_id: 'p-9',
              tickets: [
                {
                  ticket_id: 'req-mix',
                  title: 'WS先到',
                  status: 'pending',
                  category: 'decision',
                  options: [{ id: '0', label: 'a' }],
                },
              ],
            },
          ],
        },
      })
    })
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)
    fireApprovalCreated({ request_id: 'req-mix', title: 'WS先到', options: ['a'], mode: 'choice' })
    expect(await screen.findByTestId('approval-item-req-mix')).toBeTruthy()
    // 旧实现：WS 版伪造 category='generic' 锁死徽标 →「交互」；修复后留 undefined
    // 由 inbox 字段级补齐 →「决策」（汇总条决策栏同步恢复计数）
    expect(await screen.findByText('决策')).toBeTruthy()
    expect(screen.queryByText('交互')).toBeNull()
  })

  it('P4：pipelineStates 缓存晚于分组到达 → L2 组头重算为管道标题（不再冻结在 agent 名）', async () => {
    apiClientGet.mockImplementation((url: unknown) => {
      if (String(url).includes('/pipelines/state')) {
        return Promise.resolve({
          data: { items: [{ pipeline_id: 'pipe-x1ab2c', state: { title: '缓存标题任务' } }] },
        })
      }
      return Promise.resolve({ data: { pipelines: [] } })
    })
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)
    fireApprovalCreated({
      request_id: 'req-p4',
      title: 'P4 用例',
      options: ['a'],
      mode: 'choice',
      pipeline_id: 'pipe-x1ab2c',
      agent_name: '某代理',
    })
    // 旧实现：resolver identity 恒定 → groups memo 冻结 → 组头恒「某代理」→ 本断言超时红
    expect(await screen.findByText('缓存标题任务')).toBeTruthy()
  })
})

describe('MF-3 前端：approval_inbox_changed 触发重拉对账', () => {
  beforeEach(() => {
    handlers.clear()
    apiClientGet.mockReset()
    queryClient.clear()
  })

  it('收到 approval_inbox_changed → 重新拉取 inbox → 新建条目入列（挂载后新建可见）', async () => {
    let inboxPayload: unknown = { data: { pipelines: [] } }
    apiClientGet.mockImplementation((url: unknown) => {
      if (String(url).includes('/pipelines/state')) return Promise.resolve({ data: { items: [] } })
      return Promise.resolve(inboxPayload)
    })
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)
    // 首拉（挂载对账）发生
    await act(async () => {
      await Promise.resolve()
    })
    const inboxCalls = () =>
      apiClientGet.mock.calls.filter(([u]) => !String(u).includes('/pipelines/state')).length
    expect(inboxCalls()).toBeGreaterThanOrEqual(1)
    // 变更事件到达：下一次拉取返回新建 ticket（面板打开期间新建的审批）
    inboxPayload = {
      data: {
        pipelines: [
          {
            pipeline_id: 'p-9',
            tickets: [
              {
                ticket_id: 't-new',
                title: '挂载后新建',
                status: 'pending',
                options: [{ id: '0', label: 'a' }],
              },
            ],
          },
        ],
      },
    }
    const h = handlers.get('approval_inbox_changed')
    expect(h, 'MF-3：前端必须订阅 approval_inbox_changed').toBeTruthy()
    act(() => h!({ ticket_id: 't-new', status: 'pending', inbox_rev: 2, pipeline_id: 'p-9' }))
    expect(await screen.findByTestId('approval-item-t-new')).toBeTruthy()
    expect(inboxCalls()).toBeGreaterThanOrEqual(2)
  })

  it('M2a修复（NF-1）：已决广播 → 条目定点移除（不整表重拉、不灰化留位）', async () => {
    const inboxPayload: unknown = { data: { pipelines: [] } }
    apiClientGet.mockImplementation((url: unknown) => {
      if (String(url).includes('/pipelines/state')) return Promise.resolve({ data: { items: [] } })
      return Promise.resolve(inboxPayload)
    })
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)
    await act(async () => {
      await Promise.resolve()
    })
    // WS 决策审批先入队（挂载后经 approval.created 到达的待决条目）
    fireApprovalCreated({
      request_id: 't-gone',
      title: '远端已决的决策审批',
      options: ['批准', '拒绝'],
      mode: 'choice',
      category: 'decision',
      blocking: false,
    })
    expect(await screen.findByTestId('approval-item-t-gone')).toBeTruthy()
    const inboxCallsBefore = () =>
      apiClientGet.mock.calls.filter(([u]) => !String(u).includes('/pipelines/state')).length
    const callsAfterCreate = inboxCallsBefore()
    // 后端裁决回写广播（payload 携带 ticket_id + 新状态）：应定点移除而非重拉
    const h = handlers.get('approval_inbox_changed')
    expect(h).toBeTruthy()
    act(() => h!({ ticket_id: 't-gone', status: 'approved', inbox_rev: 3, pipeline_id: 'p-9' }))
    // 症状1/2/3 判别：条目消失（不灰化留位）、不复活、不计数——队列清空后
    // 浮层随宿主关闭（既有语义：提交后条目移除 → 浮层关闭），summary 一并卸载
    expect(screen.queryByTestId('approval-item-t-gone')).toBeNull()
    expect(screen.queryByTestId('fullscreen-toolbar')).toBeNull()
    // 定点移除不整表重拉（设计 §5.8.4）：inbox 拉取次数不增
    expect(inboxCallsBefore()).toBe(callsAfterCreate)
  })
})

describe('inbox 兜底轮询（列表可见性修复：approval_inbox_changed 后端无广播方）', () => {
  beforeEach(() => {
    handlers.clear()
    apiClientGet.mockReset()
    queryClient.clear()
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('挂载后无事件到达，INTERACTION_PENDING_POLL_INTERVAL_MS 间隔仍重拉 inbox → 挂载后新建 permission ticket 入列可点', async () => {
    let inboxPayload: unknown = { data: { pipelines: [] } }
    apiClientGet.mockImplementation((url: unknown) => {
      if (String(url).includes('/pipelines/state')) return Promise.resolve({ data: { items: [] } })
      return Promise.resolve(inboxPayload)
    })
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)
    // 首拉（挂载对账）发生
    await act(async () => {
      await Promise.resolve()
    })
    const inboxCalls = () =>
      apiClientGet.mock.calls.filter(([u]) => !String(u).includes('/pipelines/state')).length
    const callsAfterFirst = inboxCalls()
    expect(callsAfterFirst).toBeGreaterThanOrEqual(1)

    // 面板挂载后后端新建 permission ticket（非阻塞化后不经 approval.created 事件——
    // 旧实现只依赖 approval_inbox_changed 重拉，而后端无该事件广播方 → 永不可见）
    inboxPayload = {
      data: {
        pipelines: [
          {
            pipeline_id: 'p-1',
            tickets: [
              {
                ticket_id: 't-perm',
                title: '允许写入配置文件',
                status: 'pending',
                category: 'permission',
                blocking: true,
                options: [{ id: 'approve', label: '允许' }],
              },
            ],
          },
        ],
      },
    }
    await act(async () => {
      await vi.advanceTimersByTimeAsync(INTERACTION_PENDING_POLL_INTERVAL_MS)
    })

    // 轮询确实发生了第二次拉取（旧实现：无定时器 → 拉取数不变 → 本行红）
    expect(inboxCalls()).toBeGreaterThan(callsAfterFirst)
    // ticket 入列渲染（旧实现：getByTestId 找不到 → 红）。fake timers 下不能用
    // findBy*（waitFor 依赖真实定时器会挂死），推进+act 已 flush → 同步断言
    expect(screen.getByTestId('approval-item-t-perm')).toBeTruthy()
    // 徽标「权限」：inbox 归一化带 category（徽标数据面随对账进来）
    expect(screen.getByText('权限')).toBeTruthy()
  })
})

describe('跨会话提交路由（可批正确性：条目自身坐标优先于 activeSessionId）', () => {
  beforeEach(() => {
    handlers.clear()
    apiClientGet.mockReset()
    apiClientGet.mockResolvedValue({ data: { pipelines: [] } })
    sendInteractionResponseMock.mockClear()
  })

  it('payload 无坐标（防御形态）→ 回退 activeSessionId 兜底（既有行为保留）', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)
    fireApprovalCreated({
      request_id: 'req-cross',
      title: '跨会话条目',
      options: ['批准', '拒绝'],
      mode: 'choice',
    })
    const approveBtn = await screen.findByRole('button', { name: '批准' })
    act(() => approveBtn.click())
    // 兜底链末位仍是 activeSessionId（ticket 实际恒带 thread_id，此形态为防御）
    expect(sendInteractionResponseMock).toHaveBeenCalledWith(
      'session-1',
      'req-cross',
      expect.objectContaining({ response_type: 'answered', selected_option: '0' }),
    )
  })

  it('payload 带 thread_id → 条目自身坐标优先（即使与 activeSessionId 不同）', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)
    fireApprovalCreated({
      request_id: 'req-thread',
      title: '带线程坐标',
      options: ['批准', '拒绝'],
      mode: 'choice',
      thread_id: 'thread-xyz',
    })
    const approveBtn = await screen.findByRole('button', { name: '批准' })
    act(() => approveBtn.click())
    expect(sendInteractionResponseMock).toHaveBeenCalledWith(
      'thread-xyz',
      'req-thread',
      expect.objectContaining({ selected_option: '0' }),
    )
  })
})

describe('审批分组列表入口（可见性修复：主动入口 + z 序互斥）', () => {
  beforeEach(() => {
    handlers.clear()
    apiClientGet.mockReset()
    apiClientGet.mockResolvedValue({ data: { pipelines: [] } })
    useUIStore.setState({ approvalListOpen: false })
  })

  it('approvalListOpen=true 且队列空 → 浮窗渲染空态分组列表，缩小按钮关闭入口态', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)
    await act(async () => {
      await Promise.resolve()
    })
    // 初始：队列空且入口未开 → 不渲染（既有语义保留）
    expect(screen.queryByTestId('fullscreen-toolbar')).toBeNull()

    act(() => useUIStore.getState().setApprovalListOpen(true))
    // 空态也渲染全屏浮层（旧实现 `if (!current) return null` 短路 → 本行红）
    expect(screen.getByTestId('fullscreen-toolbar')).toBeTruthy()
    // 分组列表骨架在位（汇总条空态文案），无条目行
    expect(screen.getByTestId('approval-summary')).toBeTruthy()
    expect(screen.getByText('暂无待决策')).toBeTruthy()
    expect(screen.queryByTestId('approval-item-*')).toBeNull()

    // 缩小 → 仅关闭浮窗入口态（无 current 可移除），浮层消失
    fireEvent.click(screen.getByRole('button', { name: '缩小' }))
    expect(useUIStore.getState().approvalListOpen).toBe(false)
    expect(screen.queryByTestId('fullscreen-toolbar')).toBeNull()
  })

  it('入口态下 WS 条目到达 → 照常渲染完整面板（入口不干扰既有链路）', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)
    await act(async () => {
      await Promise.resolve()
    })
    act(() => useUIStore.getState().setApprovalListOpen(true))
    fireApprovalCreated({
      request_id: 'req-entry',
      title: '入口态到达',
      options: ['批准', '拒绝'],
      mode: 'choice',
    })
    expect(await screen.findByTestId('approval-item-req-entry')).toBeTruthy()
    // 操作栏在位（有 current → 可批）
    expect(screen.getByRole('button', { name: '批准' })).toBeTruthy()
  })

  it('缩小浮窗保留待决策条目：再展开仍在（缩小 ≠ 丢弃审批）', async () => {
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)
    await act(async () => {
      await Promise.resolve()
    })
    act(() => useUIStore.getState().setApprovalListOpen(true))
    fireApprovalCreated({
      request_id: 'req-min',
      title: '缩小保留',
      options: ['批准', '拒绝'],
      mode: 'choice',
    })
    expect(await screen.findByTestId('approval-item-req-min')).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: '缩小' }))
    expect(useUIStore.getState().approvalListOpen).toBe(false)
    expect(screen.queryByTestId('fullscreen-toolbar')).toBeNull()

    act(() => useUIStore.getState().setApprovalListOpen(true))
    expect(await screen.findByTestId('approval-item-req-min')).toBeTruthy()
  })
})

describe('审批面板回复收尾闸（目标任务已收尾：提交不出站、条目保留、引导走上级）', () => {
  beforeEach(() => {
    handlers.clear()
    sendInteractionResponseMock.mockClear()
    apiClientGet.mockReset()
    apiClientGet.mockResolvedValue({ data: { pipelines: [] } })
    queryClient.clear()
    useNotificationStore.setState(useNotificationStore.getInitialState(), true)
    // 前一组用例会把审批列表入口态留成打开（空态浮层仍在）——归零，提交后浮层去留只由队列决定
    useUIStore.setState({ approvalListOpen: false })
  })
  afterEach(() => queryClient.clear())

  /** runs 快照经应用单例 queryClient 播种（出站闸 readPipelineRuns() 读同一张缓存） */
  function seedRunStatus(pipelineId: string, status: 'completed' | 'failed' | 'running') {
    queryClient.setQueryData(queryKeys.pipelineRuns, {
      [pipelineId]: {
        run_id: `run-${pipelineId}`,
        pipeline_id: pipelineId,
        status,
        started_at: '2026-12-09T03:24:32Z',
      },
    })
  }

  it.each([
    { status: 'completed', hint: '任务已完成' },
    { status: 'failed', hint: '任务已失败' },
  ] as const)('目标 $status：点「批准」不发 interaction_response，条目仍在列，弹引导通知', async ({ status, hint }) => {
    seedRunStatus('p-done', status)
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)
    fireApprovalCreated({
      request_id: 'req-fin',
      title: '请选择',
      options: ['批准', '拒绝'],
      mode: 'choice',
      run_id: 'run-42',
      pipeline_id: 'p-done',
    })

    const approveBtn = await screen.findByRole('button', { name: '批准' })
    act(() => approveBtn.click())

    expect(sendInteractionResponseMock).not.toHaveBeenCalled()
    // 条目未被移除 → 浮层仍在、仍可重试/关闭（fail-closed：交互保持可见）
    expect(screen.getByTestId('fullscreen-toolbar')).toBeTruthy()
    expect(screen.getByTestId('approval-item-req-fin')).toBeTruthy()
    const notif = useNotificationStore
      .getState()
      .notifications.find((n) => n.title === '审批回复未发送')
    expect(notif?.message).toContain(hint)
    expect(notif?.message).toContain('会话主标签')
  })

  it('目标 run 在跑 → 照常提交并移除条目', async () => {
    seedRunStatus('p-done', 'running')
    renderHost(<SchemaFullscreenHost declarations={[approvalDecl]} />)
    fireApprovalCreated({
      request_id: 'req-live',
      title: '请选择',
      options: ['批准', '拒绝'],
      mode: 'choice',
      run_id: 'run-42',
      pipeline_id: 'p-done',
    })

    const approveBtn = await screen.findByRole('button', { name: '批准' })
    act(() => approveBtn.click())

    expect(sendInteractionResponseMock).toHaveBeenCalledWith(
      'run-42',
      'req-live',
      expect.objectContaining({ response_type: 'answered', selected_option: '0' }),
    )
    expect(screen.queryByTestId('fullscreen-toolbar')).toBeNull()
  })
})
