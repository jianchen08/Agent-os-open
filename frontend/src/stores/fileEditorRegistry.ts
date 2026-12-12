/**
 * 文件编辑器 Tab 数据注册表
 *
 * 跨组件数据传递层：FiveSpaceLayout / useInteractionHandler 等写入 → CodeEditor/FilePreview 读取。
 * module-level Map 存储 + localStorage 持久化，保证刷新页面后已打开的文件 Tab 仍能
 * 从注册表中恢复内容。落盘走窗口内合并的尾随写（窗口内多次更新只写一次），页面
 * 隐藏/关闭前未落盘的更新立即写出。
 *
 * @module stores/fileEditorRegistry
 */

import { createPersistThrottle } from '@/utils/persistThrottle'
import { userScopedKey } from '@/utils/userScopedStorage'

/** 编辑器 Tab 数据 */
export interface FileEditorData {
  /** 文件路径（如 src/main.py） */
  filePath: string
  /** 文件名（如 main.py） */
  fileName: string
  /** 文件内容 */
  content: string
  /** 文件大小（字节） */
  size?: number
  /**
   * 已加载字节位（按需加载，用户裁定 2026-10-24）：undefined=全量已加载；
   * 定义且 < size=部分加载（部分加载禁编辑——防截断内容写回丢数据），
   * 「加载更多/加载全部」分页推进，读完置回 undefined
   */
  loadedBytes?: number
  /** 容器任务 ID（用于 API 调用） */
  containerTaskId: string
  /** 是否正在加载（运行时状态，不持久化） */
  loading?: boolean
  /** 附件内容 URL（内存 blob URL——附件经 openFileWithLoader 鉴权取流生成；或「无加载器」卡的鉴权内容端点路径）；优先于 containerTaskId 拼接的 workspaces URL */
  url?: string
  /** 内存 blob URL（运行时状态，不持久化；页签关闭时统一 revokeObjectURL 防泄漏） */
  blobUrl?: string
  /** 查看器覆盖（'none' = 未命中加载器，渲染「无对应的加载器」卡） */
  viewerOverride?: 'none'
}

/** 文件变更监听器回调类型 */
export type FileChangeListener = (newContent: string, newSize?: number) => void

/** localStorage 持久化 key */
const STORAGE_KEY = 'file-editor-registry'

/** 单文件最大持久化体积（256 KB），超出则跳过落盘 */
const MAX_PERSIST_SIZE = 256 * 1024

/**
 * 从 localStorage 还原 editorDataMap
 *
 * 防御性解析：JSON 损坏、字段缺失、quota 异常都静默回退到空 Map。
 */
function _loadFromStorage(): Map<string, FileEditorData> {
  if (typeof localStorage === 'undefined') return new Map()
  try {
    const raw = localStorage.getItem(userScopedKey(STORAGE_KEY))
    if (!raw) return new Map()
    const parsed = JSON.parse(raw) as Record<string, FileEditorData>
    const map = new Map<string, FileEditorData>()
    for (const [tabId, data] of Object.entries(parsed)) {
      if (data && typeof data.filePath === 'string') {
        map.set(tabId, data)
      }
    }
    return map
  } catch {
    return new Map()
  }
}

/**
 * 把 editorDataMap 序列化写入 localStorage 的 storageKey
 *
 * - 剥离 loading 等运行时字段
 * - 超过 MAX_PERSIST_SIZE 的文件跳过持久化（避免单个大文件撑爆 localStorage）
 * - quota 异常静默忽略
 */
function _saveToStorage(storageKey: string): void {
  if (typeof localStorage === 'undefined') return
  try {
    const obj: Record<string, Omit<FileEditorData, 'loading' | 'blobUrl'>> = {}
    for (const [tabId, data] of editorDataMap) {
      if ((data.content?.length ?? 0) > MAX_PERSIST_SIZE) continue
      const { loading: _l, blobUrl: _b, ...rest } = data
      obj[tabId] = rest
    }
    localStorage.setItem(storageKey, JSON.stringify(obj))
  } catch {
    // 配额溢出或权限受限，静默丢弃
  }
}

/** 落盘合并器：窗口内的多次更新合并为一次尾随写。槽值是更新发生时的账户
 * 命名空间键——到点写回该键，身份翻转后挂起写不落入别的命名空间。 */
const registryPersist = createPersistThrottle<string>((_name, storageKey) =>
  _saveToStorage(storageKey),
)

function schedulePersist(): void {
  registryPersist.schedule(STORAGE_KEY, userScopedKey(STORAGE_KEY))
}

/** 内部存储：tabId → FileEditorData（启动时从 localStorage 还原） */
const editorDataMap: Map<string, FileEditorData> = _loadFromStorage()

/** 文件变更监听器存储：tabId → Set<listener>（运行时状态，不持久化） */
const fileChangeListeners = new Map<string, Set<FileChangeListener>>()

// 页面隐藏/关闭前把未落盘的更新立即写出（避免丢最后一次编辑）
if (typeof document !== 'undefined') {
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') registryPersist.flush()
  })
}
if (typeof window !== 'undefined') {
  window.addEventListener('pagehide', () => registryPersist.flush())
}

/**
 * 注册文件编辑器数据
 *
 * @param tabId - 工作区 Tab ID
 * @param data - 完整的文件编辑器数据
 */
export function registerFileEditor(tabId: string, data: FileEditorData): void {
  editorDataMap.set(tabId, data)
  schedulePersist()
}

/**
 * 获取文件编辑器数据
 *
 * @param tabId - 工作区 Tab ID
 * @returns 文件编辑器数据，不存在则返回 undefined
 */
export function getFileEditorData(tabId: string): FileEditorData | undefined {
  return editorDataMap.get(tabId)
}

/**
 * 更新文件编辑器数据（部分更新）
 *
 * @param tabId - 工作区 Tab ID
 * @param partial - 需要更新的字段
 */
export function updateFileEditorData(
  tabId: string,
  partial: Partial<FileEditorData>,
): void {
  const existing = editorDataMap.get(tabId)
  if (existing) {
    editorDataMap.set(tabId, { ...existing, ...partial })
    schedulePersist()
  }
}

/**
 * 移除文件编辑器数据
 *
 * 在关闭 Tab 时调用，防止内存泄漏；blob URL 在此统一 revoke
 * （撤销责任单点，查看器组件不管资源生命周期）。
 *
 * @param tabId - 工作区 Tab ID
 */
export function removeFileEditorData(tabId: string): void {
  const data = editorDataMap.get(tabId)
  if (data?.blobUrl && typeof URL !== 'undefined' && URL.revokeObjectURL) {
    try {
      URL.revokeObjectURL(data.blobUrl)
    } catch {
      // 已撤销/无效 URL 静默忽略
    }
  }
  editorDataMap.delete(tabId)
  fileChangeListeners.delete(tabId)
  schedulePersist()
}

/**
 * 订阅文件内容变更事件
 *
 * 当文件被外部修改并重新加载时，触发监听器回调。
 *
 * @param tabId - 工作区 Tab ID
 * @param listener - 变更回调函数
 */
export function subscribeFileChange(tabId: string, listener: FileChangeListener): void {
  let listeners = fileChangeListeners.get(tabId)
  if (!listeners) {
    listeners = new Set()
    fileChangeListeners.set(tabId, listeners)
  }
  listeners.add(listener)
}

/**
 * 取消订阅文件内容变更事件
 *
 * @param tabId - 工作区 Tab ID
 * @param listener - 变更回调函数
 */
export function unsubscribeFileChange(tabId: string, listener: FileChangeListener): void {
  fileChangeListeners.get(tabId)?.delete(listener)
}

/**
 * 触发文件内容变更事件
 *
 * 当检测到文件被外部修改时调用，通知所有订阅者。
 *
 * @param tabId - 工作区 Tab ID
 * @param newContent - 新的文件内容
 * @param newSize - 新的文件大小（可选）
 */
export function emitFileChange(tabId: string, newContent: string, newSize?: number): void {
  const listeners = fileChangeListeners.get(tabId)
  if (listeners) {
    for (const listener of listeners) {
      try {
        listener(newContent, newSize)
      } catch {
        // 监听器异常不影响其他监听器
      }
    }
  }
}
