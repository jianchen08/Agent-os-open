/**
 * 反向链接浮层（BacklinksPanel）
 *
 * 形态契约（用户实测裁定 2026-11-24：md 页必须单块渲染）：默认收起为右上角小
 * 按钮（零请求、不占文档流），展开才拉投影渲染浮层卡片；定位经装配层 className
 * 注入（absolute），组件本体不预设布局位置。
 *
 * 数据面经 backlinksProjection.loadProjection（TTL 缓存——SF-4）。状态机：
 * collapsed → loading → list / empty / error；error 与 empty 可辨（索引不可用
 * ≠ 真无反链），错误文案经投影模块共享指引函数（NF-3 文案同款化：面板错误态
 * 与 doc_id 双链点击路径共用同一句可操作指引）。
 * 条目点击打开来源文档，失败走 reportError 如实上报（MF-3）。
 * 浮层交互完整性（NF-4）：Esc / 点击浮层外关闭，键盘与鼠标用户均有逃逸路径。
 */

import { useCallback, useEffect, useRef, useState, type FC } from 'react'
import { ChevronDown, ChevronRight, Link } from '@/assets/icons'
import { cn } from '@/lib/utils'
import { ErrorSeverity, ErrorType, reportError } from '@/services/errorReporting'
import { openFile } from '@/services/fileOpener'
import {
  loadProjection,
  projectionGuideMessage,
  type BacklinkEntry,
  type BacklinksProjection,
} from './backlinksProjection'

/** 侧栏状态机 */
type PanelState =
  | { phase: 'collapsed' }
  | { phase: 'loading' }
  | { phase: 'error'; message: string }
  | { phase: 'ready'; projection: BacklinksProjection }

/** 侧栏组件属性 */
export interface BacklinksPanelProps {
  /** 当前文档仓库相对路径（反链定位键） */
  filePath: string
  /** 定位类（装配层注入：absolute right-3 top-12 …） */
  className?: string
}

/**
 * 反向链接浮层：默认收起（md 页单块渲染），展开列引用当前文档的条目
 * （来源名/关系/说明），点击条目打开来源文档。
 */
export const BacklinksPanel: FC<BacklinksPanelProps> = ({ filePath, className }) => {
  const [state, setState] = useState<PanelState>({ phase: 'collapsed' })
  const rootRef = useRef<HTMLDivElement>(null)

  /** 浮层交互完整性（审查 NF-4）：Esc 关闭 + 点击浮层外关闭——键盘/鼠标用户均有
   *  逃逸路径，不锁死在 toggle 按钮上；collapsed 态不挂监听（零开销）。 */
  useEffect(() => {
    if (state.phase === 'collapsed') return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setState({ phase: 'collapsed' })
    }
    const onPointerDown = (e: PointerEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) {
        setState({ phase: 'collapsed' })
      }
    }
    document.addEventListener('keydown', onKeyDown)
    document.addEventListener('pointerdown', onPointerDown)
    return () => {
      document.removeEventListener('keydown', onKeyDown)
      document.removeEventListener('pointerdown', onPointerDown)
    }
  }, [state.phase])

  /** 展开 → 拉投影（collapsed 态零请求）；失败不缓存（下次展开重试自愈） */
  const handleToggle = useCallback(() => {
    if (state.phase !== 'collapsed') {
      setState({ phase: 'collapsed' })
      return
    }
    setState({ phase: 'loading' })
    void (async () => {
      try {
        const projection = await loadProjection()
        setState({ phase: 'ready', projection })
      } catch (err) {
        setState({
          phase: 'error',
          message: err instanceof Error ? err.message : '索引读取失败',
        })
      }
    })()
  }, [state.phase])

  const entries: BacklinkEntry[] = (() => {
    if (state.phase !== 'ready') return []
    const nodeId = state.projection.path_to_id[filePath]
    if (!nodeId) return []
    return state.projection.by_target[nodeId] ?? []
  })()

  /** 浮层只承载反向链接（用户实测裁定 2026-11-27：浮空框是显示反向链接的）：
   *  loading/error 保留在浮层内（临时过渡/失败反馈必须可见），ready 且无条目
   *  时**不渲染浮层卡片**——「无反向链接」空态文案不属于浮层内容，无反链就
   *  没有浮框，按钮计数 (0) 已传达信息。 */
  const popoverOpen =
    state.phase === 'loading' ||
    state.phase === 'error' ||
    (state.phase === 'ready' && entries.length > 0)

  /** 条目点击 → 打开来源文档（仓库相对路径，openFile 自带 _local 回退）；
   *  失败 reportError 上报（openFile 不自行通知——MF-3） */
  const handleEntryClick = useCallback((entry: BacklinkEntry) => {
    if (!entry.path) return
    void (async () => {
      const result = await openFile(entry.path)
      if (!result.success) {
        reportError(result.message || `打开来源文档失败: ${entry.path}`, {
          type: ErrorType.CLIENT,
          severity: ErrorSeverity.ERROR,
          component: 'BacklinksPanel',
          action: 'backlink-open',
          source: 'frontend',
          filePath: entry.path,
        })
      }
    })()
  }, [])

  const expanded = state.phase !== 'collapsed'

  return (
    <div ref={rootRef} className={cn('text-xs', className)} data-testid="backlinks-panel">
      <button
        type="button"
        onClick={handleToggle}
        aria-expanded={expanded}
        data-testid="backlinks-toggle"
        className={cn(
          'border-border bg-popover text-foreground hover:bg-muted flex items-center gap-1 rounded-md border px-2 py-1 font-medium shadow-sm transition-colors',
        )}
      >
        {expanded ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
        <Link className="h-3.5 w-3.5" />
        <span>反向链接</span>
        {state.phase === 'ready' && (
          <span className="text-muted-foreground">({entries.length})</span>
        )}
      </button>

      {popoverOpen && (
        <div
          data-testid="backlinks-panel-popover"
          className={cn(
            'border-border bg-popover mt-1 max-h-80 w-72 overflow-y-auto rounded-md border p-1 shadow-lg',
          )}
        >
          {state.phase === 'loading' && (
            <p className="text-muted-foreground px-2 py-1.5">索引加载中…</p>
          )}
          {state.phase === 'error' && (
            <p role="alert" className="text-status-error px-2 py-1.5 leading-relaxed">
              {projectionGuideMessage(state.message)}
            </p>
          )}
          {state.phase === 'ready' && entries.length > 0 && (
            <ul className="divide-border/60 divide-y">
              {entries.map((entry, index) => (
                <li key={`${entry.s}-${entry.k}-${index}`}>
                  <button
                    type="button"
                    onClick={() => handleEntryClick(entry)}
                    className="hover:bg-muted text-foreground block w-full px-2 py-1.5 text-left transition-colors"
                    title={entry.path}
                  >
                    <span className="block truncate font-medium">{entry.label || entry.s}</span>
                    <span className="text-muted-foreground mt-0.5 flex items-center gap-1 text-[11px]">
                      <span className="text-primary">{entry.k}</span>
                      {entry.note && <span className="truncate">{entry.note}</span>}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  )
}

export default BacklinksPanel
