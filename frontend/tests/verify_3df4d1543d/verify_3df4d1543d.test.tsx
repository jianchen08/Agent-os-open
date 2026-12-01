/** @feature FP-0.2.四 前端Schema（任务现场） | @ci: frontend-test */
/**
 * 独立功能验证：commit 3df4d1543d 两个修复（任务 7c32285ce6a3）
 *
 * 场景（来自任务书）：
 * - A1 消息流工具卡片（file_read 图片卡）点击文件打开入口 → 统一打开入口被调用且
 *      携带任务坐标 containerTaskId（非 _local）；打开目标判定正确（png → image_preview）
 * - A2 打开失败（任务工作空间与项目根均无此文件）→ success=false 且 message 非空、
 *      用户可见通知；成功路径展开折叠的工作区面板使页签可见，失败路径不展开
 * - B1 file_write 结果超 8KB 被截断 → 产物区仍显示该文件的修改记录行（path 从 args
 *      兜底），不整条丢弃，内容如实标未知、不造假 diff
 * - B2 历史消息超出首屏 50 条窗口 → 产物区如实提示历史不完整，空态不谎称「没有写入」
 *
 * 独立性声明：本文件不复用既有测试用例的断言，全部按任务书场景重新推导；
 * 所有被测代码均为生产路径（useMessageRender → ActivityCard → ActivityBlockViews →
 * toolCardRegistry → fileOpener / sceneDiff → TaskSceneArtifacts）。
 */
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// A2 需要拦截后端取流（生产 openFile 走 apiClient）
vi.mock('@/services/api/client', () => ({
  apiClient: { get: vi.fn() },
}))

import ActivityCard from '@/components/chat/ActivityCard'
import { buildFragmentsFromParts } from '@/components/chat/hooks/useMessageRender'
import { extractSceneActivities } from '@/components/workspace/taskScene/sceneActivities'
import { TaskSceneArtifacts } from '@/components/workspace/taskScene/TaskSceneArtifacts'
import { TaskScenePanel } from '@/components/workspace/taskScene/TaskScenePanel'
import { buildFileChanges } from '@/components/workspace/taskScene/sceneDiff'
import { apiClient } from '@/services/api/client'
import { ErrorSeverity, ErrorType, reportError } from '@/services/errorReporting'
import { describeOpenTarget, openFile } from '@/services/fileOpener'
import { useNotificationStore } from '@/stores/notificationStore'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { useUIStore } from '@/stores/uiStore'
import { registerGlobalOpenFileCallback } from '@/utils/toolCardRegistry'
import { truncateToolResultData } from '@/utils/toolResultTruncate'
import type { Message } from '@/types/models'

const getMock = vi.mocked(apiClient.get)

const TASK_COORD = 'task-verify-3df4d1543d'
const PNG_PATH = 'assets/screenshot.png'

function baseMessage(parts: unknown[]): Message {
  return {
    id: 'msg-verify-001',
    sessionId: 'session-verify',
    role: 'assistant',
    content: '',
    timestamp: '2026-11-25T00:00:00.000Z',
    parentId: null,
    status: 'completed',
    parts: parts as Message['parts'],
  }
}

/** 生产写入口径：file_read 结果只带文件路径（图片文件）→ 渲染意图判为 image/file 块 */
function imageCardParts(): unknown[] {
  return [
    {
      type: 'tool_call',
      callId: 'call-image-1',
      name: 'file_read',
      args: { path: PNG_PATH },
      state: 'done',
      resultData: { file: PNG_PATH },
      containerTaskId: TASK_COORD,
    },
  ]
}

beforeEach(() => {
  getMock.mockReset()
  useUIStore.setState({ workspaceCollapsed: true })
  useNotificationStore.setState({ notifications: [] })
  registerGlobalOpenFileCallback(() => {})
})

afterEach(() => {
  vi.restoreAllMocks()
})

/* ───────────────────────── A1：块级任务坐标透传 + 打开目标判定 ───────────────────────── */

describe('A1 工具卡片点击文件打开入口 → 统一入口带任务坐标', () => {
  it('详情块携带 containerTaskId（非 _local），点击后统一入口收到该坐标', async () => {
    const openSpy = vi.fn()
    registerGlobalOpenFileCallback(openSpy)

    const fragments = buildFragmentsFromParts(baseMessage(imageCardParts()))
    const frag = fragments[0]
    if (frag.type !== 'tool_call') throw new Error('片段类型收窄失败')

    // 块级透传（本次修复点）：file/image 详情块必须带 record 的任务坐标
    const block = frag.activity.details?.find(
      (d) => d.contentType === 'file' || d.contentType === 'image',
    )
    expect(block, '未产出 file/image 详情块').toBeDefined()
    expect(block?.path).toBe(PNG_PATH)
    expect(block?.containerTaskId).toBe(TASK_COORD)
    expect(block?.containerTaskId).not.toBe('_local')

    render(<ActivityCard activity={frag.activity} />)

    // 用户动作：点图片块降级出的文件行（真实浏览器里点的就是这个按钮）
    const entry = await screen.findByTitle(`点击打开文件: ${PNG_PATH}`)
    await userEvent.click(entry)

    expect(openSpy).toHaveBeenCalledTimes(1)
    const [calledPath, calledCid] = openSpy.mock.calls[0]
    expect(calledPath).toBe(PNG_PATH)
    expect(calledCid).toBe(TASK_COORD)
    expect(calledCid).not.toBe('_local')
  })

  it('打开目标判定：png → image_preview 查看器', () => {
    const target = describeOpenTarget(PNG_PATH)
    expect(target.widget).toBe('image_preview')
    expect(target.viewerId).toBe('image_viewer')
  })

  it('卡片头部文件入口走 Tab 任务坐标（当前 Tab 优先），不回落到 _local', async () => {
    const openSpy = vi.fn()
    registerGlobalOpenFileCallback(openSpy)

    // Tab 任务坐标 = tab-task；record 坐标 = record-task（Tab 优先，生产口径）
    const fragments = buildFragmentsFromParts(
      baseMessage([
        {
          type: 'tool_call',
          callId: 'call-image-2',
          name: 'file_read',
          args: { path: PNG_PATH },
          state: 'done',
          resultData: { file: PNG_PATH, content: 'PNG', total_lines: 1 },
          containerTaskId: 'record-task',
        },
      ]),
      'tab-task',
    )
    const frag = fragments[0]
    if (frag.type !== 'tool_call') throw new Error('片段类型收窄失败')
    expect(frag.activity.filePath).toBe(PNG_PATH)

    render(<ActivityCard activity={frag.activity} />)
    const headerEntry = await screen.findByTitle(`在工作区打开文件: ${PNG_PATH}`)
    await userEvent.click(headerEntry)

    expect(openSpy).toHaveBeenCalledWith(PNG_PATH, 'tab-task')
    expect(openSpy.mock.calls[0][1]).not.toBe('_local')
  })
})

/* ───────────────────────── A2：打开失败 = 如实失败 + 用户可见通知 ───────────────────────── */

describe('A2 打开失败路径', () => {
  it('任务工作空间与项目根均无此文件 → success=false 且 message 非空', async () => {
    // 文本文件走 fetchFileWindow：任务工作空间 miss → 回退 _local 项目根 → 仍 miss → 抛错 → openFile 捕获
    getMock
      .mockResolvedValueOnce({
        data: { success: false, message: '文件不存在: missing.txt' },
      } as never)
      .mockResolvedValueOnce({
        data: { success: false, message: '文件不存在: missing.txt' },
      } as never)

    const result = await openFile('missing.txt', { containerTaskId: TASK_COORD })

    expect(result.success).toBe(false)
    expect(result.message).toBeTruthy()
    expect(result.message).toContain('missing.txt')
    // 两个坐标都试过：任务工作空间 + 项目根回落
    expect(getMock).toHaveBeenCalledTimes(2)
  })

  it('失败 → 用户可见通知（生产 reportError → 通知中心条目），非静默', async () => {
    getMock
      .mockResolvedValueOnce({ data: { success: false, message: '文件不存在: missing.txt' } } as never)
      .mockResolvedValueOnce({ data: { success: false, message: '文件不存在: missing.txt' } } as never)

    // main.tsx 的生产接线：openFile 失败 → reportError（进通知中心）
    const result = await openFile('missing.txt', { containerTaskId: TASK_COORD })
    if (!result.success) {
      reportError(result.message || '打开文件失败', {
        type: ErrorType.CLIENT,
        severity: ErrorSeverity.ERROR,
        component: 'main',
        action: 'openFile',
        source: 'frontend',
        filePath: 'missing.txt',
      })
    }

    const notifications = useNotificationStore.getState().notifications
    expect(notifications.length).toBeGreaterThan(0)
    expect(notifications.some((n) => n.message.includes('missing.txt'))).toBe(true)
  })

  it('失败路径不展开折叠的工作区面板（避免"展开却无页签"误导）', async () => {
    getMock
      .mockResolvedValueOnce({ data: { success: false, message: '文件不存在: missing.txt' } } as never)
      .mockResolvedValueOnce({ data: { success: false, message: '文件不存在: missing.txt' } } as never)

    useUIStore.setState({ workspaceCollapsed: true })
    const result = await openFile('missing.txt', { containerTaskId: TASK_COORD })

    expect(result.success).toBe(false)
    expect(useUIStore.getState().workspaceCollapsed).toBe(true)
  })

  it('成功路径展开折叠的工作区面板（页签可见）', async () => {
    // 82e83bdf9：图片扩展名走鉴权 blob 二进制取流，headers 为 image/*
    getMock.mockResolvedValueOnce({
      data: new Blob(['PNG-BYTES'], { type: 'image/png' }),
      headers: { 'content-type': 'image/png' },
    } as never)

    useUIStore.setState({ workspaceCollapsed: true })
    const result = await openFile(PNG_PATH, { containerTaskId: TASK_COORD })

    expect(result.success).toBe(true)
    expect(useUIStore.getState().workspaceCollapsed).toBe(false)
  })
})

/* ───────────────────────── B1：截断的 file_write 记录不丢 ───────────────────────── */

describe('B1 file_write 结果超 8KB 截断 → 产物区仍显示修改记录行', () => {
  const bigOld = 'o'.repeat(5000)
  const bigNew = 'n'.repeat(5000)

  function truncatedWriteActivities(): ReturnType<typeof extractSceneActivities> {
    // 生产写入口径：超过 8KB 阈值 → 写入面替换为「预览 + 截断标记」
    const fullResult = {
      file: 'workspace/demo.txt',
      old_content: bigOld,
      new_content: bigNew,
      added: 12,
      removed: 3,
      size: 10000,
    }
    const truncated = truncateToolResultData(fullResult, 42)
    expect(isTruncated(truncated), '夹具未命中 8KB 截断口径').toBe(true)

    return extractSceneActivities([
      baseMessage([
        {
          type: 'tool_call',
          callId: 'call-write-1',
          name: 'file_write',
          args: { path: 'workspace/demo.txt', content: bigNew },
          state: 'done',
          resultData: truncated,
          containerTaskId: TASK_COORD,
        },
      ]),
    ])
  }

  function isTruncated(v: unknown): boolean {
    return (
      typeof v === 'object' &&
      v !== null &&
      (v as { __truncated?: unknown }).__truncated === true
    )
  }

  it('截断条目保留：path 从 args 兜底，内容如实标未知（不造假 diff）', () => {
    const changes = buildFileChanges(truncatedWriteActivities())

    expect(changes).toHaveLength(1)
    expect(changes[0].path).toBe('workspace/demo.txt')
    expect(changes[0].firstOldContent).toBeNull()
    expect(changes[0].lastNewContent).toBeNull()
    // 5f71ccf86：截断轮次 old_content 不可知，如实标 unknown 而非冒充 modified
    expect(changes[0].status).toBe('unknown')
  })

  it('产物区渲染该修改记录行（不整条丢弃）', async () => {
    render(<TaskSceneArtifacts taskId={TASK_COORD} activities={truncatedWriteActivities()} />)

    const row = await screen.findByTestId('scene-change-row')
    expect(row).toBeInTheDocument()
    expect(screen.getByTestId('scene-change-name').textContent).toBe('demo.txt')
    expect(screen.getByTestId('scene-change-dir').textContent).toBe('workspace')
    expect(screen.getByTestId('scene-change-status').textContent).toBe('未知')
  })

  it('展开该行：显示"无法展示 diff"如实说明，不渲染假 diff', async () => {
    render(<TaskSceneArtifacts taskId={TASK_COORD} activities={truncatedWriteActivities()} />)

    await userEvent.click(await screen.findByTestId('scene-change-toggle'))
    const detail = screen.getByTestId('scene-change-detail')
    expect(detail.textContent).toContain('无法展示 diff')
    // 假 diff 的形态 = DetailBlock 的差异对比块（不存在）
    expect(detail.querySelector('[data-testid="scene-change-diff"]')).toBeNull()
  })
})

/* ───────────────────────── B2：历史不完整如实提示 ───────────────────────── */

describe('B2 历史超出首屏 50 条窗口 → 如实提示，不谎称「没有写入」', () => {
  it('historyIncomplete：汇总条出现"历史未完整"提示', async () => {
    render(
      <TaskSceneArtifacts taskId={TASK_COORD} activities={[]} historyIncomplete={true} />,
    )
    expect(await screen.findByTestId('scene-history-incomplete')).toBeInTheDocument()
  })

  it('historyIncomplete + 空清单：空态说明历史未加载，不谎称「没有写入」', async () => {
    render(
      <TaskSceneArtifacts taskId={TASK_COORD} activities={[]} historyIncomplete={true} />,
    )
    expect(await screen.findByText(/更早的历史消息未加载/)).toBeInTheDocument()
    expect(screen.queryByText(/这个任务还没有写入或删除任何文件/)).toBeNull()
  })

  it('历史完整 + 空清单：才允许「没有写入」的空态文案', async () => {
    render(<TaskSceneArtifacts taskId={TASK_COORD} activities={[]} />)
    expect(await screen.findByText(/这个任务还没有写入或删除任何文件/)).toBeInTheDocument()
    expect(screen.queryByTestId('scene-history-incomplete')).toBeNull()
  })

  it('面板级接线：store.hasMoreOlderByPipeline → 产物区 historyIncomplete', async () => {
    usePipelineMessageStore.setState({
      messagesByPipeline: { 'pipe-1': [] },
      hasMoreOlderByPipeline: { 'pipe-1': true },
    } as never)

    render(<TaskScenePanel taskId="pipe-1" />)

    expect(await screen.findByTestId('scene-history-incomplete')).toBeInTheDocument()
    expect(screen.queryByText(/这个任务还没有写入或删除任何文件/)).toBeNull()
  })
})
