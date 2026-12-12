// @feature FP-T12 前端适配 | @ci: frontend-test
/**
 * useFileEditorAutoRefresh 外部修改探测的可见性与重入纪律
 *
 * 契约：页面隐藏期间不探测（请求为 0）；回到前台立即补探一次；上一轮探测未返回时
 * 不重入；内容未变化的探测周期不产生 store 更新也不广播；探测期间基准内容被保存
 * 更新时，返回的旧磁盘读数不触发更新（不冲掉刚保存的内容）。
 *
 * 观测面：请求次数看 apiClient.get；「无 store 更新」用注册表对象的引用不变断言
 * （updateFileEditorData 会换新对象）；广播用变更监听器。
 */
import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
// apiClient 网络层打桩（外部依赖：HTTP）
const apiMock = vi.hoisted(() => ({
  get: vi.fn(),
  put: vi.fn(),
  post: vi.fn(),
  delete: vi.fn(),
}))
vi.mock('@/services/api/client', () => ({ default: apiMock, apiClient: apiMock }))
import {
  getFileEditorData,
  registerFileEditor,
  removeFileEditorData,
  subscribeFileChange,
  unsubscribeFileChange,
  updateFileEditorData,
} from '@/stores/fileEditorRegistry'
import { useLayoutModeStore } from '@/stores/layoutModeStore'
import { useFileEditorAutoRefresh } from '../useFileEditorAutoRefresh'

const TAB_ID = 'poll-tab'
const FILE_ENDPOINT = '/ext/workspace_service/workspaces/ct-1/file-content'
const FILE_PARAMS = { params: { path: 'notes.md' } }

/** 可手动放行的请求：模拟慢盘（请求挂起期间时间照常流逝） */
function deferredGet() {
  let resolveRequest: (value: unknown) => void = () => {}
  apiMock.get.mockImplementation(
    () =>
      new Promise((resolve) => {
        resolveRequest = resolve
      }),
  )
  return (content: string) => resolveRequest({ data: { success: true, content, size: content.length } })
}

function setVisibility(state: 'visible' | 'hidden'): void {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state })
  document.dispatchEvent(new Event('visibilitychange'))
}

/** 推进假时钟并让其间排队的微任务落定 */
async function elapse(ms: number): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

function seedActiveFileTab(): void {
  registerFileEditor(TAB_ID, {
    filePath: 'notes.md',
    fileName: 'notes.md',
    content: 'old',
    containerTaskId: 'ct-1',
  })
  useLayoutModeStore.setState({
    workspaceTabs: [
      { id: TAB_ID, title: 'notes.md', moduleId: '__file_editor__', isActive: true, isPinned: false },
    ],
  })
}

let changes: Array<[string, number | undefined]>
let listener: (content: string, size?: number) => void

beforeEach(() => {
  vi.useFakeTimers()
  apiMock.get.mockReset()
  localStorage.clear()
  changes = []
  listener = (content, size) => changes.push([content, size])
  seedActiveFileTab()
  subscribeFileChange(TAB_ID, listener)
})

afterEach(() => {
  unsubscribeFileChange(TAB_ID, listener)
  removeFileEditorData(TAB_ID)
  useLayoutModeStore.setState({ workspaceTabs: [] })
  delete (document as { visibilityState?: unknown }).visibilityState
  vi.useRealTimers()
})

describe('useFileEditorAutoRefresh 探测', () => {
  it('内容未变化：连续多个探测周期不产生 store 更新也不广播', async () => {
    apiMock.get.mockResolvedValue({ data: { success: true, content: 'old', size: 3 } })
    renderHook(() => useFileEditorAutoRefresh())
    const before = getFileEditorData(TAB_ID)

    await elapse(9000)

    expect(apiMock.get).toHaveBeenCalledTimes(3)
    expect(apiMock.get).toHaveBeenCalledWith(FILE_ENDPOINT, FILE_PARAMS)
    // 注册表对象引用不变 = 没有任何一次 updateFileEditorData
    expect(getFileEditorData(TAB_ID)).toBe(before)
    expect(changes).toEqual([])
  })

  it('内容变化：更新注册表并广播（带新大小）', async () => {
    apiMock.get.mockResolvedValue({ data: { success: true, content: 'brand new', size: 9 } })
    renderHook(() => useFileEditorAutoRefresh())

    await elapse(3000)

    expect(getFileEditorData(TAB_ID)).toMatchObject({ content: 'brand new', size: 9 })
    expect(changes).toEqual([['brand new', 9]])
  })

  it('页面隐藏期间探测请求为 0；恢复可见立即补探一次，随后按周期继续', async () => {
    apiMock.get.mockResolvedValue({ data: { success: true, content: 'old', size: 3 } })
    renderHook(() => useFileEditorAutoRefresh())

    // 输入 A：挂载即隐藏，跨过多个探测周期
    setVisibility('hidden')
    await elapse(12_000)
    expect(apiMock.get).not.toHaveBeenCalled()

    // 恢复可见：未到下一个 3s 周期即补探
    setVisibility('visible')
    await elapse(0)
    expect(apiMock.get).toHaveBeenCalledTimes(1)

    // 输入 B：可见期已探测过，再隐藏多个周期不新增请求，回前台再补一次
    await elapse(6000)
    const probesWhileVisible = apiMock.get.mock.calls.length
    expect(probesWhileVisible).toBeGreaterThan(1)
    setVisibility('hidden')
    await elapse(12_000)
    expect(apiMock.get).toHaveBeenCalledTimes(probesWhileVisible)

    setVisibility('visible')
    await elapse(0)
    expect(apiMock.get).toHaveBeenCalledTimes(probesWhileVisible + 1)
  })

  it('在途请求未返回时不重入：挂起期间跨过的周期不叠加请求', async () => {
    const respond = deferredGet()
    renderHook(() => useFileEditorAutoRefresh())

    await elapse(3000)
    expect(apiMock.get).toHaveBeenCalledTimes(1)

    // 慢盘：请求挂起又过了 3 个周期
    await elapse(9000)
    expect(apiMock.get).toHaveBeenCalledTimes(1)

    await act(async () => {
      respond('old')
      await vi.advanceTimersByTimeAsync(0)
    })
    expect(getFileEditorData(TAB_ID)?.content).toBe('old')

    // 返回后的下一个周期照常探测
    await elapse(3000)
    expect(apiMock.get).toHaveBeenCalledTimes(2)
  })

  it('在途期间隐藏再恢复可见：不因补探叠加第二个在途请求', async () => {
    const respond = deferredGet()
    renderHook(() => useFileEditorAutoRefresh())

    await elapse(3000)
    setVisibility('hidden')
    setVisibility('visible')
    await elapse(0)
    expect(apiMock.get).toHaveBeenCalledTimes(1)

    await act(async () => {
      respond('old')
      await vi.advanceTimersByTimeAsync(0)
    })
  })

  it('探测期间基准内容被保存更新：返回的旧磁盘读数不触发更新', async () => {
    const respond = deferredGet()
    renderHook(() => useFileEditorAutoRefresh())

    // 请求已发出（此刻磁盘与基准都是 old），返回前用户保存成功、基准内容前移
    await elapse(3000)
    act(() => {
      updateFileEditorData(TAB_ID, { content: 'user-saved' })
    })

    await act(async () => {
      respond('old')
      await vi.advanceTimersByTimeAsync(0)
    })

    expect(getFileEditorData(TAB_ID)?.content).toBe('user-saved')
    expect(changes).toEqual([])
  })

  it('卸载后停止探测，可见性监听一并解除', async () => {
    apiMock.get.mockResolvedValue({ data: { success: true, content: 'old', size: 3 } })
    const { unmount } = renderHook(() => useFileEditorAutoRefresh())
    unmount()

    await elapse(9000)
    setVisibility('hidden')
    setVisibility('visible')
    await elapse(0)

    expect(apiMock.get).not.toHaveBeenCalled()
  })
})
