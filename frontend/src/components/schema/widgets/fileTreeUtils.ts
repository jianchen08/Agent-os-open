/**
 * FileTreeWidget 纯函数工具层（自 FileTreeWidget.tsx 按职责拆出，函数体逐字保留）：
 * 树数据提取、节点字段/稳定 ID、状态/关键词过滤、排序、懒加载合并、
 * 展开状态 localStorage 持久化。无 React 依赖。
 */
import type { TreeNodeData, TreeWidgetConfig } from './fileTreeActions'

/** 树展开状态的 localStorage 持久化工具 */
const TREE_EXPANDED_PREFIX = 'tree_expanded_'

/** 获取树展开状态的 localStorage key */
function getExpandedStorageKey(treeKey: string): string {
  return `${TREE_EXPANDED_PREFIX}${treeKey}`
}

/** 保存展开节点 ID 集合到 localStorage */
export function saveExpandedIds(treeKey: string, ids: Set<string>): void {
  try {
    localStorage.setItem(getExpandedStorageKey(treeKey), JSON.stringify([...ids]))
  } catch { /* ignore */ }
}

/** 从 localStorage 读取展开节点 ID 集合 */
export function loadExpandedIds(treeKey: string): Set<string> | null {
  try {
    const raw = localStorage.getItem(getExpandedStorageKey(treeKey))
    if (!raw) return null
    const arr = JSON.parse(raw)
    if (Array.isArray(arr)) return new Set(arr)
  } catch { /* ignore */ }
  return null
}

/** 状态筛选比较口径（归一化 + 活跃集合）——由注册的域绑定提供；未注册时
 *  归一化为恒等、活跃集合为空（筛选退化为字面值比较） */
export interface StatusFilterVocabulary {
  normalize: (status: string) => string
  active: ReadonlySet<string>
}

/** 空活跃集合（无域绑定时的筛选项径） */
export const EMPTY_ACTIVE_SET: ReadonlySet<string> = new Set()

/** 递归按状态过滤树节点 过滤策略：保留自身或任意后代匹配状态的节点，保持树状结构不变。 */
export function filterNodesByStatus(
  nodes: TreeNodeData[],
  statusValue: string,
  statusField: string,
  childrenField: string,
  vocabulary: StatusFilterVocabulary,
): TreeNodeData[] {
  if (!statusValue) return nodes

  const result: TreeNodeData[] = []

  for (const node of nodes) {
    const nodeStatus = String(getNodeField(node, statusField) ?? '')
    const children = getNodeField(node, childrenField) as TreeNodeData[] | undefined
    const filteredChildren = children
      ? filterNodesByStatus(children, statusValue, statusField, childrenField, vocabulary)
      : []

    const statusMatch =
      statusValue === '__active__'
        ? vocabulary.active.has(vocabulary.normalize(nodeStatus))
        : vocabulary.normalize(nodeStatus) === vocabulary.normalize(statusValue)

    // 自身匹配 或 有匹配的后代 → 保留此节点（保持树结构）
    if (statusMatch || filteredChildren.length > 0) {
      result.push({
        ...node,
        [childrenField]: filteredChildren.length > 0 ? filteredChildren : children,
      })
    }
  }

  return result
}

/** 从 props 中提取树形组件配置 */
export function extractTreeConfig(rawProps: Record<string, unknown>): TreeWidgetConfig {
  const nestedProps = rawProps.props
  if (typeof nestedProps === 'object' && nestedProps !== null) {
    return nestedProps as TreeWidgetConfig
  }
  return rawProps as unknown as TreeWidgetConfig
}

/** 从 props 中提取树节点数据 优先使用 props.data，其次使用 props.items */
export function extractTreeData(rawProps: Record<string, unknown>): TreeNodeData[] {
  const config = extractTreeConfig(rawProps)
  if (Array.isArray(config.data)) return config.data
  if (Array.isArray(rawProps.data)) return rawProps.data as TreeNodeData[]
  if (Array.isArray(rawProps.items)) return rawProps.items as TreeNodeData[]
  return []
}

/** 获取节点指定字段的值 */
export function getNodeField(node: TreeNodeData, field: string): unknown {
  return node[field]
}

/** 获取节点稳定唯一标识 优先使用 node.id，其次使用 node.path（文件树场景）， */
export function getStableNodeId(node: TreeNodeData): string {
  if (node.id) return node.id
  const path = node.path as string | undefined
  if (path) return path
  const title = (node.title ?? node.name) as string | undefined
  if (title) return String(title)
  return String(Math.random())
}

/** 递归收集所有节点 ID（用于初始展开） */
export function collectExpandedIds(
  nodes: TreeNodeData[],
  childrenField: string,
  maxLevel: number,
  currentLevel: number = 0,
): Set<string> {
  const ids = new Set<string>()

  for (const node of nodes) {
    const children = getNodeField(node, childrenField) as TreeNodeData[] | undefined
    if (!children || children.length === 0) continue

    const nodeId = getStableNodeId(node)
    if (maxLevel === -1 || currentLevel < maxLevel) {
      ids.add(nodeId)
      const childIds = collectExpandedIds(children, childrenField, maxLevel, currentLevel + 1)
      for (const id of childIds) {
        ids.add(id)
      }
    }
  }

  return ids
}

/** 递归收集节点及其所有后代节点的 ID 用于级联开关：当切换一个节点时，其所有子节点也需要同步切换 */
export function collectDescendantIds(
  nodes: TreeNodeData[],
  childrenField: string,
): string[] {
  const ids: string[] = []
  for (const node of nodes) {
    const childId = getStableNodeId(node)
    ids.push(childId)
    const children = getNodeField(node, childrenField) as TreeNodeData[] | undefined
    if (children && children.length > 0) {
      ids.push(...collectDescendantIds(children, childrenField))
    }
  }
  return ids
}

/** 在树中查找目标节点的直接子节点列表 */
export function findChildrenById(
  nodes: TreeNodeData[],
  targetId: string,
  childrenField: string,
): TreeNodeData[] | null {
  for (const node of nodes) {
    const nodeId = getStableNodeId(node)
    if (nodeId === targetId) {
      return (getNodeField(node, childrenField) as TreeNodeData[] | undefined) ?? null
    }
    const children = getNodeField(node, childrenField) as TreeNodeData[] | undefined
    if (children) {
      const result = findChildrenById(children, targetId, childrenField)
      if (result !== null) return result
    }
  }
  return null
}

/** 递归过滤匹配搜索关键词的节点 */
export function filterNodes(
  nodes: TreeNodeData[],
  keyword: string,
  titleField: string,
  childrenField: string,
): TreeNodeData[] {
  if (!keyword.trim()) return nodes

  const lowerKeyword = keyword.toLowerCase()
  const result: TreeNodeData[] = []

  for (const node of nodes) {
    const title = String(getNodeField(node, titleField) ?? '').toLowerCase()
    const children = getNodeField(node, childrenField) as TreeNodeData[] | undefined
    const filteredChildren = children ? filterNodes(children, keyword, titleField, childrenField) : []

    if (title.includes(lowerKeyword) || filteredChildren.length > 0) {
      result.push({
        ...node,
        [childrenField]: filteredChildren.length > 0 ? filteredChildren : children,
      })
    }
  }

  return result
}

/** 节点是否为可展开形态：目录或链接（junction/symlink，展开列目标第一层） */
export function isExpandableType(node: TreeNodeData): boolean {
  const type = node.type as string | undefined
  return type === 'directory' || type === 'link'
}

/** workspace 懒加载合并：把已拉取子层与层错误并入节点树。
 *  未拉取的目录/链接节点保持无 children——展开形态由 type 判定，
 *  拉取过（含空层）的节点打 lazyLoaded 防止重复请求。 */
export function mergeLazyChildren(
  nodes: TreeNodeData[],
  childrenField: string,
  childrenByDir: Record<string, TreeNodeData[]>,
  layerErrors: Record<string, string>,
): TreeNodeData[] {
  return nodes.map((node) => {
    if (!isExpandableType(node)) return node
    const path = (node.path as string) ?? ''
    const merged: TreeNodeData = { ...node }
    const loaded = childrenByDir[path]
    if (loaded !== undefined) {
      merged[childrenField] = mergeLazyChildren(loaded, childrenField, childrenByDir, layerErrors)
      merged.lazyLoaded = true
    }
    const err = layerErrors[path]
    if (err) merged.error = err
    return merged
  })
}

/** 排序模式 */
export type SortMode = 'none' | 'name-asc' | 'name-desc' | 'type'

/** 递归排序树节点 */
export function sortNodes(
  nodes: TreeNodeData[],
  mode: SortMode,
  titleField: string,
  childrenField: string,
): TreeNodeData[] {
  const sorted = [...nodes].sort((a, b) => {
    const titleA = String(getNodeField(a, titleField) ?? '').toLowerCase()
    const titleB = String(getNodeField(b, titleField) ?? '').toLowerCase()
    const childrenA = getNodeField(a, childrenField) as TreeNodeData[] | undefined
    const childrenB = getNodeField(b, childrenField) as TreeNodeData[] | undefined
    // 目录判定带 type：懒加载下未展开的目录没有 children 数组，不能据此当文件
    const isDirA = Array.isArray(childrenA) || isExpandableType(a)
    const isDirB = Array.isArray(childrenB) || isExpandableType(b)

    if (isDirA !== isDirB) return isDirA ? -1 : 1

    const cmp = titleA.localeCompare(titleB)
    if (mode === 'name-desc') return -cmp
    return cmp
  })

  return sorted.map((node) => {
    const children = getNodeField(node, childrenField) as TreeNodeData[] | undefined
    if (!Array.isArray(children) || children.length === 0) return node
    return { ...node, [childrenField]: sortNodes(children, mode, titleField, childrenField) }
  })
}
