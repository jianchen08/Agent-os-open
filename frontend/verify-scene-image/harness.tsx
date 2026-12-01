/**
 * 图片产物点开看内容 复验夹具（dev-only；不进生产路径——默认 build 单入口不含本页）。
 *
 * 目的：为「任务现场图片产物点开可直接查看内容」提供真实浏览器验证载体。
 * 载体全走生产模块与生产接线，不重写业务逻辑：
 *
 * - 消息 → 生产 extractSceneActivities（真实 TaskSceneArtifacts 数据源）
 * - TaskSceneArtifacts 真实组件（图片行文件名可点、灯箱、失败反馈都在组件内）
 * - 全局打开回调接线照抄生产 main.tsx（openFile + 失败 reportError），记录入参
 *
 * 图片字节不预置：file-content 端点由 spec 侧网络桩供给（成功=真 JPEG /
 * 失败=404 / 非图片=JSON 信封），夹具零图片数据依赖。
 */
import '@/index.css'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { NotificationCenter } from '@/components/chat/NotificationCenter'
import { TaskSceneArtifacts } from '@/components/workspace/taskScene/TaskSceneArtifacts'
import { extractSceneActivities } from '@/components/workspace/taskScene/sceneActivities'
import { ErrorSeverity, ErrorType, reportError } from '@/services/errorReporting'
import { openFile } from '@/services/fileOpener'
import { registerGlobalOpenFileCallback } from '@/utils/toolCardRegistry'
import { useNotificationStore } from '@/stores/notificationStore'
import type { Message } from '@/types/models'

const TASK_COORD = 'task-scene-image-verify'

interface OpenCall {
  filePath: string
  containerTaskId?: string
}

interface OpenResult {
  filePath: string
  containerTaskId?: string
  success: boolean
  message: string | null
}

const openCalls: OpenCall[] = []
const openResults: OpenResult[] = []

;(window as unknown as { __verify?: unknown }).__verify = {
  openCalls,
  openResults,
  notifications: () => useNotificationStore.getState().notifications,
  openPanel: () => useNotificationStore.getState().togglePanel(),
}


/** 生产接线（照抄 main.tsx 的 registerGlobalOpenFileCallback 体）：记录入参 + 真实打开 + 失败上报 */
registerGlobalOpenFileCallback(async (filePath: string, containerTaskId?: string) => {
  openCalls.push({ filePath, containerTaskId })
  const result = await openFile(filePath, { containerTaskId })
  if (!result.success) {
    reportError(result.message || '打开文件失败', {
      type: ErrorType.CLIENT,
      severity: ErrorSeverity.ERROR,
      component: 'main',
      action: 'openFile',
      source: 'frontend',
      filePath,
    })
  }
  openResults.push({
    filePath,
    containerTaskId,
    success: result.success,
    message: result.message ?? null,
  })
})

function message(id: string, parts: unknown[]): Message {
  return {
    id,
    sessionId: 'session-scene-image-verify',
    role: 'assistant',
    content: '',
    timestamp: new Date(Date.now() - 3000).toISOString(),
    parentId: null,
    status: 'completed',
    parts: parts as Message['parts'],
  }
}

/* 三类产物条目：图片（可点开灯箱）/ 文本（不误绑）/ 删除（不可打开） */
const SCENE_PARTS = [
  {
    type: 'tool_call',
    callId: 'call-img-png',
    name: 'file_write',
    args: { path: 'out/plot.png', content: '(binary)' },
    state: 'done',
    resultData: { file: 'out/plot.png', old_content: '', new_content: '(binary)', size: 2048 },
    containerTaskId: TASK_COORD,
  },
  {
    type: 'tool_call',
    callId: 'call-img-jpg',
    name: 'file_write',
    args: { path: 'shots/photo.jpg', content: '(binary)' },
    state: 'done',
    resultData: { file: 'shots/photo.jpg', old_content: '', new_content: '(binary)', size: 4096 },
    containerTaskId: TASK_COORD,
  },
  {
    type: 'tool_call',
    callId: 'call-txt-md',
    name: 'file_write',
    args: { path: 'docs/note.md', content: '# note' },
    state: 'done',
    resultData: { file: 'docs/note.md', old_content: '', new_content: '# note', added: 1, removed: 0, size: 7 },
    containerTaskId: TASK_COORD,
  },
  {
    type: 'tool_call',
    callId: 'call-img-del',
    name: 'delete_file',
    args: { path: 'out/gone.png' },
    state: 'done',
    resultData: { results: [{ path: 'out/gone.png', deleted: true }] },
    containerTaskId: TASK_COORD,
  },
]

const activities = extractSceneActivities([message('m-scene', SCENE_PARTS)])

function Harness(): React.ReactElement {
  return (
    <div style={{ padding: 12, fontFamily: 'system-ui' }}>
      <h1 style={{ fontSize: 15 }}>图片产物点开看内容 复验夹具</h1>

      <section data-testid="section-image">
        <h2 style={{ fontSize: 13 }}>任务现场产物区（真实 TaskSceneArtifacts）</h2>
        <TaskSceneArtifacts taskId={TASK_COORD} activities={activities} />
      </section>

      <section style={{ marginTop: 16 }}>
        <h2 style={{ fontSize: 13 }}>通知中心（真实组件）</h2>
        <NotificationCenter hideTrigger />
      </section>
    </div>
  )
}

const root = document.getElementById('root')
if (!root) throw new Error('root missing')

createRoot(root).render(
  <StrictMode>
    <Harness />
  </StrictMode>,
)
