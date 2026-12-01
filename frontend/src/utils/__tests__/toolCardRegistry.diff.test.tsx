/**
 * file_write 工具卡片 diff 渲染验证
 *
 * 验证修复闭环：流式场景下 result 为截断预览字符串、resultData 为完整结构化 dict，
 * enhanceActivityWithToolConfig 仍能正确生成 diffStat（+X -Y 徽标）。
 *
 * 根因背景（修复前）：后端流式 tool_result 事件 result=str(data)[:200] 截断，
 * mergeStreamingParts 保留本地丢弃权威 parts → 前端拿不到 added/removed → diff 不生效。
 * 修复方案：后端补 result_data 结构化字段，前端 toolHandler 存为 resultData，
 * registry 的 extractWriteDiff 优先读 resultData。
 *
 * 声明来源：file_write 的卡片表单声明由插件侧提供（plugins/shared/
 * builtin_tools/plugin.json 的 capabilities.tools[].ui.chat_card，前端经
 * /api/v1/schema 装载）——本测试模拟 schema 装载后走真实 enhance 级联。
 */
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { loadChatCardDeclarations, clearChatCardDeclarations } from '@/utils/chatCardInterpreter'
import { enhanceActivityWithToolConfig } from '@/utils/toolCardRegistry'
import type { ActivityData } from '@/types/activity'
import type { MessageToolCall } from '@/types/models'
import type { ChatCardDeclaration } from '@/utils/chatCardInterpreter'

/** file_write 卡片声明（与插件 plugin.json 的 ui.chat_card 保持一致的镜像）。 */
const FILE_WRITE_DECL: ChatCardDeclaration = {
  icon: 'edit',
  title: '写入 {{args.path | basename | default:file_write}}',
  filePathSource: 'output.file || result.file',
  diffStat: {
    addedSource: 'output.added || result.added',
    removedSource: 'output.removed || result.removed',
  },
  blocks: [
    { type: 'code', label: '文件路径', source: 'args.path', collapsible: false },
    {
      type: 'diff',
      label: '差异对比',
      diffOldSource: 'args.old_str || output.old_content || result.old_content',
      diffNewSource: 'args.new_str || output.new_content || result.new_content',
      collapsible: true,
      defaultExpanded: true,
    },
    {
      type: 'code',
      id: 'content',
      label: '写入内容',
      source: 'args.content',
      unless: 'args.old_str || output.old_content || result.old_content',
      collapsible: true,
      defaultExpanded: false,
    },
  ],
}

beforeEach(() => {
  loadChatCardDeclarations([{ name: 'file_write', ui: { chat_card: FILE_WRITE_DECL } }])
})
afterEach(() => clearChatCardDeclarations())

function makeBaseActivity(toolName: string): ActivityData {
  return {
    type: 'tool_call',
    id: 'call_1',
    title: toolName,
    toolName,
    status: 'completed',
    details: [],
    actions: [],
  }
}

describe('file_write 工具卡片 diff（流式 resultData 路径）', () => {
  it('resultData 携带完整 diff 数据 → 生成 diffStat', () => {
    // 流式场景：result 是截断预览字符串，resultData 是完整结构化数据
    const toolCall: MessageToolCall = {
      call_id: 'call_1',
      tool_name: 'file_write',
      tool_args: { action: 'write', path: '/app/x.py', content: 'a\nB\nc\nd' },
      status: 'completed',
      result: "{'file': '/app/x.py', 'lines': 4, 'added': 2, 'rem",  // 截断预览
      resultData: {
        file: '/app/x.py',
        lines: 4,
        added: 2,
        removed: 1,
        old_content: 'a\nb\nc',
        new_content: 'a\nB\nc\nd',
      },
    }

    const enhanced = enhanceActivityWithToolConfig(makeBaseActivity('file_write'), toolCall)

    expect(enhanced.diffStat).toEqual({ added: 2, removed: 1 })
  })

  it('resultData 缺失时回退读 result（历史 API 路径，result 为完整 dict）', () => {
    const toolCall: MessageToolCall = {
      call_id: 'call_2',
      tool_name: 'file_write',
      tool_args: { action: 'search_replace', path: '/app/y.py', old_str: 'x', new_str: 'z' },
      status: 'completed',
      result: { file: '/app/y.py', replacements: 1, added: 1, removed: 1 },
    }

    const enhanced = enhanceActivityWithToolConfig(makeBaseActivity('file_write'), toolCall)

    expect(enhanced.diffStat).toEqual({ added: 1, removed: 1 })
  })

  it('diff 详情块在有 old/new 正文时生成 contentType=diff', () => {
    const toolCall: MessageToolCall = {
      call_id: 'call_3',
      tool_name: 'file_write',
      tool_args: { action: 'write', path: '/app/z.py', content: 'new' },
      status: 'completed',
      resultData: {
        file: '/app/z.py',
        added: 1,
        removed: 0,
        old_content: '',
        new_content: 'new',
      },
    }

    const enhanced = enhanceActivityWithToolConfig(makeBaseActivity('file_write'), toolCall)
    const diffBlock = enhanced.details?.find((d) => d.contentType === 'diff')

    expect(diffBlock).toBeDefined()
    expect(diffBlock?.diffOld).toBe('')
    expect(diffBlock?.diffNew).toBe('new')
    expect(diffBlock?.collapsible).toBe(true)
  })

  it('无 diff 数据（如未完成）→ 不生成 diffStat，不生成 diff 详情块', () => {
    const toolCall: MessageToolCall = {
      call_id: 'call_4',
      tool_name: 'file_write',
      tool_args: { action: 'write', path: '/app/none.py', content: 'x' },
      status: 'running',
      // 流式未完成，无 result / resultData
    }

    const enhanced = enhanceActivityWithToolConfig(makeBaseActivity('file_write'), toolCall)

    expect(enhanced.diffStat).toBeUndefined()
    expect(enhanced.details?.find((d) => d.contentType === 'diff')).toBeUndefined()
  })
})

/**
 * 真实后端结构验证：to_dict() 把工具 data 包装在 output 子层下。
 * 后端 tool_core 流式 result_data 实际形态（slim=False）：
 *   { status, success, output: { added, removed, old_content, new_content, ... } }
 * 这组测试确保展开后的「差异对比」详情块能正确携带 old/new 正文，
 * 否则 TextDiffView 拿不到内容、展开后空白。
 */
describe('file_write diff（后端真实 output 包装结构）', () => {
  it('resultData 为 output 包装结构 → 生成 diffStat + diff 详情块（含 old/new 正文）', () => {
    const toolCall: MessageToolCall = {
      call_id: 'call_real',
      tool_name: 'file_write',
      tool_args: { action: 'write', path: '/app/real.py', content: 'new\n' },
      status: 'completed',
      resultData: {
        status: 'completed',
        success: true,
        output: {
          file: '/app/real.py',
          lines: 2,
          added: 2,
          removed: 1,
          old_content: 'old line 1\nold line 2\n',
          new_content: 'old line 1\nNEW line\nextra\n',
        },
      },
    }

    const enhanced = enhanceActivityWithToolConfig(makeBaseActivity('file_write'), toolCall)

    // 徽标统计正确
    expect(enhanced.diffStat).toEqual({ added: 2, removed: 1 })

    // 展开后的差异对比块存在，且携带 old/new 正文
    const diffBlock = enhanced.details?.find((d) => d.contentType === 'diff')
    expect(diffBlock).toBeDefined()
    expect(diffBlock?.diffOld).toBe('old line 1\nold line 2\n')
    expect(diffBlock?.diffNew).toBe('old line 1\nNEW line\nextra\n')
  })

  it('output 包装但缺少 old/new 正文（如 append 已存在文件路径）→ 退回写入内容块', () => {
    const toolCall: MessageToolCall = {
      call_id: 'call_append',
      tool_name: 'file_write',
      tool_args: { action: 'append', path: '/app/log.txt', content: 'appended\n' },
      status: 'completed',
      resultData: {
        status: 'completed',
        success: true,
        output: {
          file: '/app/log.txt',
          lines: 1,
          added: 1,
          removed: 0,
          diff_omitted: true,
        },
      },
    }

    const enhanced = enhanceActivityWithToolConfig(makeBaseActivity('file_write'), toolCall)

    // 徽标仍有统计
    expect(enhanced.diffStat).toEqual({ added: 1, removed: 0 })
    // 没有 diff 块（缺正文），退回显示写入内容
    const diffBlock = enhanced.details?.find((d) => d.contentType === 'diff')
    expect(diffBlock).toBeUndefined()
    const contentBlock = enhanced.details?.find((d) => d.id === 'content')
    expect(contentBlock).toBeDefined()
    expect(contentBlock?.content).toBe('appended\n')
  })
})

describe('file_write diff 入参绑定（回显瘦身 R2 契约，2026-12-01）', () => {
  it('search_replace 仅凭 args 生成 diff 块（新契约返回体无全文）', () => {
    const toolCall: MessageToolCall = {
      call_id: 'call_args',
      tool_name: 'file_write',
      tool_args: { action: 'search_replace', path: '/app/s.py', old_str: 'world', new_str: 'Rust' },
      status: 'completed',
      resultData: {
        file: '/app/s.py',
        action: 'search_replace',
        added: 1,
        removed: 1,
        size: 11,
        delta_bytes: -1,
        created: false,
      },
    }

    const enhanced = enhanceActivityWithToolConfig(makeBaseActivity('file_write'), toolCall)
    const diffBlock = enhanced.details?.find((d) => d.contentType === 'diff')

    expect(diffBlock).toBeDefined()
    expect(diffBlock?.diffOld).toBe('world')
    expect(diffBlock?.diffNew).toBe('Rust')
  })

  it('unless 恢复（双源链）：有 old 侧（历史全文）→ 写入内容块隐藏（diff 已覆盖）', () => {
    const toolCall: MessageToolCall = {
      call_id: 'call_unless',
      tool_name: 'file_write',
      tool_args: { action: 'write', path: '/app/h.txt', content: 'new text' },
      status: 'completed',
      resultData: {
        file: '/app/h.txt',
        added: 1,
        removed: 0,
        old_content: 'old text',
        new_content: 'new text',
      },
    }

    const enhanced = enhanceActivityWithToolConfig(makeBaseActivity('file_write'), toolCall)

    expect(enhanced.details?.find((d) => d.contentType === 'diff')).toBeDefined()
    expect(enhanced.details?.find((d) => d.id === 'content')).toBeUndefined()
  })

  it('新契约 write（无 old 侧）→ 无 diff 块；写入内容块保留，diffStat 照常', () => {
    const toolCall: MessageToolCall = {
      call_id: 'call_new_write',
      tool_name: 'file_write',
      tool_args: { action: 'write', path: '/app/n.txt', content: 'brand' },
      status: 'completed',
      resultData: {
        file: '/app/n.txt',
        action: 'write',
        added: 1,
        removed: 0,
        size: 5,
        delta_bytes: 5,
        created: true,
      },
    }

    const enhanced = enhanceActivityWithToolConfig(makeBaseActivity('file_write'), toolCall)

    expect(enhanced.diffStat).toEqual({ added: 1, removed: 0 })
    expect(enhanced.details?.find((d) => d.contentType === 'diff')).toBeUndefined()
    expect(enhanced.details?.find((d) => d.id === 'content')?.content).toBe('brand')
  })
})
