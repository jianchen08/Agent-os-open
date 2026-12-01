/** 通用树形组件 根据 Schema 渲染树形结构，支持递归嵌套、展开/折叠、状态图标、 */

import React, { useState, useCallback, useMemo, useEffect, useRef } from 'react'
import {
  Search,
  FolderTree,
  Loader2,
  ArrowUpDown,
  Plus,
} from '@/assets/icons'
import { Button } from '@/components/ui/button'
import apiClient from '@/services/api/client'
import { parseDataSourceRef, resolveDataSource } from '@/services/schema/parser'
import { isLazyTreeSource } from '@/services/schema/treeDataSources'
import { CreateTaskFormModal } from './CreateTaskFormModal'
import {
  getFileTreeDomainBinding,
  type TreeNodeData,
} from './fileTreeActions'
import {
  FileTreeContextMenu,
  type ContextMenuContext,
  type ContextMenuTreeNode,
} from './FileTreeContextMenu'
import { extractRequestError, loadErrorDomain } from './fileTreeErrors'
import {
  EMPTY_ACTIVE_SET,
  collectDescendantIds,
  collectExpandedIds,
  extractTreeConfig,
  extractTreeData,
  filterNodes,
  filterNodesByStatus,
  findChildrenById,
  getNodeField,
  getStableNodeId,
  isExpandableType,
  loadExpandedIds,
  mergeLazyChildren,
  saveExpandedIds,
  sortNodes,
  type SortMode,
  type StatusFilterVocabulary,
} from './fileTreeUtils'
import { TreeNode } from './FileTreeWidgetNode'


// ═════════════════════════════════════════════════════════════════
/** 排序模式循环切换（模块级常量：与组件实例状态无关，hook 稳定引用） */
const SORT_CYCLE: SortMode[] = ['none', 'name-asc', 'name-desc', 'type']
const SORT_LABELS: Record<SortMode, string> = {
  none: '默认排序',
  'name-asc': '名称 A→Z',
  'name-desc': '名称 Z→A',
  type: '文件夹优先',
}

/** 通用树形组件 支持递归嵌套、展开/折叠动画、状态图标、进度条、 */
export function FileTreeWidget(rawProps: Record<string, unknown>) {
  const config = extractTreeConfig(rawProps)
  const allData = extractTreeData(rawProps)

  /** 树标题 */
  const title = config.title ?? (rawProps.title as string | undefined)
  /** 是否显示状态图标 */
  const showStatus = config.showStatus ?? true
  /** 是否显示进度条 */
  const showProgress = config.showProgress ?? false
  /** 默认展开层级 */
  const expandLevel = config.expandLevel ?? -1
  /** 节点图标字段名 */
  const nodeIconField = config.nodeIconField ?? 'icon'
  /** 节点标题字段名 */
  const nodeTitleField = config.nodeTitleField ?? 'title'
  /** 节点状态字段名 */
  const nodeStatusField = config.nodeStatusField ?? 'status'
  /** 子节点字段名 */
  const nodeChildrenField = config.nodeChildrenField ?? 'children'
  /** 是否显示搜索框 */
  const showSearch = config.showSearch ?? false
  /** 空/加载态渲染成一行（默认 false = 居中大态，供整页树场景；嵌在产物区
   *  等辅助位时置 true——辅助区块没有内容就不该占版面） */
  const compactStates = rawProps.compactStates === true

  /** 是否显示状态筛选器（默认跟随 showStatus） */
  const showStatusFilter = config.showStatusFilter ?? showStatus
  /** 域绑定（任务树等数据源域经注册缝注入动作与状态词表；文件树等场景为 null） */
  const domainBinding = getFileTreeDomainBinding()
  /** 默认筛选状态值（缺省取域词表默认值，如任务树默认 running；无域绑定为空 = 全部） */
  const defaultStatusFilterValue = config.defaultStatusFilter ?? domainBinding?.statuses.defaultFilter ?? ''

  /** 是否显示启用/禁用开关（需域绑定提供切换动作；懒加载数据源默认隐藏） */
  const ds = rawProps.dataSource as string | undefined
  /** 懒加载树模式（workspace:// 工作区文件树 / fsbrowse:// 多端目录树索引，
   *  协议集合见 treeDataSources）：数据驱动为单层列举，展开按 path 拉一层 */
  const isLazySource = isLazyTreeSource(ds)
  const showEnabledToggle = config.showEnabledToggle ?? (!!domainBinding && !isLazySource)
  /** 合并状态配置（域词表配置为基座，props 显式配置覆盖） */
  const statusConfig = { ...domainBinding?.statuses.config, ...(config.statusConfig ?? {}) }
  /** 状态筛选选项（「全部」+ 域词表；无域绑定只余「全部」） */
  const statusFilterOptions = [
    { value: '', label: '全部' },
    ...(domainBinding?.statuses.filterOptions ?? []),
  ]
  /** 节点点击回调 */
  const onNodeClick = config.onNodeClick ?? (rawProps.onNodeClick as ((node: TreeNodeData) => void) | undefined)
  /** 文件节点点击回调 */
  const onFileClick = config.onFileClick ?? (rawProps.onFileClick as ((filePath: string, fileName: string) => void) | undefined)
  /** 目录/链接行点击回调（目录选择场景） */
  const onDirectoryClick = config.onDirectoryClick ?? (rawProps.onDirectoryClick as ((node: TreeNodeData) => void) | undefined)
  /** 会话 ID */
  const sessionId = config.sessionId ?? (rawProps.sessionId as string | undefined)
  /** 树的唯一标识（用于 localStorage 持久化展开状态） */
  const treeKey = `${sessionId ?? 'default'}_${title ?? 'untitled'}`
  /** 从 localStorage 恢复的展开状态（null 表示无保存记录，需用默认值） */
  const restoredExpandedIds = useMemo(() => loadExpandedIds(treeKey), [treeKey])
  /** 刷新 key（WebSocket 连接状态变化时更新，触发任务树重新加载） */
  const refreshKey = (rawProps.refreshKey as string) ?? ''

  /** 远程加载的树数据（sessionId 驱动） */
  const [remoteTreeData, setRemoteTreeData] = useState<TreeNodeData[]>([])
  /** 是否正在加载远程数据 */
  const [isLoadingRemote, setIsLoadingRemote] = useState(false)
  /** 远程加载失败信息（null=正常；空树 + 错误 → 显式错误态而非伪装"无数据"） */
  const [remoteError, setRemoteError] = useState<string | null>(null)
  /** 内部刷新计数器（暂停/恢复操作后递增以触发重新加载） */
  const [internalRefresh, setInternalRefresh] = useState(0)
  /** 标记是否已完成首次加载，用于区分首次加载与刷新，避免刷新时闪烁 loading */
  const hasLoadedRef = useRef(false)
  /** workspace 懒加载：已拉取子层（目录相对路径 → 一层直接子项；空数组=已拉取且为空） */
  const [childrenByDir, setChildrenByDir] = useState<Record<string, TreeNodeData[]>>({})
  /** workspace 懒加载：层级加载失败/截断信息（目录相对路径 → 可读原因，渲染在该目录节点 error 位） */
  const [layerErrors, setLayerErrors] = useState<Record<string, string>>({})
  /** workspace 根层截断标记（后端单层条目数封顶时为 true，底部渲染截断提示） */
  const [rootTruncated, setRootTruncated] = useState(false)

  /** childrenByDir / expandedIds 的 ref 镜像：懒加载触发（handleExpandLazy）读
   *  已加载目录去重、刷新流程（loadTreeData）读展开集合做展开链补拉——避免把
   *  高频变化的 state 依赖进回调与加载 effect */
  /** 在飞单层请求（目录路径 → 在飞 Promise）：折叠再展开（缓存未落定）等并发触发合并
   *  为一次请求——真实链路单层秒级时延，mock 秒回会掩盖此窗口（UI 实测 AC3 实证） */
  const inFlightLayersRef = useRef<Map<string, Promise<TreeNodeData[]>>>(new Map())
  const childrenByDirRef = useRef<Record<string, TreeNodeData[]>>({})
  const expandedIdsRef = useRef<Set<string>>(new Set())
  useEffect(() => {
    childrenByDirRef.current = childrenByDir
  }, [childrenByDir])

  /** 触发树数据刷新（暂停/恢复操作后调用） */
  const triggerRefresh = useCallback(() => {
    setInternalRefresh((prev) => prev + 1)
  }, [])

  /** 新建根任务模态框开关 */
  const [isCreateTaskOpen, setIsCreateTaskOpen] = useState(false)

  /** 右键上下文菜单状态 */
  const [contextMenu, setContextMenu] = useState<{
    x: number
    y: number
    context: ContextMenuContext
  } | null>(null)

  /** 从 rawProps 获取 containerTaskId（用于文件操作 API） */
  const containerTaskId = rawProps.containerTaskId as string
    ?? (rawProps.dataSource as string | undefined)?.replace('workspace://', '')?.split('/')[0]
    ?? ''

  /** 将 TreeNodeData[] 转换为 ContextMenuTreeNode[]（供上下文菜单移动对话框使用） */
  const toContextMenuTree = useCallback(
    (nodes: TreeNodeData[]): ContextMenuTreeNode[] =>
      nodes.map((n) => ({
        name: String(getNodeField(n, nodeTitleField) ?? ''),
        path: (n.path as string) ?? getStableNodeId(n),
        isDirectory: !!(getNodeField(n, nodeChildrenField) as TreeNodeData[] | undefined)?.length
          || isExpandableType(n),
        children: (getNodeField(n, nodeChildrenField) as TreeNodeData[] | undefined)
          ?.map((c) => ({
            name: String(getNodeField(c, nodeTitleField) ?? ''),
            path: (c.path as string) ?? getStableNodeId(c),
            isDirectory: !!(getNodeField(c, nodeChildrenField) as TreeNodeData[] | undefined)?.length
              || isExpandableType(c),
            children: undefined,
          })),
      })),
    [nodeTitleField, nodeChildrenField],
  )

  /** 实际使用的树数据：优先使用远程数据，否则使用直接传入的数据。
   *  workspace 懒加载模式再把已拉取子层并入（无拉取记录时保持原引用，
   *  不破坏下游 effect 的引用相等守卫）。 */
  let effectiveData = remoteTreeData.length > 0 ? remoteTreeData : allData
  if (isLazySource && effectiveData.length > 0) {
    effectiveData = mergeLazyChildren(effectiveData, nodeChildrenField, childrenByDir, layerErrors)
  }

  /** 拉取单个目录层（workspace 懒加载专用）：成功/失败/截断都落确定的 state */
  const fetchLayerInto = useCallback(
    (dirPath: string): Promise<TreeNodeData[]> => {
      // 在飞合并：折叠再展开（缓存未落定）等并发触发复用同一在飞 Promise，只发一次请求
      const existing = inFlightLayersRef.current.get(dirPath)
      if (existing) return existing
      const promise: Promise<TreeNodeData[]> = (async () => {
        try {
          const ref = parseDataSourceRef(rawProps.dataSource as string)
          const resolved = resolveDataSource(ref)
          const params: Record<string, unknown> = {
            ...(resolved.params as Record<string, string>),
            path: dirPath,
          }
          const response = await apiClient.get(resolved.endpoint, { params })
          const raw = response.data
          // 与根层同口径：业务级错误（无坐标/目录缺失）进层错误位，不伪装空目录
          const wsStatus = (raw as { workspace_status?: string })?.workspace_status
          if (wsStatus) {
            throw new Error((raw as { error?: string })?.error || '工作区不可用')
          }
          const entries = ((raw as { entries?: TreeNodeData[] })?.entries ?? []) as TreeNodeData[]
          setChildrenByDir((prev) => ({ ...prev, [dirPath]: entries }))
          const truncated = (raw as { truncated?: boolean })?.truncated
          setLayerErrors((prev) => {
            const next = { ...prev }
            delete next[dirPath]
            if (truncated) next[dirPath] = '该层条目过多，已截断显示'
            return next
          })
          // 返回本层条目：刷新流程的展开链补拉沿返回值逐层下探（state 异步更新，
          // ref 镜像在本轮 effect 前不保证可见，不能依赖 childrenByDirRef 判链）
          return entries
        } catch (e) {
          setChildrenByDir((prev) => ({ ...prev, [dirPath]: [] }))
          setLayerErrors((prev) => ({ ...prev, [dirPath]: extractRequestError(e) }))
          return []
        } finally {
            inFlightLayersRef.current.delete(dirPath)
          }
      })()
      inFlightLayersRef.current.set(dirPath, promise)
      return promise
    },
    [rawProps.dataSource],
  )

  /** 展开/收起时的懒加载触发：仅对未拉取过的可展开节点发一次单层请求 */
  const handleExpandLazy = useCallback(
    (node: TreeNodeData) => {
      if (!isLazySource) return
      const path = (node.path as string) ?? ''
      if (!path || childrenByDirRef.current[path] !== undefined) return
      void fetchLayerInto(path)
    },
    [isLazySource, fetchLayerInto],
  )

  /** 处理节点右键菜单 */
  const handleNodeContextMenu = useCallback(
    (e: React.MouseEvent, node: TreeNodeData) => {
      e.preventDefault()
      e.stopPropagation()
      const nodePath = (node.path as string) ?? getStableNodeId(node)
      const nodeTitle = String(getNodeField(node, nodeTitleField) ?? '')
      const children = getNodeField(node, nodeChildrenField) as TreeNodeData[] | undefined
      const isDir = !!children?.length || isExpandableType(node)
      const parentPath = nodePath.includes('/') ? nodePath.substring(0, nodePath.lastIndexOf('/')) : ''
      setContextMenu({
        x: e.clientX,
        y: e.clientY,
        context: {
          containerTaskId,
          targetPath: nodePath,
          targetName: nodeTitle,
          isDirectory: isDir,
          parentDir: isDir ? nodePath : parentPath,
          treeData: toContextMenuTree(effectiveData),
          onRefresh: triggerRefresh,
        },
      })
    },
    [containerTaskId, nodeTitleField, nodeChildrenField, effectiveData, toContextMenuTree, triggerRefresh],
  )

  /** 处理空白区域右键菜单 */
  const handleBlankContextMenu = useCallback(
    (e: React.MouseEvent) => {
      e.preventDefault()
      if (!containerTaskId) return
      setContextMenu({
        x: e.clientX,
        y: e.clientY,
        context: {
          containerTaskId,
          targetPath: null,
          targetName: null,
          isDirectory: false,
          parentDir: '',
          treeData: toContextMenuTree(effectiveData),
          onRefresh: triggerRefresh,
        },
      })
    },
    [containerTaskId, effectiveData, toContextMenuTree, triggerRefresh],
  )

  /** 从 API 加载任务树数据 */
  useEffect(() => {
    if (!rawProps.dataSource) {
      setRemoteTreeData([])
      setChildrenByDir({})
      setLayerErrors({})
      setRootTruncated(false)
      return
    }

    let cancelled = false

    const loadTreeData = async () => {
      if (!hasLoadedRef.current) {
        setIsLoadingRemote(true)
      }
      setRemoteError(null)
      try {
        const ref = parseDataSourceRef(rawProps.dataSource as string)
        const resolved = resolveDataSource(ref)
        const params: Record<string, string> = { ...resolved.params as Record<string, string> }
        if (sessionId) {
          params.session_id = sessionId
        }
        const response = await apiClient.get(resolved.endpoint, { params })
        if (cancelled) return
        const raw = response.data
        // 工作区数据源的业务级错误（无工作区坐标/目录缺失）——后端
        // 200 信封携带 workspace_status，如实进错误态而非伪装空树
        const wsStatus = (raw as { workspace_status?: string })?.workspace_status
        if (wsStatus) {
          setRemoteTreeData([])
          setRemoteError(
            (raw as { error?: string })?.error || '工作区不可用（无坐标或目录不存在）',
          )
          hasLoadedRef.current = true
          return
        }
        const tree = raw?.entries ?? raw?.children ?? raw?.items ?? []
        const flat = raw?.items ?? []
        const filteredData = (tree.length > 0 ? tree : flat) as TreeNodeData[]

        if (filteredData.length > 0) {
          setRemoteTreeData(filteredData)
        } else if (sessionId && !isLazySource) {
          // 懒加载源（workspace/fsbrowse）豁免宽域回退：单层协议下空根层 =
          // 工作区/根目录就是空，补发宽域请求只会白拉一次同层（与懒加载
          // 契约冲突）；宽域回退仅供数据驱动的任务树等聚合数据源使用
          console.warn('[FileTreeWidget] 会话域任务树为空，回退全局树（宽域请求）: session=%s', sessionId)
          const fallbackParams: Record<string, string> = { ...resolved.params as Record<string, string> }
          const fallbackResp = await apiClient.get(resolved.endpoint, { params: fallbackParams })
          if (cancelled) return
          const fallbackRaw = fallbackResp.data
          const fallbackTree = fallbackRaw?.entries ?? fallbackRaw?.children ?? fallbackRaw?.items ?? []
          const fallbackFlat = fallbackRaw?.items ?? []
          setRemoteTreeData(fallbackTree.length > 0 ? fallbackTree : fallbackFlat)
        } else {
          setRemoteTreeData([])
        }
          if (isLazySource) {
            setRootTruncated(!!raw?.truncated)
            // 子层缓存整体失效：根层已是新扫描，展开中的目录重拉（操作连贯性——
            // 右键建/删/改后刷新应看到新内容而非旧层缓存）。重拉自根层沿展开链
            // 逐层下探（每层恰好一次单层请求）：localStorage 恢复的展开集合含
            // 根层不可见的深层路径，逐层下探让恢复展开的深层各层各拉一次到位，
            // 不依赖用户重新逐层点击；已折叠层不在展开集合内，不重拉。
            setChildrenByDir({})
            setLayerErrors({})
            // 缓存失效同时作废在飞表：刷新前的在飞请求不再并入新缓存代
            inFlightLayersRef.current.clear()
            const restoreChain = async (nodes: TreeNodeData[]): Promise<void> => {
              for (const n of nodes) {
                if (!isExpandableType(n)) continue
                const p = (n.path as string) ?? ''
                if (!p || !expandedIdsRef.current.has(p)) continue
                const loaded = await fetchLayerInto(p)
                await restoreChain(loaded)
              }
            }
            void restoreChain(filteredData)
          }
        hasLoadedRef.current = true
      } catch (e) {
        if (!cancelled) {
          // 失败不得伪装成空树：置错误态供渲染"加载失败 + 重试"（对齐 FormWidget 先例）
          setRemoteTreeData([])
          setRemoteError(extractRequestError(e))
        }
      } finally {
        if (!cancelled) {
          setIsLoadingRemote(false)
        }
      }
    }

    const debounceMs = hasLoadedRef.current ? 500 : 0
    const timer = setTimeout(() => {
      if (!cancelled) loadTreeData()
    }, debounceMs)

    return () => {
      cancelled = true
      clearTimeout(timer)
    }
  }, [sessionId, rawProps.dataSource, refreshKey, internalRefresh, isLazySource, fetchLayerInto])

  /** sessionId 变更时重置首次加载标记 */
  useEffect(() => {
    hasLoadedRef.current = false
  }, [sessionId])

  /** 选中节点 ID */
  const [selectedId, setSelectedId] = useState<string | null>(null)
  /** 搜索关键词 */
  const [searchKeyword, setSearchKeyword] = useState('')
  /** 展开的节点 ID 集合（优先从 localStorage 恢复） */
  const [expandedIds, setExpandedIds] = useState<Set<string>>(() => restoredExpandedIds ?? new Set<string>())
  /** expandedIds 的 ref 镜像（刷新流程展开链补拉读取，见 childrenByDirRef 注释） */
  useEffect(() => {
    expandedIdsRef.current = expandedIds
  }, [expandedIds])
  /** 状态筛选值（默认取域词表默认值，空字符串表示显示全部） */
  const [statusFilter, setStatusFilter] = useState(defaultStatusFilterValue)
  /** 正在切换启用/禁用状态的节点 ID 集合 */
  const [togglingIds, setTogglingIds] = useState<Set<string>>(new Set())
  /** 数据变更追踪 */
  const prevDataRef = useRef<TreeNodeData[]>([])
  const hasInitializedRef = useRef(false)

  /** treeKey 变更时重新从 localStorage 恢复展开状态（sessionId 在组件挂载后才从 sessionStore 异步加载完成） */
  const prevTreeKeyRef = useRef(treeKey)
  const skipNextSaveRef = useRef(false)
  useEffect(() => {
    if (prevTreeKeyRef.current === treeKey) return
    prevTreeKeyRef.current = treeKey
    skipNextSaveRef.current = true
    const restored = loadExpandedIds(treeKey)
    setExpandedIds(restored ?? new Set<string>())
    hasInitializedRef.current = false
    prevDataRef.current = []
    seenNodeIdsRef.current = new Set()
    // 树上下文已切换：懒加载子层缓存与截断标记随之失效
    setChildrenByDir({})
    setLayerErrors({})
    setRootTruncated(false)
  }, [treeKey])

  /** 已出现过的节点 ID 集合（用于区分新老节点） */
  const seenNodeIdsRef = useRef<Set<string>>(new Set())

  /** 收集树中所有节点 ID */
  const collectAllNodeIds = useCallback((nodes: TreeNodeData[]): Set<string> => {
    const ids = new Set<string>()
    const walk = (list: TreeNodeData[]) => {
      for (const node of list) {
        ids.add(getStableNodeId(node))
        const children = getNodeField(node, nodeChildrenField) as TreeNodeData[] | undefined
        if (children) walk(children)
      }
    }
    walk(nodes)
    return ids
  }, [nodeChildrenField])

  /** 当 effectiveData 变化时计算展开节点 策略： */
  useEffect(() => {
    if (effectiveData.length === 0) return
    if (effectiveData === prevDataRef.current) return
    prevDataRef.current = effectiveData

    if (!hasInitializedRef.current) {
      hasInitializedRef.current = true
      const currentIds = collectAllNodeIds(effectiveData)
      seenNodeIdsRef.current = currentIds
      if (restoredExpandedIds) {
        return
      }
      setExpandedIds(collectExpandedIds(effectiveData, nodeChildrenField, expandLevel))
      return
    }

    const currentIds = collectAllNodeIds(effectiveData)
    const prevIds = seenNodeIdsRef.current
    seenNodeIdsRef.current = currentIds

    const trulyNewIds = new Set<string>()
    for (const id of currentIds) {
      if (!prevIds.has(id)) {
        trulyNewIds.add(id)
      }
    }

    if (trulyNewIds.size === 0) return

    const defaultExpanded = collectExpandedIds(effectiveData, nodeChildrenField, expandLevel)
    setExpandedIds((prev) => {
      const merged = new Set(prev)
      let changed = false
      for (const id of defaultExpanded) {
        if (trulyNewIds.has(id) && !merged.has(id)) {
          merged.add(id)
          changed = true
        }
      }
      return changed ? merged : prev
    })
  }, [effectiveData, nodeChildrenField, expandLevel, restoredExpandedIds, collectAllNodeIds])

  /** 展开状态变化时自动持久化到 localStorage 当 treeKey 刚变更时跳过首次保存，避免用临时展开状态 */
  useEffect(() => {
    if (skipNextSaveRef.current) {
      skipNextSaveRef.current = false
      return
    }
    if (expandedIds.size > 0 || hasInitializedRef.current) {
      saveExpandedIds(treeKey, expandedIds)
    }
  }, [expandedIds, treeKey])

  /** 排序模式 */
  const [sortMode, setSortMode] = useState<SortMode>('none')


  /** 过滤 + 排序后的数据 */
  const filteredData = useMemo(() => {
    // 1. 按状态筛选（保持树结构；比较口径来自域词表，未注册绑定时恒等比较）
    const vocabulary: StatusFilterVocabulary = {
      normalize: domainBinding?.statuses.normalize ?? ((s: string) => s),
      active: domainBinding?.statuses.active ?? EMPTY_ACTIVE_SET,
    }
    const statusFiltered = showStatusFilter && statusFilter
      ? filterNodesByStatus(effectiveData, statusFilter, nodeStatusField, nodeChildrenField, vocabulary)
      : effectiveData
    // 2. 按搜索关键词过滤
    const keywordFiltered = filterNodes(statusFiltered, searchKeyword, nodeTitleField, nodeChildrenField)
    // 3. 排序
    return sortNodes(keywordFiltered, sortMode, nodeTitleField, nodeChildrenField)
  }, [effectiveData, searchKeyword, sortMode, nodeTitleField, nodeChildrenField, showStatusFilter, statusFilter, nodeStatusField, domainBinding])

  /** 切换排序模式 */
  const handleSortToggle = useCallback(() => {
    setSortMode((prev) => {
      const idx = SORT_CYCLE.indexOf(prev)
      return SORT_CYCLE[(idx + 1) % SORT_CYCLE.length]
    })
  }, [])

  /** 切换节点展开/折叠状态 */
  const handleToggle = useCallback((nodeId: string) => {
    setExpandedIds((prev) => {
      const next = new Set(prev)
      if (next.has(nodeId)) {
        next.delete(nodeId)
      } else {
        next.add(nodeId)
      }
      return next
    })
  }, [])

  /** 处理节点选中 */
  const handleSelect = useCallback((nodeId: string) => {
    setSelectedId(nodeId)
  }, [])

  /** 处理搜索关键词变化 */
  const handleSearchChange = useCallback((e: React.ChangeEvent<HTMLInputElement>) => {
    setSearchKeyword(e.target.value)
  }, [])

  /** 级联切换节点启用/禁用状态（域绑定动作 + 刷新数据） 开关状态完全由后端任务状态驱动： */
  const handleToggleEnabled = useCallback(
    async (nodeId: string, enabled: boolean) => {
      // 无域绑定（如 workspace:// 文件树）开关本就隐藏，防御性直接返回
      const binding = getFileTreeDomainBinding()
      if (!binding) return
      setTogglingIds((prev) => {
        const next = new Set(prev)
        next.add(nodeId)
        const children = findChildrenById(effectiveData, nodeId, nodeChildrenField)
        if (children && children.length > 0) {
          const descendantIds = collectDescendantIds(children, nodeChildrenField)
          for (const id of descendantIds) {
            next.add(id)
          }
        }
        return next
      })

      try {
        await binding.toggleEnabled(nodeId, enabled)
        const children = findChildrenById(effectiveData, nodeId, nodeChildrenField)
        if (children && children.length > 0) {
          const descendantIds = collectDescendantIds(children, nodeChildrenField)
          await Promise.allSettled(descendantIds.map((id) => binding.toggleEnabled(id, enabled)))
        }
        triggerRefresh()
      } catch (err) {
        console.error('[FileTreeWidget] toggle enabled failed:', err)
        triggerRefresh()
      } finally {
        setTogglingIds((prev) => {
          const next = new Set(prev)
          next.delete(nodeId)
          const children = findChildrenById(effectiveData, nodeId, nodeChildrenField)
          if (children && children.length > 0) {
            const descendantIds = collectDescendantIds(children, nodeChildrenField)
            for (const id of descendantIds) {
              next.delete(id)
            }
          }
          return next
        })
      }
    },
    [effectiveData, nodeChildrenField, triggerRefresh],
  )

  /** 远程加载失败态：**一行低调提示 + 行内重试**。
   *
   * 错误不是主体内容：整块居中大图标 + 红字会把产物区变成报错页，压过真正要看的
   * 东西。故降级为单行——弱化色小字 + 虚线框，失败原因单行截断（完整原因挂 title），
   * 重试入口同行右端。失败仍不得伪装成"无数据"空树：文案与重试入口都在。
   */
  if (rawProps.dataSource && remoteError && effectiveData.length === 0 && !isLoadingRemote) {
    const domain = loadErrorDomain(ds)
    return (
      <div
        data-testid="file-tree-error"
        className="border-border/70 text-muted-foreground flex w-full items-center gap-2 rounded border border-dashed px-2 py-1"
      >
        <FolderTree className="text-muted-foreground/60 h-icon-sm w-icon-sm flex-shrink-0" />
        <span className="flex-shrink-0 text-[11px]">{domain}加载失败</span>
        <span
          className="text-muted-foreground/60 min-w-0 flex-1 truncate text-[11px]"
          title={remoteError}
        >
          {remoteError}
        </span>
        <button
          type="button"
          onClick={triggerRefresh}
          aria-label={`重试加载${domain}`}
          className="text-muted-foreground hover:text-foreground hover:bg-[var(--hover-overlay)] flex-shrink-0 rounded px-1 text-[11px] transition-colors"
        >
          重试
        </button>
      </div>
    )
  }

  /** 首次加载进行中的加载态：请求未落定时不得落入"未找到匹配的节点"分支——
   *  该文案只对"有数据但被搜索/筛选滤空"成立，加载中伪装成无匹配会让用户
   *  误判工作空间为空（会话回退/请求竞态/刷新重取都会拉长加载窗口） */
  if (effectiveData.length === 0 && isLoadingRemote) {
    // compact：辅助位里加载态只占一行，不用居中大转圈撑满版面
    if (compactStates) {
      return (
        <div
          data-testid="file-tree-loading"
          className="border-border/70 text-muted-foreground flex w-full items-center gap-2 rounded border border-dashed px-2 py-1"
        >
          <Loader2 className="text-muted-foreground/60 h-icon-sm w-icon-sm flex-shrink-0 animate-spin" />
          <span className="text-[11px]">加载中…</span>
        </div>
      )
    }
    return (
      <div data-testid="file-tree-loading" className="w-full rounded-lg border">
        <div className="flex flex-col items-center justify-center p-8">
          <Loader2 className="text-muted-foreground mb-3 h-12 w-12 animate-spin" />
          <p className="text-muted-foreground text-sm">加载中...</p>
        </div>
      </div>
    )
  }

  /** 空状态渲染 */
  if (effectiveData.length === 0 && !isLoadingRemote) {
    // compact：无内容就一行「无文件」，不占版面
    if (compactStates) {
      return (
        <div
          data-testid="file-tree-empty"
          className="border-border/70 text-muted-foreground flex w-full items-center gap-2 rounded border border-dashed px-2 py-1"
        >
          <FolderTree className="text-muted-foreground/60 h-icon-sm w-icon-sm flex-shrink-0" />
          <span className="text-[11px]">无文件</span>
        </div>
      )
    }
    return (
      <div className="w-full rounded-lg border">
        <div className="flex flex-col items-center justify-center p-8">
          <FolderTree className="text-muted-foreground mb-3 h-12 w-12" />
          <p className="text-muted-foreground text-sm">暂无树形数据</p>
          <p className="text-muted-foreground/60 mt-1 text-xs">等待数据加载或配置数据源</p>
        </div>
      </div>
    )
  }

  return (
    <div className="w-full rounded-lg border">
      {/* 搜索框 + 排序 */}

      {/* 状态筛选器 */}
      {showStatusFilter && (
        <div className="border-b px-3 py-2">
          <div className="flex flex-wrap items-center justify-between gap-1">
            <div className="flex flex-wrap items-center gap-1">
              {statusFilterOptions.map((opt) => (
                <button
                  key={opt.value}
                  onClick={() => setStatusFilter(opt.value)}
                  className={`rounded-md px-2 py-0.5 text-[11px] transition-colors ${
                    statusFilter === opt.value
                      ? 'bg-primary/15 text-primary font-medium'
                      : 'text-muted-foreground hover:bg-muted/50 hover:text-foreground'
                  }`}
                >
                  {opt.label}
                </button>
              ))}
            </div>
            <Button
              variant="ghost"
              size="xs"
              onClick={() => setIsCreateTaskOpen(true)}
              title="新建根任务"
            >
              <Plus className="h-3.5 w-3.5" />
              新建任务
            </Button>
          </div>
        </div>
      )}

      {showSearch && (
        <div className="border-b px-3 py-2">
          <div className="flex items-center gap-2">
            <div className="relative flex-1">
              <Search className="text-muted-foreground absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2" />
              <input
                type="text"
                value={searchKeyword}
                onChange={handleSearchChange}
                placeholder="搜索节点..."
                className="bg-muted/50 focus:bg-background w-full rounded-md border py-1.5 pl-7 pr-3 text-xs outline-none transition-colors focus:border-status-info/50"
              />
            </div>
            <button
              onClick={handleSortToggle}
              title={SORT_LABELS[sortMode]}
              className={`flex h-7 w-7 shrink-0 items-center justify-center rounded-md transition-colors ${
                sortMode !== 'none' ? 'bg-accent text-accent-foreground' : 'hover:bg-muted/50 text-muted-foreground'
              }`}
            >
              <ArrowUpDown className="h-3.5 w-3.5" />
            </button>
          </div>
          {sortMode !== 'none' && (
            <div className="text-muted-foreground mt-1 text-[10px]">
              {SORT_LABELS[sortMode]}
            </div>
          )}
        </div>
      )}

      {/* 树节点列表 */}
      <div className="py-1" onContextMenu={handleBlankContextMenu}>
        {filteredData.length === 0 ? (
          <div className="px-4 py-6 text-center">
            <p className="text-muted-foreground text-xs">未找到匹配的节点</p>
          </div>
        ) : (
          filteredData.map((node) => (
            <TreeNode
              key={getStableNodeId(node)}
              node={node}
              depth={0}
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
              onToggle={handleToggle}
              onSelect={handleSelect}
              onNodeClick={onNodeClick}
              onFileClick={onFileClick}
              onDirectoryClick={onDirectoryClick}
              onRefresh={triggerRefresh}
              togglingIds={togglingIds}
              isNodeEnabled={domainBinding?.isEnabled}
              isContainerNode={domainBinding?.isContainerNode}
              normalizeStatus={domainBinding?.statuses.normalize}
              onToggleEnabled={handleToggleEnabled}
              onContextMenu={handleNodeContextMenu}
              onExpandLazy={handleExpandLazy}
            />
          ))
        )}
      </div>

      {/* workspace 懒加载根层截断提示（后端单层条目数封顶标记） */}
      {isLazySource && rootTruncated && (
        <div className="text-muted-foreground/60 border-t px-4 py-2 text-center text-[10px]">
          目录过大，仅显示部分条目
        </div>
      )}

      {/* 上下文菜单 */}
      {contextMenu && (
        <FileTreeContextMenu
          x={contextMenu.x}
          y={contextMenu.y}
          context={contextMenu.context}
          onClose={() => setContextMenu(null)}
        />
      )}

      {/* 新建根任务模态框 */}
      <CreateTaskFormModal
        isOpen={isCreateTaskOpen}
        onClose={() => setIsCreateTaskOpen(false)}
        sessionId={sessionId ?? ''}
        onCreated={triggerRefresh}
      />
    </div>
  )
}

