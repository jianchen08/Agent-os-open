// @feature FP-T12 前端适配 | @ci: frontend-test
/**
 * 文件预览（markdown）选中文字 → 引用/评审浮条契约测试。
 *
 * FilePreview 由外层 FileCitationContainer 包裹，本套件锁定预览场景行为：
 *  - 渲染态选中文本 mouseUp → 弹 CitationFloatBar；
 *  - 「引用」→ 结构化条目入列 chatInputStore（kind='doc'，title=文件路径，excerpt=定格快照）；
 *  - 「评审」带意见 → 条目带 comment；
 *  - 无选区 mouseUp → 不弹浮条；
 *  - 源码模式选中文本 → 同样弹浮条（第二组输入防拟合）。
 *
 * MarkdownRenderer 打桩（仅测选区接线与动作映射，不测 Markdown 渲染库实现）。
 */

import { fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { FileCitationContainer } from '@/components/workspace/FileCitationContainer'
import { FilePreview } from '@/components/workspace/FilePreview'
import { useChatInputStore } from '@/stores/chatInputStore'
import { useSessionStore } from '@/stores/sessionStore'
import { mockSelection } from '@/test/fakeSelection'
import { parseCitationBlocks } from '@/utils/citationBlocks'

vi.mock('@/components/shared/markdown/MarkdownRenderer', () => ({
  MarkdownRenderer: ({ content }: { content: string }) => <div>{content}</div>,
}))

const DRAFT_KEY = 'sess-fp-1'
const MD_PATH = 'docs/评审报告.md'
const MD_CONTENT = '# 评审目标\n\n这一段需要被评审和引用'
const NEEDLE = '这一段需要被评审和引用'

const citationsOf = () => parseCitationBlocks(useChatInputStore.getState().drafts[DRAFT_KEY] ?? '')

const mdContainer = () =>
  document.querySelector('[data-testid="file-preview-markdown"]') as HTMLElement

function renderMd() {
  return render(
    <FileCitationContainer filePath={MD_PATH}>
      <FilePreview filePath={MD_PATH} content={MD_CONTENT} containerTaskId="ct-1" />
    </FileCitationContainer>,
  )
}

beforeEach(() => {
  useSessionStore.setState({ activeSessionId: DRAFT_KEY })
  useChatInputStore.setState({ pendingInsert: null, drafts: {} })
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('文件预览（markdown）选中文字 → 引用/评审浮条（与对话侧共用组件）', () => {
  it('渲染态选中文本 mouseUp → 弹 CitationFloatBar', () => {
    renderMd()
    expect(screen.queryByTestId('citation-float-bar')).toBeNull()
    mockSelection(mdContainer(), NEEDLE)
    fireEvent.mouseUp(mdContainer())
    expect(screen.getByTestId('citation-float-bar')).toBeInTheDocument()
  })

  it('「引用」→ 结构化条目入列（kind=doc，title=文件路径，excerpt=快照），浮条随动作关闭', () => {
    renderMd()
    mockSelection(mdContainer(), NEEDLE)
    fireEvent.mouseUp(mdContainer())
    fireEvent.click(screen.getByText('引用'))
    const items = citationsOf()
    expect(items).toHaveLength(1)
    expect(items[0].kind).toBe('doc')
    expect(items[0].sourceLabel).toBe(MD_PATH)
    expect(items[0].excerpt).toBe(NEEDLE)
    expect(screen.queryByTestId('citation-float-bar')).toBeNull()
  })

  it('「评审」带意见 → 条目带 comment（评语与选文同行入列）', () => {
    renderMd()
    mockSelection(mdContainer(), NEEDLE)
    fireEvent.mouseUp(mdContainer())
    fireEvent.change(screen.getByTestId('floating-quote-comment'), {
      target: { value: '这里要改' },
    })
    fireEvent.click(screen.getByTestId('floating-quote-review'))
    const items = citationsOf()
    expect(items).toHaveLength(1)
    expect(items[0].comment).toBe('这里要改')
    expect(items[0].excerpt).toBe(NEEDLE)
  })

  it('无选区 mouseUp → 不弹浮条', () => {
    renderMd()
    fireEvent.mouseUp(mdContainer())
    expect(screen.queryByTestId('citation-float-bar')).toBeNull()
  })

  it('源码模式选中文本 → 同样弹浮条（同一容器挂检测，第二组输入防拟合）', () => {
    renderMd()
    fireEvent.click(screen.getByTestId('file-preview-markdown-toggle'))
    mockSelection(mdContainer(), NEEDLE)
    fireEvent.mouseUp(mdContainer())
    expect(screen.getByTestId('citation-float-bar')).toBeInTheDocument()
  })
})
