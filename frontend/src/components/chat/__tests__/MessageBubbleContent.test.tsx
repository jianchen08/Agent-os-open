// @feature FP-0.2.评审引用交互 现象5：气泡内引用卡片 | @ci: frontend-test
/**
 * 消息气泡引用卡片条目（现象5）契约测试。
 *
 * 用户裁定：评审/引用卡发送后，消息气泡里渲染成卡片；点击/悬停浮出完整内容
 * （浮窗与选区浮条同一套交互形态，复用 CitationFloatBar 的 peek 形态）。
 * 2026-12-09 用户裁定：引用渲染统一成输入框里的卡片条目这一种——气泡与
 * 输入框渲染同一个 CitationCard。
 *
 * 锁定：
 *  - 含块引用的内容 → 与输入框同一张卡片条目（kind 徽章/来源/摘录前缀/评语
 *    后置，单行截短）+ 正文拆分渲染；
 *  - hover（桌面）→ peek 浮窗（完整摘录+评语+来源），移开消失；
 *  - 点击 → peek 浮窗开关（移动端无 hover 同通道）；
 *  - 无块引用 → 原样 markdown 渲染（零破坏）。
 */

import { fireEvent, render, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it } from 'vitest'
import { useChatInputStore } from '@/stores/chatInputStore'
import { useSessionStore } from '@/stores/sessionStore'
import { MessageBubbleContent } from '../MessageBubbleContent'

/** 超显示截断阈值的长摘录（证明 peek 展开的是完整引用文本，非截短形态） */
const LONG_EXCERPT = '这是一段超过十六个字符的长摘录内容需要完整浮出展示'
/** 长摘录的卡片显示前缀（前 16 字 + 省略号，与输入框卡片同阈值） */
const LONG_EXCERPT_PREVIEW = '这是一段超过十六个字符的长摘录内'

const CITATION_TEXT = `> 【docs/评审报告.md】\n> ${LONG_EXCERPT}\n\n评审意见甲`

beforeEach(() => {
  useChatInputStore.setState({ drafts: {} })
  useSessionStore.setState({ activeSessionId: 'sess-bubble' })
})

describe('MessageBubbleContent 气泡引用卡片（现象5）', () => {
  it('含块引用的内容 → 与输入框同一张卡片条目 + 正文拆分（卡片只显示摘录前缀，正文不重复渲染摘录）', () => {
    render(<MessageBubbleContent content={`开头说明\n\n${CITATION_TEXT}\n\n结尾结论`} />)

    const card = screen.getByTestId('citation-card')
    expect(card).toBeInTheDocument()
    expect(card).toHaveAttribute('data-kind', 'doc')
    expect(card).toHaveTextContent('docs/评审报告.md')
    // 与输入框卡片同款条目：kind 徽章 + 摘录前缀（截短）+ 评语后置
    expect(within(card).getByTestId('citation-card-kind-badge')).toHaveTextContent('文档')
    const excerpt = within(card).getByTestId('citation-card-excerpt')
    expect(excerpt.textContent).toBe(`${LONG_EXCERPT_PREVIEW}…`)
    expect(excerpt.textContent).toHaveLength(17)
    expect(excerpt.className).toContain('truncate')
    expect(within(card).getByTestId('citation-card-comment')).toHaveTextContent('评审意见甲')

    const body = screen.getByTestId('bubble-content')
    expect(body).toHaveTextContent('开头说明')
    expect(body).toHaveTextContent('结尾结论')
    expect(body).not.toHaveTextContent(LONG_EXCERPT)
  })

  it('气泡卡片不带 × 移除（只读：条目级操作在气泡自身）', () => {
    render(<MessageBubbleContent content={CITATION_TEXT} />)
    expect(screen.queryByTestId('citation-card-remove')).toBeNull()
  })

  it('无块引用 → 原样 markdown 渲染（现状零破坏）', () => {
    render(<MessageBubbleContent content="普通消息正文没有引用" />)
    expect(screen.queryByTestId('citation-card')).toBeNull()
    expect(screen.getByTestId('bubble-content')).toHaveTextContent('普通消息正文没有引用')
  })

  it('hover 卡片 → peek 浮窗展开完整引用+评语+来源；移开 → 关闭（桌面）', () => {
    render(<MessageBubbleContent content={CITATION_TEXT} />)
    const card = screen.getByTestId('citation-card')

    fireEvent.mouseEnter(card)
    const peek = screen.getByTestId('citation-peek')
    expect(peek).toHaveTextContent(LONG_EXCERPT)
    expect(peek).toHaveTextContent('评审意见甲')
    expect(peek).toHaveTextContent('docs/评审报告.md')

    fireEvent.mouseLeave(card)
    expect(screen.queryByTestId('citation-peek')).toBeNull()
  })

  it('点击卡片 → peek 浮窗开关（移动端无 hover 同通道；再点关闭）', () => {
    render(<MessageBubbleContent content={CITATION_TEXT} />)
    const card = screen.getByTestId('citation-card')

    fireEvent.click(card)
    expect(screen.getByTestId('citation-peek')).toHaveTextContent(LONG_EXCERPT)

    fireEvent.click(card)
    expect(screen.queryByTestId('citation-peek')).toBeNull()
  })

  it('多条引用 → 多张卡片，各自 peek 独立展开', () => {
    const text = [
      '> 【docs/a.md】',
      '> 摘录甲内容甲内容甲内容',
      '',
      '> 【src/b.py】',
      '> 摘录乙内容乙内容乙内容',
    ].join('\n')
    render(<MessageBubbleContent content={text} />)

    const cards = screen.getAllByTestId('citation-card')
    expect(cards).toHaveLength(2)

    fireEvent.mouseEnter(cards[1])
    const peek = screen.getByTestId('citation-peek')
    expect(peek).toHaveTextContent('摘录乙内容乙内容乙内容')
    expect(peek).toHaveTextContent('src/b.py')
  })
})
