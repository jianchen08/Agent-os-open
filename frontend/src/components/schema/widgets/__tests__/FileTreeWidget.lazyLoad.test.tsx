/** @feature FP-0.2.四/五 懒加载文件树（workspace 单层列举契约） @ci frontend-test */
/**
 * FileTreeWidget workspace:// 懒加载契约（对齐后端 file-tree 单层语义）：
 * - 根层只渲染一层；目录/链接节点可展开，展开时按 path 发一次单层请求
 * - 已拉取层（含空层）不重复请求（性质：每目录至多一次请求）
 * - 根层截断标记渲染截断提示；子层失败在该目录节点如实呈现错误
 */
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { describe, expect, it, vi, beforeEach } from 'vitest'
const mockGet = vi.fn()
vi.mock('@/services/api/client', () => ({
  default: { get: (...args: unknown[]) => mockGet(...args) },
}))
vi.mock('@/services/api/tasks', () => ({
  pauseTask: vi.fn(),
  resumeTask: vi.fn(),
}))
vi.mock('@/services/schema/parser', () => ({
  parseDataSourceRef: (ref: string) => ({ endpoint: ref, params: {} }),
  resolveDataSource: (ref: { endpoint: string }) => ({ endpoint: ref.endpoint, params: {} }),
}))
vi.mock('@/stores/layoutModeStore', () => ({
  useLayoutModeStore: { getState: () => ({ workspaceTabs: [], setActiveTab: vi.fn(), addWorkspaceTab: vi.fn() }), setState: vi.fn() },
}))
vi.mock('../CreateTaskFormModal', () => ({
  CreateTaskFormModal: () => null,
}))
vi.mock('../FileTreeContextMenu', () => ({
  FileTreeContextMenu: () => null,
}))
import { FileTreeWidget } from '../FileTreeWidget'

const ROOT = [
  { name: 'a.txt', type: 'file', path: 'a.txt' },
  { name: 'sub', type: 'directory', path: 'sub' },
  { name: 'node_modules', type: 'link', path: 'node_modules' },
]

describe('FileTreeWidget workspace 懒加载', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('根层单层渲染不递归；展开目录按 path 拉一层，已拉取层不重复请求', async () => {
    mockGet
      .mockResolvedValueOnce({ data: { entries: ROOT, truncated: false } })
      .mockResolvedValueOnce({
        data: { entries: [{ name: 'b.md', type: 'file', path: 'sub/b.md' }], truncated: false },
      })

    render(<FileTreeWidget dataSource="workspace://t1" nodeTitleField="name" expandLevel={0} />)

    expect(await screen.findByText('a.txt')).toBeInTheDocument()
    expect(screen.getByText('sub')).toBeInTheDocument()
    expect(screen.getByText('node_modules')).toBeInTheDocument()
    // 根层不递归：子层内容不出现
    expect(screen.queryByText('b.md')).not.toBeInTheDocument()

    fireEvent.click(screen.getByText('sub'))
    await waitFor(() => expect(screen.getByText('b.md')).toBeInTheDocument(), { timeout: 5000 })
    expect(mockGet).toHaveBeenNthCalledWith(2, 'workspace://t1', { params: { path: 'sub' } })

    // 收起再展开：已拉取层不重复请求（每目录至多一次请求的性质断言）
    fireEvent.click(screen.getByText('sub'))
    fireEvent.click(screen.getByText('sub'))
    await waitFor(() => expect(screen.getByText('b.md')).toBeInTheDocument(), { timeout: 5000 })
    expect(mockGet).toHaveBeenCalledTimes(2)
  })

  it('链接节点可展开并按 path 列目标第一层', async () => {
    mockGet
      .mockResolvedValueOnce({
        data: { entries: [ROOT[2]], truncated: false },
      })
      .mockResolvedValueOnce({
        data: {
          entries: [{ name: 'react', type: 'directory', path: 'node_modules/react' }],
          truncated: false,
        },
      })

    render(<FileTreeWidget dataSource="workspace://t1" nodeTitleField="name" expandLevel={0} />)

    expect(await screen.findByText('node_modules')).toBeInTheDocument()
    fireEvent.click(screen.getByText('node_modules'))
    await waitFor(() => expect(screen.getByText('react')).toBeInTheDocument(), { timeout: 5000 })
    expect(mockGet).toHaveBeenNthCalledWith(2, 'workspace://t1', { params: { path: 'node_modules' } })
  })

  it('根层截断渲染提示；子层失败在该目录节点呈现错误而非伪装空目录', async () => {
    mockGet
      .mockResolvedValueOnce({ data: { entries: ROOT, truncated: true } })
      .mockRejectedValueOnce(new Error('boom layer'))

    render(<FileTreeWidget dataSource="workspace://t1" nodeTitleField="name" expandLevel={0} />)

    expect(await screen.findByText('目录过大，仅显示部分条目')).toBeInTheDocument()

    fireEvent.click(screen.getByText('sub'))
    await waitFor(() => expect(screen.getByText(/boom layer/)).toBeInTheDocument(), { timeout: 5000 })
  })
  it('箭头（chevron）点击展开未加载目录同样触发懒加载', async () => {
    mockGet
      .mockResolvedValueOnce({ data: { entries: [{ name: 'only', type: 'directory', path: 'only' }], truncated: false } })
      .mockResolvedValueOnce({ data: { entries: [{ name: 'inner.log', type: 'file', path: 'only/inner.log' }], truncated: false } })

    render(<FileTreeWidget dataSource="workspace://t5" title="t5" nodeTitleField="name" expandLevel={0} />)
    expect(await screen.findByText('only')).toBeInTheDocument()

    // 行内第一个按钮 = 展开箭头：此前箭头只切展开态不拉子层，目录展开后子项空白
    const chevron = screen.getByText('only').closest('div.group')?.querySelector('button')
    if (!chevron) throw new Error('chevron button not found')
    fireEvent.click(chevron)

    await waitFor(() => expect(screen.getByText('inner.log')).toBeInTheDocument(), { timeout: 5000 })
    expect(mockGet).toHaveBeenNthCalledWith(2, 'workspace://t5', { params: { path: 'only' } })
  })

  it('恢复展开状态：展开链上每层各补拉一次（深层不依赖用户逐层点击）', async () => {
    localStorage.setItem('tree_expanded_default_t3', '["top","top/deep"]')
    const layer = (entries: Array<{ name: string; type: string; path: string }>) => ({
      data: { entries, truncated: false },
    })
    mockGet.mockImplementation((_url: string, cfg?: { params?: { path?: string } }) => {
      switch (cfg?.params?.path) {
        case 'top':
          return Promise.resolve(layer([{ name: 'deep', type: 'directory', path: 'top/deep' }]))
        case 'top/deep':
          return Promise.resolve(layer([{ name: 'f.md', type: 'file', path: 'top/deep/f.md' }]))
        default:
          return Promise.resolve(layer([{ name: 'top', type: 'directory', path: 'top' }]))
      }
    })

    render(<FileTreeWidget dataSource="workspace://t3" title="t3" nodeTitleField="name" expandLevel={0} />)

    expect(await screen.findByText('top')).toBeInTheDocument()
    await waitFor(() => expect(screen.getByText('f.md')).toBeInTheDocument(), { timeout: 5000 })
    // 恢复展开链上每层恰好各一次单层请求（性质断言：根层+top+deep 共 3 次）
    expect(mockGet).toHaveBeenCalledWith('workspace://t3', { params: { path: 'top' } })
    expect(mockGet).toHaveBeenCalledWith('workspace://t3', { params: { path: 'top/deep' } })
    expect(mockGet).toHaveBeenCalledTimes(3)
  })

  it('懒加载源空根层不发宽域回退请求（严格单层契约）', async () => {
    mockGet.mockResolvedValue({ data: { entries: [], truncated: false } })

    render(<FileTreeWidget dataSource="workspace://t4" sessionId="s1" title="t4" nodeTitleField="name" expandLevel={0} />)

    expect(await screen.findByText('暂无树形数据')).toBeInTheDocument()
    expect(mockGet).toHaveBeenCalledTimes(1)
  })
  it('在飞请求期间折叠再展开不重复请求（in-flight 合并）', async () => {
    let resolveSlow!: (v: { data: { entries: Array<{ name: string; type: string; path: string }>; truncated: boolean } }) => void
    mockGet
      .mockResolvedValueOnce({ data: { entries: [{ name: 'slow', type: 'directory', path: 'slow' }], truncated: false } })
      .mockImplementationOnce(() => new Promise((resolve) => { resolveSlow = resolve }))

    render(<FileTreeWidget dataSource="workspace://t6" title="t6" nodeTitleField="name" expandLevel={0} />)
    expect(await screen.findByText('slow')).toBeInTheDocument()

    // 展开（请求在飞）→ 折叠 → 再展开：不得重复发请求
    fireEvent.click(screen.getByText('slow'))
    fireEvent.click(screen.getByText('slow'))
    fireEvent.click(screen.getByText('slow'))

    resolveSlow({ data: { entries: [{ name: 'x.txt', type: 'file', path: 'slow/x.txt' }], truncated: false } })
    await waitFor(() => expect(screen.getByText('x.txt')).toBeInTheDocument(), { timeout: 5000 })
    // 性质断言：整轮仅根层 + 慢层各 1 次 = 2 次请求
    expect(mockGet).toHaveBeenCalledTimes(2)
  })

})
