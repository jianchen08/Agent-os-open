/**
 * 双链适配层：@quartz-community/remark-obsidian（strict preset）与仓内三段式口径的桥。
 *
 * 纯语法函数（目标解析 / 显示裁定 / href 语义）在 `wikilinkSyntax`——解析器无关，
 * 反链投影与渲染层共用同一真值且不把 527KB 解析器拖进首屏（FE-8 §4）；本文件只保留
 * 与解析器绑定的部分，并原样转出纯函数面供既有引用方继续按旧路径取用。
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
import { wikiHref, wikilinkDisplay } from './wikilinkSyntax'
import type { PluggableList } from 'unified'

export { parseWikilinkTarget, wikilinkDisplay, wikiHref } from './wikilinkSyntax'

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
