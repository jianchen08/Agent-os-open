/**
 * 外链/相对 URL 零变化差分探针（dev-only 取证载体；不进生产 build，同 sceneHarness 口径）
 *
 * 目的：为「外链行为零变化」提供**浏览器级差分证据**，而非只读代码：
 *   - pane-current  = 现役 MarkdownRenderer（含 remark-obsidian + components.a 组合覆写）
 *   - pane-baseline = 改动前基线渲染器（裸 Streamdown，无 wikilink 插件、无 components 覆写；
 *                     props 与 git show 6d9f503676^:MarkdownRenderer.tsx 逐字一致）
 * 同一页面、同一份 markdown、同一浏览器上下文 → 直接比对两栏中
 * 外链/相对 URL 的渲染 DOM（标签名/属性/可见文本），差异即「行为变化」。
 *
 * 用法：npm run dev 后访问 /wikilink-diff-probe.html，markdown 由 window.__DIFF_MD__ 注入。
 * 验证脚本：docs/working/{{task_id}}_双链P1_验证脚本.mjs（补充场景 B）。
 */

/* eslint-disable react-refresh/only-export-components -- dev-only 探针页：入口自包含组件与挂载逻辑，不导出、不进生产 build */
import '@/index.css'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { Streamdown } from 'streamdown'
import { MarkdownRenderer } from '@/components/shared/markdown/MarkdownRenderer'

declare global {
  interface Window {
    __DIFF_MD__?: string
  }
}

function DiffProbe() {
  const md = window.__DIFF_MD__ ?? ''
  return (
    <div className="flex h-screen flex-col gap-4 p-4">
      <section data-testid="pane-current" className="flex-1 overflow-auto">
        <h2 className="text-xs font-bold">pane-current（现役 MarkdownRenderer）</h2>
        <MarkdownRenderer content={md} />
      </section>
      <section data-testid="pane-baseline" className="flex-1 overflow-auto">
        <h2 className="text-xs font-bold">pane-baseline（改动前裸 Streamdown）</h2>
        <Streamdown
          mode="static"
          parseIncompleteMarkdown={true}
          codeBlockMaxHeight={0}
          tableMaxHeight={0}
        >
          {md}
        </Streamdown>
      </section>
    </div>
  )
}

const rootEl = document.getElementById('root')
if (!rootEl) throw new Error('diff probe: #root 不存在')
createRoot(rootEl).render(
  <StrictMode>
    <DiffProbe />
  </StrictMode>,
)
