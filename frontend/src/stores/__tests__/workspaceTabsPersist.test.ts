/** @feature FP-T12 前端适配 | @ci: frontend-test */
/** fileEditorRegistry 与 layoutModeStore 工作区标签持久化的最小冒烟测试 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { userScopedKey as pk } from '@/utils/userScopedStorage'

describe('workspaceTabsPersist', () => {
  beforeEach(() => {
    localStorage.clear()
  })

  afterEach(() => {
    localStorage.clear()
  })

  describe('fileEditorRegistry', () => {
    beforeEach(() => {
      vi.useFakeTimers()
    })

    afterEach(() => {
      vi.useRealTimers()
    })

    /** 跑完挂起的尾随写后读落盘原文（落盘是窗口内合并的尾随写） */
    function readPersistedRaw(): string | null {
      vi.runOnlyPendingTimers()
      return localStorage.getItem(pk('file-editor-registry'))
    }

    it('registerFileEditor 在尾随写到点后持久化到 localStorage', async () => {
      const mod = await import('../fileEditorRegistry')
      mod.registerFileEditor('tab-1', {
        filePath: 'src/main.py',
        fileName: 'main.py',
        content: 'print("hi")',
        size: 11,
        containerTaskId: '_local',
      })

      const raw = readPersistedRaw()
      expect(raw).toBeTruthy()
      const parsed = JSON.parse(raw!)
      expect(parsed['tab-1']).toBeDefined()
      expect(parsed['tab-1'].filePath).toBe('src/main.py')
      expect(parsed['tab-1'].content).toBe('print("hi")')
      // 运行时字段不应被持久化
      expect(parsed['tab-1'].loading).toBeUndefined()
    })

    it('updateFileEditorData 后 localStorage 应反映最新内容', async () => {
      const mod = await import('../fileEditorRegistry')
      mod.registerFileEditor('tab-2', {
        filePath: 'a.txt',
        fileName: 'a.txt',
        content: 'old',
        containerTaskId: '_local',
      })
      mod.updateFileEditorData('tab-2', { content: 'new' })

      const parsed = JSON.parse(readPersistedRaw()!)
      expect(parsed['tab-2'].content).toBe('new')
    })

    it('removeFileEditorData 后落盘内容不再含该页签', async () => {
      const mod = await import('../fileEditorRegistry')
      mod.registerFileEditor('tab-3', {
        filePath: 'a.txt',
        fileName: 'a.txt',
        content: '',
        containerTaskId: '_local',
      })
      mod.removeFileEditorData('tab-3')

      const parsed = JSON.parse(readPersistedRaw()!)
      expect(parsed['tab-3']).toBeUndefined()
    })
  })

  describe('layoutModeStore', () => {
    it('partialize 应包含 workspaceTabs', async () => {
      const { useLayoutModeStore } = await import('../layoutModeStore')
      useLayoutModeStore.getState().addWorkspaceTab({
        id: 'file-tab-x',
        title: 'x.ts',
        moduleId: '__file_editor__',
        isActive: true,
        isPinned: false,
      })

      // 触发持久化
      const raw = localStorage.getItem(pk('layout-mode'))
      expect(raw).toBeTruthy()
      const parsed = JSON.parse(raw!)
      const tabs = parsed.state?.workspaceTabs ?? []
      expect(Array.isArray(tabs)).toBe(true)
      expect(tabs.some((t: any) => t.id === 'file-tab-x')).toBe(true)
    })
  })
})
