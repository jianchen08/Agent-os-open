/**
 * 文件引用增强协议（容器级浮条机制的策略侧）。
 *
 * 编辑器/预览器经 useFileCitationEnhancer 向所在 FileCitationContainer 注册
 * enhancer；容器在 mouseup 捕获选区时同步调用 enhance，将增强产物（title/excerpt）
 * 定格在浮条快照中供后续入列使用（如 CodeEditor 的行号回算依赖组件内 state）。
 * 本文件仅承载协议（类型 + context + hook），无 UI，保持组件文件
 * react-refresh/only-export-components 合规。
 *
 * 注册表按容器实例作用域（context 下发稳定 Map）：多页签同时挂载时，各容器的
 * enhancer 互不干扰。容器外调用时静默不注册。
 */

import { createContext, useContext, useEffect } from 'react'

/** enhancer 增强产物：引用条目的 title/excerpt 增强（kind 由容器按 filePath 判定） */
export interface FileCitationEnhancement {
  title: string
  excerpt: string
}

/** enhance 上下文：选区定格快照文本 + mouseup 时定格的 DOM 选区（enhancer 只读） */
export interface FileCitationEnhanceContext {
  selectedText: string
  /**
   * mouseup 时定格的 DOM Range：enhancer 可用它精确回算选区位置（如行号）。
   * 容器对 enhance 调用做 try/catch 兜底，抛错时自动回落默认快照。
   */
  range?: Range
}

/**
 * 引用增强器协议：编辑器注册后，容器在 mouseup 捕获选区时同步调用 enhance 增强
 * title/excerpt 并定格到浮条快照。返回 null 表示本选区不增强（回落默认快照）。
 */
export interface FileCitationEnhancer {
  enhance: (context: FileCitationEnhanceContext) => FileCitationEnhancement | null
}

/** 每容器实例一份的活跃 enhancer 注册表（token → enhancer） */
export type FileCitationEnhancerRegistry = Map<string, FileCitationEnhancer>

/** 容器下发注册表：useFileCitationEnhancer 注册进最近的 FileCitationContainer */
export const FileCitationEnhancerRegistryContext = createContext<FileCitationEnhancerRegistry | null>(
  null,
)

let enhancerTokenSeq = 0

/**
 * 编辑器接入协议位：向最近 FileCitationContainer 注册 enhancer 增强。
 * 注册/注销随组件生命周期自动管理；enhancer 为 null 时不注册并清理旧条目。
 */
export function useFileCitationEnhancer(enhancer: FileCitationEnhancer | null): void {
  const registry = useContext(FileCitationEnhancerRegistryContext)
  useEffect(() => {
    if (!registry || !enhancer) return
    const token = `enhancer-${++enhancerTokenSeq}`
    registry.set(token, enhancer)
    return () => {
      registry.delete(token)
    }
  }, [registry, enhancer])
}
