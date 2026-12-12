/**
 * FileTreeContextMenu 兄弟测试共用 store 桩与夹具工厂（基线/residual 曾逐字复制）。
 *
 * 纯工厂文件：只依赖 vitest 与被测组件的**类型**导入（运行时擦除）——
 * vi.mock('@/stores/workspaceStore') 工厂内动态 import 本模块不会死锁。
 * `.pending` 兄弟文件的 store 桩是可变 mutatingPath 形态（用例直写模拟 await
 * 窗口），与本调用记账桩意图不同，不并入。
 */
import { vi } from 'vitest'
import type { ContextMenuContext, ContextMenuTreeNode } from '../../FileTreeContextMenu'

/** store 方法调用记账（值为各方法的实参元组列表） */
export const storeCalls: Record<string, unknown[]> = {
  renameEntry: [],
  createEntry: [],
  deleteEntry: [],
  moveEntry: [],
}

/** store 方法返回值（用例可改写模拟失败分支） */
export const storeResults: Record<string, boolean> = {
  renameEntry: true,
  createEntry: true,
  deleteEntry: true,
  moveEntry: true,
}

/** '@/stores/workspaceStore' 模块替身：四方法为记账 vi.fn（记实参、回放 storeResults） */
export function workspaceStoreMock() {
  return {
    useWorkspaceStore: () => ({
      renameEntry: vi.fn(async (...args: unknown[]) => {
        storeCalls.renameEntry.push(args)
        return storeResults.renameEntry
      }),
      createEntry: vi.fn(async (...args: unknown[]) => {
        storeCalls.createEntry.push(args)
        return storeResults.createEntry
      }),
      deleteEntry: vi.fn(async (...args: unknown[]) => {
        storeCalls.deleteEntry.push(args)
        return storeResults.deleteEntry
      }),
      moveEntry: vi.fn(async (...args: unknown[]) => {
        storeCalls.moveEntry.push(args)
        return storeResults.moveEntry
      }),
    }),
  }
}

/** 构造右键菜单上下文（缺省锚定 src/a.py，treeData 由调用方按各自夹具传入） */
export function makeMenuContext(
  treeData: ContextMenuTreeNode[],
  overrides: Partial<ContextMenuContext> = {},
): ContextMenuContext {
  return {
    containerTaskId: 'task-1',
    targetPath: 'src/a.py',
    targetName: 'a.py',
    isDirectory: false,
    parentDir: 'src',
    treeData,
    onRefresh: vi.fn(),
    ...overrides,
  }
}

/** 跨用例复位记账与返回值（基线文件原只清 calls；复位 results 为超集，语义更严） */
export function resetStoreTallies() {
  storeCalls.renameEntry = []
  storeCalls.createEntry = []
  storeCalls.deleteEntry = []
  storeCalls.moveEntry = []
  storeResults.renameEntry = true
  storeResults.createEntry = true
  storeResults.deleteEntry = true
  storeResults.moveEntry = true
}
