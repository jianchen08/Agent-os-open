// @feature FP-0.2.评审引用交互 现象4/5：引用块文本单源解析 | @ci: frontend-test
/**
 * 引用块文本解析器（现象4/5 核心纯函数）契约测试。
 *
 * 数据模型（用户设计裁定）：「引用/评审内容本质就是输入框的文本，卡片只是
 * 渲染形态」——单源 = drafts[draftKey] 文本里的 markdown 块引用段
 * （形态真源 = utils/citationCompose.buildBlockQuote/composeCitationEntry）。
 *
 * 本套件锁定：
 *  - parseCitationBlocks：块引用段 → {sourceLabel, excerpt, comment?, 定位, kind}；
 *  - appendCitationBlock：追加一条块引用（空文本起头 / 有文本空行接续）；
 *  - removeCitationBlock：按定位删除块（卡片 × 移除语义），往返性质断言；
 *  - splitContentCitations：气泡侧拆段（卡片列 + 正文剩余）——现象5。
 *
 * 防拟合：多组有区分度输入（单块/多块/带评语/无评语/混合正文/中文长摘录）、
 * 往返性质断言（append→parse→remove 还原原文）。
 */

import { describe, expect, it } from 'vitest'
import {
  appendCitationBlock,
  parseCitationBlocks,
  removeCitationBlock,
  replaceBodyKeepingCitations,
  splitContentCitations,
} from '@/utils/citationBlocks'

describe('parseCitationBlocks：块引用段解析', () => {
  it('单块无评语：sourceLabel/excerpt 还原（多行摘录逐行去前缀；块为尾段时无评语位）', () => {
    const text = '前面有一段正文\n\n> 【docs/评审报告.md】\n> 第一行摘录\n> 第二行摘录'
    const blocks = parseCitationBlocks(text)
    expect(blocks).toHaveLength(1)
    expect(blocks[0].sourceLabel).toBe('docs/评审报告.md')
    expect(blocks[0].excerpt).toBe('第一行摘录\n第二行摘录')
    expect(blocks[0].comment).toBeUndefined()
  })

  it('带评语条目：紧随块引用的下一个段落=评语（composeCitationEntry 写入形态）', () => {
    const text = '> 【用户】\n> 被引用的消息文本\n\n这里要改措辞'
    const blocks = parseCitationBlocks(text)
    expect(blocks).toHaveLength(1)
    expect(blocks[0].excerpt).toBe('被引用的消息文本')
    expect(blocks[0].comment).toBe('这里要改措辞')
  })

  it('多块混合：两条块引用 + 各自定位不重叠（第二组输入防拟合）', () => {
    const text = [
      '> 【src/main.py】',
      '> line1',
      '',
      '评语甲',
      '',
      '中间正文',
      '',
      '> 【用户 · 12-04 10:00】',
      '> 消息摘录',
    ].join('\n')
    const blocks = parseCitationBlocks(text)
    expect(blocks).toHaveLength(2)
    expect(blocks[0].sourceLabel).toBe('src/main.py')
    expect(blocks[0].comment).toBe('评语甲')
    expect(blocks[1].sourceLabel).toBe('用户 · 12-04 10:00')
    expect(blocks[1].excerpt).toBe('消息摘录')
    // 定位不重叠且能各自切出原文段
    const [a, b] = blocks
    expect(a.blockEnd).toBeLessThanOrEqual(b.blockStart)
    expect(text.slice(a.blockStart, a.blockEnd)).toContain('line1')
    expect(text.slice(b.blockStart, b.blockEnd)).toContain('消息摘录')
  })

  it('kind 判定：文件路径按扩展名（classifyCitationKind 同源），消息来源（角色/带时间注记）→ message', () => {
    const text = [
      '> 【docs/评审报告.md】',
      '> 文档摘录',
      '',
      '> 【src/main.py】',
      '> 代码摘录',
      '',
      '> 【用户 · 12-04 10:00】',
      '> 消息摘录',
    ].join('\n')
    const blocks = parseCitationBlocks(text)
    expect(blocks.map((b) => b.kind)).toEqual(['doc', 'code', 'message'])
  })

  it('kind 判定：行号/函数区间后缀不误判（CodeEditor 引用 title 形态，防拟合多组输入）', () => {
    const text = [
      '> 【src/main.py:L2】',
      '> 单行摘录',
      '',
      '> 【src/calc.py:compute(L2-4)】',
      '> 函数区间摘录',
      '',
      '> 【src/fb.py:L2-L4】',
      '> 区间摘录',
    ].join('\n')
    const blocks = parseCitationBlocks(text)
    expect(blocks.map((b) => b.kind)).toEqual(['code', 'code', 'code'])
    expect(blocks.map((b) => b.sourceLabel)).toEqual([
      'src/main.py:L2',
      'src/calc.py:compute(L2-4)',
      'src/fb.py:L2-L4',
    ])
  })

  it('无块引用 → 空数组（markdown 原生 blockquote 之外的引用形态不误判：非【】注记头不解析）', () => {
    expect(parseCitationBlocks('普通正文没有引用')).toEqual([])
    // 原生 markdown 引用（无【来源】注记头）不算引用卡片
    expect(parseCitationBlocks('> 普通引用没有来源注记')).toEqual([])
  })

  it('摘录 400 字截断形态（… 结尾）原样保留（存储/发送契约不受解析影响）', () => {
    const truncated = `${'a'.repeat(400)}…`
    const text = `> 【docs/x.md】\n> ${truncated}`
    const blocks = parseCitationBlocks(text)
    expect(blocks[0].excerpt).toBe(truncated)
  })
})

describe('appendCitationBlock：块引用追加（现象4 单源写入）', () => {
  it('空文本 → 块即开头；有文本 → 空行接续（composeCitationEntry 形态）', () => {
    const entry = { content: '摘录甲', sourceLabel: 'docs/a.md' }
    expect(appendCitationBlock('', entry)).toBe('> 【docs/a.md】\n> 摘录甲')
    const appended = appendCitationBlock('已有正文', entry)
    expect(appended).toBe('已有正文\n\n> 【docs/a.md】\n> 摘录甲')
  })

  it('带评语 → 块 + 空行 + 评语段（与 composeCitationEntry 逐字一致）', () => {
    const appended = appendCitationBlock('', { content: '摘录', sourceLabel: '用户', comment: '要改' })
    expect(appended).toBe('> 【用户】\n> 摘录\n\n要改')
  })

  it('连续追加两条 → 解析出两条且互不吞噬（多组输入防拟合）', () => {
    let text = ''
    text = appendCitationBlock(text, { content: '甲摘录', sourceLabel: 'docs/a.md' })
    text = appendCitationBlock(text, { content: '乙摘录', sourceLabel: 'src/b.py', comment: '乙评语' })
    const blocks = parseCitationBlocks(text)
    expect(blocks).toHaveLength(2)
    expect(blocks[0].excerpt).toBe('甲摘录')
    expect(blocks[1].comment).toBe('乙评语')
  })
})

describe('removeCitationBlock：按定位删除（卡片 × 语义）+ 往返性质', () => {
  it('删除中间块 → 其余块与正文原样保留', () => {
    let text = ''
    text = appendCitationBlock(text, { content: '甲', sourceLabel: 'docs/a.md' })
    text = appendCitationBlock(text, { content: '乙', sourceLabel: 'src/b.py' })
    text = appendCitationBlock(text, { content: '丙', sourceLabel: 'docs/c.md' })
    const blocks = parseCitationBlocks(text)
    const removed = removeCitationBlock(text, blocks[1])
    const rest = parseCitationBlocks(removed)
    expect(rest).toHaveLength(2)
    expect(rest.map((b) => b.excerpt)).toEqual(['甲', '丙'])
    expect(removed).not.toContain('乙')
  })

  it('往返性质：append → parse → remove → 文本还原到追加前', () => {
    const before = '正文一段'
    const withBlock = appendCitationBlock(before, { content: '摘录', sourceLabel: 'docs/a.md', comment: '评语' })
    const [block] = parseCitationBlocks(withBlock)
    const after = removeCitationBlock(withBlock, block)
    expect(after.trim()).toBe(before)
  })
})

describe('splitContentCitations：气泡侧拆段（现象5）', () => {
  it('纯引用消息 → cards=全部块、rest 空', () => {
    const text = '> 【用户 · 12-04 10:00】\n> 消息摘录\n\n评审意见'
    const { cards, rest } = splitContentCitations(text)
    expect(cards).toHaveLength(1)
    expect(cards[0].comment).toBe('评审意见')
    expect(rest.trim()).toBe('')
  })

  it('引用 + 正文混合 → cards 拿走块、rest 保留正文其余部分', () => {
    const text = '开头说明\n\n中间结论\n\n> 【docs/a.md】\n> 摘录'
    const { cards, rest } = splitContentCitations(text)
    expect(cards).toHaveLength(1)
    expect(rest).toContain('开头说明')
    expect(rest).toContain('中间结论')
    expect(rest).not.toContain('摘录')
  })

  it('评语位权衡（登记）：引用块后紧随的尾随段落并入评语位——内容不丢，卡片/peek 完整展示', () => {
    const { cards, rest } = splitContentCitations('正文\n\n> 【docs/a.md】\n> 摘录\n\n用户尾随段落')
    expect(cards[0].comment).toBe('用户尾随段落')
    expect(rest).not.toContain('用户尾随段落')
  })

  it('无块引用 → cards 空、rest=原文（气泡渲染回落现状零破坏）', () => {
    const text = '普通消息正文'
    const { cards, rest } = splitContentCitations(text)
    expect(cards).toEqual([])
    expect(rest).toBe(text)
  })
})

describe('replaceBodyKeepingCitations：正文写回保引用块（现象4 输入路径）', () => {
  it('替换正文、引用块原位保序（含评语；多组输入）', () => {
    const withBlocks = appendCitationBlock(
      appendCitationBlock('旧正文', { content: '甲', sourceLabel: 'docs/a.md' }),
      { content: '乙', sourceLabel: 'src/b.py', comment: '乙评语' },
    )
    const next = replaceBodyKeepingCitations(withBlocks, '新正文')
    const blocks = parseCitationBlocks(next)
    expect(blocks).toHaveLength(2)
    expect(blocks.map((b) => b.excerpt)).toEqual(['甲', '乙'])
    expect(blocks[1].comment).toBe('乙评语')
    expect(next.startsWith('新正文\n\n')).toBe(true)
    // 空正文 + 引用块 → 只剩引用块
    const only = replaceBodyKeepingCitations(withBlocks, '')
    expect(parseCitationBlocks(only)).toHaveLength(2)
    expect(only).not.toContain('旧正文')
  })

  it('无引用块 → 正文逐字原样（不 trim，连续编辑无损）', () => {
    expect(replaceBodyKeepingCitations('普通正文 ', '编辑后 ')).toBe('编辑后 ')
  })
})
