/** 代码编辑器组件 在工作区面板中提供带语法高亮的代码编辑功能。 */

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Save, AlertTriangle, FileText, Eye, Pencil, RefreshCw, Loader2 } from '@/assets/icons'
import { codeHighlightStyle } from '@/components/shared/markdown/codeHighlightStyle'
import {
  extractExtension,
  getLanguageForFileName,
  PrismSyntaxHighlighter,
} from '@/components/shared/markdown/prismLanguages'
import {
  useFileCitationEnhancer,
  type FileCitationEnhanceContext,
  type FileCitationEnhancement,
} from '@/components/workspace/useFileCitationEnhancer'
import { cn } from '@/lib/utils'
import { markdownLinkInterceptor } from '@/services/fileLoaderRegistry'
import { EDITABLE_FILE_MAX_BYTES as LARGE_FILE_THRESHOLD } from '@/services/fileOpener'
import { subscribeFileChange, unsubscribeFileChange } from '@/stores/fileEditorRegistry'
import { formatFileSize } from '@/utils/format'
import { LobeChatMarkdown } from '../chat/LobeChatMarkdown'

/** md 预览内 /uploads 附件链接拦截（改走加载器，防整窗导航死页） */
const attachmentLinkInterceptor = markdownLinkInterceptor()

/** Markdown 扩展名集合 */
const MARKDOWN_EXTENSIONS = new Set(['.md', '.markdown'])

/**
 * SyntaxHighlighter 行级样式
 *
 * react-syntax-highlighter@16 在同时开启 showLineNumbers + wrapLongLines 时，
 * 会在每行 span 上强制注入 `display: flex`（见其
 * highlight.js 的 `wrapLongLines & showLineNumbers` 分支），flex 容器打破 inline 文本
 * 流并折叠前导空格（缩进），导致 yaml 等缩进敏感语言被挤压成竖条、无法阅读。
 * 这里用 `display: block` 覆盖库注入的 `display: flex`（库内部
 * `_objectSpread({display:'flex'}, lineProps.style)`，后展开的同名属性胜），
 * `whiteSpace: pre-wrap` 保留缩进与长行换行。
 */
const HIGHLIGHTER_LINE_PROPS = { style: { whiteSpace: 'pre-wrap', display: 'block' } } as const

/** 可编辑的文件扩展名集合 */
const EDITABLE_EXTENSIONS = new Set([
  '.py', '.js', '.jsx', '.ts', '.tsx', '.json', '.yaml', '.yml', '.toml',
  '.xml', '.html', '.htm', '.css', '.scss', '.less', '.vue', '.svelte',
  '.rs', '.go', '.java', '.kt', '.c', '.cpp', '.h', '.hpp', '.cs',
  '.rb', '.php', '.swift', '.sh', '.bash', '.bat', '.ps1', '.sql',
  '.r', '.lua', '.pl', '.dart', '.zig', '.ini', '.cfg', '.conf',
  '.env', '.properties', '.log', '.csv', '.tsv', '.graphql', '.gql',
  '.proto', '.cmake', '.gradle', '.txt', '.md', '.markdown',
])

/** 文件扩展名 → Prism 语言映射与扩展名提取：与 FilePreview 共用真值源（prismLanguages） */

/** 自动刷新配置 */
export interface AutoRefreshConfig {
  /** 是否启用自动刷新 */
  enabled: boolean
  /** 刷新间隔（毫秒，默认 3000） */
  interval?: number
}

/** CodeEditor 组件属性 */
export interface CodeEditorProps {
  /** 文件路径（如 src/main.py） */
  filePath: string
  /** 文件内容 */
  content: string
  /** 文件大小（字节） */
  size?: number
  /** 已加载字节位（undefined=全量；按需加载分页推进） */
  loadedBytes?: number
  /** 加载更多回调（返回追加后是否仍有未加载内容）；无分页数据时不出现加载条 */
  onLoadMore?: (loadAll: boolean) => Promise<boolean>
  /** 保存回调 */
  onSave: (content: string) => Promise<boolean>
  /** 是否只读模式 */
  readOnly?: boolean
  /** 自定义类名 */
  className?: string
  /** 可选的 Tab ID，用于接收实时刷新事件 */
  tabId?: string
  /** 自动刷新配置 */
  autoRefresh?: AutoRefreshConfig
}

// ────────────────────────────────────────────
// 引用增强（容器级浮条机制协议位）：浮条 UI 与交互在 FileCitationContainer，
// 本文件只保留行号回算/函数名检测/内容组装等 enhancer 输入
// ────────────────────────────────────────────

/** 从代码内容中检测选中文字所在的函数名 从选中起始行向上逐行扫描，匹配常见函数/类定义模式（JS/TS/Python/Go/Rust 等）。 */
function detectFunctionName(code: string, targetLine: number): string | null {
  const lines = code.split('\n')
  const startLine = Math.max(0, Math.min(targetLine - 1, lines.length - 1))
  const patterns: RegExp[] = [
    /(?:export\s+)?(?:async\s+)?function\s+(\w+)/,
    /(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s+)?(?:\([^)]*\))?\s*=>/,
    /(?:export\s+)?class\s+(\w+)/,
    /(?:public|private|protected)\s+(?:async\s+)?(?:static\s+)?(\w+)\s*\(/,
    /def\s+(\w+)/,
    /func\s+(\w+)/,
    /fn\s+(\w+)/,
  ]
  for (let i = startLine; i >= 0; i--) {
    const line = lines[i]
    for (const pattern of patterns) {
      const match = line.match(pattern)
      if (match) return match[1]
    }
  }
  return null
}

/** 从文件名提取扩展名 / 语言解析：与 FilePreview 共用真值源（prismLanguages） */

/** 判断文件是否可编辑 */
function isEditable(fileName: string): boolean {
  const ext = extractExtension(fileName)
  return EDITABLE_EXTENSIONS.has(ext)
}

/** 代码编辑器组件 功能： */
export function CodeEditor({
  filePath,
  content: initialContent,
  size,
  loadedBytes,
  onLoadMore,
  onSave,
  readOnly = false,
  className,
  tabId,
}: CodeEditorProps) {
  const [localContent, setLocalContent] = useState(initialContent)
  const [isDirty, setIsDirty] = useState(false)
  const [isSaving, setIsSaving] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)
  /** 预览/编辑模式切换，默认预览模式 */
  const [isPreview, setIsPreview] = useState(true)
  /** 外部变更提示状态 */
  const [externalChange, setExternalChange] = useState<{ content: string; size?: number } | null>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const preRef = useRef<HTMLPreElement>(null)
  const isDirtyRef = useRef(isDirty)

  /** 同步 isDirty 到 ref，供事件监听使用 */
  useEffect(() => {
    isDirtyRef.current = isDirty
  }, [isDirty])

  const fileName = useMemo(() => {
    const lastSlash = Math.max(filePath.lastIndexOf('/'), filePath.lastIndexOf('\\'))
    return filePath.substring(lastSlash + 1)
  }, [filePath])

  const language = useMemo(() => getLanguageForFileName(filePath), [filePath])
  /** 部分加载（按需加载未读完）：禁编辑——部分内容写回会截断丢失其后内容 */
  const isPartial = useMemo(
    () =>
      !!onLoadMore &&
      loadedBytes !== undefined &&
      size !== undefined &&
      loadedBytes < size,
    [onLoadMore, loadedBytes, size],
  )
  const editable = useMemo(
    () => !readOnly && !isPartial && isEditable(filePath),
    [readOnly, isPartial, filePath],
  )
  const isMarkdownFile = useMemo(() => {
    const ext = extractExtension(filePath)
    return MARKDOWN_EXTENSIONS.has(ext)
  }, [filePath])

  const isLargeFile = useMemo(
    () => (size ?? initialContent.length) > LARGE_FILE_THRESHOLD,
    [size, initialContent.length],
  )

  /** 按需加载：加载更多/加载全部（失败通知由装配层 reportError 负责，这里只管态） */
  const [loadingMore, setLoadingMore] = useState(false)
  const handleLoadMoreClick = useCallback(
    async (loadAll: boolean) => {
      if (!onLoadMore || loadingMore) return
      setLoadingMore(true)
      try {
        await onLoadMore(loadAll)
      } finally {
        setLoadingMore(false)
      }
    },
    [onLoadMore, loadingMore],
  )

  /** 内容容器的 ref，用于保存和恢复滚动位置 */
  const contentContainerRef = useRef<HTMLDivElement>(null)

  // ────────────────────────────────────────────
  // 引用增强协议位（向容器 FileCitationContainer 注册行号/函数名增强）
  // ────────────────────────────────────────────
  // 选区检测、浮条渲染与入列由容器级 FileCitationContainer 统一承担；编辑态
  // textarea 的原生选择语义由容器的可编辑元素豁免保障。本组件仅通过 enhancer
  // 协议基于 localContent 与内容区 DOM 回算行号与函数名；容器外渲染时注册静默忽略。
  const buildCitationEnhancement = useCallback(
    (ctx: FileCitationEnhanceContext): FileCitationEnhancement | null => {
      const container = contentContainerRef.current
      // range 缺失、容器未挂或选区落在内容区之外（如工具栏/底栏）→ null 走容器默认快照
      if (
        !container ||
        !ctx.range ||
        !container.contains(ctx.range.startContainer) ||
        !container.contains(ctx.range.endContainer)
      ) {
        return null
      }

      // 1) 优先用 DOM 选区计算行号（适用于 SyntaxHighlighter 多 span 的结构）
      let lineRange: { start: number; end: number } | null = null
      try {
        const preRange = document.createRange()
        preRange.selectNodeContents(container)
        preRange.setEnd(ctx.range.startContainer, ctx.range.startOffset)
        const textBefore = preRange.toString()
        const startLine = (textBefore.match(/\n/g) || []).length + 1
        const fullText = textBefore + ctx.selectedText
        const endLine = (fullText.match(/\n/g) || []).length + 1
        lineRange = { start: startLine, end: endLine }
      } catch {
        /* DOM 异常，fallback 到文本匹配 */
      }

      // 2) DOM 选区失败时，用 indexOf 在 localContent 中定位
      if (!lineRange) {
        const sourceIndex = localContent.indexOf(ctx.selectedText)
        if (sourceIndex >= 0) {
          const before = localContent.substring(0, sourceIndex)
          const startLine = (before.match(/\n/g) || []).length + 1
          const including = localContent.substring(0, sourceIndex + ctx.selectedText.length)
          const endLine = (including.match(/\n/g) || []).length + 1
          lineRange = { start: startLine, end: endLine }
        }
      }

      const funcName = lineRange ? detectFunctionName(localContent, lineRange.start) : null
      const lineInfo = lineRange
        ? lineRange.start === lineRange.end
          ? `L${lineRange.start}`
          : `L${lineRange.start}-${lineRange.end}`
        : ''

      let title: string
      if (funcName && lineInfo) {
        title = `${filePath}:${funcName}(${lineInfo})`
      } else if (funcName) {
        title = `${filePath}:${funcName}`
      } else if (lineInfo) {
        title = `${filePath}:${lineInfo}`
      } else {
        title = filePath
      }

      let excerpt = ctx.selectedText
      if (lineRange) {
        const { start } = lineRange
        excerpt = ctx.selectedText
          .split('\n')
          .map((line, idx) => `L${start + idx}: ${line}`)
          .join('\n')
      }
      return { title, excerpt }
    },
    [filePath, localContent],
  )
  const citationEnhancer = useMemo(
    () => ({ enhance: buildCitationEnhancement }),
    [buildCitationEnhancement],
  )
  useFileCitationEnhancer(citationEnhancer)

  /** 当外部 content 变化时同步（如文件重新加载） */
  useEffect(() => {
    setLocalContent(initialContent)
    setIsDirty(false)
    setSaveError(null)
    setExternalChange(null)
  }, [initialContent])

  /** 保存当前滚动位置 */
  const saveScrollPosition = useCallback(() => {
    const container = contentContainerRef.current
    if (!container) return null
    return {
      scrollTop: container.scrollTop,
      scrollLeft: container.scrollLeft,
    }
  }, [])

  /** 恢复滚动位置 */
  const restoreScrollPosition = useCallback((pos: { scrollTop: number; scrollLeft: number } | null) => {
    if (!pos) return
    const container = contentContainerRef.current
    if (!container) return
    requestAnimationFrame(() => {
      container.scrollTop = pos.scrollTop
      container.scrollLeft = pos.scrollLeft
    })
  }, [])

  /** 订阅文件外部变更事件 当文件被外部修改时，如果当前没有未保存的修改，自动同步新内容； */
  useEffect(() => {
    if (!tabId) return

    const handleFileChange = (newContent: string, newSize?: number) => {
      if (isDirtyRef.current) {
        // 有未保存修改，显示覆盖提示
        setExternalChange({ content: newContent, size: newSize })
      } else {
        // 无未保存修改，直接同步，保持滚动位置
        const scrollPos = saveScrollPosition()
        setLocalContent(newContent)
        setIsDirty(false)
        setSaveError(null)
        restoreScrollPosition(scrollPos)
      }
    }

    subscribeFileChange(tabId, handleFileChange)
    return () => unsubscribeFileChange(tabId, handleFileChange)
  }, [tabId, saveScrollPosition, restoreScrollPosition])

  /** 处理外部变更覆盖 用户确认用外部修改覆盖当前未保存的内容。 */
  const handleAcceptExternalChange = useCallback(() => {
    if (externalChange) {
      const scrollPos = saveScrollPosition()
      setLocalContent(externalChange.content)
      setIsDirty(false)
      setSaveError(null)
      setExternalChange(null)
      restoreScrollPosition(scrollPos)
    }
  }, [externalChange, saveScrollPosition, restoreScrollPosition])

  /** 忽略外部变更 用户选择保留当前修改，忽略外部变更。 */
  const handleIgnoreExternalChange = useCallback(() => {
    setExternalChange(null)
  }, [])

  /** 处理保存 */
  const handleSave = useCallback(async () => {
    if (!isDirty || isSaving) return
    setIsSaving(true)
    setSaveError(null)
    try {
      const success = await onSave(localContent)
      if (success) {
        setIsDirty(false)
      } else {
        setSaveError('保存失败')
      }
    } catch {
      setSaveError('保存失败，请重试')
    } finally {
      setIsSaving(false)
    }
  }, [isDirty, isSaving, localContent, onSave])

  /** Ctrl+S 快捷键 */
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 's') {
        e.preventDefault()
        if (editable && isDirty && !isSaving) {
          handleSave()
        }
      }
    }
    document.addEventListener('keydown', handleKeyDown)
    return () => document.removeEventListener('keydown', handleKeyDown)
  }, [editable, isDirty, isSaving, handleSave])

  /** 同步 textarea 滚动位置到 pre 高亮层 */
  const handleScroll = useCallback(() => {
    const textarea = textareaRef.current
    const pre = preRef.current
    if (textarea && pre) {
      pre.scrollTop = textarea.scrollTop
      pre.scrollLeft = textarea.scrollLeft
    }
  }, [])

  /** 处理文本变更 */
  const handleChange = useCallback(
    (e: React.ChangeEvent<HTMLTextAreaElement>) => {
      if (!editable) return
      const newContent = e.target.value
      setLocalContent(newContent)
      setIsDirty(newContent !== initialContent)
      setSaveError(null)
    },
    [editable, initialContent],
  )

  // 只读高亮块：大文件/只读预览/编辑三分支共用同一渲染契约（提取防克隆漂移）
  const codeHighlighter = (
    <PrismSyntaxHighlighter
      language={language}
      // eslint-disable-next-line no-restricted-syntax -- react-syntax-highlighter 官方 API style prop（主题配色对象直传），非 DOM 内联样式
      style={codeHighlightStyle}
      showLineNumbers={true}
      wrapLongLines={true}
      lineProps={HIGHLIGHTER_LINE_PROPS}
      customStyle={{
        margin: 0,
        borderRadius: 0,
        fontSize: '0.8125rem',
        background: 'var(--code-bg)',
        color: 'var(--code-text)',
        minHeight: '100%',
      }}
      codeTagProps={{
        style: {
          fontFamily:
            'ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace',
        },
      }}
    >
      {localContent}
    </PrismSyntaxHighlighter>
  )

  // 大文件提示
  if (isLargeFile && editable) {
    return (
      <div className={cn('flex h-full flex-col', className)}>
        <div className="border-border bg-muted/30 flex items-center gap-2 border-b px-4 py-2">
          <FileText className="text-muted-foreground h-4 w-4" />
          <span className="text-foreground text-sm font-medium">{fileName}</span>
          <span className="text-muted-foreground ml-2 text-xs">
            ({((size ?? initialContent.length) / 1024).toFixed(1)} KB)
          </span>
        </div>
        <div className="flex flex-1 items-center justify-center p-8">
          <div className="text-center">
            <AlertTriangle className="mx-auto mb-3 h-10 w-10 text-status-warning" />
            <p className="text-foreground mb-1 text-sm font-medium">文件过大，无法编辑</p>
            <p className="text-muted-foreground text-xs">
              文件大小超过 1MB（当前 {(size ?? initialContent.length / 1024).toFixed(1)} KB），
              为保证编辑性能，请使用本地编辑器修改。
            </p>
          </div>
        </div>
      </div>
    )
  }

  // 不可编辑文件：始终使用只读预览模式，不显示切换按钮
  if (!editable) {
    return (
      <div className={cn('flex h-full flex-col', className)}>
        <div className="border-border bg-muted/30 flex items-center gap-2 border-b px-4 py-2">
          <FileText className="text-muted-foreground h-4 w-4" />
          <span className="text-foreground text-sm font-medium">{fileName}</span>
          <span className="text-muted-foreground ml-2 text-xs">
            {isPartial ? `（只读预览 · 按需加载）` : '（只读预览）'}
          </span>
        </div>
        <div ref={contentContainerRef} className="relative min-h-0 flex-1 overflow-auto">
          {codeHighlighter}
        </div>
        {isPartial && onLoadMore && (
          <div className="border-border bg-muted/30 flex flex-wrap items-center justify-center gap-3 border-t px-4 py-2.5">
            <span className="text-muted-foreground text-xs">
              已加载 {loadedBytes !== undefined ? formatFileSize(loadedBytes) : ''}
              {size !== undefined ? ` / 共 ${formatFileSize(size)}` : ''}
              （大文件按需加载，编辑需先加载全部）
            </span>
            <button
              onClick={() => void handleLoadMoreClick(false)}
              disabled={loadingMore}
              className={cn(
                'flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium transition-colors',
                loadingMore
                  ? 'bg-muted text-muted-foreground cursor-not-allowed'
                  : 'bg-primary text-primary-foreground hover:bg-primary/90',
              )}
            >
              {loadingMore ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
              加载更多
            </button>
            <button
              onClick={() => void handleLoadMoreClick(true)}
              disabled={loadingMore}
              className={cn(
                'flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium transition-colors',
                loadingMore
                  ? 'bg-muted text-muted-foreground cursor-not-allowed'
                  : 'bg-muted text-muted-foreground hover:bg-muted hover:text-foreground',
              )}
            >
              加载全部
            </button>
          </div>
        )}
      </div>
    )
  }

  // 可编辑文件：支持预览/编辑模式切换
  return (
    <div className={cn('flex h-full flex-col', className)}>
      {/* 外部变更提示条 */}
      {externalChange && (
        <div className="flex items-center justify-between border-b border-status-warning/30 bg-status-warning/10 px-4 py-2">
          <div className="flex items-center gap-2">
            <RefreshCw className="h-3.5 w-3.5 text-status-warning" />
            <span className="text-xs text-status-warning">
              文件已被外部修改
            </span>
          </div>
          <div className="flex items-center gap-2">
            <button
              onClick={handleAcceptExternalChange}
              className="flex items-center gap-1 rounded-md bg-status-warning px-2.5 py-1 text-xs font-medium text-status-warning-foreground transition-colors hover:bg-status-warning/80"
              title="用外部修改覆盖当前内容"
            >
              <RefreshCw className="h-3 w-3" />
              覆盖
            </button>
            <button
              onClick={handleIgnoreExternalChange}
              className="flex items-center gap-1 rounded-md bg-muted px-2.5 py-1 text-xs font-medium text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
              title="保留当前修改"
            >
              忽略
            </button>
          </div>
        </div>
      )}

      {/* 工具栏 */}
      <div className="border-border bg-muted/30 flex items-center justify-between border-b px-4 py-2">
        <div className="flex items-center gap-2">
          <FileText className="text-muted-foreground h-4 w-4" />
          <span className="text-foreground text-sm font-medium">
            {fileName}
            {!isPreview && isDirty && <span className="text-status-warning ml-0.5">*</span>}
          </span>
          <span className="text-muted-foreground text-xs lowercase">{language}</span>
        </div>
        <div className="flex items-center gap-2">
          {saveError && (
            <span className="text-destructive text-xs">{saveError}</span>
          )}
          {/* 编辑模式下显示保存按钮 */}
          {!isPreview && (
            <button
              onClick={handleSave}
              disabled={!isDirty || isSaving}
              className={cn(
                'flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs transition-colors',
                isDirty && !isSaving
                  ? 'bg-primary text-primary-foreground hover:bg-primary/90'
                  : 'bg-muted text-muted-foreground cursor-not-allowed',
              )}
              title="保存 (Ctrl+S)"
            >
              <Save className="h-3.5 w-3.5" />
              {isSaving ? '保存中...' : '保存'}
            </button>
          )}
          {/* 预览/编辑切换按钮 */}
          <button
            onClick={() => setIsPreview((prev) => !prev)}
            className={cn(
              'flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium transition-colors',
              !isPreview
                ? 'bg-status-info text-status-info-foreground'
                : 'bg-muted text-muted-foreground hover:bg-muted hover:text-foreground',
            )}
            title={isPreview ? '切换到编辑模式' : '切换到预览模式'}
          >
            {!isPreview ? (
              <>
                <Eye className="h-3.5 w-3.5" />
                <span>查看</span>
              </>
            ) : (
              <>
                <Pencil className="h-3.5 w-3.5" />
                <span>编辑</span>
              </>
            )}
          </button>
        </div>
      </div>

      {/* 内容区域：根据模式切换渲染 */}
      {isPreview ? (
        /* 预览模式：Markdown 文件使用 LobeChatMarkdown 渲染，其他使用 SyntaxHighlighter */
        isMarkdownFile ? (
          <div
            ref={contentContainerRef}
            className="prose prose-sm dark:prose-invert max-w-none min-h-0 flex-1 overflow-auto p-4 relative"
          >
            <LobeChatMarkdown content={localContent} onLinkClick={attachmentLinkInterceptor} />
          </div>
        ) : (
          <div ref={contentContainerRef} className="relative min-h-0 flex-1 overflow-auto">
            {codeHighlighter}
          </div>
        )
      ) : (
        /* 编辑模式：textarea + 语法高亮背景 */
        <div ref={contentContainerRef} className="relative min-h-0 flex-1 overflow-hidden">
          {/* 语法高亮底层（用于视觉参考，实际编辑在 textarea 上层） */}
          <pre
            ref={preRef}
            className="pointer-events-none absolute inset-0 scrollbar-transparent p-4 text-sm"
            // eslint-disable-next-line no-restricted-syntax -- 主题变量 + 与 textarea 编辑层逐项同步的层叠契约（字体/行高/tabSize），非任意内联样式
            style={{
              background: 'var(--code-bg)',
              color: 'var(--code-text)',
              fontFamily:
                'ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace',
              fontSize: '0.8125rem',
              lineHeight: '1.6',
              margin: 0,
              whiteSpace: 'pre-wrap',
              wordWrap: 'break-word',
              overflow: 'auto',
              tabSize: 4,
            }}
            aria-hidden="true"
          >
            {localContent}
          </pre>

          {/* 文本编辑区域 */}
          <textarea
            ref={textareaRef}
            value={localContent}
            onChange={handleChange}
            onScroll={handleScroll}
            className="absolute inset-0 h-full w-full resize-none p-4 text-sm"
            // eslint-disable-next-line no-restricted-syntax -- 透明文字+caret 主题色+与下层 pre 高亮层逐项同步，语法高亮由 pre 承载的层叠契约
            style={{
              background: 'transparent',
              color: 'transparent',
              caretColor: 'var(--code-text)',
              fontFamily:
                'ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace',
              fontSize: '0.8125rem',
              lineHeight: '1.6',
              border: 'none',
              outline: 'none',
              whiteSpace: 'pre-wrap',
              wordWrap: 'break-word',
              overflow: 'auto',
              margin: 0,
              tabSize: 4,
            }}
            spellCheck={false}
            autoComplete="off"
            autoCorrect="off"
            autoCapitalize="off"
          />
        </div>
      )}
    </div>
  )
}
