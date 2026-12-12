/** Agent Tab 状态管理 Store 管理 Agent Tab 的状态，支持： */

import { create } from 'zustand'
import { readPipelineRuns } from '@/hooks/queries/usePipelineRunsQuery'
import { readSessions } from '@/hooks/queries/useSessionsQuery'
import { isNotFoundError } from '@/services/api/client'
import { autoOpenModePanel } from '@/services/modePanelAutoOpen'
import { evictUnusedPipelines, registerProtectedPidsProvider } from '@/stores/pipelineMessageCache'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { loggers } from '@/utils/logger'
import { mainPipelineIdOf } from '@/utils/mappers'
import { isTabClosable, keepSetAfterBulkClose } from '@/utils/tabCloseSemantics'
import type { Message } from '@/types/models'
import type { AgentTab } from '@/types/task'

/** 子Tab消息加载日志器（404 竞态窗口 debug 留痕），走会话域日志通道 */
const tabLogger = loggers.sessionStore

/** 获取主管道 ID（映射真值 pipelineIds[0]，与任务管理面板同源） */
function getMainPipelineId(sessionId: string): string | null {
  const sessions = readSessions()
  const session = sessions.find((s) => s.id === sessionId)
  const mainPid = session ? mainPipelineIdOf(session) : undefined
  if (!mainPid) {
    console.warn(
      '[getMainPipelineId] 主 pipeline 缺失: sessionId=%s pipelineIds=%o',
      sessionId,
      session?.pipelineIds,
    )
  }
  return mainPid ?? null
}

/** 获取主管道对应的主 Agent ID 后端创建会话时默认回填 agent_id="agentos"（routes_threads.py）。 */
function getMainAgentId(sessionId: string): string {
  const sessions = readSessions()
  const session = sessions.find((s) => s.id === sessionId)
  return session?.agentId || 'agentos'
}

/** localStorage 存储键前缀 */
const STORAGE_KEY_PREFIX = 'agent-tabs-'

/** 消息缓存旧 localStorage key（已迁移到 IndexedDB，残留于此则清理释放空间） */
const LEGACY_PIPELINE_MESSAGES_KEY = 'pipeline-messages'

/** 获取会话对应的存储键 */
function getStorageKey(sessionId: string): string {
  return `${STORAGE_KEY_PREFIX}${sessionId}`
}

/**
 * 配额不足时清理 localStorage 释放空间。
 *
 * 两步：
 * 1. 清理其他会话的过期 agent-tabs-* 数据（保留当前会话，按 savedAt 优先清最旧）；
 * 2. 删除残留的 pipeline-messages key（消息缓存已迁 IndexedDB，
 *    localStorage 里这份是历史遗留，删掉可释放可观空间）。
 *
 * 注意：迁移后正常情况 pipeline-messages 已由 onRehydrateStorage 一次性清理，
 * 此处作为兜底（如 IndexedDB 降级、rehydrate 未触发等边缘场景）。
 */
function cleanupExpiredSessionData(currentSessionId: string): void {
  const allKeys: { key: string; savedAt: number }[] = []
  for (let i = 0; i < localStorage.length; i++) {
    const key = localStorage.key(i)
    if (key && key.startsWith(STORAGE_KEY_PREFIX) && key !== getStorageKey(currentSessionId)) {
      try {
        const raw = localStorage.getItem(key)
        if (raw) {
          const data = JSON.parse(raw)
          allKeys.push({ key, savedAt: data.savedAt || 0 })
        }
      } catch {
        allKeys.push({ key, savedAt: 0 })
      }
    }
  }
  allKeys.sort((a, b) => a.savedAt - b.savedAt)
  for (const { key } of allKeys) {
    localStorage.removeItem(key)
  }

  // LEGACY key 存在即清除（消息存储已迁至 IndexedDB，localStorage 不再写入）。
  try {
    if (localStorage.getItem(LEGACY_PIPELINE_MESSAGES_KEY) !== null) {
      localStorage.removeItem(LEGACY_PIPELINE_MESSAGES_KEY)
    }
  } catch {
    // localStorage 不可用时忽略
  }
}

/** 尝试保存标签状态到 localStorage */
function trySaveTabs(
  sessionId: string,
  tabs: AgentTab[],
  activeTabId: string | null,
  pipelineTabMap: Record<string, string>,
): boolean {
  const data = { tabs, activeTabId, pipelineTabMap, savedAt: Date.now() }
  localStorage.setItem(getStorageKey(sessionId), JSON.stringify(data))
  return true
}

/** 保存标签状态到 localStorage（标签 + pipeline 映射）。 降级策略：写入遇 QuotaExceededError 时清理其他会话旧数据后重试一次。 */
function saveTabsToStorage(
  sessionId: string,
  tabs: AgentTab[],
  activeTabId: string | null,
  pipelineTabMap: Record<string, string>,
): void {
  try {
    trySaveTabs(sessionId, tabs, activeTabId, pipelineTabMap)
    return
  } catch (e) {
    if (!(e instanceof DOMException && e.name === 'QuotaExceededError')) {
      console.warn('[AgentTabStore] 保存标签状态失败', e)
      return
    }
  }

  try {
    cleanupExpiredSessionData(sessionId)
    trySaveTabs(sessionId, tabs, activeTabId, pipelineTabMap)
    return
  } catch {
    // 清理后仍然失败，放弃本次保存
  }

  console.warn('[AgentTabStore] 保存标签状态失败：localStorage 配额不足，已清理旧数据仍无法写入')
}

/** 从 localStorage 加载标签状态（标签 + pipeline 映射）。 tabMessages 字段不再读取（消息已迁 IndexedDB）。 */
function loadTabsFromStorage(
  sessionId: string,
): { tabs: AgentTab[]; activeTabId: string | null; pipelineTabMap: Record<string, string> } | null {
  try {
    const raw = localStorage.getItem(getStorageKey(sessionId))
    if (!raw) return null
    const data = JSON.parse(raw)
    // 24小时过期
    if (Date.now() - data.savedAt > 24 * 60 * 60 * 1000) {
      localStorage.removeItem(getStorageKey(sessionId))
      return null
    }
    return {
      tabs: data.tabs || [],
      activeTabId: data.activeTabId || null,
      pipelineTabMap: data.pipelineTabMap || {},
    }
  } catch (e) {
    console.warn('[AgentTabStore] 加载标签状态失败', e)
    return null
  }
}

/** Agent Tab 状态接口 */
/** Tab 表集合字段的裁剪视图（upsert/prune 纯函数只读写这四个键） */
interface TabCollectionFields {
  tabs: AgentTab[]
  activeTabId: string | null
  unreadCounts: Record<string, number>
  pipelineTabMap: Record<string, string>
}

/** upsert：同 id 合并更新，否则追加新 Tab（extra 供子 Tab 注入 canClose 等差异字段） */
function upsertTabInState(
  state: TabCollectionFields,
  tabData: Omit<AgentTab, 'messages'>,
  extra?: Partial<AgentTab>,
): Partial<Pick<TabCollectionFields, 'tabs' | 'unreadCounts'>> {
  const existingTab = state.tabs.find((t) => t.id === tabData.id)
  if (existingTab) {
    return {
      tabs: state.tabs.map((t) => (t.id === tabData.id ? { ...t, ...tabData } : t)),
    }
  }
  const newTab: AgentTab = { ...tabData, messages: [], ...extra }
  return {
    tabs: [...state.tabs, newTab],
    unreadCounts: {
      ...state.unreadCounts,
      [tabData.id]: 0,
    },
  }
}

/**
 * prune：按保留集裁剪 Tab，并连带清理未读/pipeline 映射、活跃位回落。
 *
 * 单签关闭与批量关签共用这一条裁剪通道（工作区标签栏同款语义），差异只在
 * 保留集怎么算——单签 = 全集减该签，批量 = `keepSetAfterBulkClose`。
 * 活跃位落在被关签上时回落主 Tab（无主 Tab 取首个，全空取 null）。
 */
function pruneTabsToKeep(
  state: TabCollectionFields,
  keepIds: ReadonlySet<string>,
): TabCollectionFields {
  const newTabs = state.tabs.filter((t) => keepIds.has(t.id))

  const newUnreadCounts = { ...state.unreadCounts }
  for (const tabId of Object.keys(newUnreadCounts)) {
    if (!keepIds.has(tabId)) delete newUnreadCounts[tabId]
  }

  // 清理指向已关签的 pipeline 映射
  const newPipelineTabMap = { ...state.pipelineTabMap }
  for (const [pid, tid] of Object.entries(newPipelineTabMap)) {
    if (!keepIds.has(tid)) delete newPipelineTabMap[pid]
  }

  let newActiveTabId = state.activeTabId
  if (!newActiveTabId || !keepIds.has(newActiveTabId)) {
    const mainTab = newTabs.find((t) => t.agentLevel === 1)
    newActiveTabId = mainTab?.id || newTabs[0]?.id || null
  }

  return {
    tabs: newTabs,
    activeTabId: newActiveTabId,
    unreadCounts: newUnreadCounts,
    pipelineTabMap: newPipelineTabMap,
  }
}

/** prune：移除单个 Tab（批量关签裁剪的单签特例） */
function pruneTabFromState(state: TabCollectionFields, tabId: string): TabCollectionFields {
  return pruneTabsToKeep(state, new Set(state.tabs.filter((t) => t.id !== tabId).map((t) => t.id)))
}

interface AgentTabState {
  /** Agent Tab 列表 */
  tabs: AgentTab[]
  /** 当前活跃 Tab ID */
  activeTabId: string | null
  /** 每个 Tab 的消息加载状态（防止并发重复加载） */
  tabMessagesLoading: Record<string, boolean>
  /** 每个 Tab 的未读消息计数(tabId -> count) */
  unreadCounts: Record<string, number>
  /** 当前会话 ID（用于持久化标识） */
  currentSessionId: string | null
  /** pipeline_id → tabId 映射（用于流式消息路由到对应 Tab） */
  pipelineTabMap: Record<string, string>

  /** 添加 Agent Tab */
  addTab: (tab: Omit<AgentTab, 'messages'>) => void
  /** 移除 Agent Tab */
  removeTab: (tabId: string) => void
  /** 拖拽换位：把 dragTabId 移到 targetTabId 当前位置（同层级内） */
  reorderTab: (dragTabId: string, targetTabId: string) => void
  /** 设置活跃 Tab */
  setActiveTab: (tabId: string) => void
  /** 更新 Tab 状态 */
  updateTabStatus: (tabId: string, status: AgentTab['status']) => void
  /** 更新 Tab 未读状态 */
  updateTabUnread: (tabId: string, hasUnread: boolean) => void
  /** 获取当前活跃 Tab 的消息 */
  getActiveTabMessages: () => Message[]
  /** 获取当前活跃 Tab */
  getActiveTab: () => AgentTab | null
  /** 清除 Tab 未读计数 */
  clearTabUnread: (tabId: string) => void
  /** 重置所有 Tabs（会话切换时使用） */
  resetAllTabs: () => void
  /** 初始化/切换会话标签（从 localStorage 恢复） */
  initSessionTabs: (sessionId: string) => void
  /** 保存当前标签状态到 localStorage */
  saveCurrentTabs: () => void
  /** 打开子 Tab */
  openSubTab: (tab: Omit<AgentTab, 'messages'>) => void
  /** 关闭 Tab（增强版，支持主 Tab 保护） */

  closeTab: (tabId: string) => void
  /** 关闭指定 Tab 外的其他标签（固定签与业务禁关签保留） */
  closeOtherTabs: (tabId: string) => void
  /** 关闭全部标签（固定签与业务禁关签保留） */
  closeAllTabs: () => void
  /** 切换固定态（固定签不受批量关签影响、无单签关闭入口） */
  togglePinTab: (tabId: string) => void
  /** 切换子 Tab（增强版，自动清除未读） */
  switchToTab: (tabId: string) => void
  /** 标记 Tab 完成 */
  markTabComplete: (tabId: string) => void
  /** 清除未读（别名） */
  clearUnread: (tabId: string) => void
  /** 更新 Tab 状态（别名） */
  updateTab: (tabId: string, updates: Partial<AgentTab>) => void
  /** 打开子 Agent Tab（统一接口） */
  openSubAgentTab: (params: {
    agentId: string
    agentName: string
    parentRecordId: string
    agentLevel?: 1 | 2 | 3
    taskId?: string
    status?: AgentTab['status']
    setActive?: boolean
    /** pipeline_id，用于后续流式消息路由到该子 Tab */
    pipelineId?: string
  }) => void
  /** 注册 pipeline_id → tabId 映射 */
  registerPipelineTab: (pipelineId: string, tabId: string) => void
  /** 根据 pipeline_id 查找对应的 tabId */
  getTabIdByPipeline: (pipelineId: string) => string | undefined
  /** 从后端 API 加载子 Tab 消息（持久化恢复） */
  loadTabMessages: (tabId: string, pipelineRunId?: string) => Promise<void>
}

/** 构建会话主标签（新会话/恢复补建共用，避免字面量复制漂移）。
 * 主标签名 = 主管道标题（2026-11-11 用户裁定：标签名只显示管道标题不显示
 * 会话标题；数据真值 = 注册表 run.title，ADR 2026-10-27-pipeline-title-field，
 * 内核出生/改名传播同源），主管道缺失或注册表无标题时回落 agent 名「灵汐」。
 * 静默解析（不走 getMainPipelineId 的 warn：缺数据是显示兜底不是异常）。 */
function resolveMainTabName(sessionId: string | null | undefined): string {
  if (!sessionId) return '灵汐'
  const mainPid = mainPipelineIdOf(readSessions().find((s) => s.id === sessionId) ?? {})
  return (mainPid && readPipelineRuns()[mainPid]?.title) || '灵汐'
}

function buildMainTab(
  sessionId: string,
  mainPipelineId: string | null,
  mainAgentId: ReturnType<typeof getMainAgentId>,
): AgentTab {
  const mainTabName = resolveMainTabName(sessionId)
  return {
    id: `main-${sessionId}`,
    agentId: mainAgentId,
    agentName: mainTabName,
    agentLevel: 1,
    taskId: undefined,
    parentRecordId: undefined,
    pipelineRunId: mainPipelineId || undefined,
    path: [mainTabName],
    status: 'running',
    hasUnread: false,
    canClose: false,
    messages: [],
  }
}

/**
 * 由持久化快照构建初始标签面：
 * - 恢复分支：主管道 pipelineRunId/agentId 以 session 提供的最新值为准；
 *   不变量——主标签（main-<sessionId>）缺失时补建（否则统一跳转会误判
 *   新会话而走"新建子标签"路径）。
 * - 新会话分支：只建主标签。
 */
function buildInitialTabs(
  sessionId: string,
  saved: { tabs: AgentTab[]; activeTabId: string | null } | null,
  mainPipelineId: string | null,
  mainAgentId: ReturnType<typeof getMainAgentId>,
): { tabs: AgentTab[]; activeTabId: string | null } {
  if (saved && saved.tabs.length > 0) {
    // 主标签名随主管道标题刷新：持久化的旧名在恢复时矫正到注册表当前标题
    // （与 buildMainTab 同一命名契约，resolveMainTabName）；主管道缺失或注册表
    // 无标题（缓存未就绪/存量无键）时保持持久化名——缺数据不是改名依据。
    const registryTitle = mainPipelineId ? readPipelineRuns()[mainPipelineId]?.title : undefined
    // 子 Tab 缺 pipelineRunId 时保持 undefined（不污染）
    let tabs = saved.tabs.map((tab) => {
      if (tab.agentLevel === 1) {
        // 权威主管道缺失（缓存未就绪/会话缓存陈旧）时保持持久化绑定——缺数据
        // 不是改绑依据（与 rebindMainTabToSession 同一不变量）。清空绑定会把
        // 「持久化有 pid」降级成「运行时空 Tab」，发送侧 pid 解析恒空（BUG-28
        // 恢复链断）；缓存就绪后每次激活由 rebindMainTabToSession 以权威矫正。
        return {
          ...tab,
          pipelineRunId: mainPipelineId ?? tab.pipelineRunId,
          agentId: mainAgentId,
          ...(registryTitle ? { agentName: registryTitle, path: [registryTitle] } : {}),
        }
      }
      return tab
    })
    if (!tabs.some((t) => t.agentLevel === 1)) {
      tabs = [buildMainTab(sessionId, mainPipelineId, mainAgentId), ...tabs]
    }
    // 悬空 activeTabId 回落：保存的活跃 Tab 已不在恢复面时回落主 Tab（缺失用
    // 首 Tab）——放任落空会让 initSessionTabs 跳过管道激活，activePipelineId
    // 残留上一会话值（跨会话消息桶错显）。
    const savedActive = tabs.find((t) => t.id === saved.activeTabId)
    const fallbackTab = tabs.find((t) => t.agentLevel === 1) ?? tabs[0]
    return { tabs, activeTabId: savedActive?.id ?? fallbackTab.id }
  }

  const mainTab = buildMainTab(sessionId, mainPipelineId, mainAgentId)
  return { tabs: [mainTab], activeTabId: mainTab.id }
}

/**
 * 激活即重绑：主 Tab（agentLevel===1）的 pipelineRunId/agentId 以 session 权威
 * 主管道为准，在每次激活主 Tab 时矫正残留值（如子任务/其他会话的管道 id）。
 * 残留绑定会让会话轮次事件落进不显示的桶（视图按 Tab 绑定取消息桶）、发送侧
 * 把残留 id 发给内核（触发「pipeline_id 不属于该 thread」告警）——重绑不只在
 * localStorage 恢复时做，每次激活都做。子 Tab 不参与重绑（子任务/管道查看走
 * sub-tab，不污染主 Tab）。
 *
 * 权威主管道缺失（会话无 active_pipeline_id / 会话缓存未就绪）时保持原绑定
 * 不动——缺数据不是改绑依据。返回是否发生了改绑；改绑同时按权威主管道激活
 * 管道（视图消息列表按 store.activePipelineId 取桶，须与 Tab 绑定一致），
 * 桶为空时补拉历史（与 closeTab 回落主 Tab 同款兜底）。
 */
function rebindMainTabToSession(mainTabId: string): boolean {
  const { currentSessionId, tabs, pipelineTabMap } = useAgentTabStore.getState()
  if (!currentSessionId) return false
  const mainTab = tabs.find((t) => t.id === mainTabId)
  if (!mainTab || mainTab.agentLevel !== 1) return false

  const mainPipelineId = getMainPipelineId(currentSessionId)
  if (!mainPipelineId) return false
  const mainAgentId = getMainAgentId(currentSessionId)
  if (mainTab.pipelineRunId === mainPipelineId && mainTab.agentId === mainAgentId) return false

  const stalePid = mainTab.pipelineRunId
  const nextPipelineTabMap = { ...pipelineTabMap }
  // 残留值对主 Tab 的映射摘除（该管道若属子任务，其映射应由对应子 Tab 持有）
  if (stalePid && nextPipelineTabMap[stalePid] === mainTab.id) {
    delete nextPipelineTabMap[stalePid]
  }
  nextPipelineTabMap[mainPipelineId] = mainTab.id

  useAgentTabStore.setState({
    tabs: tabs.map((t) =>
      t.id === mainTabId ? { ...t, pipelineRunId: mainPipelineId, agentId: mainAgentId } : t,
    ),
    pipelineTabMap: nextPipelineTabMap,
  })

  const pipelineStore = usePipelineMessageStore.getState()
  pipelineStore.activatePipeline(mainPipelineId)
  if (!pipelineStore.messagesByPipeline[mainPipelineId]?.length) {
    void pipelineStore.loadPipelineMessages(mainPipelineId, { threadId: currentSessionId })
  }
  return true
}

/**
 * 关签后活跃位结算（单签关闭与批量关签共用）：
 * 关签可能把活跃位落到主 Tab 上——此时按会话权威主管道重绑并激活（改绑时内部
 * 已激活 + 空桶补拉）；绑定本就正确时保持原激活语义，只补拉空桶。
 * 持久化与裁剪本身由各 action 负责，本函数只做「活跃位对齐」这一条不变量。
 */
function settleAfterTabClose(get: () => AgentTabState): void {
  const { currentSessionId, tabs, activeTabId } = get()
  get().saveCurrentTabs()
  if (!currentSessionId) return

  const mainTab = tabs.find((t) => t.agentLevel === 1)
  if (!mainTab || activeTabId !== mainTab.id) return

  if (rebindMainTabToSession(mainTab.id)) return

  const pipelineStore = usePipelineMessageStore.getState()
  const mainPipelineId = getMainPipelineId(currentSessionId)
  if (!mainPipelineId) return

  pipelineStore.activatePipeline(mainPipelineId)
  // 统一加载入口：仅当本地无消息时拉历史（mode='auto'，未初始化走全量）。
  // 不 await，保持 fire-and-forget 行为。
  if (!pipelineStore.messagesByPipeline[mainPipelineId]?.length) {
    void pipelineStore.loadPipelineMessages(mainPipelineId, { threadId: currentSessionId })
  }

  // FE-9：关签后保护面（打开标签集）变小 → 重新裁决常驻上限
  void evictUnusedPipelines()
}

/** Agent Tab Store */
export const useAgentTabStore = create<AgentTabState>((set, get) => ({
  tabs: [],
  activeTabId: null,
  tabMessagesLoading: {},
  unreadCounts: {},
  currentSessionId: null,
  pipelineTabMap: {},

  /** 初始化/切换会话标签（从 localStorage 恢复） 核心规则：activeTab.pipelineRunId 是加载管道的唯一依据；
   *  主 Tab 绑定以 session 权威主管道为准——恢复分支与后续每次激活（switchToTab/setActiveTab/closeTab 回落）都重绑。 */
  initSessionTabs: (sessionId) => {
    const saved = loadTabsFromStorage(sessionId)
    const mainPipelineId = getMainPipelineId(sessionId)
    const mainAgentId = getMainAgentId(sessionId)

    const { tabs, activeTabId } = buildInitialTabs(sessionId, saved, mainPipelineId, mainAgentId)

    // 从 tabs 重建 pipelineTabMap（保证一致性）
    const newPipelineTabMap: Record<string, string> = {}
    for (const tab of tabs) {
      if (tab.pipelineRunId) {
        newPipelineTabMap[tab.pipelineRunId] = tab.id
      }
    }

    set({
      currentSessionId: sessionId,
      tabs,
      activeTabId,
      tabMessagesLoading: {},
      unreadCounts: {},
      pipelineTabMap: newPipelineTabMap,
    })

    // 进入会话即落盘：新会话（createSession 直调本 action，无任何后续 Tab 动作
    // 触发保存）也立即持有 agent-tabs 持久化键——否则缓存故障窗口内没有
    // last-known-good 绑定可恢复（BUG-28 取证②：R66 会话无持久化键）。
    get().saveCurrentTabs()

    // 激活当前活跃 Tab 对应的管道；无可激活管道（活跃 Tab 无 pipelineRunId）时
    // 清空 activePipelineId——pipelineMessageStore 跨会话单例，残留上一会话值
    // 会让消息视图/WS 绑定落到旧会话管道（跨会话消息桶错显）。
    const pipelineStore = usePipelineMessageStore.getState()
    const activeTab = tabs.find((t) => t.id === activeTabId)
    if (activeTab?.pipelineRunId) {
      pipelineStore.activatePipeline(activeTab.pipelineRunId)
    } else {
      usePipelineMessageStore.setState({ activePipelineId: null })
    }

    // 子 Tab 懒加载：进会话时只注册 pipeline 元数据（无网络请求），
    // 不再 forEach 全量加载所有历史子 Tab 的消息。
    // 历史子 Tab 的消息在用户真正切换到该 Tab 时由 switchToTab/setActiveTab
    // 触发 loadTabMessages 加载（IndexedDB 有缓存时秒开，无缓存才发请求）。
    // 这样把进会话的并发消息请求从 N（历史累积的子 Tab 数）降到最多 1，
    // 避免会话切换瞬间打爆后端。
    tabs.forEach((tab) => {
      if (tab.agentLevel !== 1 && tab.pipelineRunId) {
        if (!pipelineStore.pipelines[tab.pipelineRunId]) {
          pipelineStore.registerPipeline({
            pipelineId: tab.pipelineRunId,
            sessionId,
            level: tab.agentLevel as 1 | 2 | 3,
            tabId: tab.id,
            agentName: tab.agentName,
            status: 'running',
            parentId: sessionId,
            unreadCount: 0,
          })
        }
      }
    })

    // 仅当前活跃的子 Tab 触发消息加载（主管道由 sessionListStore.setActiveSession 负责加载）
    if (activeTab && activeTab.agentLevel !== 1 && activeTab.pipelineRunId) {
      get().loadTabMessages(activeTab.id)
    }

    // 进会话落在对话 tab：按活跃管道 mode 自动弹出模式面板（无 mode/无声明零动作）
    autoOpenModePanel(activeTab?.pipelineRunId)

    // FE-9：会话打开 = 启动收敛时刻——本会话从未被使用的管道（含 rehydrate 进堆
    // 的历史管道）全部退场，堆内只剩打开标签所在管道与正在流式的管道
    void evictUnusedPipelines()
  },

  /** 保存当前标签状态到 localStorage（仅标签 + pipeline 映射）。 消息由 pipelineMessageStore 独立 persist，不在此缓存。 */
  saveCurrentTabs: () => {
    const { currentSessionId, tabs, activeTabId, pipelineTabMap } = get()
    if (!currentSessionId) return

    saveTabsToStorage(currentSessionId, tabs, activeTabId, pipelineTabMap)
  },

  /** 添加 Agent Tab */
  addTab: (tabData) => {
    set((state) => upsertTabInState(state, tabData))
    get().saveCurrentTabs()
  },

  /** 移除 Agent Tab */
  removeTab: (tabId) => {
    set((state) => pruneTabFromState(state, tabId))
    get().saveCurrentTabs()
  },
  // 拖拽换位：同层级标签内移动位置（主/子各自成组，不跨层）
  reorderTab: (dragTabId, targetTabId) => {
    if (dragTabId === targetTabId) return
    const from = get().tabs.findIndex((t) => t.id === dragTabId)
    const to = get().tabs.findIndex((t) => t.id === targetTabId)
    if (from === -1 || to === -1) return
    const tabs = [...get().tabs]
    const [moved] = tabs.splice(from, 1)
    tabs.splice(
      tabs.findIndex((t) => t.id === targetTabId),
      0,
      moved,
    )
    set({ tabs })
    get().saveCurrentTabs()
  },

  /** 设置活跃 Tab（子 Tab 时自动从后端加载消息） */
  setActiveTab: (tabId) => {
    // 激活即重绑：主 Tab 先以 session 权威主管道矫正残留绑定（与 switchToTab 同一不变量）
    const targetTab = get().tabs.find((t) => t.id === tabId)
    if (targetTab?.agentLevel === 1) {
      rebindMainTabToSession(tabId)
    }

    set({
      activeTabId: tabId,
    })

    get().clearTabUnread(tabId)
    get().saveCurrentTabs()

    // 子 Tab 切换时触发消息持久化加载
    const tab = get().tabs.find((t) => t.id === tabId)
    if (tab && tab.parentRecordId && tab.agentLevel !== 1) {
      get().loadTabMessages(tabId)
    }
  },

  /** 更新 Tab 状态 */
  updateTabStatus: (tabId, status) => {
    set((state) => ({
      tabs: state.tabs.map((t) => (t.id === tabId ? { ...t, status } : t)),
    }))
  },

  /** 更新 Tab 未读状态 */
  updateTabUnread: (tabId, hasUnread) => {
    set((state) => {
      const currentCount = state.unreadCounts[tabId] || 0
      const newCount = hasUnread ? currentCount + 1 : 0

      return {
        tabs: state.tabs.map((t) => (t.id === tabId ? { ...t, hasUnread } : t)),
        unreadCounts: {
          ...state.unreadCounts,
          [tabId]: newCount,
        },
      }
    })
  },

  /** 获取当前活跃 Tab 的消息 从 pipelineMessageStore 读取 */
  getActiveTabMessages: () => {
    const { activeTabId, tabs, currentSessionId } = get()
    if (!activeTabId || !currentSessionId) return []
    const tab = tabs.find((t) => t.id === activeTabId)
    if (!tab) return []
    const pipelineId = tab.pipelineRunId
    if (!pipelineId) return []
    return usePipelineMessageStore.getState().getMessages(pipelineId)
  },

  /** 获取当前活跃 Tab */
  getActiveTab: () => {
    const { tabs, activeTabId } = get()
    return tabs.find((t) => t.id === activeTabId) || null
  },

  /** 清除 Tab 未读计数 */
  clearTabUnread: (tabId) => {
    set({
      unreadCounts: {
        ...get().unreadCounts,
        [tabId]: 0,
      },
      tabs: get().tabs.map((t) => (t.id === tabId ? { ...t, hasUnread: false } : t)),
    })
  },

  /** 重置所有 Tabs（会话切换时使用） */
  resetAllTabs: () => {
    set({
      tabs: [],
      activeTabId: null,
      tabMessagesLoading: {},
      unreadCounts: {},
      pipelineTabMap: {},
    })
  },

  /** 打开子 Tab */
  openSubTab: (tabData) => {
    set((state) => upsertTabInState(state, tabData, { canClose: true }))
  },

  /** 关闭 Tab（增强版，支持主 Tab 保护，同时清理 pipeline 映射） */
  closeTab: (tabId) => {
    set((state) => {
      const tab = state.tabs.find((t) => t.id === tabId)
      if (!tab) {
        console.warn(`[AgentTabStore] Tab not found: ${tabId}`)
        return state
      }

      // 不可关签 = 业务禁关签（主对话签 canClose=false）∪ 固定签——判定单源
      // 与工作区标签栏同一份（utils/tabCloseSemantics）
      if (!isTabClosable(tab)) {
        console.warn(`[AgentTabStore] Tab not closable (pinned or protected): ${tabId}`)
        return state
      }

      return pruneTabFromState(state, tabId)
    })
    settleAfterTabClose(get)
  },

  /**
   * 批量关签：保留集 = 基准签 + 固定签 + 业务禁关签（主对话签），其余全关。
   * 判定与工作区标签栏同一单源（`keepSetAfterBulkClose`），只差"业务禁关签"
   * 在对话流侧由 canClose=false 表达。
   */
  closeOtherTabs: (tabId) => {
    set((state) => pruneTabsToKeep(state, keepSetAfterBulkClose(state.tabs, 'closeOther', tabId)))
    settleAfterTabClose(get)
  },

  /** 关闭全部标签：固定签与业务禁关签（主对话签）保留 */
  closeAllTabs: () => {
    set((state) => pruneTabsToKeep(state, keepSetAfterBulkClose(state.tabs, 'closeAll')))
    settleAfterTabClose(get)
  },

  /** 切换固定态（固定签：无单签关闭入口、不受批量关签影响） */
  togglePinTab: (tabId) => {
    set((state) => {
      const tab = state.tabs.find((t) => t.id === tabId)
      // 业务禁关签（主对话签）不参与固定——它本就不可关，固定无意义且会误导
      if (!tab || tab.canClose === false) return state
      return {
        tabs: state.tabs.map((t) => (t.id === tabId ? { ...t, isPinned: !t.isPinned } : t)),
      }
    })
    get().saveCurrentTabs()
  },

  /** 切换子 Tab（增强版，自动清除未读，激活对应管道） */
  switchToTab: (tabId) => {
    const { tabs, activeTabId: prevActiveTabId } = get()
    const tab = tabs.find((t) => t.id === tabId)

    if (!tab) {
      console.warn(`[AgentTabStore] Tab not found: ${tabId}`)
      return
    }

    // 激活即重绑：主 Tab 先以 session 权威主管道矫正残留绑定（含重复激活同一
    // 主 Tab 的场景——从子任务/管道视图返回主聊天的冻结恢复不依赖整页刷新）。
    // 重绑内部已按权威主管道激活管道，此后早退也保持视图与绑定一致。
    if (tab.agentLevel === 1) {
      rebindMainTabToSession(tabId)
    }

    if (prevActiveTabId === tabId) return

    const pipelineStore = usePipelineMessageStore.getState()
    // 重绑可能已更新主 Tab 绑定，取最新 Tab 值激活
    const effectivePipelineId = get().tabs.find((t) => t.id === tabId)?.pipelineRunId
    if (!effectivePipelineId) {
      console.error('[switchToTab] Tab 数据损坏：pipelineRunId 为空，中止切换: tabId=%s', tabId)
      return // 中止切换，避免用错误 pipelineId 路由
    }
    pipelineStore.activatePipeline(effectivePipelineId)

    set({ activeTabId: tabId })
    get().clearTabUnread(tabId)

    // 切换标签时主动从后端拉取最新消息状态
    // 确保后台管道在切标签期间产生的新消息能被显示
    get().loadTabMessages(tabId)

    // 持久化当前标签状态：刷新页面后恢复到当前激活标签（而非残留的其他标签）。
    get().saveCurrentTabs()

    // 进入对话 tab：按该管道 mode 自动弹出模式面板（无 mode/无声明零动作）
    autoOpenModePanel(effectivePipelineId)
  },

  /** 标记 Tab 完成 */
  markTabComplete: (tabId) => {
    set((state) => ({
      tabs: state.tabs.map((t) => (t.id === tabId ? { ...t, status: 'completed' } : t)),
    }))
  },

  /** 清除未读（别名） */
  clearUnread: (tabId) => {
    get().clearTabUnread(tabId)
  },

  /** 更新 Tab 状态（别名） */
  updateTab: (tabId, updates) => {
    set((state) => ({
      tabs: state.tabs.map((t) => (t.id === tabId ? { ...t, ...updates } : t)),
    }))
  },

  /** 打开子 Agent Tab（统一接口） */
  openSubAgentTab: (params) => {
    const {
      agentId,
      agentName,
      parentRecordId,
      agentLevel = 2,
      taskId,
      status = 'running',
      setActive = false,
      pipelineId,
    } = params

    const tabId = `sub-${parentRecordId}`

    set((state) => {
      // 面包屑首段 = 主管道标题（与 buildMainTab 同一命名契约，见
      // resolveMainTabName），主管道缺失/注册表无标题回落「灵汐」
      const mainTabName = resolveMainTabName(state.currentSessionId)
      const path = [mainTabName, agentName]
      const existingTab = state.tabs.find((t) => t.id === tabId)

      if (existingTab) {
        const oldPipelineId = existingTab.pipelineRunId
        const updatedTab: AgentTab = {
          ...existingTab,
          status,
          pipelineRunId: pipelineId || existingTab.pipelineRunId,
          agentName: agentName || existingTab.agentName,
          taskId: taskId || existingTab.taskId,
          agentLevel: agentLevel || existingTab.agentLevel,
        }
        const tabsUpdate = state.tabs.map((t) => (t.id === tabId ? updatedTab : t))
        const mapUpdate = { ...state.pipelineTabMap }
        if (pipelineId) {
          mapUpdate[pipelineId] = tabId
        }
        if (oldPipelineId && oldPipelineId !== pipelineId && mapUpdate[oldPipelineId] === tabId) {
          delete mapUpdate[oldPipelineId]
        }
        return {
          tabs: tabsUpdate,
          pipelineTabMap: mapUpdate,
        }
      }

      const newTab: AgentTab = {
        id: tabId,
        agentId,
        agentName,
        agentLevel,
        taskId,
        parentRecordId,
        pipelineRunId: pipelineId,
        path,
        status,
        hasUnread: false,
        canClose: agentLevel !== 1,
        messages: [],
      }

      return {
        tabs: [...state.tabs, newTab],
        unreadCounts: {
          ...state.unreadCounts,
          [tabId]: 0,
        },
      }
    })
    get().saveCurrentTabs()

    if (pipelineId) {
      get().registerPipelineTab(pipelineId, tabId)
      const pipelineStore = usePipelineMessageStore.getState()
      if (!pipelineStore.pipelines[pipelineId]) {
        pipelineStore.registerPipeline({
          pipelineId,
          sessionId: get().currentSessionId || '',
          level: agentLevel,
          tabId,
          agentName,
          status: 'running',
          parentId: get().currentSessionId || '',
          unreadCount: 0,
        })
      }
    }

    if (setActive) {
      // [来源: docs/decisions/2026-08-21-message-idempotency-contract.md]：
      // pipelineId 缺失时不再拿 tabId 顶替激活（幽灵管道键，
      // 事件路由写进无人订阅的桶）。缺管道 ID 的 Tab 只切 activeTabId，
      // 管道待 sub_agent_created 事件下发 pipeline_id 后再激活。
      if (pipelineId) {
        usePipelineMessageStore.getState().activatePipeline(pipelineId)
      }
      set({ activeTabId: tabId })
      // 跳入管道对话（任务管理/跨会话定位）：按该管道 mode 自动弹出模式面板
      autoOpenModePanel(pipelineId)
    }
  },

  /** 注册 pipeline_id → tabId 映射（注册后自动持久化） */
  registerPipelineTab: (pipelineId, tabId) => {
    set((state) => ({
      pipelineTabMap: {
        ...state.pipelineTabMap,
        [pipelineId]: tabId,
      },
    }))
    get().saveCurrentTabs()
  },

  /** 根据 pipeline_id 查找对应的 tabId */
  getTabIdByPipeline: (pipelineId) => {
    return get().pipelineTabMap[pipelineId]
  },

  /** 从后端 API 加载子 Tab 消息（持久化恢复）统一走 loadPipelineMessages / pipelineStore.fetchMessages（含并发防重与 404 静默） */
  loadTabMessages: async (tabId, pipelineRunId) => {
    const state = get()

    // 防止并发加载
    if (state.tabMessagesLoading[tabId]) return

    const tab = state.tabs.find((t) => t.id === tabId)
    if (!tab || !state.currentSessionId) return

    const effectivePipelineId = pipelineRunId || tab.pipelineRunId
    if (!effectivePipelineId) {
      console.error('[loadTabMessages] Tab 数据损坏：pipelineRunId 为空，跳过加载: tabId=%s', tabId)
      return
    }

    set((s) => ({
      tabMessagesLoading: { ...s.tabMessagesLoading, [tabId]: true },
    }))

    try {
      const pipelineStore = usePipelineMessageStore.getState()
      if (!pipelineStore.pipelines[effectivePipelineId]) {
        pipelineStore.registerPipeline({
          pipelineId: effectivePipelineId,
          sessionId: state.currentSessionId,
          level: (tab.agentLevel as 1 | 2 | 3) || 2,
          tabId,
          agentName: tab.agentName,
          status: 'running',
          parentId: state.currentSessionId,
          unreadCount: 0,
        })
      }

      // 统一加载入口：流式保护 + 双游标决策收敛到 loadPipelineMessages，
      // 子 Tab 切换也享受增量补漏（mode='auto'），与主会话切换行为一致。
      const result = await pipelineStore.loadPipelineMessages(effectivePipelineId, {
        threadId: state.currentSessionId,
      })
      if (!result.ok) {
        const error = result.error as unknown
        // 404 = 子Tab消息暂不可用（子管道未建/竞态窗口），机器码判定见 client.ts
        if (isNotFoundError(error)) {
          tabLogger.debug(
            `[AgentTabStore.loadTabMessages] 子Tab消息暂不可用 (404) | tabId: ${tabId}`,
          )
        } else {
          console.error('[AgentTabStore.loadTabMessages] 加载子Tab消息失败:', error)
        }
      }

      if (get().activeTabId === tabId) {
        pipelineStore.activatePipeline(effectivePipelineId)
      }

      get().saveCurrentTabs()
    } finally {
      set((s) => ({
        tabMessagesLoading: { ...s.tabMessagesLoading, [tabId]: false },
      }))
    }
  },
}))

// FE-9：打开中的标签所在管道不逐出（AC-3 保护提供方）。标签是用户可见工作集，
// 逐出裁决只对「没有标签显示」的后台驻留生效；单槽注册，测试可覆写。
registerProtectedPidsProvider(() => {
  const pids = new Set<string>()
  for (const tab of useAgentTabStore.getState().tabs) {
    if (tab.pipelineRunId) pids.add(tab.pipelineRunId)
  }
  return pids
})
