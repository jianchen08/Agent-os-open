/**
 * 独立复验夹具（dev-only；不进生产路径——默认 build 单入口不含本页）。
 *
 * 目的：为 commit 3df4d1543d 的 A1/A2/B1/B2 场景提供**真实浏览器**验证载体，
 * 载全部是生产模块与生产接线，不重写业务逻辑：
 *
 * - A1 消息流工具卡片（file_read 图片卡）：消息 → useMessageRender.buildFragmentsFromParts
 *   → ActivityCard → ActivityBlockViews 文件块 → toolCardRegistry 全局回调（记录入参）
 * - A2 打开失败/成功：全局回调的接线照抄生产 main.tsx（openFile + 失败 reportError），
 *   面板展开读 uiStore.workspaceCollapsed（revealWorkspacePanel 的实际效果）
 * - B1 产物区：TaskSceneArtifacts + 生产 sceneDiff（截断结果经生产 truncateToolResultData 生成）
 * - B2 产物区历史不完整提示：TaskSceneArtifacts historyIncomplete
 *
 * 与既有 preview-harness.html 的差异：既有夹具的卡片是**手搓** ActivityData
 * （details 块无 containerTaskId），只能证「点了会调用统一入口」，证不了
 * 「统一入口收到任务坐标」——本夹具走生产链路产出块。
 */
import '@/index.css'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import ActivityCard from '@/components/chat/ActivityCard'
import { NotificationCenter } from '@/components/chat/NotificationCenter'
import { buildFragmentsFromParts } from '@/components/chat/hooks/useMessageRender'
import { TaskSceneArtifacts } from '@/components/workspace/taskScene/TaskSceneArtifacts'
import { extractSceneActivities } from '@/components/workspace/taskScene/sceneActivities'
import { ErrorSeverity, ErrorType, reportError } from '@/services/errorReporting'
import { describeOpenTarget, openFile } from '@/services/fileOpener'
import { useNotificationStore } from '@/stores/notificationStore'
import { useUIStore } from '@/stores/uiStore'
import {
  getGlobalOpenFileCallback,
  registerGlobalOpenFileCallback,
} from '@/utils/toolCardRegistry'
import { truncateToolResultData } from '@/utils/toolResultTruncate'
import type { Message } from '@/types/models'

const TASK_COORD = 'task-verify-browser'
const PNG_PATH = 'assets/screenshot.png'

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
  uiState: () => ({
    workspaceCollapsed: useUIStore.getState().workspaceCollapsed,
    mobileWorkspaceOpen: useUIStore.getState().mobileWorkspaceOpen,
  }),
  notifications: () => useNotificationStore.getState().notifications,
  openPanel: () => useNotificationStore.getState().togglePanel(),
  /** 面板折叠态起步控制（成功路径会把它展开；失败路径应保持折叠） */
  setCollapsed: (collapsed: boolean) => useUIStore.getState().setWorkspaceCollapsed(collapsed),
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
    sessionId: 'session-verify-browser',
    role: 'assistant',
    content: '',
    timestamp: new Date(Date.now() - 3000).toISOString(),
    parentId: null,
    status: 'completed',
    parts: parts as Message['parts'],
  }
}

/* ── A1：file_read 图片卡（生产链路产块） ── */
const IMAGE_PARTS = [
  {
    type: 'tool_call',
    callId: 'call-image-browser',
    name: 'file_read',
    args: { path: PNG_PATH },
    state: 'done',
    resultData: { file: PNG_PATH },
    containerTaskId: TASK_COORD,
  },
]

/* ── B1：file_write 结果超 8KB 被截断（生产截断口径） ── */
const bigOld = 'o'.repeat(5000)
const bigNew = 'n'.repeat(5000)
const truncatedResult = truncateToolResultData(
  {
    file: 'workspace/demo.txt',
    old_content: bigOld,
    new_content: bigNew,
    added: 12,
    removed: 3,
    size: 10000,
  },
  42,
)

const WRITE_PARTS = [
  {
    type: 'tool_call',
    callId: 'call-write-browser',
    name: 'file_write',
    args: { path: 'workspace/demo.txt', content: bigNew },
    state: 'done',
    resultData: truncatedResult,
    containerTaskId: TASK_COORD,
  },
]

const writeActivities = extractSceneActivities([message('m-write', WRITE_PARTS)])

function Harness(): React.ReactElement {
  const fragments = buildFragmentsFromParts(message('m-image', IMAGE_PARTS))
  const target = describeOpenTarget(PNG_PATH)

  return (
    <div style={{ padding: 12, fontFamily: 'system-ui' }}>
      <h1 style={{ fontSize: 15 }}>3df4d1543d 独立复验夹具</h1>

      <section data-testid="section-a1">
        <h2 style={{ fontSize: 13 }}>A1 消息流工具卡片（file_read 图片卡）</h2>
        <div data-testid="open-target">
          {`打开目标：${target.viewerLabel} [${target.viewerId} / widget=${target.widget}]`}
        </div>
        {fragments.map((frag) =>
          frag.type === 'tool_call' ? <ActivityCard key={frag.key} activity={frag.activity} /> : null,
        )}
      </section>

      <section data-testid="section-a2" style={{ marginTop: 16 }}>
        <h2 style={{ fontSize: 13 }}>A2 打开失败（任务工作空间与项目根均无此文件）</h2>
        <button
          type="button"
          data-testid="open-missing"
          onClick={() => {
            // 走生产统一入口（与卡片点击同一条链）：坐标按块级透传口径传入
            void getGlobalOpenFileCallback()('missing.png', TASK_COORD)
          }}
          title="打开不存在的文件"
        >
          打开不存在的文件 missing.png
        </button>
      </section>

      <section data-testid="section-b1" style={{ marginTop: 16 }}>
        <h2 style={{ fontSize: 13 }}>B1 产物区（file_write 结果被 8KB 截断）</h2>
        <TaskSceneArtifacts taskId={TASK_COORD} activities={writeActivities} />
      </section>

      <section data-testid="section-b2" style={{ marginTop: 16 }}>
        <h2 style={{ fontSize: 13 }}>B2 产物区（历史超出首屏 50 条窗口）</h2>
        <TaskSceneArtifacts taskId={TASK_COORD} activities={[]} historyIncomplete />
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
