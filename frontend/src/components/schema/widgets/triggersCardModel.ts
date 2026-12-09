/** @feature FP-0.2.四 前端Schema 触发器卡片化 @vision V6 可即用 @ci frontend-test */
/**
 * triggersCardModel — 触发器卡片列表的纯函数模型层
 *
 * 与组件渲染分离（组件文件不承载可测逻辑）：排序 URI 组装、触发消息换行折叠
 * （卡片正文单行截断的数据面——消息里的 \n 不进 DOM 结构）、时间展示格式化、
 * 触发器 → 创建表单字段名映射（编辑子页面回填契约，与 plugin.json
 * triggers_create 的 fields 命名锁步：event_type/condition/max_count/max_time/
 * interval/schedule_time）。
 *
 * 后端契约（plugins/shared/triggers_ext/http_api.py）：
 * - 列表条目已平铺 last_fire_time / next_fire_time（_serialize 派生），本层
 *   直接消费，不在前端重复推导下次触发时刻（双口径漂移禁）；
 * - 排序在后端（sort/order 查询参数，白名单见 _SORTABLE_FIELDS），前端只组装
 *   参数并在交互上过滤非法组合。
 */

/** 状态徽标元数据（tone 消费 tailwind status-* 语义色族，随主题） */
export interface StatusMeta {
  label: string
  tone: 'success' | 'pending' | 'warning' | 'muted' | 'error'
}

/** 触发器五状态中文词表（键 = TriggerStatus.value） */
export const STATUS_META: Record<string, StatusMeta> = {
  pending: { label: '待启用', tone: 'pending' },
  active: { label: '运行中', tone: 'success' },
  fired: { label: '已完成', tone: 'muted' },
  cancelled: { label: '已取消', tone: 'muted' },
  expired: { label: '已过期', tone: 'warning' },
}

/** 触发器五类型中文词表（键 = TriggerType.value；schedule = 创建表单的「定时」档） */
export const TRIGGER_TYPE_LABELS: Record<string, string> = {
  delay: '延迟',
  schedule: '定时',
  interval: '周期',
  event: '事件',
  condition: '条件',
}

/**
 * 秒数 → 时长串（编辑回填 interval/max_time 的逆向格式化）。
 * 取能整除的最大单位：86400→1d / 3600→1h / 5400→90m / 90→90s；0 → '0s'。
 */
export function secondsToDuration(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return '0s'
  if (seconds === 0) return '0s'
  if (seconds % 86400 === 0) return `${seconds / 86400}d`
  if (seconds % 3600 === 0) return `${seconds / 3600}h`
  if (seconds % 60 === 0) return `${seconds / 60}m`
  return `${seconds}s`
}

/** ISO → 本地 input 值形态（YYYY-MM-DDTHH:mm:ss）；非法 → 空串 */
function toLocalInputValue(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

/**
 * 触发消息 → 卡片单行安全形态：换行/回车折叠为空格、连续空白收缩、去首尾。
 * 数据面先行折叠，渲染层再配 truncate 单行截断——消息里的 \n 永不成为 DOM 结构。
 */
export function collapseWhitespace(text: string): string {
  return text.replace(/[\n\r]+/g, ' ').replace(/\s+/g, ' ').trim()
}

/** ISO → 本地展示串（下次触发/最近触发列）；空/非法 → 空串（不显示 Invalid Date） */
export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleString('zh-CN', { hour12: false })
}

/** 列表 URI + 排序参数组装（后端排序契约：sort/order 白名单校验在后端） */
export function buildListUri(base: string, sort: string, order: string): string {
  return `${base}?sort=${encodeURIComponent(sort)}&order=${encodeURIComponent(order)}`
}

/** 排序维度声明（与后端 _SORTABLE_FIELDS 白名单锁步；前端只在此集合内出选项） */
export const SORT_OPTIONS: Array<{ key: string; label: string }> = [
  { key: 'next_fire_time', label: '下次触发' },
  { key: 'name', label: '名称' },
  { key: 'status', label: '状态' },
  { key: 'trigger_type', label: '类型' },
  { key: 'fire_count', label: '触发次数' },
]

/**
 * 序列化触发器 → 创建表单初值（编辑子页面回填；字段名与 triggers_create
 * fields 契约对齐）。trigger_type 不回填到表单（编辑页类型只读，在卡头展示）。
 */
export function triggerToFormValues(t: Record<string, unknown>): Record<string, unknown> {
  const values: Record<string, unknown> = {
    name: typeof t.name === 'string' ? t.name : '',
    message: typeof t.message === 'string' ? t.message : '',
    pipeline_id: typeof t.pipeline_id === 'string' ? t.pipeline_id : '',
  }
  if (typeof t.delay_seconds === 'number' && t.delay_seconds > 0) {
    values.delay_seconds = t.delay_seconds
  }
  if (typeof t.scheduled_at === 'string' && t.scheduled_at) {
    values.schedule_time = toLocalInputValue(t.scheduled_at)
  }
  if (typeof t.interval_seconds === 'number' && t.interval_seconds > 0) {
    values.interval = secondsToDuration(t.interval_seconds)
  }
  if (typeof t.event_name === 'string' && t.event_name) {
    values.event_type = t.event_name
  }
  if (typeof t.condition_expression === 'string' && t.condition_expression) {
    values.condition = t.condition_expression
  }
  if (typeof t.max_fires === 'number') {
    values.max_count = t.max_fires
  }
  if (typeof t.max_time_seconds === 'number' && t.max_time_seconds > 0) {
    values.max_time = secondsToDuration(t.max_time_seconds)
  } else {
    values.max_time = ''
  }
  return values
}
