/** @feature FP-T12 前端适配 | @ci: frontend-test */
/**
 * useRealtimeEvents 分支补测：把 hook 订阅的每条事件 handler 的正/负/缺省分支走全——
 * 重连补漏（防抖、无会话、无主管道、backfill 失败通知）、task_status_update
 * （缓存命中/未命中、phase/error 增量）、task_deleted、pending_inputs_changed
 * （returned 回填用户消息 / 常规同步）、compression_failed、kicked、
 * visibility 回前台重连链路（可见性/已连接/被踢/token 三种结局）。
 *
 * GlobalWebSocket 与 tokenLifecycle 是外部依赖（网络层），用可控 stub 替换并
 * 记录订阅/退订调用；数据面用全局 queryClient + 真实 store 断言可观察副作用。
 */
import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
// eslint-disable-next-line import-x/order -- vi.mock 装配段须先于被测模块 import 写出（mock 先注册），import 分两段
import { WS_LOCAL_EVENTS, WS_SERVER_EVENTS } from '@/constants/websocket'

const listeners: Record<string, Set<(...args: unknown[]) => void>> = {}
const wsState = {
  status: 'connected' as string,
  kicked: false,
}
const connectMock = vi.fn()
const subscribeMock = vi.fn((event: string, cb: (...args: never[]) => void) => {
  if (!listeners[event]) listeners[event] = new Set()
  listeners[event].add(cb)
})
const unsubscribeMock = vi.fn((event: string, cb: (...args: never[]) => void) => {
  listeners[event]?.delete(cb)
})
const wasKickedMock = vi.fn(() => wsState.kicked)

vi.mock('@/services/websocket/GlobalWebSocket', () => ({
  globalWS: {
    subscribe: (event: string, cb: (...args: never[]) => void) => subscribeMock(event, cb),
    unsubscribe: (event: string, cb: (...args: never[]) => void) => unsubscribeMock(event, cb),
    connect: (...args: unknown[]) => connectMock(...args),
    wasKickedByReplacement: () => wasKickedMock(),
    get status() {
      return wsState.status
    },
  },
}))

const ensureFreshTokenMock = vi.fn()
vi.mock('@/services/auth/tokenLifecycle', () => ({
  ensureFreshToken: () => ensureFreshTokenMock(),
}))

import { useRealtimeEvents } from '@/hooks/useRealtimeEvents'
import { queryClient } from '@/services/query/queryClient'
import { queryKeys } from '@/services/query/queryKeys'
import { handleStreamStart } from '@/services/websocket/streaming/handlers'
import { useChatInputStore } from '@/stores/chatInputStore'
import { useLayoutModeStore } from '@/stores/layoutModeStore'
import { useLongTermTaskStore } from '@/stores/longTermTaskStore'
import { useNotificationStore } from '@/stores/notificationStore'
import { usePendingInputStore } from '@/stores/pendingInputStore'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { useSessionStore } from '@/stores/sessionStore'

function emit(event: string, payload: unknown) {
  const cbs = listeners[event]
  if (!cbs) return
  for (const cb of [...cbs]) cb(payload)
}

/** 订阅是否在册（判断卸载是否退订干净） */
function subscribedCount(event: string): number {
  return listeners[event]?.size ?? 0
}

beforeEach(() => {
  for (const key of Object.keys(listeners)) delete listeners[key]
  vi.clearAllMocks()
  wsState.status = 'connected'
  wsState.kicked = false
  queryClient.clear()
  useNotificationStore.getState().clearAll()
  useChatInputStore.setState({ pendingInsert: null })
  usePendingInputStore.setState({ byPipeline: {} })
  useSessionStore.setState({ activeSessionId: null })
  useLongTermTaskStore.setState({ activeTaskId: null })
  useLayoutModeStore.setState({ workspaceDataVersion: 0 })
})

afterEach(() => {
  vi.clearAllMocks()
})

/** 订阅面全集（本地 + 服务器事件），订阅/退订断言共用 */
const ALL_REALTIME_EVENTS = [
  WS_LOCAL_EVENTS.RECONNECTED,
  WS_SERVER_EVENTS.TASK_STATUS_UPDATE,
  WS_SERVER_EVENTS.TASK_STATUS_CHANGED,
  WS_SERVER_EVENTS.TASK_DELETED,
  WS_LOCAL_EVENTS.USER_INPUT_SEND_TIMEOUT,
  WS_SERVER_EVENTS.PENDING_INPUTS_CHANGED,
  WS_SERVER_EVENTS.PIPELINE_ROUND_FINISHED,
  WS_SERVER_EVENTS.COMPRESSION_FAILED,
  WS_SERVER_EVENTS.COMPRESSION_APPLIED,
  WS_LOCAL_EVENTS.KICKED_BY_REPLACEMENT,
]

/** 重连补拉族用例共用：播种活跃会话缓存 + 桩定 loadPipelineMessages */
/** 通知断言族共用：播种会话 + 注入带自定义应答的 loadPipelineMessages */
function seedSessionWithLoadResponse(
  sessions: Array<Record<string, unknown>>,
  activeSessionId: string,
  resolved: Record<string, unknown>,
) {
  useSessionStore.setState({ activeSessionId })
  queryClient.setQueryData(queryKeys.sessions, sessions as never)
  usePipelineMessageStore.setState({
    loadPipelineMessages: vi.fn().mockResolvedValue(resolved),
  } as never)
}

function seedSessionWithLoadSpy(
  sessions: Array<Record<string, unknown>>,
  activeSessionId: string,
) {
  useSessionStore.setState({ activeSessionId })
  queryClient.setQueryData(queryKeys.sessions, sessions as never)
  const loadSpy = vi.fn().mockResolvedValue({ ok: true })
  usePipelineMessageStore.setState({ loadPipelineMessages: loadSpy } as never)
  return loadSpy
}

/** task 事件族共用：播种任务缓存 + 记录版本号 + 挂载（emit 留在用例内） */
function seedTasksAndMount(tasks: Array<Record<string, unknown>>) {
  queryClient.setQueryData(queryKeys.longTermTasks, tasks as never)
  const before = useLayoutModeStore.getState().workspaceDataVersion
  const { unmount } = renderHook(() => useRealtimeEvents())
  return { before, unmount }
}

describe('useRealtimeEvents — 订阅与退订覆盖面', () => {
  it('挂载时订阅全部 10 条事件（含本地与服务器事件）', () => {
    const { unmount } = renderHook(() => useRealtimeEvents())
    for (const evt of ALL_REALTIME_EVENTS) {
      expect(subscribedCount(evt)).toBeGreaterThan(0)
    }
    unmount()
  })

  it('卸载后退订全部订阅并移除 visibilitychange 监听（无残留 handler）', () => {
    const removeSpy = vi.spyOn(document, 'removeEventListener')
    const { unmount } = renderHook(() => useRealtimeEvents())
    unmount()
    for (const evt of ALL_REALTIME_EVENTS) {
      expect(subscribedCount(evt)).toBe(0)
    }
    expect(removeSpy).toHaveBeenCalledWith('visibilitychange', expect.any(Function))
    removeSpy.mockRestore()
  })
})

describe('useRealtimeEvents — 重连补漏 handleWsReconnect', () => {
  it('无活跃会话时只失效 query 缓存，不触发消息补拉', () => {
    useSessionStore.setState({ activeSessionId: null })
    const loadSpy = vi.spyOn(usePipelineMessageStore.getState(), 'loadPipelineMessages')
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries')
    const { unmount } = renderHook(() => useRealtimeEvents())

    act(() => emit(WS_LOCAL_EVENTS.RECONNECTED, {}))

    expect(invalidateSpy).toHaveBeenCalled()
    expect(loadSpy).not.toHaveBeenCalled()
    unmount()
    loadSpy.mockRestore()
    invalidateSpy.mockRestore()
  })

  it('重连即失效长期任务列表缓存（不等 5s 兜底轮询）', () => {
    useSessionStore.setState({ activeSessionId: null })
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries')
    const { unmount } = renderHook(() => useRealtimeEvents())

    act(() => emit(WS_LOCAL_EVENTS.RECONNECTED, {}))

    const invalidatedKeys = invalidateSpy.mock.calls.map(
      (call) => (call[0] as { queryKey?: readonly unknown[] } | undefined)?.queryKey,
    )
    expect(invalidatedKeys).toContainEqual(queryKeys.longTermTasks)
    unmount()
    invalidateSpy.mockRestore()
  })

  it('重连即失效任务面板全量任务缓存（pipelineAllTasks——断线期间任务状态迁移无中间态事件源，补漏清单与长期任务列表同权）', () => {
    useSessionStore.setState({ activeSessionId: null })
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries')
    const { unmount } = renderHook(() => useRealtimeEvents())

    act(() => emit(WS_LOCAL_EVENTS.RECONNECTED, {}))

    const invalidatedKeys = invalidateSpy.mock.calls.map(
      (call) => (call[0] as { queryKey?: readonly unknown[] } | undefined)?.queryKey,
    )
    expect(invalidatedKeys).toContainEqual(queryKeys.pipelineAllTasks)
    unmount()
    invalidateSpy.mockRestore()
  })

  it('有活跃会话与主管道时以 backfill 模式补拉该主管道', async () => {
    const loadSpy = seedSessionWithLoadSpy(
      [{ id: 'sess-1', activePipelineId: 'pipe-main', pipelineIds: ['pipe-main', 'pipe-sub'] }],
      'sess-1',
    )

    const { unmount } = renderHook(() => useRealtimeEvents())
    await act(async () => {
      emit(WS_LOCAL_EVENTS.RECONNECTED, {})
    })

    expect(loadSpy).toHaveBeenCalledTimes(1)
    expect(loadSpy.mock.calls[0][0]).toBe('pipe-main')
    expect(loadSpy.mock.calls[0][1]).toMatchObject({
      threadId: 'sess-1',
      mode: 'backfill',
      skipStreamingCheck: true,
    })
    unmount()
  })

  it('会话存在但主管道缺失（pipelineIds 空）时不补拉', () => {
    const loadSpy = seedSessionWithLoadSpy(
      [{ id: 'sess-2', pipelineIds: [] }],
      'sess-2',
    )

    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() => emit(WS_LOCAL_EVENTS.RECONNECTED, {}))

    expect(loadSpy).not.toHaveBeenCalled()
    unmount()
  })

  it('1 秒内重复重连事件只补拉一次（防抖）', async () => {
    const loadSpy = seedSessionWithLoadSpy(
      [{ id: 'sess-1', pipelineIds: ['pipe-main'] }],
      'sess-1',
    )

    const { unmount } = renderHook(() => useRealtimeEvents())
    await act(async () => {
      emit(WS_LOCAL_EVENTS.RECONNECTED, {})
      emit(WS_LOCAL_EVENTS.RECONNECTED, {})
    })

    expect(loadSpy).toHaveBeenCalledTimes(1)
    unmount()
  })

  it('activeSessionId 指向的会话不在缓存中时不补拉（session 查找未命中）', () => {
    const loadSpy = seedSessionWithLoadSpy(
      [{ id: 'sess-other', activePipelineId: 'p-x' }],
      'sess-missing',
    )

    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() => emit(WS_LOCAL_EVENTS.RECONNECTED, {}))

    expect(loadSpy).not.toHaveBeenCalled()
    unmount()
  })

  it('补拉返回 ok=false 时发高优错误通知（含标题与分类）', async () => {
    seedSessionWithLoadResponse([{ id: 'sess-1', pipelineIds: ['pipe-main'] }], 'sess-1', { ok: false, error: new Error('boom') })

    const { unmount } = renderHook(() => useRealtimeEvents())
    await act(async () => {
      emit(WS_LOCAL_EVENTS.RECONNECTED, {})
    })
    // 等 then 回调落定
    await act(async () => {})

    const notif = useNotificationStore
      .getState()
      .notifications.find((n) => n.title === '消息同步失败')
    expect(notif).toBeDefined()
    expect(notif?.priority).toBe('high')
    expect(notif?.category).toBe('error')
    unmount()
  })

  it('补拉成功（ok=true）不产生错误通知', async () => {
    seedSessionWithLoadResponse([{ id: 'sess-1', activePipelineId: 'pipe-main' }], 'sess-1', { ok: true })

    const { unmount } = renderHook(() => useRealtimeEvents())
    await act(async () => {
      emit(WS_LOCAL_EVENTS.RECONNECTED, {})
    })
    await act(async () => {})

    expect(
      useNotificationStore.getState().notifications.filter((n) => n.title === '消息同步失败'),
    ).toEqual([])
    unmount()
  })
})

describe('useRealtimeEvents — task_status_update', () => {
  it('任务已在缓存中：增量写 status/currentPhase/error，并 bump 工作区版本', () => {
    const { before, unmount } = seedTasksAndMount([{ id: 't1', status: 'running' }, { id: 't2', status: 'running' }])
    act(() =>
      emit(WS_SERVER_EVENTS.TASK_STATUS_UPDATE, {
        task_id: 't1',
        new_status: 'blocked',
        current_phase: 'planning',
        error: '上游失败',
      }),
    )

    const tasks = queryClient.getQueryData<Array<Record<string, unknown>>>(queryKeys.longTermTasks)!
    expect(tasks.find((t) => t.id === 't1')).toMatchObject({
      status: 'blocked',
      currentPhase: 'planning',
      error: '上游失败',
    })
    expect(tasks.find((t) => t.id === 't2')).toMatchObject({ status: 'running' })
    expect(useLayoutModeStore.getState().workspaceDataVersion).toBe(before + 1)
    unmount()
  })

  it('事件体嵌在 data 包装层时同样被解包处理（taskId 驼峰变体）', () => {
    queryClient.setQueryData(queryKeys.longTermTasks, [{ id: 't9', status: 'running' }] as never)

    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.TASK_STATUS_UPDATE, {
        data: { taskId: 't9', new_status: 'stopped' },
      }),
    )

    const tasks = queryClient.getQueryData<Array<Record<string, unknown>>>(queryKeys.longTermTasks)!
    expect(tasks[0]).toMatchObject({ id: 't9', status: 'stopped' })
    unmount()
  })

  it('任务不在缓存中：走失效重拉路径（invalidateQueries 命中 longTermTasks key）', () => {
    queryClient.setQueryData(queryKeys.longTermTasks, [{ id: 'other', status: 'running' }] as never)
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries')

    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.TASK_STATUS_UPDATE, {
        task_id: 'unknown',
        new_status: 'running',
      }),
    )

    expect(
      invalidateSpy.mock.calls.some((c) => JSON.stringify(c[0]).includes('long-term-tasks')),
    ).toBe(true)
    invalidateSpy.mockRestore()
    unmount()
  })

  it('缺 task_id 或 new_status 时不改缓存，但仍 bump 工作区版本', () => {
    queryClient.setQueryData(queryKeys.longTermTasks, [{ id: 't1', status: 'running' }] as never)
    const before = useLayoutModeStore.getState().workspaceDataVersion

    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() => emit(WS_SERVER_EVENTS.TASK_STATUS_UPDATE, { task_id: 't1' }))
    act(() => emit(WS_SERVER_EVENTS.TASK_STATUS_UPDATE, { new_status: 'blocked' }))

    const tasks = queryClient.getQueryData<Array<Record<string, unknown>>>(queryKeys.longTermTasks)!
    expect(tasks[0]).toMatchObject({ status: 'running' })
    expect(useLayoutModeStore.getState().workspaceDataVersion).toBe(before + 2)
    unmount()
  })

  it('phase/error 缺省时不写入这两个键（只更新 status）', () => {
    queryClient.setQueryData(queryKeys.longTermTasks, [{ id: 't1', status: 'running' }] as never)

    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.TASK_STATUS_UPDATE, { task_id: 't1', new_status: 'completed' }),
    )

    const task = queryClient.getQueryData<Array<Record<string, unknown>>>(queryKeys.longTermTasks)![0]
    expect(task).toMatchObject({ status: 'completed' })
    expect('currentPhase' in task).toBe(false)
    expect('error' in task).toBe(false)
    unmount()
  })
})

describe('useRealtimeEvents — task_deleted 与 task_status_changed', () => {
  it('task_deleted 移除缓存任务并 bump 版本号', () => {
    const { before, unmount } = seedTasksAndMount([{ id: 't1', status: 'running' }, { id: 't2', status: 'running' }])
    act(() => emit(WS_SERVER_EVENTS.TASK_DELETED, { task_id: 't1' }))

    const tasks = queryClient.getQueryData<Array<Record<string, unknown>>>(queryKeys.longTermTasks)!
    expect(tasks.map((t) => t.id)).toEqual(['t2'])
    expect(useLayoutModeStore.getState().workspaceDataVersion).toBe(before + 1)
    unmount()
  })

  it('task_deleted 缺 task_id 时不动缓存，仅 bump 版本号', () => {
    queryClient.setQueryData(queryKeys.longTermTasks, [{ id: 't1' }] as never)
    const before = useLayoutModeStore.getState().workspaceDataVersion

    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() => emit(WS_SERVER_EVENTS.TASK_DELETED, {}))

    expect(queryClient.getQueryData(queryKeys.longTermTasks)).toHaveLength(1)
    expect(useLayoutModeStore.getState().workspaceDataVersion).toBe(before + 1)
    unmount()
  })

  it('task_deleted 删除的是活跃任务时清空 activeTaskId', () => {
    queryClient.setQueryData(queryKeys.longTermTasks, [{ id: 't1' }] as never)
    useLongTermTaskStore.setState({ activeTaskId: 't1' })

    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() => emit(WS_SERVER_EVENTS.TASK_DELETED, { task_id: 't1' }))

    expect(useLongTermTaskStore.getState().activeTaskId).toBeNull()
    unmount()
  })

  it('task_status_changed 只 bump 工作区版本号', () => {
    const before = useLayoutModeStore.getState().workspaceDataVersion
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() => emit(WS_SERVER_EVENTS.TASK_STATUS_CHANGED, { anything: true }))
    expect(useLayoutModeStore.getState().workspaceDataVersion).toBe(before + 1)
    unmount()
  })
})

describe('useRealtimeEvents — 任务终态事件缓存对账（task_completed/task_cancelled）', () => {
  /** 收集 invalidateQueries 被调的 queryKey 清单（终态对账断言共用） */
  function invalidatedKeysWithSpy() {
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries')
    const { unmount } = renderHook(() => useRealtimeEvents())
    const collect = () =>
      invalidateSpy.mock.calls.map(
        (call) => (call[0] as { queryKey?: readonly unknown[] } | undefined)?.queryKey,
      )
    return { unmount, collect, restore: () => invalidateSpy.mockRestore() }
  }

  it('终态帧到达即失效 runs 与任务面板全量任务缓存（后端主动推送的状态变更，对账不等 30s 轮询）', () => {
    useSessionStore.setState({ activeSessionId: null })
    usePipelineMessageStore.setState({ activePipelineId: null })
    const { unmount, collect, restore } = invalidatedKeysWithSpy()

    act(() => {
      emit(WS_SERVER_EVENTS.TASK_COMPLETED, {
        type: 'task_completed',
        data: { task_id: 'task-1', pipeline_id: 'task-1', status: 'completed' },
      })
      emit(WS_SERVER_EVENTS.TASK_CANCELLED, {
        type: 'task_cancelled',
        data: { task_id: 'task-2', pipeline_id: 'task-2', status: 'cancelled' },
      })
    })

    const invalidatedKeys = collect()
    expect(invalidatedKeys).toContainEqual(queryKeys.pipelineRuns)
    expect(invalidatedKeys).toContainEqual(queryKeys.pipelineAllTasks)
    unmount()
    restore()
  })

  it('防打扰门控命中（任务=当前活跃管道）不弹通知，但缓存对账仍执行（真值已变与是否打扰无关）', () => {
    usePipelineMessageStore.setState({ activePipelineId: 'task-live' })
    const { unmount, collect, restore } = invalidatedKeysWithSpy()

    act(() => {
      emit(WS_SERVER_EVENTS.TASK_COMPLETED, {
        type: 'task_completed',
        data: { task_id: 'task-live', pipeline_id: 'task-live', status: 'completed' },
      })
    })

    expect(
      useNotificationStore.getState().notifications.find((n) => n.taskId === 'task-live'),
    ).toBeUndefined()
    expect(collect()).toContainEqual(queryKeys.pipelineAllTasks)
    unmount()
    restore()
  })
})

describe('useRealtimeEvents — pending_inputs_changed', () => {
  it('常规 action 同步全量队列到 pendingInputStore', () => {
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.PENDING_INPUTS_CHANGED, {
        data: {
          pipeline_id: 'p1',
          action: 'enqueued',
          items: [{ id: 'i1', pipeline_id: 'p1', content: 'hello', source: 'user', created_at: '' }],
        },
      }),
    )

    expect(usePendingInputStore.getState().byPipeline['p1']).toHaveLength(1)
    expect(usePendingInputStore.getState().byPipeline['p1'][0].id).toBe('i1')
    unmount()
  })

  it('缺 pipeline_id 时直接返回（不同步任何管道）', () => {
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() => emit(WS_SERVER_EVENTS.PENDING_INPUTS_CHANGED, { data: { items: [] } }))
    expect(usePendingInputStore.getState().byPipeline).toEqual({})
    unmount()
  })

  it('data 缺省（事件体为空）时不抛错且无副作用', () => {
    const { unmount } = renderHook(() => useRealtimeEvents())
    expect(() => act(() => emit(WS_SERVER_EVENTS.PENDING_INPUTS_CHANGED, {}))).not.toThrow()
    expect(usePendingInputStore.getState().byPipeline).toEqual({})
    unmount()
  })

  it('action=returned：用户来源条目回填输入框、队列走权威 GET 对账', () => {
    // 内核只退回 user 来源（System 条目留队交 drain），前端不再乐观清空——
    // 队列条以 GET 全量对账收敛（System 残留条目不被误清）。
    const loadSpy = vi.fn().mockResolvedValue(undefined)
    usePendingInputStore.setState({ load: loadSpy } as never)

    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.PENDING_INPUTS_CHANGED, {
        data: {
          pipeline_id: 'p1',
          action: 'returned',
          items: [
            { id: 'i1', pipeline_id: 'p1', content: '第一条', source: 'user', created_at: '' },
            { id: 'i2', pipeline_id: 'p1', content: '第二条', source: 'user', created_at: '' },
          ],
        },
      }),
    )

    expect(useChatInputStore.getState().pendingInsert).toBe('第一条\n第二条')
    expect(loadSpy).toHaveBeenCalledWith('p1')
    unmount()
  })

  it('action=returned：非用户来源（trigger/task）条目被丢弃，不回填输入框', () => {
    const loadSpy = vi.fn().mockResolvedValue(undefined)
    usePendingInputStore.setState({ load: loadSpy } as never)
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.PENDING_INPUTS_CHANGED, {
        data: {
          pipeline_id: 'p1',
          action: 'returned',
          items: [
            { id: 'i1', pipeline_id: 'p1', content: '子任务完成', source: 'task', created_at: '' },
          ],
        },
      }),
    )

    expect(useChatInputStore.getState().pendingInsert).toBeNull()
    expect(loadSpy).toHaveBeenCalledWith('p1')
    unmount()
  })

  it('action=returned：用户条目内容为空串时也不回填（过滤后无内容）', () => {
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.PENDING_INPUTS_CHANGED, {
        data: {
          pipeline_id: 'p1',
          action: 'returned',
          items: [{ id: 'i1', pipeline_id: 'p1', content: '', source: 'user', created_at: '' }],
        },
      }),
    )

    expect(useChatInputStore.getState().pendingInsert).toBeNull()
    unmount()
  })

  it('action=returned：items 缺省时按空列表处理（不回填、仍走权威对账）', () => {
    const loadSpy = vi.fn().mockResolvedValue(undefined)
    usePendingInputStore.setState({ load: loadSpy } as never)
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.PENDING_INPUTS_CHANGED, { data: { pipeline_id: 'p1', action: 'returned' } }),
    )

    expect(useChatInputStore.getState().pendingInsert).toBeNull()
    expect(loadSpy).toHaveBeenCalledWith('p1')
    unmount()
  })

  it('consumed 带 consumed_messages：凭权威 record 补插 user 气泡（忙时入队无本地候选，走 claimUserMessage insert，与正常发送同链）', () => {
    // 注入消息无独立消费轮的 stream_start/认领链路——内核随 consumed 事件逐条
    // 携带权威 record（指纹 record_id/seq/原文），前端 claimUserMessage 裁决。
    // 排队期唯一视图=队列条（2026-10-26 用户裁定）：本地无乐观候选 → insert
    // 路径补插；终态必携排序键：插入即有 sequence，不按排序键永久垫底。
    usePipelineMessageStore.setState({
      messagesByPipeline: { p1: [] },
    })

    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.PENDING_INPUTS_CHANGED, {
        data: {
          pipeline_id: 'p1',
          action: 'consumed',
          items: [],
          consumed_messages: [
            { client_message_id: 'cmid-x', id: 'mc-x', sequence: 42, content: '排队中消息' },
          ],
        },
      }),
    )

    const msgs = usePipelineMessageStore.getState().messagesByPipeline['p1'] || []
    expect(msgs).toHaveLength(1)
    expect(msgs[0].status).toBe('completed')
    expect(msgs[0].clientMessageId).toBe('cmid-x')
    expect(msgs[0].recordId).toBe('mc-x')
    expect(msgs[0].sequence).toBe(42)
    expect(msgs[0].content).toBe('排队中消息')
    unmount()
  })

  it('consumed 不带 consumed_messages（链级 drain 路径）：不补插气泡（认领链路不受扰）', () => {
    usePipelineMessageStore.setState({
      messagesByPipeline: { p2: [] },
    })

    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.PENDING_INPUTS_CHANGED, {
        data: { pipeline_id: 'p2', action: 'consumed', items: [] },
      }),
    )

    expect(usePipelineMessageStore.getState().messagesByPipeline['p2'] ?? []).toHaveLength(0)
    unmount()
  })
})

describe('useRealtimeEvents — 早回执与权威截断（聊天消息流权威化 20261027）', () => {
  it('user_message_confirmed：候选缺失时 insert 权威 user 气泡（recordId+seq）', () => {
    usePipelineMessageStore.setState({
      messagesByPipeline: { p1: [] },
      pipelineSessionMap: { p1: 's1' },
    } as never)
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.USER_MESSAGE_CONFIRMED, {
        data: {
          pipeline_id: 'p1',
          thread_id: 'T1',
          client_message_id: 'cm-ea-1',
          record: { id: 'mc_abc123', sequence: 7, content: '早回执消息' },
        },
      }),
    )

    const msgs = usePipelineMessageStore.getState().getMessages('p1')
    expect(msgs).toHaveLength(1)
    expect(msgs[0].role).toBe('user')
    expect(msgs[0].clientMessageId).toBe('cm-ea-1')
    expect(msgs[0].recordId).toBe('mc_abc123')
    expect(msgs[0].sequence).toBe(7)
    expect(msgs[0].content).toBe('早回执消息')
    expect(msgs[0].status).toBe('completed')
    unmount()
  })

  it('user_message_confirmed：载荷缺 cmid/管道时静默（防御面）', () => {
    usePipelineMessageStore.setState({ messagesByPipeline: {} } as never)
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.USER_MESSAGE_CONFIRMED, {
        data: { pipeline_id: 'p1', record: { id: 'mc_x', sequence: 1, content: 'x' } },
      }),
    )
    expect(usePipelineMessageStore.getState().messagesByPipeline['p1']).toBeUndefined()
    unmount()
  })

  it('messages_truncated：按 seq 权威截断 + updated_messages 原地改写 + 段清单刷新', async () => {
    vi.useFakeTimers()
    const mk = (id: string, seq: number, content: string) => ({
      id,
      sessionId: 's1',
      role: 'user' as const,
      content,
      timestamp: '',
      status: 'completed' as const,
      sequence: seq,
    })
    usePipelineMessageStore.setState({
      messagesByPipeline: {
        p1: [
          mk('u5', 5, '原问题'),
          { ...mk('a6', 6, '旧回复'), role: 'assistant' as const },
          mk('u7', 7, '排队消息'),
          { ...mk('a8', 8, '旧回复2'), role: 'assistant' as const },
          // 无 seq 暂态（截断点之后的流式占位）随权威截断一并移除
          { ...mk('u9-nokey', 0, '未认领'), sequence: undefined, status: 'sending' as const },
        ],
      },
      pipelineSessionMap: { p1: 's1' },
    } as never)
    const fetchSegmentsSpy = vi.fn().mockResolvedValue(undefined)
    usePipelineMessageStore.setState({ fetchSegments: fetchSegmentsSpy } as never)
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.MESSAGES_TRUNCATED, {
        data: {
          pipeline_id: 'p1',
          thread_id: 'T1',
          truncate_before_seq: 7,
          regenerate: true,
          updated_messages: [{ sequence: 5, role: 'user', content: '改写后的问题' }],
        },
      }),
    )

    const msgs = usePipelineMessageStore.getState().getMessages('p1')
    expect(msgs.map((m) => m.id)).toEqual(['u5', 'a6'])
    expect(msgs[0].content).toBe('改写后的问题')
    await act(async () => {
      await vi.advanceTimersByTimeAsync(400)
    })
    expect(fetchSegmentsSpy).toHaveBeenCalledWith('p1')
    unmount()
  })
})

describe('useRealtimeEvents — 通知类事件', () => {
  it('compression_failed 带后端 message 时原样展示', () => {
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.COMPRESSION_FAILED, {
        data: { pipeline_id: 'p1', message: '模型返回 413' },
      }),
    )

    const notif = useNotificationStore
      .getState()
      .notifications.find((n) => n.title === '上下文压缩失败')
    expect(notif?.message).toBe('模型返回 413')
    expect(notif?.priority).toBe('high')
    expect(notif?.sourceLabel).toBe('上下文压缩')
    unmount()
  })

  it('compression_failed 常驻：不自动消失、进通知中心、展开面板', () => {
    // 8 秒即消失的浮条不持久化也不展开面板——压缩要跑一分半以上，用户离开
    // 屏幕就永远看不到（2026-10-28、2026-12-08 装机实证）
    useNotificationStore.setState({ isPanelOpen: false })
    const { unmount } = renderHook(() => useRealtimeEvents())
    const findFailure = () =>
      useNotificationStore
        .getState()
        .notifications.find((n) => n.title === '上下文压缩失败')
    act(() =>
      emit(WS_SERVER_EVENTS.COMPRESSION_FAILED, {
        data: {
          pipeline_id: 'p1',
          message: '上下文压缩失败：快照块 <state_snapshot> 不是合法 JSON',
        },
      }),
    )

    expect(findFailure()?.autoDismissMs).toBe(0)
    expect(findFailure()?.category).toBe('error')
    expect(useNotificationStore.getState().isPanelOpen).toBe(true)
    act(() => vi.advanceTimersByTime(8000))
    expect(findFailure()).toBeDefined()
    useNotificationStore.setState({ isPanelOpen: false })
    unmount()
  })

  it('compression_failed 无 message 时使用缺省说明文案', () => {
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() => emit(WS_SERVER_EVENTS.COMPRESSION_FAILED, {}))

    const notif = useNotificationStore
      .getState()
      .notifications.find((n) => n.title === '上下文压缩失败')
    expect(notif?.message).toContain('上下文将持续膨胀')
    unmount()
  })

  it('compression_started 置「压缩中」标记，compression_ended 清除', () => {
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.COMPRESSION_STARTED, {
        data: { pipeline_id: 'p1', thread_id: 'T1' },
      }),
    )
    expect(usePipelineMessageStore.getState().isCompressing('p1')).toBe(true)

    act(() =>
      emit(WS_SERVER_EVENTS.COMPRESSION_ENDED, {
        data: { pipeline_id: 'p1', status: 'applied' },
      }),
    )
    expect(usePipelineMessageStore.getState().isCompressing('p1')).toBe(false)
    unmount()
  })

  it('compression_started 缺 pipeline_id 时不误标（不清别人状态）', () => {
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() => emit(WS_SERVER_EVENTS.COMPRESSION_STARTED, { data: { thread_id: 'T1' } }))
    expect(Object.keys(usePipelineMessageStore.getState().compressingByPipeline)).toEqual([])
    unmount()
  })

  it('轮次结束兜底清除「压缩中」（压缩被超时丢弃时无 ended 事件）', () => {
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.COMPRESSION_STARTED, {
        data: { pipeline_id: 'p9', thread_id: 'T1' },
      }),
    )
    expect(usePipelineMessageStore.getState().isCompressing('p9')).toBe(true)

    act(() => emit(WS_SERVER_EVENTS.PIPELINE_ROUND_FINISHED, { data: { pipeline_id: 'p9' } }))
    expect(usePipelineMessageStore.getState().isCompressing('p9')).toBe(false)
    unmount()
  })

  it('compression_ended 重新武装流式看门狗：压缩期豁免后按新预算恢复护栏', () => {
    // 装机 2026-11-24 实证：压缩 4 分钟，90s 看门狗在压缩中途撤掉「压缩中」
    // 占位气泡。压缩时长取非 90s 整周期（200s），区分「按新预算重置」与
    // 「沿用压缩前的续期节拍」。
    vi.useFakeTimers()
    const pipelineId = 'p-wd-rearm'
    const prevActive = usePipelineMessageStore.getState().activePipelineId
    usePipelineMessageStore.setState({ activePipelineId: pipelineId })
    const { unmount } = renderHook(() => useRealtimeEvents())
    const streaming = () =>
      !!usePipelineMessageStore.getState().streamingState[pipelineId]?.isStreaming

    act(() =>
      handleStreamStart({
        type: 'stream_start',
        data: { pipeline_id: pipelineId, _threadId: 'T1', message_id: 'm-wd-rearm' },
      }),
    )
    expect(streaming()).toBe(true)
    act(() => emit(WS_SERVER_EVENTS.COMPRESSION_STARTED, { data: { pipeline_id: pipelineId } }))
    act(() => vi.advanceTimersByTime(200_000))
    expect(streaming()).toBe(true)

    act(() =>
      emit(WS_SERVER_EVENTS.COMPRESSION_ENDED, {
        data: { pipeline_id: pipelineId, status: 'applied' },
      }),
    )
    act(() => vi.advanceTimersByTime(80_000))
    expect(streaming()).toBe(true)
    act(() => vi.advanceTimersByTime(10_000))
    expect(streaming()).toBe(false)

    unmount()
    const { [pipelineId]: _msgs, ...restMsgs } = usePipelineMessageStore.getState().messagesByPipeline
    const { [pipelineId]: _stream, ...restStreaming } = usePipelineMessageStore.getState().streamingState
    usePipelineMessageStore.setState({
      activePipelineId: prevActive,
      messagesByPipeline: restMsgs,
      streamingState: restStreaming,
      compressingByPipeline: {},
    })
    vi.useRealTimers()
  })

  it('kicked_by_replacement 发常驻（autoDismissMs=0）高优通知', () => {
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() => emit(WS_LOCAL_EVENTS.KICKED_BY_REPLACEMENT, {}))

    const notif = useNotificationStore
      .getState()
      .notifications.find((n) => n.title === '连接数已满，本页连接被替换')
    expect(notif).toBeDefined()
    expect(notif?.autoDismissMs).toBe(0)
    expect(notif?.priority).toBe('high')
    unmount()
  })

  it('user_input_send_timeout 缺 pipeline_id 时只发通知，不动消息 store', () => {
    const { unmount } = renderHook(() => useRealtimeEvents())
    const msgsBefore = usePipelineMessageStore.getState().messagesByPipeline

    act(() =>
      emit(WS_LOCAL_EVENTS.USER_INPUT_SEND_TIMEOUT, {
        data: { thread_id: 'th', client_message_id: 'cmid-x' },
      }),
    )

    const notif = useNotificationStore
      .getState()
      .notifications.find((n) => n.title === '消息发送失败')
    expect(notif?.message).toContain('连接断开，消息未送达')
    expect(usePipelineMessageStore.getState().messagesByPipeline).toEqual(msgsBefore)
    unmount()
  })

  it('user_input_send_timeout 事件体缺 data 时用空对象兜底并走缺省 reason', () => {
    // 隔离铠甲：通知 store 的短窗去重指纹表是模块级状态（clearAll 不清），
    // 上一个用例刚入列同指纹的缺省 reason 通知——把时钟推过去重窗，
    // 本用例与用例顺序解耦（否则顺序耦合性红）。
    vi.useFakeTimers({ now: Date.now() + 31_000 })
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() => emit(WS_LOCAL_EVENTS.USER_INPUT_SEND_TIMEOUT, {}))

    const notif = useNotificationStore
      .getState()
      .notifications.find((n) => n.title === '消息发送失败')
    expect(notif?.message).toContain('连接断开，消息未送达')
    unmount()
    vi.useRealTimers()
  })

  it('user_input_send_timeout 缺 thread_id 时消息流不插任何 system 错误气泡', () => {
    const pipelineId = 'pipe-branch-3'
    const cmid = 'cmid-branch-3'
    const ps = usePipelineMessageStore.getState()
    usePipelineMessageStore.setState({
      messagesByPipeline: { ...ps.messagesByPipeline, [pipelineId]: [] },
      streamingState: { ...ps.streamingState, [pipelineId]: undefined },
    })

    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_LOCAL_EVENTS.USER_INPUT_SEND_TIMEOUT, {
        data: { pipeline_id: pipelineId, client_message_id: cmid },
      }),
    )

    const msgs = usePipelineMessageStore.getState().getMessages(pipelineId)
    expect(msgs.some((m) => m.role === 'system')).toBe(false)
    expect(msgs.find((m) => m.id === `send_failed_${cmid}`)).toBeUndefined()
    unmount()
  })

  it('user_input_send_timeout 有 pipeline_id 无 cmid：停流式但不标记/插入消息', () => {
    const pipelineId = 'pipe-branch-1'
    const ps = usePipelineMessageStore.getState()
    usePipelineMessageStore.setState({
      messagesByPipeline: { ...ps.messagesByPipeline, [pipelineId]: [] },
      streamingState: { ...ps.streamingState, [pipelineId]: undefined },
    })

    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() => usePipelineMessageStore.getState().startStreaming(pipelineId, 'cmid-live'))
    expect(usePipelineMessageStore.getState().streamingState[pipelineId]).toBeDefined()

    act(() =>
      emit(WS_LOCAL_EVENTS.USER_INPUT_SEND_TIMEOUT, {
        data: { thread_id: 'th', pipeline_id: pipelineId, reason: '超时' },
      }),
    )

    expect(usePipelineMessageStore.getState().streamingState[pipelineId]).toBeUndefined()
    expect(usePipelineMessageStore.getState().getMessages(pipelineId)).toEqual([])
    unmount()
  })

  it('user_input_send_timeout 有 pipeline_id 与 cmid：标记 failed、停流式、不插气泡', () => {
    const pipelineId = 'pipe-branch-2'
    const cmid = 'cmid-branch-2'
    const ps = usePipelineMessageStore.getState()
    usePipelineMessageStore.setState({
      messagesByPipeline: { ...ps.messagesByPipeline, [pipelineId]: [] },
      streamingState: { ...ps.streamingState, [pipelineId]: undefined },
    })

    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() => {
      ps.startStreaming(pipelineId, cmid)
      ps.addMessage(pipelineId, {
        id: cmid,
        sessionId: 'th',
        role: 'user',
        content: '测试',
        timestamp: new Date().toISOString(),
        status: 'sending',
        clientMessageId: cmid,
      } as never)
    })

    act(() =>
      emit(WS_LOCAL_EVENTS.USER_INPUT_SEND_TIMEOUT, {
        data: {
          thread_id: 'th',
          pipeline_id: pipelineId,
          client_message_id: cmid,
          reason: '连接断开超过 20s',
        },
      }),
    )

    const msgs = usePipelineMessageStore.getState().getMessages(pipelineId)
    expect(msgs.find((m) => m.id === cmid)?.status).toBe('failed')
    // 失败反馈不在消息流：流内只剩那条乐观 user 消息，无 system 错误气泡
    expect(msgs).toHaveLength(1)
    expect(msgs.find((m) => m.id === `send_failed_${cmid}`)).toBeUndefined()
    expect(usePipelineMessageStore.getState().streamingState[pipelineId]).toBeUndefined()
    unmount()
  })
})

describe('useRealtimeEvents — visibility 回前台重连', () => {
  /** 派发 visibilitychange 并把 visibilityState 设为指定值 */
  function fireVisibility(state: 'visible' | 'hidden') {
    Object.defineProperty(document, 'visibilityState', { value: state, configurable: true })
    document.dispatchEvent(new Event('visibilitychange'))
  }

  afterEach(() => {
    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true })
  })

  it('页面不可见时不重连', async () => {
    wsState.status = 'disconnected'
    ensureFreshTokenMock.mockResolvedValue('tok')
    const { unmount } = renderHook(() => useRealtimeEvents())

    await act(async () => {
      fireVisibility('hidden')
    })

    expect(connectMock).not.toHaveBeenCalled()
    unmount()
  })

  it('连接仍为 connected 时不重连（不打断健康连接）', async () => {
    wsState.status = 'connected'
    ensureFreshTokenMock.mockResolvedValue('tok')
    const { unmount } = renderHook(() => useRealtimeEvents())

    await act(async () => {
      fireVisibility('visible')
    })

    expect(connectMock).not.toHaveBeenCalled()
    unmount()
  })

  it('已被 4000 踢旧时不自动重连（避免互踢环）', async () => {
    wsState.status = 'disconnected'
    wsState.kicked = true
    ensureFreshTokenMock.mockResolvedValue('tok')
    const { unmount } = renderHook(() => useRealtimeEvents())

    await act(async () => {
      fireVisibility('visible')
    })

    expect(connectMock).not.toHaveBeenCalled()
    unmount()
  })

  it('断线且取到新 token 时用该 token 重连', async () => {
    wsState.status = 'disconnected'
    wsState.kicked = false
    ensureFreshTokenMock.mockResolvedValue('fresh-token')
    const { unmount } = renderHook(() => useRealtimeEvents())

    await act(async () => {
      fireVisibility('visible')
    })

    expect(connectMock).toHaveBeenCalledWith('fresh-token')
    unmount()
  })

  it('token 刷新失败（返回 null）不重连，也不抛错', async () => {
    wsState.status = 'disconnected'
    wsState.kicked = false
    ensureFreshTokenMock.mockResolvedValue(null)
    const { unmount } = renderHook(() => useRealtimeEvents())

    await act(async () => {
      fireVisibility('visible')
    })

    expect(connectMock).not.toHaveBeenCalled()
    unmount()
  })

  it('ensureFreshToken reject 时静默兜底（交给既有重连机制）', async () => {
    wsState.status = 'disconnected'
    wsState.kicked = false
    ensureFreshTokenMock.mockRejectedValue(new Error('refresh failed'))
    const { unmount } = renderHook(() => useRealtimeEvents())

    await act(async () => {
      fireVisibility('visible')
    })
    await act(async () => {})

    expect(connectMock).not.toHaveBeenCalled()
    unmount()
  })

  it('unmount 后派发 visibilitychange 不再触发重连（监听器已摘除）', async () => {
    wsState.status = 'disconnected'
    ensureFreshTokenMock.mockResolvedValue('tok')
    const { unmount } = renderHook(() => useRealtimeEvents())
    unmount()

    await act(async () => {
      fireVisibility('visible')
    })

    expect(connectMock).not.toHaveBeenCalled()
  })
})

describe('useRealtimeEvents — compression_applied 指纹对账（BUG-72 A1）', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  /** 挂载 + 桩定 fetchMessages，返回 spy 与 unmount */
  function mountWithFetchSpy(rejected = false) {
    const fetchSpy = rejected
      ? vi.fn().mockRejectedValue(new Error('network down'))
      : vi.fn().mockResolvedValue(undefined)
    usePipelineMessageStore.setState({ fetchMessages: fetchSpy } as never)
    const { unmount } = renderHook(() => useRealtimeEvents())
    return { fetchSpy, unmount }
  }

  it('压缩完成事件 → 去抖后对该管道全量对账（带 threadId）', async () => {
    vi.useFakeTimers()
    const { fetchSpy, unmount } = mountWithFetchSpy()
    act(() =>
      emit(WS_SERVER_EVENTS.COMPRESSION_APPLIED, {
        data: { pipeline_id: 'pipe-ca', thread_id: 'sess-ca' },
      }),
    )
    // 去抖窗口内不拉（事件在插件 execute 内发出，槽位 ops 稍后落库）
    expect(fetchSpy).not.toHaveBeenCalled()
    await act(async () => {
      await vi.advanceTimersByTimeAsync(600)
    })
    expect(fetchSpy).toHaveBeenCalledTimes(1)
    expect(fetchSpy).toHaveBeenCalledWith('pipe-ca', { threadId: 'sess-ca' })
    unmount()
  })

  it('同管道连续波次去抖合并为一次对账', async () => {
    vi.useFakeTimers()
    const { fetchSpy, unmount } = mountWithFetchSpy()
    act(() => {
      emit(WS_SERVER_EVENTS.COMPRESSION_APPLIED, {
        data: { pipeline_id: 'pipe-ca', thread_id: 'sess-ca' },
      })
      emit(WS_SERVER_EVENTS.COMPRESSION_APPLIED, {
        data: { pipeline_id: 'pipe-ca', thread_id: 'sess-ca' },
      })
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(600)
    })
    expect(fetchSpy).toHaveBeenCalledTimes(1)
    unmount()
  })

  it('坐标缺失（无 pipeline_id/thread_id）不触发对账', async () => {
    vi.useFakeTimers()
    const { fetchSpy, unmount } = mountWithFetchSpy()
    act(() =>
      emit(WS_SERVER_EVENTS.COMPRESSION_APPLIED, { data: { pipeline_id: '' } }),
    )
    await act(async () => {
      await vi.advanceTimersByTimeAsync(600)
    })
    expect(fetchSpy).not.toHaveBeenCalled()
    unmount()
  })

  it('对账失败弹通知（消息操作可能仍指向旧指纹，须让用户可见）', async () => {
    vi.useFakeTimers()
    const { unmount } = mountWithFetchSpy(true)
    act(() =>
      emit(WS_SERVER_EVENTS.COMPRESSION_APPLIED, {
        data: { pipeline_id: 'pipe-ca', thread_id: 'sess-ca' },
      }),
    )
    await act(async () => {
      await vi.advanceTimersByTimeAsync(600)
    })
    const notif = useNotificationStore
      .getState()
      .notifications.find((n) => n.title === '压缩后消息对账失败')
    expect(notif).toBeDefined()
    unmount()
  })
})

describe('useRealtimeEvents — 轮次收尾队列兜底对账', () => {
  /** 桩定 pendingInputStore.load：断言对账触发，不真发请求 */
  function mountWithQueueLoadSpy() {
    const loadSpy = vi.fn().mockResolvedValue(undefined)
    usePendingInputStore.setState({ load: loadSpy } as never)
    const { unmount } = renderHook(() => useRealtimeEvents())
    return { loadSpy, unmount }
  }

  it('round_finished + 本地队列非空 → GET 对账（consumed 丢失窗口自愈）', () => {
    usePendingInputStore.setState({
      byPipeline: {
        p1: [{ id: 'a', pipeline_id: 'p1', content: 'x', source: 'user', created_at: '' }],
      },
    })
    const { loadSpy, unmount } = mountWithQueueLoadSpy()
    act(() =>
      emit(WS_SERVER_EVENTS.PIPELINE_ROUND_FINISHED, { data: { pipeline_id: 'p1' } }),
    )
    expect(loadSpy).toHaveBeenCalledWith('p1')
    unmount()
  })

  it('本地队列为空也拉取（漏接 enqueued 时的唯一自愈通道）', () => {
    usePendingInputStore.setState({ byPipeline: { p1: [] } })
    const { loadSpy, unmount } = mountWithQueueLoadSpy()
    act(() =>
      emit(WS_SERVER_EVENTS.PIPELINE_ROUND_FINISHED, { data: { pipeline_id: 'p1' } }),
    )
    // 2026-10-29 契约变更：条件化对账会让「已入队但前端不知道」永久隐藏，
    // 轮末必须无条件拉一次权威列表。
    expect(loadSpy).toHaveBeenCalledWith('p1')
    unmount()
  })

  it('pipeline_id 缺失跳过', () => {
    const { loadSpy, unmount } = mountWithQueueLoadSpy()
    act(() => emit(WS_SERVER_EVENTS.PIPELINE_ROUND_FINISHED, { data: {} }))
    expect(loadSpy).not.toHaveBeenCalled()
    unmount()
  })

  it('round_finished → 刷新该管道段清单（新段落库时刻，‹i/n› 切换器随即可见）', async () => {
    const fetchSegmentsSpy = vi.fn().mockResolvedValue(undefined)
    usePipelineMessageStore.setState({ fetchSegments: fetchSegmentsSpy } as never)
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.PIPELINE_ROUND_FINISHED, { data: { pipeline_id: 'p1' } }),
    )
    // 去抖 300ms 后触发
    await vi.waitFor(() => {
      expect(fetchSegmentsSpy).toHaveBeenCalledWith('p1')
    })
    unmount()
  })

  it('卸载时清理段清单刷新定时器（不残留请求）', () => {
    const fetchSegmentsSpy = vi.fn().mockResolvedValue(undefined)
    usePipelineMessageStore.setState({ fetchSegments: fetchSegmentsSpy } as never)
    const { unmount } = renderHook(() => useRealtimeEvents())
    act(() =>
      emit(WS_SERVER_EVENTS.PIPELINE_ROUND_FINISHED, { data: { pipeline_id: 'p1' } }),
    )
    unmount()
    expect(fetchSegmentsSpy).not.toHaveBeenCalled()
  })
})
