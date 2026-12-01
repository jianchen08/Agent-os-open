/** @feature FP-0.2.四 前端Schema | @ci frontend-test */
/**
 * BacklinksPanel 反向链接浮层契约测试（AC-M4 + 用户实测裁定 2026-11-24）
 *
 * 用户实测裁定：md 页必须单块渲染——反链面板改为浮层形态（默认收起为右上角
 * 按钮、不参与文档流分栏），展开时才拉投影；索引缺失时给可操作指引而非生硬
 * 报错（用户实测问题 1/3，2026-11-24）。
 *
 * 数据面经 backlinksProjection.loadProjection（TTL 缓存，模块 mock）。行为断言：
 * 默认收起零请求 / 展开拉取 / 空态与错误态可辨 / 错误文案带生成指引 / 条目点击
 * 与失败上报（MF-3）。
 */
import { fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { reportError } from '@/services/errorReporting'
import { openFile } from '@/services/fileOpener'
import { BacklinksPanel } from '../BacklinksPanel'

vi.mock('@/services/fileOpener', () => ({
  openFile: vi.fn(async () => ({ success: true, editor: 'builtin' as const })),
}))

vi.mock('@/services/errorReporting', () => ({
  reportError: vi.fn(),
  ErrorSeverity: { ERROR: 'error', WARNING: 'warning', INFO: 'info', CRITICAL: 'critical' },
  ErrorType: { CLIENT: 'client', NETWORK: 'network', API: 'api', UNKNOWN: 'unknown' },
}))

const projModule = vi.hoisted(() => ({
  loadProjection: vi.fn(),
  // NF-3：BacklinksPanel 现从投影模块导入共享指引函数，mock 面需同名导出
  projectionGuideMessage: (m: string) => `反向链接索引尚未生成（${m}）。在仓库根运行 python scripts/graph_aggregate.py 生成（graph-check 门禁每次运行也会自动产出）。`,
}))
vi.mock('../backlinksProjection', () => projModule)

/** 投影形态与 scripts/graph_aggregate.build_backlinks 落盘契约一致 */
const PROJECTION = {
  meta: { generated_at: '2026-11-21T00:00:00+00:00', commit: '' },
  by_target: {
    '20261121-b-doc': [
      { s: '20261121-a-doc', label: 'B 设计', path: 'docs/a.md', k: '依据', note: '设计真值' },
    ],
    'docs/c.md': [{ s: '20261121-a-doc', label: 'A', path: 'docs/a.md', k: '依据', note: '' }],
  },
  path_to_id: { 'docs/b.md': '20261121-b-doc', 'docs/c.md': 'docs/c.md' },
  id_to_path: { '20261121-b-doc': 'docs/b.md' },
}

/** 展开浮层（默认收起，测试统一先点开） */
async function openPanel(): Promise<void> {
  fireEvent.click(screen.getByRole('button', { name: /反向链接/ }))
  await screen.findByTestId('backlinks-panel-popover')
}

beforeEach(() => {
  projModule.loadProjection.mockReset()
  projModule.loadProjection.mockResolvedValue(PROJECTION)
  vi.mocked(openFile).mockClear()
  vi.mocked(openFile).mockResolvedValue({ success: true, editor: 'builtin' as const })
  vi.mocked(reportError).mockClear()
})

describe('BacklinksPanel — 反链浮层（AC-M4 + 用户裁定单块渲染）', () => {
  it('AC-M4-0 默认收起为按钮：零请求、不渲染列表（md 页单块渲染的前提）', () => {
    render(<BacklinksPanel filePath="docs/b.md" />)
    expect(screen.getByRole('button', { name: /反向链接/ })).toBeInTheDocument()
    expect(screen.queryByTestId('backlinks-panel-popover')).toBeNull()
    expect(projModule.loadProjection).not.toHaveBeenCalled()
  })

  it('AC-M4-1 展开才拉投影并列出来源条目（label/关系/说明，计数在入口按钮）', async () => {
    render(<BacklinksPanel filePath="docs/b.md" />)
    expect(projModule.loadProjection).not.toHaveBeenCalled()
    await openPanel()
    expect(projModule.loadProjection).toHaveBeenCalledTimes(1)
    // 计数在入口按钮（popover 只承载条目列表）
    expect(screen.getByTestId('backlinks-toggle').textContent).toContain('(1)')
    expect(await screen.findByText('B 设计')).toBeInTheDocument()
    expect(screen.getByText(/依据/)).toBeInTheDocument()
    expect(screen.getByText(/设计真值/)).toBeInTheDocument()
  })

  it('AC-M4-2 点击条目打开来源文档（openFile 收到来源仓库路径）', async () => {
    render(<BacklinksPanel filePath="docs/c.md" />)
    await openPanel()
    fireEvent.click(await screen.findByText('A'))
    await vi.waitFor(() => expect(openFile).toHaveBeenCalledTimes(1))
    expect(openFile).toHaveBeenCalledWith('docs/a.md')
  })

  it('AC-M4-3 路径不在索引（任务工作区文件/未被引用）→ 无浮层（浮层只承载反链条目）', async () => {
    // 用户实测裁定 2026-11-27：浮空框是显示反向链接的——无反链不渲染浮层卡片，
    // 「无反向链接」空态文案不属于浮层内容；信息由按钮计数 (0) 传达。
    render(<BacklinksPanel filePath="docs/other.md" />)
    await openPanel()
    await vi.waitFor(() =>
      expect(screen.getByRole('button', { name: /反向链接/ }).textContent).toContain('(0)'),
    )
    expect(screen.queryByTestId('backlinks-panel-popover')).toBeNull()
  })

  it('AC-M4-4 投影不可用 → 可理解指引（含生成命令），不甩生硬报错（用户问题 1）', async () => {
    projModule.loadProjection.mockRejectedValue(new Error('文件不存在或不是普通文件'))
    render(<BacklinksPanel filePath="docs/b.md" />)
    await openPanel()
    const alert = await screen.findByRole('alert')
    // 文案必须：①说明是什么没就绪 ②给出可操作的生成命令（旧文案只回显端点错误）
    expect(alert.textContent).toContain('反向链接')
    expect(alert.textContent).toContain('graph_aggregate')
    expect(alert.textContent).toContain('python scripts/graph_aggregate.py')
  })

  it('AC-M4-5 投影 JSON 损坏（解析抛错）→ 同样落指引型错误态', async () => {
    projModule.loadProjection.mockRejectedValue(new SyntaxError('Unexpected token'))
    render(<BacklinksPanel filePath="docs/b.md" />)
    await openPanel()
    expect((await screen.findByRole('alert')).textContent).toContain('graph_aggregate')
  })

  it('AC-M4-6 展开态可收起：再点按钮浮层消失（正文回到单块）', async () => {
    render(<BacklinksPanel filePath="docs/b.md" />)
    await openPanel()
    await screen.findByText('B 设计')
    fireEvent.click(screen.getByRole('button', { name: /反向链接/ }))
    expect(screen.queryByTestId('backlinks-panel-popover')).toBeNull()
  })

  it('AC-M4-7 展开态换文件：filePath 变化后按新路径取反链', async () => {
    const { rerender } = render(<BacklinksPanel filePath="docs/b.md" />)
    await openPanel()
    await screen.findByText('B 设计')
    rerender(<BacklinksPanel filePath="docs/other.md" />)
    // 换到无反链文件 → 浮层收起（无内容不渲染），按钮计数归 (0)
    await vi.waitFor(() =>
      expect(screen.getByRole('button', { name: /反向链接/ }).textContent).toContain('(0)'),
    )
    expect(screen.queryByTestId('backlinks-panel-popover')).toBeNull()
  })

  it('AC-M4-9 浮层 Esc 关闭（键盘用户逃逸路径，NF-4）', async () => {
    render(<BacklinksPanel filePath="docs/b.md" />)
    await openPanel()
    expect(screen.getByTestId('backlinks-panel-popover')).toBeInTheDocument()
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByTestId('backlinks-panel-popover')).toBeNull()
  })

  it('AC-M4-10 点击浮层外关闭（鼠标用户逃逸路径，NF-4）', async () => {
    render(
      <div>
        <div data-testid="outside">正文区</div>
        <BacklinksPanel filePath="docs/b.md" />
      </div>,
    )
    await openPanel()
    expect(screen.getByTestId('backlinks-panel-popover')).toBeInTheDocument()
    // 点在面板外（正文区）→ 收起
    fireEvent.pointerDown(screen.getByTestId('outside'))
    expect(screen.queryByTestId('backlinks-panel-popover')).toBeNull()
    // 收起后监听已卸载：再按 Esc 不报错、不重新展开
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByTestId('backlinks-panel-popover')).toBeNull()
  })

  it('AC-M4-8 条目打开失败 → reportError 上报（MF-3：失败不得静默）', async () => {
    vi.mocked(openFile).mockResolvedValueOnce({
      success: false,
      editor: 'builtin' as const,
      message: '目标不存在: docs/a.md',
    })
    render(<BacklinksPanel filePath="docs/c.md" />)
    await openPanel()
    fireEvent.click(await screen.findByText('A'))
    await vi.waitFor(() => expect(reportError).toHaveBeenCalledTimes(1))
    expect(vi.mocked(reportError).mock.calls[0][0]).toContain('docs/a.md')
  })
})
