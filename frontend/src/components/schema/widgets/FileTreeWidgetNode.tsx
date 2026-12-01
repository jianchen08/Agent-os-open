/**
 * FileTreeWidget 的树节点组件（自 FileTreeWidget.tsx 按职责拆出，实现逐字保留）：
 * 递归渲染单个树节点及其子节点，处理展开/折叠动画、状态图标、进度条、
 * 启用开关与行内操作按钮。
 */
import React, { useCallback } from 'react'
import {
  ChevronRight,
  FolderOpen,
  Folder,
  File,
  CircleDot,
  CheckCircle2,
  XCircle,
  Ban,
  PauseCircle,
  ClipboardList,
  PlayCircle,
  Loader2,
  AlertCircle,
  MessageSquare,
  ExternalLink,
  Link,
} from '@/assets/icons'
import { formatTime, PRIORITY_LABELS } from './fileTreeFormatting'
import { getNodeField, getStableNodeId, isExpandableType } from './fileTreeUtils'
import { openWorkspaceTreeTab } from './workspaceTreeTab'
import type { FileTreeStatusConfigItem as StatusConfigItem, TreeNodeData } from './fileTreeActions'

/** 根据状态配置获取状态图标组件（normalize = 域词表归一化，缺省恒等） */
function getStatusIcon(
  status: string,
  config: Record<string, StatusConfigItem>,
  normalize: (status: string) => string = (s) => s,
): { icon: React.ReactNode; color: string; label: string } {
  const statusConf = config[normalize(status)] ?? config[status]
  if (!statusConf) {
    return { icon: <CircleDot className="h-4 w-4" />, color: 'text-status-pending', label: status }
  }

  const color = statusConf.color
  const iconMap: Record<string, React.ReactNode> = {
    clock: <AlertCircle className={`h-4 w-4 ${color}`} />,
    loader: <Loader2 className={`h-4 w-4 ${color} animate-spin`} />,
    check: <CheckCircle2 className={`h-4 w-4 ${color}`} />,
    'x-circle': <XCircle className={`h-4 w-4 ${color}`} />,
    ban: <Ban className={`h-4 w-4 ${color}`} />,
    pause: <PauseCircle className={`h-4 w-4 ${color}`} />,
    clipboard: <ClipboardList className={`h-4 w-4 ${color}`} />,
    play: <PlayCircle className={`h-4 w-4 ${color}`} />,
  }

  return {
    icon: iconMap[statusConf.icon] ?? <CircleDot className={`h-4 w-4 ${color}`} />,
    color,
    label: statusConf.label,
  }
}

/** 根据 text-* 颜色类名返回对应的半透明背景色类名，提高状态标签对比度 */
function statusBgClass(colorClass: string): string {
  const bgMap: Record<string, string> = {
    'text-status-success': 'bg-status-success/15',
    'text-status-error': 'bg-status-error/15',
    'text-status-warning': 'bg-status-warning/15',
    'text-status-info': 'bg-status-info/15',
    'text-status-running': 'bg-status-running/15',
    'text-status-pending': 'bg-status-pending/15',
  }
  return bgMap[colorClass] ?? ''
}

/** 树节点组件属性 */
interface TreeNodeProps {
  /** 节点数据 */
  node: TreeNodeData
  /** 当前深度 */
  depth: number
  /** 展开的节点 ID 集合 */
  expandedIds: Set<string>
  /** 选中的节点 ID */
  selectedId: string | null
  /** 是否显示状态图标 */
  showStatus: boolean
  /** 是否显示进度条 */
  showProgress: boolean
  /** 是否显示启用/禁用开关 */
  showEnabledToggle: boolean
  /** 节点图标字段名 */
  nodeIconField: string
  /** 节点标题字段名 */
  nodeTitleField: string
  /** 节点状态字段名 */
  nodeStatusField: string
  /** 子节点字段名 */
  nodeChildrenField: string
  /** 状态配置映射 */
  statusConfig: Record<string, StatusConfigItem>
  /** 展开/折叠回调 */
  onToggle: (nodeId: string) => void
  /** 选中回调 */
  onSelect: (nodeId: string) => void
  /** 节点点击回调（用于打开对话） */
  onNodeClick?: (node: TreeNodeData) => void
  /** 文件节点点击回调（用于打开文件编辑器） */
  onFileClick?: (filePath: string, fileName: string) => void
  /** 目录/链接行点击回调（目录选择场景追踪当前目录） */
  onDirectoryClick?: (node: TreeNodeData) => void
  /** 数据刷新回调（暂停/恢复操作后触发） */
  onRefresh?: () => void
  /** 正在切换中的节点 ID 集合 */
  togglingIds: Set<string>
  /** 开关受控值判定：节点当前是否启用（域绑定注入；缺省恒 false） */
  isNodeEnabled?: (status: string | undefined) => boolean
  /** 容器节点判定（域绑定注入；缺省恒 false） */
  isContainerNode?: (node: TreeNodeData) => boolean
  /** 状态归一化（域词表折叠，图标/筛选比较用；缺省恒等） */
  normalizeStatus?: (status: string) => string
  /** 级联切换启用/禁用回调 */
  onToggleEnabled: (nodeId: string, enabled: boolean) => void
  /** 右键菜单回调（用于文件操作上下文菜单） */
  onContextMenu?: (e: React.MouseEvent, node: TreeNodeData) => void
  /** 懒加载触发回调（workspace 文件树：展开未加载的目录/链接节点时拉取该层） */
  onExpandLazy?: (node: TreeNodeData) => void
}

/** 树节点组件 递归渲染单个树节点及其子节点，处理展开/折叠动画、 */
export function TreeNode({
  node,
  depth,
  expandedIds,
  selectedId,
  showStatus,
  showProgress,
  showEnabledToggle,
  nodeIconField,
  nodeTitleField,
  nodeStatusField,
  nodeChildrenField,
  statusConfig,
  onToggle,
  onSelect,
  onNodeClick,
  onFileClick,
  onDirectoryClick,
  onRefresh,
  togglingIds,
  isNodeEnabled,
  isContainerNode,
  normalizeStatus,
  onToggleEnabled,
  onContextMenu,
  onExpandLazy,
}: TreeNodeProps): React.ReactNode {
  const nodeId = getStableNodeId(node)
  const title = String(getNodeField(node, nodeTitleField) ?? '未命名')
  const icon = getNodeField(node, nodeIconField) as string | undefined
  const status = getNodeField(node, nodeStatusField) as string | undefined
  const children = getNodeField(node, nodeChildrenField) as TreeNodeData[] | undefined
  const progress = node.progress as number | undefined
  const priority = node.priority as string | undefined
  const createdAt = node.created_at as string | undefined
  const error = node.error as string | undefined
  const pipelineRunId = node.pipeline_run_id as string | undefined
  const wsMode = node.ws_mode as string | undefined
  const wsPath = node.ws_path as string | undefined
  const agentName = node.agent_name as string | undefined
  const hasChildren = Array.isArray(children) && children.length > 0
  const childCount = Array.isArray(children) ? children.length : 0
  const isExpanded = expandedIds.has(nodeId)
  const isSelected = selectedId === nodeId
  const isContainer = isContainerNode?.(node) ?? false
  const hasPipeline = !!pipelineRunId && !isContainer
  const hasWorkspace = !!wsMode && wsMode !== 'shared' && !!wsPath
  /** 可展开形态：有已加载子项，或类型本身可展开（懒加载目录/链接未拉取前无 children） */
  const isExpandable = hasChildren || isExpandableType(node)
  /** 子层是否已拉取过（含空目录），拉取过就不再重复触发懒加载 */
  const lazyLoaded = node.lazyLoaded === true
  const isLinkNode = (node.type as string) === 'link'

  /** 当前节点是否启用（由域绑定的状态词表判定，后端状态驱动） */
  const isEnabled = isNodeEnabled?.(status) ?? false

  /** 是否有元信息需要显示第二行 */
  const hasMeta = error && error.trim().length > 0

  const handleClick = useCallback(() => {
    onSelect(nodeId)
    if (isExpandable) {
      // 目录/链接行点击：目录选择场景追踪当前目录（回调在先，展开照旧）
      onDirectoryClick?.(node)
      // 未拉取过子层先触发懒加载（收起态重复点击由上层按已加载去重），
      // 展开/收起状态照常切换——子项就位后随合并数据自动呈现
      if (!lazyLoaded) onExpandLazy?.(node)
      onToggle(nodeId)
    } else if (onFileClick) {
      // 文件节点点击：使用 path 字段作为文件路径，fallback 到 nodeId
      const filePath = (node.path as string) ?? nodeId
      onFileClick(filePath, title)
    }
  }, [nodeId, isExpandable, lazyLoaded, onExpandLazy, node, onToggle, onSelect, onFileClick, onDirectoryClick, title])

  const handleChevronClick = useCallback(
    (e: React.MouseEvent) => {
      e.stopPropagation()
      // 箭头与行点击同语义：未拉取过子层先触发懒加载（handleClick 同款去重），
      // 否则箭头只切展开态、未加载目录展开后子项空白
      if (isExpandable && !lazyLoaded) onExpandLazy?.(node)
      onToggle(nodeId)
    },
    [nodeId, onToggle, isExpandable, lazyLoaded, onExpandLazy, node],
  )

  /** 处理对话按钮点击 仅当节点拥有 pipeline_run_id 时才触发对话打开， */
  const handleConversationClick = useCallback(
    (e: React.MouseEvent) => {
      e.stopPropagation()
      if (onNodeClick && hasPipeline) {
        onNodeClick(node)
      }
    },
    [onNodeClick, hasPipeline, node],
  )

  /** 处理打开工作空间按钮点击 通过 component-based tab 创建文件树标签，数据由 FileTreeWidget */
  const handleOpenWorkspace = useCallback(
    (e: React.MouseEvent) => {
      e.stopPropagation()
      if (!nodeId || !wsPath) return
      try {
        openWorkspaceTreeTab(nodeId, title || '')
      } catch {
        // 静默失败
      }
    },
    [nodeId, wsPath, title],
  )

  /** 处理开关切换点击 级联切换：将自身及所有下级子任务统一设置为新状态 */
  const handleEnabledToggle = useCallback(
    (e: React.MouseEvent) => {
      e.stopPropagation()
      if (!nodeId) return
      onToggleEnabled(nodeId, !isEnabled)
    },
    [nodeId, isEnabled, onToggleEnabled],
  )

  const statusInfo = showStatus && status ? getStatusIcon(status, statusConfig, normalizeStatus) : null

  const clampedProgress =
    typeof progress === 'number' ? Math.max(0, Math.min(100, progress)) : null

  /** 优先级配置 */
  const priorityConf = priority ? PRIORITY_LABELS[priority] ?? PRIORITY_LABELS.normal : null

  /** 格式化创建时间 */
  const formattedTime = formatTime(createdAt)

  /** 是否有操作按钮需要显示 */
  const hasActions = hasPipeline || hasWorkspace

  // 失败/完成/暂停等非活跃任务统一使用 opacity-80（0.8 不透明度）。
  // 注意：opacity 仅作用于"当前节点行"的 div，不能加在包住子节点的外层 div 上，
  // 否则 TreeNode 递归时父子 opacity 会乘法叠加（0.8 × 0.8 × ...），
  // 导致越深的子节点越透明、越看不清。
  const inactiveOpacityClass = showEnabledToggle && !isEnabled ? 'opacity-80' : ''

  return (
    <div
      onContextMenu={(e) => onContextMenu?.(e, node)}
    >
      <div
        className={`group flex cursor-pointer items-start py-1.5 transition-colors hover:bg-muted ${
          isSelected
            ? 'bg-accent/50 border-l-2 border-l-status-info'
            : 'border-l-2 border-l-transparent'
        } ${inactiveOpacityClass}`}
          // eslint-disable-next-line no-restricted-syntax -- 树形缩进随 depth 动态计算，无法静态化为 Tailwind 类
        style={{ paddingLeft: `${depth * 20 + 8}px` }}
        onClick={handleClick}
      >
        <div className="flex shrink-0 items-center pt-0.5">
          {showEnabledToggle && (
          <button
            className={`mr-1.5 flex h-4 w-7 shrink-0 items-center rounded-full p-0.5 transition-colors ${
              isEnabled
                ? 'bg-status-info justify-end'
                : 'bg-muted justify-start'
            }`}
            onClick={handleEnabledToggle}
            title={isEnabled ? '点击禁用（将级联禁用所有子任务）' : '点击启用'}
            tabIndex={-1}
          >
            <div className={`h-3 w-3 rounded-full shadow-sm transition-transform ${
              isEnabled ? 'bg-status-info-foreground' : 'bg-muted-foreground'
            }`} />
          </button>
          )}
          <button
            className={`mr-1 flex h-5 w-5 items-center justify-center rounded transition-transform ${
              isExpandable
                ? 'text-muted-foreground hover:text-foreground'
                : 'invisible'
            }`}
            onClick={handleChevronClick}
            tabIndex={-1}
          >
            <ChevronRight
              className={`h-3.5 w-3.5 transition-transform duration-200 ${
                isExpanded ? 'rotate-90' : ''
              }`}
            />
          </button>

          {icon ? (
            <span className="mr-1.5 shrink-0 text-sm">{icon}</span>
          ) : isLinkNode ? (
            // 链接节点（junction/symlink）——图标随行文本 currentColor 继承（显式 status-info 选中行对比不足）
            <Link className="mr-1.5 h-4 w-4 shrink-0" />
          ) : isExpandable ? (
            isExpanded ? (
              <FolderOpen className="text-status-warning mr-1.5 h-4 w-4 shrink-0" />
            ) : (
              <Folder className="text-status-warning mr-1.5 h-4 w-4 shrink-0" />
            )
          ) : (
            <File className="text-muted-foreground mr-1.5 h-4 w-4 shrink-0" />
          )}

          {statusInfo && (
            <span className="mr-1.5 shrink-0" title={statusInfo.label}>
              {statusInfo.icon}
            </span>
          )}
        </div>

        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1.5">
            <span className={`truncate text-sm ${isSelected ? 'text-foreground font-medium' : 'text-foreground/90'}`}>
              {title}
            </span>
            {agentName && agentName.trim() && (
              <span className="shrink-0 rounded bg-primary/10 px-1.5 py-0 text-[10px] text-primary/70">
                {agentName.trim()}
              </span>
            )}
            {statusInfo && (
              <span className={`shrink-0 rounded px-1 text-[10px] font-medium ${statusInfo.color} ${statusBgClass(statusInfo.color)}`}>
                {statusInfo.label}
              </span>
            )}
            {hasChildren && (
              <span className="text-muted-foreground/50 shrink-0 text-[10px]">
                [{childCount}]
              </span>
            )}
          </div>

          {hasMeta && (
            <div className="mt-0.5 space-y-0.5">
              {error && error.trim().length > 0 && (
                <p className="truncate text-[11px] leading-tight text-status-error">
                  ⚠ {error}
                </p>
              )}
              <div className="flex items-center gap-2 text-[10px] text-muted-foreground/50">
                {priorityConf && priority !== 'normal' && (
                  <span className={priorityConf.color}>{priorityConf.label}</span>
                )}
                {formattedTime && (
                  <span>{formattedTime}</span>
                )}
              </div>
            </div>
          )}

          {showProgress && clampedProgress !== null && (
            <div className="mt-1 flex items-center gap-2">
              <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-muted">
                <div
                  className="h-full rounded-full bg-status-info transition-all duration-500 ease-out"
                    // eslint-disable-next-line no-restricted-syntax -- 进度条宽度为动态百分比，无法静态化
                  style={{ width: `${clampedProgress}%` }}
                />
              </div>
              <span className="text-muted-foreground shrink-0 text-[10px] tabular-nums">
                {clampedProgress}%
              </span>
            </div>
          )}
        </div>

        {/* 操作按钮区域 */}
        {hasActions && (
          <div className="flex shrink-0 items-center gap-0.5 pr-2 pt-0.5">
            {/* 对话按钮：仅当节点拥有 pipeline_run_id 时显示 */}
            {hasPipeline && (
              <button
                className="flex h-6 w-6 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
                onClick={handleConversationClick}
                title="打开对话"
                tabIndex={-1}
              >
                <MessageSquare className="h-3.5 w-3.5" />
              </button>
            )}

            {/* 打开工作空间按钮：当节点具有独立工作空间时显示 */}
            {hasWorkspace && (
              <button
                className="flex h-6 w-6 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
                onClick={handleOpenWorkspace}
                title={`打开工作空间: ${wsPath}`}
                tabIndex={-1}
              >
                <ExternalLink className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        )}
      </div>

      {childCount > 0 && isExpanded && (
        <div>
          {children?.map((child) => (
            <TreeNode
              key={getStableNodeId(child)}
              node={child}
              depth={depth + 1}
              expandedIds={expandedIds}
              selectedId={selectedId}
              showStatus={showStatus}
              showProgress={showProgress}
              showEnabledToggle={showEnabledToggle}
              nodeIconField={nodeIconField}
              nodeTitleField={nodeTitleField}
              nodeStatusField={nodeStatusField}
              nodeChildrenField={nodeChildrenField}
              statusConfig={statusConfig}
              onToggle={onToggle}
              onSelect={onSelect}
              onNodeClick={onNodeClick}
              onFileClick={onFileClick}
              onDirectoryClick={onDirectoryClick}
              onRefresh={onRefresh}
              togglingIds={togglingIds}
              isNodeEnabled={isNodeEnabled}
              isContainerNode={isContainerNode}
              normalizeStatus={normalizeStatus}
              onToggleEnabled={onToggleEnabled}
              onContextMenu={onContextMenu}
              onExpandLazy={onExpandLazy}
            />

          ))}

        </div>
      )}
    </div>
  )

}
