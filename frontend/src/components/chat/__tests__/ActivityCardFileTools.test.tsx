/** @feature: FP-0.2.四 前端Schema(文件工具卡片渲染链) | @vision: V6 可即用 | @ci: frontend-test */
/**
 * 文件工具卡片功能测试（点击交互全链路，声明取自真实 plugin.json）
 *
 * 声明装载镜像真实 GrowthLoop.ts：render 意图注册表与 chat_card 注册表对
 * 同一份 schema.tools 同批装载，两条路由按声明级联先后生效。
 *
 * 覆盖两条链路：
 * 1. file_read（render.card=read）：点击卡片"打开文件"按钮 → 真实 fileOpener
 *    （仅 mock HTTP 层）→ 拉取内容 → 注册编辑器数据 + 工作区 Tab 出现；
 * 2. file_write（render.card=file_card + ui.chat_card）：diff 块真实渲染
 *    （TextDiffView +/- 行）→ 切换"完整文件"视图（写后全文按行）→ 切回
 *    差异对比；历史落库消息（返回体带全文、无 args.old_str）→ diff 源缺失，
 *    如实不渲染 diff 不崩。
 *
 * 声明直接读 plugins/shared/builtin_tools/plugin.json（与生产 schema 同源），
 * 防止测试 fixture 与插件声明镜像漂移。
 */
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ActivityCard from '@/components/chat/ActivityCard'
import { apiClient } from '@/services/api/client'
import { WORKSPACE_SERVICE_ENDPOINTS } from '@/services/api/endpoints.generated'
import { openFile } from '@/services/fileOpener'
import { getFileEditorData } from '@/stores/fileEditorRegistry'
import { useLayoutModeStore } from '@/stores/layoutModeStore'
import { toolCallToActivity } from '@/utils/activityConverter'
import { addChatCardDeclaration, clearChatCardDeclarations } from '@/utils/chatCardInterpreter'
import { loadRenderIntents } from '@/utils/renderIntent'
import {
  enhanceActivityWithToolConfig,
  registerGlobalOpenFileCallback,
} from '@/utils/toolCardRegistry'
import type { MessageToolCall } from '@/types/models'

vi.mock('@/services/api/client', () => ({
  apiClient: { get: vi.fn() },
}))

// 本测试无 markdown 块；mock 掉以隔离 @lobehub 重依赖（渲染细节归专门测试）
vi.mock('@/components/shared/markdown/MarkdownRenderer', () => ({
  MarkdownRenderer: () => null,
}))

// ── 声明装载：直读真实 plugin.json（生产 /api/v1/schema 的源头）──
const PLUGIN_JSON_PATH = resolve(
  dirname(fileURLToPath(import.meta.url)),
  '../../../../../plugins/shared/builtin_tools/plugin.json',
)
const builtinTools = JSON.parse(readFileSync(PLUGIN_JSON_PATH, 'utf-8')) as {
  capabilities: { tools: Array<Record<string, unknown>> }
}
const fileReadDecl = builtinTools.capabilities.tools.find((t) => t.name === 'file_read')!
const fileWriteDecl = builtinTools.capabilities.tools.find((t) => t.name === 'file_write')!

const getMock = vi.mocked(apiClient.get)
const CONTENT_URL = (id: string) =>
  WORKSPACE_SERVICE_ENDPOINTS.workspaces_file_content_get.replace('{container_task_id}', id)

function makeToolCall(overrides: Partial<MessageToolCall>): MessageToolCall {
  return {
    call_id: 'tc-1',
    tool_name: 'file_read',
    tool_args: {},
    status: 'completed',
    duration_ms: 8,
    ...overrides,
  } as MessageToolCall
}

/** 渲染一条经真实增强管线的工具卡（converter → enhance → ActivityCard） */
function renderToolCard(toolCall: MessageToolCall) {
  const activity = enhanceActivityWithToolConfig(toolCallToActivity(toolCall), toolCall)
  return render(<ActivityCard activity={activity} defaultExpanded />)
}

describe('文件工具卡片功能: file_read 打开文件链路（点击 → fileOpener → 工作区 Tab）', () => {
  beforeEach(() => {
    getMock.mockReset()
    useLayoutModeStore.setState({ workspaceTabs: [], activeTabId: null, visitedTabIds: [] })
    loadRenderIntents([fileReadDecl as never])
    // 对齐 main.tsx 的全局回调注册（真实 openFile，仅 HTTP 层 mock）
    registerGlobalOpenFileCallback((filePath, containerTaskId) =>
      openFile(filePath, { containerTaskId }),
    )
  })

  afterEach(() => {
    loadRenderIntents([])
    vi.restoreAllMocks()
  })

  it('read 卡渲染文件内容，点击"打开文件"→ 拉内容 + 建工作区 Tab + 注册编辑器数据', async () => {
    getMock.mockResolvedValueOnce({
      data: { success: true, content: 'print(1)\nprint(2)', size: 20 },
    } as never)

    renderToolCard(
      makeToolCall({
        tool_args: { path: 'src/main.py' },
        resultData: { file: '/app/src/main.py', lines: 2, size: 20, content: 'print(1)\nprint(2)' },
        containerTaskId: 'task-7',
      }),
    )

    // read 卡正文渲染（ReadBlock 行文本可见）
    expect(screen.getByText('print(1)')).toBeInTheDocument()

    // 点击"打开文件"按钮 → 真实 fileOpener 走通（file 为插件输出的宿主绝对路径）
    fireEvent.click(screen.getByRole('button', { name: '打开文件 /app/src/main.py' }))

    await waitFor(() => {
      // tabId 携带任务坐标（dbf6f6e51510 契约）：带 containerTaskId 打开按任务隔离
      expect(getFileEditorData('file-task-7-_app_src_main.py')?.content).toBe('print(1)\nprint(2)')
    })
    expect(getMock).toHaveBeenCalledWith(CONTENT_URL('task-7'), {
      // 按需加载契约（用户裁定 2026-10-24）：打开带头部窗口参数
      params: { path: '/app/src/main.py', offset: 0, limit: 64 * 1024 },
    })

    const tabs = useLayoutModeStore.getState().workspaceTabs
    expect(tabs).toHaveLength(1)
    expect(tabs[0].moduleId).toBe('__file_editor__')
    expect(tabs[0].title).toBe('main.py')
  })

  it('卡片标题文本同样可点击打开（filePath 注入链）', async () => {
    getMock.mockResolvedValueOnce({
      data: { success: true, content: 'x', size: 1 },
    } as never)

    const { container } = renderToolCard(
      makeToolCall({
        tool_args: { path: 'lib/util.ts' },
        resultData: { file: '/app/lib/util.ts', lines: 1, size: 1, content: 'x' },
      }),
    )

    // 标题是可点击文件名（title 属性提示打开行为）
    const titleEl = container.querySelector('[title="点击打开文件: /app/lib/util.ts"]')
    expect(titleEl).toBeInTheDocument()
    fireEvent.click(titleEl!)

    await waitFor(() => {
      expect(getFileEditorData('file-local-_app_lib_util.ts')).toBeDefined()
    })
    // 无 containerTaskId 时走 _local（项目根）；绝对路径由后端直读
    expect(getMock).toHaveBeenCalledWith(CONTENT_URL('_local'), {
      params: { path: '/app/lib/util.ts', offset: 0, limit: 64 * 1024 },
    })
  })
})

describe('文件工具卡片功能: file_write diff 卡（render 意图 + chat_card 双装载，真实 plugin.json）', () => {
  beforeEach(() => {
    getMock.mockReset()
    useLayoutModeStore.setState({ workspaceTabs: [], activeTabId: null, visitedTabIds: [] })
    // 镜像 GrowthLoop.ts 装载链路：render 意图（声明路由，级联在先）与
    // chat_card 声明（无块产出时接管）对同一份 plugin.json 同批装载
    loadRenderIntents([fileWriteDecl as never])
    addChatCardDeclaration('file_write', (fileWriteDecl as never as { ui: { chat_card: never } }).ui.chat_card)
    registerGlobalOpenFileCallback((filePath, containerTaskId) =>
      openFile(filePath, { containerTaskId }),
    )
  })

  afterEach(() => {
    loadRenderIntents([])
    clearChatCardDeclarations()
    vi.restoreAllMocks()
  })

  /** 新契约状态摘要输出（扁平 ToolResult.data = 生产 resultData 传输真值） */
  const statusOutput = {
    file: '/app/a.txt',
    action: 'search_replace',
    added: 1,
    removed: 1,
    size: 25,
    delta_bytes: -1,
    backup: null,
    created: false,
  }

  it('search_replace：diff 视图来自工具入参（args.old_str/new_str 单源），返回体无需全文', () => {
    renderToolCard(
      makeToolCall({
        tool_name: 'file_write',
        tool_args: {
          path: 'a.txt',
          action: 'search_replace',
          old_str: 'hello world',
          new_str: 'hello Rust\nsecond line',
        },
        resultData: statusOutput,
      }),
    )

    expect(screen.getByTestId('text-diff-view')).toBeInTheDocument()
    expect(screen.getByText('hello world')).toBeInTheDocument()
    expect(screen.getByText('hello Rust')).toBeInTheDocument()
    expect(screen.getByText('second line')).toBeInTheDocument()
    // diff 已覆盖改动两端 → 写入内容不重复渲染（render 意图 diff 在先，
    // chat_card 不再接管）
    expect(screen.queryByText('写入内容')).not.toBeInTheDocument()
    // 头部增删徽标走返回体 result.added/removed（扁平单源）
    expect(screen.getAllByText('+1').length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText('-1').length).toBeGreaterThanOrEqual(1)
  })

  it('新契约 write（无 old 侧）→ 无 diff 视图，写入内容块保留；+X 徽标照常（result.added 单源）', () => {
    renderToolCard(
      makeToolCall({
        tool_name: 'file_write',
        tool_args: { path: 'new.txt', action: 'write', content: 'brand new' },
        resultData: {
          file: '/app/new.txt',
          action: 'write',
          added: 1,
          removed: 0,
          size: 9,
          delta_bytes: 9,
          backup: null,
          created: true,
        },
      }),
    )

    expect(screen.queryByTestId('text-diff-view')).not.toBeInTheDocument()
    expect(screen.getByText('写入内容')).toBeInTheDocument()
    expect(screen.getAllByText('+1').length).toBeGreaterThanOrEqual(1)
  })

  it('历史落库消息（result 侧全文、无 args.old_str）→ 不渲染 diff 不崩，写入内容块保留（如实降级）', () => {
    renderToolCard(
      makeToolCall({
        tool_name: 'file_write',
        tool_args: { path: 'a.txt', action: 'write', content: 'brand new' },
        resultData: {
          file: '/app/a.txt',
          added: 1,
          removed: 1,
          backup: null,
          old_content: 'hello world',
          new_content: 'hello Rust\nsecond line',
        },
      }),
    )

    expect(screen.getByText('文件路径')).toBeInTheDocument()
    // 返回体全文字段不参与 diff 求值（diff 源 = args.old_str/new_str 入参单源，
    // render 意图与 chat_card 声明同此口径）→ 如实无 diff 视图
    expect(screen.queryByTestId('text-diff-view')).not.toBeInTheDocument()
    expect(screen.getByText('写入内容')).toBeInTheDocument()
  })

  it('历史落库数据（截断标记形态）→ 无 diff 数据不崩，文件路径与写入内容块照常', () => {
    renderToolCard(
      makeToolCall({
        tool_name: 'file_write',
        tool_args: { path: 'big.md', action: 'write', content: 'x' },
        resultData: { __truncated: true, preview: '{"file": "/app/big.md"', totalBytes: 50000 },
      }),
    )

    expect(screen.getByText('文件路径')).toBeInTheDocument()
    expect(screen.queryByTestId('text-diff-view')).not.toBeInTheDocument()
    expect(screen.getByText('写入内容')).toBeInTheDocument()
  })

  it('声明 open_file 动作按钮：点击经真实 fileOpener 打开目标文件（result.file 单源）', async () => {
    getMock.mockResolvedValueOnce({
      data: { success: true, content: 'hello Rust\nsecond line', size: 25 },
    } as never)

    renderToolCard(
      makeToolCall({
        tool_name: 'file_write',
        // write 形态（入参无 diff 源）→ render 意图 file_card 产不出块 →
        // 级联 chat_card 接管，本测验证的是声明动作链（chat_card actions）
        tool_args: { path: 'a.txt', action: 'write', content: 'Rust' },
        resultData: statusOutput,
        containerTaskId: 'task-9',
      }),
    )

    // actions 区的"打开文件"按钮（与头部按钮 aria-label 不同名）；
    // 打开路径 = 扁平 result.file（写盘后绝对路径），而非 args.path 原始参数
    fireEvent.click(screen.getByRole('button', { name: '打开文件', exact: true }))

    await waitFor(() => {
      // tabId 携带任务坐标（dbf6f6e51510 契约）：卡片带 containerTaskId 打开，
      // 页签按任务隔离，不再落全局 file-local- 形态
      expect(getFileEditorData('file-task-9-_app_a.txt')?.content).toContain('hello Rust')
    })
    expect(getMock).toHaveBeenCalledWith(CONTENT_URL('task-9'), {
      params: { path: '/app/a.txt', offset: 0, limit: 64 * 1024 },
    })
    expect(useLayoutModeStore.getState().workspaceTabs).toHaveLength(1)
  })
})
