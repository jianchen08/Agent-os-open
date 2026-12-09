/**
 * 组件取证夹具（dev-only 取证与门禁载体；不进生产路径——默认 build 单入口不含本页）
 *
 * 真实组件 + 生产纯函数 + fixture 数据在真实 Chromium 渲染：
 *   P. TaskScenePanel 全面板（布局几何门禁载体，双挂载：480×560 页签同构 +
   *       480×400 紧凑守卫——高度维度预算竞争档，R2 审查残留 B 盲区封堵）
 *   A. 实例看板 + 实例运行窗口（点击路由）
 *   B. 产物区（合并后的单条目 / 文件名 / 打开入口）
 *   C. 消息流工具卡片（打开路由）
 *   D. 最新 AI 气泡状态行（执行中 + 现场入口 + 预览）
 *
 * 数据侧全部走生产真值：`extractSceneActivities`（tool_call part → 活动）、
 * `buildSceneInstances`、`buildFileChanges` 都是生产纯函数，未在夹具里重写。
 * 「打开文件」的全局回调换成可视化记录器（真实环境是 openFile → 查看器页签；
 * 取流需内核，属环境缺失非代码缺失）。
 *
 * 布局门禁桥接：window.__sceneLayoutGate.{collect,find} 供
 * e2e/specs/scene_layout.spec.ts 在浏览器侧执行几何判定（判定实现 =
 * sceneLayoutChecker.ts，规则面由 vitest 单测锁定）。
 *
 * P 段的高度约束复现真实挂载链：workspace 页签内容层
 * `min-h-0 flex-1 overflow-hidden` + 激活页签 `h-full`
 * （components/layout/WorkspacePanel.tsx）——面板被硬约束在 560px 内，
 * 这是「展开活动历史 → 压缩产物区 → 内容溢出重叠」的触发条件。
 */

/* eslint-disable react-refresh/only-export-components, no-restricted-syntax -- HACK: dev-only 取证夹具页（存量段内联样式承载取证视觉锚定，不进生产路径）：
   入口经 createRoot 直挂 root、文件无导出，fast-refresh 不适用（.html 直载页非热更目标） */
import '@/index.css'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { StrictMode, useState } from 'react'
import { createRoot } from 'react-dom/client'
import ActivityCard from '@/components/chat/ActivityCard'
import { TaskSceneStatusRow } from '@/components/chat/TaskSceneStatusRow'
import { TriggersCardList } from '@/components/schema/widgets/TriggersCardList'
import { extractSceneActivities } from '@/components/workspace/taskScene/sceneActivities'
import { isScreenshotActivity } from '@/components/workspace/taskScene/sceneImageSource'
import { SceneInstanceBoard } from '@/components/workspace/taskScene/SceneInstanceBoard'
import { SceneInstanceDetail } from '@/components/workspace/taskScene/SceneInstanceDetail'
import { buildSceneInstances } from '@/components/workspace/taskScene/sceneInstances'
import { TaskSceneArtifacts } from '@/components/workspace/taskScene/TaskSceneArtifacts'
import { TaskScenePanel } from '@/components/workspace/taskScene/TaskScenePanel'
import { TRIGGER_SETUP_TOOL_ENDPOINTS } from '@/services/api/endpoints.generated'
import { describeOpenTarget } from '@/services/fileOpener'
import { contributionRegistry } from '@/services/schema/ContributionRegistry'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { registerGlobalOpenFileCallback } from '@/utils/toolCardRegistry'
import { collectSceneRows, countSceneRows, findVerticalOverlaps, type BoxRect } from './sceneLayoutChecker'
import type { SceneInstance } from '@/components/workspace/taskScene/sceneInstances'
import type { ActivityData } from '@/types/activity'
import type { Message } from '@/types/models'

const TASK_ID = `harness-${Math.random().toString(36).slice(2, 10)}`

// 触发器取证段：注册创建表单声明（字段=plugin.json triggers_create 生产契约副本；
// 管道选项端点由 playwright 请求拦截注入 fixture）
contributionRegistry.registerPresetWidgets([
  {
    id: 'triggers_create',
    type: 'form',
    space: 'triggers',
    order: 20,
    props: {
      title: '创建触发器',
      eventName: 'trigger_setup_tool.created',
      successText: '触发器已创建，列表已刷新',
      endpoint: TRIGGER_SETUP_TOOL_ENDPOINTS.trigger_list,
      submitLabel: '创建',
      fields: [
        { name: 'pipeline_id', type: 'select', label: '目标管道', datasourceUri: TRIGGER_SETUP_TOOL_ENDPOINTS.trigger_pipelines, description: '触发时向该管道注入消息' },
        { name: 'trigger_type', type: 'select', label: '类型', required: true, options: [
          { label: '延迟（指定秒数后）', value: 'delay' },
          { label: '定时（指定时间点）', value: 'schedule' },
          { label: '周期（按间隔重复）', value: 'interval' },
          { label: '事件（监听域事件）', value: 'event' },
          { label: '条件（表达式为真）', value: 'condition' },
        ] },
        { name: 'message', type: 'textarea', label: '触发消息', required: true, description: '触发时注入目标管道的消息内容' },
        { name: 'name', type: 'input', label: '名称', description: '可选，便于识别' },
        { name: 'delay_seconds', type: 'number', label: '延迟秒数', min: 1, max: 86400, requiredWhen: { field: 'trigger_type', equals: 'delay' } },
        { name: 'schedule_time', type: 'input', label: '定时时间', placeholder: '2026-08-27T15:00:00', requiredWhen: { field: 'trigger_type', equals: 'schedule' } },
        { name: 'interval', type: 'input', label: '周期间隔', placeholder: '30s / 5m / 1h / 1d', requiredWhen: { field: 'trigger_type', equals: 'interval' } },
        { name: 'event_type', type: 'input', label: '监听事件', placeholder: 'task_completed', requiredWhen: { field: 'trigger_type', equals: 'event' } },
        { name: 'condition', type: 'input', label: '条件表达式', placeholder: "task.status == 'completed'", requiredWhen: { field: 'trigger_type', equals: 'condition' } },
        { name: 'max_count', type: 'number', label: '最大触发次数', min: 0 },
        { name: 'max_time', type: 'input', label: '最长运行时间', placeholder: '30m / 2h / 3d' },
      ],
    },
  },
])

function message(id: string, parts: Array<Record<string, unknown>>): Message {
  return {
    id,
    role: 'assistant',
    content: '',
    timestamp: new Date(Date.now() - 3000).toISOString(),
    parts: parts.map((p) => ({ type: 'tool_call', ...p })),
  } as unknown as Message
}

/**
 * 现场 fixture：运行中的终端（12 条 bash，1 在途）+ 运行中的浏览器 + 14 个产物文件
 * （md / py / png / md ×4 + 修复类任务典型 ×10；png 无正文不进变更列表，变更行=13）。13 条变更行覆盖审查 R1 实证的
 * 假绿盲区（shrink-0 无泄压口时 N≥12 变更行即产物区越界 +317.5px、历史入口不可点、
 * 门禁却绿）——可达性断言（产物区不越面板底 + 历史入口可点）在高压数据下跑。
 * 行数设计满足门禁下限：折叠态 ≈17 条目（2 卡 + 汇总条 + 13 变更行 + 历史头）、
 * 展开态 ≈31（+ 筛选条 + 3 组头 + 10 历史行）。
 */
const MESSAGES: Message[] = [
  message('m1', [
    {
      callId: 'call-bash-1',
      name: 'bash',
      args: { command: 'npm run dev -- --port 5173' },
      state: 'streaming',
      result: { output: 'VITE v5.4.0  ready in 412 ms', exit_code: 0 },
      resultData: { output: 'VITE v5.4.0  ready in 412 ms', exit_code: 0 },
      durationMs: 2400,
    },
    {
      callId: 'call-bash-2',
      name: 'bash',
      args: { command: 'npm test -- --run' },
      state: 'done',
      result: { output: 'Tests  42 passed (42)', exit_code: 0 },
      resultData: { output: 'Tests  42 passed (42)', exit_code: 0 },
      durationMs: 8600,
    },
    {
      callId: 'call-bash-3',
      name: 'bash',
      args: { command: 'git add frontend/src && git commit -m "fix(scene): 布局"' },
      state: 'done',
      result: { output: '[dev/0.2 3f2a] fix(scene): 布局', exit_code: 0 },
      resultData: { output: '[dev/0.2 3f2a] fix(scene): 布局', exit_code: 0 },
      durationMs: 1500,
    },
    {
      callId: 'call-bash-4',
      name: 'bash',
      args: { command: 'python scripts/run_gates.py --filter frontend-e2e-smoke' },
      state: 'done',
      result: { output: 'gate frontend-e2e-smoke: PASS', exit_code: 0 },
      resultData: { output: 'gate frontend-e2e-smoke: PASS', exit_code: 0 },
      durationMs: 24000,
    },
    {
      callId: 'call-bash-5',
      name: 'bash',
      args: { command: 'npx playwright test e2e/specs/scene_layout.spec.ts' },
      state: 'done',
      result: { output: '3 passed (8.2s)', exit_code: 0 },
      resultData: { output: '3 passed (8.2s)', exit_code: 0 },
      durationMs: 8200,
    },
    {
      callId: 'call-bash-6',
      name: 'bash',
      args: { command: 'cargo test -p agentos-kernel --quiet' },
      state: 'done',
      result: { output: 'test result: ok. 118 passed', exit_code: 0 },
      resultData: { output: 'test result: ok. 118 passed', exit_code: 0 },
      durationMs: 41000,
    },
    {
      callId: 'call-bash-7',
      name: 'bash',
      args: { command: 'uv sync --project plugins/shared/evaluation' },
      state: 'done',
      result: { output: 'Resolved 32 packages', exit_code: 0 },
      resultData: { output: 'Resolved 32 packages', exit_code: 0 },
      durationMs: 6300,
    },
    {
      callId: 'call-bash-8',
      name: 'bash',
      args: { command: 'python scripts/kernel_db_query.py "SELECT count(*) FROM tasks"' },
      state: 'done',
      result: { output: 'count=47', exit_code: 0 },
      resultData: { output: 'count=47', exit_code: 0 },
      durationMs: 900,
    },
    {
      callId: 'call-bash-9',
      name: 'bash',
      args: { command: 'npm run typecheck' },
      state: 'done',
      result: { output: 'tsc -b: 0 errors', exit_code: 0 },
      resultData: { output: 'tsc -b: 0 errors', exit_code: 0 },
      durationMs: 12500,
    },
    {
      callId: 'call-bash-10',
      name: 'bash',
      args: { command: 'npx eslint src/__preview__ --max-warnings 0' },
      state: 'done',
      result: { output: 'clean', exit_code: 0 },
      resultData: { output: 'clean', exit_code: 0 },
      durationMs: 4300,
    },
    {
      callId: 'call-bash-11',
      name: 'bash',
      args: { command: 'git status --short | head -20' },
      state: 'done',
      result: { output: ' M frontend/src/... (8 files)', exit_code: 0 },
      resultData: { output: ' M frontend/src/... (8 files)', exit_code: 0 },
      durationMs: 400,
    },
    {
      callId: 'call-bash-12',
      name: 'bash',
      args: { command: 'tar czf pack.tar.gz dist/ && ls -la pack.tar.gz' },
      state: 'done',
      result: { output: '-rw-r--r-- 4.2M pack.tar.gz', exit_code: 0 },
      resultData: { output: '-rw-r--r-- 4.2M pack.tar.gz', exit_code: 0 },
      durationMs: 2100,
    },
    {
      callId: 'call-browser-1',
      name: 'browser_navigate',
      args: { url: 'http://localhost:5173/' },
      state: 'streaming',
      result: {},
      resultData: {},
      durationMs: 1200,
    },
  ]),
  message('m2', [
    {
      callId: 'call-md',
      name: 'file_write',
      args: { path: 'docs/方案说明.md' },
      state: 'done',
      result: { file: 'docs/方案说明.md', added: 4, removed: 0, size: 64 },
      resultData: {
        file: 'docs/方案说明.md',
        added: 4,
        removed: 0,
        size: 64,
        old_content: '',
        new_content: '# 方案\n\n- 产物区合并\n- 未命名修复\n',
      },
      durationMs: 800,
    },
    {
      callId: 'call-py',
      name: 'file_write',
      args: { path: 'src/auth/login.py' },
      state: 'done',
      result: { file: 'src/auth/login.py', added: 2, removed: 1, size: 132 },
      resultData: {
        file: 'src/auth/login.py',
        added: 2,
        removed: 1,
        size: 132,
        old_content: 'def login():\n    pass\n',
        new_content: 'def login(user, pwd):\n    return user == "admin"\n',
      },
      durationMs: 700,
    },
    {
      callId: 'call-png',
      name: 'file_write',
      args: { path: 'assets/screenshot.png' },
      state: 'done',
      result: { file: 'assets/screenshot.png', size: 20480 },
      resultData: { file: 'assets/screenshot.png', size: 20480 },
      durationMs: 600,
    },
    {
      callId: 'call-readme',
      name: 'file_write',
      args: { path: 'docs/working/布局门禁说明.md' },
      state: 'done',
      result: { file: 'docs/working/布局门禁说明.md', added: 6, removed: 0, size: 210 },
      resultData: {
        file: 'docs/working/布局门禁说明.md',
        added: 6,
        removed: 0,
        size: 210,
        old_content: '',
        new_content: '# 布局门禁\n\n- 几何断言\n- 两态覆盖\n',
      },
      durationMs: 300,
    },
    {
      callId: 'call-fix-1',
      name: 'file_write',
      args: { path: 'src/components/TaskPanel.tsx' },
      state: 'done',
      result: { file: 'src/components/TaskPanel.tsx', added: 5, removed: 2, size: 512 },
      resultData: {
        file: 'src/components/TaskPanel.tsx',
        added: 5,
        removed: 2,
        size: 512,
        old_content: '',
        new_content: '- touched src/components/TaskPanel.tsx\n- 泄压口修复落盘\n',
      },
      durationMs: 450,
    },
    {
      callId: 'call-fix-2',
      name: 'file_write',
      args: { path: 'src/utils/layout.ts' },
      state: 'done',
      result: { file: 'src/utils/layout.ts', added: 12, removed: 3, size: 384 },
      resultData: {
        file: 'src/utils/layout.ts',
        added: 12,
        removed: 3,
        size: 384,
        old_content: '',
        new_content: '- touched src/utils/layout.ts\n- 泄压口修复落盘\n',
      },
      durationMs: 380,
    },
    {
      callId: 'call-fix-3',
      name: 'file_write',
      args: { path: 'config/agents/main/agentos.yaml' },
      state: 'done',
      result: { file: 'config/agents/main/agentos.yaml', added: 2, removed: 0, size: 156 },
      resultData: {
        file: 'config/agents/main/agentos.yaml',
        added: 2,
        removed: 0,
        size: 156,
        old_content: '',
        new_content: '- touched config/agents/main/agentos.yaml\n- 泄压口修复落盘\n',
      },
      durationMs: 290,
    },
    {
      callId: 'call-fix-4',
      name: 'file_write',
      args: { path: 'tests/test_layout.py' },
      state: 'done',
      result: { file: 'tests/test_layout.py', added: 18, removed: 0, size: 640 },
      resultData: {
        file: 'tests/test_layout.py',
        added: 18,
        removed: 0,
        size: 640,
        old_content: '',
        new_content: '- touched tests/test_layout.py\n- 泄压口修复落盘\n',
      },
      durationMs: 520,
    },
    {
      callId: 'call-fix-5',
      name: 'file_write',
      args: { path: 'scripts/run_gates.py' },
      state: 'done',
      result: { file: 'scripts/run_gates.py', added: 4, removed: 2, size: 1024 },
      resultData: {
        file: 'scripts/run_gates.py',
        added: 4,
        removed: 2,
        size: 1024,
        old_content: '',
        new_content: '- touched scripts/run_gates.py\n- 泄压口修复落盘\n',
      },
      durationMs: 610,
    },
    {
      callId: 'call-fix-6',
      name: 'file_write',
      args: { path: '.github/workflows/ci.yml' },
      state: 'done',
      result: { file: '.github/workflows/ci.yml', added: 3, removed: 1, size: 288 },
      resultData: {
        file: '.github/workflows/ci.yml',
        added: 3,
        removed: 1,
        size: 288,
        old_content: '',
        new_content: '- touched .github/workflows/ci.yml\n- 泄压口修复落盘\n',
      },
      durationMs: 340,
    },
    {
      callId: 'call-fix-7',
      name: 'file_write',
      args: { path: 'docs/working/修复台账.md' },
      state: 'done',
      result: { file: 'docs/working/修复台账.md', added: 9, removed: 1, size: 470 },
      resultData: {
        file: 'docs/working/修复台账.md',
        added: 9,
        removed: 1,
        size: 470,
        old_content: '',
        new_content: '- touched docs/working/修复台账.md\n- 泄压口修复落盘\n',
      },
      durationMs: 260,
    },
    {
      callId: 'call-fix-8',
      name: 'file_write',
      args: { path: 'package.json' },
      state: 'done',
      result: { file: 'package.json', added: 2, removed: 1, size: 96 },
      resultData: {
        file: 'package.json',
        added: 2,
        removed: 1,
        size: 96,
        old_content: '',
        new_content: '- touched package.json\n- 泄压口修复落盘\n',
      },
      durationMs: 210,
    },
    {
      callId: 'call-fix-9',
      name: 'file_write',
      args: { path: 'e2e/specs/reachability.spec.ts' },
      state: 'done',
      result: { file: 'e2e/specs/reachability.spec.ts', added: 14, removed: 0, size: 560 },
      resultData: {
        file: 'e2e/specs/reachability.spec.ts',
        added: 14,
        removed: 0,
        size: 560,
        old_content: '',
        new_content: '- touched e2e/specs/reachability.spec.ts\n- 泄压口修复落盘\n',
      },
      durationMs: 480,
    },
    {
      callId: 'call-fix-10',
      name: 'file_write',
      args: { path: 'tmp/red_gate_run2.log' },
      state: 'done',
      result: { file: 'tmp/red_gate_run2.log', added: 1, removed: 0, size: 2048 },
      resultData: {
        file: 'tmp/red_gate_run2.log',
        added: 1,
        removed: 0,
        size: 2048,
        old_content: '',
        new_content: '- touched tmp/red_gate_run2.log\n- 泄压口修复落盘\n',
      },
      durationMs: 180,
    },
  ]),
]

const ACTIVITIES = extractSceneActivities(MESSAGES)

// 状态行预览条目读 pipelineMessageStore（生产同源）。注入须在 persist rehydrate
// 之后仍成立：persist 的 IndexedDB 旧快照会在模块级注入之后异步完成并浅合并
// 覆盖顶层 key（实证：pipelines 元数据残留、messagesByPipeline 被清）——故
// ①taskId 运行时随机化（旧快照无此 key，合并保留注入）；②hydration 完成回调
// 里再注入一次（双保险，onFinishHydration 在已 hydration 时仍会注册但可能不再
// 触发，故直接判断 hasHydrated 即时注入）。
function injectFixtureMessages(): void {
  usePipelineMessageStore.setState({
    messagesByPipeline: { [TASK_ID]: MESSAGES },
    pipelines: { [TASK_ID]: { status: 'running' } },
  } as never)
}
injectFixtureMessages()
const persistApi = (
  usePipelineMessageStore as unknown as {
    persist: {
      hasHydrated: () => boolean
      onFinishHydration: (cb: () => void) => () => void
    }
  }
).persist
if (persistApi.hasHydrated()) injectFixtureMessages()
else persistApi.onFinishHydration(injectFixtureMessages)
;(window as unknown as { __store?: unknown }).__store = usePipelineMessageStore
const INSTANCES = buildSceneInstances(ACTIVITIES, {
  pipelineRunning: true,
  isScreenshot: isScreenshotActivity,
})

/* ── 布局门禁桥接（spec 在浏览器侧调用） ── */
;(window as unknown as { __sceneLayoutGate?: unknown }).__sceneLayoutGate = {
  collect: (root: Element): BoxRect[] => collectSceneRows(root),
  count: (root: Element): number => countSceneRows(root),
  find: (rects: readonly BoxRect[]) => findVerticalOverlaps(rects),
}

/* ── 打开记录器 ── */
const openLog: string[] = []
function logHtml(): string {
  const rows =
    openLog.length === 0
      ? '<span style="color:hsl(var(--muted-foreground))">（尚未点击）</span>'
      : openLog.map((l) => `<div><code>${l}</code></div>`).join('')
  return (
    '<div style="font:12px/1.7 system-ui;padding:8px 12px;border-top:1px solid hsl(var(--border));background:hsl(var(--card))">' +
    '<b>统一打开入口调用记录</b>（describeOpenTarget 判定结果）' +
    rows +
    '</div>'
  )
}
function push(line: string): void {
  openLog.push(line)
  const box = document.getElementById('open-log')
  if (box) box.innerHTML = logHtml()
}
registerGlobalOpenFileCallback((filePath: string, cid?: string) => {
  const t = describeOpenTarget(filePath)
  push(`${filePath} → ${t.viewerLabel} [${t.viewerId} / widget=${t.widget} / source=${t.source}]${cid ? ` · cid=${cid}` : ''}`)
})

/**
 * P：TaskScenePanel 全面板（布局门禁载体）
 *
 * 页签同构约束：外层 480×560 overflow-hidden（= workspace 列宽档 + 页签内容层
 * overflow-hidden），内层 h-full（= WorkspacePanel 激活页签包裹层），面板根
 * h-full 生效——与真实挂载几何一致。
 */
function PanelMount(): React.ReactElement {
  return (
    <div className="p-3" data-testid="panel-mount-area">
      <div className="text-muted-foreground mb-1.5 text-xs">
        任务现场面板（真实 TaskScenePanel · 页签同构高度约束 480×560 · 布局门禁载体）
      </div>
      <div
        data-testid="scene-tab-mount"
        className="border-border bg-background h-[560px] w-[480px] overflow-hidden border"
      >
        <div className="h-full">
          <TaskScenePanel taskId={TASK_ID} title="布局门禁样本任务" />
        </div>
      </div>
    </div>
  )
}

/**
 * P2：紧凑挂载（480×400）——高度维度回归守卫
 *
 * R2 审查残留 B 实证：门禁只跑固定 560px 挂载时，预算竞争的另一档高度
 * 完全不可见（≤310px 曾出现新重叠而门禁绿）。本挂载以 400px 跑同一面板：
 * 折叠/展开两态断言无重叠、不越界、入口可点（不含内容可见性下限——
 * 400px 档预算不足以承诺时间线 4 行可见；展开态产物区可能被历史保底
 * 压缩至裁切，属有意的空间让渡：无重叠、无可见溢出、入口可用）。
 */
function PanelMountCompact(): React.ReactElement {
  return (
    <div className="p-3" data-testid="panel-mount-area-compact">
      <div className="text-muted-foreground mb-1.5 text-xs">
        任务现场面板（紧凑档 480×400 · 高度维度回归守卫）
      </div>
      <div
        data-testid="scene-tab-mount-compact"
        className="border-border bg-background h-[400px] w-[480px] overflow-hidden border"
      >
        <div className="h-full">
          <TaskScenePanel taskId={TASK_ID} title="布局门禁样本任务（紧凑档）" />
        </div>
      </div>
    </div>
  )
}

/** T：触发器卡片列表取证段（2026-12-04 卡片化改造）——真实 TriggersCardList + 声明契约副本，
 *  数据面经 playwright 请求拦截注入 fixture；列表配置走组件 props（与 plugin.json
 *  triggers_table 声明同构）。 */
function TriggersSection(): React.ReactElement {
  return (
    <div className="p-3" data-testid="triggers-mount-area">
      <div className="text-muted-foreground mb-1.5 text-xs">
        触发器卡片列表（真实 TriggersCardList · 卡片形态/排序/创建与编辑子页面取证载体）
      </div>
      <div className="border-border bg-background h-[460px] w-[760px] overflow-hidden rounded border p-2">
        <TriggersCardList
          space="triggers"
          title="触发器列表"
          datasourceUri={TRIGGER_SETUP_TOOL_ENDPOINTS.trigger_list}
          watch={[{ event: 'trigger_setup_tool.created', action: 'reload' }]}
          rowActions={[
            { key: 'trigger', label: '触发', url: TRIGGER_SETUP_TOOL_ENDPOINTS.trigger_fire, successText: '已触发' },
            { key: 'enable', label: '启用', url: TRIGGER_SETUP_TOOL_ENDPOINTS.trigger_enable, when: { key: 'status', equals: 'pending' } },
            { key: 'disable', label: '禁用', url: TRIGGER_SETUP_TOOL_ENDPOINTS.trigger_disable, when: { key: 'status', equals: 'active' } },
            { key: 'delete', label: '删除', variant: 'destructive', method: 'DELETE', url: TRIGGER_SETUP_TOOL_ENDPOINTS.trigger_delete, confirm: '确认删除该触发器？' },
          ]}
        />
      </div>
    </div>
  )
}

/** A+B：实例看板（可点）+ 运行窗口 + 产物区 */
function SceneSection(): React.ReactElement {
  const [openKey, setOpenKey] = useState<string | null>(null)
  const detail: SceneInstance | undefined = openKey
    ? INSTANCES.find((i) => i.key === openKey)
    : undefined
  return (
    <div style={{ background: 'hsl(var(--card))', border: '1px solid hsl(var(--border))', borderRadius: 8 }}>
      <div style={{ padding: '6px 12px', font: '11px system-ui', color: 'hsl(var(--muted-foreground))' }}>
        任务现场分段取证（真实组件：SceneInstanceBoard / SceneInstanceDetail / TaskSceneArtifacts）
      </div>
      <SceneInstanceBoard
        instances={INSTANCES}
        pipelineStatus="running"
        hasPluginPage={() => true}
        onOpenInstance={(inst) => setOpenKey((prev) => (prev === inst.key ? null : inst.key))}
      />
      {detail && (
        <SceneInstanceDetail instance={detail} onClose={() => setOpenKey(null)} />
      )}
      <TaskSceneArtifacts taskId={TASK_ID} activities={ACTIVITIES} />
    </div>
  )
}

/** C：消息流工具卡片 */
function StreamCard(): React.ReactElement {
  const filePath = 'assets/screenshot.png'
  const t = describeOpenTarget(filePath)
  const activity: ActivityData = {
    id: 'card-image-read',
    type: 'tool_call',
    status: 'completed',
    title: '读取 screenshot.png',
    toolName: 'file_read',
    subtitle: filePath,
    filePath,
    durationMs: 320,
    onOpenFile: (p: string) => {
      const target = describeOpenTarget(p)
      push(`${p} → ${target.viewerLabel} [${target.viewerId} / widget=${target.widget} / source=${target.source}]`)
    },
    details: [{ id: 'd1', label: '文件', content: '', contentType: 'file', path: filePath }],
  }
  return (
    <div style={{ padding: 12 }} data-testid="harness-card">
      <div style={{ font: '12px system-ui', color: 'hsl(var(--muted-foreground))', marginBottom: 6 }}>
        消息流工具卡片（file_read 图片）· 打开目标：{t.viewerLabel}
      </div>
      <ActivityCard activity={activity} />
    </div>
  )
}

function Harness(): React.ReactElement {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', minHeight: '100vh', background: 'var(--background)' }}>
      <div style={{ padding: '8px 12px', font: '13px/1.4 system-ui', fontWeight: 600, background: 'hsl(var(--card))', borderBottom: '1px solid hsl(var(--border))' }}>
        AgentOS 组件取证夹具（真实组件 + 生产纯函数 + fixture 数据，dev-only）
      </div>
      <PanelMount />
      <PanelMountCompact />
        <TriggersSection />
      <div style={{ display: 'flex', gap: 12, alignItems: 'flex-start', padding: 12 }}>
        <div style={{ flex: '1 1 0', minWidth: 0 }}>
          <SceneSection />
        </div>
        <div style={{ flex: '0 0 460px' }}>
          <div style={{ background: 'hsl(var(--card))', border: '1px solid hsl(var(--border))', borderRadius: 8 }}>
            <StreamCard />
            <div style={{ padding: 12 }} data-testid="harness-status">
              <div style={{ font: '12px system-ui', color: 'hsl(var(--muted-foreground))', marginBottom: 4 }}>
                最新 AI 气泡下方状态区（TaskSceneStatusRow）
              </div>
              <TaskSceneStatusRow taskId={TASK_ID} />
            </div>
          </div>
        </div>
      </div>
      <div id="open-log" dangerouslySetInnerHTML={{ __html: logHtml() }} />
    </div>
  )
}

const root = document.getElementById('root')
if (!root) throw new Error('root missing')
// 触发器取证段的 FormWidget 消费 useSessionsQuery（react-query 宿主设施）：
// 夹具页补最小 QueryClient，否则首查抛 "No QueryClient set" 炸穿整树
const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
createRoot(root).render(
    <StrictMode>
      <QueryClientProvider client={queryClient}>
        <Harness />
      </QueryClientProvider>
    </StrictMode>,
  )
