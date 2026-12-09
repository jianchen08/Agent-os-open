/**
 * 引用块文本解析/编辑（现象4/5 单源数据模型核心，2026-12-04）。
 *
 * 用户设计裁定：引用/评审内容本质就是输入框的文本（drafts[draftKey]），
 * 卡片只是这段文本的一种渲染形态——单源数据模型，独立卡片列（citationsByDraftKey）退役。
 *
 * 文本形态真源 = utils/citationCompose（composeCitationEntry 写入形态）：
 *   > 【来源标签】
 *   > 摘录行…
 *   （空行）
 *   评语段落（可选）
 *
 * 解析规则（登记权衡）：
 *  - 只认「首行 = > 【标签】」的块引用段为引用卡片——markdown 原生 blockquote
 *    不带【】注记头的不算，防误判普通引用；
 *  - 块引用后紧随的第一个普通段落（空行分隔）视为该条目的评语——与
 *    composeCitationEntry 的写入形态一致。引用通常经「评审」动作追加在草稿
 *    末尾，尾随段落=评语是主导流；用户在引用之后手打的正文会被并入评语位
 *    （内容不丢失：卡片与 peek 均完整展示），属单源文本模型的已知权衡；
 *  - id = 出现序号（cb0/cb1…）：解析确定性派生，removeCitation 按同一解析
 *    定位（渲染与点击之间文本被编辑的竞态窗口与旧卡片列同量级）。
 */

import { composeCitationEntry, type CitationEntryInput } from './citationCompose'
import { classifyCitationKind, type CitationKind } from './citationKind'

/** 引用块首行：`> 【来源标签】`（与 citationCompose.buildBlockQuote 写入形态同源） */
const QUOTE_HEAD_RE = /^> 【([^】]*)】\s*$/

/** 块引用体行/普通段落判定：`>` 起头即引文行（体行允许空内容） */
const QUOTE_LINE_RE = /^>/

/** 消息类来源标签（与 MessageItem.ROLE_SOURCE_LABELS 同族；带时间注记取 ` · ` 前段判定） */
const ROLE_LABELS = new Set(['用户', '助手', '系统', '工具'])

/** 解析出的引用块（含原文定位与渲染元数据） */
export interface ParsedCitationBlock {
  /** 稳定 id（cb<序号>）：removeCitation 定位键，卡片 × / peek 关联共用 */
  id: string
  /** 来源标签（【】内原文，含可能的时间注记） */
  sourceLabel: string
  /** 摘录原文（逐行去 `> ` 前缀后按行拼接） */
  excerpt: string
  /** 评语（块后紧随的第一个普通段落；无则缺省） */
  comment?: string
  /** kind：消息来源（角色标签）→ message；文件路径按扩展名判定（citationKind 同源） */
  kind: CitationKind
  /** 块单元起点偏移（含评语段时的单元终点见 blockEnd） */
  blockStart: number
  /** 块单元终点偏移（含评语段；removeCitationBlock 按 [start, end) 切除） */
  blockEnd: number
}

/** 来源标签 → kind：` · ` 前段命中角色标签 → message；否则按路径扩展名判定
 *  （剥行号/函数区间后缀——CodeEditor 引用 title 形态 `path:L2`、
 *  `path:func(L2-4)`，扩展名看路径本体） */
function kindOf(sourceLabel: string): CitationKind {
  const head = sourceLabel.split(' · ')[0]?.trim() ?? ''
  if (ROLE_LABELS.has(head)) return 'message'
  const strippedPath = sourceLabel.replace(
    /:\s*(?:L?\d+(?:-L?\d+)?|[\w$]+\s*\(L?\d+(?:-L?\d+)?\))\s*$/u,
    '',
  )
  return classifyCitationKind(strippedPath)
}

/**
 * 解析文本中的全部引用卡片块（顺序=出现序；定位偏移基于入参原文）。
 * 无命中返回空数组——普通 markdown blockquote（无【】注记头）不误判。
 */
export function parseCitationBlocks(text: string): ParsedCitationBlock[] {
  const blocks: ParsedCitationBlock[] = []
  const lines = text.split('\n')
  const offsets: number[] = []
  let acc = 0
  for (const line of lines) {
    offsets.push(acc)
    acc += line.length + 1
  }
  let i = 0
  while (i < lines.length) {
    const head = QUOTE_HEAD_RE.exec(lines[i] ?? '')
    if (!head) {
      i += 1
      continue
    }
    const blockStart = offsets[i] ?? 0
    const sourceLabel = (head[1] ?? '').trim()
    const excerptLines: string[] = []
    let j = i + 1
    while (j < lines.length && QUOTE_LINE_RE.test(lines[j] ?? '')) {
      excerptLines.push((lines[j] ?? '').replace(/^> ?/, ''))
      j += 1
    }
    const lastLine = j - 1
    const blockEndBase = (offsets[lastLine] ?? 0) + (lines[lastLine] ?? '').length

    // 评语 = 空行后紧随的第一个普通段落（非空、非引文行）
    let comment: string | undefined
    let blockEnd = blockEndBase
    if (
      lines[j] === '' &&
      j + 1 < lines.length &&
      lines[j + 1] !== '' &&
      !QUOTE_LINE_RE.test(lines[j + 1] ?? '')
    ) {
      comment = lines[j + 1]
      blockEnd = (offsets[j + 1] ?? 0) + (lines[j + 1] ?? '').length
      i = j + 2
    } else {
      i = j
    }
    blocks.push({
      id: `cb${blocks.length}`,
      sourceLabel,
      excerpt: excerptLines.join('\n'),
      ...(comment !== undefined ? { comment } : {}),
      kind: kindOf(sourceLabel),
      blockStart,
      blockEnd,
    })
  }
  return blocks
}

/**
 * 追加一条引用块单元（composeCitationEntry 同形态：块引用 + 可选评语段）。
 * 文本非空时空行接续（追加前收敛尾部空白，防多空行堆积）；空文本则块即开头。
 */
export function appendCitationBlock(text: string, entry: CitationEntryInput): string {
  const unit = composeCitationEntry(entry)
  const base = text.trimEnd()
  return base ? `${base}\n\n${unit}` : unit
}

/**
 * 按 [blockStart, blockEnd) 切除一个引用单元，并收敛切口的分隔空行：
 *  - 块在开头 → 去掉切口后侧的前导换行；块在末尾 → 去掉前侧尾随换行；
 *  - 块在中部 → 两侧各带空行时只保留一个分隔。
 */
export function removeCitationBlock(text: string, block: ParsedCitationBlock): string {
  const before = text.slice(0, block.blockStart)
  const after = text.slice(block.blockEnd)
  if (!before) return (before + after).replace(/^\n+/, '')
  if (!after) return (before + after).replace(/\n+$/, '')
  if (before.endsWith('\n\n') && after.startsWith('\n\n')) return before + after.slice(2)
  return before + after
}

/** 拆分结果：引用卡片列 + 剩余正文（气泡侧渲染用） */
export interface ContentCitations {
  cards: ParsedCitationBlock[]
  rest: string
}

/**
 * 气泡侧拆段：引用卡片列 + 移除卡片后的正文剩余。
 * 无块引用时 rest 恒等原文（调用方零破坏回落）。
 */
export function splitContentCitations(text: string): ContentCitations {
  const cards = parseCitationBlocks(text)
  if (cards.length === 0) return { cards: [], rest: text }
  let rest = text
  for (const block of [...cards].reverse()) {
    rest = removeCitationBlock(rest, block)
  }
  return { cards, rest }
}


/**
 * 正文替换保引用（现象4 输入框写路径共用）：textarea 只展示正文投影（rest），
 * 用户编辑经本函数写回时草稿文本中的引用块单元原位保留（按解析定位切出原文
 * 片段，保序拼接在正文之后）。无引用块时正文逐字原样保存（不 trim）。
 */
export function replaceBodyKeepingCitations(text: string, body: string): string {
  const cards = parseCitationBlocks(text)
  if (cards.length === 0) return body
  const units = cards.map((c) => text.slice(c.blockStart, c.blockEnd))
  const trimmedBody = body.trimEnd()
  return trimmedBody ? `${trimmedBody}\n\n${units.join('\n\n')}` : units.join('\n\n')
}
