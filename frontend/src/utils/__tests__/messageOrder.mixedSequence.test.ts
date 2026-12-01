// @feature: FP-0.2.〇 管道引擎 | @ci: frontend-test
/**
 * 混合 sequence 消息排序回归（现象 B：消息落在上一个气泡里）。
 *
 * 根因（compareMessages 挂空恒垫底）：乐观 user 消息（认领前无权威 seq）与
 * 系统通知（内核帧 sequence:null）按旧排序键 `sequence ?? MAX_SAFE_INTEGER`
 * 恒排到一切有权威 seq 消息之后——本轮 AI 流式占位（stream_start payload 带
 * 权威 seq）排到 user/通知前面 → 两轮 assistant 在数组中相邻 → 渲染层
 * mergeConsecutiveAssistantMessages 合并成一个气泡 =「新消息落在上一个气泡」；
 * 认领/对账补权威 seq 后归位 =「过段时间或刷新后恢复」。
 *
 * 修复语义：挂空 seq 与权威 seq 比较时按 timestamp 判序（tie 挂空在后），
 * 挂空 vs 挂空维持 timestamp→id。时间戳统一走受控时钟（时序测试铁律）：
 * 本文件用 mock Date 提供单调受控时间源，禁止真实墙钟。
 */
import { beforeEach, describe, expect, it } from 'vitest'
import { toRenderableMessages } from '@/utils/messageDisplay'
import { compareMessages } from '@/utils/messageOrder'
import type { Message } from '@/types/models'

/** 受控单调时钟：每 tick 推进 5ms，全文件时间戳同源 */
let controlledNow: number
beforeEach(() => {
  controlledNow = 1_000_000
})

/** 推进受控时钟并返回当前 ISO 时间戳（时间只来自本时钟） */
function tick(): string {
  controlledNow += 5
  return new Date(controlledNow).toISOString()
}

function msgOf(id: string, over: Partial<Message> & { timestamp: string }): Message {
  return {
    id,
    sessionId: 'sess-mixed-0001',
    role: 'user',
    content: id,
    parentId: null,
    status: 'completed',
    ...over,
  } as Message
}

describe('compareMessages 混合 sequence 排序（挂空按 timestamp 判序）', () => {
  it('乐观 user（无 seq，发送时刻早）排在带权威 seq 的本轮 AI 流式消息之前', () => {
    const userTs = tick()
    const user = msgOf('opt-user-1', {
      role: 'user',
      timestamp: userTs,
      clientMessageId: 'cmid-opt-1',
    })
    const aiTs = tick()
    const ai = msgOf('ai-turn-1', {
      role: 'assistant',
      timestamp: aiTs,
      sequence: 9,
      status: 'streaming',
    })
    // 修复前：user 挂空恒垫底 → compareMessages(user, ai) > 0（症状：user 排到 AI 后）
    expect(compareMessages(user, ai)).toBeLessThan(0)
    expect(compareMessages(ai, user)).toBeGreaterThan(0)
  })

  it('系统通知（无 seq）夹在前后两轮 assistant（均有权威 seq）之间', () => {
    const ai1Ts = tick()
    const ai1 = msgOf('ai-prev', { role: 'assistant', timestamp: ai1Ts, sequence: 5 })
    const notifTs = tick()
    const notif = msgOf('notif-1', { role: 'system', timestamp: notifTs })
    const ai2Ts = tick()
    const ai2 = msgOf('ai-next', { role: 'assistant', timestamp: ai2Ts, sequence: 6 })
    // 修复前：notif 挂空垫底 → 排到 ai2 之后（前一轮 AI 与后一轮 AI 相邻被合并）
    const sorted = [ai2, notif, ai1].sort(compareMessages)
    expect(sorted.map((m) => m.id)).toEqual(['ai-prev', 'notif-1', 'ai-next'])
  })

  it('挂空 vs 挂空：维持 timestamp→id 排序（互不垫底）', () => {
    const early = tick()
    const a = msgOf('aa', { timestamp: early })
    const late = tick()
    const b = msgOf('bb', { timestamp: late })
    expect(compareMessages(a, b)).toBeLessThan(0)
    expect(compareMessages(b, a)).toBeGreaterThan(0)
  })

  it('tie（挂空与权威 timestamp 相同）：挂空方排在后（流式占位不插到权威消息前）', () => {
    const sameTs = tick()
    const streaming = msgOf('streaming-1', {
      role: 'assistant',
      timestamp: sameTs,
      status: 'streaming',
    })
    const authoritative = msgOf('auth-1', { role: 'user', timestamp: sameTs, sequence: 3 })
    expect(compareMessages(streaming, authoritative)).toBeGreaterThan(0)
    expect(compareMessages(authoritative, streaming)).toBeLessThan(0)
  })

  it('双方均有权威 seq：seq 主键语义不变（seq 小即使 timestamp 更晚仍排前）', () => {
    const earlyTs = tick()
    const lateTs = tick()
    const seqSmall = msgOf('s1', { timestamp: lateTs, sequence: 1 })
    const seqBig = msgOf('s2', { timestamp: earlyTs, sequence: 2 })
    // seq 主键优先于 timestamp（旧消息 seq 小即使 ts 晚也排前——翻页/历史语义）
    expect(compareMessages(seqSmall, seqBig)).toBeLessThan(0)
    expect(compareMessages(seqBig, seqSmall)).toBeGreaterThan(0)
  })

  it('缺失或非法 timestamp 不返回 NaN 且保持确定性反对称序', () => {
    const validTs = tick()
    const validMsg = msgOf('m-valid', { timestamp: validTs })
    const emptyTsMsg = msgOf('m-empty', { timestamp: '' })
    const badTsMsg = msgOf('m-bad', { timestamp: 'not-a-date' })

    const r1 = compareMessages(validMsg, emptyTsMsg)
    const r2 = compareMessages(emptyTsMsg, validMsg)
    expect(Number.isFinite(r1)).toBe(true)
    expect(r1).toBeLessThan(0)
    expect(r2).toBeGreaterThan(0)

    const r3 = compareMessages(emptyTsMsg, badTsMsg)
    const r4 = compareMessages(badTsMsg, emptyTsMsg)
    expect(Number.isFinite(r3)).toBe(true)
    expect(Number.isFinite(r4)).toBe(true)
    expect(r3).toBe(-r4)
  })
})

describe('渲染层：assistant 不再因 user/通知被排走而合并（AC2：消息落在正确气泡，不刷新）', () => {
  it('user → AI轮1 → 系统通知 → AI轮2 全程不刷新，两轮 AI 保持独立气泡', () => {
    // 到达顺序模拟真实 WS 事件序（乱序到达场景）：
    // 轮1 AI（权威 seq=5）→ 用户发消息（乐观无 seq）→ 系统通知（无 seq）→ 轮2 AI（权威 seq=6）
    const ai1Ts = tick()
    const ai1 = msgOf('ai-turn-1', { role: 'assistant', timestamp: ai1Ts, sequence: 5, content: '轮1回复' })
    const user2Ts = tick()
    const user2 = msgOf('opt-user-2', {
      role: 'user',
      timestamp: user2Ts,
      content: '问2',
      clientMessageId: 'cmid-opt-2',
    })
    const notifTs = tick()
    const notif = msgOf('notif-2', { role: 'system', timestamp: notifTs, content: '[系统通知] 子任务完成' })
    const ai2Ts = tick()
    const ai2 = msgOf('ai-turn-2', {
      role: 'assistant',
      timestamp: ai2Ts,
      sequence: 6,
      content: '轮2回复',
      status: 'streaming',
    })

    // 事件乱序喂入（AI2 先到 store，user/通知后落）——渲染层排序必须还原时序
    const ordered = toRenderableMessages([ai2, ai1, user2, notif])
    const ids = ordered.map((m) => m.id)
    // user 与通知必须夹在两轮 AI 之间（修复前双双垫底 → ai1/ai2 相邻合并为一个气泡）
    const iAi1 = ids.indexOf('ai-turn-1')
    const iUser2 = ids.indexOf('opt-user-2')
    const iNotif = ids.indexOf('notif-2')
    const iAi2 = ids.indexOf('ai-turn-2')
    expect(iUser2, '乐观 user 排在轮1 AI 之后').toBeGreaterThan(iAi1)
    expect(iUser2, '乐观 user 排在轮2 AI 之前').toBeLessThan(iAi2)
    expect(iNotif, '系统通知夹在两轮 AI 之间').toBeGreaterThan(iUser2)
    expect(iNotif).toBeLessThan(iAi2)
    // 合并判据的直接断言：两轮 assistant 之间有 user/system 分隔（不合并）
    expect(ids.length, '四条消息四个气泡（两轮 AI 不合并）').toBe(4)
  })
})
