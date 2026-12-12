/** @feature FP-0.2.流式气泡稳定 流式帧不牵动输入区重渲染 | @ci: frontend-test
 *
 * FE-3 流式渲染路径 AC-4。
 *
 * ChatInput 用真组件，外面套一层只计数的探针——探针计的是真组件函数体的执行次数。
 * 帧经真实 store 动作 appendToPart 产生，容器经它自己的 useShallow 选择器重渲染。
 * 兄弟视图（消息列 / 标签条 / 队列条等）用替身：本文件只验「容器重渲染时输入区跟不
 * 跟」，不重测子视图内部；消息列替身顺带计数，证明容器确实因流式帧重渲染过——
 * 输入区 0 次不是因为没人动。
 */

import { act, cleanup } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useAgentTabStore } from '@/stores/agentTabStore'
import { useModelSelectStore } from '@/stores/modelSelectStore'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { useSessionStore } from '@/stores/sessionStore'
import { useUIStore } from '@/stores/uiStore'
import { renderWithProviders } from '@/test/renderWithProviders'
import { ChatContainer } from '../ChatContainer'
import type { ChatInputProps, SendMessageParams } from '../types'
import type { Message } from '@/types/models'
import type { AgentTab } from '@/types/task'

const probe = vi.hoisted(() => ({
  /** 真 ChatInput 组件函数体的执行次数 */
  chatInput: 0,
  /** 消息列替身的渲染次数（= 容器把消息列渲染了几次） */
  messageList: 0,
}))

const stubs = vi.hoisted(() => ({
  /** LLM 配置 query 的返回（对照组用它改变输入区自身的 prop） */
  llmConfig: null as Record<string, unknown> | null,
}))

vi.mock('../ChatInput', async (importOriginal) => {
  const actual = await importOriginal<{ ChatInput: (props: ChatInputProps) => unknown }>()
  return {
    ...actual,
    ChatInput: function ChatInputRenderProbe(props: ChatInputProps) {
      probe.chatInput += 1
      return actual.ChatInput(props)
    },
  }
})
vi.mock('../MessageList', () => ({
  MessageList: () => {
    probe.messageList += 1
    return <div data-testid="stub-message-list" />
  },
}))
vi.mock('../AgentTabBar', () => ({ AgentTabBar: () => <div data-testid="stub-tab-bar" /> }))
vi.mock('../ReferenceSelectionRow', () => ({
  ReferenceSelectionRow: () => <div data-testid="stub-reference-row" />,
}))
vi.mock('../PendingInputQueueBar', () => ({
  PendingInputQueueBar: () => <div data-testid="stub-pending-bar" />,
}))
vi.mock('../VotingPanel', () => ({ VotingPanel: () => <div data-testid="stub-voting-panel" /> }))
vi.mock('../ChatFloatingLayer', () => ({ ChatFloatingLayer: () => null }))

vi.mock('@/hooks/queries/useSessionsQuery', () => ({
  readSessions: () => [],
  forceReloadSessions: () => Promise.resolve([]),
}))
vi.mock('@/hooks/queries/useAgentsQuery', () => ({ useAgentsQuery: () => ({ data: [] }) }))
vi.mock('@/hooks/queries/usePipelineRunsQuery', () => ({
  usePipelineRunsQuery: () => ({ data: {} }),
  // 输入区内部（用量圈 / 模型选择）的管道状态源（FE-10 后为单管道点拉）：挂起态
  usePipelineStatesQuery: () => ({ data: undefined }),
  usePipelineStateDetailQuery: () => ({ data: undefined }),
}))
vi.mock('@/hooks/queries/useLlmQueries', () => ({
  useLlmConfigQuery: () => ({ data: stubs.llmConfig, isError: false }),
  useThinkingLevelsQuery: () => ({ data: null }),
}))
vi.mock('@/hooks/useSessionThemeScope', () => ({ useSessionThemeScope: () => ({ current: null }) }))
// 真实 ChatInput 依赖本模块读会话身份绑定，只替换容器用的主题同步（fire-and-forget）
vi.mock('@/services/modeSessionBinder', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  syncModeThemeForSession: () => Promise.resolve(),
}))

vi.mock('@/stores/agentTabStore', async () => {
  const { create } = await import('zustand')
  const useAgentTabStore = create<Record<string, unknown>>(() => ({
    tabs: [],
    activeTabId: null,
    unreadCounts: {},
    currentSessionId: null,
    switchToTab: vi.fn(),
    closeTab: vi.fn(),
    initSessionTabs: vi.fn(),
  }))
  return { useAgentTabStore }
})

// 输入区内部的数据源：挂起态（不出网络，也不会在测试结束后 resolve 触发 act 告警）
vi.mock('@/hooks/useModelCapabilities', () => ({
  useModelCapabilities: () => ({
    inputCapabilities: { canDragDrop: true, canPasteImage: true, showAttachmentButton: true },
    capabilities: { supportsAudio: false },
  }),
}))
vi.mock('@/hooks/useVoiceInput', () => ({
  useVoiceInput: () => ({
    isSupported: false,
    isRecording: false,
    state: 'idle',
    error: null,
    recordingDuration: 0,
    startRecording: vi.fn(),
    stopRecording: vi.fn(),
  }),
}))
vi.mock('../VoiceInputButton', () => ({ VoiceInputButton: () => <div data-testid="mock-voice-button" /> }))
vi.mock('../ChatInputActions', () => ({
  ChatInputActions: () => <div data-testid="mock-chat-input-actions" />,
}))
vi.mock('@/services/api/config', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  getModels: () => new Promise(() => {}),
}))
vi.mock('@/services/api/pipelines', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  fetchPipelineStates: () => new Promise(() => {}),
}))

const PIPELINE_ID = 'pipe-decouple'
const STREAM_ID = 'stream-tail'

function makeMainTab(): AgentTab {
  return {
    id: 'main-1',
    agentId: '',
    agentName: '',
    agentLevel: 1,
    pipelineRunId: PIPELINE_ID,
    path: [],
    status: 'running',
    hasUnread: false,
    canClose: false,
  }
}

/** 历史一问一答 + 流式尾消息（status=streaming、单个 streaming text part） */
function seed(historyTurns: number): void {
  const history = Array.from({ length: historyTurns }, (_, i): Message[] => [
    {
      id: `u-${i}`,
      sessionId: 'sess-1',
      role: 'user',
      sequence: i * 2 + 1,
      content: `提问 ${i}`,
      timestamp: `2026-12-09T10:00:${String(i).padStart(2, '0')}Z`,
      status: 'completed',
    } as Message,
    {
      id: `a-${i}`,
      sessionId: 'sess-1',
      role: 'assistant',
      sequence: i * 2 + 2,
      content: `回答 ${i}`,
      timestamp: `2026-12-09T10:00:${String(i).padStart(2, '0')}Z`,
      status: 'completed',
      parts: [{ type: 'text', content: `回答 ${i}`, state: 'done', sequence: 0 }],
    } as Message,
  ]).flat()
  const tail: Message = {
    id: STREAM_ID,
    sessionId: 'sess-1',
    role: 'assistant',
    content: '流式正文',
    timestamp: '2026-12-09T12:00:00Z',
    status: 'streaming',
    parts: [{ type: 'text', content: '流式正文', state: 'streaming' }],
  } as Message
  usePipelineMessageStore.setState({
    messagesByPipeline: { [PIPELINE_ID]: [...history, tail] },
    activePipelineId: PIPELINE_ID,
    streamingState: {},
  } as never)
  useAgentTabStore.setState({ tabs: [makeMainTab()], activeTabId: 'main-1', unreadCounts: {} })
  useSessionStore.setState({ activeSessionId: 'sess-1' } as never)
  useUIStore.setState({ messageSearchQuery: '', messageJump: null } as never)
  useModelSelectStore.setState({ modelByTabId: {} } as never)
}

function streamingIncrement(delta: string): void {
  act(() => {
    usePipelineMessageStore.getState().appendToPart(PIPELINE_ID, STREAM_ID, 0, delta)
  })
}

const onSendMessage = vi.fn((_params: SendMessageParams) => true as boolean)

function renderContainer() {
  return renderWithProviders(
    <ChatContainer sessionId="sess-1" onSendMessage={onSendMessage} onStopGenerate={vi.fn()} />,
  )
}

beforeEach(() => {
  probe.chatInput = 0
  probe.messageList = 0
  stubs.llmConfig = null
  localStorage.clear()
})

afterEach(() => {
  cleanup()
  usePipelineMessageStore.setState({ messagesByPipeline: {}, activePipelineId: null } as never)
})

describe('仅发生流式消息更新：ChatInput 渲染次数为 0（AC-4）', () => {
  it.each([2, 20])('历史 %i 轮：连续两帧流式增量，容器重渲染而输入区不动', (historyTurns) => {
    seed(historyTurns)
    const view = renderContainer()
    // 夹具自检：真输入区已挂载（探针计的是它），不是替身
    expect(view.getByTestId('chat-input-textarea')).toBeInTheDocument()

    const inputAfterMount = probe.chatInput
    const listAfterMount = probe.messageList

    streamingIncrement('第一帧')
    expect(probe.messageList - listAfterMount).toBeGreaterThanOrEqual(1)
    expect(probe.chatInput - inputAfterMount).toBe(0)

    const listAfterFirstFrame = probe.messageList
    streamingIncrement('第二帧')
    expect(probe.messageList - listAfterFirstFrame).toBeGreaterThanOrEqual(1)
    expect(probe.chatInput - inputAfterMount).toBe(0)
  })

  it('对照：输入区自身的 prop 取值变了（模型名），照常重渲染——探针活着', () => {
    seed(2)
    const view = renderContainer()
    streamingIncrement('增量')
    const inputBeforePropChange = probe.chatInput

    // LLM 默认模型到场 → 容器下传给输入区的 modelName 由空变为具体模型
    stubs.llmConfig = { defaults: { chat: 'model-b', tiers: {} } }
    view.rerender(
      <ChatContainer sessionId="sess-1" onSendMessage={onSendMessage} onStopGenerate={vi.fn()} />,
    )

    expect(probe.chatInput - inputBeforePropChange).toBeGreaterThanOrEqual(1)
  })
})
