/**
 * 文件容器级引用/评审浮条。
 *
 * 任何编辑器/预览器放进本容器即自动具备选中弹浮条能力，编辑器零感知浮条的存在。
 *
 * 机制/策略分离（控制反转，协议见 ./useFileCitationEnhancer）：
 *  - 容器（本组件）提供机制：容器级 mouseup 选区检测（事件委托）→ CitationFloatBar
 *    渲染（fixed 视口坐标 + portal，独立于内容容器子树以避免 portal 合成事件冒泡）→
 *    动作入列（addCitation，draftKey 与 ChatContainer 接线一致）；
 *  - 编辑器可选注册 enhancer 贡献 title/excerpt 增强（如 CodeEditor 的行号回算
 *    依赖组件内 localContent）——enhancer 在 mouseup 捕获选区时同步调用，只增强
 *    引用条目的元信息；注销或返回 null 即回落默认快照。
 *
 * 豁免：可编辑元素（textarea/input/contenteditable）内的选区不弹——编辑态保持
 * 浏览器原生选择/复制语义（由 utils/editableTarget 统一判定）。
 * 已知边界：iframe 类预览（HtmlPreviewWidget srcDoc、DocumentViewer iframe）内容选区
 * 发生在子文档，父容器事件委托不可达。
 */

import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { CitationFloatBar } from '@/components/chat/CitationFloatBar'
import {
  extractSelectionSnapshot,
  useCitationBarCloseGuards,
  type CitationBarSnapshot,
} from '@/components/chat/hooks/useBubbleCitationBar'
import { useSelectionChangeTrigger } from '@/components/chat/hooks/useSelectionChangeTrigger'
import {
  FileCitationEnhancerRegistryContext,
  type FileCitationEnhancement,
  type FileCitationEnhancer,
  type FileCitationEnhancerRegistry,
} from '@/components/workspace/useFileCitationEnhancer'
import { useAgentTabStore } from '@/stores/agentTabStore'
import { useChatInputStore } from '@/stores/chatInputStore'
import { useSessionStore } from '@/stores/sessionStore'
import { classifyCitationKind } from '@/utils/citationKind'
import { isEditableEventTarget } from '@/utils/editableTarget'

/** 取注册表中的活跃 enhancer（多编辑器同容器实际只有一个激活；注册序第一个生效） */
function firstActiveEnhancer(
  registry: FileCitationEnhancerRegistry,
): FileCitationEnhancer | null {
  for (const enhancer of registry.values()) {
    return enhancer
  }
  return null
}

/** 容器浮条状态：选区快照 + enhancer 增强产物（弹出时定格） */
interface ContainerBarState {
  snapshot: CitationBarSnapshot
  enhanced: FileCitationEnhancement | null
}

export interface FileCitationContainerProps {
  /** 文件坐标：默认引用条目的 kind（classifyCitationKind）与 title（无增强时） */
  filePath: string
  /** 任意编辑器/预览器内容——放进即自动具备浮条，组件零感知 */
  children: ReactNode
}

/**
 * 文件容器级引用/评审浮条容器：包裹任意编辑器/预览器，统一提供
 * 选区检测 + CitationFloatBar 渲染 + 引用/评审入列。
 * 布局契约：h-full 透明包裹（编辑器普遍假设自身被置于 h-full 容器）。
 */
export function FileCitationContainer({ filePath, children }: FileCitationContainerProps) {
  const containerRef = useRef<HTMLDivElement | null>(null)
  // enhancer 注册表：每容器实例一份（懒初始化保证跨渲染稳定），context 下发给子树
  const [enhancerRegistry] = useState<FileCitationEnhancerRegistry>(() => new Map())
  const [bar, setBar] = useState<ContainerBarState | null>(null)

  // draftKey 与 ChatContainer 共享（activeTabId || activeSessionId）
  const addCitation = useChatInputStore((s) => s.addCitation)
  const activeTabId = useAgentTabStore((s) => s.activeTabId)
  const activeSessionId = useSessionStore((s) => s.activeSessionId)
  const citationDraftKey = activeTabId || activeSessionId || ''

  /** 选区检测共用入口：快照提取 + enhancer 增强（桌面 mouseup 委托与移动端
   *  selectionchange 稳定回调同路，现象3） */
  const detectSelection = useCallback(() => {
    const container = containerRef.current
    if (!container) return
    const snapshot = extractSelectionSnapshot(container)
    if (!snapshot) {
      setBar(null)
      return
    }
    // mouseup 与选区同帧同步：此刻的 Range 即选区定格（enhancer 行号回算输入）
    const selection = window.getSelection()
    const range =
      selection && selection.rangeCount > 0 ? selection.getRangeAt(0) : undefined
    let enhanced: FileCitationEnhancement | null = null
    const enhancer = firstActiveEnhancer(enhancerRegistry)
    if (enhancer && range) {
      try {
        enhanced = enhancer.enhance({ selectedText: snapshot.selectedText, range })
      } catch (error) {
        // 增强=非核心 best-effort（默认快照兜底），失败不阻断浮条：日志带上下文
        console.warn('[FileCitationContainer] citation enhancer failed, fallback to default', {
          filePath,
          error,
        })
      }
    }
    setBar({ snapshot, enhanced })
  }, [filePath, enhancerRegistry])

  /** 容器级选区检测（事件委托）：子编辑器 mouseup 冒泡至此统一处理 */
  const handleContainerMouseUp = useCallback(
    (e: React.MouseEvent) => {
      if (isEditableEventTarget(e.nativeEvent)) return
      detectSelection()
    },
    [detectSelection],
  )

  // 现象3：移动端触摸选区无 mouseup——coarse 指针下 selectionchange 稳定后走同一检测入口
  useSelectionChangeTrigger(true, detectSelection)

  const closeBar = useCallback(() => setBar(null), [])

  // 打开期间：点击别处 / 滚动 → 关闭（与消息流同一套守卫）
  useCitationBarCloseGuards(bar, closeBar)

  // 切文件（同容器实例复用，filePath prop 变化）→ 清浮条：bar 内 enhanced 快照
  // 属旧文件，残留会把 A 文件的行号增强入列到 B 文件条目
  useEffect(() => {
    setBar(null)
  }, [filePath])

  /** 动作入列：enhancer 增强 > 默认快照（kind 恒由容器按 filePath 判定） */
  const handleQuote = useCallback(
    (comment?: string) => {
      if (!bar) return
      const title = bar.enhanced?.title ?? filePath
      const excerpt = bar.enhanced?.excerpt ?? bar.snapshot.selectedText
      addCitation(citationDraftKey, {
        kind: classifyCitationKind(filePath),
        title,
        excerpt,
        ...(comment ? { comment } : {}),
      })
      closeBar()
      window.getSelection()?.removeAllRanges()
    },
    [bar, addCitation, citationDraftKey, filePath, closeBar],
  )

  return (
    <FileCitationEnhancerRegistryContext.Provider value={enhancerRegistry}>
      <div
        ref={containerRef}
        className="h-full min-w-0"
        onMouseUp={handleContainerMouseUp}
        data-testid="file-citation-container"
      >
        {children}
      </div>
      {/* 置于监听容器外兄弟位：防止 fixed portal 内的 React 合成 mouseup 事件
          沿组件树冒泡回 handleContainerMouseUp，在 click 触发前误清浮条 */}
      {bar && (
        <CitationFloatBar
          positioning="fixed"
          position={{ x: bar.snapshot.x, y: bar.snapshot.y }}
          onQuote={() => handleQuote()}
          onReview={(comment) => handleQuote(comment)}
          onClose={closeBar}
        />
      )}
    </FileCitationEnhancerRegistryContext.Provider>
  )
}
