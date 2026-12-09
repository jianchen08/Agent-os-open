// @feature FP-T12 前端适配 | @ci: frontend-test
/**
 * FileCitationContainer 容器级引用/评审浮条测试（2026-12-01 容器级通用机制）。
 *
 * 用户裁定：悬浮组件不跟编辑器绑定——任何编辑器/预览器放进容器即自动具备
 * 选中弹浮条能力（md、代码、未来新增类型），编辑器零感知。
 *
 * 本套件锁容器契约（被测对象是容器机制本身，不是某个具体编辑器）：
 *  - 通用性：两个互不相同的「临时预览组件」放进容器 → 选中均弹浮条
 *    （证明无需为新类型改任何代码，≥2 组输入防拟合）；
 *  - 引用 → 默认快照入列（title=filePath、excerpt=定格文本、kind 按扩展名）；
 *  - 评审带意见 → 条目带 comment；
 *  - 无选区 → 不弹；
 *  - textarea（可编辑元素）内选区 → 不弹（编辑态原生选择语义，编辑豁免）；
 *  - enhancer 注册 → title/excerpt 增强；注销 → 回落默认快照。
 */

import { fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { FileCitationContainer } from '@/components/workspace/FileCitationContainer'
import {
  useFileCitationEnhancer,
  type FileCitationEnhancer,
} from '@/components/workspace/useFileCitationEnhancer'
import { useChatInputStore } from '@/stores/chatInputStore'
import { useSessionStore } from '@/stores/sessionStore'
import { mockSelection } from '@/test/fakeSelection'
import { parseCitationBlocks } from '@/utils/citationBlocks'

const DRAFT_KEY = 'sess-container-1'

const citationsOf = () => parseCitationBlocks(useChatInputStore.getState().drafts[DRAFT_KEY] ?? '')

/** 临时预览类型 A：最简纯文本组件（代表任意未来的新预览形态） */
function FakeViewerA() {
  return <div data-testid="fake-viewer-a">容器级机制的通用性验证文本甲</div>
}

/** 临时预览类型 B：带 state 与嵌套结构的组件（与 A 形状完全不同） */
function FakeViewerB() {
  const [extra] = useState('附加上下文')
  return (
    <div data-testid="fake-viewer-b">
      <div>容器级机制的通用性验证文本乙</div>
      <div>{extra}</div>
    </div>
  )
}

/** 挂 enhancer 的临时编辑器（代表 CodeEditor 类组件的协议接入） */
function FakeEnhancedViewer({ enhancer }: { enhancer: FileCitationEnhancer | null }) {
  useFileCitationEnhancer(enhancer)
  return <div data-testid="fake-enhanced-viewer">被增强的目标文本</div>
}

function renderInContainer(ui: React.ReactNode, filePath = 'docs/容器测试.md') {
  return render(<FileCitationContainer filePath={filePath}>{ui}</FileCitationContainer>)
}

/** 容器根：渲染后容器 div 包着 children，选区造在它的文本节点上 */
function containerEl(): HTMLElement {
  return screen.getByTestId('fake-viewer-a').parentElement as HTMLElement
}

beforeEach(() => {
  useSessionStore.setState({ activeSessionId: DRAFT_KEY })
  useChatInputStore.setState({ pendingInsert: null, drafts: {} })
})

afterEach(() => {
  // mockSelection 的 window.getSelection spy 逐用例恢复，防跨用例泄漏
  vi.restoreAllMocks()
})

describe('FileCitationContainer 容器级机制（任何子组件自动具备浮条）', () => {
  it('临时类型 A（纯文本组件）选中文本 → 弹浮条', () => {
    renderInContainer(<FakeViewerA />)
    expect(screen.queryByTestId('citation-float-bar')).toBeNull()
    mockSelection(containerEl(), '通用性验证文本甲')
    fireEvent.mouseUp(containerEl())
    expect(screen.getByTestId('citation-float-bar')).toBeInTheDocument()
  })

  it('临时类型 B（不同形状组件）选中文本 → 同样弹浮条（泛化性：非单点拟合）', () => {
    renderInContainer(<FakeViewerB />)
    const el = screen.getByTestId('fake-viewer-b').parentElement as HTMLElement
    mockSelection(el, '通用性验证文本乙')
    fireEvent.mouseUp(el)
    expect(screen.getByTestId('citation-float-bar')).toBeInTheDocument()
  })

  it('「引用」→ 默认快照入列（按扩展名判定 kind：.md → doc，.py → code）', () => {
    const { unmount } = renderInContainer(<FakeViewerA />, 'docs/容器测试.md')
    mockSelection(containerEl(), '通用性验证文本甲')
    fireEvent.mouseUp(containerEl())
    fireEvent.click(screen.getByText('引用'))

    let items = citationsOf()
    expect(items).toHaveLength(1)
    expect(items[0].kind).toBe('doc')
    expect(items[0].sourceLabel).toBe('docs/容器测试.md')
    expect(items[0].excerpt).toBe('通用性验证文本甲')
    // 动作后浮条关闭、选区清除
    expect(screen.queryByTestId('citation-float-bar')).toBeNull()

    unmount()
    renderInContainer(<FakeViewerA />, 'src/demo.py')
    mockSelection(containerEl(), '通用性验证文本甲')
    fireEvent.mouseUp(containerEl())
    fireEvent.click(screen.getByText('引用'))

    items = citationsOf()
    expect(items).toHaveLength(2)
    expect(items[1].kind).toBe('code')
    expect(items[1].sourceLabel).toBe('src/demo.py')
    expect(items[1].excerpt).toBe('通用性验证文本甲')
  })

  it('「评审」带意见 → 条目带 comment（与引用同链路 addCitation）', () => {
    renderInContainer(<FakeViewerA />)
    mockSelection(containerEl(), '通用性验证文本甲')
    fireEvent.mouseUp(containerEl())
    fireEvent.change(screen.getByTestId('floating-quote-comment'), {
      target: { value: '容器级评语' },
    })
    fireEvent.click(screen.getByTestId('floating-quote-review'))

    const items = citationsOf()
    expect(items).toHaveLength(1)
    expect(items[0].comment).toBe('容器级评语')
    expect(items[0].excerpt).toBe('通用性验证文本甲')
  })

  it('选区塌陷后在浮条上 mouseUp + click「评审」：Portal 事件不冒泡关闭浮条，评语正常入列', () => {
    renderInContainer(<FakeViewerA />)
    mockSelection(containerEl(), '通用性验证文本甲')
    fireEvent.mouseUp(containerEl())
    expect(screen.getByTestId('citation-float-bar')).toBeInTheDocument()

    // 模拟输入评语后文档选区塌陷，随后在 portal 浮条按钮上依次触发 mouseUp → click
    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: true,
      rangeCount: 0,
      toString: () => '',
      removeAllRanges: () => {},
    } as unknown as Selection)

    const commentInput = screen.getByTestId('floating-quote-comment')
    fireEvent.change(commentInput, { target: { value: '冒泡回归评语' } })
    fireEvent.scroll(commentInput)
    expect(screen.getByTestId('citation-float-bar')).toBeInTheDocument()

    const reviewBtn = screen.getByTestId('floating-quote-review')
    fireEvent.mouseUp(reviewBtn)
    expect(screen.getByTestId('citation-float-bar')).toBeInTheDocument()
    fireEvent.click(reviewBtn)

    const items = citationsOf()
    expect(items).toHaveLength(1)
    expect(items[0].comment).toBe('冒泡回归评语')
    expect(items[0].excerpt).toBe('通用性验证文本甲')
  })

  it('无选区 mouseUp → 不弹浮条', () => {
    renderInContainer(<FakeViewerA />)
    fireEvent.mouseUp(containerEl())
    expect(screen.queryByTestId('citation-float-bar')).toBeNull()
  })

  it('可编辑元素（textarea 与 input）内 mouseUp → 不弹浮条（即便容器存在非塌陷选区）', () => {
    function FakeEditableViewer() {
      return (
        <div>
          <span data-testid="editable-sibling-text">容器内非空选区文本</span>
          <textarea data-testid="fake-textarea" defaultValue="编辑态原生选择" readOnly />
          <input data-testid="fake-input" defaultValue="输入框原生选择" readOnly />
        </div>
      )
    }
    renderInContainer(<FakeEditableViewer />)
    const root = screen.getByTestId('file-citation-container')
    // 构造真实非塌陷选区：若缺少可编辑目标豁免，mouseUp 必会弹出浮条
    mockSelection(root, '容器内非空选区文本')

    const ta = screen.getByTestId('fake-textarea') as HTMLTextAreaElement
    ta.setSelectionRange(0, 4)
    fireEvent.mouseUp(ta)
    expect(screen.queryByTestId('citation-float-bar')).toBeNull()

    const input = screen.getByTestId('fake-input') as HTMLInputElement
    input.setSelectionRange(0, 4)
    fireEvent.mouseUp(input)
    expect(screen.queryByTestId('citation-float-bar')).toBeNull()
  })

  it('enhancer 注册 → title/excerpt 增强（CodeEditor 行号协议位）', () => {
    const enhancer: FileCitationEnhancer = {
      enhance: ({ selectedText }) => ({
        title: `docs/容器测试.md:L1-${selectedText.length}`,
        excerpt: `L1: ${selectedText}`,
      }),
    }
    renderInContainer(<FakeEnhancedViewer enhancer={enhancer} />)
    const el = screen.getByTestId('fake-enhanced-viewer').parentElement as HTMLElement
    mockSelection(el, '被增强的目标文本')
    fireEvent.mouseUp(el)
    fireEvent.click(screen.getByText('引用'))

    const items = citationsOf()
    expect(items).toHaveLength(1)
    expect(items[0].sourceLabel).toBe('docs/容器测试.md:L1-8')
    expect(items[0].excerpt).toBe('L1: 被增强的目标文本')
  })

  it('enhancer 注销（切回 null）→ 回落默认快照（协议注销即失效）', () => {
    /** 按 prop 决定是否注册 enhancer 的临时编辑器（注销路径确定性切换） */
    function TogglingViewer({ registered }: { registered: boolean }) {
      const enhancer: FileCitationEnhancer | null = registered
        ? { enhance: () => ({ title: '注入的假标题', excerpt: '注入的假摘录' }) }
        : null
      useFileCitationEnhancer(enhancer)
      return <div data-testid="fake-toggling-viewer">注销后目标文本</div>
    }
    const { rerender } = renderInContainer(<TogglingViewer registered />)
    // 同步 rerender 注销（时序确定，不依赖定时器）
    rerender(
      <FileCitationContainer filePath="docs/容器测试.md">
        <TogglingViewer registered={false} />
      </FileCitationContainer>,
    )
    const el = screen.getByTestId('fake-toggling-viewer').parentElement as HTMLElement
    mockSelection(el, '注销后目标文本')
    fireEvent.mouseUp(el)
    fireEvent.click(screen.getByText('引用'))

    const items = citationsOf()
    expect(items).toHaveLength(1)
    // enhancer 已注销 → 不再出现假标题，回落默认 filePath
    expect(items[0].sourceLabel).toBe('docs/容器测试.md')
    expect(items[0].excerpt).toBe('注销后目标文本')
  })

  it('enhancer.enhance 返回 null → 回落默认快照', () => {
    const enhancer: FileCitationEnhancer = {
      enhance: () => null,
    }
    renderInContainer(<FakeEnhancedViewer enhancer={enhancer} />)
    const el = screen.getByTestId('fake-enhanced-viewer').parentElement as HTMLElement
    mockSelection(el, '被增强的目标文本')
    fireEvent.mouseUp(el)
    fireEvent.click(screen.getByText('引用'))

    const items = citationsOf()
    expect(items).toHaveLength(1)
    expect(items[0].sourceLabel).toBe('docs/容器测试.md')
    expect(items[0].excerpt).toBe('被增强的目标文本')
  })

  it('enhancer.enhance 抛错 → 记录告警并回落默认快照，不阻断浮条', () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const enhancer: FileCitationEnhancer = {
      enhance: () => {
        throw new Error('enhancer exploded')
      },
    }
    renderInContainer(<FakeEnhancedViewer enhancer={enhancer} />)
    const el = screen.getByTestId('fake-enhanced-viewer').parentElement as HTMLElement
    mockSelection(el, '被增强的目标文本')
    fireEvent.mouseUp(el)
    expect(screen.getByTestId('citation-float-bar')).toBeInTheDocument()
    expect(warnSpy).toHaveBeenCalledTimes(1)

    fireEvent.click(screen.getByText('引用'))
    const items = citationsOf()
    expect(items).toHaveLength(1)
    expect(items[0].sourceLabel).toBe('docs/容器测试.md')
    expect(items[0].excerpt).toBe('被增强的目标文本')
  })

  it('多容器隔离：容器 A 的 enhancer 不会污染同挂的容器 B', () => {
    const enhancerA: FileCitationEnhancer = {
      enhance: () => ({ title: 'A-ENHANCED', excerpt: 'A-EXCERPT' }),
    }
    render(
      <div>
        <FileCitationContainer filePath="src/a.ts">
          <FakeEnhancedViewer enhancer={enhancerA} />
        </FileCitationContainer>
        <FileCitationContainer filePath="docs/b.md">
          <FakeViewerA />
        </FileCitationContainer>
      </div>,
    )

    const containerB = screen.getByTestId('fake-viewer-a').parentElement as HTMLElement
    mockSelection(containerB, '通用性验证文本甲')
    fireEvent.mouseUp(containerB)
    fireEvent.click(screen.getByText('引用'))

    const items = citationsOf()
    expect(items).toHaveLength(1)
    expect(items[0].kind).toBe('doc')
    expect(items[0].sourceLabel).toBe('docs/b.md')
    expect(items[0].excerpt).toBe('通用性验证文本甲')
  })

  it('filePath 变化 → 自动关闭已打开的浮条（防跨文件快照残留）', () => {
    const { rerender } = renderInContainer(<FakeViewerA />, 'docs/file-a.md')
    mockSelection(containerEl(), '通用性验证文本甲')
    fireEvent.mouseUp(containerEl())
    expect(screen.getByTestId('citation-float-bar')).toBeInTheDocument()

    rerender(
      <FileCitationContainer filePath="docs/file-b.md">
        <FakeViewerA />
      </FileCitationContainer>,
    )
    expect(screen.queryByTestId('citation-float-bar')).toBeNull()
  })
})
