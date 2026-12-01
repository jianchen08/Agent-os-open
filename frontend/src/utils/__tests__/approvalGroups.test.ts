// @feature: FP-0.2.四 前端Schema | @vision: V2 全能闭环 | @ci: frontend-test
/**
 * approvalGroups.test.ts — 审批三层分组派生纯函数（审批非阻塞 M2a，设计 §5.1/§5.2/§5.9）
 *
 * 覆盖：三层派生（会话→管道→条目）、兜底分组（无会话管道）、排序规则、
 * 标题解析链（快照优先→截短回退）、inbox ticket 归一化、分类计数、只看待决策拍平。
 * 纯函数无 React/Store 依赖——标题解析经注入回调，测试无需 mock 全局缓存。
 */
import { describe, expect, it } from 'vitest'
import {
  ORPHAN_SESSION_TITLE,
  categoryBadge,
  countByCategory,
  flattenPendingGroups,
  groupApprovalTickets,
  inboxResponseToItems,
  inboxTicketToItem,
  mergeApprovalItems,
  type ApprovalItemInput,
  type GroupTitleResolver,
} from '@/utils/approvalGroups'

/** 构造条目（缺省合法值，测试只覆盖关心的字段） */
function mk(over: Partial<ApprovalItemInput> & { requestId: string }): ApprovalItemInput {
  return {
    title: `条目-${over.requestId}`,
    category: 'decision',
    blocking: false,
    status: 'pending',
    createdAt: '2026-11-20T10:00:00+08:00',
    sessionId: '',
    threadId: '',
    pipelineId: '',
    ...over,
  }
}

describe('groupApprovalTickets 三层派生', () => {
  it('两个会话各挂多管道：树结构 = 会话→管道→条目，键与嵌套正确', () => {
    const items = [
      mk({ requestId: 'r1', sessionId: 's-1', pipelineId: 'p-aaa' }),
      mk({ requestId: 'r2', sessionId: 's-1', pipelineId: 'p-bbb' }),
      mk({ requestId: 'r3', sessionId: 's-2', pipelineId: 'p-ccc' }),
      mk({ requestId: 'r4', sessionId: 's-1', pipelineId: 'p-aaa' }),
    ]
    const groups = groupApprovalTickets(items)
    expect(groups).toHaveLength(2)
    const s1 = groups.find((g) => g.key === 's-1')
    const s2 = groups.find((g) => g.key === 's-2')
    expect(s1?.pipelines.map((p) => p.pipelineId)).toEqual(['p-aaa', 'p-bbb'])
    // 同会话同管道两条归同一子组
    expect(s1?.pipelines[0].items.map((i) => i.requestId)).toEqual(['r1', 'r4'])
    expect(s2?.pipelines).toHaveLength(1)
    // 全组待决计数 = 组内条目 pending 数（s-1 三条全待决，s-2 一条）
    expect(s1?.pendingCount).toBe(3)
    expect(s2?.pendingCount).toBe(1)
  })

  it('threadId 兜底会话键：无 sessionId 有 threadId 的条目按 threadId 分组（组序仍待决数降序）', () => {
    const groups = groupApprovalTickets([
      mk({ requestId: 'r1', threadId: 'thread-9' }),
      mk({ requestId: 'r2', threadId: 'thread-9' }),
      mk({ requestId: 'r3', threadId: 'thread-8' }),
    ])
    // 组序按 §5.2 待决数降序：thread-9（2 条待决）在 thread-8（1 条）前
    expect(groups.map((g) => g.key)).toEqual(['thread-9', 'thread-8'])
  })

  it('兜底分组：sessionId 与 threadId 均空的条目归入独立任务组', () => {
    const groups = groupApprovalTickets([
      mk({ requestId: 'r1', sessionId: 's-1' }),
      mk({ requestId: 'r2', sessionId: '', threadId: '', pipelineId: 'p-orphan' }),
    ])
    const orphan = groups.find((g) => g.orphan)
    expect(orphan?.title).toBe(ORPHAN_SESSION_TITLE)
    expect(orphan?.pipelines[0].pipelineId).toBe('p-orphan')
    expect(groups.some((g) => !g.orphan)).toBe(true)
  })

  it('组排序：待决数降序优先，同数按最近活动降序（§5.2）', () => {
    const groups = groupApprovalTickets([
      // 组 B：2 条待决但活动更早
      mk({ requestId: 'b1', sessionId: 's-b', createdAt: '2026-11-20T08:00:00+08:00' }),
      mk({ requestId: 'b2', sessionId: 's-b', createdAt: '2026-11-20T09:00:00+08:00' }),
      // 组 A：1 条待决但活动最新
      mk({ requestId: 'a1', sessionId: 's-a', createdAt: '2026-11-20T12:00:00+08:00' }),
      // 组 C：0 待决（已决未消费窗口）
      mk({ requestId: 'c1', sessionId: 's-c', status: 'approved' }),
    ])
    // 待决数降序：B(2) > A(1) > C(0)——待决数优先于活动时间
    expect(groups.map((g) => g.key)).toEqual(['s-b', 's-a', 's-c'])
  })

  it('条目排序：pending 优先 → blocking 恒最前（§5.8.3）→ deadline 升序（无 deadline 排后）', () => {
    const items = [
      mk({ requestId: 'decided', status: 'approved', createdAt: '2026-11-20T01:00:00+08:00' }),
      mk({ requestId: 'plain-pending', createdAt: '2026-11-20T01:00:00+08:00' }),
      mk({
        requestId: 'blocking-pending',
        blocking: true,
        createdAt: '2026-11-20T01:00:00+08:00',
      }),
      mk({
        requestId: 'urgent-deadline',
        deadlineAt: '2026-11-20T12:00:00+08:00',
        createdAt: '2026-11-20T01:00:00+08:00',
      }),
      mk({
        requestId: 'later-deadline',
        deadlineAt: '2026-11-21T12:00:00+08:00',
        createdAt: '2026-11-20T01:00:00+08:00',
      }),
    ]
    const groups = groupApprovalTickets(items)
    const order = groups[0].pipelines.flatMap((p) => p.items.map((i) => i.requestId))
    expect(order).toEqual([
      'blocking-pending',
      'urgent-deadline',
      'later-deadline',
      'plain-pending',
      'decided',
    ])
  })

  it('M2a修复：权限审批恒排同组待决项之前——blocking 无区分度的旧生产形态下仍成立（§5.8.3）', () => {
    // 数据源修复前的生产形态：两类 ticket blocking 恒 true——blockingRank 打平，
    // 旧 compareItems 排序退化为 deadline/created（决策 createdAt 早 → 决策在前）。
    // 修复后 compareItems 以 category 让 permission 先行（旧实现下本用例必红）。
    const items = [
      mk({ requestId: 'd-early', category: 'decision', blocking: true, createdAt: '2026-11-20T01:00:00+08:00' }),
      mk({ requestId: 'pm-late', category: 'permission', blocking: true, createdAt: '2026-11-20T05:00:00+08:00' }),
    ]
    const groups = groupApprovalTickets(items)
    const order = groups[0].pipelines.flatMap((p) => p.items.map((i) => i.requestId))
    expect(order).toEqual(['pm-late', 'd-early'])
  })

  it('M2a修复：生产形态（决策 blocking:false / 权限 blocking:true）权限恒排决策前', () => {
    // 修复后生产形态的契约锁：同组待决项内 permission 恒在 decision 之前
    //（permission createdAt 晚于 decision，排除 created 排序巧合）
    const items = [
      mk({ requestId: 'd-1', category: 'decision', blocking: false, createdAt: '2026-11-20T01:00:00+08:00' }),
      mk({ requestId: 'pm-1', category: 'permission', blocking: true, createdAt: '2026-11-20T09:00:00+08:00' }),
    ]
    const groups = groupApprovalTickets(items)
    const order = groups[0].pipelines.flatMap((p) => p.items.map((i) => i.requestId))
    expect(order).toEqual(['pm-1', 'd-1'])
  })

  it('泛化性：字段全缺（无 createdAt/deadline/category）的条目不崩且排待决优先', () => {
    const bare: ApprovalItemInput = { requestId: 'bare-1', title: '裸条目' }
    const groups = groupApprovalTickets([bare, mk({ requestId: 'full-1', sessionId: 's' })])
    expect(groups).toHaveLength(2)
    const bareGroup = groups.find((g) =>
      g.pipelines.some((p) => p.items.some((i) => i.requestId === 'bare-1')),
    )
    expect(bareGroup).toBeTruthy()
  })
})

describe('标题解析链（resolver 单一真值 → 截短回退）', () => {
  const nullResolver: GroupTitleResolver = { sessionTitle: () => '', pipelineLabel: () => '' }

  it('会话组标题：resolver 解析链为单一真值（缓存 → threadId 截短回退，不暴露裸全 ID）', () => {
    const items = [mk({ requestId: 'r1', sessionId: 's-1', threadId: 't-1', agentName: '写作工坊' })]
    const resolved = groupApprovalTickets(items, {
      sessionTitle: () => '缓存解析标题',
      pipelineLabel: () => '',
    })
    expect(resolved[0].title).toBe('缓存解析标题')
    // 双缺回退 threadId 截短（12 位 hex 只露 8 位，全文挂 title 属性由渲染层负责）
    const fallback = groupApprovalTickets(
      [mk({ requestId: 'r2', threadId: 'a1b2c3d4e5f6' })],
      nullResolver,
    )
    expect(fallback[0].title).toBe('a1b2c3d4…')
  })

  it('SF-1：条目携带的 sessionTitle/pipelineTitle 快照不再参与解析（字段已删，快照污染被忽略）', () => {
    // 审查 SF-1：生产代码零写入点的半死字段退役——快照值即便被人塞进条目
    // （类型面已删，此处 as 断言模拟脏数据）也不得越过 resolver 解析链
    const dirty = {
      ...mk({ requestId: 'r1', sessionId: 's-1', threadId: 't-1' }),
      sessionTitle: '过期快照标题',
      pipelineTitle: '过期管道快照',
    } as ApprovalItemInput
    const groups = groupApprovalTickets([dirty], {
      sessionTitle: () => '缓存真值标题',
      pipelineLabel: () => '缓存管道名',
    })
    expect(groups[0].title).toBe('缓存真值标题')
    expect(groups[0].pipelines[0].label).toBe('缓存管道名')
  })

  it('管道标签：agentName 快照 > resolver > pipelineId 前 8 位', () => {
    const mkPipe = (over: Partial<ApprovalItemInput>) =>
      mk({ requestId: 'x', sessionId: 's', pipelineId: 'a1b2c3d4e5f6', ...over })
    expect(
      groupApprovalTickets([mkPipe({ agentName: 'L1 编排' })], nullResolver)[0].pipelines[0].label,
    ).toBe('L1 编排')
    expect(
      groupApprovalTickets([mkPipe({})], {
        sessionTitle: () => '',
        pipelineLabel: () => '缓存管道名',
      })[0].pipelines[0].label,
    ).toBe('缓存管道名')
    expect(groupApprovalTickets([mkPipe({})], nullResolver)[0].pipelines[0].label).toBe('a1b2c3d4')
  })

  it('独立任务组标题恒为兜底名（即使 resolver 有值）', () => {
    const groups = groupApprovalTickets(
      [mk({ requestId: 'r1', sessionId: '', threadId: '', pipelineId: 'p-1' })],
      { sessionTitle: () => '不应采用', pipelineLabel: () => '' },
    )
    expect(groups[0].title).toBe(ORPHAN_SESSION_TITLE)
  })
})

describe('categoryBadge 类型徽标（§5.8.3）', () => {
  it('decision=决策/info，permission=权限/warning，generic=交互/neutral，缺省 generic', () => {
    expect(categoryBadge('decision')).toMatchObject({ label: '决策', tone: 'info' })
    expect(categoryBadge('permission')).toMatchObject({ label: '权限', tone: 'warning' })
    expect(categoryBadge('generic')).toMatchObject({ label: '交互', tone: 'neutral' })
    expect(categoryBadge(undefined)).toMatchObject({ label: '交互', tone: 'neutral' })
    // 未知值按 generic 降级（后端枚举扩展窗口期不崩）
    expect(categoryBadge('future-kind')).toMatchObject({ label: '交互', tone: 'neutral' })
  })
})

describe('countByCategory 汇总计数', () => {
  it('总数=待决数，分栏只计待决的 decision/permission（§5.3/§5.8.3）', () => {
    const items = [
      mk({ requestId: '1', category: 'decision', status: 'pending' }),
      mk({ requestId: '2', category: 'decision', status: 'pending' }),
      mk({ requestId: '3', category: 'permission', status: 'pending', blocking: true }),
      mk({ requestId: '4', category: 'generic', status: 'pending' }),
      mk({ requestId: '5', category: 'decision', status: 'approved' }),
    ]
    expect(countByCategory(items)).toEqual({
      pendingTotal: 4,
      decision: 2,
      permission: 1,
      generic: 1,
    })
  })
  it('空列表归零（顶部常驻汇总条需要）', () => {
    expect(countByCategory([])).toEqual({ pendingTotal: 0, decision: 0, permission: 0, generic: 0 })
  })
})

describe('flattenPendingGroups 只看待决策拍平（§5.3）', () => {
  it('输出单层待决条目并携带来源段（管道在前主位、会话带前缀在后）；已决条目被滤除', () => {
    const items = [
      mk({ requestId: 'keep-1', sessionId: 's-1', pipelineId: 'p-a' }),
      mk({ requestId: 'drop', sessionId: 's-1', pipelineId: 'p-a', status: 'denied' }),
      mk({ requestId: 'keep-2', sessionId: 's-2', pipelineId: 'p-b' }),
    ]
    const flat = flattenPendingGroups(items, {
      sessionTitle: (i) => `会话-${i.sessionId}`,
      pipelineLabel: (i) => `管道-${i.pipelineId}`,
    })
    expect(flat.map((f) => f.item.requestId)).toEqual(['keep-1', 'keep-2'])
    // 来源小字（用户裁定 2026-11-22）：管道标题在前主位，会话带「会话：」前缀作归属
    expect(flat[0].sourceLabel).toBe('管道-p-a · 会话：会话-s-1')
    expect(flat[1].sourceLabel).toBe('管道-p-b · 会话：会话-s-2')
  })
  it('会话标题缺失时来源段只保留管道段（不渲染空前缀）', () => {
    const flat = flattenPendingGroups([mk({ requestId: 'only-p', sessionId: 's-3' })], {
      sessionTitle: () => '',
      pipelineLabel: () => '管道-x',
    })
    expect(flat[0].sourceLabel).toBe('管道-x')
  })
})

describe('inbox 归一化（数据来源 §5.7：只走 inbox 端点）', () => {
  it('inboxTicketToItem：ticket → 分组条目（snake→camel，options 归一化）', () => {
    const item = inboxTicketToItem(
      {
        ticket_id: 'ap-3f7a2c91',
        category: 'permission',
        blocking: true,
        title: '安全审批: bash',
        options: [
          { id: 'once', label: '仅本次' },
          { id: 'deny', label: '拒绝' },
        ],
        status: 'pending',
        session_id: 's-8812',
        thread_id: 'th-1',
        pipeline_id: 'p-9',
        agent_name: 'L1 编排',
        created_at: '2026-11-20T11:40:00+08:00',
        deadline_at: '2026-11-21T11:40:00+08:00',
      },
      'approval_panel',
    )
    expect(item).toMatchObject({
      requestId: 'ap-3f7a2c91',
      category: 'permission',
      blocking: true,
      status: 'pending',
      sessionId: 's-8812',
      threadId: 'th-1',
      pipelineId: 'p-9',
      agentName: 'L1 编排',
      deadlineAt: '2026-11-21T11:40:00+08:00',
      declarationId: 'approval_panel',
    })
    expect(item?.options).toEqual([
      { id: 'once', label: '仅本次' },
      { id: 'deny', label: '拒绝' },
    ])
    // payload 补 request_id 镜像键（interactionOrigin 来源段按 snake 键读取）
    expect(item?.payload).toMatchObject({ ticket_id: 'ap-3f7a2c91', request_id: 'ap-3f7a2c91' })
  })

  it('inboxTicketToItem：缺 ticket_id 返回 null；options 字符串数组按索引回退', () => {
    expect(inboxTicketToItem({ title: '无 id' }, 'd')).toBeNull()
    const legacy = inboxTicketToItem({ ticket_id: 't1', options: ['批准', '拒绝'] }, 'd')
    expect(legacy?.options).toEqual([
      { id: '0', label: '批准' },
      { id: '1', label: '拒绝' },
    ])
  })

  it('inboxResponseToItems：按 pipelines 展平全部 ticket；异常形状降级空数组', () => {
    const resp = {
      pipelines: [
        {
          pipeline_id: 'p-1',
          tickets: [
            { ticket_id: 't1', title: 'A', status: 'pending' },
            { ticket_id: 't2', title: 'B', status: 'approved' },
          ],
        },
        { pipeline_id: 'p-2', tickets: [{ ticket_id: 't3', title: 'C' }] },
      ],
    }
    const items = inboxResponseToItems(resp, 'approval_panel')
    expect(items.map((i) => i.requestId)).toEqual(['t1', 't2', 't3'])
    // payload 保留 ticket 本体（详情区渲染用）
    expect(items[0].payload).toMatchObject({ ticket_id: 't1' })
    // 降级形态：空对象/缺 pipelines/非数组 tickets → 空数组不崩
    expect(inboxResponseToItems({}, 'd')).toEqual([])
    expect(inboxResponseToItems({ pipelines: 'bad' }, 'd')).toEqual([])
  })
})

describe('mergeApprovalItems 两源合并（WS 实时 + inbox 对账）', () => {
  it('去重：已存在 requestId 不重复入队（先入队者字段优先），新条目追加在后', () => {
    const merged = mergeApprovalItems([mk({ requestId: 'r1', title: '实时版' })], [
      mk({ requestId: 'r1', title: '存量版' }),
      mk({ requestId: 'r2' }),
    ])
    expect(merged.map((i) => i.requestId)).toEqual(['r1', 'r2'])
    expect(merged[0].title).toBe('实时版')
  })

  it('字段级合并：先入队的简版（缺失字段 undefined）由后到的完整版补齐', () => {
    // 真实时序：WS 简版先入队（payload 无 category/blocking → 适配器留 undefined），
    // inbox 对账后到（字段完整）→ 补齐而非整条丢弃。旧实现（先到先得整条跳过）
    // 下首条断言必红——该用例可区分「字段级合并」与「先到先得」两种语义。
    const wsFirst = mk({ requestId: 'r9', category: undefined, blocking: undefined })
    const inboxFull = mk({ requestId: 'r9', category: 'decision', blocking: true })
    const merged = mergeApprovalItems([wsFirst], [inboxFull])
    expect(merged).toHaveLength(1)
    expect(merged[0].category).toBe('decision')
    expect(merged[0].blocking).toBe(true)
  })

  it('反向时序：完整版在前不被简版覆盖（undefined 不冲掉已有值）', () => {
    const inboxFirst = mk({ requestId: 'r8', category: 'permission', blocking: true })
    const wsLater = mk({ requestId: 'r8', category: undefined, blocking: undefined })
    const merged = mergeApprovalItems([inboxFirst], [wsLater])
    expect(merged[0].category).toBe('permission')
    expect(merged[0].blocking).toBe(true)
  })

  it('prev 顺序保持；空 incoming 原样返回', () => {
    const prev = [mk({ requestId: 'a' }), mk({ requestId: 'b' })]
    expect(mergeApprovalItems(prev, []).map((i) => i.requestId)).toEqual(['a', 'b'])
  })

  it('M2a修复（NF-1）：已决条目=移除信号——远端裁决回写后 prev 中该条目被剪除', () => {
    // 症状1/3（status 不推进→仍计待决）与症状2（灰化留位）的共同根因：
    // 旧 merge 对已决 incoming 只做字段补齐。修复后已决=移除（§5.8.4
    // 「已决两处同时移除」），队列不再含该条目 → 不计数不灰化。
    const prev = [
      mk({ requestId: 'r-keep', status: 'pending' }),
      mk({ requestId: 'r-decided', status: 'pending' }),
    ]
    const incoming = [mk({ requestId: 'r-decided', status: 'approved' })]
    const merged = mergeApprovalItems(prev, incoming)
    expect(merged.map((i) => i.requestId)).toEqual(['r-keep'])
  })

  it('M2a修复（NF-1）：incoming 的已决新条目不入队——本端裁决后对账重拉不复活', () => {
    // 症状2 判别半边：本端裁决 removeItem 后，对账重拉可能带回后端
    // 「已决未消费窗口」条目——已决条目不得作为新条目追加（不复活）。
    const merged = mergeApprovalItems(
      [mk({ requestId: 'other', status: 'pending' })],
      [mk({ requestId: 'r-gone', status: 'denied' })],
    )
    expect(merged.map((i) => i.requestId)).toEqual(['other'])
  })
})
