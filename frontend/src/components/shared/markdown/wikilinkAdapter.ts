/**
 * 双链适配层：@quartz-community/remark-obsidian（strict preset）与仓内三段式口径的桥。
 *
 * 语法真值 = scripts/graph_model.py WIKILINK_RE（`[[目标|关系|说明]]`，第二段是关系词
 * 不是显示别名）；解析引擎选型与节点形态探针证据 =
 * docs/working/971600b7ff1e_查看器选型与双链方案.md §五/§六（用户裁定 2026-11-21：
 * 接现成包，新增依赖仅此 1 个）。
 *
 * 跳转契约：wikilink 桥接为 `a[href="/wiki/<encodeURIComponent(目标原文)>"]`——路径
 * 形态目标 = 仓库相对路径本身；doc_id 形态目标 = doc_id 原文（**不在渲染层发明路径**，
 * 真实路径解析由反链投影 `id_to_path` 反查承担，见 BacklinksPanel.resolveWikiTarget——
 * 方案 §六"路由层走索引带 path"口径，审查 MF-1 修复面）。渲染层 components.a 拦截
 * /wiki/ 前缀 → resolveWikiTarget 解析 → fileOpener.openFile（任务工作区优先、
 * `_local` 项目根回退）打开工作区页签；其余 a 元素行为不变。
 */

import remarkObsidian from '@quartz-community/remark-obsidian'
import { visit } from 'unist-util-visit'
import type { PluggableList } from 'unified'

/** doc_id 形态判定（同 scripts/graph_model.py DOC_ID_RE）。导出给反链投影数据面
 *  复用（resolveWikiTarget 判定 /wiki/ 载荷是否 doc_id 形态——单一真值不双写）。 */
export const DOC_ID_HINT = /^\d{8}-[a-z0-9]+(?:-[a-z0-9]+)*$/

/** 形似文件后缀（口径对齐 graph_model.looks_like_reference 第四类——SF-1 修复面） */
const REF_SUFFIX_RE = /\.(?:py|rs|ts|tsx|yaml|yml|json|toml|md|html|js|mjs|txt)$/

/** /wiki/ URL 前缀（双链 href 契约面，渲染层按此前缀识别拦截） */
export const WIKI_URL_PREFIX = '/wiki/'

/** 预配置解析插件：strict preset 与 remark-parse/gfm 规范对拍一致，不替换解析器。 */
// 最小语法增量：只开 wikilinks——math/tags/comments/callouts/highlights/frontmatter
// 等全部关闭（共享渲染器面对消息流与文档预览，除双链外不允许任何既有渲染行为变化）。
// positionedBreaks/escapedLineBreaks 显式关闭：上游 strict 默认 on，显式关闭即冻结
// "只开 wikilinks"承诺，上游默认漂移不带入（审查 N-4 修复面）。
export const remarkObsidianStrict: PluggableList = [
  [
    remarkObsidian,
    {
      preset: 'strict',
      wikilinks: true,
      math: false,
      tags: false,
      comments: false,
      keepComments: false,
      callouts: false,
      highlights: false,
      inlineFootnotes: false,
      customTaskChars: false,
      frontmatter: false,
      bareFootnoteRefs: false,
      positionedBreaks: false,
      escapedLineBreaks: false,
    },
  ],
]

// unified `use(数组)` 走 addList 逐项展开：[plugin, options] 必须包一层才被解构为
// 单插件的参数元组（平铺会把 {preset} 误判为空 preset 抛错）——这是 unified 的列表
// 语义，与 remark-obsidian 的选项语义无关（审查 N-6 拆分注释面）。

/** 双链跳转目标 */
export interface WikilinkTarget {
  /** /wiki/ 语义下的跳转载荷：路径形态 = 仓库相对路径；doc_id 形态 = doc_id 原文 */
  wikiPath: string
  /** 目标原文（归一反斜杠后） */
  raw: string
  /** doc_id 形态标记：true = 点击时须经投影 id_to_path 反查真实路径 */
  isDocId: boolean
}

/**
 * 双链目标解析：判定口径对齐 graph_model.looks_like_reference（悬空判定的同一真值，
 * SF-1 修复面）——doc_id 形态 / 含路径分隔符 / 形似文件后缀为引用；纯中文占位写法
 * 示例（`[[目标]]`/`[[doc_id]]`）不是引用。
 */
export function parseWikilinkTarget(rawTarget: string): WikilinkTarget | null {
  const raw = rawTarget.trim().replace(/\\/g, '/')
  if (!raw) return null
  if (DOC_ID_HINT.test(raw)) {
    return { wikiPath: raw, raw, isDocId: true }
  }
  if (raw.includes('/') || REF_SUFFIX_RE.test(raw)) {
    return { wikiPath: raw, raw, isDocId: false }
  }
  return null
}

/**
 * 显示文本裁定：两段式 `[[目标|别名]]` 显示别名；三段式 `[[目标|关系|说明]]` 的
 * 第二段是关系词（真值 graph_model.WIKILINK_RE），显示目标本身；无别名显示目标。
 */
export function wikilinkDisplay(path: string, alias?: string): string {
  const trimmed = (alias ?? '').trim()
  if (trimmed && !trimmed.includes('|')) return trimmed
  return path
}

/**
 * href 语义：可跳转目标 → `/wiki/<encoded 目标>`；嵌入 ![[x]]（transclusion
 * 明确不做）、标题链接 `[[x#h]]`（P1 不做）、占位目标 → null（降级非链接）。
 * href 仅作容器拦截的载荷载体与语义占位（仓内无 /wiki 路由，中键/新标签不承诺
 * 打开目标——审查 SF-2 口径），真实跳转在点击处理器内完成。
 */
export function wikiHref(
  path: string,
  heading: string | undefined,
  embedded: boolean,
): string | null {
  if (embedded || heading) return null
  const target = parseWikilinkTarget(path)
  if (!target) return null
  return WIKI_URL_PREFIX + encodeURIComponent(target.wikiPath)
}

/** wikilink 节点原始字面重造（降级元素保留作者写的原文形态） */
function wikilinkLiteral(node: {
  path: string
  heading?: string
  alias?: string
  embedded?: boolean
}): string {
  const alias = (node.alias ?? '').trim()
  const inner = `${node.path}${node.heading ? `#${node.heading}` : ''}${alias ? `|${alias}` : ''}`
  return `${node.embedded ? '!' : ''}[[${inner}]]`
}

/** wikilink 节点最小结构（remark-obsidian 产出契约） */
interface WikilinkNode {
  path: string
  heading?: string
  alias?: string
  embedded?: boolean
  data?: Record<string, unknown>
}

/**
 * remark transformer：把 remark-obsidian 的 wikilink 节点桥接成渲染元素——
 * 可跳转目标 → a[data]（hChildren = 显示裁定文本）；嵌入/占位/标题链接 →
 * span 保留原始字面（内容零丢失，且不会被当成可点击链接）。
 */
export function bridgeWikilinks() {
  return (tree: unknown): void => {
    // visit 的树形泛型对 unknown 收窄受限，且 wikilink 节点类型未随 remark-obsidian
    // 导出（运行时注入）——逃生收窄只限 visit 调用点这一个接触面，回调内经
    // WikilinkNode 显式窄化字段访问（审查 N-2：注明原因的类型收窄，非掩盖真实问题）
    visit(tree as never, 'wikilink', (node: never) => {
      const n = node as WikilinkNode
      const href = wikiHref(n.path, n.heading, n.embedded === true)
      if (href) {
        n.data = {
          hName: 'a',
          hProperties: { href },
          hChildren: [{ type: 'text', value: wikilinkDisplay(n.path, n.alias) }],
        }
      } else {
        n.data = {
          hName: 'span',
          hProperties: {},
          hChildren: [{ type: 'text', value: wikilinkLiteral(n) }],
        }
      }
    })
  }
}

/** 渲染链单点挂载件：remark-obsidian strict（wikilink 解析）+ bridge（节点→a/span
 *  桥接），整体作为 Streamdown remarkPlugins prop 传入——顺序保证 bridge 在解析之后。
 *  bridge 传工厂本身不传调用结果：unified 在 freeze 时调用 plugin 工厂取得 transformer，
 *  传入调用后的 transformer 会被当成 plugin 无参再调（内部 tree=undefined 抛
 *  "Unexpected value undefined for tree"）。 */
export const wikilinkRemarkPlugins: PluggableList = [...remarkObsidianStrict, bridgeWikilinks]