/** @feature FP-0.2.四 前端Schema | @ci frontend-test */
/**
 * 反链投影数据面行为测试（loadProjection 缓存 / resolveWikiTarget doc_id 反查）。
 *
 * resolveWikiTarget 是 doc_id 形态双链点击跳转的唯一解析真值（投影 id_to_path，
 * 渲染层不发明目录约定——审查 MF-1 修复面）；loadProjection TTL 缓存使多个
 * md 页签共享一次拉取（SF-4）。apiClient 为外部依赖（网络端点）——mock 合规。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  loadProjection,
  projectionGuideMessage,
  resetProjectionCacheForTest,
  resolveWikiTarget,
  type BacklinksProjection,
} from '../backlinksProjection'

const apiMock = vi.hoisted(() => ({ get: vi.fn() }))
vi.mock('@/services/api/client', () => ({ default: apiMock, apiClient: apiMock }))

const PROJECTION: BacklinksProjection = {
  meta: { generated_at: 't', commit: '' },
  by_target: {},
  path_to_id: { 'docs/b.md': '20261121-b-doc' },
  id_to_path: { '20261121-b-doc': 'docs/b.md', '20261121-report': 'docs/working/r.md' },
}

beforeEach(() => {
  resetProjectionCacheForTest()
  apiMock.get.mockReset()
  apiMock.get.mockResolvedValue({ data: { success: true, content: JSON.stringify(PROJECTION) } })
})

describe('loadProjection — 投影读取与 TTL 缓存（SF-4）', () => {
  it('BP-1 首次拉取解析四键投影契约', async () => {
    const p = await loadProjection()
    expect(p.id_to_path['20261121-b-doc']).toBe('docs/b.md')
    expect(p.path_to_id['docs/b.md']).toBe('20261121-b-doc')
    expect(apiMock.get).toHaveBeenCalledTimes(1)
  })

  it('BP-2 TTL 窗口内复用缓存：二次调用不再发请求', async () => {
    await loadProjection()
    await loadProjection()
    expect(apiMock.get).toHaveBeenCalledTimes(1)
  })

  it('BP-3 失败不缓存：下次调用重试（索引补跑后自愈）', async () => {
    apiMock.get.mockResolvedValueOnce({ data: { success: false, message: '文件不存在' } })
    await expect(loadProjection()).rejects.toThrow('文件不存在')
    await expect(loadProjection()).resolves.toMatchObject({ meta: { generated_at: 't' } })
    expect(apiMock.get).toHaveBeenCalledTimes(2)
  })
})

describe('resolveWikiTarget — doc_id → 真实路径（MF-1 索引驱动）', () => {
  it('BP-4 路径形态直通：零网络（doc_id 正则不命中即原样返回）', async () => {
    await expect(resolveWikiTarget('docs/a/b.md')).resolves.toBe('docs/a/b.md')
    await expect(resolveWikiTarget('scripts/helper.py')).resolves.toBe('scripts/helper.py')
    expect(apiMock.get).not.toHaveBeenCalled()
  })

  it('BP-5 doc_id 形态经投影 id_to_path 反查真实路径', async () => {
    await expect(resolveWikiTarget('20261121-b-doc')).resolves.toBe('docs/b.md')
    await expect(resolveWikiTarget('20261121-report')).resolves.toBe('docs/working/r.md')
    expect(apiMock.get).toHaveBeenCalled()
  })

  it('BP-6 doc_id 不在索引（悬空/索引过期）→ null（调用方负责可见反馈）', async () => {
    await expect(resolveWikiTarget('20260101-nonexistent')).resolves.toBeNull()
  })

  it('BP-7 projectionGuideMessage 为可操作指引（NF-3：面板与点击路径共享的真值文案）', () => {
    const msg = projectionGuideMessage('文件不存在或不是普通文件: docs/graph/backlinks.json')
    expect(msg).toContain('反向链接索引尚未生成')
    expect(msg).toContain('python scripts/graph_aggregate.py')
    expect(msg).toContain('docs/graph/backlinks.json')
  })
})
