/**
 * 引用卡片视觉元数据（现象5 视觉同族单源）：kind → 图标/徽章色档/标签。
 * 输入侧 CitationCardRow 与气泡侧 MessageBubbleContent 共用，保证「与输入侧
 * 卡片视觉同族」契约只有一个登记点。色档均取仓内已验证 WCAG 配对。
 */

import { Box, FileCode, FileText, Image as ImageIcon, MessageSquare } from '@/assets/icons'
import type { CitationKind } from './citationKind'
import type { LucideIcon } from '@/assets/icons'

export interface CitationKindMeta {
  icon: LucideIcon
  /** 徽章色档（bg/fg 成对，component-color-pairs 门禁同源约束） */
  badgeClass: string
  label: string
}

export const CITATION_KIND_META: Record<CitationKind, CitationKindMeta> = {
  code: { icon: FileCode, badgeClass: 'bg-primary/10 text-primary', label: '代码' },
  doc: { icon: FileText, badgeClass: 'bg-status-info/10 text-status-info', label: '文档' },
  image: { icon: ImageIcon, badgeClass: 'bg-status-success/10 text-status-success', label: '图片' },
  message: { icon: MessageSquare, badgeClass: 'bg-status-warning/10 text-status-warning', label: '消息' },
  artifact: { icon: Box, badgeClass: 'bg-accent/10 text-muted-foreground', label: '制品' },
}

/** 未注册 kind 的回落档（扩展缝：新 kind 在 CITATION_KIND_META 登记视觉） */
const FALLBACK_META = CITATION_KIND_META.artifact

/** kind → 视觉元数据（未注册 kind 回落 artifact 档） */
export function citationKindMeta(kind: string): CitationKindMeta {
  return (CITATION_KIND_META as Record<string, CitationKindMeta | undefined>)[kind] ?? FALLBACK_META
}
