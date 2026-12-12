/**
 * @feature FP-T12 前端适配 | @ci: frontend-test
 * @fileoverview fileEditorRegistry 持久化防抖
 *
 * 契约：注册表每次更新不再同步整份重写 localStorage，而是窗口内合并为一次尾随写；
 * 页面隐藏（visibilitychange→hidden）/ 关闭（pagehide）时未落盘的更新立即写出
 * （不丢最后一次编辑）；落盘内容与逐次写的结果深相等；挂起写落在更新发生时的
 * 账户命名空间键，不随身份翻转漂移。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const baseData = {
  filePath: 'src/main.py',
  fileName: 'main.py',
  content: 'print(1)',
  containerTaskId: 'task-1',
}

/** 账户命名空间键（契约形态 ag-u:<userId>:<base> / 匿名 ag-anon:<base>） */
const scopedKeyOf = (userId: string | null) =>
  userId ? `ag-u:${userId}:file-editor-registry` : `ag-anon:file-editor-registry`

/** 取一代全新的 registry（同代取命名空间模块：身份写入要落在它读的那一份上） */
async function loadFreshRegistry() {
  vi.resetModules()
  const registry = await import('@/stores/fileEditorRegistry')
  const scoped = await import('@/utils/userScopedStorage')
  return { registry, setCacheUserId: scoped.setCacheUserId, userScopedKey: scoped.userScopedKey }
}

function setVisibility(state: 'visible' | 'hidden'): void {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state })
  document.dispatchEvent(new Event('visibilitychange'))
}

function persisted(key: string): Record<string, Record<string, unknown>> {
  return JSON.parse(localStorage.getItem(key) ?? '{}')
}

beforeEach(() => {
  vi.useFakeTimers()
  localStorage.clear()
})

afterEach(() => {
  // 各代 registry 实例的挂起写一律落定，防跨用例串写；再卸掉假时钟
  window.dispatchEvent(new Event('pagehide'))
  vi.runAllTimers()
  delete (document as { visibilityState?: unknown }).visibilityState
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('fileEditorRegistry 持久化防抖', () => {
  it('连续 10 次更新只落盘 1 次', async () => {
    const { registry } = await loadFreshRegistry()
    const setItem = vi.spyOn(localStorage, 'setItem')

    registry.registerFileEditor('tab-1', baseData)
    for (let i = 1; i <= 9; i++) registry.updateFileEditorData('tab-1', { content: `v${i}` })
    expect(setItem).not.toHaveBeenCalled()

    await vi.runOnlyPendingTimersAsync()
    expect(setItem).toHaveBeenCalledTimes(1)
    // 窗口结束后无新更新：不再写
    await vi.advanceTimersByTimeAsync(60_000)
    expect(setItem).toHaveBeenCalledTimes(1)
  })

  it('落盘内容与逐次写的结果深相等（多次页签 / 运行时字段剥离 / 体积上限）', async () => {
    const makeUpdates = (registry: Awaited<ReturnType<typeof loadFreshRegistry>>['registry']) => {
      registry.registerFileEditor('tab-a', baseData)
      registry.registerFileEditor('tab-b', { ...baseData, content: 'second' })
      registry.updateFileEditorData('tab-a', { content: 'a-1', loading: true })
      registry.updateFileEditorData('tab-b', { content: 'b-1', size: 3 })
      registry.removeFileEditorData('tab-b')
      registry.updateFileEditorData('tab-a', { content: 'a-2', blobUrl: 'blob:runtime' })
      registry.registerFileEditor('tab-huge', { ...baseData, content: 'x'.repeat(256 * 1024 + 1) })
    }
    const key = 'ag-anon:file-editor-registry'

    // 被测路径：10 次更新合并为一次尾随写
    const debounced = await loadFreshRegistry()
    makeUpdates(debounced.registry)
    await vi.runOnlyPendingTimersAsync()
    const debouncedRaw = localStorage.getItem(key)

    // 参照路径：每次更新后立即落盘（逐次写）
    localStorage.clear()
    vi.resetModules()
    const sequential = await import('@/stores/fileEditorRegistry')
    sequential.registerFileEditor('tab-a', baseData)
    await vi.runOnlyPendingTimersAsync()
    sequential.registerFileEditor('tab-b', { ...baseData, content: 'second' })
    await vi.runOnlyPendingTimersAsync()
    sequential.updateFileEditorData('tab-a', { content: 'a-1', loading: true })
    await vi.runOnlyPendingTimersAsync()
    sequential.updateFileEditorData('tab-b', { content: 'b-1', size: 3 })
    await vi.runOnlyPendingTimersAsync()
    sequential.removeFileEditorData('tab-b')
    await vi.runOnlyPendingTimersAsync()
    sequential.updateFileEditorData('tab-a', { content: 'a-2', blobUrl: 'blob:runtime' })
    await vi.runOnlyPendingTimersAsync()
    sequential.registerFileEditor('tab-huge', { ...baseData, content: 'x'.repeat(256 * 1024 + 1) })
    await vi.runOnlyPendingTimersAsync()

    // 深相等：两条路径的落盘内容逐字节一致
    expect(debouncedRaw).toBe(localStorage.getItem(key))
    // 字面值配性质断言：只含未超限页签，运行时字段（loading/blobUrl）不落盘
    expect(JSON.parse(debouncedRaw!)).toEqual({
      'tab-a': { ...baseData, content: 'a-2' },
    })
  })

  it('visibilitychange→hidden：未落盘的更新立即写出，且到点不重复写', async () => {
    const { registry, userScopedKey } = await loadFreshRegistry()
    const setItem = vi.spyOn(localStorage, 'setItem')
    registry.registerFileEditor('tab-h', baseData)
    registry.updateFileEditorData('tab-h', { content: 'edited-before-hide' })
    expect(setItem).not.toHaveBeenCalled()

    setVisibility('hidden')

    expect(setItem).toHaveBeenCalledTimes(1)
    expect(persisted(userScopedKey('file-editor-registry'))).toEqual({
      'tab-h': { ...baseData, content: 'edited-before-hide' },
    })
    await vi.runAllTimersAsync()
    expect(setItem).toHaveBeenCalledTimes(1)
  })

  it('pagehide：未落盘的更新立即写出', async () => {
    const { registry, userScopedKey } = await loadFreshRegistry()
    const setItem = vi.spyOn(localStorage, 'setItem')
    registry.registerFileEditor('tab-p', baseData)
    registry.removeFileEditorData('tab-p')
    registry.registerFileEditor('tab-q', { ...baseData, content: 'kept' })
    expect(setItem).not.toHaveBeenCalled()

    window.dispatchEvent(new Event('pagehide'))

    expect(setItem).toHaveBeenCalledTimes(1)
    expect(persisted(userScopedKey('file-editor-registry'))).toEqual({
      'tab-q': { ...baseData, content: 'kept' },
    })
  })

  it('无挂起更新时隐藏/关闭不产生写入', async () => {
    const { registry } = await loadFreshRegistry()
    const setItem = vi.spyOn(localStorage, 'setItem')

    setVisibility('hidden')
    window.dispatchEvent(new Event('pagehide'))
    await vi.runAllTimersAsync()

    expect(setItem).not.toHaveBeenCalled()
    expect(registry.getFileEditorData('none')).toBeUndefined()
  })

  it.each([
    { label: '更新后切户到 u-beta', next: 'u-beta' },
    { label: '更新后登出到匿名', next: null },
  ])(
    '$label：挂起写落在更新发生时的账户键，不写入新命名空间；新身份下的更新照常落盘',
    async ({ next }) => {
      const { registry, setCacheUserId } = await loadFreshRegistry()
      const alphaKey = scopedKeyOf('u-alpha')
      const nextKey = scopedKeyOf(next)

      setCacheUserId('u-alpha')
      registry.registerFileEditor('tab-a', { ...baseData, content: 'alpha-edit' })
      setCacheUserId(next)
      await vi.runAllTimersAsync()

      expect(persisted(alphaKey)).toEqual({ 'tab-a': { ...baseData, content: 'alpha-edit' } })
      expect(localStorage.getItem(nextKey)).toBeNull()

      registry.registerFileEditor('tab-next', { ...baseData, content: 'next-edit' })
      await vi.runOnlyPendingTimersAsync()

      expect(persisted(nextKey)['tab-next']).toMatchObject({ content: 'next-edit' })
    },
  )
})
