/**
 * 双链实测探针页（dev-only 取证载体；不进默认 build 生产路径，同 sceneHarness 口径）
 *
 * 目的：用户实测问题 2/3 的真实浏览器验证——
 *   问题2（双链可点击跳转）：真实 FilePreview + 真实 MarkdownRenderer 渲染真实仓内
 *     md（含 doc_id 形态双链），点击 → resolveWikiTarget 经投影 id_to_path 反查 →
 *     真实 openFile 建页签（网络层由探针脚本短路 _local 端点喂真实磁盘文件，
 *     渲染/解析/投影/跳转链全部真实生产代码）；
 *   问题3（单块渲染）：复刻 FiveSpaceLayout markdown_preview 分支的装配形态
 *     （relative 容器 + FilePreview 全宽 + BacklinksPanel absolute 浮层），
 *     Playwright 截图 + 几何断言证明正文单块、反链入口为浮层。
 *
 * 用法：npm run dev 后访问 /wikilink-probe.html?path=<仓库相对md路径>
 */

/* eslint-disable react-refresh/only-export-components -- dev-only 探针页：入口自包含组件与挂载逻辑，不导出、不进生产 build（NF-2 入库清零口径） */
import '@/index.css'
import { StrictMode, Suspense, lazy, useEffect } from 'react'
import { createRoot } from 'react-dom/client'
import { BacklinksPanel } from '@/components/shared/markdown/BacklinksPanel'
import { cn } from '@/lib/utils'
import { openFile } from '@/services/fileOpener'
import { getFileEditorData } from '@/stores/fileEditorRegistry'
import { useLayoutModeStore } from '@/stores/layoutModeStore'

const FilePreview = lazy(() =>
  import('@/components/workspace/FilePreview').then((m) => ({ default: m.FilePreview })),
)

const PROBE_PATH =
  new URLSearchParams(location.search).get('path') ??
  'docs/working/1776929e8f2c_审查分片S11_报告.md'

/** StrictMode 双触发守卫（模块级；见 Probe 内 useEffect 注释） */
let probeOpened = false

function Probe() {
  const tabs = useLayoutModeStore((s) => s.workspaceTabs)
  const setActiveTab = useLayoutModeStore((s) => s.setActiveTab)
  const active = tabs.find((t) => t.isActive && t.moduleId === '__file_editor__')
  const data = active ? getFileEditorData(active.id) : undefined

  useEffect(() => {
    // StrictMode dev 双触发守卫：mount 两次 effect 并发两次 openFile，check-then-act
    // 竞态产出同 id 重复页签（探针噪音，非生产路径——生产 openFile 由点击触发）
    if (probeOpened) return
    probeOpened = true
    void openFile(PROBE_PATH)
  }, [])

  return (
    <div className="flex h-full flex-col h-screen">
      {/* 页签条：点击双链后这里出现新页签（跳转的可见证据） */}
      <div className="border-border flex gap-1 border-b px-2 py-1" data-testid="probe-tabbar">
        {tabs.map((t) => (
          <button
            key={t.id}
            type="button"
            data-testid="probe-tab"
            data-active={t.isActive || undefined}
            onClick={() => setActiveTab(t.id)}
            className={cn(
              'rounded px-2 py-0.5 text-xs',
              t.isActive ? 'bg-muted text-foreground font-medium' : 'text-muted-foreground',
            )}
          >
            {t.icon ?? ''} {t.title}
          </button>
        ))}
      </div>
      {/* 装配形态与 FiveSpaceLayout markdown_preview 分支同构：relative 容器 +
          FilePreview 全宽 + BacklinksPanel absolute 浮层（单块渲染） */}
      <div className="relative min-h-0 flex-1" data-testid="probe-assembly">
        <Suspense fallback={<div className="text-muted-foreground p-4">组件加载中…</div>}>
          {data && active ? (
            <FilePreview
              key={active.id}
              filePath={data.filePath}
              content={data.content}
              size={data.size}
              containerTaskId={data.containerTaskId}
            />
          ) : (
            <div className="text-muted-foreground p-4">正文加载中…</div>
          )}
        </Suspense>
        {data && (
          <BacklinksPanel filePath={data.filePath} className="absolute right-3 top-12 z-10" />
        )}
      </div>
    </div>
  )
}

// 探针断言钩子（dev-only；Playwright 侧读取页签/编辑器注册的真实状态）
declare global {
  interface Window {
    __probe?: {
      tabs: () => { id: string; title: string; moduleId: string; isActive: boolean }[]
      editorFilePaths: () => string[]
    }
  }
}
window.__probe = {
  tabs: () =>
    useLayoutModeStore.getState().workspaceTabs.map((t) => ({
      id: t.id,
      title: t.title,
      moduleId: t.moduleId,
      isActive: t.isActive,
    })),
  editorFilePaths: () =>
    useLayoutModeStore
      .getState()
      .workspaceTabs.filter((t) => t.moduleId === '__file_editor__')
      .map((t) => getFileEditorData(t.id)?.filePath ?? ''),
}

const rootEl = document.getElementById('root')
  if (!rootEl) throw new Error('probe: #root 不存在')
  createRoot(rootEl).render(
  <StrictMode>
    <Probe />
  </StrictMode>,
)
