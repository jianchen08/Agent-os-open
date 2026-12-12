/**
 * Markdown 渲染组件
 *
 * 使用 Streamdown 实现 Markdown 渲染
 * Streamdown 本身支持流式渲染和不完整 Markdown 自动补全
 *
 * 双链：经 wikilinkAdapter 挂载 remark-obsidian（strict preset，最小语法增量只开
 * wikilinks）解析 `[[目标]]`/`[[目标|别名]]`，桥接为 a[href^="/wiki/"]；components.a
 * 组合覆写（streamdown 官方模式）：/wiki/ 前缀渲染真实 <a>，其余转发内置 MarkdownA——
 * linkSafety 默认启用时内置组件把链接渲染成安全按钮（外链现有行为，零变化），双链是
 * 内部跳转无需外链安全弹窗。容器级点击拦截后经 resolveWikiTarget 解析（doc_id 形态
 * 由反链投影 id_to_path 反查真实路径——渲染层不发明目录约定，审查 MF-1 修复面），
 * 委托 fileOpener.openFile 打开工作区页签（任务工作区优先、_local 项目根回退），
 * 不发生整窗导航；一切失败路径（解码失败/目标未收录/打开失败）走 reportError
 * 通知中心如实上报（审查 MF-3 修复面——失败不得静默）。
 */

import { memo, useCallback, type ComponentPropsWithoutRef, type FC, type MouseEvent } from 'react'
import {
  defaultComponents,
  defaultRemarkPlugins,
  type Components,
  type ExtraProps,
  Streamdown,
} from 'streamdown'
import { cn } from '@/lib/utils'
import { ErrorSeverity, ErrorType, reportError } from '@/services/errorReporting'
import { openFile } from '@/services/fileOpener'
import { resolveWikiTarget, projectionGuideMessage } from './backlinksProjection'
import { markdownMemoComparator } from './shared'
import { wikilinkRemarkPlugins } from './wikilinkAdapter'
import { WIKI_URL_PREFIX } from './wikilinkSyntax'
import type { PluggableList } from 'unified'

export interface MarkdownRendererProps {
  /** Markdown 内容 */
  content: string
  /** 是否正在流式输出 */
  isStreaming?: boolean
  /** 自定义类名 */
  className?: string
}

type AnchorProps = ComponentPropsWithoutRef<'a'> & ExtraProps

/**
 * 双链锚点（components.a 组合覆写）：/wiki/ 前缀 = 内部文档跳转，渲染真实 <a>；
 * 其余转发内置 MarkdownA，外链 linkSafety 安全按钮行为零变化。
 */
function MarkdownAnchor({ node, href, children, ...rest }: AnchorProps) {
  if (href && href.startsWith(WIKI_URL_PREFIX)) {
    // 双链是内部跳转（真实打开在容器点击委托内完成）：抹掉 streamdown 默认
    // rehype-harden 注入的 target="_blank"/rel 新窗口语义。注入不抹的话，任何
    // preventDefault 够不到的路径（中键 auxclick/壳层事件边界）都会把假路由
    // /wiki/... 以新窗放行——装机 Electron setWindowOpenHandler 对非 http(s)
    // 静默 deny / dev 落系统浏览器，用户看到「不在目标文件页签打开、层级错乱」
    // （ea93e2b40657 实证：真实应用锚点带 target="_blank"，探针页不带=分叉点）。
    // JSX 展开后置 target/rel=undefined 即省略属性（undefined 属性 React 不渲染）；
    // 外链分支不抹：外链新窗语义是 harden 的安全设计，保持原样。
    return (
      <a
        {...rest}
        href={href}
        target={undefined}
        rel={undefined}
        className={cn('text-primary underline', rest.className)}
      >
        {children}
      </a>
    )
  }
  const BuiltIn = defaultComponents.a
  return (
    <BuiltIn href={href} node={node} {...rest}>
      {children}
    </BuiltIn>
  )
}

/** components 覆写：模块级稳定对象（组件身份稳定，避免流式重渲染整树重挂） */
const WIKI_COMPONENTS: Components = { a: MarkdownAnchor }

/** 挂载链（模块级稳定）：streamdown 的 remarkPlugins 为替换语义（dist：用户传入即
 *  整体取代默认链 gfm+codeMeta——实测传自定义链后表格退化为纯文本），故必须自带
 *  默认件再追加双链；obsidian 在 gfm 之后跑（README 推荐顺序），bridge 在其后消费
 *  wikilink 节点。 */
const REMARK_PLUGINS: PluggableList = [
  ...(Object.values(defaultRemarkPlugins) as PluggableList),
  ...wikilinkRemarkPlugins,
]

/** 双链跳转失败上报（main.tsx openFile 回调同口径：CLIENT + ERROR + 通知中心） */
function reportWikilinkFailure(message: string, action: string, filePath?: string): void {
  reportError(message, {
    type: ErrorType.CLIENT,
    severity: ErrorSeverity.ERROR,
    component: 'MarkdownRenderer',
    action,
    source: 'frontend',
    filePath,
  })
}

/**
 * Markdown 渲染组件
 *
 * 统一渲染器：流式和非流式使用完全相同的渲染逻辑
 */
export const MarkdownRenderer: FC<MarkdownRendererProps> = memo(
  ({ content, isStreaming = false, className }) => {
    /** 双链激活链（左键/中键共用）：解析载荷 → 委托 openFile 建工作区页签并激活。
     *  失败路径逐类上报（MF-3）：解码失败（畸形 % 序列，N-5）/目标未收录进索引/
     *  投影读取失败/openFile 失败——点了没反应是本方案要消灭的 P0 形态。 */
    const activateWikiLink = useCallback((anchor: HTMLAnchorElement) => {
      const encoded = anchor.getAttribute('href')?.slice(WIKI_URL_PREFIX.length) ?? ''
      if (!encoded) return
      void (async () => {
        let wikiPath: string
        try {
          wikiPath = decodeURIComponent(encoded)
        } catch {
          // href 由本仓 encodeURIComponent 生成，此处只兜外部写入的畸形载荷：
          // 报错即返，不让事件处理器抛 URIError（审查 N-5 修复面）
          reportWikilinkFailure('双链跳转失败：链接载荷不是合法编码', 'wikilink-decode')
          return
        }
        try {
          const target = await resolveWikiTarget(wikiPath)
          if (!target) {
            reportWikilinkFailure(
              `双链目标未收录进反向链接索引（悬空引用或索引过期）: ${wikiPath}`,
              'wikilink-resolve',
            )
            return
          }
          const result = await openFile(target)
          if (!result.success) {
            reportWikilinkFailure(
              result.message || `打开文件失败: ${target}`,
              'wikilink-open',
              target,
            )
          }
        } catch (err) {
          // 投影读取失败等链路异常：给与面板错误态同款的生成指引（NF-3 文案同款化，
          // 不回显端点原始报错），如实上报禁静默降级（§3.3）
          reportWikilinkFailure(
            projectionGuideMessage(err instanceof Error ? err.message : '双链跳转失败'),
            'wikilink-open',
          )
        }
      })()
    }, [])

    /** 左键点击委托：preventDefault 后走共享激活链（不整窗导航/不开新窗） */
    const handleContainerClick = useCallback(
      (event: MouseEvent<HTMLDivElement>) => {
        const anchor = (event.target as HTMLElement | null)?.closest?.(
          'a[href^="/wiki/"]',
        ) as HTMLAnchorElement | null
        if (!anchor) return
        event.preventDefault()
        activateWikiLink(anchor)
      },
      [activateWikiLink],
    )

    /** 中键 auxclick 委托：中键默认行为 = 新窗打开 href——双链是内部跳转 +
     *  /wiki/ 是假路由，新窗必须拦（ea93e2b40657：装机壳对新窗静默 deny/
     *  dev 落系统浏览器=「不在目标文件页签打开」的旁路通道），拦后同走激活链。
     *  其余鼠标键（右键菜单）不拦。 */
    const handleContainerAuxClick = useCallback(
      (event: MouseEvent<HTMLDivElement>) => {
        if (event.button !== 1) return
        const anchor = (event.target as HTMLElement | null)?.closest?.(
          'a[href^="/wiki/"]',
        ) as HTMLAnchorElement | null
        if (!anchor) return
        event.preventDefault()
        activateWikiLink(anchor)
      },
      [activateWikiLink],
    )

    return (
      <div
        className={cn('markdown-content', className)}
        data-testid="message-markdown"
        onClick={handleContainerClick}
        onAuxClick={handleContainerAuxClick}
      >
        <Streamdown
          mode="static"
          parseIncompleteMarkdown={true}
          // 0 = 关闭 Streamdown 内嵌限高（默认 code 400px / table 300px +
          // overflow-y-auto）：那会在消息流里制造嵌套竖向滚动容器，滚轮悬停其上
          // 被内层吃掉（页面不动，"代码块上滚不动"根因），流式重解析时内层
          // scrollTop 重置即窗口内闪烁。关闭后消息列表是唯一竖向滚动面。
          codeBlockMaxHeight={0}
          tableMaxHeight={0}
          remarkPlugins={REMARK_PLUGINS}
          components={WIKI_COMPONENTS}
        >
          {content}
        </Streamdown>
        {isStreaming && <span className="md-cursor" />}
      </div>
    )
  },
  markdownMemoComparator,
)

MarkdownRenderer.displayName = 'MarkdownRenderer'
