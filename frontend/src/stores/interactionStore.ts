/**
 * Interaction Store
 *
 * 管理人类交互请求的状态。纯状态层，不涉及通信或 UI。
 */

import { create } from 'zustand'

/**
 * 交互优先级权重映射
 * 数值越大优先级越高，用于排序计算
 */
const PRIORITY_WEIGHT: Record<string, number> = {
  critical: 4,
  high: 3,
  normal: 2,
  low: 1,
}

/** 交互选项 */
export interface InteractionOption {
  id: string
  label: string
  description?: string
}

/**
 * 判断卡产物项（FP-INTERACT AC-4/AC-7）：产物本身即入口，点击直点打开。
 * kind：file/code（查看器或文件 Tab）/link/page（浏览器或内嵌）/app（运行实例）
 * /screenshot（降级档——reason 必带，呈现「跑不起来」的原因，AC-7）。
 */
export interface JudgmentArtifact {
  kind: 'file' | 'code' | 'link' | 'page' | 'app' | 'screenshot'
  label?: string
  target: string
  /** AC-7：产物跑不起来时写明原因（缺依赖/构建失败等），判断依据之一 */
  reason?: string
}

/** 待处理交互 */
export interface PendingInteraction {
  requestId: string
  mode: 'choice' | 'conversation' | 'notification'
  title: string
  description: string
  threadId: string
  tabId: string
  agentId: string
  /** 交互来源 Agent 层级（后端 agent_level 大写形式，如 L1/L2/L3） */
  agentLevel?: string
  /** 发起 Agent 显示名（后端权威；缺省由 interactionOrigin 缓存解析） */
  agentName?: string
  /** pipeline_id，用于流式消息路由到对应子 Tab */
  pipelineId?: string
  /** 选择模式的选项 */
  options?: InteractionOption[]
  /** 对话模式的开场消息 */
  initialMessage?: string
  /** 快捷回复建议 */
  suggestions?: string[]
  /** 优先级 */
  priority?: 'low' | 'normal' | 'high' | 'critical'
  /** 通知模式的进度百分比 (0-100) */
  progress?: number
  /** 等待上限秒数（后端已收敛的 timeout_seconds）；有值时审批卡显示倒计时（BUG-14） */
  timeoutSeconds?: number
  /** 后端创建时刻（ISO）；倒计时起点 */
  createdAt?: string
  /** 后端超时前提醒已送达（interaction_timeout_reminder，P-20）：审批卡切提醒态 */
  timeoutReminded?: boolean
  timestamp: string
  status: 'pending' | 'responded' | 'navigated' | 'dismissed' | 'entered'
  /** 审批请求 ID（仅 conversation 模式下审批场景有值） */
  reviewRequestId?: string
  /** 关联制品 ID 列表（仅审批场景有值） */
  artifactIds?: string[]
  /** 判断卡产物项（FP-INTERACT AC-4/AC-7，直点入口） */
  artifacts?: JudgmentArtifact[]
  /** 判定条件原文（判断页第二区，FP-INTERACT AC-2/AC-3） */
  judgmentCriteria?: string
  /** 所属会话 ID */
  sessionId?: string
}

interface InteractionState {
  /** 待处理交互列表 */
  pendingInteractions: PendingInteraction[]
  /** 全局浮层中打开的交互请求 ID */
  globalOpenRequestId: string | null
  /** 全局浮层是否最小化 */
  isMinimized: boolean

  /** 添加待处理交互 */
  addInteraction: (data: Omit<PendingInteraction, 'status'>) => void
  /** 标记已响应 */
  markResponded: (requestId: string) => void
  /** 标记已跳转到子标签 */
  markNavigated: (requestId: string) => void
  /** 取消/忽略（物理移除——回复后清理链用；用户关闭未决卡走 hideInteraction） */
  dismissInteraction: (requestId: string) => void
  /** 折叠未决交互卡（FP-INTERACT AC-5 未决策可重看）：置 dismissed 留在列表，
   *  产物入口与需求文案不丢，可随时重开；回复后才从列表取消 */
  hideInteraction: (requestId: string) => void
  /** 重开已折叠的未决交互（FP-INTERACT AC-5 未决策可重看）：dismissed 未决条目
   *  恢复 pending 展示形态——产物入口与需求文案与首次呈现一致 */
  reopenInteraction: (requestId: string) => void
  /** 标记用户已进入对话（管道挂起等待用户输入） */
  markEntered: (requestId: string) => void
  /** 标记后端超时前提醒已送达（interaction_timeout_reminder，P-20）：卡片切提醒态 */
  markTimeoutReminded: (requestId: string) => void
  /** 按 pipelineId 获取未决 conversation 交互（用户发消息即解除，2026-09-02 裁定） */
  getPendingConversationsForPipeline: (pipelineId: string) => PendingInteraction[]
  /** 打开全局交互浮层 */
  setGlobalOpenRequestId: (id: string | null) => void
  /** 切换最小化状态 */
  toggleMinimized: () => void
  /** 设置最小化状态 */
  setMinimized: (minimized: boolean) => void
}

export const useInteractionStore = create<InteractionState>()((set, get) => ({
  pendingInteractions: [],
  globalOpenRequestId: null,
  isMinimized: false,

  addInteraction: (data) => {
    set((state) => {
      const existing = state.pendingInteractions.find(
        (i) => i.requestId === data.requestId,
      )
      if (existing) return state

      /** 将新交互插入列表后按优先级权重降序排列，相同优先级按时间升序排列 */
      const updated = [
        ...state.pendingInteractions,
        { ...data, status: 'pending' as const },
      ]
      updated.sort((a, b) => {
        const weightDiff =
          (PRIORITY_WEIGHT[b.priority ?? 'normal'] ?? 2) -
          (PRIORITY_WEIGHT[a.priority ?? 'normal'] ?? 2)
        if (weightDiff !== 0) return weightDiff
        return new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime()
      })

      return { pendingInteractions: updated }
    })
  },

  markResponded: (requestId) => {
    set((state) => {
      const existing = state.pendingInteractions.find((i) => i.requestId === requestId)
      if (!existing || existing.status === 'responded') return state

      return {
        pendingInteractions: state.pendingInteractions.map((i) =>
          i.requestId === requestId ? { ...i, status: 'responded' as const } : i,
        ),
      }
    })
  },

  markNavigated: (requestId) => {
    set((state) => {
      const existing = state.pendingInteractions.find((i) => i.requestId === requestId)
      if (!existing || existing.status === 'navigated') return state

      return {
        pendingInteractions: state.pendingInteractions.map((i) =>
          i.requestId === requestId ? { ...i, status: 'navigated' as const } : i,
        ),
      }
    })
  },

  dismissInteraction: (requestId) => {
    set((state) => {
      const exists = state.pendingInteractions.some((i) => i.requestId === requestId)
      if (!exists) return state

      return {
        pendingInteractions: state.pendingInteractions.filter(
          (i) => i.requestId !== requestId,
        ),
      }
    })
  },

  /** 折叠未决交互卡（AC-5）：仅 pending 态可折——已回复/已跳转条目由清理链
   *  物理移除，不在此重复置态。dismissed 未决条目保留在列表中，重新打开
   *  （重看入口）即恢复 pending 展示形态。 */
  hideInteraction: (requestId) => {
    set((state) => {
      const existing = state.pendingInteractions.find((i) => i.requestId === requestId)
      if (!existing || existing.status !== 'pending') return state

      return {
        pendingInteractions: state.pendingInteractions.map((i) =>
          i.requestId === requestId ? { ...i, status: 'dismissed' as const } : i,
        ),
      }
    })
  },

  /** 重开已折叠的未决交互（AC-5）：仅 dismissed 态可重开（幂等）——状态回
   *  pending，材料（需求文案/产物入口/选项）原样保留，与首次呈现一致。 */
  reopenInteraction: (requestId) => {
    set((state) => {
      const existing = state.pendingInteractions.find((i) => i.requestId === requestId)
      if (!existing || existing.status !== 'dismissed') return state

      return {
        pendingInteractions: state.pendingInteractions.map((i) =>
          i.requestId === requestId ? { ...i, status: 'pending' as const } : i,
        ),
      }
    })
  },

  markEntered: (requestId) => {
    set((state) => {
      const existing = state.pendingInteractions.find((i) => i.requestId === requestId)
      if (!existing || existing.status === 'entered') return state

      return {
        pendingInteractions: state.pendingInteractions.map((i) =>
          i.requestId === requestId ? { ...i, status: 'entered' as const } : i,
        ),
      }
    })
  },

  /** 超时提醒单点置位（幂等）：仅 pending 卡生效——后端每请求只提醒一次，
   *  WS 重连重放同帧由 !timeoutReminded 守卫吞掉（已提醒不重渲染提醒态） */
  markTimeoutReminded: (requestId) => {
    set((state) => ({
      pendingInteractions: state.pendingInteractions.map((i) =>
        i.requestId === requestId && i.status === 'pending' && !i.timeoutReminded
          ? { ...i, timeoutReminded: true }
          : i,
      ),
    }))
  },

  /** 按 pipelineId 获取未决 conversation 交互（用户发消息即解除）
   *
   * 2026-09-02 裁定：对交互工具，用户发送消息本身即一次响应——解除挂起、
   * 工具返回空回复、消息继续推进。覆盖 pending（未点进入对话）与 entered
   * 两态；choice 模式需用户显式选选项，不自动解除；notification 不阻塞。
   * 归属规则：pipelineId 精确命中，缺失时 threadId 兼容（旧命名空间）。
   * 用户发消息 == 明确交互意图，同管道多条全部返回（逐一解除，不做歧义豁免）。
   */
  getPendingConversationsForPipeline: (pipelineId) => {
    return get().pendingInteractions.filter(
      (i) =>
        (i.status === 'pending' || i.status === 'entered') &&
        i.mode === 'conversation' &&
        (i.pipelineId === pipelineId || (!i.pipelineId && i.threadId === pipelineId)),
    )
  },

  setGlobalOpenRequestId: (id) => {
    set({ globalOpenRequestId: id })
  },

  toggleMinimized: () => {
    set((state) => ({ isMinimized: !state.isMinimized }))
  },

  setMinimized: (minimized) => {
    set({ isMinimized: minimized })
  },
}))
