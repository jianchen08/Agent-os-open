/**
 * Markdown 渲染的懒加载边界（FE-8 §4 的 markdown 渲染链）。
 *
 * 背景：`MarkdownRenderer` 的依赖链（streamdown + remark-obsidian + react-markdown +
 * 解析器，压缩后约 0.77MB）经静态链进首屏 modulepreload：交互卡正文（router →
 * GlobalInteractionOverlay → InteractionCard → InteractionMaterials）与通知正文
 * （router → Sidebar → NotificationCenter）。这两处正文都只在用户触发交互或打开通知
 * 面板时才渲染，改为动态 import 后该链落到独立懒加载 chunk（`vendor-markdown`）。
 *
 * 取舍：chunk 未就绪的首帧以纯文本占位（`whitespace-pre-wrap`，与无标记文本观感一致）；
 * 通知中心在首帧后按空闲预取一次（同一 import 说明符，模块加载器去重），正常使用
 * 感知不到这次替换。正文里的 markdown 是增强信息，操作都在按钮上。
 */
import { Suspense, lazy, type ReactNode } from 'react'
import { cn } from '@/lib/utils'
import type { MarkdownRendererProps } from './MarkdownRenderer'

const MarkdownRenderer = lazy(async () => {
  const mod = await import('./MarkdownRenderer')
  return { default: mod.MarkdownRenderer }
})

/** markdown 渲染入口：chunk 就绪即换成完整 markdown，未就绪先显示原文 */
export function LazyMarkdown({ content, className, isStreaming }: MarkdownRendererProps): ReactNode {
  return (
    <Suspense fallback={<span className={cn('whitespace-pre-wrap', className)}>{content}</span>}>
      <MarkdownRenderer content={content} className={className} isStreaming={isStreaming} />
    </Suspense>
  )
}
