/** @feature FP-0.2.四 前端Schema（任务现场） @vision V6 可即用 @ci frontend-test */
/**
 * 任务现场终端实例展开——「完整命令 + 对应日志输出」行为测试（TDD 红→绿）
 *
 * 用户原话：「点开命令位置都看不出他的一句是是什么样的，你展开应该要看到它的
 * 命令以及它对应的日志输出啊」。
 *
 * 理想行为（对照成熟工具卡范式：Codex/Claude Code 的命令卡=命令头+输出体+状态）：
 * - R1 已结束命令：展开区终端块含**完整命令原文**（不 60 字截断）+ stdout + 退出码
 * - R2 运行中命令：终端块标记 running（进行中状态可见，不伪装终态）
 * - R3 运行中且暂无 stdout：渲染明确状态行（「暂无输出」），不留空白
 * - R4 已结束但无输出（如 touch）：同样给明确空态而非空白
 * - R5 实例运行窗口集成：点开首条默认展开，完整命令与日志在文档中可见
 *
 * 数据形状取自 bash 插件 output_schema（plugin.json）：
 * { status, handle, output, exit_code, elapsed, ... }——非虚构字段族。
 */
import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { DetailBlock } from '@/components/chat/ActivityBlockViews'
import { buildSceneDetailBlocks } from '@/components/workspace/taskScene/sceneDetails'
import { SceneInstanceDetail } from '@/components/workspace/taskScene/SceneInstanceDetail'
import type { SceneActivity } from '@/components/workspace/taskScene/sceneActivities'
import type { SceneInstance } from '@/components/workspace/taskScene/sceneInstances'
import type { ActivityDetailBlock } from '@/types/activity'

/** 超过 60 字截断阈值的真实长命令（带链接操作，验证换行展示不截断） */
const LONG_CMD =
  'cd frontend && npm ci --prefer-offline && npx tsc --noEmit && npm run test -- --run src/components/workspace/taskScene && echo SCENE_EXPAND_OK_MARKER'

/** bash 插件真实完成态结果形状（output_schema 字段族） */
const DONE_RESULT_DATA = {
  status: 'completed',
  handle: 'bs2.test-handle',
  output: 'vite v5 building...\nSCENE_EXPAND_OK_MARKER\n',
  exit_code: 0,
  elapsed: 12.3,
}

function activity(
  overrides: Partial<SceneActivity> & Pick<SceneActivity, 'state'>,
): SceneActivity {
  return {
    callId: 'call-1',
    toolName: 'bash',
    args: { command: LONG_CMD, working_dir: '/workspace' },
    category: 'terminal',
    summary: '执行 Shell 命令',
    messageId: 'm1',
    ...overrides,
  }
}

const doneActivity = activity({
  state: 'done',
  resultData: DONE_RESULT_DATA,
  durationMs: 12300,
})

const runningActivity = activity({ state: 'calling' })

function terminalBlockOf(blocks: ReturnType<typeof buildSceneDetailBlocks>) {
  return blocks.find((b) => b.contentType === 'terminal')?.terminal
}

describe('任务现场终端实例展开（命令+日志可见）', () => {
  it('R1 已结束命令：终端块含完整命令原文 + stdout + 退出码（不截断不省略）', () => {
    const blocks = buildSceneDetailBlocks(doneActivity)
    const terminal = terminalBlockOf(blocks)
    expect(terminal).toBeDefined()
    expect(terminal!.command).toBe(LONG_CMD)
    expect(terminal!.output).toContain('SCENE_EXPAND_OK_MARKER')
    expect(terminal!.exitCode).toBe(0)
  })

  it('R2 运行中命令：终端块标记 running（进行中状态可见，不伪装终态）', () => {
    const blocks = buildSceneDetailBlocks(runningActivity)
    const terminal = terminalBlockOf(blocks)
    expect(terminal).toBeDefined()
    expect(terminal!.command).toBe(LONG_CMD)
    expect(terminal!.running).toBe(true)
  })

  it('R3 运行中且暂无 stdout：渲染明确状态行，不留空白', () => {
    const block: ActivityDetailBlock = {
      label: LONG_CMD,
      content: '',
      contentType: 'terminal',
      terminal: { command: LONG_CMD, output: '', running: true },
    }
    render(<DetailBlock block={block} />)
    const emptyState = screen.getByTestId('terminal-empty-state')
    expect(emptyState.textContent).toMatch(/暂无输出/)
  })

  it('R4 已结束但无输出（如 touch）：同样给明确空态而非空白', () => {
    const block: ActivityDetailBlock = {
      label: 'touch /tmp/x',
      content: '',
      contentType: 'terminal',
      terminal: { command: 'touch /tmp/x', output: '', exitCode: 0, running: false },
    }
    render(<DetailBlock block={block} />)
    const emptyState = screen.getByTestId('terminal-empty-state')
    expect(emptyState.textContent).toMatch(/无输出/)
  })

  it('R5 实例运行窗口集成：点开首条默认展开，完整命令与日志在文档中可见', () => {
    const instance: SceneInstance = {
      key: 'terminal',
      category: 'terminal',
      label: '命令',
      focus: '',
      live: false,
      current: doneActivity.summary,
      activities: [doneActivity],
      inflightCount: 0,
      screenshots: [],
    }
    render(<SceneInstanceDetail instance={instance} onClose={() => {}} />)
    const detail = screen.getByTestId('scene-instance-detail')
    expect(detail.textContent).toContain(LONG_CMD)
    expect(detail.textContent).toContain('SCENE_EXPAND_OK_MARKER')
  })
})
