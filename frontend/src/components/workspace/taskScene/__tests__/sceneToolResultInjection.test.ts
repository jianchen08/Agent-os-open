/** @feature FP-0.2.四 前端Schema（任务现场） @vision V6 可即用 @ci frontend-test */

/**
 * 冷路径工具结果注入（TDD 红→绿）
 *
 * 数据面事实（本任务 API 实测）：历史消息里工具结果住在独立 role=tool 消息
 * （session.ts buildToolResultMessage 投影：toolCallId/toolResultData/status），
 * assistant 的 tool_call part 只有声明无结果——数据层不合并（session.ts getMessages
 * 注释「合并移到渲染层」）。现场页 extractSceneActivities 直接消费原始消息，
 * 必须按 callId 注入结果，否则历史 bash 行全部 streaming、stdout 永远不可见
 * （用户主诉「日志根本没有展示出来」的冷路径根因）。
 *
 * 理想行为：
 * - T1 冷路径：part 无结果 + tool 消息带结果 → 注入 resultData，state 派生 done
 * - T2 热路径优先：part 已带结果（tool_result 事件写入）→ tool 消息不覆盖
 * - T3 失败结果：tool 消息 status=failed/toolError → state 派生 error，错误可见
 * - T4 无结果消息：part 保持原状（孤儿在途语义不变，不猜终态）
 * - T5 端到端性质：注入后的活动进 buildSceneDetailBlocks → terminal 块带 stdout
 * - T6 冷路径容器坐标（cdf4b2b0c870）：tool 消息带 containerTaskId → 注入到活动
 * - T7 热路径坐标优先：part 已带 containerTaskId → tool 消息不覆盖
 * - T8 端到端性质：截图类活动注入坐标后具备缩略图取流前提（file 源 + 坐标齐备）
 */
import { describe, expect, it } from 'vitest'
import { extractSceneActivities } from '@/components/workspace/taskScene/sceneActivities'
import { buildSceneDetailBlocks } from '@/components/workspace/taskScene/sceneDetails'
import type { MessagePart } from '@/types/messageParts'
import type { Message } from '@/types/models'

let seq = 0

function assistantMsg(parts: MessagePart[]): Message {
  seq += 1
  return {
    id: `a${seq}`,
    sessionId: 's1',
    sequence: seq,
    role: 'assistant',
    content: '',
    timestamp: '2026-11-27T10:00:00Z',
    parts,
  } as Message
}

function bashPart(callId: string, command: string, overrides: Record<string, unknown> = {}): MessagePart {
  return {
    type: 'tool_call',
    callId,
    name: 'bash',
    args: { command },
    state: 'streaming',
    ...overrides,
  } as MessagePart
}

function toolMsg(
  callId: string,
  resultData: Record<string, unknown> | undefined,
  overrides: Record<string, unknown> = {},
): Message {
  seq += 1
  return {
    id: `t${seq}`,
    sessionId: 's1',
    sequence: seq,
    role: 'tool',
    content: typeof resultData?.output === 'string' ? resultData.output : '(result)',
    toolCallId: callId,
    toolName: 'bash',
    ...(resultData !== undefined ? { toolResultData: resultData } : {}),
    status: 'completed',
    timestamp: '2026-11-27T10:00:05Z',
    ...overrides,
  } as Message
}

describe('现场活动冷路径结果注入（历史 tool 消息 → 活动条目）', () => {
  it('T1 冷路径：part 无结果 + tool 消息带结果 → 注入 resultData 且 state 派生 done', () => {
    const messages = [
      assistantMsg([bashPart('call-a', 'echo HELLO_COLD_PATH')]),
      toolMsg('call-a', { status: 'completed', output: 'HELLO_COLD_PATH\n', exit_code: 0 }),
    ]
    const activities = extractSceneActivities(messages)
    const bash = activities.find((a) => a.callId === 'call-a')
    expect(bash).toBeDefined()
    expect(bash!.state).toBe('done')
    expect(bash!.resultData).toMatchObject({ output: 'HELLO_COLD_PATH\n', exit_code: 0 })
  })

  it('T2 热路径优先：part 已带结果（tool_result 事件写入）→ tool 消息不覆盖', () => {
    const hotResult = { status: 'completed', output: 'HOT_PATH_WINS\n', exit_code: 0 }
    const messages = [
      assistantMsg([
        bashPart('call-b', 'echo HOT', { state: 'done', resultData: hotResult }),
      ]),
      toolMsg('call-b', { status: 'completed', output: 'COLD_SHOULD_NOT_WIN\n', exit_code: 1 }),
    ]
    const activities = extractSceneActivities(messages)
    const bash = activities.find((a) => a.callId === 'call-b')
    expect(bash!.state).toBe('done')
    expect(bash!.resultData).toMatchObject({ output: 'HOT_PATH_WINS\n' })
  })

  it('T3 失败结果：tool 消息 status=failed + toolError → state 派生 error 且错误可见', () => {
    const messages = [
      assistantMsg([bashPart('call-c', 'ls /nonexistent_dir_xyz')]),
      toolMsg('call-c', { status: 'terminated', error: 'command failed with exit code 2' }, {
        status: 'failed',
        toolError: 'command failed with exit code 2',
      }),
    ]
    const activities = extractSceneActivities(messages)
    const bash = activities.find((a) => a.callId === 'call-c')
    expect(bash!.state).toBe('error')
    expect(bash!.error).toContain('exit code 2')
  })

  it('T4 无结果消息：part 保持原状（孤儿在途语义不变，不猜终态）', () => {
    const messages = [assistantMsg([bashPart('call-d', 'sleep 300')])]
    const activities = extractSceneActivities(messages)
    const bash = activities.find((a) => a.callId === 'call-d')
    expect(bash!.state).toBe('streaming')
    expect(bash!.resultData).toBeUndefined()
  })

  it('T5 端到端性质：注入后的活动进 buildSceneDetailBlocks → terminal 块带完整命令与 stdout', () => {
    const messages = [
      assistantMsg([bashPart('call-e', 'git status --short && echo DONE_MARKER_E')]),
      toolMsg('call-e', { status: 'completed', output: 'M src/app.ts\nDONE_MARKER_E\n', exit_code: 0 }),
    ]
    const [activity] = extractSceneActivities(messages)
    const blocks = buildSceneDetailBlocks(activity)
    const terminal = blocks.find((b) => b.contentType === 'terminal')?.terminal
    expect(terminal).toBeDefined()
    expect(terminal!.command).toBe('git status --short && echo DONE_MARKER_E')
    expect(terminal!.output).toContain('DONE_MARKER_E')
    expect(terminal!.exitCode).toBe(0)
  })

  it('T6 冷路径容器坐标：tool 消息带 containerTaskId → 注入到活动（历史截图才有取流坐标）', () => {
    // 用户主诉「图片不能直接查看内容」的数据面根因（cdf4b2b0c870）：历史消息里
    // 工具结果住在 role=tool 消息，其 envelope 投影携带 containerTaskId（models.ts
    // Message 契约）；此前冷路径注入不含该字段 → 历史截图活动无坐标 →
    // SceneThumbnail 跳过取流 → 只渲染不可点的「截图」角标（占位不可查看）。
    const messages = [
      assistantMsg([bashPart('call-f', 'echo COORD')]),
      toolMsg('call-f', { status: 'completed', file_path: 'shots/x.png' }, {
        containerTaskId: 'ct-cdf4b2b0',
      }),
    ]
    const activities = extractSceneActivities(messages)
    const activity = activities.find((a) => a.callId === 'call-f')
    expect(activity).toBeDefined()
    expect(activity!.containerTaskId).toBe('ct-cdf4b2b0')
  })

  it('T7 热路径坐标优先：part 已带 containerTaskId → tool 消息不覆盖（热路径权威序与 T2 同语义）', () => {
    const messages = [
      assistantMsg([bashPart('call-g', 'echo HOT_COORD', { containerTaskId: 'ct-hot' })]),
      toolMsg('call-g', { status: 'completed' }, { containerTaskId: 'ct-cold' }),
    ]
    const activities = extractSceneActivities(messages)
    const activity = activities.find((a) => a.callId === 'call-g')
    expect(activity!.containerTaskId).toBe('ct-hot')
  })

  it('T8 端到端性质：截图类活动注入坐标后具备缩略图取流前提（file 源 + 容器坐标齐备）', () => {
    // SceneThumbnail 取流前提 = extractSceneImageSource 得 file 源 + activity
    // 带 containerTaskId——本断言钉住「注入后活动满足缩略图取流契约」这一
    // 用户可见行为的前置条件（取流 HTTP 本身属外部依赖，组件层另有测试）。
    const messages = [
      assistantMsg([{
        type: 'tool_call',
        callId: 'call-h',
        name: 'browser_take_screenshot',
        args: {},
        state: 'streaming',
      } as MessagePart]),
      toolMsg('call-h', { status: 'completed', file_path: 'shots/page.png' }, {
        toolName: 'browser_take_screenshot',
        containerTaskId: 'ct-shot',
      }),
    ]
    const activities = extractSceneActivities(messages)
    const shot = activities.find((a) => a.callId === 'call-h')
    expect(shot!.state).toBe('done')
    expect(shot!.resultData).toMatchObject({ file_path: 'shots/page.png' })
    expect(shot!.containerTaskId).toBe('ct-shot')
  })
})
