/**
 * 消息时序排序（渲染层/数据层共用排序键）。
 *
 * 排序键语义：
 * - 双方均有 sequence（后端权威序号）→ sequence 主键（历史/翻页语义）。
 * - 任一方无 sequence（乐观 user、无序系统通知、无 seq 流式占位）→ 按有效
 *   timestamp 判序；timestamp 缺失/非法不产生 NaN（有效时间排前，双无效落
 *   后续键）；timestamp 相等（tie）时有 sequence 的权威消息排前，无 seq 在后。
 * - 双方均无 sequence → timestamp → id。
 * - id 为稳定兜底键，保证前序键全部相同时排序稳定且反对称。
 *
 * [来源: deepseek-harness-rc8 chat-snapshot-builder.orderedVisible] 渲染层
 * 兜底：MessageList 渲染前按本函数排序，store 写入顺序与渲染顺序解耦。
 */

import type { Message } from '@/types/models'

export function compareMessages(a: Message, b: Message): number {
  const seqA = a.sequence
  const seqB = b.sequence
  if (seqA != null && seqB != null && seqA !== seqB) {
    return seqA - seqB
  }
  // 混合域（任一方无 seq）与同 seq 冲突域：按有效 timestamp 判序，屏蔽非法时间 NaN。
  const timeA = new Date(a.timestamp).getTime()
  const timeB = new Date(b.timestamp).getTime()
  const validA = Number.isFinite(timeA)
  const validB = Number.isFinite(timeB)
  if (validA && validB) {
    const timeDiff = timeA - timeB
    if (Number.isFinite(timeDiff) && timeDiff !== 0) {
      return timeDiff
    }
  } else if (validA !== validB) {
    return validA ? -1 : 1
  }
  // tie：无 seq 一方在后（流式占位不插到同时刻权威消息之前）。
  if (seqA != null && seqB == null) return -1
  if (seqA == null && seqB != null) return 1
  // 第三级排序用 id，确保排序稳定
  const idA = a.id || ''
  const idB = b.id || ''
  return idA < idB ? -1 : idA > idB ? 1 : 0
}
