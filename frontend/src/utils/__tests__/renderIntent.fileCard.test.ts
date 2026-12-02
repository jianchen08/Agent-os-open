/** @feature: FP-0.2.四 前端Schema(R174 产物文件卡 render 契约) | @vision: V6 可即用 | @ci: frontend-test */
/**
 * 功能测试：file_card 渲染词汇表（R174：文件类产物卡片化，架构裁决 =
 * 插件 render 契约承载、前端只做通用渲染器，零路径正则/零工具硬编码）。
 *
 * 形态契约（对齐成熟 AI 编码产品的文件卡）：
 * - 折叠态：单行 chip = 文件名（主位）+ 完整路径摘要 + 大小 + +X -Y + 打开入口；
 * - 展开态·改前/改后两侧齐备（args.old_str/new_str）：改前/改后 diff 视图；
 * - 展开态·仅 new 侧（new_str 有 old_str 无）：全文预览 code 块（默认展开）；
 * - 入参无 diff 源（write 类动作）：file_card 产不出块 → 级联回后续声明分支。
 *
 * diff 源 = 工具入参单源 args.old_str/new_str（与 ui.chat_card 声明
 * diffOldSource/diffNewSource 同源；返回体为执行状态摘要，不回显全文）。
 */
import { describe, expect, it } from 'vitest'
import {
  applyRenderIntent,
  fileCardPayload,
  loadRenderIntents,
  renderIntentToBlocks,
  buildRenderContext,
  deriveCardMeta,
} from '@/utils/renderIntent'
import { enhanceActivityWithToolConfig } from '@/utils/toolCardRegistry'
import type { ActivityData } from '@/types/activity'
import type { MessageToolCall } from '@/types/models'

function makeActivity(toolName: string): ActivityData {
  return { type: 'tool_call', toolName, title: toolName, status: 'completed' } as ActivityData
}

function makeToolCall(
  tool: string,
  args: Record<string, unknown>,
  result?: Record<string, unknown>,
): MessageToolCall {
  return {
    id: 'tc1',
    tool,
    tool_args: args,
    result,
    containerTaskId: 'task-42',
    status: 'completed',
  } as unknown as MessageToolCall
}

/** R174 形态：file_write 完成态（新建文件：old_str 空串无基线 + result 状态摘要） */
const NEW_FILE_ARGS = {
  path: 'calculator.html',
  action: 'search_replace',
  old_str: '',
  new_str: '<html>...</html>',
}
const NEW_FILE_RESULT = {
  file: '/w/.ai_workspaces/sessions/t1/calculator.html',
  added: 57,
  removed: 0,
  size: 2389,
}

describe('fileCardPayload — 字段族与排除面', () => {
  it('提取路径/大小/增删行/diff 源（result.file+size+added+removed 与 args.old_str+new_str 字段族）', () => {
    const payload = fileCardPayload(
      buildRenderContext(makeToolCall('file_write', NEW_FILE_ARGS, NEW_FILE_RESULT)),
      { card: 'file_card' },
    )
    expect(payload).not.toBeNull()
    expect(payload?.path).toBe('/w/.ai_workspaces/sessions/t1/calculator.html')
    expect(payload?.size).toBe(2389)
    expect(payload?.added).toBe(57)
    expect(payload?.removed).toBe(0)
    expect(payload?.oldText).toBe('')
    expect(payload?.newText).toBe('<html>...</html>')
  })

  it('入参无 diff 源（write 类动作）→ oldText/newText 如实为 null（块层级联处理）', () => {
    const payload = fileCardPayload(
      buildRenderContext(
        makeToolCall('file_write', { path: 'a.md', action: 'write', content: 'x' }, { file: 'a.md', added: 1 }),
      ),
      { card: 'file_card' },
    )
    expect(payload).not.toBeNull()
    expect(payload?.oldText).toBeNull()
    expect(payload?.newText).toBeNull()
  })

  it('无文件路径 → null（级联回后续声明分支）', () => {
    const payload = fileCardPayload(buildRenderContext(makeToolCall('x', {}, { a: 1 })), {
      card: 'file_card',
    })
    expect(payload).toBeNull()
  })

  it('http(s) 路径不是文件卡（web 域排除）', () => {
    const payload = fileCardPayload(
      buildRenderContext(makeToolCall('x', { path: 'a' }, { file: 'https://a.com/b.html' })),
      { card: 'file_card' },
    )
    expect(payload).toBeNull()
  })

  it('bindings 覆盖 size 字段族', () => {
    const payload = fileCardPayload(
      buildRenderContext(makeToolCall('x', { path: 'a' }, { file: 'a', bytes: 7 })),
      { card: 'file_card', bindings: { size: 'result.bytes' } },
    )
    expect(payload?.size).toBe(7)
  })
})

describe('renderIntentToBlocks(file_card) — 展开形态：新增预览 vs 修改 diff', () => {
  it('old_str 空串（无基线）→ 全新增 diff 块（与 chat_card 路径同源）', () => {
    const blocks = renderIntentToBlocks(
      { card: 'file_card' },
      buildRenderContext(makeToolCall('file_write', NEW_FILE_ARGS, NEW_FILE_RESULT)),
    )
    expect(blocks).toHaveLength(1)
    expect(blocks[0].contentType).toBe('diff')
    expect(blocks[0].diffOld).toBe('')
    expect(blocks[0].diffNew).toBe('<html>...</html>')
    expect(blocks[0].label).toBe('calculator.html')
  })

  it('new_str 有、old_str 无 → 全文预览 code 块，默认展开', () => {
    const blocks = renderIntentToBlocks(
      { card: 'file_card' },
      buildRenderContext(
        makeToolCall('file_write', { path: 'a.html', new_str: 'x' }, { file: 'a.html' }),
      ),
    )
    expect(blocks).toHaveLength(1)
    expect(blocks[0].contentType).toBe('code')
    expect(blocks[0].content).toBe('x')
    expect(blocks[0].defaultExpanded).toBe(true)
  })

  it('old_str/new_str 齐备（修改已有文件）→ 改前/改后 diff 块', () => {
    const blocks = renderIntentToBlocks(
      { card: 'file_card' },
      buildRenderContext(
        makeToolCall(
          'file_write',
          { path: 'docs/a.md', old_str: '旧段落', new_str: '新段落' },
          { file: 'docs/a.md', added: 1, removed: 1 },
        ),
      ),
    )
    expect(blocks).toHaveLength(1)
    expect(blocks[0].contentType).toBe('diff')
    expect(blocks[0].diffOld).toBe('旧段落')
    expect(blocks[0].diffNew).toBe('新段落')
  })

  it('入参无 diff 源（write 类动作）→ 无块（级联回后续分支）', () => {
    const blocks = renderIntentToBlocks(
      { card: 'file_card' },
      buildRenderContext(makeToolCall('file_write', { path: 'a.html', action: 'write', content: 'x' }, {})),
    )
    expect(blocks).toHaveLength(0)
    const activity = applyRenderIntent(
      makeActivity('file_write'),
      makeToolCall('file_write', { path: 'a.html', action: 'write', content: 'x' }, {}),
    )
    expect(activity).toBeNull()
  })
})

describe('deriveCardMeta(file_card) — 折叠 chip 元信息', () => {
  it('标题=文件名、摘要=完整路径、大小与增删行数齐备', () => {
    const meta = deriveCardMeta(
      buildRenderContext(makeToolCall('file_write', NEW_FILE_ARGS, NEW_FILE_RESULT)),
      { card: 'file_card' },
    )
    expect(meta.title).toBe('calculator.html')
    expect(meta.summary).toBe('/w/.ai_workspaces/sessions/t1/calculator.html')
    expect(meta.filePath).toBe('/w/.ai_workspaces/sessions/t1/calculator.html')
    expect(meta.size).toBe(2389)
    expect(meta.diffStat).toEqual({ added: 57, removed: 0 })
  })

  it('result 缺 size/added/removed 时不硬造（undefined 缺省面）', () => {
    const meta = deriveCardMeta(
      buildRenderContext(
        makeToolCall('file_write', { path: 'a.md' }, { file: 'a.md' }),
      ),
      { card: 'file_card' },
    )
    expect(meta.size).toBeUndefined()
    expect(meta.diffStat).toBeUndefined()
  })
})

describe('enhanceActivityWithToolConfig — file_card 端到端（折叠 chip 形态）', () => {
  it('声明 file_card → 文件名主位 + 路径摘要 + 打开入口 + 大小/增删徽标 + 文件图标', () => {
    loadRenderIntents([{ name: 'file_write', render: { card: 'file_card' } }])
    const out = enhanceActivityWithToolConfig(
      makeActivity('file_write'),
      makeToolCall('file_write', NEW_FILE_ARGS, NEW_FILE_RESULT),
    )
    expect(out.title).toBe('calculator.html')
    expect(out.subtitle).toBe('/w/.ai_workspaces/sessions/t1/calculator.html')
    expect(out.filePath).toBe('/w/.ai_workspaces/sessions/t1/calculator.html')
    expect(out.onOpenFile).toBeTypeOf('function')
    expect(out.size).toBe(2389)
    expect(out.diffStat).toEqual({ added: 57, removed: 0 })
    expect(out.customIcon).toBeTruthy()
    expect(out.details?.[0]?.contentType).toBe('diff')
  })

  it('声明仍是旧词汇 diff 时行为不变（词汇扩展不回改既有卡）', () => {
    loadRenderIntents([{ name: 'legacy_writer', render: { card: 'diff' } }])
    const out = enhanceActivityWithToolConfig(
      makeActivity('legacy_writer'),
      makeToolCall('legacy_writer', { path: 'a.md' }, { old_content: 'a', new_content: 'b' }),
    )
    expect(out.details?.[0]?.contentType).toBe('diff')
    expect(out.title).toBe('Legacy Writer')
    expect(out.size).toBeUndefined()
  })
})
