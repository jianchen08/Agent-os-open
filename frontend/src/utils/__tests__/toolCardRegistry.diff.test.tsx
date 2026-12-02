/** @feature: FP-0.2.四 前端Schema(file_write 工具卡 diff 单源渲染) | @vision: V6 可即用 | @ci: frontend-test */
/**
 * file_write 工具卡片 diff 渲染验证（chat_card 声明路径，无渲染依赖）
 *
 * 现状契约（声明面禁多源回退链，内部代码不留兼容层）：
 * - diff 源只认入参单源 args.old_str / args.new_str——search_replace 入参
 *   自足完整 diff；历史落库消息（返回体带全文、无 args.old_str）→ 如实不
 *   渲染 diff 不崩（行数徽标 + 写入内容块）。
 * - 徽标/打开文件单源 result.added / result.removed / result.file：
 *   resultData = ToolResult.data 扁平形态（热路径 tool_core result_data=r.data、
 *   冷路径 session_routes toolResultData=envelope.data 同源实证）；
 *   resultData 缺失时 ctx 以 `??` 回退 result（单源不受声明链影响）。
 *
 * 声明来源：直读 plugins/shared/builtin_tools/plugin.json 的 ui.chat_card
 * （与生产 /api/v1/schema 同源），防止测试 fixture 与插件声明镜像漂移。
 */
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { loadChatCardDeclarations, clearChatCardDeclarations } from '@/utils/chatCardInterpreter'
import { enhanceActivityWithToolConfig } from '@/utils/toolCardRegistry'
import type { ActivityData } from '@/types/activity'
import type { MessageToolCall } from '@/types/models'
import type { ChatCardDeclaration } from '@/utils/chatCardInterpreter'

// ── 声明装载：直读真实 plugin.json（生产 /api/v1/schema 的源头）──
const PLUGIN_JSON_PATH = resolve(
  dirname(fileURLToPath(import.meta.url)),
  '../../../../plugins/shared/builtin_tools/plugin.json',
)
const builtinTools = JSON.parse(readFileSync(PLUGIN_JSON_PATH, 'utf-8')) as {
  capabilities: { tools: Array<{ name?: string; ui?: { chat_card?: ChatCardDeclaration } }> }
}
const fileWriteDecl = builtinTools.capabilities.tools.find((t) => t.name === 'file_write')!

beforeEach(() => {
  loadChatCardDeclarations([fileWriteDecl])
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

describe('file_write 徽标（resultData 扁平形态 = 生产真值）', () => {
  it('流式 resultData（扁平 ToolResult.data）→ 生成 diffStat', () => {
    // 流式场景：result 是截断预览字符串，resultData 是扁平结构化数据
    const toolCall: MessageToolCall = {
      call_id: 'call_1',
      tool_name: 'file_write',
      tool_args: { action: 'write', path: '/app/x.py', content: 'a\nB\nc\nd' },
      status: 'completed',
      result: "{'file': '/app/x.py', 'lines': 4, 'added': 2, 'rem", // 截断预览
      resultData: { file: '/app/x.py', lines: 4, added: 2, removed: 1 },
    }

    const enhanced = enhanceActivityWithToolConfig(makeBaseActivity('file_write'), toolCall)

    expect(enhanced.diffStat).toEqual({ added: 2, removed: 1 })
  })

  it('resultData 缺失时 ctx 回退 result dict（单源 result.added 仍命中）', () => {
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

  it('无结果数据（running）→ diffStat 如实缺省，无 diff 块', () => {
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

describe('file_write diff 入参单源（args.old_str/new_str）', () => {
  it('search_replace 仅凭 args 生成 diff 块（返回体无全文）', () => {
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
    // unless=args.old_str 命中 → 写入内容块不重复渲染
    expect(enhanced.details?.find((d) => d.id === 'content')).toBeUndefined()
  })

  it('历史落库全文（resultData 带 old_content、无 args.old_str）→ 不渲染 diff 不崩；写入内容块保留', () => {
    const toolCall: MessageToolCall = {
      call_id: 'call_hist',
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

    // 返回体全文字段（old_content/new_content）不参与 diff 求值 → 如实无 diff 块
    expect(enhanced.details?.find((d) => d.contentType === 'diff')).toBeUndefined()
    expect(enhanced.details?.find((d) => d.id === 'content')?.content).toBe('new text')
    expect(enhanced.diffStat).toEqual({ added: 1, removed: 0 })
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
