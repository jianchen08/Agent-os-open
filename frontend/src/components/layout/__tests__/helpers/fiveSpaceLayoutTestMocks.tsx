/**
 * FiveSpaceLayout 兄弟测试共用替身工厂（纯工厂：只依赖 react/vitest，
 * 不 import 被测组件与 store——vi.mock 工厂内动态 import 本模块才不会因
 * 被测模块图反引被 mock 模块而死锁）。
 *
 * 承载：apiClient 双面桩、预算告警空源、管道导航替身、CodeEditor/FilePreview
 * 替身。vi.mock 声明因提升语义留在各测试文件原地（工厂内动态 import 本模块）。
 */
import { useState } from 'react'
import { vi } from 'vitest'
import type * as costControlMod from '@/services/api/costControl'

/** apiClient 网络层双面桩（外部依赖：HTTP）：fileOpener 走具名 apiClient、
 * 组件走默认导入——两条绑定都指向同一打桩实例 */
export const layoutApiClientDouble = { get: vi.fn(), put: vi.fn(), post: vi.fn() }

/** '@/services/api/client' 模块替身（default 与具名两面同源） */
export function apiClientModuleMock() {
  return { default: layoutApiClientDouble, apiClient: layoutApiClientDouble }
}

/** 预算告警源替身（useLayoutAlerts → cost_control）：默认无预算告警，避免真实网络 */
export function costControlNullMock() {
  return {
    getBudgetStatus: async () => null as costControlMod.BudgetStatusResponse | null,
  }
}

/** 管道导航替身：resolved 指定 navigateToPipeline 的兑现值（兄弟文件取值不同） */
export function pipelineNavigatorMock(resolved: boolean | undefined) {
  return { navigateToPipeline: vi.fn().mockResolvedValue(resolved) }
}

/**
 * CodeEditor 替身（依赖链含 @lobehub/ui，vitest 不解析）：带「保存 / 加载更多」
 * 两个动作按钮，onSave/onLoadMore 契约由组件 props 真实驱动，结果以 testid 展示。
 */
export function codeEditorDoubleMock() {
  return {
    CodeEditor: ({
      onSave,
      onLoadMore,
      content,
      filePath,
      tabId,
    }: {
      onSave?: (c: string) => Promise<boolean>
      onLoadMore?: (all: boolean) => Promise<boolean>
      content: string
      filePath: string
      tabId?: string
    }) => {
      const [saved, setSaved] = useState('')
      const [loaded, setLoaded] = useState('')
      return (
        <div data-testid="mock-code-editor" data-file={filePath} data-tab={tabId ?? ''}>
          <button
            data-testid="mock-save-btn"
            onClick={async () => setSaved((await onSave?.(content)) ? 'save-ok' : 'save-fail')}
          >
            mock-save
          </button>
          <button
            data-testid="mock-load-more-btn"
            onClick={async () => setLoaded((await onLoadMore?.(false)) ? 'more' : 'done')}
          >
            mock-load-more
          </button>
          {saved && <span data-testid="mock-save-result">{saved}</span>}
          {loaded && <span data-testid="mock-load-result">{loaded}</span>}
        </div>
      )
    },
  }
}

/** FilePreview 替身：只断言挂载了哪个预览器（重依赖替身化） */
export function filePreviewMock() {
  return {
    FilePreview: (props: { filePath?: string }) => (
      <div data-testid="mock-file-preview" data-file={props.filePath ?? ''} />
    ),
  }
}
