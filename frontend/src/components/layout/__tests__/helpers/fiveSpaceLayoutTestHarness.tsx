/**
 * FiveSpaceLayout 兄弟测试共用基建（gaps / residual 曾逐字复制的注册与复位面）。
 *
 * 本文件 import 被测组件与 store，供测试文件**静态导入**使用；
 * 不得在 vi.mock 工厂内动态 import 本文件（会因被测模块图反引被 mock 模块
 * 死锁）——工厂替身见 fiveSpaceTestMocks.tsx。
 *
 * 承载：跨用例 store 复位、Tab 播种、widget / fileEditor 注册与统一清理；
 * ResizeObserver 桩 / 视口宽度 / renderLayout 复用家族既有 fiveSpaceTestUtils。
 */
import { widgetRegistry } from '@/services/schema/WidgetRegistry'
import { registerFileEditor, removeFileEditorData } from '@/stores/fileEditorRegistry'
import { useLayoutModeStore } from '@/stores/layoutModeStore'
import { useNotificationStore } from '@/stores/notificationStore'
import { useSessionStore } from '@/stores/sessionStore'
import { useUIStore } from '@/stores/uiStore'
import type { WorkspaceTab } from '@/types/layout'
import type { ReactNode } from 'react'

export { ResizeObserverStub, setViewportWidth, renderLayout } from './fiveSpaceTestUtils'

/** 跨用例全局态复位（store 为文件内单例，逐用例复位防写入泄漏） */
export function resetStores() {
  useLayoutModeStore.setState({
    workspaceTabs: [],
    floatingWindows: [],
    fullscreenActive: false,
    fullscreenTitle: null,
    fullscreenContent: null,
    workspaceDataVersion: 0,
    connectionStatus: {
      state: 'connected',
      latencyMs: 5,
      reconnectAttempt: 0,
      lastConnectedAt: null,
      queuedMessages: 0,
    },
    pendingInteractions: [],
  })
  useUIStore.setState({
    sidebarCollapsed: false,
    workspaceCollapsed: false,
    // 工作区全屏/移动端开启入 uiStore 后为跨用例全局态（原组件 useState 随卸载
    // 即逝）：逐用例复位，防全屏钮用例的写入泄漏
    workspaceFullscreen: false,
    mobileWorkspaceOpen: false,
    sidebarRatio: null,
    workspacePanelRatio: null,
  })
  useNotificationStore.setState({ notifications: [] })
  // 会话单例跨用例复位（工作区「只看当前会话」过滤依赖 activeSessionId）
  useSessionStore.setState({ activeSessionId: null })
}

/** 播种一个工作区 Tab（isActive 缺省 true），返回完整 Tab 供用例续用 */
export function seedTab(tab: Partial<WorkspaceTab> & { id: string }): WorkspaceTab {
  const full: WorkspaceTab = {
    title: tab.id,
    moduleId: '__dynamic__',
    isActive: true,
    isPinned: false,
    ...tab,
  }
  useLayoutModeStore.setState({ workspaceTabs: [full], visitedTabIds: [full.id] })
  return full
}

// widget 注册表测试桩：记录已注册 type，测试后统一注销
const registeredWidgetTypes: string[] = []

export function registerTestWidget(type: string, body: (props: Record<string, unknown>) => ReactNode) {
  widgetRegistry.register(type, (props) => <>{body(props)}</>, {
    supportedSpaces: ['workspace'],
  })
  registeredWidgetTypes.push(type)
}

export function cleanupRegisteredWidgets() {
  registeredWidgetTypes.splice(0).forEach((t) => widgetRegistry.unregister(t))
}

// fileEditorRegistry 注册过的 tabId（测试后清理，防跨用例泄漏）
const registeredEditorTabIds: string[] = []

export function registerEditorData(tabId: string, data: Parameters<typeof registerFileEditor>[1]) {
  registerFileEditor(tabId, data)
  if (!registeredEditorTabIds.includes(tabId)) registeredEditorTabIds.push(tabId)
}

/** 登记非经 registerEditorData 产生的 editor tabId（组件运行时开档），测试后一并清理 */
export function trackEditorTabId(tabId: string) {
  if (!registeredEditorTabIds.includes(tabId)) registeredEditorTabIds.push(tabId)
}

export function cleanupRegisteredEditorData() {
  registeredEditorTabIds.splice(0).forEach((id) => removeFileEditorData(id))
}
