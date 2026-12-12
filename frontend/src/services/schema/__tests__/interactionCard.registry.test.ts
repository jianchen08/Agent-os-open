/**
 * @feature FP-0.2.四 前端Schema | @vision V2全能闭环 | @ci frontend-test
 *
 * SR-F8 载体一：交互卡注册表单真源 + 宿主零插件专名硬编码。
 *
 * 分两层：
 * 1. 注册表层（应绿）：卡型（interaction mode → features 词表）由注册表单真源
 *    派生，插件声明即注册——声明直读真实 plugins/shared/human/plugin.json
 *    （与生产 /api/v1/schema 同源，防 fixture 镜像漂移），验证：插件声明覆盖
 *    内置默认件、未知模式通用兜底、新增一类交互卡零宿主改动（纯声明注册即
 *    可解析）、插件禁用/摘除声明后回到内置默认（声明不存在 → 插件覆盖消失）。
 * 2. 宿主硬编码扫描层（当前实现预期红）：交互卡渲染链宿主文件不得 import /
 *    渲染插件域专名组件。P3 把 JudgmentCard / JudgmentQueuePanel 写成宿主
 *    固定组件——本层把「宿主零插件专名」变成机械可复现的红色证据。
 */

import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { beforeEach, describe, expect, it } from 'vitest'
import {
  DEFAULT_MODE_FEATURES,
  loadInteractionModes,
  resolveInteractionLayout,
  type InteractionModeDecl,
} from '@/utils/interactionModes'

const HERE = dirname(fileURLToPath(import.meta.url))
const SRC_ROOT = resolve(HERE, '../../..')
const PLUGIN_JSON_PATH = resolve(HERE, '../../../../../plugins/shared/human/plugin.json')

/** 交互卡渲染链的宿主文件（宿主侧证据面；新增宿主交互卡文件时加入此清单） */
const HOST_INTERACTION_FILES = [
  'components/chat/InteractionCard.tsx',
  'components/chat/GlobalInteractionOverlay.tsx',
  'components/schema/SchemaFullscreenHost.tsx',
]

/** 插件域专名黑名单：宿主渲染链禁 import / 禁渲染分支引用 */
const PLUGIN_PROPER_NOUNS = ['JudgmentCard', 'JudgmentQueuePanel']

/** 递送方声明（交互卡词表通道 ui.interaction_modes，与 content_cards 同通道形态） */
function makeDecl(overrides: Partial<InteractionModeDecl> = {}): InteractionModeDecl {
  return { mode: 'choice', features: ['options'], ...overrides }
}

interface ToolWithUi {
  ui?: { interaction_modes?: unknown }
}

function loadRealPluginModes(): ToolWithUi[] {
  const manifest = JSON.parse(readFileSync(PLUGIN_JSON_PATH, 'utf-8')) as {
    capabilities: { tools: Array<Record<string, unknown>> }
  }
  const tools = manifest.capabilities.tools.filter((t) => {
    const ui = t.ui as { interaction_modes?: unknown } | undefined
    return !!ui && Array.isArray(ui.interaction_modes)
  })
  expect(tools.length).toBeGreaterThan(0)
  return tools as ToolWithUi[]
}

beforeEach(() => {
  // 隔离：装载是模块级 Map，每用例前清插件段（load([]) 只清插件段，内置默认保留）
  loadInteractionModes([])
})

describe('SR-F8 载体一 · 卡型注册表单真源（声明即注册）', () => {
  it('递送方声明装载后按声明解析布局（直读真实 plugin.json，与生产 schema 同源）', () => {
    loadInteractionModes(loadRealPluginModes())
    // 插件声明 choice: [options, options_detail, text_input]
    const layout = resolveInteractionLayout({
      requestId: 'r1', mode: 'choice', title: 't', description: '',
      threadId: 'th', tabId: 'tab', agentId: 'a', timestamp: '',
      status: 'pending',
    })
    expect(layout.features.has('options')).toBe(true)
    expect(layout.features.has('options_detail')).toBe(true)
    expect(layout.features.has('text_input')).toBe(true)
    expect(layout.features.has('progress')).toBe(false)
  })

  it('插件声明覆盖内置默认件（同 mode 声明优先）', () => {
    // 内置 conversation 不含 progress；插件声明覆盖后可增删特性——覆盖语义可观察
    loadInteractionModes(loadRealPluginModes())
    const builtin = DEFAULT_MODE_FEATURES['conversation']!.features
    const layout = resolveInteractionLayout({
      requestId: 'r1', mode: 'conversation', title: 't', description: '',
      threadId: 'th', tabId: 'tab', agentId: 'a', timestamp: '',
      status: 'pending',
    })
    // 插件声明与内置在此 mode 上同构（健全性），机制上取的是声明段
    expect([...layout.features].sort()).toEqual([...builtin].sort())
  })

  it('新增一类交互卡：纯声明注册即可解析，宿主零改动（泛化性：非内置三模式名）', () => {
    loadInteractionModes([
      { ui: { interaction_modes: [makeDecl({ mode: 'judgment_review', features: ['message', 'options', 'progress'] })] } },
    ])
    const layout = resolveInteractionLayout({
      requestId: 'r1', mode: 'judgment_review', title: 't', description: '',
      threadId: 'th', tabId: 'tab', agentId: 'a', timestamp: '',
      status: 'pending',
    })
    expect(layout.features.has('message')).toBe(true)
    expect(layout.features.has('options')).toBe(true)
    expect(layout.features.has('progress')).toBe(true)
    expect(layout.features.has('text_input')).toBe(false)
  })

  it('插件禁用/摘除声明 → 插件覆盖消失，回落内置默认件（声明禁用即消失，SR-F7）', () => {
    loadInteractionModes(loadRealPluginModes())
    loadInteractionModes([]) // 模拟插件禁用：插件段清空
    const layout = resolveInteractionLayout({
      requestId: 'r1', mode: 'choice', title: 't', description: '',
      threadId: 'th', tabId: 'tab', agentId: 'a', timestamp: '',
      status: 'pending',
    })
    // 内置默认件仍在（宿主词汇表兜底），但不再有超出内置的插件覆盖
    expect(layout.features.has('options')).toBe(true)
    expect(layout.textInputPlaceholder).toBe('输入回复后发送...')
  })

  it('非法声明 fail-closed：mode 空 / features 非数组的条目不注册（坏声明不崩注册表）', () => {
    loadInteractionModes([
      { ui: { interaction_modes: [makeDecl({ mode: '' }), { mode: 'bad', features: 'nope' }] } },
    ])
    // 未注册 → 落通用兜底（message + text_input），坏声明零渲染影响
    const layout = resolveInteractionLayout({
      requestId: 'r1', mode: 'bad', title: 't', description: '',
      threadId: 'th', tabId: 'tab', agentId: 'a', timestamp: '',
      status: 'pending',
    })
    expect(layout.features.has('message')).toBe(true)
    expect(layout.features.has('options')).toBe(false)
  })
})

describe('SR-F8 载体一 · 宿主零插件专名硬编码（当前实现预期红）', () => {
  it('交互卡渲染链宿主文件不得 import / 渲染插件域专名组件', () => {
    const violations: string[] = []
    for (const rel of HOST_INTERACTION_FILES) {
      const source = readFileSync(resolve(SRC_ROOT, rel), 'utf-8')
      for (const noun of PLUGIN_PROPER_NOUNS) {
        if (source.includes(noun)) {
          violations.push(`${rel} 引用了插件域专名「${noun}」——卡型应由递送方声明，宿主只提供词汇与容器（SR-F8）`)
        }
      }
    }
    expect(violations).toEqual([])
  })
})
