// @feature: FP-0.2.文件打开 | @ci: frontend-test
/**
 * fileOpener（工具卡片"打开文件"链路）单元测试
 *
 * 工具卡片（read 卡/写卡 open_file action）点击后经全局回调进入 openFile：
 * - 按 containerTaskId（缺省 _local）拉取文件内容 → 注册编辑器数据 + 建工作区 Tab
 * - 按需加载（用户裁定 2026-10-24）：打开只拉头部 64KB 窗口（offset/limit），
 *   has_more=false 时标记全量（loadedBytes=undefined 可编辑）
 * - 已打开的文件去重（激活现有 Tab，不重复请求）
 * - 任务工作空间未命中时回退 _local 重试
 * - 失败如实返回 success=false + message（供上层 reportError 通知中心弹出，
 *   禁止静默——用户裁定 2026-10-24）
 */

/* eslint-disable import-x/order */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  FILE_OPEN_CHUNK_BYTES,
  loadMoreFileContent,
  openFile,
} from '@/services/fileOpener'
import { loadFileViewers } from '@/services/fileViewerRegistry'
import { apiClient } from '@/services/api/client'
import { WORKSPACE_SERVICE_ENDPOINTS } from '@/services/api/endpoints.generated'
import { useLayoutModeStore } from '@/stores/layoutModeStore'
import { useWidgetEventStore } from '@/stores/widgetEventStore'
import { useUIStore } from '@/stores/uiStore'
import { getFileEditorData } from '@/stores/fileEditorRegistry'

vi.mock('@/services/api/client', () => ({
  apiClient: { get: vi.fn() },
}))

const getMock = vi.mocked(apiClient.get)

function fileContentResp(content: string, opts?: { hasMore?: boolean; loaded?: number }) {
  const loaded = opts?.loaded ?? content.length
  return {
    data: {
      success: true,
      content,
      size: opts?.hasMore ? 100000 : loaded,
      loaded,
      has_more: opts?.hasMore ?? false,
    },
  }
}

const CONTENT_URL = (id: string) =>
  WORKSPACE_SERVICE_ENDPOINTS.workspaces_file_content_get.replace('{container_task_id}', id)

describe('fileOpener.openFile（工具卡片打开文件链路）', () => {
  beforeEach(() => {
    getMock.mockReset()
    useLayoutModeStore.setState({ workspaceTabs: [], activeTabId: null, visitedTabIds: [] })
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('点击后拉取头部窗口并建工作区 Tab：offset/limit 按需参数 + 注册编辑器数据', async () => {
    getMock.mockResolvedValueOnce(fileContentResp('print(1)') as never)

    const res = await openFile('src/main.py', { containerTaskId: 'task-42' })

    expect(res.success).toBe(true)
    // 按需加载：打开只拉头部 64KB 窗口（offset=0&limit=64K）
    expect(getMock).toHaveBeenCalledWith(CONTENT_URL('task-42'), {
      params: { path: 'src/main.py', offset: 0, limit: FILE_OPEN_CHUNK_BYTES },
    })

    const data = getFileEditorData('file-task-42-src_main.py')
    expect(data?.content).toBe('print(1)')
    expect(data?.containerTaskId).toBe('task-42')
    expect(data?.fileName).toBe('main.py')

    const tabs = useLayoutModeStore.getState().workspaceTabs
    expect(tabs).toHaveLength(1)
    expect(tabs[0].moduleId).toBe('__file_editor__')
    expect(tabs[0].isActive).toBe(true)
    expect(tabs[0].title).toBe('main.py')
  })

  it('has_more=false（全量小文件）→ loadedBytes 不落（全量标记，可编辑）', async () => {
    getMock.mockResolvedValueOnce(fileContentResp('tiny') as never)

    await openFile('small.txt')

    expect(getFileEditorData('file-local-small.txt')?.loadedBytes).toBeUndefined()
  })

  it('has_more=true（大文件部分加载）→ loadedBytes 记录窗口末位（partial 禁编辑依据）', async () => {
    getMock.mockResolvedValueOnce(
      fileContentResp('a'.repeat(FILE_OPEN_CHUNK_BYTES), { hasMore: true, loaded: FILE_OPEN_CHUNK_BYTES }) as never,
    )

    await openFile('big.log', { containerTaskId: 'task-42' })

    expect(getFileEditorData('file-task-42-big.log')?.loadedBytes).toBe(FILE_OPEN_CHUNK_BYTES)
  })

  it('同一文件重复打开去重：激活现有 Tab，不重复请求', async () => {
    getMock.mockResolvedValueOnce(fileContentResp('a') as never)
    await openFile('docs/a.txt', { containerTaskId: 'task-1' })
    expect(useLayoutModeStore.getState().workspaceTabs).toHaveLength(1)

    getMock.mockClear()
    await openFile('docs/a.txt', { containerTaskId: 'task-1' })

    expect(useLayoutModeStore.getState().workspaceTabs).toHaveLength(1)
    expect(getMock).not.toHaveBeenCalled()
    // 激活表达在 workspaceTabs[].isActive + visitedTabIds（懒挂载渲染来源）
    const { workspaceTabs, visitedTabIds } = useLayoutModeStore.getState()
    expect(workspaceTabs.find((t) => t.id === 'file-task-1-docs_a.txt')?.isActive).toBe(true)
    expect(visitedTabIds).toContain('file-task-1-docs_a.txt')
  })

  it('任务工作空间未命中（success=false）时回退 _local 重试（两侧同带分页参数）', async () => {
    getMock
      .mockResolvedValueOnce({ data: { success: false, message: 'not found' } } as never)
      .mockResolvedValueOnce(fileContentResp('root content') as never)

    await openFile('config/app.yaml', { containerTaskId: 'task-x' })

    expect(getMock).toHaveBeenCalledTimes(2)
    expect(getMock).toHaveBeenNthCalledWith(1, CONTENT_URL('task-x'), {
      params: { path: 'config/app.yaml', offset: 0, limit: FILE_OPEN_CHUNK_BYTES },
    })
    expect(getMock).toHaveBeenNthCalledWith(2, CONTENT_URL('_local'), {
      params: { path: 'config/app.yaml', offset: 0, limit: FILE_OPEN_CHUNK_BYTES },
    })

    const data = getFileEditorData('file-task-x-config_app.yaml')
    expect(data?.content).toBe('root content')
    expect(useLayoutModeStore.getState().workspaceTabs).toHaveLength(1)
  })

  it('未给 containerTaskId 时直接走 _local（项目根）', async () => {
    getMock.mockResolvedValueOnce(fileContentResp('local') as never)

    await openFile('README.md')

    expect(getMock).toHaveBeenCalledWith(CONTENT_URL('_local'), {
      params: { path: 'README.md', offset: 0, limit: FILE_OPEN_CHUNK_BYTES },
    })
    // tabId 仅替换路径分隔符（点号保留）
    expect(getFileEditorData('file-local-README.md')?.content).toBe('local')
  })

  it('双失败（任务空间与 _local 均 success=false）→ 如实返回 success=false + 后端 message（禁静默）', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
    getMock
      .mockResolvedValueOnce({ data: { success: false, message: 'not found' } } as never)
      .mockResolvedValueOnce({ data: { success: false, message: 'root miss' } } as never)

    const res = await openFile('missing.txt', { containerTaskId: 'task-2' })

    expect(res.success).toBe(false)
    expect(res.message).toBe('root miss')
    expect(getMock).toHaveBeenCalledTimes(2)
    expect(useLayoutModeStore.getState().workspaceTabs).toHaveLength(0)
    expect(getFileEditorData('file-local-missing.txt')).toBeUndefined()
    warnSpy.mockRestore()
  })

  it('请求异常 → 如实返回 success=false + 错误信息（不建 Tab、不抛异常）', async () => {
    getMock.mockRejectedValueOnce(new Error('network down') as never)

    const res = await openFile('gone.txt', { containerTaskId: 'task-9' })

    expect(res.success).toBe(false)
    expect(res.message).toBe('network down')
    expect(useLayoutModeStore.getState().workspaceTabs).toHaveLength(0)
    expect(getFileEditorData('file-local-gone.txt')).toBeUndefined()
  })
})

describe('fileOpener.openFile — 插件查看器声明路由（ADR 2026-10-24）', () => {
  beforeEach(() => {
    getMock.mockReset()
    useLayoutModeStore.setState({ workspaceTabs: [], activeTabId: null, visitedTabIds: [] })
    useWidgetEventStore.setState({ latest: {} })
    loadFileViewers([
      {
        plugin_id: 'pptx_viewer',
        contributes: {
          file_viewers: [
            {
              id: 'pptx_viewer',
              label: 'PPT 预览',
              extensions: ['.pptx'],
              render: {
                widget: 'webview',
                props: { pluginId: 'pptx_viewer', htmlPath: '/page/pptx', widgetId: 'pptx-live' },
              },
            },
          ],
        },
      },
    ])
  })

  afterEach(() => {
    loadFileViewers([])
    vi.restoreAllMocks()
  })

  it('插件声明命中 → 建 __file_viewer__ webview 页签（声明 props + widgetId），不发内容请求', async () => {
    const res = await openFile('slides/演示.pptx', { containerTaskId: 'task-ppt' })

    expect(res.success).toBe(true)
    expect(getMock).not.toHaveBeenCalled()
    const tabs = useLayoutModeStore.getState().workspaceTabs
    expect(tabs).toHaveLength(1)
    expect(tabs[0].moduleId).toBe('__file_viewer__')
    expect(tabs[0].component).toBe('webview')
    expect(tabs[0].props).toMatchObject({
      pluginId: 'pptx_viewer',
      htmlPath: '/page/pptx',
      widgetId: 'pptx-live',
    })
    expect(tabs[0].title).toBe('演示.pptx')
  })

  it('file.open 下行事件注入文件坐标（立即推 + 延迟重推）', async () => {
    vi.useFakeTimers()
    try {
      await openFile('slides/deck.pptx', { containerTaskId: 'task-ppt' })
      expect(useWidgetEventStore.getState().latest['pptx-live']).toMatchObject({
        widget_id: 'pptx-live',
        event: 'file.open',
        data: { path: 'slides/deck.pptx', container_task_id: 'task-ppt' },
      })
      vi.advanceTimersByTime(1600)
      // 延迟重推幂等（同坐标第二发，覆盖页面加载窗口）
      expect(useWidgetEventStore.getState().latest['pptx-live'].data).toMatchObject({
        path: 'slides/deck.pptx',
      })
    } finally {
      vi.useRealTimers()
    }
  })

  it('同文件重复打开去重：激活现有页签，不重复建签', async () => {
    await openFile('slides/deck.pptx')
    await openFile('slides/deck.pptx')
    expect(useLayoutModeStore.getState().workspaceTabs).toHaveLength(1)
  })

  it('未命中插件声明（含 .pptx 之外）→ 走内置文本链路', async () => {
    getMock.mockResolvedValueOnce(fileContentResp('notes') as never)
    const res = await openFile('slides/notes.txt')

    expect(res.success).toBe(true)
    expect(getMock).toHaveBeenCalledTimes(1)
    expect(useLayoutModeStore.getState().workspaceTabs[0].moduleId).toBe('__file_editor__')
  })
})

describe('fileOpener.loadMoreFileContent（按需加载分页推进）', () => {
  beforeEach(() => {
    getMock.mockReset()
    useLayoutModeStore.setState({ workspaceTabs: [], activeTabId: null, visitedTabIds: [] })
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  async function openPartialFile(): Promise<string> {
    getMock.mockResolvedValueOnce(
      fileContentResp('head-', { hasMore: true, loaded: 5 }) as never,
    )
    await openFile('big.log', { containerTaskId: 'task-7' })
    getMock.mockClear()
    return 'file-task-7-big.log'
  }

  it('加载更多：自 loadedBytes 续拉下一窗口并追加内容', async () => {
    const tabId = await openPartialFile()
    getMock.mockResolvedValueOnce(
      fileContentResp('tail', { hasMore: false, loaded: 9 }) as never,
    )

    const hasMore = await loadMoreFileContent(tabId)

    expect(hasMore).toBe(false)
    // 续拉从已加载字节位开始、带 limit 窗口
    expect(getMock).toHaveBeenCalledWith(CONTENT_URL('task-7'), {
      params: { path: 'big.log', offset: 5, limit: FILE_OPEN_CHUNK_BYTES },
    })
    const data = getFileEditorData(tabId)
    expect(data?.content).toBe('head-tail')
    // 读完全量 → loadedBytes 置回 undefined（全量标记，恢复可编辑）
    expect(data?.loadedBytes).toBeUndefined()
  })

  it('加载全部：不带 limit（自 offset 读到文件尾）', async () => {
    const tabId = await openPartialFile()
    getMock.mockResolvedValueOnce(
      fileContentResp('all-the-rest', { hasMore: false, loaded: 18 }) as never,
    )

    await loadMoreFileContent(tabId, { loadAll: true })

    expect(getMock).toHaveBeenCalledWith(CONTENT_URL('task-7'), {
      params: { path: 'big.log', offset: 5 },
    })
    expect(getFileEditorData(tabId)?.content).toBe('head-all-the-rest')
  })

  it('仍有未加载内容 → 返回 true，loadedBytes 推进', async () => {
    const tabId = await openPartialFile()
    getMock.mockResolvedValueOnce(
      fileContentResp('mid-', { hasMore: true, loaded: 9 }) as never,
    )

    const hasMore = await loadMoreFileContent(tabId)

    expect(hasMore).toBe(true)
    expect(getFileEditorData(tabId)?.loadedBytes).toBe(9)
  })
})

  describe('openFile 跨任务页签冲突（本次修复：打开必须是对应任务的文件）', () => {
    beforeEach(() => {
      getMock.mockReset()
      useLayoutModeStore.setState({ workspaceTabs: [], activeTabId: null, visitedTabIds: [] })
    })

    afterEach(() => {
      vi.restoreAllMocks()
    })

    it('不同任务的同路径文件各建各的页签：tabId 携带任务坐标，第二次点击真实拉取 B 的内容', async () => {
      getMock.mockResolvedValueOnce(fileContentResp('content-of-task-a') as never)
      await openFile('docs/plan.md', { containerTaskId: 'task-a' })

      getMock.mockResolvedValueOnce(fileContentResp('content-of-task-b') as never)
      await openFile('docs/plan.md', { containerTaskId: 'task-b' })

      // 修复前：tabId=file-local-docs_plan.md 与任务无关 → 两任务撞同一页签，
      // 第二次点击只激活 A 的页签、B 的内容根本没拉取——用户看到 A 的文件冒充 B 的
      expect(getMock).toHaveBeenCalledTimes(2)
      const tabs = useLayoutModeStore.getState().workspaceTabs
      expect(tabs).toHaveLength(2)
      expect(getFileEditorData('file-task-b-docs_plan.md')?.content).toBe('content-of-task-b')
      expect(getFileEditorData('file-task-a-docs_plan.md')?.content).toBe('content-of-task-a')
    })

    it('任务工作空间未命中回退 _local 成功 → 返回 message 说明实际来源（回退不静默）', async () => {
      getMock
        .mockResolvedValueOnce({ data: { success: false, message: 'not found' } } as never)
        .mockResolvedValueOnce(fileContentResp('root content') as never)

      const res = await openFile('config/app.yaml', { containerTaskId: 'task-x' })

      expect(res.success).toBe(true)
      // 回退打开的是项目根同名文件——不是任务工作空间里的对应文件，必须告知用户
      expect(res.message).toContain('任务工作空间')
    })

    it('插件查看器页签同样区分任务坐标（不同任务的同类文件不共用页签）', async () => {
      loadFileViewers([
        {
          plugin_id: 'deck_viewer',
          contributes: {
            file_viewers: [
              {
                id: 'deck_viewer',
                label: '幻灯预览',
                extensions: ['.deck'],
                render: { widget: 'webview', props: { widgetId: 'deck-live' } },
              },
            ],
          },
        },
      ])
      await openFile('slides/deck.deck', { containerTaskId: 'task-a' })
      await openFile('slides/deck.deck', { containerTaskId: 'task-b' })

      // 修复前：tabId=file-view-deck_viewer-slides_deck.deck 不含任务坐标 → 撞页签
      const tabs = useLayoutModeStore.getState().workspaceTabs
      expect(tabs).toHaveLength(2)
    })
  })

  describe('openFile 展开工作区面板（问题 A 修复面：点了必须看得见）', () => {
    beforeEach(() => {
      getMock.mockReset()
      useLayoutModeStore.setState({ workspaceTabs: [], activeTabId: null, visitedTabIds: [] })
    })

    afterEach(() => {
      vi.restoreAllMocks()
      useUIStore.setState({ workspaceCollapsed: false, mobileWorkspaceOpen: false })
    })

    it('面板折叠状态下打开文件成功 → 自动展开面板（折叠面板里建签用户看不见=「点了没反应」）', async () => {
      useUIStore.setState({ workspaceCollapsed: true })
      getMock.mockResolvedValueOnce(fileContentResp('content-c') as never)

      const res = await openFile('docs/c.md', { containerTaskId: 'task-c' })

      expect(res.success).toBe(true)
      expect(useUIStore.getState().workspaceCollapsed).toBe(false)
    })

    it('已有页签激活路径同样展开（面板折叠时点同名文件也必须可见）', async () => {
      getMock.mockResolvedValueOnce(fileContentResp('content-d') as never)
      await openFile('docs/d.md', { containerTaskId: 'task-d' })
      useUIStore.setState({ workspaceCollapsed: true })

      // 第二次点击：existingTab 命中走激活分支，不再发请求
      const res = await openFile('docs/d.md', { containerTaskId: 'task-d' })

      expect(res.success).toBe(true)
      expect(useUIStore.getState().workspaceCollapsed).toBe(false)
    })

    it('面板已展开 → 状态保持展开（幂等，不误触折叠态写回）', async () => {
      useUIStore.setState({ workspaceCollapsed: false })
      getMock.mockResolvedValueOnce(fileContentResp('content-e') as never)

      await openFile('docs/e.md')

      expect(useUIStore.getState().workspaceCollapsed).toBe(false)
    })

    it('打开失败（success=false）不展开面板：面板展开但无新页签反而是误操作感', async () => {
      useUIStore.setState({ workspaceCollapsed: true })
      getMock
        .mockResolvedValueOnce({ data: { success: false, message: 'no such file' } } as never)
        .mockResolvedValueOnce({ data: { success: false, message: 'no such file' } } as never)

      const res = await openFile('docs/ghost.md')

      expect(res.success).toBe(false)
      expect(useUIStore.getState().workspaceCollapsed).toBe(true)
    })
  })

    describe('openFile 移动端展开口径（收抽屉 + 点亮覆盖层，收敛在 workspacePanelOpener 单点）', () => {
      const setWidth = (w: number) =>
        Object.defineProperty(window, 'innerWidth', { value: w, configurable: true })

      beforeEach(() => {
        setWidth(480) // < 768 移动断点（与 FiveSpaceLayout 同一把尺）
        getMock.mockReset()
        useLayoutModeStore.setState({ workspaceTabs: [], activeTabId: null, visitedTabIds: [] })
        useUIStore.setState({ sidebarCollapsed: false, mobileWorkspaceOpen: false })
      })

      afterEach(() => {
        setWidth(1280)
        useUIStore.setState({ sidebarCollapsed: false, mobileWorkspaceOpen: false })
      })

      it('移动端打开成功 → 收侧栏抽屉 + 点亮工作区覆盖层（抽屉 z-40 会遮住页签，与 openWorkspacePanelByPath 移动端同口径）', async () => {
        getMock.mockResolvedValueOnce(fileContentResp('m-content') as never)

        const res = await openFile('docs/m.md', { containerTaskId: 'task-m' })

        expect(res.success).toBe(true)
        expect(useUIStore.getState().sidebarCollapsed).toBe(true)
        expect(useUIStore.getState().mobileWorkspaceOpen).toBe(true)
      })

      it('移动端打开失败 → 不收抽屉不点亮覆盖层（可见性让渡只在成功路径）', async () => {
        getMock
          .mockResolvedValueOnce({ data: { success: false, message: 'no such file' } } as never)
          .mockResolvedValueOnce({ data: { success: false, message: 'no such file' } } as never)

        const res = await openFile('docs/ghost-m.md')

        expect(res.success).toBe(false)
        expect(useUIStore.getState().sidebarCollapsed).toBe(false)
        expect(useUIStore.getState().mobileWorkspaceOpen).toBe(false)
      })
    })

describe('openFile 图片二进制面（缺陷C 同刀收口）', () => {
  beforeEach(() => {
    getMock.mockReset()
    useLayoutModeStore.setState({ workspaceTabs: [], activeTabId: null, visitedTabIds: [] })
    vi.stubGlobal('URL', {
      ...URL,
      createObjectURL: vi.fn(() => 'blob:mock-img'),
      revokeObjectURL: vi.fn(),
    })
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('图片走鉴权 blob 取流（不再文本读），objectURL 进 editorData.url', async () => {
    getMock.mockResolvedValue({ data: new Blob(['png-bytes']) } as never)

    const result = await openFile('shots/a.png', { containerTaskId: 'task-42' })

    expect(result.success).toBe(true)
    // blob 面取流：同端点 + path 参数，但 responseType=blob（文本面无此键）
    expect(getMock).toHaveBeenCalledWith(
      CONTENT_URL('task-42'),
      expect.objectContaining({
        params: { path: 'shots/a.png' },
        responseType: 'blob',
      }),
    )
    const data = getFileEditorData('file-task-42-shots_a.png')
    expect(data?.url).toBe('blob:mock-img')
    // 页签照常注册（FilePreview 图片分支直用 editorData.url，优先于裸端点拼接）
    expect(
      useLayoutModeStore.getState().workspaceTabs.find((t) => t.id === 'file-task-42-shots_a.png'),
    ).toBeTruthy()
  })

  it('blob 取流失败如实返回失败（不静默假装打开成功）', async () => {
    getMock.mockRejectedValue(new Error('401'))

    const result = await openFile('shots/a.png', { containerTaskId: 'task-42' })

    expect(result.success).toBe(false)
    expect(result.message).toContain('401')
    expect(
      useLayoutModeStore.getState().workspaceTabs.find((t) => t.id === 'file-task-42-shots_a.png'),
    ).toBeUndefined()
  })
})

describe('openFile 同形态覆盖（中文名/深层路径/特殊字符/Windows 反斜杠，f2b45128296d 回归面）', () => {
  // 用户实测失效的场景族：装机版对这些形态全部打不开。前端契约 = 路径归一
  // （normalizeFilePath：剥引号/file:// 前缀、反斜杠统一正斜杠）后**原样透传**
  // 后端，basename 取名兼容两种分隔符——任何形态都不得在前端被截断/改名。

  beforeEach(() => {
    getMock.mockReset()
    useLayoutModeStore.setState({ workspaceTabs: [], activeTabId: null, visitedTabIds: [] })
  })

  const cases = [
    {
      name: '中文文件名+深层目录（用户实测目标文件同形态）',
      path: 'docs/working/e8a64fc70a92_ADR分层审计报告.md',
      taskId: 'task-cn',
      expectedTitle: 'e8a64fc70a92_ADR分层审计报告.md',
    },
    {
      name: '路径含空格与括号',
      path: 'docs/工作文档/报告 (终版 v2).md',
      taskId: 'task-sp',
      expectedTitle: '报告 (终版 v2).md',
    },
    {
      name: 'Windows 反斜杠形态（工具结果常见的宿主路径）',
      path: 'D:' + String.fromCharCode(92) + 'proj' + String.fromCharCode(92) + 'docs' + String.fromCharCode(92) + '报告.md',
      taskId: 'task-bs',
      expectedTitle: '报告.md',
    },
  ]

  it.each(cases)('$name → 归一后原样请求 + 建签成功（title=basename）', async ({ path, taskId, expectedTitle }) => {
    getMock.mockResolvedValueOnce(fileContentResp('content') as never)

    const res = await openFile(path, { containerTaskId: taskId })

    expect(res.success).toBe(true)
    // 发出的请求路径必须已归一：反斜杠清除（Windows 形态统一正斜杠，后端
    // 切分/解析不再依赖分隔符形态），中文名与空格括号原样保留（编码归 axios）
    const calledPath = (getMock.mock.calls[0][1] as { params: { path: string } }).params.path
    expect(calledPath).not.toContain('\\')
    expect(calledPath).toContain('报告')
    expect(getMock).toHaveBeenCalledWith(CONTENT_URL(taskId), {
      params: { path: calledPath, offset: 0, limit: FILE_OPEN_CHUNK_BYTES },
    })
    // 页签创建成功：title 取 basename（中文名/空格括号完整保留），任务坐标进 tabId
    const tabs = useLayoutModeStore.getState().workspaceTabs
    expect(tabs).toHaveLength(1)
    expect(tabs[0].title).toBe(expectedTitle)
    expect(tabs[0].moduleId).toBe('__file_editor__')
    expect(tabs[0].isActive).toBe(true)
  })

  it('中文名文件重复打开去重：tabId 稳定，第二次不重复请求', async () => {
    getMock.mockResolvedValueOnce(fileContentResp('a') as never)
    await openFile('docs/working/e8a64fc70a92_ADR分层审计报告.md', { containerTaskId: 'task-cn' })

    getMock.mockClear()
    await openFile('docs/working/e8a64fc70a92_ADR分层审计报告.md', { containerTaskId: 'task-cn' })

    expect(getMock).not.toHaveBeenCalled()
    expect(useLayoutModeStore.getState().workspaceTabs).toHaveLength(1)
  })
})
