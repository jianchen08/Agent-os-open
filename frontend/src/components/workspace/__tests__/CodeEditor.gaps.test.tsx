// @feature FP-T12 前端组件补测 | @ci: frontend-test
/**
 * CodeEditor 覆盖缺口补充测试：选中引用浮动按钮（代码预览/只读/Markdown 三分支、
 * 引用文本组装的行号/函数名/无行号三种形态、DOM 选区失败的 indexOf 回退）、
 * 特殊文件名语言识别（dotfile/无扩展名）、保存进行中态、非 dirty 保存兜底、
 * 大文件降级下的外部变更（内容容器已卸载）、textarea→pre 滚动同步。
 *
 * 外部依赖 mock：react-syntax-highlighter / LobeChatMarkdown（重组件）、
 * fileEditorRegistry 订阅（注入外部变更）；chatInputStore 走真实模块（内存态）。
 */

import { act, fireEvent, screen } from '@testing-library/react'
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest'
import { useAgentTabStore } from '@/stores/agentTabStore'
import { useChatInputStore } from '@/stores/chatInputStore'
import { useSessionStore } from '@/stores/sessionStore'
import { mockSelection } from '@/test/fakeSelection'
import { renderWithProviders as render } from '@/test/renderWithProviders'
import { parseCitationBlocks } from '@/utils/citationBlocks'
import { CodeEditor } from '../CodeEditor'
import { FileCitationContainer } from '../FileCitationContainer'
import type * as fileEditorRegistry from '@/stores/fileEditorRegistry'

const onSaveMock = vi.fn()
vi.mock('react-syntax-highlighter/dist/esm/prism-light', () => {
  // prismLanguages 模块导入时会调用 registerLanguage/alias 注册语言，mock 上补齐静态方法
  const MockHighlighter = ({
    children,
    language,
  }: {
    children?: React.ReactNode
    language?: string
  }) => (
    <pre data-testid="highlighter" data-language={language}>{children}</pre>
  )
  ;(MockHighlighter as unknown as Record<string, unknown>).registerLanguage = () => {}
  ;(MockHighlighter as unknown as Record<string, unknown>).alias = () => {}
  return { default: MockHighlighter }
})
vi.mock('@/components/chat/LobeChatMarkdown', () => ({
  LobeChatMarkdown: ({ content }: { content: string }) => <div data-testid="md">{content}</div>,
}))

const subscribeMock = vi.fn((_id: string, _cb: (c: string, s?: number) => void) => () => {})
vi.mock('@/stores/fileEditorRegistry', async (importOriginal) => ({
  ...(await importOriginal<typeof fileEditorRegistry>()),
  subscribeFileChange: (id: string, cb: (c: string, s?: number) => void) =>
    subscribeMock(id, cb),
}))

const pyFile = { filePath: 'src/main.py', content: 'line1\nline2\nline3\n' }

/** draftKey（CodeEditor 与 ChatContainer 同构：activeTabId || activeSessionId） */
const DRAFT_KEY = 'session-1'
const citationsOf = () => parseCitationBlocks(useChatInputStore.getState().drafts[DRAFT_KEY] ?? '')

beforeEach(() => {
  vi.clearAllMocks()
  subscribeMock.mockImplementation(() => () => {})
  onSaveMock.mockResolvedValue(true)
  useSessionStore.setState({ activeSessionId: DRAFT_KEY })
  useAgentTabStore.setState({ activeTabId: null, tabs: [] })
  useChatInputStore.setState({ pendingInsert: null, drafts: {} })
})
afterEach(() => {
  vi.restoreAllMocks()
})

/** 代码预览分支的内容容器（highlighter mock 的父 div） */
function codePreviewContainer(): HTMLElement {
  return screen.getByTestId('highlighter').parentElement as HTMLElement
}

/** 触发预览区选中 → 浮动「引用」按钮出现 */
function selectInPreview(container: HTMLElement, needle: string) {
  mockSelection(container, needle)
  fireEvent.mouseUp(container)
}

describe('CodeEditor 选中引用浮动按钮（代码预览）', () => {
  it('单行选中 → 引用到对话：带文件路径与单行号（无函数名回退路径）', () => {
    render(<FileCitationContainer filePath="src/main.py"><CodeEditor {...pyFile} onSave={onSaveMock} /></FileCitationContainer>)
    selectInPreview(codePreviewContainer(), 'line3')

    const quoteBtn = screen.getByRole('button', { name: /引用/ })
    fireEvent.click(quoteBtn)

    // 行号来自 DOM 选区回算：line3 前有 2 个换行 → L3；向上扫描无函数定义 → 仅行号
    expect(citationsOf()).toHaveLength(1)
    expect(citationsOf()[0]).toMatchObject({
      kind: 'code',
      sourceLabel: 'src/main.py:L3',
      excerpt: 'L3: line3',
    })
    // 引用后按钮收起
    expect(screen.queryByRole('button', { name: /引用/ })).not.toBeInTheDocument()
  })

  it('跨行选中且命中函数定义 → 引用文本带函数名与 L2-L4 区间', () => {
    const content = 'def compute(x):\n    return x + 1\n\nresult = compute(2)\n'
    render(<FileCitationContainer filePath="src/calc.py"><CodeEditor filePath="src/calc.py" content={content} onSave={onSaveMock} /></FileCitationContainer>)
    selectInPreview(codePreviewContainer(), 'return x + 1\n\nresult = compute(2)')

    fireEvent.click(screen.getByRole('button', { name: /引用/ }))

    // def compute 向上命中 → funcName；选区跨 2~4 行 → 区间格式（L起-止）；逐行带行号前缀
    expect(citationsOf()).toHaveLength(1)
    expect(citationsOf()[0]).toMatchObject({
      kind: 'code',
      sourceLabel: 'src/calc.py:compute(L2-4)',
      excerpt: 'L2: return x + 1\nL3: \nL4: result = compute(2)',
    })
  })

  it('DOM 选区计算失败（createRange 抛错）→ indexOf 定位回退仍产出正确行号', () => {
    const content = 'alpha\nbeta\ngamma\n'
    render(<FileCitationContainer filePath="src/fb.py"><CodeEditor filePath="src/fb.py" content={content} onSave={onSaveMock} /></FileCitationContainer>)
    vi.spyOn(document, 'createRange').mockImplementationOnce(() => {
      throw new DOMException('range boom')
    })
    selectInPreview(codePreviewContainer(), 'beta')

    fireEvent.click(screen.getByRole('button', { name: /引用/ }))

    // indexOf 命中 offset 6（'alpha\n' 后）→ L2
    expect(citationsOf()).toHaveLength(1)
    expect(citationsOf()[0]).toMatchObject({
      kind: 'code',
      sourceLabel: 'src/fb.py:L2',
      excerpt: 'L2: beta',
    })
  })

  it('选中文字不在本地内容中（回退路径未命中）→ 引用退化为仅文件路径', () => {
    render(<FileCitationContainer filePath="src/main.py"><CodeEditor {...pyFile} onSave={onSaveMock} /></FileCitationContainer>)
    vi.spyOn(document, 'createRange').mockImplementationOnce(() => {
      throw new DOMException('range boom')
    })
    // 容器机制下端点须在容器内（越界=不弹条，防多浮条契约）；toString 伪造
    // 未命中文本 'omega'（indexOf 回退未命中 → 引用退化为仅文件路径）
    const textNode = screen.getByTestId('highlighter').firstChild as Text
    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: false,
      toString: () => 'omega',
      rangeCount: 1,
      getRangeAt: () => ({
        startContainer: textNode,
        startOffset: 0,
        endContainer: textNode,
        endOffset: 1,
        collapsed: false,
        getBoundingClientRect: () => ({ left: 0, top: 0, width: 10, height: 10 }),
      }),
      removeAllRanges: () => {},
    } as unknown as Selection)
    fireEvent.mouseUp(codePreviewContainer())

    fireEvent.click(screen.getByRole('button', { name: /引用/ }))

    expect(citationsOf()).toHaveLength(1)
    expect(citationsOf()[0]).toMatchObject({
      kind: 'code',
      sourceLabel: 'src/main.py',
      excerpt: 'omega',
    })
  })

  it('折叠选区不弹浮动按钮', () => {
    render(<FileCitationContainer filePath="src/main.py"><CodeEditor {...pyFile} onSave={onSaveMock} /></FileCitationContainer>)
    const container = codePreviewContainer()
    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: true,
      toString: () => '',
      rangeCount: 0,
      getRangeAt: () => {
        throw new Error('no ranges')
      },
      removeAllRanges: () => {},
    } as unknown as Selection)
    fireEvent.mouseUp(container)

    expect(screen.queryByRole('button', { name: /引用/ })).not.toBeInTheDocument()
  })

  it('纯空白选区不弹浮动按钮', () => {
    render(<FileCitationContainer filePath="src/main.py"><CodeEditor {...pyFile} onSave={onSaveMock} /></FileCitationContainer>)
    // isCollapsed=false 但 toString trim 后为空 → 视为无选中
    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: false,
      toString: () => '   ',
      rangeCount: 1,
      getRangeAt: () => ({ getBoundingClientRect: () => ({ left: 0, top: 0, width: 0, height: 0 }) }),
      removeAllRanges: () => {},
    } as unknown as Selection)
    fireEvent.mouseUp(codePreviewContainer())

    expect(screen.queryByRole('button', { name: /引用/ })).not.toBeInTheDocument()
  })

    it('选中后同位 click（选中序列收尾）不关闭浮条，点击浮条外（pointerdown）才收起', () => {
      render(<FileCitationContainer filePath="src/main.py"><CodeEditor {...pyFile} onSave={onSaveMock} /></FileCitationContainer>)
      const container = codePreviewContainer()
      selectInPreview(container, 'line2')
      expect(screen.getByRole('button', { name: /引用/ })).toBeInTheDocument()

      // 选中序列收尾的 click 不携带 pointerdown 前奏 → 容器守卫不触发（事件模型天然防误触）
      fireEvent.click(container)
      expect(screen.getByRole('button', { name: /引用/ })).toBeInTheDocument()

      // pointerdown 落浮条外 → document capture 守卫收起
      fireEvent.pointerDown(container)
      expect(screen.queryByRole('button', { name: /引用/ })).not.toBeInTheDocument()
    })

  it('Esc 关闭浮动按钮', () => {
    render(<FileCitationContainer filePath="src/main.py"><CodeEditor {...pyFile} onSave={onSaveMock} /></FileCitationContainer>)
    selectInPreview(codePreviewContainer(), 'line1')
    expect(screen.getByRole('button', { name: /引用/ })).toBeInTheDocument()

    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('button', { name: /引用/ })).not.toBeInTheDocument()
  })

  it('浮动按钮 × 关闭（代码预览分支）', () => {
    render(<FileCitationContainer filePath="src/main.py"><CodeEditor {...pyFile} onSave={onSaveMock} /></FileCitationContainer>)
    selectInPreview(codePreviewContainer(), 'line1')
    fireEvent.click(screen.getByLabelText('关闭'))
    expect(screen.queryByRole('button', { name: /引用/ })).not.toBeInTheDocument()
  })

  it('切换文件时重置浮动按钮', () => {
    const { rerender } = render(<FileCitationContainer filePath="src/main.py"><CodeEditor {...pyFile} onSave={onSaveMock} /></FileCitationContainer>)
    selectInPreview(codePreviewContainer(), 'line1')
    expect(screen.getByRole('button', { name: /引用/ })).toBeInTheDocument()

    rerender(<FileCitationContainer filePath="src/other.py"><CodeEditor filePath="src/other.py" content="x\n" onSave={onSaveMock} /></FileCitationContainer>)
    expect(screen.queryByRole('button', { name: /引用/ })).not.toBeInTheDocument()
  })
})

describe('CodeEditor 选中引用浮动按钮（Markdown 与只读分支）', () => {
  it('Markdown 预览选中 → 浮动按钮 × 关闭', () => {
    const md = { filePath: 'docs/README.md', content: '# 标题\n\n正文段落内容\n' }
    render(<FileCitationContainer filePath="docs/README.md"><CodeEditor {...md} onSave={onSaveMock} /></FileCitationContainer>)
    const container = screen.getByTestId('md').parentElement as HTMLElement
    selectInPreview(container, '正文段落内容')
    expect(screen.getByRole('button', { name: /引用/ })).toBeInTheDocument()

    fireEvent.click(screen.getByLabelText('关闭'))
    expect(screen.queryByRole('button', { name: /引用/ })).not.toBeInTheDocument()
  })

  it('只读文件选中 → 浮动按钮 × 关闭（只读预览分支）', () => {
    render(<FileCitationContainer filePath="src/main.py"><CodeEditor {...pyFile} onSave={onSaveMock} readOnly /></FileCitationContainer>)
    const container = codePreviewContainer()
    selectInPreview(container, 'line2')
    expect(screen.getByRole('button', { name: /引用/ })).toBeInTheDocument()

    fireEvent.click(screen.getByLabelText('关闭'))
    expect(screen.queryByRole('button', { name: /引用/ })).not.toBeInTheDocument()
  })
})

describe('CodeEditor 文件名语言识别边缘', () => {
  it('dotfile：.env 整名作扩展名 → bash（可编辑，语言入工具栏）', () => {
    render(<FileCitationContainer filePath="conf/.env"><CodeEditor filePath="conf/.env" content="k=v" onSave={onSaveMock} /></FileCitationContainer>)
    expect(screen.getByText('.env')).toBeInTheDocument()
    expect(screen.getByText('bash')).toBeInTheDocument()
  })

  it('无扩展名 Makefile：语言回退 text（不可编辑 → 只读预览，语言在高亮层）', () => {
    render(<FileCitationContainer filePath="conf/Makefile"><CodeEditor filePath="conf/Makefile" content="k=v" onSave={onSaveMock} /></FileCitationContainer>)
    expect(screen.getByText('（只读预览）')).toBeInTheDocument()
    expect(screen.getByTestId('highlighter').getAttribute('data-language')).toBe('text')
  })
})

describe('CodeEditor 保存状态边缘', () => {
  it('保存进行中：按钮显示保存中...并禁用（防重复提交）', () => {
    onSaveMock.mockReturnValue(new Promise<boolean>(() => {}))
    render(<FileCitationContainer filePath="src/main.py"><CodeEditor {...pyFile} onSave={onSaveMock} /></FileCitationContainer>)
    fireEvent.click(screen.getByRole('button', { name: /编辑/ }))
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'draft' } })
    fireEvent.click(screen.getByRole('button', { name: /^保存$/ }))

    expect(screen.getByRole('button', { name: /保存中/ })).toBeDisabled()
  })

  it('非 dirty 时点击保存（禁用态兜底触发）不调用保存回调', () => {
    render(<FileCitationContainer filePath="src/main.py"><CodeEditor {...pyFile} onSave={onSaveMock} /></FileCitationContainer>)
    fireEvent.click(screen.getByRole('button', { name: /编辑/ }))
    const saveBtn = screen.getByRole('button', { name: /^保存$/ })
    expect(saveBtn).toBeDisabled()
    fireEvent.click(saveBtn)
    expect(onSaveMock).not.toHaveBeenCalled()
  })
})

describe('CodeEditor 外部变更与滚动', () => {
  it('大文件降级（内容容器已卸载）时外部变更静默同步不崩溃', () => {
    let notify: ((c: string, s?: number) => void) | undefined
    subscribeMock.mockImplementation((_id, cb) => {
      notify = cb
      return () => {}
    })
    const { rerender } = render(
      <CodeEditor {...pyFile} tabId="tab-large" onSave={onSaveMock} />,
    )
    rerender(
      <CodeEditor {...pyFile} content="x" size={2_000_000} tabId="tab-large" onSave={onSaveMock} />,
    )
    expect(screen.getByText('文件过大，无法编辑')).toBeInTheDocument()

    expect(() => act(() => notify!('fresh', 1))).not.toThrow()
    expect(screen.getByText('文件过大，无法编辑')).toBeInTheDocument()
  })

  it('textarea 滚动同步到语法高亮层 pre', () => {
    render(<FileCitationContainer filePath="src/main.py"><CodeEditor {...pyFile} onSave={onSaveMock} /></FileCitationContainer>)
    fireEvent.click(screen.getByRole('button', { name: /编辑/ }))
    const textarea = screen.getByRole('textbox') as HTMLTextAreaElement
    const pre = document.querySelector('pre[aria-hidden="true"]') as HTMLElement

    textarea.scrollTop = 33
    textarea.scrollLeft = 6
    fireEvent.scroll(textarea)

    expect(pre.scrollTop).toBe(33)
    expect(pre.scrollLeft).toBe(6)
  })

  it('大文件边界：size 恰为 1MB 不降级，content 长度超 1MB（无 size）降级', () => {
    const { unmount } = render(
      <CodeEditor {...pyFile} content="x" size={1_000_000} onSave={onSaveMock} />,
    )
    expect(screen.queryByText('文件过大，无法编辑')).not.toBeInTheDocument()
    unmount()

    render(
      <CodeEditor
        {...pyFile}
        content={'x'.repeat(1_000_001)}
        onSave={onSaveMock}
      />,
    )
    expect(screen.getByText('文件过大，无法编辑')).toBeInTheDocument()
  })
})
