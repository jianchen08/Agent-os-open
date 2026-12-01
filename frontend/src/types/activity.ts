/**
 * 活动类型定义
 * 统一工具调用、任务卡片等所有活动的数据结构
 *
 * @module activity
 */

import type { ErrorEnvelope } from './api'
import type { ReactNode } from 'react'

/**
 * 活动类型枚举
 */
export type ActivityType =
  | 'tool_call'
  | 'task_created'
  | 'task_phase'
  | 'task_completed'
  | 'task_failed'
  | 'agent_thinking'
  | 'custom'

/**
 * 活动状态枚举
 */
export type ActivityStatus =
  'pending' | 'running' | 'completed' | 'failed' | 'cancelled' | 'interrupted'

/**
 * 详情区块内容类型
 */
export type DetailContentType =
  | 'text' // 纯文本
  | 'json' // JSON 数据
  | 'code' // 代码块
  | 'markdown' // Markdown
  | 'diff' // 差异对比（oldContent/newContent 渲染为统一 diff 视图）
  | 'kv' // 键值对两列（kvItems 有效）
  | 'file' // 文件（path 有效，点击打开文件）
  | 'image' // 图片（path 有效，点击灯箱预览）
  | 'link' // 链接（url 有效，点击外部打开）
  | 'log' // 日志流（等宽滚动区，吸底滚动+滚动锁）
  // render 意图路由产出（renderIntent.ts）：卡片词汇表 → 原生结构化块，
  // 由 ActivityCard 统一渲染——插件声明形态，前端不为任何插件写专属组件。
  | 'read' // 文件内容（read.lines 带行号 + 窗口计数）
  | 'terminal' // 命令与输出（terminal.command/output/exitCode）
  | 'search' // 搜索结果（search.kind=matches 分组行 | paths 平铺）
  | 'web' // 联网结果（web.kind=fetch URL+状态码 | search 来源列表）
  // 通用渲染路由器（renderIntent 数据路由/声明产出）：表格式与表单式布局。
  | 'table' // 表格（table.columns + table.rows 有效）
  // 表单：两形态同词（双路由）——content.formFields 数组 = 可交互表单
  // （chat_card form 块声明，ActivityCard 透传 FormWidget）；否则 kvItems 标量
  // + jsonItems 长文本折叠的只读表单视图（render 意图数据路由产物）。
  | 'form'
  // chat.toolview keyed 槽插件自定义卡出口（C4 槽位机制）：`<pluginId>/<name>`
  // 命名空间卡型——W 通用递送注册组件 / webview 懒加载，由 ToolviewCardHost
  // 按卡型键路由（装载 fail-closed，未装载可见占位）。
  | (string & {})

/**
 * 活动操作类型
 */
export type ActivityActionType = 'retry' | 'delete' | 'cancel' | 'copy' | 'custom'

/**
 * 详情区块接口
 */
export interface ActivityDetailBlock {
  /** 区块ID（可选，用于唯一标识） */
  id?: string
  /** 区块标题 */
  label: string
  /** 区块内容 */
  content: string | Record<string, unknown>
  /** 内容类型 */
  contentType?: DetailContentType
  /** 编程语言（仅 contentType='code' 时有效） */
  language?: string
  /** 是否可折叠 */
  collapsible?: boolean
  /** 默认是否展开 */
  defaultExpanded?: boolean
  /** 差异对比旧内容（仅 contentType='diff' 时有效） */
  diffOld?: string
  /** 差异对比新内容（仅 contentType='diff' 时有效） */
  diffNew?: string
  /** 键值对列表（仅 contentType='kv'/'form' 时有效） */
  kvItems?: { key: string; value: string }[]
  /** 长文本/对象折叠区（仅 contentType='form' 时有效，label + content 对） */
  jsonItems?: { label: string; content: unknown }[]
  /** 表格数据（仅 contentType='table' 时有效） */
  table?: { columns: string[]; rows: string[][] }
  /** 关联路径（仅 contentType='file'/'image' 时有效） */
  path?: string
  /** 所属任务容器 ID（仅 contentType='file'/'image' 时有效）：打开文件透传
   *  给全局回调定位任务工作空间；缺省落 _local 项目根（「打开的不是对应
   *  文件」根因之一，2026-11-24 任务 7c32285ce6a3） */
  containerTaskId?: string
  /** 链接地址（仅 contentType='link' 时有效） */
  url?: string
  /** 文件内容（仅 contentType='read' 时有效；lines 已带行号） */
  read?: { lines: { number: number; text: string }[]; totalLines: number; lang?: string }
  /** 命令与输出（仅 contentType='terminal' 时有效） */
  terminal?: { command: string; cwd?: string; output: string; exitCode?: number; running: boolean }
  /** 搜索结果（仅 contentType='search' 时有效，kind 判别两形态） */
  search?:
    | { kind: 'paths'; paths: string[]; truncated: boolean; total: number }
    | {
        kind: 'matches'
        files: { path: string; matches: { lineNumber: number; line: string }[] }[]
        truncated: boolean
        total: number
      }
  /** 联网结果（仅 contentType='web' 时有效，kind 判别两形态） */
  web?:
    | { kind: 'fetch'; url: string; statusCode: number; truncated: boolean }
    | {
        kind: 'search'
        answer?: string
        sources: { url: string; title?: string; snippet?: string; publishedAt?: string }[]
        truncated: boolean
      }
  /**
   * 首次展开回调（工具结果截断回填接线）：true=回取成功、false=失败
   * （DetailBlock 据此显示加载中/失败态；成功后 store 更新，本块被全量
   * 结果渲染替换）。缺省 = 普通块，展开无副作用。
   */
  onExpand?: () => Promise<boolean>
}

/**
 * 活动操作接口
 */
export interface ActivityAction {
  /** 操作ID */
  id: string
  /** 操作图标 */
  icon: ReactNode
  /** 操作标签 */
  label: string
  /** 操作类型 */
  type: ActivityActionType
  /** 是否禁用 */
  disabled?: boolean
  /**
   * 点击处理函数。
   *
   * 声明驱动（chat_card actions）产物可能没有可执行 handler（未声明
   * on_click / 未知协议 / value 求值缺失）——此时按钮禁用而非报错，
   * 故本字段可选。
   */
  onClick?: () => void | Promise<void>
  /** 确认提示（可选） */
  confirmMessage?: string
  /** 操作按钮样式（可选） */
  variant?: 'default' | 'destructive' | 'ghost' | 'outline' | 'secondary' | 'link'
}

/**
 * 活动数据主接口
 */
export interface ActivityData {
  /** 活动类型 */
  type: ActivityType
  /** 活动ID（唯一标识） */
  id: string
  /** 活动标题/名称 */
  title: string
  /** 条目摘要（头部标题旁的一行补充：文件路径/命令/URL 等，折叠态也可见） */
  subtitle?: string
  /** 间接调用标记（call_tool 动态转发卡，2026-11-19 用户裁定）：头部标题旁渲染
   * 「间接调用」徽标——卡面标题已是目标工具名，徽标表明它非本 agent 原生持有、
   * 经 call_tool 转发执行 */
  indirectCall?: boolean
  /** 工具名称（仅 type=tool_call 时有值，用于工具级渲染配置匹配） */
  toolName?: string
  /** 关联的文件路径（如 file_read/file_write 操作的文件） */
  filePath?: string
  /** 打开文件回调（点击文件名时调用） */
  onOpenFile?: (filePath: string, containerTaskId?: string) => void | Promise<void>
  /** 关联的任务执行管道 ID（如 task_submit 提交的任务） */
  pipelineId?: string
  /** 打开任务执行管道回调（点击任务名/打开按钮时调用） */
  onOpenPipeline?: (pipelineId: string) => void | Promise<void>
  /** 关联的插件页面 id（工具 render.open_page 声明，如 pim_today「今日」页） */
  panelPageId?: string
  /** 打开插件页面时定位高亮的条目 id（工具结果实体 id，如 capture 回执 todo.id） */
  panelPageItemId?: string
  /** 打开按钮文案（声明 open_page.label，缺省「打开」） */
  panelPageLabel?: string
  /** 打开插件页面回调（点击标题/按钮时调用；第二参为定位条目 id） */
  onOpenPanel?: (pageId: string, itemId?: string) => void | Promise<void>
  /** 活动状态 */
  status: ActivityStatus
  /** 状态文本描述（可选，有默认值） */
  statusText?: string
  /** 执行时长（毫秒） */
  durationMs?: number
  /** 进度百分比 (0-100) */
  progress?: number
  /** 当前执行步骤描述 */
  currentStep?: string
  /** 预计剩余时间(毫秒) */
  estimatedRemainingMs?: number
  /** 中间输出列表（流式追加） */
  partialOutput?: string[]
  /** 详情区块列表 */
  details?: ActivityDetailBlock[]
  /** 头部展示的增删行数徽标（如 file_write 的 +X -Y） */
  diffStat?: { added: number; removed: number }
  /** 头部大小徽标（字节，file_card 卡由 result.size 注入） */
  size?: number
  /** 错误信息（统一错误信封对象或旧形态字符串，渲染端提取 message） */
  error?: string | ErrorEnvelope
  /** 时间戳 */
  timestamp?: string
  /** 可操作项（重试、删除等） */
  actions?: ActivityAction[]
  /** 自定义图标（可选） */
  customIcon?: ReactNode
  /** 自定义颜色（可选） */
  customColor?: string
  /** 自定义样式类名（可选） */
  customClassName?: string
}

/**
 * ActivityCard 组件属性接口
 */
export interface ActivityCardProps {
  /** 活动数据 */
  activity: ActivityData
  /** 是否默认展开 */
  defaultExpanded?: boolean
  /** 头部点击事件 */
  onHeaderClick?: () => void
  /** 自定义类名 */
  className?: string
  /** 自定义样式 */
  style?: React.CSSProperties
}

/**
 * 格式化时长
 *
 * 后端 duration_ms 为 f64 浮点（tool_core ToolResult.duration_ms），此处统一
 * 收敛显示位数：<1s 取整毫秒；10s 内 1 位小数秒；更长取整秒；分钟级 m+s；
 * 小时级 h+m（不输出 125m 式累计分钟）。null/undefined → '--'（耗时缺失态，
 * 原 PipelineManagerWidget 本地版兜底口径），非法数值 → '0ms'。
 */
export function formatDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) {
    return '--'
  }
  if (!Number.isFinite(ms) || ms < 0) {
    return '0ms'
  }
  if (ms < 1000) {
    return `${Math.round(ms)}ms`
  }
  const seconds = ms / 1000
  if (seconds < 60) {
    return seconds < 10 ? `${seconds.toFixed(1)}s` : `${Math.round(seconds)}s`
  }
  const minutes = Math.floor(seconds / 60)
  const remainingSeconds = Math.round(seconds % 60)
  if (minutes < 60) {
    return remainingSeconds > 0 ? `${minutes}m ${remainingSeconds}s` : `${minutes}m`
  }
  const hours = Math.floor(minutes / 60)
  return minutes % 60 > 0 ? `${hours}h ${minutes % 60}m` : `${hours}h`
}

/** 条目耗时（ms）：startedAt 无真值（空串/非法日期）时返回 null，展示层显示
 *  '--'——不得把非法起点折算成天文数字假耗时。endedAt 缺席 = 进行中（now 起算）；
 *  endedAtUnknown（已结束但无结束时刻真值）= 耗时不可知，同样返回 null。 */
export function entryDurationMs(
  entry: { endedAt?: string | null; startedAt: string; endedAtUnknown?: boolean },
  nowMs: number,
): number | null {
  const start = new Date(entry.startedAt).getTime()
  if (!Number.isFinite(start) || entry.endedAtUnknown) return null
  return entry.endedAt ? new Date(entry.endedAt).getTime() - start : nowMs - start
}

/**
 * 工具调用活动状态推导（显式终态范式：进行中只能由持久化状态在活跃流式
 * 上下文中声明，不得由数据缺席推导）。
 *
 * 优先级：
 * 1. 终态证据在场（错误 → failed；结果/结构化结果 → completed），任何上下文不回退；
 * 2. 显式 cancelled → cancelled；
 * 3. 活跃流式上下文中的在途 state（calling/streaming）→ running（真在途）；
 * 4. 非流式上下文 + 无终态证据的在途 state → interrupted（中断终态）——历史
 *    孤儿工具调用（run 被中断时工具结果从未落库）在此收口，渲染静止终态卡，
 *    不再永动「进行中」转圈/计时。
 */
export function deriveToolCallActivityStatus(
  evidence: { state?: string; hasResult?: boolean; hasError?: boolean },
  inStreamingContext: boolean,
): ActivityStatus {
  if (evidence.hasError) return 'failed'
  if (evidence.hasResult) return 'completed'
  if (evidence.state === 'cancelled') return 'cancelled'
  if (inStreamingContext) return 'running'
  return 'interrupted'
}
