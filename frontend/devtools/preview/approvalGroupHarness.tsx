/**
 * approvalGroupHarness — 审批分组列表取证夹具（dev-only 截图载体；不进生产路径，
 * 与 sceneHarness 同款豁免：独立 html 入口，默认 build 单入口不含本页）
 *
 * 真实组件链路（零生产代码改动）：
 *   SchemaFullscreenHost（生产宿主，declarations 缺省读 contributionRegistry）
 *   ← contributionRegistry 灌 approval 插件 ui_schema（plugins/shared/approval/plugin.json 同款声明）
 *   ← useApprovalQueue 挂载首拉 inbox（HTTP 由截图脚本 route 拦截注入 fixture）
 *   ← ApprovalGroupList 三层分组渲染（会话标题/管道标题走 interactionOrigin 生产解析链，
 *     真值由 queryClient 缓存播种——与 SchemaComponentsCoverage r-origin 用例同法）
 *
 * 入口态：useUIStore.setApprovalListOpen(true)——模拟用户点「审批列表」按钮后的
 * 主动打开形态（本次修复新增入口；队列空也能开，此处 inbox 有存量直接渲染条目）。
 */

import '@/index.css'
import { QueryClientProvider } from '@tanstack/react-query'
import { createRoot } from 'react-dom/client'
import { SchemaFullscreenHost } from '@/components/schema/SchemaFullscreenHost'
import { queryClient } from '@/services/query/queryClient'
import { queryKeys } from '@/services/query/queryKeys'
import { contributionRegistry } from '@/services/schema/ContributionRegistry'
import { initializeWidgets } from '@/services/schema/registerWidgets'
import { useUIStore } from '@/stores/uiStore'

// ── 标题真值播种（interactionOrigin 解析链读缓存：会话标题 + 管道标题）──
queryClient.setQueryData(queryKeys.sessions, [
  { id: 'sess-deploy', title: '部署会话' },
  { id: 'sess-monitor', title: '监控会话' },
])
queryClient.setQueryData(queryKeys.pipelineStates, {
  'pipe-data-1': { state: { title: '数据管道任务' } },
  'pipe-mon-1': { state: { title: '监控代理任务' } },
})

// ── approval 插件 ui_schema 声明装载（生产经 GrowthLoop 从内核拉，夹具直接灌同款）──
initializeWidgets()
contributionRegistry.loadFromSchema({
  agents: [],
  plugin_configs: [],
  plugin_contributes: [
    {
      plugin_id: 'approval_service',
      ui_schema: {
        widgets: [
          {
            id: 'approval_panel',
            type: 'review_document',
            space: 'fullscreen',
            trigger: 'on_event:approval.created',
            props: { diff_view: true, annotation: true },
          },
        ],
      },
    },
  ],
})

// ── 入口态打开（本次修复：主动入口，不依赖审批卡在场）──
useUIStore.getState().setApprovalListOpen(true)

const rootEl = document.getElementById('root')
if (!rootEl) throw new Error('approvalGroupHarness: #root 不存在')
createRoot(rootEl).render(
  <QueryClientProvider client={queryClient}>
    <SchemaFullscreenHost />
  </QueryClientProvider>,
)
