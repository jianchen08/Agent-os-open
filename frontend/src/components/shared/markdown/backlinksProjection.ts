/**
 * 反链投影数据面：docs/graph/backlinks.json 的读取、缓存与双链目标解析。
 *
 * 数据真值 = scripts/graph_aggregate.build_backlinks 落盘契约
 * {meta, by_target, path_to_id, id_to_path}；经 workspaces_file_content_get +
 * container_task_id='_local'（= 项目根，server.py:693 显式独立入口）只读端点
 * 读取——零后端改动。
 *
 * doc_id → 真实路径解析唯一真值 = 投影 id_to_path（方案 §六"路由层走索引带
 * path"口径；渲染层不发明目录约定——审查 MF-1 修复面）。
 */

import apiClient from '@/services/api/client'
import { WORKSPACE_SERVICE_ENDPOINTS as W } from '@/services/api/endpoints.generated'
import { DOC_ID_HINT } from './wikilinkAdapter'

/** 反链投影条目（与 graph_aggregate.build_backlinks 落盘契约一致） */
export interface BacklinkEntry {
  /** 源节点 id（doc_id 或 file 路径形态） */
  s: string
  /** 源节点显示名（doc = 首个标题；file = 文件名） */
  label: string
  /** 源文件仓库相对路径（条目点击跳转目标） */
  path: string
  /** 关系（开放词表：依据/取代/依赖/真值…；缺省"依据"） */
  k: string
  /** 双链第三段说明 */
  note: string
}

/** backlinks.json 投影形态（build_backlinks 返回契约，四键） */
export interface BacklinksProjection {
  meta: { generated_at?: string; commit?: string }
  by_target: Record<string, BacklinkEntry[]>
  path_to_id: Record<string, string>
  id_to_path: Record<string, string>
}

/** 投影文件在仓库内的位置（graph_aggregate 落盘契约） */
export const BACKLINKS_PATH = 'docs/graph/backlinks.json'

/** 索引不可用的统一指引文案（审查 NF-3 文案同款化）：反向链接面板错误态与
 *  doc_id 双链点击路径（投影读取失败）共用同一句可操作指引——说明没就绪的是
 *  什么 + 给出生成命令，不回显端点原始报错。 */
export function projectionGuideMessage(message: string): string {
  return `反向链接索引尚未生成（${message}）。在仓库根运行 python scripts/graph_aggregate.py 生成（graph-check 门禁每次运行也会自动产出）。`
}

/** 投影缓存（SF-4：侧栏/双链跳转共用一份，避免每个 md 页签挂载全量重拉 275KB）。
 * TTL 窗口内复用；失败不缓存（下次点击/挂载重试，索引补跑后自愈）。 */
interface ProjectionCache {
  projection: BacklinksProjection | null
  fetchedAt: number
}

const CACHE_TTL_MS = 5 * 60 * 1000
const cache: ProjectionCache = { projection: null, fetchedAt: 0 }

/** 拉取投影（带 TTL 缓存；端点返回 {success, content, message}） */
export async function loadProjection(): Promise<BacklinksProjection> {
  const now = Date.now()
  if (cache.projection && now - cache.fetchedAt < CACHE_TTL_MS) {
    return cache.projection
  }
  const resp = await apiClient.get(
    W.workspaces_file_content_get.replace('{container_task_id}', '_local'),
    { params: { path: BACKLINKS_PATH } },
  )
  const body = resp.data as { success?: boolean; content?: string; message?: string }
  if (!body?.success) {
    throw new Error(body?.message || '反向链接索引不可用')
  }
  const projection = JSON.parse(body.content ?? '') as BacklinksProjection
  cache.projection = projection
  cache.fetchedAt = now
  return projection
}

/** 测试注入口：清空投影缓存（生产代码勿用） */
export function resetProjectionCacheForTest(): void {
  cache.projection = null
  cache.fetchedAt = 0
}

/**
 * 双链点击跳转目标解析（/wiki/ 载荷 → 仓库相对路径）：
 * - 路径形态（doc_id 正则不命中）→ 原样直通（就是仓库相对路径）；
 * - doc_id 形态 → 投影 id_to_path 反查真实路径（唯一真值，MF-1）；
 * - doc_id 不在索引（悬空/索引过期）→ null，调用方负责给出用户可见反馈（MF-3）。
 */
export async function resolveWikiTarget(wikiPath: string): Promise<string | null> {
  if (!DOC_ID_HINT.test(wikiPath)) {
    return wikiPath
  }
  const projection = await loadProjection()
  return projection.id_to_path[wikiPath] ?? null
}
