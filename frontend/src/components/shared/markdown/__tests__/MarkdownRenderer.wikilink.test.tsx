/** @feature FP-0.2.四 前端Schema | @ci frontend-test */
/**
 * MarkdownRenderer 双链渲染 + 点击跳转契约测试（AC-M2 渲染面）
 *
 * 行为断言（用户可观察）：
 * - `[[目标]]` / `[[目标|别名]]` 渲染成可点击 a[href^="/wiki/"]，别名走显示裁定；
 * - href 载荷 = 目标原文（doc_id 形态不发明路径——MF-1，真实路径点击时经投影解析）；
 * - 占位写法示例与 ![[嵌入]] 降级为非链接元素且保留原始字面；
 * - 点击 /wiki/ 锚点 → resolveWikiTarget 解析 → openFile；失败走 reportError 可见
 *   （MF-3：点了没反应是本方案要消灭的 P0 形态）；
 * - 普通链接（外链/相对路径）不受拦截影响。
 */
import { fireEvent, render, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { reportError } from '@/services/errorReporting'
import { openFile } from '@/services/fileOpener'
import { MarkdownRenderer } from '../MarkdownRenderer'

vi.mock('@/services/fileOpener', () => ({
  openFile: vi.fn(async () => ({ success: true, editor: 'builtin' as const })),
}))

vi.mock('@/services/errorReporting', () => ({
  reportError: vi.fn(),
  ErrorSeverity: { ERROR: 'error', WARNING: 'warning', INFO: 'info', CRITICAL: 'critical' },
  ErrorType: { CLIENT: 'client', NETWORK: 'network', API: 'api', UNKNOWN: 'unknown' },
}))

/** 投影解析 mock：默认路径形态直通；doc_id 用例逐个覆写 */
const projMock = vi.hoisted(() => ({
  resolveWikiTarget: vi.fn(async (p: string) => p),
  // NF-3 文案同款化：catch 路径断言需真函数（与生产同文案）
  projectionGuideMessage: (m: string) => `反向链接索引尚未生成（${m}）。在仓库根运行 python scripts/graph_aggregate.py 生成（graph-check 门禁每次运行也会自动产出）。`,
}))
vi.mock('../backlinksProjection', () => projMock)

describe('MarkdownRenderer — 双链渲染（AC-M2）', () => {
  beforeEach(() => {
    vi.mocked(openFile).mockClear()
    vi.mocked(reportError).mockClear()
    projMock.resolveWikiTarget.mockClear()
    projMock.resolveWikiTarget.mockImplementation(async (p: string) => p)
  })

  it('AC-M2-12 三段式渲染为可点击锚点，显示目标本身', () => {
    const { container } = render(
      <MarkdownRenderer content="契约见 [[docs/decisions/x.md|真值|设计真值]]。" />,
    )
    const anchor = container.querySelector('a[href="/wiki/docs%2Fdecisions%2Fx.md"]')
    expect(anchor).not.toBeNull()
    expect(anchor!.textContent).toBe('docs/decisions/x.md')
  })

  it('AC-M2-13 两段式别名渲染为锚点且显示别名（CJK 目标 href 正确编码）', () => {
    const { container } = render(
      <MarkdownRenderer content="配方 [[docs/working/配方.md|装机维护]] 与 [[a/b.md|显示文本]]" />,
    )
    const first = container.querySelector('a[href="/wiki/docs%2Fworking%2F%E9%85%8D%E6%96%B9.md"]')
    expect(first).not.toBeNull()
    expect(first!.textContent).toBe('装机维护')
    const second = container.querySelector('a[href="/wiki/a%2Fb.md"]')
    expect(second!.textContent).toBe('显示文本')
  })

  it('AC-M2-14 占位写法示例与嵌入降级：无锚点且字面保留', () => {
    const { container } = render(
      <MarkdownRenderer content="示例 [[目标|关系|说明]] 嵌入 ![[note]] 占位 [[doc_id]]" />,
    )
    expect(container.querySelector('a')).toBeNull()
    expect(container.textContent).toContain('[[目标|关系|说明]]')
    expect(container.textContent).toContain('![[note]]')
    expect(container.textContent).toContain('[[doc_id]]')
  })

  it('AC-M2-15 点击路径形态锚点：解析直通后委托 openFile（解码路径），不整窗导航', async () => {
    const { container } = render(
      <MarkdownRenderer content="见 [[docs/decisions/x.md|真值|说明]]" />,
    )
    const anchor = container.querySelector('a[href="/wiki/docs%2Fdecisions%2Fx.md"]')!
    const event = new MouseEvent('click', { bubbles: true, cancelable: true })
    anchor.dispatchEvent(event)
    expect(event.defaultPrevented).toBe(true)
    await waitFor(() => expect(openFile).toHaveBeenCalledTimes(1))
    expect(openFile).toHaveBeenCalledWith('docs/decisions/x.md')
    // 路径形态不查投影（零网络）
    expect(projMock.resolveWikiTarget).toHaveBeenCalledWith('docs/decisions/x.md')
  })

  it('AC-M2-16 点击 CJK 编码锚点：openFile 收到解码后的原始路径', async () => {
    const { container } = render(<MarkdownRenderer content="[[docs/working/配方.md]]" />)
    const anchor = container.querySelector(
      'a[href="/wiki/docs%2Fworking%2F%E9%85%8D%E6%96%B9.md"]',
    )!
    fireEvent.click(anchor)
    await waitFor(() => expect(openFile).toHaveBeenCalledWith('docs/working/配方.md'))
  })

  it('AC-M2-17 普通链接不受拦截：openFile 不被调用（既有行为零变化）', () => {
    const { container } = render(<MarkdownRenderer content="[普通](https://a.com) 与 [本地](docs/x.md)" />)
    // 既有行为（linkSafety 默认启用，与本改动无关）：外链 = 安全按钮，
    // 相对 URL = blocked 占位 span；两者都不产出 a[href^="/wiki/"]，openFile 不被调用
    const safetyLinks = Array.from(container.querySelectorAll('[data-streamdown="link"]'))
    expect(safetyLinks.length).toBe(1)
    const blocked = Array.from(container.querySelectorAll('span[title^="Blocked URL"]'))
    expect(blocked.length).toBe(1)
    for (const el of [...safetyLinks, ...blocked]) fireEvent.click(el)
    expect(openFile).not.toHaveBeenCalled()
  })

  it('AC-M2-18 doc_id 形态 href 载荷 = doc_id 原文（渲染层不发明路径——MF-1）', () => {
    const { container } = render(
      <MarkdownRenderer content="决策 [[20261024-file-viewer-declarative]]" />,
    )
    // 旧实现发明 docs/decisions/<id>.md 路径（真实仓 20/20 未命中）——本断言对旧实现必红
    const anchor = container.querySelector('a[href="/wiki/20261024-file-viewer-declarative"]')
    expect(anchor).not.toBeNull()
    expect(anchor!.textContent).toBe('20261024-file-viewer-declarative')
  })

  it('AC-M2-18b 点击 doc_id 锚点：经投影反查真实路径后打开（索引驱动）', async () => {
    projMock.resolveWikiTarget.mockResolvedValueOnce(
      'docs/decisions/2025-12-05-agent-three-path-generation.md',
    )
    const { container } = render(
      <MarkdownRenderer content="决策 [[20251205-agent-three-path-generation]]" />,
    )
    fireEvent.click(container.querySelector('a[href^="/wiki/20251205-"]')!)
    await waitFor(() =>
      expect(openFile).toHaveBeenCalledWith(
        'docs/decisions/2025-12-05-agent-three-path-generation.md',
      ),
    )
    expect(projMock.resolveWikiTarget).toHaveBeenCalledWith('20251205-agent-three-path-generation')
  })

  it('AC-M2-18c doc_id 不在投影索引（悬空/索引过期）→ reportError 可见，不调 openFile', async () => {
    projMock.resolveWikiTarget.mockResolvedValueOnce(null)
    const { container } = render(
      <MarkdownRenderer content="决策 [[20260101-nonexistent-doc]]" />,
    )
    fireEvent.click(container.querySelector('a[href^="/wiki/20260101-"]')!)
    await waitFor(() => expect(reportError).toHaveBeenCalledTimes(1))
    expect(vi.mocked(reportError).mock.calls[0][0]).toContain('20260101-nonexistent-doc')
    expect(openFile).not.toHaveBeenCalled()
  })

  it('AC-M2-21 投影读取失败 → 上报生成指引文案（NF-3：与面板错误态同一句可操作指引）', async () => {
    projMock.resolveWikiTarget.mockRejectedValueOnce(new Error('文件不存在或不是普通文件: docs/graph/backlinks.json'))
    const { container } = render(<MarkdownRenderer content="[[20261118-steam-pool-suba]]" />)
    fireEvent.click(container.querySelector('a[href="/wiki/20261118-steam-pool-suba"]')!)
    await waitFor(() => expect(reportError).toHaveBeenCalledTimes(1))
    const msg = vi.mocked(reportError).mock.calls[0][0] as string
    expect(msg).toContain('反向链接索引尚未生成')
    expect(msg).toContain('python scripts/graph_aggregate.py')
    // 原文仅作括号内上下文插值（与面板错误态同款形态），不裸回显
    expect(msg).toContain('（文件不存在或不是普通文件: docs/graph/backlinks.json）')
  })

  it('AC-M2-19 openFile 失败 → reportError 上报（MF-3：失败可见，非静默）', async () => {
    vi.mocked(openFile).mockResolvedValueOnce({
      success: false,
      editor: 'builtin' as const,
      message: '文件不存在: docs/gone.md',
    })
    const { container } = render(<MarkdownRenderer content="[[docs/gone.md]]" />)
    fireEvent.click(container.querySelector('a[href="/wiki/docs%2Fgone.md"]')!)
    await waitFor(() => expect(reportError).toHaveBeenCalledTimes(1))
    expect(vi.mocked(reportError).mock.calls[0][0]).toContain('docs/gone.md')
  })

  it('AC-M2-20 畸形 /wiki/ 载荷（坏 % 序列）→ 解码失败 reportError，不抛异常', async () => {
    const { container } = render(<MarkdownRenderer content="[[docs/ok.md]]" />)
    const anchor = container.querySelector('a[href="/wiki/docs%2Fok.md"]')!
    anchor.setAttribute('href', '/wiki/foo%ZZ')
    expect(() => fireEvent.click(anchor)).not.toThrow()
    await waitFor(() => expect(reportError).toHaveBeenCalledTimes(1))
    expect(openFile).not.toHaveBeenCalled()

    })
  it('AC-M2-22 双链锚点剥离新窗口语义：不带 target/rel（harden 注入必须抹除）', () => {
    // ea93e2b40657：streamdown 默认 rehype-harden 给所有链接注入 target="_blank"。
    // /wiki/ 是假路由（仓内无此路由），带新窗语义时任何 preventDefault 够不到的
    // 路径（中键/壳层事件边界）都会把新窗放行——装机 Electron setWindowOpenHandler
    // 对非 http(s) 静默 deny / dev 落系统浏览器 =「不在目标文件页签打开」。
    // 对旧实现（target/_blank 透传）本断言必红。
    const { container } = render(
      <MarkdownRenderer content="见 [[docs/a/b.md]] 与 [[docs/c/d.md|别名]]" />,
    )
    const anchors = Array.from(container.querySelectorAll('a[href^="/wiki/"]'))
    expect(anchors.length).toBe(2)
    for (const a of anchors) {
      expect(a.hasAttribute('target')).toBe(false)
      expect(a.hasAttribute('rel')).toBe(false)
    }
  })

  it('AC-M2-23 中键 auxclick 同走激活链：新窗默认行为被拦 + openFile 收到解码路径', async () => {
    const { container } = render(<MarkdownRenderer content="见 [[docs/mid/click.md]]" />)
    const anchor = container.querySelector('a[href="/wiki/docs%2Fmid%2Fclick.md"]')!
    const event = new MouseEvent('auxclick', { bubbles: true, cancelable: true, button: 1 })
    anchor.dispatchEvent(event)
    // 中键默认行为（新窗打开 href）必须被拦截
    expect(event.defaultPrevented).toBe(true)
    // 拦截后同走左键激活链：目标文件页签打开（openFile 建签）
    await waitFor(() => expect(openFile).toHaveBeenCalledWith('docs/mid/click.md'))
  })

  it('AC-M2-24 auxclick 非中键（右键）不拦截：激活链不触发', () => {
    const { container } = render(<MarkdownRenderer content="见 [[docs/right/click.md]]" />)
    const anchor = container.querySelector('a[href="/wiki/docs%2Fright%2Fclick.md"]')!
    const event = new MouseEvent('auxclick', { bubbles: true, cancelable: true, button: 2 })
    anchor.dispatchEvent(event)
    // 右键 = 上下文菜单语义，不拦不放行激活链
    expect(event.defaultPrevented).toBe(false)
    expect(openFile).not.toHaveBeenCalled()
    expect(projMock.resolveWikiTarget).not.toHaveBeenCalled()
  })
})
