// @feature: FP-0.2.四 前端Schema（任务现场） @ci frontend-test
/**
 * L0 / call_tool 动态转发两路块产出的任务坐标接线（审查 59451e3d1e99 MF1）。
 *
 * 行为契约：无声明工具（L0 推断）与 call_tool 转发卡产出的 file/image 块必须
 * 携带 containerTaskId——缺失时点击落 _local 项目根，打开错文件（与
 * dbf6f6e51510 漏 ActivityBlockViews 详情块同型的散点复发，故块产出层注入
 * 收敛在 inferDefaultDetails 单点）。有声明路由（renderIntent /
 * chatCardInterpreter）的接线由各自测试覆盖，此处只锁「无声明 + 转发」两条
 * 此前漏接的路。
 */
import { describe, expect, it } from 'vitest'
import { enhanceActivityWithToolConfig } from '../toolCardRegistry'
import type { ActivityData } from '@/types/activity'
import type { MessageToolCall } from '@/types/models'

function toolCall(
  partial: Partial<MessageToolCall> & { call_id: string; tool_name: string },
): MessageToolCall {
  return {
    tool_args: {},
    status: 'completed',
    ...partial,
  } as MessageToolCall
}

function activity(toolName: string): ActivityData {
  return {
    type: 'tool_call',
    id: 'act-1',
    title: toolName,
    toolName,
    status: 'completed',
  } as unknown as ActivityData
}

describe('L0 / call_tool 块产出携带任务坐标（MF1）', () => {
  it('L0：结果对象 output_file 图片路径 → image 块携带 containerTaskId', () => {
    const tc = toolCall({
      tool_name: 'mystery_tool',
      result: { output_file: 'shots/alpha.png' },
      containerTaskId: 'task-l0',
    })
    const enhanced = enhanceActivityWithToolConfig(activity('mystery_tool'), tc)
    const imageBlocks = (enhanced.details ?? []).filter((d) => d.contentType === 'image')
    expect(imageBlocks.length).toBeGreaterThan(0)
    for (const b of imageBlocks) expect(b.containerTaskId).toBe('task-l0')
  })

  it('L0：参数 save_path 通用文件路径 → file 块携带 containerTaskId（save_path 不在数据路由 PATH_FIELDS 内，只有 L0 捕获）', () => {
    const tc = toolCall({
      tool_name: 'mystery_tool',
      tool_args: { save_path: 'out/report.pdf' },
      containerTaskId: 'task-l0-b',
    })
    const enhanced = enhanceActivityWithToolConfig(activity('mystery_tool'), tc)
    const fileBlocks = (enhanced.details ?? []).filter((d) => d.contentType === 'file')
    expect(fileBlocks.length).toBeGreaterThan(0)
    for (const b of fileBlocks) expect(b.containerTaskId).toBe('task-l0-b')
  })

  it('call_tool 动态转发：目标实参产出的 image 块携带外层调用坐标', () => {
    const tc = toolCall({
      tool_name: 'call_tool',
      tool_args: { tool: 'native_snapper', arguments: { output_file: 'shots/beta.png' } },
      resultData: { tool_name: 'native_snapper' },
      result: { output_file: 'shots/beta.png' },
      containerTaskId: 'task-fwd',
    })
    const enhanced = enhanceActivityWithToolConfig(activity('call_tool'), tc)
    expect(enhanced.indirectCall).toBe(true)
    const mediaBlocks = (enhanced.details ?? []).filter(
      (d) => d.contentType === 'image' || d.contentType === 'file',
    )
    expect(mediaBlocks.length).toBeGreaterThan(0)
    for (const b of mediaBlocks) expect(b.containerTaskId).toBe('task-fwd')
  })

  it('无任务坐标（_local 老数据形态）→ 块不注入坐标字段（缺省落 _local 为既有契约，不造默认值）', () => {
    const tc = toolCall({
      tool_name: 'mystery_tool',
      result: { output_file: 'shots/gamma.png' },
    })
    const enhanced = enhanceActivityWithToolConfig(activity('mystery_tool'), tc)
    const mediaBlocks = (enhanced.details ?? []).filter(
      (d) => d.contentType === 'image' || d.contentType === 'file',
    )
    expect(mediaBlocks.length).toBeGreaterThan(0)
    for (const b of mediaBlocks) expect(b.containerTaskId).toBeUndefined()
  })
})
