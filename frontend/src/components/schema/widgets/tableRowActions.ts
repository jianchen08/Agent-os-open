/**
 * tableRowActions — 表格行操作声明契约（TableWidget / TriggersCardList 共享）
 *
 * 声明 JSON 可表达：method + url（支持 {列key} 模板，如 trigger_setup_tool
 * 的 triggers/{id}/trigger）+ confirm + variant。抽独立文件承载（组件文件
 * 单导出约定，react-refresh/only-export-components）：TableWidget 与
 * TriggersCardList 消费同一套行操作语义，互不复制。
 */

/** 行操作声明（A1b：表格行内动作，Triggers/监控列表/健康度明细通用） */
export interface RowActionDecl {
  key: string
  label: string
  /** 点击前 DOM 确认层文案（缺省不确认；不用原生 confirm——自动化环境会被静默吞掉） */
  confirm?: string
  variant?: 'default' | 'destructive' | 'outline' | 'ghost'
  /** HTTP 方法（缺省 POST） */
  method?: 'POST' | 'PUT' | 'DELETE'
  /** 端点 URL，支持 {列key} 模板替换为行值 */
  url: string
  /** 成功提示（缺省「操作成功」） */
  successText?: string
  /** 显隐条件：行字段等于值才渲染（如启停按 enabled 分支声明） */
  when?: { key: string; equals?: unknown }
}

/** 提取行操作声明（声明 JSON → 类型安全数组） */
export function extractRowActions(raw: unknown): RowActionDecl[] {
  if (!Array.isArray(raw)) return []
  return raw.filter(
    (a): a is RowActionDecl =>
      !!a &&
      typeof a === 'object' &&
      typeof (a as RowActionDecl).key === 'string' &&
      typeof (a as RowActionDecl).label === 'string' &&
      typeof (a as RowActionDecl).url === 'string',
  )
}

/** when 条件过滤：无 when 恒显；有 when 且行值 === equals 才显 */
export function rowActionVisible(action: RowActionDecl, row: Record<string, unknown>): boolean {
  if (!action.when) return true
  return row[action.when.key] === action.when.equals
}

/** url 模板替换：{col} → 行值；缺列值保留原样 */
export function renderActionUrl(url: string, row: Record<string, unknown>): string {
  return url.replace(/\{([a-zA-Z_][a-zA-Z0-9_]*)\}/g, (_m, key: string) => {
    const v = row[key]
    return v == null ? _m : encodeURIComponent(String(v))
  })
}
