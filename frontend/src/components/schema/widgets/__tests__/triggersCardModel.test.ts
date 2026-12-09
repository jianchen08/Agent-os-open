/** @feature FP-0.2.四 前端Schema 触发器卡片化 @vision V6 可即用 @ci frontend-test */
/**
 * TriggersCardList 纯函数模型测试（触发器卡片化改造）
 *
 * 覆盖：interval/duration 逆向格式化（编辑回填）、换行折叠（卡片单行截断的
 * 数据面）、时间格式化、列表 URI 组装（后端排序参数）、触发器 → 表单初值映射
 * （编辑子页面回填契约，与创建表单字段名对齐）。
 */
import { describe, expect, it } from 'vitest'
import {
  STATUS_META,
  TRIGGER_TYPE_LABELS,
  buildListUri,
  collapseWhitespace,
  formatDateTime,
  secondsToDuration,
  triggerToFormValues,
} from '../triggersCardModel'

describe('secondsToDuration — 秒数逆向为时长串（编辑回填 interval/max_time）', () => {
  it('整小时/整分/整天/零头四组输入', () => {
    expect(secondsToDuration(5400)).toBe('90m')
    expect(secondsToDuration(3600)).toBe('1h')
    expect(secondsToDuration(86400)).toBe('1d')
    expect(secondsToDuration(90)).toBe('90s')
  })

  it('性质：输出可被视觉校验（无负值、不含小数）', () => {
    for (const s of [60, 3600, 7200, 172800, 45]) {
      const out = secondsToDuration(s)
      expect(out).not.toMatch(/-|\./)
    }
  })
})

describe('collapseWhitespace — 换行折叠（卡片消息单行截断的数据面）', () => {
  it('单换行/连续空白/无换行三组输入', () => {
    expect(collapseWhitespace('第一行\n第二行')).toBe('第一行 第二行')
    expect(collapseWhitespace('a\n\n  b\tc')).toBe('a b c')
    expect(collapseWhitespace('无换行')).toBe('无换行')
  })

  it('性质：输出不再含任何换行符', () => {
    expect(collapseWhitespace('x\ny\r\nz')).not.toMatch(/[\n\r]/)
  })
})

describe('formatDateTime — ISO → 本地展示串', () => {
  it('空值返回空串（卡片不显示「Invalid Date」）', () => {
    expect(formatDateTime(null)).toBe('')
    expect(formatDateTime(undefined)).toBe('')
    expect(formatDateTime('not-a-time')).toBe('')
  })

  it('有效 ISO 返回含年份的本地串', () => {
    const out = formatDateTime('2026-12-25T08:00:00+00:00')
    expect(out).toContain('2026')
    expect(out.length).toBeGreaterThan(0)
  })
})

describe('buildListUri — 列表 URI 携带排序参数（后端排序契约）', () => {
  it('缺省与显式参数两组输入', () => {
    expect(buildListUri('/ext/trigger_setup_tool/triggers', 'next_fire_time', 'asc')).toBe(
      '/ext/trigger_setup_tool/triggers?sort=next_fire_time&order=asc',
    )
    expect(buildListUri('/ext/trigger_setup_tool/triggers', 'name', 'desc')).toBe(
      '/ext/trigger_setup_tool/triggers?sort=name&order=desc',
    )
  })
})

describe('triggerToFormValues — 触发器 → 创建表单字段名映射（编辑回填契约）', () => {
  it('interval 触发器：interval/max_time 逆向格式化，max_fires→max_count', () => {
    const values = triggerToFormValues({
      trigger_type: 'interval',
      name: '周期甲',
      message: '内容',
      pipeline_id: 'pipe-1',
      interval_seconds: 5400,
      max_fires: 3,
      max_time_seconds: 7200,
    })
    expect(values).toMatchObject({
      interval: '90m',
      max_count: 3,
      max_time: '2h',
      name: '周期甲',
      message: '内容',
      pipeline_id: 'pipe-1',
    })
  })

  it('delay/schedule 触发器：类型专属字段映射（delay 直传、schedule 转本地 ISO）', () => {
    const delay = triggerToFormValues({
      trigger_type: 'delay',
      delay_seconds: 300,
      max_fires: 1,
      max_time_seconds: 0,
    })
    expect(delay.delay_seconds).toBe(300)
    expect(delay.max_time).toBe('')

    const scheduled = triggerToFormValues({
      trigger_type: 'schedule',
      scheduled_at: '2026-12-25T08:00:00+00:00',
    })
    expect(String(scheduled.schedule_time)).toMatch(/^2026-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$/)
  })

  it('event/condition 触发器：event_type/condition 字段名对齐创建表单', () => {
    const event = triggerToFormValues({ trigger_type: 'event', event_name: 'task_done' })
    expect(event.event_type).toBe('task_done')
    const cond = triggerToFormValues({
      trigger_type: 'condition',
      condition_expression: "task.status == 'done'",
    })
    expect(cond.condition).toBe("task.status == 'done'")
  })
})

describe('词表 — 状态与类型的中文标签（卡片徽标）', () => {
  it('五状态五类型全覆盖', () => {
    for (const s of ['pending', 'active', 'fired', 'cancelled', 'expired']) {
      expect(STATUS_META[s]?.label).toBeTruthy()
    }
    for (const t of ['delay', 'schedule', 'interval', 'event', 'condition']) {
      expect(TRIGGER_TYPE_LABELS[t]).toBeTruthy()
    }
  })
})
