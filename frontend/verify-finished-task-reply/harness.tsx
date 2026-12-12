/**
 * 收尾态任务不接收直发消息 复验夹具（dev-only；不进生产路径——默认 build 单入口不含本页）。
 *
 * 目的：为 FP-TASK AC-21 提供真实浏览器验证载体。jsdom 不跑真实布局、不实现原生
 * disabled 语义，这里在 Chromium 里挂生产组件与生产接线：
 * - ChatContainer + ChatInput + FinishedSubTabNotice（对话页发送闸）；
 * - GlobalInteractionOverlay + useInteractionHandler（审批卡回复出站闸）；
 * - NotificationCenter（引导通知的真实落点）。
 *
 * 状态播种全走生产单例（queryClient / zustand store），不重写业务逻辑：runs 快照即
 * ChatContainer 与出站闸共读的那张缓存；标签开签快照故意停在 running（装机
 * a52b9218c846 的病态：开签后无人回写）。REST 由 spec 侧 Playwright route 兜底
 * （零后端依赖）。出站边界以 globalWS.sendInteractionResponse / 对话页 onSendMessage
 * 的调用记录为观测面（夹具不连 WS，被拦下的回复应当一条都不出现在记录里）。
 */
import '@/index.css'
import { QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { createRoot } from 'react-dom/client'
import { ChatContainer } from '@/components/chat/ChatContainer'
import { GlobalInteractionOverlay } from '@/components/chat/GlobalInteractionOverlay'
import { NotificationCenter } from '@/components/chat/NotificationCenter'
import { mapRunsToRecord } from '@/hooks/queries/usePipelineRunsQuery'
import { queryClient } from '@/services/query/queryClient'
import { queryKeys } from '@/services/query/queryKeys'
import { globalWS } from '@/services/websocket/GlobalWebSocket'
import { useAgentTabStore } from '@/stores/agentTabStore'
import { useInteractionStore } from '@/stores/interactionStore'
import { useNotificationStore } from '@/stores/notificationStore'
import { useSessionStore } from '@/stores/sessionStore'
import type { PipelineRunInfo } from '@/types/pipeline'
import type { AgentTab } from '@/types/task'
import type { PendingInteraction } from '@/stores/interactionStore'

const SESSION_ID = 'sess-verify-finished'

/** 权威 run 态：p-done 已完成、p-live 在跑、p-main 主会话 */
const RUNS: PipelineRunInfo[] = [
  {
    run_id: 'run-main',
    pipeline_id: 'p-main',
    status: 'running',
    started_at: '2026-12-09T10:36:19Z',
    title: '主会话',
  },
  {
    run_id: 'run-done',
    pipeline_id: 'p-done',
    status: 'completed',
    started_at: '2026-12-09T11:24:32Z',
    ended_at: '2026-12-09T11:30:05Z',
    title: 'P2 三个样板功能点文档',
  },
  {
    run_id: 'run-live',
    pipeline_id: 'p-live',
    status: 'running',
    started_at: '2026-12-09T11:40:00Z',
    title: '在跑的子任务',
  },
]

/** 开签快照一律 running：病态复刻——任务完成后无人回写标签状态 */
function makeTab(
  id: string,
  agentLevel: 1 | 2,
  pipelineRunId: string,
  path: string[],
  canClose: boolean,
): AgentTab {
  return { id, agentId: '', agentName: '', agentLevel, pipelineRunId, path, status: 'running', hasUnread: false, canClose }
}

function makeCard(requestId: string, pipelineId: string, title: string): PendingInteraction {
  return {
    requestId,
    mode: 'choice',
    title,
    description: '请选择',
    threadId: 'th-verify',
    tabId: 'tab-verify',
    agentId: 'agent-verify',
    pipelineId,
    options: [
      { id: 'yes', label: '批准' },
      { id: 'no', label: '拒绝' },
    ],
    sessionId: SESSION_ID,
    timestamp: new Date().toISOString(),
    status: 'pending',
  }
}

queryClient.setQueryData(queryKeys.pipelineRuns, mapRunsToRecord(RUNS))
useAgentTabStore.setState({
  tabs: [
    makeTab('tab-main', 1, 'p-main', [], false),
    makeTab('tab-done', 2, 'p-done', ['主会话', 'P2 三个样板功能点文档'], true),
    makeTab('tab-live', 2, 'p-live', ['主会话', '在跑的子任务'], true),
  ],
  activeTabId: 'tab-done',
})
useSessionStore.setState({ activeSessionId: SESSION_ID })
useInteractionStore.setState({
  pendingInteractions: [
    makeCard('req-done', 'p-done', 'P2 样板文档收尾确认'),
    makeCard('req-live', 'p-live', '在跑任务的决策'),
  ],
})

/** 出站记录：审批卡回复（WS interaction_response）与对话页直发（onSendMessage） */
const sentReplies: Array<{ threadId: string; requestId: string; response: unknown }> = []
const sentMessages: string[] = []
globalWS.sendInteractionResponse = (threadId, requestId, response) => {
  sentReplies.push({ threadId, requestId, response })
}

;(window as unknown as { __verify?: unknown }).__verify = {
  sentReplies,
  sentMessages,
  notificationTitles: () => useNotificationStore.getState().notifications.map((n) => n.title),
  pendingCards: () =>
    useInteractionStore.getState().pendingInteractions.map((i) => `${i.requestId}:${i.status}`),
}

function Harness() {
  return (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <div style={{ display: 'flex', flexDirection: 'column', height: '100vh' }}>
          <div
            style={{
              display: 'flex',
              justifyContent: 'flex-end',
              padding: 8,
              borderBottom: '1px solid #888',
            }}
          >
            <NotificationCenter />
          </div>
          <div style={{ flex: 1, minHeight: 0 }}>
            <ChatContainer
              sessionId={SESSION_ID}
              onSendMessage={(params) => {
                sentMessages.push(params.content)
                return false
              }}
            />
          </div>
        </div>
        <GlobalInteractionOverlay />
      </MemoryRouter>
    </QueryClientProvider>
  )
}

createRoot(document.getElementById('root')!).render(<Harness />)
