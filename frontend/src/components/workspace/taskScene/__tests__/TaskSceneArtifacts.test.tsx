/** @feature FP-0.2.四 前端Schema（任务现场） @vision V6 可即用 @ci frontend-test */
/**
 * 产物面板测试（任务现场批 4）。
 *
 * 判据（方案 §3.4/§3.5 + 组件头注释）：
 * 1. 变更清单按 file_write 聚合：新增/修改/删除三态徽标、末轮 +N -M、多轮「N 轮」
 * 2. 展开行（L1）：产出工具、首末净差（LCS 展开才算）、首末内容 diff、
 *    历史轮次（L2）逐轮摘要与增删；再点收起
 * 3. 打开文件按钮：注入回调优先；未注入回落全局注册表回调
 * 4. 悬浮标记：不可内嵌类型给「可查看」/超 5MB 给「大文件」角标；删除行无打开按钮
 */
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { TaskSceneArtifacts } from '@/components/workspace/taskScene/TaskSceneArtifacts'
import type { SceneActivity } from '@/components/workspace/taskScene/sceneActivities'
import type * as toolCardRegistry from '@/utils/toolCardRegistry'

vi.mock('@/components/schema/widgets/FileTreeWidget', () => ({
  FileTreeWidget: vi.fn(({ dataSource, nodeTitleField }: { dataSource: string; nodeTitleField?: string }) => (
    <div data-testid="file-tree-stub" data-source={dataSource} data-title-field={nodeTitleField ?? ''} />
  )),
}))

const mockGlobalOpen = vi.fn()
vi.mock('@/utils/toolCardRegistry', async (importOriginal) => ({
  ...(await importOriginal<typeof toolCardRegistry>()),
  getGlobalOpenFileCallback: vi.fn(() => mockGlobalOpen),
}))

let callSeq = 0

function writeActivity(p: {
  path: string
  oldContent: string | null
  newContent: string | null
  added?: number
  removed?: number
  size?: number
}): SceneActivity {
  callSeq += 1
  return {
    callId: `call-w${callSeq}`,
    toolName: 'file_write',
    args: { path: p.path },
    state: 'done',
    category: 'file',
    summary: 'file_write',
    startedAt: `2026-11-16T10:0${callSeq}:00.000Z`,
    messageId: 'm1',
    resultData: {
      file: p.path,
      old_content: p.oldContent,
      new_content: p.newContent,
      ...(p.added !== undefined ? { added: p.added } : {}),
      ...(p.removed !== undefined ? { removed: p.removed } : {}),
      ...(p.size !== undefined ? { size: p.size } : {}),
    },
  } as SceneActivity
}

function deleteActivity(path: string): SceneActivity {
  callSeq += 1
  return {
    callId: `call-d${callSeq}`,
    toolName: 'delete_file',
    args: { path },
    state: 'done',
    category: 'file',
    summary: 'delete_file',
    messageId: 'm1',
    resultData: { results: [{ path, deleted: true }] },
  } as SceneActivity
}

const multiRoundWrites: SceneActivity[] = [
  writeActivity({ path: 'docs/a.md', oldContent: '', newContent: '# v1\n', added: 2, removed: 0, size: 6 }),
  writeActivity({
    path: 'docs/a.md',
    oldContent: '# v1\n',
    newContent: '# v1\n## v2\n',
    added: 1,
    removed: 0,
    size: 12,
  }),
]

describe('TaskSceneArtifacts — 变更清单（L0）', () => {
  beforeEach(() => {
    mockGlobalOpen.mockClear()
  })

  it('按路径聚合：多轮写入归一行，末轮增删与「2 轮」徽标；汇总行计数正确', () => {
    render(
      <TaskSceneArtifacts
        taskId="t1"
        activities={[
          ...multiRoundWrites,
          // 只报 added 不报 removed：L0/轮次的 -0 走 ?? 兜底
          writeActivity({ path: 'src/main.rs', oldContent: 'fn a() {}', newContent: 'fn ab() {}', added: 1, size: 20 }),
          deleteActivity('old.txt'),
        ]}
      />,
    )

    // 汇总行：a.md 首轮 old='' 判新增 → 新增 1 / 修改 1（main.rs）/ 删除 1，共 3 个文件（a.md 两轮归一）
    expect(screen.getByText('新增 1')).toBeInTheDocument()
    expect(screen.getByText('修改 1')).toBeInTheDocument()
    expect(screen.getByText('删除 1')).toBeInTheDocument()
    expect(screen.getByText('3 个文件')).toBeInTheDocument()

    const rows = screen.getAllByTestId('scene-change-row')
    expect(rows).toHaveLength(3)

    const addedRow = rows[0] as HTMLElement
    expect(within(addedRow).getByTestId('scene-change-status')).toHaveTextContent('新增')
    // 末轮上报的增删（非累计）：第二轮 +1 -0
    expect(within(addedRow).getByText('+1')).toBeInTheDocument()
    expect(within(addedRow).getByText('-0')).toBeInTheDocument()
    expect(within(addedRow).getByText('2 轮')).toBeInTheDocument()

    expect(within(rows[2] as HTMLElement).getByTestId('scene-change-status')).toHaveTextContent('删除')
    // 删除行不给打开按钮
    expect(within(rows[2] as HTMLElement).queryByTestId('scene-change-open')).toBeNull()

      // 文件行主位是真实文件名（修「未命名」）
      expect(within(rows[0] as HTMLElement).getByTestId('scene-change-name')).toHaveTextContent('a.md')
      expect(within(rows[0] as HTMLElement).getByTestId('scene-change-dir')).toHaveTextContent('docs')
      // 「其它文件（按目录）」默认收起：展开前不挂 file_tree（同一区块的第二视角）
      expect(screen.queryByTestId('file-tree-stub')).toBeNull()
      fireEvent.click(screen.getByTestId('task-scene-toggle-tree'))
      const stub = screen.getByTestId('file-tree-stub')
      expect(stub.getAttribute('data-source')).toBe('workspace://t1')
      // nodeTitleField=name 是「未命名」修复的契约锚（懒加载树节点字段是 name）
      expect(stub.getAttribute('data-title-field')).toBe('name')
  })

  it('空清单给空态文案', () => {
    render(<TaskSceneArtifacts taskId="t2" activities={[]} />)
    expect(screen.getByText('这个任务还没有写入或删除任何文件')).toBeInTheDocument()
  })
})

describe('TaskSceneArtifacts — 展开行（L1/L2）', () => {
  it('展开可见产出工具、首末净差、内容 diff 与历史轮次；再点收起', async () => {
    const user = userEvent.setup()
    render(<TaskSceneArtifacts taskId="t3" activities={multiRoundWrites} />)

    const row = screen.getByTestId('scene-change-row')
    await user.click(within(row).getByTestId('scene-change-toggle'))

    const detail = screen.getByTestId('scene-change-detail')
    expect(within(detail).getByText('产出工具 file_write')).toBeInTheDocument()
    // 首末净差：''→'# v1\n## v2\n' 展开才算 LCS（+2 -0）
    expect(within(detail).getByText('首末净差')).toBeInTheDocument()
    expect(within(detail).getAllByText('+2').length).toBeGreaterThan(0)
    // DetailBlock diff 内容（首末全文）
    expect(within(detail).getByText('## v2')).toBeInTheDocument()

    // L2 历史轮次：两轮逐轮摘要与末轮增删
    const rounds = within(detail).getByTestId('scene-change-rounds')
    expect(rounds).toHaveTextContent('写入轮次（2）')
    expect(within(rounds).getAllByText('file_write')).toHaveLength(2)
    expect(within(rounds).getAllByText('+2').length).toBe(1)
    expect(within(rounds).getAllByText('+1').length).toBe(1)

    // 再点同一路径收起
    await user.click(within(row).getByTestId('scene-change-toggle'))
    expect(screen.queryByTestId('scene-change-detail')).toBeNull()
  })

  it('展开写入过又被删的行：状态删除、无 diff 造假，如实标注只有路径', async () => {
    const user = userEvent.setup()
    render(
      <TaskSceneArtifacts
        taskId="t4"
        activities={[writeActivity({ path: 'tmp/x.log', oldContent: 'a', newContent: 'b' }), deleteActivity('tmp/x.log')]}
      />,
    )
    const row = screen.getByTestId('scene-change-row')
    expect(within(row).getByTestId('scene-change-status')).toHaveTextContent('删除')
    await user.click(within(row).getByTestId('scene-change-toggle'))
    expect(screen.getByTestId('scene-change-detail')).toHaveTextContent('已删除（只有路径')
  })

  it('展开内容缺失（old/new 任一 null）的行：不展示 diff，给如实缺省说明', async () => {
    const user = userEvent.setup()
    render(
      <TaskSceneArtifacts
        taskId="t5"
        activities={[writeActivity({ path: 'src/nocontent.py', oldContent: null, newContent: 'print(1)' })]}
      />,
    )
    await user.click(within(screen.getByTestId('scene-change-row')).getByTestId('scene-change-toggle'))
    expect(screen.getByTestId('scene-change-detail')).toHaveTextContent('工具结果未带改前/改后全文')
  })
})

describe('TaskSceneArtifacts — 打开文件与悬浮标记', () => {
  it('注入 onOpenFile 时打开按钮走注入回调（53-57 注入分支）', async () => {
    const user = userEvent.setup()
    const onOpenFile = vi.fn()
    render(
      <TaskSceneArtifacts
        taskId="t6"
        activities={[writeActivity({ path: 'docs/relay.md', oldContent: '', newContent: 'x' })]}
        onOpenFile={onOpenFile}
      />,
    )
    await user.click(screen.getByTestId('scene-change-open'))
    expect(onOpenFile).toHaveBeenCalledWith('docs/relay.md')
    expect(mockGlobalOpen).not.toHaveBeenCalled()
  })

  it('未注入时回落全局注册表回调（57）', async () => {
    const user = userEvent.setup()
    render(
      <TaskSceneArtifacts
        taskId="t7"
        activities={[writeActivity({ path: 'docs/fallback.md', oldContent: '', newContent: 'x' })]}
      />,
    )
    await user.click(screen.getByTestId('scene-change-open'))
    expect(mockGlobalOpen).toHaveBeenCalledWith('docs/fallback.md', 't7')
  })

  it('不可内嵌类型给「可查看」角标；超 5MB 给「大文件」warning 角标', () => {
    render(
      <TaskSceneArtifacts
        taskId="t8"
        activities={[
          writeActivity({ path: 'bin/tool.bin', oldContent: 'x', newContent: 'xy', size: 1024 }),
          writeActivity({
            path: 'bin/huge.dat',
            oldContent: 'x',
            newContent: 'xy',
            size: 6 * 1024 * 1024,
          }),
        ]}
      />,
    )
    const rows = screen.getAllByTestId('scene-change-row')
    const badges = [
      ...within(rows[0] as HTMLElement).getAllByTestId('scene-badge'),
      ...within(rows[1] as HTMLElement).getAllByTestId('scene-badge'),
    ]
    expect(badges.map((b) => b.textContent)).toEqual(['可查看', '大文件'])
  })

  it('白名单内类型（.md）不给悬浮角标', () => {
    render(
      <TaskSceneArtifacts
        taskId="t9"
        activities={[writeActivity({ path: 'docs/inline.md', oldContent: '', newContent: 'ok' })]}
      />,
    )
    const mdRow = screen.getByTestId('scene-change-row')
    expect(within(mdRow).queryByTestId('scene-badge')).toBeNull()
  })
})

describe('TaskSceneArtifacts — 历史不完整提示（问题 B 修复面：窗口外修改不可见须如实告知）', () => {
  it('historyIncomplete=true 且空清单 → 空态说明历史可能未加载（不说谎「没有修改」）', () => {
    render(<TaskSceneArtifacts taskId="t10" activities={[]} historyIncomplete />)
    expect(screen.getByText(/更早的历史消息未加载/)).toBeInTheDocument()
    expect(screen.queryByText('这个任务还没有写入或删除任何文件')).toBeNull()
  })

  it('historyIncomplete=true 且有条目 → 汇总条带历史未完整提示条', () => {
    render(
      <TaskSceneArtifacts
        taskId="t11"
        activities={[writeActivity({ path: 'a.md', oldContent: '', newContent: 'x' })]}
        historyIncomplete
      />,
    )
    expect(screen.getByTestId('scene-history-incomplete')).toBeInTheDocument()
  })

  it('historyIncomplete 缺省 → 空态保持原文案（对照组：完整历史不说「可能未加载」）', () => {
    render(<TaskSceneArtifacts taskId="t12" activities={[]} />)
    expect(screen.getByText('这个任务还没有写入或删除任何文件')).toBeInTheDocument()
    expect(screen.queryByTestId('scene-history-incomplete')).toBeNull()
  })
})

// ── 图片产物点开看内容（灯箱）────────────────────────────────────────
// 判据（2026-11-29 用户需求「图片点开可直接查看内容而非只有文件名」）：
// 1. 图片文件行（路由真值 fileViewerRegistry image_preview）文件名可点击，
//    点击鉴权 blob 取流 → 灯箱大图，点遮罩关闭（与截图缩略图同交互）
// 2. 取流失败：点击回落图片查看器页签（全局回调带任务坐标）+ 展开区失败
//    文案可见（不静默）
// 3. 非图片行文件名保持纯展示（不误绑）；删除行不取流不绑点击
const { mockApiGet } = vi.hoisted(() => ({ mockApiGet: vi.fn() }))
vi.mock('@/services/api/client', () => ({
  apiClient: { get: (...args: unknown[]) => mockApiGet(...args) },
}))

describe('TaskSceneArtifacts — 图片产物点开看内容（灯箱）', () => {
  /** jsdom 无 createObjectURL：桩住 blob URL 生成 */
  function stubBlobUrl(): void {
    vi.stubGlobal('URL', {
      ...URL,
      createObjectURL: vi.fn(() => 'blob:mock-img'),
      revokeObjectURL: vi.fn(),
    })
  }

  beforeEach(() => {
    mockGlobalOpen.mockClear()
    mockApiGet.mockReset()
    stubBlobUrl()
  })

  it('PNG 行点文件名 → 鉴权 blob 取流 + 灯箱大图，点遮罩关闭', async () => {
    mockApiGet.mockResolvedValueOnce({
      data: new Blob(['png-bytes']),
      headers: { 'content-type': 'image/png' },
    })
    const user = userEvent.setup()
    render(
      <TaskSceneArtifacts
        taskId="ti1"
        activities={[writeActivity({ path: 'out/plot.png', oldContent: '', newContent: '\x89PNG\r\n', size: 1024 })]}
      />,
    )
    const name = screen.getByTestId('scene-change-name')
    expect(name.tagName).toBe('BUTTON')
    await user.click(name)
    expect(mockApiGet).toHaveBeenCalledWith(
      expect.stringContaining('workspaces/ti1/file-content'),
      expect.objectContaining({ responseType: 'blob' }),
    )
    expect(mockApiGet).toHaveBeenCalledWith(
      expect.stringContaining(encodeURIComponent('out/plot.png')),
      expect.anything(),
    )
    // 灯箱大图（取流异步到位自动开）
    expect(await screen.findByTestId('image-lightbox')).toBeInTheDocument()
    await user.click(screen.getByTestId('image-lightbox'))
    expect(screen.queryByTestId('image-lightbox')).toBeNull()
  })

  it('JPG 行同样可点开灯箱（第二组输入：扩展名路由判定不拟合单扩展名）', async () => {
    mockApiGet.mockResolvedValueOnce({
      data: new Blob(['jpg-bytes']),
      headers: { 'content-type': 'image/jpeg' },
    })
    const user = userEvent.setup()
    render(
      <TaskSceneArtifacts
        taskId="ti2"
        activities={[writeActivity({ path: 'shots/photo.jpg', oldContent: '', newContent: 'bin', size: 2048 })]}
      />,
    )
    await user.click(screen.getByTestId('scene-change-name'))
    expect(await screen.findByTestId('image-lightbox')).toBeInTheDocument()
  })

  it('非图片行文件名保持纯展示：点击无取流、无灯箱', async () => {
    const user = userEvent.setup()
    render(
      <TaskSceneArtifacts
        taskId="ti3"
        activities={[writeActivity({ path: 'docs/note.md', oldContent: '', newContent: 'x' })]}
      />,
    )
    const name = screen.getByTestId('scene-change-name')
    expect(name.tagName).toBe('SPAN')
    await user.click(name)
    expect(mockApiGet).not.toHaveBeenCalled()
    expect(screen.queryByTestId('image-lightbox')).toBeNull()
  })

  it('取流失败 → 点击文件名回落图片查看器（全局回调带任务坐标），不静默', async () => {
    mockApiGet.mockRejectedValueOnce(new Error('404'))
    const user = userEvent.setup()
    render(
      <TaskSceneArtifacts
        taskId="ti4"
        activities={[writeActivity({ path: 'out/gone.png', oldContent: '', newContent: 'bin' })]}
      />,
    )
    await user.click(screen.getByTestId('scene-change-name'))
    await waitFor(() =>
      expect(mockGlobalOpen).toHaveBeenCalledWith('out/gone.png', 'ti4'),
    )
  })

  it('失败态展开区有可见失败文案与「用图片查看器打开」按钮（点击走全局回调）', async () => {
    mockApiGet.mockRejectedValueOnce(new Error('404'))
    const user = userEvent.setup()
    render(
      <TaskSceneArtifacts
        taskId="ti5"
        activities={[writeActivity({ path: 'out/broken.png', oldContent: '', newContent: 'bin' })]}
      />,
    )
    await user.click(within(screen.getByTestId('scene-change-row')).getByTestId('scene-change-toggle'))
    expect(await screen.findByTestId('scene-image-failed')).toHaveTextContent('图片加载失败')
    await user.click(screen.getByTestId('scene-image-open-viewer'))
    expect(mockGlobalOpen).toHaveBeenCalledWith('out/broken.png', 'ti5')
  })

  it('非图片响应（JSON 错误信封）按失败处理，不把 JSON 字节渲染成破图', async () => {
    mockApiGet.mockResolvedValueOnce({
      data: new Blob(['{"success":false}']),
      headers: { 'content-type': 'application/json' },
    })
    const user = userEvent.setup()
    render(
      <TaskSceneArtifacts
        taskId="ti6"
        activities={[writeActivity({ path: 'out/fake.png', oldContent: '', newContent: 'bin' })]}
      />,
    )
    await user.click(screen.getByTestId('scene-change-name'))
    await waitFor(() =>
      expect(mockGlobalOpen).toHaveBeenCalledWith('out/fake.png', 'ti6'),
    )
  })

  it('删除的图片行不取流不绑点击（删除只有路径，无内容可看）', async () => {
    const user = userEvent.setup()
    render(
      <TaskSceneArtifacts
        taskId="ti7"
        activities={[deleteActivity('out/deleted.png')]}
      />,
    )
    const row = screen.getByTestId('scene-change-row')
    expect(within(row).getByTestId('scene-change-name').tagName).toBe('SPAN')
    expect(within(row).queryByTestId('scene-change-open')).toBeNull()
    await user.click(within(row).getByTestId('scene-change-name'))
    expect(mockApiGet).not.toHaveBeenCalled()
  })
})
