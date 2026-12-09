/**
 * 消息气泡内容渲染（现象5，2026-12-04）：含块引用单元的消息 → 引用卡片条目列
 * + 正文剩余走 LobeChatMarkdown。卡片与输入框里的是同一张（CitationCard，
 * 2026-12-09 用户裁定：引用渲染统一成输入框里的卡片条目这一种）——单行截短
 * 形态，悬停/点击浮出完整内容（CitationFloatBar peek 形态，与选区浮条同一套
 * 浮窗，完整摘录+评语+来源）。移动端无 hover：点击 toggle 同通道。无块引用时
 * 与原 LobeChatMarkdown 直渲等价（零破坏回落）。
 */

import { splitContentCitations } from '@/utils/citationBlocks'
import { CitationCard } from './CitationCardRow'
import { LobeChatMarkdown } from './LobeChatMarkdown'

export interface MessageBubbleContentProps {
  /** 消息正文（可含块引用单元——评审/引用卡随消息落库后的原文） */
  content: string
  /** 是否正在流式输出（透传 LobeChatMarkdown） */
  isStreaming?: boolean
  /** 链接点击拦截（透传 LobeChatMarkdown 契约） */
  onLinkClick?: (link: { href: string; text: string }) => boolean
}

/** 气泡内容：块引用卡片条目列 + 正文剩余（无块引用时等价 LobeChatMarkdown 直渲） */
export function MessageBubbleContent({ content, isStreaming, onLinkClick }: MessageBubbleContentProps) {
  const { cards, rest } = splitContentCitations(content)
  if (cards.length === 0) {
    return (
      <div data-testid="bubble-content">
        <LobeChatMarkdown content={content} isStreaming={isStreaming} onLinkClick={onLinkClick} />
      </div>
    )
  }
  return (
    <div data-testid="bubble-content">
      <div className="mb-1.5 flex flex-col gap-1">
        {cards.map((block) => (
          <CitationCard key={block.id} block={block} peek />
        ))}
      </div>
      {rest.trim().length > 0 && (
        <LobeChatMarkdown content={rest} isStreaming={isStreaming} onLinkClick={onLinkClick} />
      )}
    </div>
  )
}
