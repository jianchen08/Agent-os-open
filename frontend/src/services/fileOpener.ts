/** 文件打开服务 提供统一的文件打开入口，根据文件后缀从后端配置解析编辑器类型， */

import { toast } from '@/components/ui/sonner'
import { WORKSPACE_SERVICE_ENDPOINTS } from '@/services/api/endpoints.generated'
import {
  dispatchFileOpenEvent,
  isPluginViewer,
  resolveFileViewer,
  type ResolvedFileViewer,
} from '@/services/fileViewerRegistry'
import {
  emitFileChange,
  getFileEditorData,
  registerFileEditor,
  updateFileEditorData,
} from '@/stores/fileEditorRegistry'
import { useLayoutModeStore } from '@/stores/layoutModeStore'
import { useWidgetEventStore } from '@/stores/widgetEventStore'
import { apiClient } from './api/client'
import { revealWorkspacePanel } from './workspacePanelOpener'

/** 编辑器类型 */
export type EditorType = 'ide' | 'builtin' | 'external'

/**
 * 打开文件的初始加载窗口（字节，用户裁定 2026-10-24 按需加载）：
 * 大文件首屏只取头部，剩余经「加载更多/加载全部」分页拉取（file-content
 * offset/limit 字节窗口），不做整文件载入。
 */
export const FILE_OPEN_CHUNK_BYTES = 64 * 1024

/**
 * 插件查看器字节下行上限（20MB）：超过不注入沙箱页（postMessage 克隆大
 * ArrayBuffer 无收益），载荷带显式 error，页面侧降级为下载引导。
 */
export const PLUGIN_VIEWER_MAX_BYTES = 20 * 1024 * 1024

/**
 * 可编辑文件体积上限（1MB，与 CodeEditor 大文件只读阈值同源单值）：
 * 超过则只读预览禁编辑；装配层外部修改轮询也以它为跳过线（只读无编辑
 * 冲突面）。单源在此防 CodeEditor（懒加载 chunk）被装配层静态引用拖回主包。
 */
export const EDITABLE_FILE_MAX_BYTES = 1_000_000

/** file-content GET 响应体（打开面，含分页字段） */
interface FileContentResp {
  success: boolean
  content?: string
  message?: string
  size?: number
  /** 窗口末字节位（分页时由后端返回；缺省按全量处理） */
  loaded?: number
  /** 是否仍有未加载内容（分页时由后端返回） */
  has_more?: boolean
}

/**
 * 拉取文件内容窗口（任务工作空间优先，未命中回退 _local 项目根）。
 * 后端 success=false / HTTP 异常都抛 Error（message 如实透传给上层通知）。
 */
async function fetchFileWindow(
  filePath: string,
  containerTaskId: string | undefined,
  offset: number,
  limit: number | null,
): Promise<{ resp: FileContentResp; fellBack: boolean }> {
  const resolvedContainerId = containerTaskId || '_local'
  const request = (cid: string) =>
    apiClient
      .get(
        WORKSPACE_SERVICE_ENDPOINTS.workspaces_file_content_get.replace('{container_task_id}', cid),
        {
          params: limit !== null ? { path: filePath, offset, limit } : { path: filePath, offset },
        },
      )
      .then((resp) => resp.data as FileContentResp)

  let resp = await request(resolvedContainerId)
  // 任务工作空间未找到文件时，回退到项目根目录 _local 重试（回退事实随结果
  // 上返：打开了非任务工作空间的同名文件，用户必须知情，不静默）
  let fellBack = false
  if (!resp?.success && resolvedContainerId !== '_local') {
    resp = await request('_local')
    fellBack = true
  }
  if (!resp?.success) {
    throw new Error(resp?.message || '读取文件失败')
  }
  return { resp, fellBack }
}

/**
 * 文件路径归一（工具卡/产物行的路径来源形态各异，统一进打开链路前先洗一遍）。
 *
 * 处理面（都是实测见过的脏形态，不是设想的）：
 * - 包裹引号（`"a.png"` / `'a.png'`）——工具结果常带 JSON 引号残留；
 * - `file://` / `file:\\` 前缀——`os.path.abspath` 之外的 URI 形态；
 * - 反斜杠（Windows 宿主路径）统一成正斜杠，避免后续按 `/` 切分取不到文件名；
 * - 首尾空白与换行。
 *
 * 不做的事：不解析相对路径（相对/绝对的锚定归后端 file-content 端点，见
 * ADR 2026-09-28-file-content-absolute-direct-read）、不做大小写归一（Windows
 * 大小写不敏感但宿主路径原样回传更利于排查）。
 */
export function normalizeFilePath(raw: string): string {
  let path = raw.trim()
  if (
    (path.startsWith('"') && path.endsWith('"')) ||
    (path.startsWith("'") && path.endsWith("'"))
  ) {
    path = path.slice(1, -1).trim()
  }
  path = path.replace(/^file:(\/\/)?/i, '')
  return path.replace(/\\/g, '/').trim()
}

/** worktree 段还原：proj__wt_9 → proj（仅目录段整段命中，文件名不受影响） */
function stripWorktreeSeg(p: string): string {
  return p.replace(/(^|\/)([^/]+)__wt_\d+(?=\/)/g, '$1$2')
}

function isAbsolutePathForm(p: string): boolean {
  return p.startsWith('/') || /^[A-Za-z]:\//.test(p)
}

/** 段对齐尾链：abs 以 /rel 结尾即互认（rel 至少含一层目录，裸文件名不参与） */
function hasPathSuffix(abs: string, rel: string): boolean {
  return rel.includes('/') && (abs === rel || abs.endsWith(`/${rel}`))
}

/**
 * 路径身份互认（同文件异形态判定）：逐字相等之外，再认两类实测形态差——
 * ① worktree 段（proj__wt_9 ↔ 合并后 proj，双侧任一剥离后相等即同文件）；
 * ② 相对 ↔ 绝对（相对侧作为绝对侧的段对齐尾链；两条绝对路径之间不做裸
 * 尾链互认——不同根的同尾路径是不同文件，防止误合并）。
 * 未覆盖（如实声明）：大小写差异（Windows 不敏感但前端不做大小写归一，
 * 与 normalizeFilePath 既有口径一致）；符号链接真实等价（前端无宿主文件
 * 系统视图无法解析）。
 */
function isSameFileIdentity(a: string, b: string): boolean {
  const pa = normalizeFilePath(a)
  const pb = normalizeFilePath(b)
  if (!pa || !pb) return false
  if (pa === pb) return true
  if (stripWorktreeSeg(pa) === stripWorktreeSeg(pb)) return true
  const aAbs = isAbsolutePathForm(pa)
  const bAbs = isAbsolutePathForm(pb)
  if (aAbs !== bAbs) {
    return hasPathSuffix(aAbs ? pa : pb, aAbs ? pb : pa)
  }
  return false
}

/**
 * 打开目标描述（不执行打开，只解析）：给 UI 出提示/角标与测试断言用。
 *
 * 为什么单独暴露：卡片与产物行需要「点开会发生什么」的可见说明（例如
 * 「Open in 表格查看器」），而路由真值只在 fileViewerRegistry 一处——不能让
 * UI 自己再判一遍扩展名（两套判定必漂移）。
 */
export function describeOpenTarget(filePath: string): {
  viewerId: string
  viewerLabel: string
  /** 'builtin' 或插件 id（声明来源） */
  source: string
  /** 渲染件 widget 名（'code_editor' / 'image_preview' / ... / 'webview'） */
  widget: string
  /** 是否走插件 webview 沙箱页签 */
  pluginViewer: boolean
} {
  const resolved = resolveFileViewer(normalizeFilePath(filePath))
  return {
    viewerId: resolved.viewer.id,
    viewerLabel: resolved.viewer.label,
    source: resolved.source,
    widget: resolved.viewer.render.widget,
    pluginViewer: isPluginViewer(resolved),
  }
}

/**
 * 打开文件的统一入口 根据文件后缀从后端配置解析编辑器类型，然后路由到对应的打开方式： */
export async function openFile(
  filePath: string,
  options?: {
    containerTaskId?: string
    /** 归属会话（工作区「只看当前会话」过滤键；会话派生文件树场景透传） */
    ownerSessionId?: string
  },
): Promise<{ success: boolean; editor: EditorType; message?: string }> {
  // 路径先归一：工具卡/产物行带过来的可能是带引号、file:// 前缀、反斜杠的脏形态，
  // 归一后再进路由与后端取流（否则扩展名判定取不到 → 落默认文本编辑器）
  filePath = normalizeFilePath(filePath)
  if (!filePath) {
    return { success: false, editor: 'builtin', message: '文件路径为空，无法打开' }
  }

  // 声明驱动路由（ADR 2026-10-24-file-viewer-declarative）：插件 file_viewers
  // 声明命中 → webview 沙箱页签（内容取流与渲染归插件页面，不走文本链）；
  // 未命中（含自带来源的内置查看器）→ 下方内置链路
  const resolved = resolveFileViewer(filePath)
  if (isPluginViewer(resolved)) {
    openPluginViewerTab(filePath, resolved, options?.containerTaskId, options?.ownerSessionId)
    revealWorkspacePanel()
    return { success: true, editor: 'builtin' }
  }

  // tabId 携带任务坐标：不同任务的同路径文件各建各的页签——不带坐标段时两
  // 任务撞同一页签，第二次点击只激活别任务的页签、内容不拉取（「打开的不是
  // 对应文件」实锤根因，2026-11-22 任务 dbf6f6e51510）。_local（项目根）全局
  // 唯一不撞页签，保持既有 file-local- 形态（兼容持久化页签 id）。
  const cid = options?.containerTaskId || '_local'
  const tabId =
    cid === '_local'
      ? `file-local-${filePath.replace(/[/\\]/g, '_')}`
      : `file-${cid}-${filePath.replace(/[/\\]/g, '_')}`
  const layoutStore = useLayoutModeStore.getState()

  // 同文件页签查找（同 cid 前缀 = 同任务坐标范围，跨任务永不合并——
  // 2026-11-22 tabId 任务坐标裁定保持）：先按确定性 tabId 严格命中；未命中
  // 再按 isSameFileIdentity 认异形态（相对↔绝对↔worktree 段）。命中签沿用
  // 其既有 id（异形态时 ≠ 本次重算 tabId），激活与后续重建都落同一签。
  // 候选路径取 editorData.filePath，死页签（数据已丢）回退 tab.props.filePath。
  const idPrefix = cid === '_local' ? 'file-local-' : `file-${cid}-`
  const existingTab = layoutStore.workspaceTabs.find(
    (t) =>
      t.id === tabId ||
      (t.id.startsWith(idPrefix) &&
        t.moduleId === '__file_editor__' &&
        isSameFileIdentity(
          getFileEditorData(t.id)?.filePath ??
            (t.props as { filePath?: string } | undefined)?.filePath ??
            '',
          filePath,
        )),
  )
  const targetTabId = existingTab?.id ?? tabId

  // Tab 已存在且数据在 → 直接激活。数据已丢（持久化跳过大文件/配额溢出
  // 的死页签）不短路——落到下方正常取流重建数据（复用命中签既有 id，
  // 容器层 upsert 保证不新增页签），否则「重新打开」激活的仍是死页签
  // （点击无效果的另一形态）
  if (existingTab && getFileEditorData(targetTabId)) {
    layoutStore.setActiveTab(targetTabId)
    revealWorkspacePanel()
    return { success: true, editor: 'builtin' }
  }

  // 图片：鉴权 blob 取流（缺陷C 同刀收口）——后端 file-content 对图片扩展名已
  // 改二进制面（image/*），文本 JSON 读撞车；且 <img> 渲染必须带 Authorization
  // 的取流（裸端点 URL 实测 401）。blob URL 落 editorData.url（fileEditorRegistry
  // 契约：优先于 containerTaskId 拼接的端点 URL，FilePreview 图片分支直用）。
  // 非图片响应（后端 JSON 错误信封）如实报错，不把 JSON 字节渲染成破图。
  if (resolved.viewer.id === 'image_viewer') {
    const imgToastId = `open-file-${targetTabId}`
    const imgName = filePath.split(/[/\\]/).pop() || filePath
    toast.loading(`正在打开 ${imgName}…`, { id: imgToastId })
    try {
      const resp = await apiClient.get<Blob>(
        WORKSPACE_SERVICE_ENDPOINTS.workspaces_file_content_get.replace('{container_task_id}', cid),
        { params: { path: filePath }, responseType: 'blob', silent: true },
      )
      const contentType = String(
        (resp.headers as Record<string, unknown> | undefined)?.['content-type'] ?? '',
      )
      if (contentType && !contentType.startsWith('image/')) {
        toast.dismiss(imgToastId)
        return { success: false, editor: 'builtin', message: '图片文件不存在或读取失败' }
      }
      const blobUrl = URL.createObjectURL(resp.data as Blob)
      registerFileEditor(targetTabId, {
        filePath,
        fileName: imgName,
        content: '',
        containerTaskId: cid,
        url: blobUrl,
      })
      layoutStore.addWorkspaceTab({
        id: targetTabId,
        title: imgName,
        icon: '🖼️',
        moduleId: '__file_editor__',
        // 重开坐标：数据丢失后的死页签据此一键重建（FiveSpaceLayout 消费）
        props: { filePath, containerTaskId: cid },
        ...(options?.ownerSessionId ? { ownerSessionId: options.ownerSessionId } : {}),
        isActive: true,
        isPinned: false,
      })
      revealWorkspacePanel()
      toast.dismiss(imgToastId)
      return { success: true, editor: 'builtin' }
    } catch (error) {
      toast.dismiss(imgToastId)
      return {
        success: false,
        editor: 'builtin',
        message: error instanceof Error ? error.message : '打开图片失败',
      }
    }
  }

  const fileName = filePath.split(/[/\\]/).pop() || filePath
  // 点击即时反馈：state 解析 + 取流在大库/慢盘上可达 10s+（装机实测 13.3s），
  // 无反馈窗口内用户感知「点了没反应」——loading 先行，成功/失败都收口
  const toastId = `open-file-${targetTabId}`
  toast.loading(`正在打开 ${fileName}…`, { id: toastId })
  try {
    const { resp, fellBack } = await fetchFileWindow(
      filePath,
      options?.containerTaskId,
      0,
      FILE_OPEN_CHUNK_BYTES,
    )
    if (fellBack) {
      // 回退事实随 toast 上返（result.message 只进返回值，main.tsx 失败才弹）
      toast.info('任务工作空间未找到该文件，已打开项目根下的同名文件')
    } else {
      toast.dismiss(toastId)
    }
    registerFileEditor(targetTabId, {
      filePath,
      fileName,
      content: resp.content ?? '',
      size: resp.size,
      containerTaskId: options?.containerTaskId || '_local',
      // has_more=false（含全量小文件）→ undefined 即全量标记（可编辑）
      loadedBytes: resp.has_more === false ? undefined : resp.loaded,
    })
    layoutStore.addWorkspaceTab({
      id: targetTabId,
      title: fileName,
      icon: '📄',
      moduleId: '__file_editor__',
      // 重开坐标：数据丢失后的死页签据此一键重建（FiveSpaceLayout 消费）
      props: { filePath, containerTaskId: cid },
      ...(options?.ownerSessionId ? { ownerSessionId: options.ownerSessionId } : {}),
      isActive: true,
      isPinned: false,
    })
    revealWorkspacePanel()
    return {
      success: true,
      editor: 'builtin',
      ...(fellBack ? { message: '任务工作空间未找到该文件，已打开项目根下的同名文件' } : {}),
    }
  } catch (error) {
    toast.dismiss(toastId)
    // 失败如实返回（message 供上层 reportError 通知中心弹出）——
    // 打开失败用户必须可见，禁止静默吞掉
    return {
      success: false,
      editor: 'builtin',
      message: error instanceof Error ? error.message : '打开文件失败',
    }
  }
}

/**
 * 插件查看器字节下行（20MB 上限）：经 workspace 插件 file-content 的
 * ``binary=1`` 真字节面取流（带宿主 Bearer，归属闸天然生效；任务空间未命中
 * 回退 ``_local``，与内置链路 fetchFileWindow 同口径）。非白名单 MIME（JSON
 * 错误信封）如实转 error；超大文件不克隆进沙箱，载荷带显式 error 引导下载。
 *
 * 为什么由宿主取而不是插件后端：沙箱页 opaque origin 拿不到宿主 token、
 * CSP 禁外联（connect-src 'none'）；插件 sidecar 亦无内核 URL/token。
 * 宿主 postMessage structured clone 是唯一已鉴权的内容通道。
 */
async function fetchPluginViewerBytes(
  filePath: string,
  cid: string,
): Promise<{ bytes?: ArrayBuffer; size?: number; error?: string }> {
  const request = (c: string) =>
    apiClient.get<Blob>(
      WORKSPACE_SERVICE_ENDPOINTS.workspaces_file_content_get.replace('{container_task_id}', c),
      { params: { path: filePath, binary: 1 }, responseType: 'blob', silent: true },
    )
  const contentTypeOf = (r: { headers?: unknown }) =>
    String((r.headers as Record<string, unknown> | undefined)?.['content-type'] ?? '')
  const isBinary = (ct: string) =>
    ct.startsWith('application/pdf') ||
    ct.startsWith('application/vnd.') ||
    ct.includes('octet-stream')
  try {
    let resp = await request(cid)
    // JSON 错误信封（文件不存在）→ 任务空间回退项目根（回退事实并入 error 文案）
    let fellBack = false
    if (!isBinary(contentTypeOf(resp)) && cid !== '_local') {
      resp = await request('_local')
      fellBack = true
    }
    const ct = contentTypeOf(resp)
    if (!isBinary(ct)) {
      return { error: fellBack ? '任务工作空间与项目根均未找到该文件' : '文件不存在或读取失败' }
    }
    const blob = resp.data as Blob
    if (blob.size > PLUGIN_VIEWER_MAX_BYTES) {
      return {
        error: `文件 ${(blob.size / 1024 / 1024).toFixed(1)}MB 超过查看器 ${PLUGIN_VIEWER_MAX_BYTES / 1024 / 1024}MB 预览上限`,
      }
    }
    return { bytes: await blob.arrayBuffer(), size: blob.size }
  } catch (e) {
    return { error: e instanceof Error ? e.message : '取流失败' }
  }
}

/**
 * 打开插件查看器页签（webview 沙箱）：props 来自声明 render.props（透传
 * WebviewWidgetProps 形态），文件坐标经 widgetEventStore 'file.open' 下行
 * 事件注入页面（含延迟重推覆盖页面加载窗口），真字节异步取流完成后补推。
 * 同文件重复打开去重激活。
 *
 * widgetId 派生规则：声明显式 widgetId 尊重声明（既有契约，如 file_viewer_table）；
 * 未声明时按 tabId 派生唯一值——latest 事件 store 按 widget_id 单槽覆盖，
 * 同类型两个页签共享固定 id 会互相串扰（A 页签的字节推给 B 页签）。
 */
export function openPluginViewerTab(
  filePath: string,
  resolved: ResolvedFileViewer,
  containerTaskId?: string,
  ownerSessionId?: string,
): string {
  const viewer = resolved.viewer
  // tabId 携带任务坐标（与内置链路同口径：任务间不撞页签）；_local 保持
  // 既有无坐标段形态（项目根全局唯一）
  const cid = containerTaskId || '_local'
  const tabId =
    cid === '_local'
      ? `file-view-${viewer.id}-${filePath.replace(/[/\\]/g, '_')}`
      : `file-view-${viewer.id}-${cid}-${filePath.replace(/[/\\]/g, '_')}`
  const widgetId =
    (viewer.render.props?.widgetId as string | undefined) ?? `wv-${tabId}`
  // 异形态互认的候选范围前缀（与内置链路 idPrefix 同口径：同查看器 + 同任务坐标）
  const viewerPrefix =
    cid === '_local' ? `file-view-${viewer.id}-` : `file-view-${viewer.id}-${cid}-`
  const layoutStore = useLayoutModeStore.getState()

  const existingTab = layoutStore.workspaceTabs.find(
    (t) =>
      t.id === tabId ||
      (t.id.startsWith(viewerPrefix) &&
        t.moduleId === '__file_viewer__' &&
        isSameFileIdentity(
          (t.props as { filePath?: string } | undefined)?.filePath ?? '',
          filePath,
        )),
  )
  const targetTabId = existingTab?.id ?? tabId
  if (existingTab) {
    layoutStore.setActiveTab(targetTabId)
  } else {
    layoutStore.addWorkspaceTab({
      id: targetTabId,
      title: filePath.split(/[/\\]/).pop() || filePath,
      icon: '📄',
      moduleId: '__file_viewer__',
      component: 'webview',
      props: { ...(viewer.render.props ?? {}), widgetId, filePath },
      ...(ownerSessionId ? { ownerSessionId } : {}),
      isActive: true,
      isPinned: false,
    })
  }
  // 字节载荷槽（推送时取值）：字节未就绪时只推坐标（页面呈等待态），
  // 就绪后补推完整载荷；1500ms 延迟重推自动携带届时值（三处投递页面侧按
  // 载荷指纹幂等，字节版覆盖坐标版）。
  const bytePayload: { bytes?: ArrayBuffer; size?: number; error?: string } = {}
  let bytesReady = false
  dispatchFileOpenEvent(
    (ev) => useWidgetEventStore.getState().dispatchWidgetEvent(ev),
    widgetId,
    filePath,
    containerTaskId,
    () => (bytesReady ? bytePayload : {}),
  )
  // 字节下行：真字节异步取流，完成后补推（覆盖 1500ms 重推之后才就绪的窗口）
  void fetchPluginViewerBytes(filePath, cid).then((payload) => {
    bytesReady = true
    Object.assign(bytePayload, payload)
    useWidgetEventStore.getState().dispatchWidgetEvent({
      widget_id: widgetId,
      event: 'file.open',
      data: { path: filePath, container_task_id: containerTaskId, ...payload },
    })
  })
  return tabId
}

/**
 * 加载更多文件内容（编辑器「加载更多/加载全部」入口）：
 * 自已加载字节位继续拉取并追加到注册表，返回追加后是否仍有未加载内容。
 */
export async function loadMoreFileContent(
  tabId: string,
  opts?: { loadAll?: boolean },
): Promise<boolean> {
  const data = getFileEditorData(tabId)
  if (!data) return false
  const offset = data.loadedBytes ?? 0
  const { resp } = await fetchFileWindow(
    data.filePath,
    data.containerTaskId,
    offset,
    opts?.loadAll ? null : FILE_OPEN_CHUNK_BYTES,
  )
  const appended = resp.content ?? ''
  const newContent = data.content + appended
  updateFileEditorData(tabId, {
    content: newContent,
    size: resp.size,
    loadedBytes: resp.has_more === false ? undefined : resp.loaded,
  })
  emitFileChange(tabId, newContent, resp.size)
  return resp.has_more !== false
}
