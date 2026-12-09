/**
 * UI 状态管理 Store
 *
 * 管理非主题相关的 UI 状态（侧边栏、审批对话框等）
 * 主题管理已移至 themeStore
 */

import { create } from 'zustand'
import { uiStorage } from '@/utils/storage'
import type { ApprovalRequest } from '@/types/models'

/**
 * 从 localStorage 读取初始折叠状态，读取失败时回退为默认值
 */
function loadCollapsedState(getter: () => boolean | null, fallback: boolean): boolean {
  try {
    const stored = getter()
    return stored !== null ? stored : fallback
  } catch {
    return fallback
  }
}

/**
 * 从 localStorage 读取工作区面板宽度比例，非法或未设置时回退 null（表示用默认比例）
 */
function loadWorkspacePanelRatio(): number | null {
  try {
    return uiStorage.getWorkspacePanelRatio()
  } catch {
    return null
  }
}

/**
 * UI 状态接口
 */
interface UIState {
  /** 侧边栏是否折叠 */
  sidebarCollapsed: boolean
  /** 审批对话框数据 */
  approvalDialog: ApprovalRequest | null
  /** 任务状态面板是否折叠 */
  taskPanelCollapsed: boolean
  /** 工作区面板是否折叠 */
  workspaceCollapsed: boolean
  /** 工作区面板宽度比例（0~1，相对 chat+workspace）；null 表示用默认比例 */
  workspacePanelRatio: number | null
  /** 侧边栏宽度比例（0~1，相对主内容区）；null 表示用默认比例 */
  sidebarRatio: number | null
  /** 消息搜索关键词（Sidebar 与 ChatContainer 共享） */
  messageSearchQuery: string
  /** 侧边栏当前视图（'sessions' | 'tasks' | 插件页 id；Sidebar 高亮与 uiBridge 快照同源） */
  sidebarActiveView: string
  /** 审批分组列表入口态（GlobalInteractionOverlay 控制栏按钮写入；SchemaFullscreenHost 读取——
   *  true 时列表浮层可在队列空时渲染空态，卡片正常态让位为徽标防 z 序遮盖） */
  approvalListOpen: boolean
  /** 工作区全屏（侧栏/聊天让位隐藏、工作区独占；FiveSpaceLayout 渲染）。
   *  入口两处：面板标题栏全屏钮、webview 桥 workspace.fullscreen（插件页面
   *  进入游玩态时请求全屏，如酒馆玩法页开新局/进局）。会话 UI 态不持久化。 */
  workspaceFullscreen: boolean
  /** 移动端工作区全屏覆盖层开关（FiveSpaceLayout 渲染；opener 移动端开面板时点亮） */
  mobileWorkspaceOpen: boolean
  /** 待定位消息（Sidebar 消息命中点击 → MessageList 定位消费；一次性，目标管道激活时消费） */
  messageJump: MessageJumpTarget | null
}

/** 消息跳转目标：pipelineId 用于匹配激活管道（未激活不消费），sequence 是消息定位键 */
export interface MessageJumpTarget {
  pipelineId: string
  sequence: number
}

interface UIActions {
  /** 切换侧边栏 */
  toggleSidebar: () => void
  /** 设置侧边栏状态 */
  setSidebarCollapsed: (collapsed: boolean) => void
  /** 设置移动端工作区覆盖层开关 */
  setMobileWorkspaceOpen: (open: boolean) => void
  /** 显示审批对话框 */
  showApprovalDialog: (approval: ApprovalRequest) => void
  /** 隐藏审批对话框 */
  hideApprovalDialog: () => void
  /** 切换任务状态面板 */
  toggleTaskPanel: () => void
  /** 设置任务状态面板状态 */
  setTaskPanelCollapsed: (collapsed: boolean) => void
  /** 切换工作区面板 */
  toggleWorkspace: () => void
  /** 设置工作区面板状态 */
  setWorkspaceCollapsed: (collapsed: boolean) => void
  /** 设置工作区全屏（webview 桥 workspace.fullscreen 与面板全屏钮共用） */
  setWorkspaceFullscreen: (fullscreen: boolean) => void
  /** 设置工作区面板宽度比例（null 表示用默认比例） */
  setWorkspacePanelRatio: (ratio: number | null) => void
  /** 设置侧边栏宽度比例（null 表示用默认比例） */
  setSidebarRatio: (ratio: number | null) => void
  /** 设置消息搜索关键词 */
  setMessageSearchQuery: (query: string) => void
  /** 设置侧边栏当前视图（Sidebar 点击写入；uiBridge 上报同源读取） */
  setSidebarActiveView: (view: string) => void
  /** 设置待定位消息目标（Sidebar 消息命中点击写入，MessageList 定位后消费清除） */
  setMessageJump: (target: MessageJumpTarget | null) => void
  /** 设置审批分组列表入口态（GlobalInteractionOverlay 入口按钮/全屏退出共用） */
  setApprovalListOpen: (open: boolean) => void
}

/**
 * UI Store
 *
 * 折叠状态在 store 创建时直接从 localStorage 读取初始值，
 * 无需依赖外部调用 initializeUI()。
 */
export const useUIStore = create<UIState & UIActions>((set) => ({
  sidebarCollapsed: loadCollapsedState(uiStorage.getSidebarCollapsed, false),
  approvalDialog: null,
    approvalListOpen: false,
  taskPanelCollapsed: loadCollapsedState(uiStorage.getTaskPanelCollapsed, false),
  workspaceCollapsed: loadCollapsedState(uiStorage.getWorkspaceCollapsed, false),
  workspacePanelRatio: loadWorkspacePanelRatio(),
  sidebarRatio: (() => {
    try {
      return uiStorage.getSidebarRatio()
    } catch {
      return null
    }
  })(),
  messageSearchQuery: '',
  sidebarActiveView: 'sessions',
  workspaceFullscreen: false,
  mobileWorkspaceOpen: false,
  messageJump: null,

  /**
   * 切换侧边栏折叠状态
   */
  toggleSidebar: () => {
    set((state) => {
      const newCollapsed = !state.sidebarCollapsed
      uiStorage.setSidebarCollapsed(newCollapsed)
      return { sidebarCollapsed: newCollapsed }
    })
  },

  /**
   * 设置侧边栏状态
   */
  setSidebarCollapsed: (collapsed: boolean) => {
    uiStorage.setSidebarCollapsed(collapsed)
    set({ sidebarCollapsed: collapsed })
  },

  setMobileWorkspaceOpen: (open: boolean) => {
    set({ mobileWorkspaceOpen: open })
  },

  /**
   * 显示审批对话框
   */
  showApprovalDialog: (approval: ApprovalRequest) => {
    set({ approvalDialog: approval })
  },

  /**
   * 隐藏审批对话框
   */
  hideApprovalDialog: () => {
    set({ approvalDialog: null })
  },

  /**
   * 切换任务状态面板折叠状态
   */
  toggleTaskPanel: () => {
    set((state) => {
      const newCollapsed = !state.taskPanelCollapsed
      uiStorage.setTaskPanelCollapsed(newCollapsed)
      return { taskPanelCollapsed: newCollapsed }
    })
  },
  /**
   * 设置任务状态面板状态
   */
  setTaskPanelCollapsed: (collapsed: boolean) => {
    uiStorage.setTaskPanelCollapsed(collapsed)
    set({ taskPanelCollapsed: collapsed })
  },
  /**
   * 切换工作区面板折叠状态
   */
  toggleWorkspace: () => {
    set((state) => {
      const newCollapsed = !state.workspaceCollapsed
      uiStorage.setWorkspaceCollapsed(newCollapsed)
      return { workspaceCollapsed: newCollapsed }
    })
  },
  /**
   * 设置工作区面板状态
   */
  setWorkspaceCollapsed: (collapsed: boolean) => {
    uiStorage.setWorkspaceCollapsed(collapsed)
    set({ workspaceCollapsed: collapsed })
  },
  setWorkspaceFullscreen: (fullscreen: boolean) => {
    set({ workspaceFullscreen: fullscreen })
  },
  /**
   * 设置工作区面板宽度比例（null 表示清除记忆，回退默认比例）
   */
  setWorkspacePanelRatio: (ratio: number | null) => {
    if (ratio === null) {
      uiStorage.setWorkspacePanelRatio(undefined)
    } else {
      uiStorage.setWorkspacePanelRatio(ratio)
    }
    set({ workspacePanelRatio: ratio })
  },
  setSidebarRatio: (ratio: number | null) => {
    if (ratio === null) {
      uiStorage.setSidebarRatio(undefined)
    } else {
      uiStorage.setSidebarRatio(ratio)
    }
    set({ sidebarRatio: ratio })
  },
  setMessageSearchQuery: (query: string) => {
    set({ messageSearchQuery: query })
  },
  setSidebarActiveView: (view: string) => {
    set({ sidebarActiveView: view })
  },
  setMessageJump: (target: MessageJumpTarget | null) => {
    set({ messageJump: target })
  },
  setApprovalListOpen: (open) => {
    set({ approvalListOpen: open })
  },
}))
