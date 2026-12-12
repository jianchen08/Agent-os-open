/**
 * 双链语法纯函数层：目标解析 / 显示裁定 / href 语义。
 *
 * 从 `wikilinkAdapter` 抽出（FE-8 §4）：该文件静态引入 `@quartz-community/remark-obsidian`
 * （未压缩约 527KB），而反链投影只用到 `DOC_ID_HINT` 一个正则——`BacklinksPanel`
 * （壳层布局 FiveSpaceLayout 静态可达）经它把整个解析器拖进首屏。纯函数层不依赖任何
 * 解析器，供渲染层与反链投影共用同一真值，避免双写。
 *
 * 语法真值 = scripts/graph_model.py WIKILINK_RE（`[[目标|关系|说明]]`，第二段是关系词
 * 不是显示别名）；解析引擎选型与节点形态探针证据 =
 * docs/working/971600b7ff1e_查看器选型与双链方案.md §五/§六（用户裁定 2026-11-21：
 * 接现成包，新增依赖仅此 1 个）。
 */

/** doc_id 形态判定（同 scripts/graph_model.py DOC_ID_RE）。导出给反链投影数据面
 *  复用（resolveWikiTarget 判定 /wiki/ 载荷是否 doc_id 形态——单一真值不双写）。 */
export const DOC_ID_HINT = /^\d{8}-[a-z0-9]+(?:-[a-z0-9]+)*$/

/** 形似文件后缀（口径对齐 graph_model.looks_like_reference 第四类——SF-1 修复面） */
const REF_SUFFIX_RE = /\.(?:py|rs|ts|tsx|yaml|yml|json|toml|md|html|js|mjs|txt)$/

/** /wiki/ URL 前缀（双链 href 契约面，渲染层按此前缀识别拦截） */
export const WIKI_URL_PREFIX = '/wiki/'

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
