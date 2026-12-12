/**
 * 审批类型定义
 *
 * 定义 Diff 行与批注类型，对应后端 review 模块的数据结构。
 */

/** Diff 行类型 */
export type DiffLineType = 'unchanged' | 'added' | 'removed'

/** Diff 行数据 */
export interface DiffLine {
  type: DiffLineType
  content: string
  lineNumber: number
}

/** 批注类型（用于图片区域标注和视频时间轴标注） */
export interface Annotation {
  id: string
  type: string
  area?: { x: number; y: number; width: number; height: number }
  imageUrl?: string
  timestamp?: number
  suggestion: string
  createdAt: string
}
